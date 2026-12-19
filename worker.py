#!/usr/bin/env python3
"""
ININT radnik: preuzima poslove sa sajta (api/worker.php), jer hosting ne sme da zove spoljne servise.

Tok jednog pokretanja:
  1. posalje mejlove iz reda (Brevo API),
  2. objavi odobrene radove na Zenodo-u: rezervise DOI, utisne ga na 2. stranu PDF-a, objavi taj PDF
     i posalje njegovu kopiju sajtu (Google Scholar trazi PDF na istom sajtu kao i stranicu rada),
  3. posalje mejlove koji su nastali u koraku 2 (npr. obavestenje autoru sa DOI-jem).
Svaki ishod se javlja sajtu; sajt vodi broj pokusaja i obavestava admina o trajnim neuspesima.
"""

import html
import io
import os
import re
import sys
import unicodedata

import requests
from pypdf import PdfReader, PdfWriter, Transformation
from reportlab.pdfgen import canvas

TIMEOUT = 60
HOST_TIMEOUT = 40


def env(name, default=None):
    value = os.environ.get(name, default)
    if value is None or value == "":
        sys.exit(f"Nedostaje promenljiva okruzenja {name} (GitHub Secrets).")
    return value


WORKER_URL = env("ININT_WORKER_URL")
WORKER_TOKEN = env("ININT_WORKER_TOKEN")
ZENODO_TOKEN = env("ZENODO_TOKEN")
BREVO_API_KEY = env("BREVO_API_KEY")
SENDER_EMAIL = env("BREVO_SENDER_EMAIL", "no-reply@inint.rs")
SENDER_NAME = env("BREVO_SENDER_NAME", "ININT Publikacije")
ZENODO_API = env("ZENODO_API", "https://zenodo.org/api")
JOURNAL_TITLE = env("JOURNAL_TITLE", "ININT")
PUBLISHER = env("PUBLISHER", "ININT")
# Zenodo trazi prepoznatljiv User-Agent; generican "python-requests" moze biti blokiran.
ZENODO_AUTH = {"Authorization": f"Bearer {ZENODO_TOKEN}", "User-Agent": "ININT-Worker/1.0 (+https://inint.rs)"}
# Zenodo zajednica ININT (slug 1409982): svaki rad se objavljuje direktno u njoj.
ZENODO_COMMUNITY = env("ZENODO_COMMUNITY", "1409982")


