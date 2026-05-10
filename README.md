# Nemo Publication Batch

Batch-import publications into NEMO from a DOCX bibliography.

## What This Does

1. Extract publication lines from `data/publications.docx`
2. Build an upload queue by matching author names to lab member IDs from `data/nemo_users.csv`
3. Upload `READY` rows to NEMO API

## Project Structure

- `scripts/01_extract_docx.py`: Extract DOI/title/authors from DOCX
- `scripts/02_build_queue.py`: Build `outputs/batch_queue.csv`
- `scripts/03_upload.py`: Upload publications to NEMO
- `scripts/lib/`: Parsing, matching, and API helpers

## Requirements

- Python 3.10+
- NEMO API token and creator ID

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
```

## Input Files

Put these files in `data/`:

- `publications.docx`
- `nemo_users.csv`

## Run End-to-End

```bash
source .venv/bin/activate
python scripts/01_extract_docx.py
python scripts/02_build_queue.py
CAP=50 python scripts/03_upload.py
```

## Outputs

- `outputs/extracted_publications.csv`
- `outputs/batch_queue.csv`
- `outputs/upload_log.jsonl`

## Notes

- Queue status:
  - `READY`: has at least one matched internal author ID
  - `NO_INTERNAL_AUTHORS`: no internal author match
- Upload script retries `publication_data` by dropping invalid author IDs returned by NEMO.
- For metadata title-length errors (255-char limit), upload retries metadata creation with a safe short title.

## Contributors

- Alexander Denton
- Myint Myat Aung
- Nicole Shimamoto
