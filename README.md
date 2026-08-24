# NEMO Publication Batch

Batch-import publications into NEMO from a DOCX bibliography while simultaneously creating inferences for tool usage by scraping the publication and parsing it into Markdown using its DOI.

Optionally, you may also import existing publications from NEMO to run a quick data sanitization of any markup tags and merge the publication data set with the given bibliography.

## What This Does

1. Extract publication lines from `data/publications.docx`
2. Optionally, extracts the publication information already uploaded from NEMO (using `NEMO_API_ROOT`)
3. Build a download queue for the publication data, downloads each PDF (Unpaywall API or cURL impersonating a Chrome session), and converts it to Markdown with Docling
4. Runs each publication PDF through AI for evidence-based inferencing on which tools on NEMO were used in the paper (reading from `data/nemo_tools.csv` and `prompts/inference.md`)
5. Build an upload queue by matching author names to lab member IDs from `data/nemo_users.csv` and merging/preparing the data
6. Upload `READY` rows to NEMO API

## Project Structure

- `scripts/01_extract_docx.py`: Extract DOI/title/authors from DOCX
- `scripts/02_extract_nemo.py`: Fetches DOIs/titles/authors from NEMO & sanitizes the data (optional but recommended)
- `scripts/03_download_and_convert.py`: Downloads each publication as a PDF, then converts it to Markdown
  - `scripts/03.1_download_assist.py`: Optionally, manually downloads the remaining publications in the browser using the Chrome DevTools Protocol
  - `scripts/03.2_verify_doi_match.py`: Optionally, verify that the downloaded publications match the DOI in question
- `scripts/04_infer_tools.py`: Runs AI tool inferencing
- `scripts/05_filter_inferences.py`: Filters redundant or unverifiable inferences during post-processing (optional but recommended)
- `scripts/06_build_queue.py`: Build `outputs/batch_queue.csv`
- `scripts/07_upload.py`: Upload publications to NEMO
- `scripts/lib/`: Parsing, matching, and API helpers
- `prompts/inference.md`: Prompt sent to the AI model when inferencing from the publication
- `prompts/resolution.md`: Prompt sent to the AI model when resolving tool descriptions to their NEMO IDs

## Requirements

- Python 3.10+
- NEMO API token and creator user ID
- OpenAI-compatible API token
- CSVs of the tools and users on NEMO
- Publication bibliography

Install dependencies:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Environment Variables

Create `.env`:

```bash
NEMO_API_ROOT=https://nemo-dev.stanford.edu/api
NEMO_TOKEN=your_token_here
NEMO_CREATOR_ID=your_creator_id

AI_API_URL=https://aiapi-dev.stanford.edu/v1/chat/completions
AI_API_KEY=your_ai_api_key_here
AI_MODEL=gpt-4o
```

## Input Files

Put these files in `data/`:

- `publications.docx`
- `nemo_users.csv`
  - Header expected as `id,username,email,first_name,last_name,...`
- `nemo_tools.csv`
  - Header is expected as `Tool name,"Description ...",...`
- `snf_guide_full_names.csv` (optional) Additional context for the tools

## Run End-to-End

```bash
source .venv/bin/activate

python scripts/01_extract_docx.py
python scripts/02_extract_nemo.py         # recommended but optional for cross-referencing with existing NEMO data
python scripts/03_download_and_convert.py
python scripts/03.1_download_assist.py    # optional
python scripts/03.2_verify_doi_match.py   # optional
python scripts/04_infer_tools.py
python scripts/05_filter_inferences.py    # recommended but optional for dropping redundant inferences
python scripts/06_build_queue.py
CAP=50 python scripts/07_upload.py
```

`DOWNLOAD_WORKERS` controls concurrency directly (defaults to 10 under `FAST=1`, 1 otherwise) if you want to tune it separately, e.g. `FAST=1 DOWNLOAD_WORKERS=20 ...`. FAST mode is not recommended as your default for a full unattended crawl.

## Outputs

- `outputs/publications/<DOI>.pdf`
- `outputs/publications/md/<DOI>.md`
- `outputs/extracted_publications.csv`
- `outputs/batch_queue.csv`
- `outputs/upload_log.jsonl`
- `outputs/doi_resolve_cache.json`
- `outputs/unpaywall_cache.json`
- `outputs/download_state.json`
- `outputs/failed_downloads.csv`
- `outputs/live_tools_cache.json` (if running across environments)
- `outputs/doi_mismatch_report.csv` (if running `scripts/03.2_verify_doi_match.py`)

## Notes

- Queue status:
  - `READY`: has at least one matched internal author ID
  - `NO_INTERNAL_AUTHORS`: no internal author match
  - `NO_TOOLS`: no tools
- Upload script retries `publication_data` by dropping invalid author or tool IDs returned by NEMO.
- For metadata title-length errors (255-char limit), upload retries metadata creation with a safe short title.
- Some publications may not download successfully due to bot restrictions. If this is the case, please try downloading them manually.

## Contributors

- Alexander Denton
- Myint Myat Aung
- Nicole Shimamoto
- Ghazan Baloch
