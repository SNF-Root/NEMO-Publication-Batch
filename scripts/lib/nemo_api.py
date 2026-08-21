# scripts/lib/nemo_api.py

import os
from typing import Any, Dict, Optional, Union

import requests


JsonType = Union[Dict[str, Any], list, str, int, float, bool, None]


class NemoClient:
    def __init__(self, api_root: str, token: str, timeout: int = 30):
        self.api_root = api_root.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({"Authorization": f"Token {token}"})
        self.timeout = timeout

    def _url(self, path: str) -> str:
        path = path.strip().lstrip("/")
        if path.startswith("http://") or path.startswith("https://"):
            return path
        return f"{self.api_root}/{path}/"

    def _raise_for_status_with_body(self, r: requests.Response) -> None:
        """Like r.raise_for_status(), but includes the response body, which
        is critical for debugging 400s in NEMO."""
        if r.ok:
            return
        try:
            body = r.json()
        except Exception:
            body = (r.text or "").strip()
            if len(body) > 2000:
                body = body[:2000] + "…(truncated)"
        raise requests.HTTPError(
            f"{r.status_code} {r.reason} for {r.url}\nResponse: {body}",
            response=r,
        )

    def get(self, path: str, params: Optional[Dict[str, Any]] = None) -> JsonType:
        r = self.session.get(self._url(path), params=params, timeout=self.timeout)
        self._raise_for_status_with_body(r)
        try:
            return r.json()
        except Exception:
            return (r.text or "").strip()

    def post(self, path: str, payload: Dict[str, Any]) -> JsonType:
        r = self.session.post(
            self._url(path),
            json=payload,
            headers={"Content-Type": "application/json"},
            timeout=self.timeout,
        )
        self._raise_for_status_with_body(r)
        try:
            return r.json()
        except Exception:
            return (r.text or "").strip()

    def patch(self, path: str, payload: Dict[str, Any]) -> JsonType:
        r = self.session.patch(
            self._url(path),
            json=payload,
            headers={"Content-Type": "application/json"},
            timeout=self.timeout,
        )
        self._raise_for_status_with_body(r)
        try:
            return r.json()
        except Exception:
            return (r.text or "").strip()

    def list_tools(self) -> list:
        """Full contents of /tools/: id, name, _description, visible,
        category, etc. Authoritative source for tool_id resolution."""
        results: list = []
        path = "tools"
        while path:
            data = self.get(path)
            if isinstance(data, dict) and "results" in data:
                results.extend(data["results"])
                path = data.get("next")
            elif isinstance(data, list):
                results.extend(data)
                path = None
            else:
                path = None
        return results

    def find_metadata_by_doi(self, doi: str) -> Optional[Dict[str, Any]]:
        """Looks up an existing publication_metadata entry by DOI. Scans the
        first page only."""
        doi_upper = doi.strip().upper()
        data = self.get("publications/publication_metadata")

        if isinstance(data, dict) and "results" in data:
            results = data["results"]
        elif isinstance(data, list):
            results = data
        else:
            return None

        for item in results:
            if str(item.get("doi", "")).strip().upper() == doi_upper:
                return item
        return None

    def list_publications(self) -> list:
        """Full contents of publications/publications: doi, title, journal,
        authors (internal ids), tools (internal ids), projects."""
        results: list = []
        path = "publications/publications"
        while path:
            data = self.get(path)
            if isinstance(data, dict) and "results" in data:
                results.extend(data["results"])
                path = data.get("next")
            elif isinstance(data, list):
                results.extend(data)
                path = None
            else:
                path = None
        return results

    def find_publication_data(self, metadata_id: int, creator_id: int) -> Optional[Dict[str, Any]]:
        """Looks up an existing publication_data entry by (metadata, creator).
        Scans the first page only."""
        data = self.get("publications/publication_data")

        if isinstance(data, dict) and "results" in data:
            results = data["results"]
        elif isinstance(data, list):
            results = data
        else:
            return None

        for item in results:
            if int(item.get("metadata", -1)) == metadata_id and int(item.get("creator", -1)) == creator_id:
                return item
        return None


def load_env() -> Dict[str, str]:
    api_root = os.environ.get("NEMO_API_ROOT", "").strip()
    token = os.environ.get("NEMO_TOKEN", "").strip()
    creator = os.environ.get("NEMO_CREATOR_ID", "").strip()

    if not api_root:
        raise ValueError("Missing NEMO_API_ROOT in environment")
    if not token:
        raise ValueError("Missing NEMO_TOKEN in environment")
    if not creator or not creator.isdigit():
        raise ValueError("Missing or non-integer NEMO_CREATOR_ID in environment")

    return {"api_root": api_root, "token": token, "creator_id": creator}
