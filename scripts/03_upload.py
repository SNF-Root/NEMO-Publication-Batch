import json
import os
import re
import time
import pandas as pd
import requests
from dotenv import load_dotenv
from lib.nemo_api import NemoClient, load_env

def parse_ids(s: str):
    s = (s or "").strip()
    if not s:
        return []
    return [int(x.strip()) for x in s.split(",") if x.strip().isdigit()]

def extract_invalid_author_ids(err_text: str):
    return sorted({int(x) for x in re.findall(r'Invalid pk "(\d+)"', err_text)})

def normalize_title(title: str, max_len: int = 255) -> str:
    title = (title or "").strip()
    if len(title) <= max_len:
        return title
    return title[:max_len].rstrip()

def is_title_length_error(err_text: str) -> bool:
    t = (err_text or "").lower()
    return "title" in t and "at most 255 characters" in t

def is_journal_required_error(err_text: str) -> bool:
    t = (err_text or "").lower()
    return "journal" in t and "required" in t


def extract_year(text: str):
    m = re.search(r"\b(19|20)\d{2}\b", text or "")
    return int(m.group(0)) if m else None


def infer_journal_from_line(doi: str, line: str) -> str:
    text = " ".join((line or "").split())
    m = re.search(r"\bIn\s+(.+?)(?:,\s*(?:19|20)\d{2}\b|\. https?://doi\.org/|https?://doi\.org/)", text, re.I)
    if m:
        venue = m.group(1).strip(" ,.;")
        if venue:
            return venue

    doi_upper = (doi or "").upper()
    prefix_map = [
        ("10.1109/", "IEEE Conference Proceedings"),
        ("10.23919/", "IEEE Conference Proceedings"),
        ("10.1115/", "ASME Conference Proceedings"),
        ("10.1117/", "SPIE Proceedings"),
        ("10.1364/", "Optica Conference Proceedings"),
        ("10.15530/", "Conference Proceedings"),
        ("10.2118/", "Conference Proceedings"),
    ]
    for prefix, fallback in prefix_map:
        if doi_upper.startswith(prefix):
            return fallback
    return "Conference Proceedings"


def create_metadata_with_title_fallback(client: NemoClient, doi: str, title: str, line: str = ""):
    payload_meta = {
        "doi": doi,
        "title": title,
        "journal": "",
        "bibtex": "",
        "json_metadata": "{}",
        "year": extract_year(line),
        "month": None,
        "image_url": None,
        "status": None,
        "decision_time": None,
    }
    try:
        return client.post("publications/publication_metadata", payload_meta)
    except requests.HTTPError as e:
        err_text = str(e)
        if is_journal_required_error(err_text):
            payload_meta["journal"] = infer_journal_from_line(doi, line)
            return client.post("publications/publication_metadata", payload_meta)
        if not is_title_length_error(err_text):
            raise
        payload_meta["title"] = doi
        payload_meta["journal"] = payload_meta["journal"] or "Unknown"
        return client.post("publications/publication_metadata", payload_meta)

def main():
    load_dotenv()
    env = load_env()
    client = NemoClient(env["api_root"], env["token"])
    creator_id = int(env["creator_id"])

    queue_path = os.environ.get("QUEUE", os.path.join("outputs", "batch_queue.csv"))
    cap = int(os.environ.get("CAP", "50"))  # default test cap = 50
    log_path = os.path.join("outputs", "upload_log.jsonl")
    os.makedirs("outputs", exist_ok=True)

    df = pd.read_csv(queue_path)
    df = df[df["status"].isin(["READY"])].copy()

    print(f"Uploading up to {cap} publications from {queue_path} (status=READY).")
    print(f"Logging to {log_path}")

    ok = 0
    err = 0
    skip = 0

    with open(log_path, "a", encoding="utf-8") as logf:
        for idx, row in enumerate(df.itertuples(index=False), start=1):
            if idx > cap:
                break

            doi = str(row.doi).strip().upper()
            internal_ids = parse_ids(str(row.internal_author_ids))

            try:
                existing = client.find_metadata_by_doi(doi)
                if existing:
                    metadata_id = int(existing["id"])
                    action_meta = "reuse_metadata"
                else:
                    title = normalize_title(str(row.title_docx))
                    source_line = str(getattr(row, "line", "") or "")
                    created = create_metadata_with_title_fallback(client, doi, title, source_line)
                    if isinstance(created, list) and created:
                        created = created[0]
                    metadata_id = int(created["id"])
                    action_meta = "create_metadata"

                existing_data = client.find_publication_data(metadata_id, creator_id)
                if existing_data:
                    skip += 1
                    logf.write(json.dumps({
                        "doi": doi,
                        "metadata_id": metadata_id,
                        "internal_authors": internal_ids,
                        "meta_action": action_meta,
                        "data_action": "skip_existing_publication_data",
                        "result": "skipped_duplicate",
                        "existing_publication_data_id": existing_data.get("id"),
                    }) + "\n")
                    print(f"[SKIP] {doi} metadata={metadata_id} publication_data exists id={existing_data.get('id')}")
                    time.sleep(0.3)
                    continue

                payload_data = {
                    "creator": creator_id,
                    "metadata": metadata_id,
                    "authors": internal_ids,
                    "tools": [],
                    "projects": [],
                }
                authors_for_upload = list(internal_ids)
                while True:
                    payload_data["authors"] = authors_for_upload
                    try:
                        created_data = client.post("publications/publication_data", payload_data)
                        break
                    except requests.HTTPError as e:
                        err_text = str(e)
                        invalid_ids = extract_invalid_author_ids(err_text)
                        if not invalid_ids:
                            raise
                        authors_for_upload = [a for a in authors_for_upload if a not in invalid_ids]
                        if not authors_for_upload:
                            raise

                ok += 1
                logf.write(json.dumps({
                    "doi": doi,
                    "metadata_id": metadata_id,
                    "internal_authors": internal_ids,
                    "uploaded_authors": authors_for_upload,
                    "meta_action": action_meta,
                    "data_action": "create_publication_data",
                    "result": "ok",
                    "response_publication_data": created_data,
                }) + "\n")
                if authors_for_upload != internal_ids:
                    print(f"[OK] {doi} metadata={metadata_id} authors={authors_for_upload} (dropped invalid IDs)")
                else:
                    print(f"[OK] {doi} metadata={metadata_id} authors={internal_ids}")

            except Exception as e:
                err += 1
                logf.write(json.dumps({
                    "doi": doi,
                    "internal_authors": internal_ids,
                    "result": "error",
                    "error": str(e),
                }) + "\n")
                print(f"[ERR] {doi}: {e}")

            time.sleep(0.3)

    print(f"Done. OK={ok} SKIP={skip} ERR={err}")

if __name__ == "__main__":
    main()