class ApiError(RuntimeError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


# ---------------------------------------------------------------- sajt (Freehostia)

def host_request(method, params=None, **kwargs):
    # Zastitni zid hostinga (ModSecurity) odbija podrazumevani "python-requests" User-Agent.
    response = requests.request(
        method,
        WORKER_URL,
        params=params,
        headers={"X-Worker-Token": WORKER_TOKEN, "User-Agent": "ININT-Worker/1.0 (+https://inint.rs)"},
        timeout=HOST_TIMEOUT,
        **kwargs,
    )
    if response.status_code >= 400:
        raise ApiError(f"Sajt vratio HTTP {response.status_code}: {response.text[:200]}", response.status_code)
    return response


def fetch_jobs():
    return host_request("GET", {"action": "jobs"}).json()


def report(payload):
    host_request("POST", {"action": "report"}, json=payload)


def download_pdf(publication_id):
    return host_request("GET", {"action": "file", "id": publication_id}).content


def store_pdf(publication_id, pdf):
    host_request(
        "POST",
        {"action": "store_pdf", "id": publication_id},
        files={"pdf": (f"{publication_id}.pdf", pdf, "application/pdf")},
    )


# ---------------------------------------------------------------- PDF

def stamp_pdf(pdf, doi):
    """Utisne DOI u donju marginu 2. strane (ili jedine strane, ako PDF ima samo jednu)."""
    reader = PdfReader(io.BytesIO(pdf))
    if reader.is_encrypted and not reader.decrypt(""):
        raise ApiError("PDF je zasticen lozinkom, DOI se ne moze utisnuti.")
    writer = PdfWriter(clone_from=reader)

    page = writer.pages[1 if len(writer.pages) > 1 else 0]
    box = page.cropbox
    width, height = float(box.width), float(box.height)

    overlay = io.BytesIO()
    pen = canvas.Canvas(overlay, pagesize=(width, height))
    pen.setFont("Helvetica", 9)
    pen.setFillGray(0.2)
    pen.drawCentredString(width / 2, 16, f"DOI: https://doi.org/{doi}")
    pen.save()
    overlay.seek(0)

    page.merge_transformed_page(
        PdfReader(overlay).pages[0],
        Transformation().translate(float(box.left), float(box.bottom)),
    )
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


# ---------------------------------------------------------------- Brevo (mejlovi)

def send_email(job):
    payload = {
        "sender": {"name": SENDER_NAME, "email": SENDER_EMAIL},
        "to": [{"email": job["to_email"]}],
        "subject": job["subject"],
        "textContent": job["body"],
    }
    if job.get("reply_to"):
        payload["replyTo"] = {"email": job["reply_to"]}

    response = requests.post(
        "https://api.brevo.com/v3/smtp/email",
        json=payload,
        headers={"api-key": BREVO_API_KEY, "accept": "application/json"},
        timeout=TIMEOUT,
    )
    if response.status_code >= 300:
        raise ApiError(f"Brevo HTTP {response.status_code}: {response.text[:300]}", response.status_code)


def process_emails(emails):
    sent = failed = 0
    for job in emails:
        try:
            send_email(job)
            report({"type": "email", "id": job["id"], "ok": True})
            sent += 1
        except Exception as exc:  # noqa: BLE001 - jedan neuspeh ne sme da zaustavi ostale
            report({"type": "email", "id": job["id"], "ok": False, "error": str(exc)[:480]})
            failed += 1
            print(f"mejl #{job['id']}: neuspeh ({type(exc).__name__}): {str(exc)[:300]}")
    return sent, failed


# ---------------------------------------------------------------- Zenodo

def zenodo(method, path, **kwargs):
    response = requests.request(
        method,
        ZENODO_API + path,
        headers=ZENODO_AUTH,
        timeout=TIMEOUT,
        **kwargs,
    )
    if response.status_code >= 400:
        raise ApiError(f"Zenodo {method} {path} -> HTTP {response.status_code}: {response.text[:300]}", response.status_code)
    return response.json() if response.content else {}


def safe_file_name(job):
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", job.get("file_name") or "")
    if not name.lower().endswith(".pdf") or len(name) < 5:
        name = f"rad-{job['id']}.pdf"
    return name


CYRILLIC = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "ђ": "dj", "е": "e", "ж": "z", "з": "z",
    "и": "i", "ј": "j", "к": "k", "л": "l", "љ": "lj", "м": "m", "н": "n", "њ": "nj", "о": "o",
    "п": "p", "р": "r", "с": "s", "т": "t", "ћ": "c", "у": "u", "ф": "f", "х": "h", "ц": "c",
    "ч": "c", "џ": "dz", "ш": "s", "đ": "dj",
})


def name_tokens(name):
    """Ime bez dijakritike, cirilice, interpunkcije i redosleda ('Ćorlomanović, Miloš' = 'Милош Ћорломановић'); isto kao u layout.php."""
    plain = unicodedata.normalize("NFKD", name.lower().translate(CYRILLIC))
    plain = "".join(ch for ch in plain if not unicodedata.combining(ch))
    return set(re.sub(r"[^a-z0-9]+", " ", plain).split())


def same_person(a, b):
    ta, tb = name_tokens(a), name_tokens(b)
    return len(ta) >= 2 and len(tb) >= 2 and (ta <= tb or tb <= ta)


