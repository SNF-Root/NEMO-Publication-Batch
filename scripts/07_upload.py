import json
import os
import re
import time
import pandas as pd
import requests
from dotenv import load_dotenv
from lib.nemo_api import NemoClient, load_env
from lib.sanitize import strip_markup

def parse_ids(s: str):
    out = []
    for tok in str(s or "").split(","):
        tok = tok.strip()
        if not tok or tok.lower() == "nan":
            continue
        try:
            out.append(int(float(tok)))
        except ValueError:
            continue
    return out

def extract_invalid_pks(err_text: str):
    return sorted({int(x) for x in re.findall(r'Invalid pk "(\d+)"', err_text)})

ALLOW_EMPTY_AUTHORS = os.environ.get("ALLOW_EMPTY_AUTHORS", "").strip().lower() not in ("", "0", "false", "no")

_MARKUP_RE = re.compile(r"<[^>]+>|\$\\less\$|\$\\greater\$|\$\\upchi\$")

def title_has_markup(title: str) -> bool:
    return bool(_MARKUP_RE.search(title or ""))

def resolve_title_patch(existing_title: str, candidate_title: str, doi: str):
    existing_title = (existing_title or "").strip()
    candidate_title = (candidate_title or "").strip()
    if not candidate_title:
        return None
    if not existing_title or existing_title.upper() == doi.strip().upper():
        return candidate_title
    if title_has_markup(existing_title):
        cleaned_existing = strip_markup(existing_title)
        if cleaned_existing and cleaned_existing.lower() == candidate_title.lower():
            return candidate_title
    return None

