"""
Monday.com GraphQL API client.

Read-only. Discovers boards + columns dynamically (nothing is hardcoded to the
sample CSVs) and pages through items with cursor-based items_page pagination.
Retries transient failures (429 / 5xx / complexity budget) with backoff.
"""
from __future__ import annotations

import json
import os
import time
import logging
from typing import Any, Optional

import requests

log = logging.getLogger("monday")

API_URL = "https://api.monday.com/v2"
API_VERSION = "2024-10"
PAGE_SIZE = 100
MAX_RETRIES = 5


class MondayError(RuntimeError):
    """Raised when the Monday API returns an error we can't recover from."""


def _token() -> str:
    token = os.environ.get("MONDAY_API_TOKEN", "").strip()
    if not token:
        raise MondayError(
            "MONDAY_API_TOKEN is not set. Create a token under "
            "monday.com → Avatar → Developers → My access tokens."
        )
    return token


def gql(query: str, variables: Optional[dict] = None) -> dict:
    """POST a GraphQL query with retry/backoff. Returns the `data` payload."""
    payload = {"query": query, "variables": variables or {}}
    last_err: Any = None
    for attempt in range(MAX_RETRIES):
        try:
            resp = requests.post(
                API_URL,
                json=payload,
                headers={
                    "Authorization": _token(),
                    "API-Version": API_VERSION,
                    "Content-Type": "application/json",
                },
                timeout=30,
            )
        except requests.RequestException as exc:
            last_err = exc
            time.sleep(2**attempt)
            continue

        if resp.status_code == 401:
            raise MondayError("Monday rejected the API token (401). Check MONDAY_API_TOKEN.")
        if resp.status_code in (429, 500, 502, 503, 504):
            wait = int(resp.headers.get("Retry-After", 2**attempt))
            log.warning("Monday API %s — retrying in %ss", resp.status_code, wait)
            time.sleep(wait)
            last_err = f"HTTP {resp.status_code}"
            continue

        body = resp.json()
        if "errors" in body:
            msg = "; ".join(e.get("message", "?") for e in body["errors"])
            # Complexity budget exhausted → wait for reset and retry.
            if "complexity" in msg.lower():
                time.sleep(15)
                last_err = msg
                continue
            raise MondayError(f"Monday GraphQL error: {msg}")
        return body.get("data", {})

    raise MondayError(f"Monday API unreachable after {MAX_RETRIES} attempts ({last_err}).")


# --------------------------------------------------------------------------- #
# Discovery
# --------------------------------------------------------------------------- #

def list_boards(limit: int = 50) -> list[dict]:
    data = gql(
        """
        query ($limit: Int!) {
          boards(limit: $limit, order_by: created_at) {
            id name state items_count
            columns { id title type }
          }
        }
        """,
        {"limit": limit},
    )
    return [b for b in (data.get("boards") or []) if b and b.get("state") == "active"]


def resolve_board(name_hint: str, env_var: str) -> Optional[dict]:
    """Find a board by env-var ID first, then by fuzzy name match."""
    boards = list_boards()
    env_id = os.environ.get(env_var, "").strip()
    if env_id:
        for b in boards:
            if str(b["id"]) == env_id:
                return b
    hint = name_hint.lower().replace("_", " ")
    for b in boards:
        if hint in (b["name"] or "").lower().replace("_", " "):
            return b
    # loose token match, e.g. "Deal funnel Data" ~ "deals"
    tokens = set(hint.split())
    for b in boards:
        if tokens & set((b["name"] or "").lower().replace("_", " ").split()):
            return b
    return None


# --------------------------------------------------------------------------- #
# Items
# --------------------------------------------------------------------------- #

_ITEMS_QUERY = """
query ($board: [ID!], $cursor: String, $page: Int!) {
  boards(ids: $board) {
    items_page(limit: $page, cursor: $cursor) {
      cursor
      items {
        id name group { title }
        column_values { id text value type }
      }
    }
  }
}
"""


def fetch_all_items(board_id: str | int) -> list[dict]:
    """Fetch every item on a board (cursor pagination)."""
    items: list[dict] = []
    cursor: Optional[str] = None
    while True:
        data = gql(_ITEMS_QUERY, {"board": [str(board_id)], "cursor": cursor, "page": PAGE_SIZE})
        boards = data.get("boards") or []
        if not boards:
            break
        page = boards[0].get("items_page") or {}
        items.extend(page.get("items") or [])
        cursor = page.get("cursor")
        if not cursor:
            break
    log.info("Fetched %d items from board %s", len(items), board_id)
    return items


def raw_value(cv: dict) -> Any:
    """Best raw value for a Monday column_value: parsed JSON `value` if useful, else `text`."""
    text = (cv.get("text") or "").strip()
    val = cv.get("value")
    if val:
        try:
            parsed = json.loads(val)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, dict):
            for key in ("date", "number", "text", "label"):
                if parsed.get(key) not in (None, ""):
                    return parsed[key]
    return text or None