def build_metadata(job):
    creators = [{"name": name.strip()} for name in job["authors"].split(";") if name.strip()]
    if not creators:
        creators = [{"name": job["author_name"]}]

    # ORCID iD i institucija podnosioca idu samo uz autora cije se ime poklapa; za ostale ne pogadjamo.
    for creator in creators:
        if job.get("author_orcid") and same_person(creator["name"], job["author_name"]):
            creator["orcid"] = job["author_orcid"]
            if job.get("author_affiliation"):
                creator["affiliation"] = job["author_affiliation"]
            break

    keywords = [word.strip() for word in job.get("keywords", "").split(",") if word.strip()]
    reviewed = job.get("reviews_count", 0) > 0

    metadata = {
        "title": job["title"],
        "upload_type": "publication",
        # Recenziran rad je clanak u casopisu; direktno odobren rad ostaje preprint.
        "publication_type": "article" if reviewed else "preprint",
        "description": html.escape(job["abstract"]).replace("\n", "<br>"),
        "creators": creators,
        "keywords": keywords,
        "access_right": "open",
        "license": job["license"] or "cc-by-4.0",
        "language": job["language"] or "eng",
        # Na Zenodo-u se prikazuje kao "Published in ININT, <volumen>, <godina>".
        "journal_title": JOURNAL_TITLE,
        # DOI se rezervise unapred da bi mogao da se utisne u PDF pre objave.
        "prereserve_doi": True,
        "communities": [{"identifier": ZENODO_COMMUNITY}],
    }
    if job.get("volume"):
        metadata["journal_volume"] = job["volume"]
    if job.get("pages"):
        metadata["journal_pages"] = job["pages"]
    notes = []
    if reviewed:
        link = f'<a href="{html.escape(job["reviews_url"], quote=True)}">{html.escape(job["title"])} | ININT Publikacije</a>'
        notes.append(f"Peer-reviewed (single-blind, {job['reviews_count']} reviewer reports). Open reviews: {link}")
    if notes:
        metadata["notes"] = "<br>".join(notes)

    return {"metadata": metadata}


def published_result(deposition):
    links = deposition.get("links", {})
    return {
        "deposition_id": str(deposition["id"]),
        "doi": deposition.get("doi") or deposition.get("metadata", {}).get("doi") or "",
        "url": links.get("record_html") or links.get("html") or "",
    }


def reserved_doi(deposition):
    reserved = (deposition.get("metadata") or {}).get("prereserve_doi")
    return (reserved.get("doi") or "") if isinstance(reserved, dict) else ""


def publish(job):
    """Vraca (rezultat, PDF sa utisnutim DOI-jem ili None ako ga nije moguce napraviti)."""
    deposition = None

    # Nastavak posle prekida: ako je deposit vec kreiran (ili cak objavljen), ne pravi se novi.
    if job.get("deposition_id"):
        try:
            deposition = zenodo("GET", f"/deposit/depositions/{job['deposition_id']}")
        except ApiError as exc:
            if exc.status != 404:
                raise
        if deposition and deposition.get("submitted"):
            result = published_result(deposition)
            pdf = stamp_pdf(download_pdf(job["id"]), result["doi"]) if job["has_file"] and result["doi"] else None
            return result, pdf

    if deposition is None:
        deposition = zenodo("POST", "/deposit/depositions", json={})
        report({"type": "deposition", "id": job["id"], "deposition_id": str(deposition["id"])})

    if not job["has_file"]:
        raise ApiError("PDF ne postoji na sajtu.")

    doi = reserved_doi(zenodo("PUT", f"/deposit/depositions/{deposition['id']}", json=build_metadata(job)))
    if not doi:
        raise ApiError("Zenodo nije vratio rezervisan DOI.")
    set_rdm_fields(deposition["id"], rdm_fields(job))

    bucket = deposition["links"]["bucket"]
    pdf = stamp_pdf(download_pdf(job["id"]), doi)
    upload = requests.put(
        f"{bucket}/{safe_file_name(job)}",
        data=pdf,
        headers=ZENODO_AUTH,
        timeout=180,
    )
    if upload.status_code >= 400:
        raise ApiError(f"Zenodo upload -> HTTP {upload.status_code}: {upload.text[:300]}", upload.status_code)

    published = zenodo("POST", f"/deposit/depositions/{deposition['id']}/actions/publish")
    result = published_result(published)
    if result["doi"] != doi:
        print(f"rad #{job['id']}: UPOZORENJE, utisnut DOI {doi} razlikuje se od objavljenog {result['doi']}")
    return result, pdf


