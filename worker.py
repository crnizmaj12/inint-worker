#!/usr/bin/env python3
"""
ININT radnik: preuzima poslove sa sajta (api/worker.php), jer hosting ne sme da zove spoljne servise.

Tok jednog pokretanja:
  1. posalje mejlove iz reda (Brevo API),
  2. objavi odobrene radove na Zenodo-u (PDF se preuzima sa sajta samo za odobren rad),
  3. posalje mejlove koji su nastali u koraku 2 (npr. obavestenje autoru sa DOI-jem).
Svaki ishod se javlja sajtu; sajt vodi broj pokusaja i obavestava admina o trajnim neuspesima.
"""

import html
import os
import re
import sys

import requests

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
        headers={"Authorization": f"Bearer {ZENODO_TOKEN}"},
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


def build_metadata(job):
    creators = [{"name": name.strip()} for name in job["authors"].split(";") if name.strip()]
    if not creators:
        creators = [{"name": job["author_name"]}]
    keywords = [word.strip() for word in job.get("keywords", "").split(",") if word.strip()]

    metadata = {
        "title": job["title"],
        "upload_type": "publication",
        "publication_type": "preprint",
        "description": html.escape(job["abstract"]).replace("\n", "<br>"),
        "creators": creators,
        "keywords": keywords,
        "access_right": "open",
        "license": job["license"] or "cc-by-4.0",
        "language": job["language"] or "eng",
        # Na Zenodo-u se prikazuje kao "Published in ININT, <volumen>, <godina>".
        "journal_title": JOURNAL_TITLE,
    }
    if job.get("volume"):
        metadata["journal_volume"] = job["volume"]
    if job.get("pages"):
        metadata["journal_pages"] = job["pages"]

    return {"metadata": metadata}


def published_result(deposition):
    links = deposition.get("links", {})
    return {
        "deposition_id": str(deposition["id"]),
        "doi": deposition.get("doi") or deposition.get("metadata", {}).get("doi") or "",
        "url": links.get("record_html") or links.get("html") or "",
    }


def publish(job):
    deposition = None

    # Nastavak posle prekida: ako je deposit vec kreiran (ili cak objavljen), ne pravi se novi.
    if job.get("deposition_id"):
        try:
            deposition = zenodo("GET", f"/deposit/depositions/{job['deposition_id']}")
        except ApiError as exc:
            if exc.status != 404:
                raise
        if deposition and deposition.get("submitted"):
            return published_result(deposition)

    if deposition is None:
        deposition = zenodo("POST", "/deposit/depositions", json={})
        report({"type": "deposition", "id": job["id"], "deposition_id": str(deposition["id"])})

    if not job["has_file"]:
        raise ApiError("PDF ne postoji na sajtu.")

    bucket = deposition["links"]["bucket"]
    pdf = download_pdf(job["id"])
    upload = requests.put(
        f"{bucket}/{safe_file_name(job)}",
        data=pdf,
        headers={"Authorization": f"Bearer {ZENODO_TOKEN}"},
        timeout=180,
    )
    if upload.status_code >= 400:
        raise ApiError(f"Zenodo upload -> HTTP {upload.status_code}: {upload.text[:300]}", upload.status_code)

    zenodo("PUT", f"/deposit/depositions/{deposition['id']}", json=build_metadata(job))
    published = zenodo("POST", f"/deposit/depositions/{deposition['id']}/actions/publish")
    return published_result(published)


def process_publications(publications):
    done = failed = 0
    for job in publications:
        try:
            result = publish(job)
            report({"type": "publication", "id": job["id"], "ok": True, **result})
            done += 1
            print(f"rad #{job['id']}: objavljen")
        except Exception as exc:  # noqa: BLE001
            report({"type": "publication", "id": job["id"], "ok": False, "error": str(exc)[:480]})
            failed += 1
            print(f"rad #{job['id']}: neuspeh ({type(exc).__name__}): {str(exc)[:300]}")
    return done, failed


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
    try:
        jobs = fetch_jobs()
    except (requests.RequestException, ApiError) as exc:
        sys.exit(f"Sajt nije dostupan ili je odbio token: {exc}")

    refresh_orcid_keys()

    mail_sent, mail_failed = process_emails(jobs["emails"])
    pub_done, pub_failed = process_publications(jobs["publications"])

    # Mejlovi nastali tokom objave (obavestenja autorima) salju se odmah, bez cekanja sledeceg pokretanja.
    if pub_done or pub_failed:
        extra_sent, extra_failed = process_emails(fetch_jobs()["emails"])
        mail_sent += extra_sent
        mail_failed += extra_failed

    print(f"mejlovi: poslato {mail_sent}, neuspelo {mail_failed} | radovi: objavljeno {pub_done}, neuspelo {pub_failed}")


if __name__ == "__main__":
    main()