def upsert_publication_data(client: NemoClient, method: str, path: str, payload: dict):
    authors = list(payload["authors"])
    tools = list(payload["tools"])
    while True:
        payload["authors"] = authors
        payload["tools"] = tools
        try:
            response = client.post(path, payload) if method == "post" else client.patch(path, payload)
            return response, authors, tools
        except requests.HTTPError as e:
            invalid_ids = extract_invalid_pks(str(e))
            if not invalid_ids:
                raise
            authors = [a for a in authors if a not in invalid_ids]
            tools = [t for t in tools if t not in invalid_ids]
            if not authors and not ALLOW_EMPTY_AUTHORS:
                raise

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
    cap = int(os.environ.get("CAP", "50"))
    log_path = os.path.join("outputs", "upload_log.jsonl")
    os.makedirs("outputs", exist_ok=True)

    df = pd.read_csv(queue_path).fillna("")
    df = df[df["status"].isin(["READY"])].copy()

    print(f"Uploading up to {cap} publications from {queue_path} (status=READY).")
    print(f"Logging to {log_path}")

    created_count = 0
    merged_count = 0
    err = 0
    skip = 0

    with open(log_path, "a", encoding="utf-8") as logf:
        for idx, row in enumerate(df.itertuples(index=False), start=1):
            if idx > cap:
                break

            doi = str(row.doi).strip().upper()
            internal_ids = parse_ids(str(row.internal_author_ids))
            tool_ids = parse_ids(str(getattr(row, "tool_ids", "")))
            candidate_title = normalize_title(str(row.title_docx))

            try:
                existing = client.find_metadata_by_doi(doi)
                if existing:
                    metadata_id = int(existing["id"])
                    action_meta = "reuse_metadata"
                    title_patch = resolve_title_patch(str(existing.get("title", "")), candidate_title, doi)
                    if title_patch:
                        client.patch(f"publications/publication_metadata/{metadata_id}", {"title": title_patch})
                        action_meta = "reuse_metadata+title_fixed"
                else:
                    source_line = str(getattr(row, "line", "") or "")
                    created = create_metadata_with_title_fallback(client, doi, candidate_title, source_line)
                    if isinstance(created, list) and created:
                        created = created[0]
                    metadata_id = int(created["id"])
                    action_meta = "create_metadata"

                existing_data = client.find_publication_data(metadata_id, creator_id)
                if existing_data:
                    existing_authors = {int(a) for a in (existing_data.get("authors") or [])}
                    existing_tools = {int(t) for t in (existing_data.get("tools") or [])}
                    added_authors = sorted(set(internal_ids) - existing_authors)
                    added_tools = sorted(set(tool_ids) - existing_tools)

                    if not added_authors and not added_tools:
                        skip += 1
                        logf.write(json.dumps({
                            "doi": doi,
                            "metadata_id": metadata_id,
                            "meta_action": action_meta,
                            "data_action": "no_new_authors_or_tools",
                            "result": "skipped_no_changes",
                            "existing_publication_data_id": existing_data.get("id"),
                        }) + "\n")
                        print(f"[SKIP] {doi} metadata={metadata_id} publication_data={existing_data.get('id')} already up to date")
                        time.sleep(0.3)
                        continue

                    data_id = existing_data["id"]
                    payload_data = {
                        "creator": existing_data.get("creator", creator_id),
                        "metadata": existing_data.get("metadata", metadata_id),
                        "projects": existing_data.get("projects") or [],
                        "authors": sorted(existing_authors | set(internal_ids)),
                        "tools": sorted(existing_tools | set(tool_ids)),
                    }
                    response, authors_for_upload, tools_for_upload = upsert_publication_data(
                        client, "patch", f"publications/publication_data/{data_id}", payload_data,
                    )

                    merged_count += 1
                    logf.write(json.dumps({
                        "doi": doi,
                        "metadata_id": metadata_id,
                        "publication_data_id": data_id,
                        "existing_authors": sorted(existing_authors),
                        "existing_tools": sorted(existing_tools),
                        "added_authors": added_authors,
                        "added_tools": added_tools,
                        "uploaded_authors": authors_for_upload,
                        "uploaded_tools": tools_for_upload,
                        "meta_action": action_meta,
                        "data_action": "merge_publication_data",
                        "result": "ok",
                        "response_publication_data": response,
                    }) + "\n")
                    merge_note = ""
                    if added_authors and not any(a in authors_for_upload for a in added_authors):
                        merge_note = " (WARNING: all new authors invalid, none merged in)"
                    print(f"[MERGE] {doi} metadata={metadata_id} publication_data={data_id} "
                          f"+authors={added_authors} +tools={added_tools}" + merge_note)
                    time.sleep(0.3)
                    continue

                payload_data = {
                    "creator": creator_id,
                    "metadata": metadata_id,
                    "authors": list(internal_ids),
                    "tools": list(tool_ids),
                    "projects": [],
                }
                created_data, authors_for_upload, tools_for_upload = upsert_publication_data(
                    client, "post", "publications/publication_data", payload_data,
                )

                created_count += 1
                logf.write(json.dumps({
                    "doi": doi,
                    "metadata_id": metadata_id,
                    "internal_authors": internal_ids,
                    "uploaded_authors": authors_for_upload,
                    "tools": tool_ids,
                    "uploaded_tools": tools_for_upload,
                    "meta_action": action_meta,
                    "data_action": "create_publication_data",
                    "result": "ok",
                    "response_publication_data": created_data,
                }) + "\n")
                dropped = authors_for_upload != internal_ids or tools_for_upload != tool_ids
                note = " (dropped invalid IDs)" if dropped else ""
                if internal_ids and not authors_for_upload:
                    note += " (WARNING: all authors invalid, uploaded with none)"
                print(f"[OK] {doi} metadata={metadata_id} authors={authors_for_upload} tools={tools_for_upload}" + note)

            except Exception as e:
                err += 1
                logf.write(json.dumps({
                    "doi": doi,
                    "internal_authors": internal_ids,
                    "tools": tool_ids,
                    "result": "error",
                    "error": str(e),
                }) + "\n")
                print(f"[ERR] {doi}: {e}")

            time.sleep(0.3)

    print(f"Done. CREATED={created_count} MERGED={merged_count} SKIPPED={skip} ERR={err}")

if __name__ == "__main__":
    main()