RDM_JSON = "application/vnd.inveniordm.v1+json"


def rdm_fields(job):
    fields = {"publisher": PUBLISHER}
    if job.get("copyright"):
        fields["copyright"] = job["copyright"]
    return fields


def set_rdm_fields(deposition_id, fields):
    """Publisher i Copyright nisu u deposit REST API-ju, pa se upisuju u nacrt istog zapisa preko novog (RDM) formata."""
    url = f"{ZENODO_API}/records/{deposition_id}/draft"
    headers = {**ZENODO_AUTH, "Accept": RDM_JSON}

    draft = requests.get(url, headers=headers, timeout=TIMEOUT)
    if draft.status_code >= 400:
        raise ApiError(f"Zenodo nacrt GET -> HTTP {draft.status_code}: {draft.text[:300]}", draft.status_code)
    body = draft.json()
    body.setdefault("metadata", {}).update(fields)

    saved = requests.put(url, json=body, headers={**headers, "Content-Type": "application/json"}, timeout=TIMEOUT)
    if saved.status_code >= 400:
        raise ApiError(f"Zenodo nacrt PUT -> HTTP {saved.status_code}: {saved.text[:300]}", saved.status_code)
    stored = saved.json().get("metadata") or {}
    for name, value in fields.items():
        if stored.get(name) != value:
            raise ApiError(f"Zenodo nije sacuvao polje {name}.")


def zenodo_check():
    """Proba rezervacije DOI-ja na privremenom nacrtu, koji se odmah brise (nista se ne objavljuje)."""
    deposition = zenodo("POST", "/deposit/depositions", json={})
    try:
        job = {"title": "Test", "authors": "Test Autor", "author_name": "Test Autor", "abstract": "test",
               "keywords": "", "license": "cc-by-4.0", "language": "eng",
               "reviews_url": "https://inint.rs/publications/papers/0.html", "copyright": "© 1998 Test Autor"}
        for reviews_count in (0, 3):
            updated = zenodo("PUT", f"/deposit/depositions/{deposition['id']}",
                             json=build_metadata({**job, "reviews_count": reviews_count}))
            meta = updated.get("metadata", {})
            print(f"nacrt #{deposition['id']}: recenzija={reviews_count} -> publication_type={meta.get('publication_type')}, "
                  f"notes={'da' if meta.get('notes') else 'ne'}, link_u_notes={'<a href=' in (meta.get('notes') or '')}, "
                  f"zajednice={meta.get('communities')}, notes={meta.get('notes')!r}, "
                  f"rezervisan DOI = {reserved_doi(updated) or 'NIJE VRACEN'}")
        try:
            set_rdm_fields(deposition["id"], rdm_fields(job))
            legacy = zenodo("GET", f"/deposit/depositions/{deposition['id']}").get("metadata", {})
            print(f"copyright upisan; legacy pogled posle: tip={legacy.get('publication_type')}, zajednice={legacy.get('communities')}, "
                  f"journal={legacy.get('journal_title')}/{legacy.get('journal_volume')}, notes={'da' if legacy.get('notes') else 'ne'}, "
                  f"doi={reserved_doi({'metadata': legacy}) or 'NIJE VRACEN'}", flush=True)
            rdm = requests.get(f"{ZENODO_API}/records/{deposition['id']}/draft", headers={**ZENODO_AUTH, "Accept": RDM_JSON}, timeout=TIMEOUT).json()
            print("RDM copyright:", repr((rdm.get("metadata") or {}).get("copyright")), "| publisher:", repr((rdm.get("metadata") or {}).get("publisher")), flush=True)
        except Exception as exc:  # noqa: BLE001 - dijagnostika
            print(f"copyright proba NEUSPELA: {type(exc).__name__}: {str(exc)[:400]}", flush=True)
    finally:
        zenodo("DELETE", f"/deposit/depositions/{deposition['id']}")
        print("probni nacrt obrisan")


