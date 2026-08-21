"""Generic AI provider config for tool inferencing. Defaults to Stanford's
AI gateway (an OpenAI-compatible /chat/completions endpoint); overridable
via env vars to point at OpenAI, DeepSeek, or another compatible gateway.
"""

import copy
import json
import os
import re
import time

import requests
from dotenv import load_dotenv
from pydantic import BaseModel

load_dotenv()

AI_API_KEY = os.environ.get("AI_API_KEY", "")
AI_API_URL = os.environ.get("AI_API_URL", "https://aiapi-prod.stanford.edu/v1/chat/completions")
AI_MODEL = os.environ.get("AI_MODEL", "gpt-4o")

AI_USE_JSON_SCHEMA = os.environ.get("AI_USE_JSON_SCHEMA", "true").strip().lower() not in ("0", "false", "no")

MAX_RETRIES = 3
RETRY_BACKOFF_SECONDS = 5


def default_ai_api_callback(payload: dict) -> str:
    """POST to an OpenAI-compatible /chat/completions endpoint, return the
    model's raw text reply. For a different API shape, write a replacement
    with this signature and point AI_API_CALLBACK at it."""
    headers = {"Authorization": f"Bearer {AI_API_KEY}", "Content-Type": "application/json"}
    response = requests.post(AI_API_URL, headers=headers, json=payload, timeout=120)
    response.raise_for_status()
    return response.json()["choices"][0]["message"]["content"]


AI_API_CALLBACK = default_ai_api_callback


def build_strict_schema(model: type) -> dict:
    """Convert a Pydantic model into an OpenAI strict JSON Schema: every
    object gets additionalProperties: false and a full `required` list."""
    schema = model.model_json_schema()

    def _strictify(node: dict):
        if not isinstance(node, dict):
            return
        if node.get("type") == "object" and "properties" in node:
            node["additionalProperties"] = False
            node["required"] = list(node["properties"].keys())
            for prop in node["properties"].values():
                _strictify(prop)
        if node.get("type") == "array" and "items" in node:
            _strictify(node["items"])
        for key in ("$defs", "definitions"):
            if key in node:
                for sub in node[key].values():
                    _strictify(sub)

    strict_schema = copy.deepcopy(schema)
    _strictify(strict_schema)
    return strict_schema


def parse_json_response(raw_content: str) -> dict:
    """Handle models that wrap JSON in ```json fences despite instructions not to."""
    text = raw_content.strip()
    fence_match = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.DOTALL)
    if fence_match:
        text = fence_match.group(1)
    return json.loads(text)


def call_llm(system_prompt: str, user_prompt: str, response_model: type[BaseModel]) -> BaseModel:
    """Call the configured AI provider and validate the reply against
    response_model, retrying on any failure (bad JSON, schema mismatch,
    network error, etc)."""
    payload = {
        "model": AI_MODEL,
        "temperature": 0,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    if AI_USE_JSON_SCHEMA:
        payload["response_format"] = {
            "type": "json_schema",
            "json_schema": {
                "name": response_model.__name__.lower(),
                "strict": True,
                "schema": build_strict_schema(response_model),
            },
        }

    last_error = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            content = AI_API_CALLBACK(payload)
            data = parse_json_response(content)
            return response_model.model_validate(data)
        except Exception as exc:
            # Broad on purpose - AI_API_CALLBACK is a pluggable seam and a
            # custom callback can raise whatever error type its SDK uses.
            last_error = exc
            if attempt < MAX_RETRIES:
                time.sleep(RETRY_BACKOFF_SECONDS * attempt)

    raise RuntimeError(f"All {MAX_RETRIES} AI API attempts failed") from last_error