def process_publications(publications):
    done = failed = 0
    for job in publications:
        try:
            result, pdf = publish(job)
            if pdf:
                try:
                    store_pdf(job["id"], pdf)
                except Exception as exc:  # noqa: BLE001 - rad je vec objavljen na Zenodo-u, kopija na sajtu nije kriticna
                    print(f"rad #{job['id']}: PDF nije sacuvan na sajtu ({type(exc).__name__}): {str(exc)[:200]}")
            report({"type": "publication", "id": job["id"], "ok": True, **result})
            done += 1
            print(f"rad #{job['id']}: objavljen")
        except Exception as exc:  # noqa: BLE001
            report({"type": "publication", "id": job["id"], "ok": False, "error": str(exc)[:480]})
            failed += 1
            print(f"rad #{job['id']}: neuspeh ({type(exc).__name__}): {str(exc)[:300]}")
    return done, failed


# ---------------------------------------------------------------- ORCID (javni zapis)

def orcid_affiliation(orcid):
    """Naziv trenutne (ili prve) institucije iz javnog ORCID zapisa; prazno ako je nema."""
    response = requests.get(
        f"https://pub.orcid.org/v3.0/{orcid}/employments",
        headers={"Accept": "application/json"},
        timeout=30,
    )
    if response.status_code == 404:
        return ""
    response.raise_for_status()

    best = None  # (trenutna, naziv)
    for group in response.json().get("affiliation-group", []):
        for summary in group.get("summaries", []):
            item = summary.get("employment-summary", {})
            name = ((item.get("organization") or {}).get("name") or "").strip()
            if not name:
                continue
            current = not item.get("end-date")
            if best is None or (current and not best[0]):
                best = (current, name)
    return best[1] if best else ""


def process_orcid_profiles(profiles):
    synced = 0
    for profile in profiles:
        try:
            report({"type": "orcid_profile", "user_id": profile["id"], "affiliation": orcid_affiliation(profile["orcid"])})
            synced += 1
        except Exception as exc:  # noqa: BLE001 - neuspeh se ponavlja pri sledecem pokretanju
            print(f"ORCID profil #{profile['id']}: preskoceno ({type(exc).__name__})")
    return synced


# ---------------------------------------------------------------- glavni tok

def refresh_orcid_keys():
    """Prosledi sajtu aktuelne javne ORCID kljuceve, da ORCID prijava ne prestane ako ORCID promeni kljuc."""
    try:
        keys = requests.get("https://orcid.org/oauth/jwks", timeout=30).json().get("keys", [])
        if keys:
            report({"type": "jwks", "keys": keys})
    except Exception as exc:  # noqa: BLE001 - nije kriticno za ostale poslove
        print(f"ORCID kljucevi: preskoceno ({type(exc).__name__})")


def main():
    if "--zenodo-check" in sys.argv:
        zenodo_check()
        return

    try:
        jobs = fetch_jobs()
    except (requests.RequestException, ApiError) as exc:
        sys.exit(f"Sajt nije dostupan ili je odbio token: {exc}")

    refresh_orcid_keys()

    mail_sent, mail_failed = process_emails(jobs["emails"])
    profiles_synced = process_orcid_profiles(jobs.get("orcid_profiles", []))
    pub_done, pub_failed = process_publications(jobs["publications"])

    # Mejlovi nastali tokom objave (obavestenja autorima) salju se odmah, bez cekanja sledeceg pokretanja.
    if pub_done or pub_failed:
        extra_sent, extra_failed = process_emails(fetch_jobs()["emails"])
        mail_sent += extra_sent
        mail_failed += extra_failed

    print(f"mejlovi: poslato {mail_sent}, neuspelo {mail_failed} | radovi: objavljeno {pub_done}, neuspelo {pub_failed} | ORCID profili: {profiles_synced}")


if __name__ == "__main__":
    main()
