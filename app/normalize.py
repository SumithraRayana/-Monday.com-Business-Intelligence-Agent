"""
Normalization layer: turns messy Monday board data into clean, typed records.

Handles: inconsistent date formats (incl. Excel serials, "5th Aug 2025",
"08/05/25"), currency strings ("₹1,20,000", "$1.2M", "3.5 lakh", "250k"),
inconsistent categorical labels ("closed won" / "Closed-Won " / "WON"),
whitespace/case noise, and missing values — while producing a per-column
data-quality report so caveats can be surfaced to the user honestly.
"""
from __future__ import annotations

import difflib
import re
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any, Optional

from dateutil import parser as dateparser

# --------------------------------------------------------------------------- #
# Scalars
# --------------------------------------------------------------------------- #

_ORDINAL = re.compile(r"(\d+)(st|nd|rd|th)\b", re.I)
_MONEY_JUNK = re.compile(r"[₹$€£,\s]|(?:inr|usd|rs\.?)", re.I)
_MULTIPLIERS = [
    (re.compile(r"(cr|crore)s?\b", re.I), 10_000_000),
    (re.compile(r"(lakh|lac)s?\b", re.I), 100_000),
    (re.compile(r"m(n|illion)?\b", re.I), 1_000_000),
    (re.compile(r"k\b", re.I), 1_000),
]


def parse_number(value: Any) -> Optional[float]:
    """'₹1,20,000' → 120000.0; '$1.2M' → 1200000.0; '250k' → 250000.0; junk → None."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    if not s or s.lower() in {"na", "n/a", "none", "null", "-", "tbd", "?"}:
        return None
    mult = 1.0
    for pattern, factor in _MULTIPLIERS:
        if pattern.search(s):
            mult = factor
            s = pattern.sub("", s)
            break
    s = _MONEY_JUNK.sub("", s)
    s = s.replace("(", "-").replace(")", "")  # accounting negatives
    try:
        return float(s) * mult
    except ValueError:
        m = re.search(r"-?\d+(?:\.\d+)?", s)
        return float(m.group()) * mult if m else None


def parse_date(value: Any) -> Optional[datetime]:
    """Best-effort date parsing across the formats real spreadsheets contain."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, (int, float)):
        # Excel serial dates (1900 system) — plausible window only.
        if 20000 < float(value) < 60000:
            return datetime(1899, 12, 30) + timedelta(days=float(value))
        return None
    s = str(value).strip()
    if not s or s.lower() in {"na", "n/a", "none", "null", "-", "tbd", "?", "pending"}:
        return None
    s = _ORDINAL.sub(r"\1", s)  # "5th Aug" → "5 Aug"
    # ISO dates first — dayfirst heuristics must not touch YYYY-MM-DD.
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        try:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    # Numeric-only strings that look like Excel serials
    if re.fullmatch(r"\d{5}", s):
        return parse_date(int(s))
    for dayfirst in (True, False):  # Indian sheets are usually DD/MM first
        try:
            return dateparser.parse(s, dayfirst=dayfirst, fuzzy=True)
        except (ValueError, OverflowError):
            continue
    return None


def clean_text(value: Any) -> Optional[str]:
    if value is None:
        return None
    s = re.sub(r"\s+", " ", str(value)).strip()
    if not s or s.lower() in {"na", "n/a", "none", "null", "-", "?"}:
        return None
    return s


def canonical_key(value: str) -> str:
    """Normalize a label for comparison: casefold, drop punctuation/spaces."""
    return re.sub(r"[^a-z0-9]", "", value.casefold())


class CanonicalMapper:
    """Maps noisy variants ('closed won', 'Closed-Won ', 'WON') onto one canonical label.

    First value seen (title-cased) becomes canonical; later values fuzzy-match
    against known keys with difflib.
    """

    def __init__(self, cutoff: float = 0.88):
        self.cutoff = cutoff
        self._canon: dict[str, str] = {}

    def map(self, value: Optional[str]) -> Optional[str]:
        value = clean_text(value)
        if value is None:
            return None
        key = canonical_key(value)
        if not key:
            return None
        if key in self._canon:
            return self._canon[key]
        match = difflib.get_close_matches(key, self._canon.keys(), n=1, cutoff=self.cutoff)
        if match:
            self._canon[key] = self._canon[match[0]]
        else:
            self._canon[key] = value.title() if not value.isupper() or len(value) > 4 else value.title()
        return self._canon[key]

    @property
    def values(self) -> list[str]:
        return sorted(set(self._canon.values()))


_COMPANY_SUFFIX = re.compile(
    r"\b(pvt|private|ltd|limited|llp|inc|corp|corporation|co|company|technologies|tech|solutions|group)\b\.?",
    re.I,
)


def company_key(name: Optional[str]) -> Optional[str]:
    """Join key for matching client names across boards ('Acme Pvt Ltd.' ~ 'ACME')."""
    name = clean_text(name)
    if not name:
        return None
    return canonical_key(_COMPANY_SUFFIX.sub("", name)) or None


# --------------------------------------------------------------------------- #
# Board normalization
# --------------------------------------------------------------------------- #

DATE_HINTS = ("date", "created", "closed", "close", "due", "start", "end", "deadline", "completion")
NUMBER_HINTS = ("value", "amount", "revenue", "price", "cost", "budget", "probability", "qty", "quantity", "hours")
CATEGORY_HINTS = ("status", "stage", "sector", "industry", "priority", "type", "owner", "region", "source", "category")


def infer_kind(col_title: str, col_type: str) -> str:
    t = col_title.lower()
    if col_type == "date" or any(h in t for h in DATE_HINTS):
        return "date"
    if col_type == "numbers" or any(h in t for h in NUMBER_HINTS):
        return "number"
    if col_type in ("status", "dropdown") or any(h in t for h in CATEGORY_HINTS):
        return "category"
    return "text"


def slug(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", title.casefold()).strip("_") or "col"


def normalize_board(board: dict, items: list[dict], raw_value_fn) -> dict:
    """
    Returns:
      records:  list[dict]  — clean, typed rows (dates ISO, numbers float, labels canonical)
      schema:   {slug: {"title", "kind", "sample_values"}}
      quality:  per-column missing/unparseable counts + duplicate rows + overall notes
    """
    columns = board.get("columns") or []
    col_meta = {c["id"]: {"title": c["title"], "slug": slug(c["title"]), "kind": infer_kind(c["title"], c["type"])} for c in columns}
    mappers: dict[str, CanonicalMapper] = defaultdict(CanonicalMapper)

    records: list[dict] = []
    missing: dict[str, int] = defaultdict(int)
    unparseable: dict[str, int] = defaultdict(int)

    for item in items:
        row: dict[str, Any] = {"item_name": clean_text(item.get("name")), "group": (item.get("group") or {}).get("title")}
        for cv in item.get("column_values") or []:
            meta = col_meta.get(cv.get("id"))
            if not meta:
                continue
            key, kind = meta["slug"], meta["kind"]
            raw = raw_value_fn(cv)
            if raw in (None, ""):
                missing[key] += 1
                row[key] = None
                continue
            if kind == "date":
                parsed = parse_date(raw)
                if parsed is None:
                    unparseable[key] += 1
                row[key] = parsed.date().isoformat() if parsed else None
                row[f"{key}_raw"] = clean_text(raw)
            elif kind == "number":
                parsed_n = parse_number(raw)
                if parsed_n is None:
                    unparseable[key] += 1
                row[key] = parsed_n
            elif kind == "category":
                row[key] = mappers[key].map(str(raw))
            else:
                row[key] = clean_text(raw)
        records.append(row)

    n = len(records) or 1
    # duplicates by item_name
    seen: dict[str, int] = defaultdict(int)
    for r in records:
        if r.get("item_name"):
            seen[canonical_key(r["item_name"])] += 1
    dupes = sum(c - 1 for c in seen.values() if c > 1)

    schema = {
        m["slug"]: {
            "title": m["title"],
            "kind": m["kind"],
            "values": mappers[m["slug"]].values[:15] if m["kind"] == "category" else None,
        }
        for m in col_meta.values()
    }
    quality = {
        "rows": len(records),
        "duplicate_names": dupes,
        "columns": {
            k: {
                "missing_pct": round(100 * missing.get(k, 0) / n, 1),
                "unparseable": unparseable.get(k, 0),
            }
            for k in schema
        },
        "notes": _quality_notes(schema, missing, unparseable, n, dupes),
    }
    return {"records": records, "schema": schema, "quality": quality}


def _quality_notes(schema, missing, unparseable, n, dupes) -> list[str]:
    notes = []
    for k, meta in schema.items():
        pct = 100 * missing.get(k, 0) / n
        if pct >= 20:
            notes.append(f"'{meta['title']}' is missing in {pct:.0f}% of rows — metrics using it exclude those rows.")
        if unparseable.get(k, 0):
            notes.append(f"{unparseable[k]} value(s) in '{meta['title']}' couldn't be parsed and were treated as blank.")
    if dupes:
        notes.append(f"{dupes} row(s) look like duplicates by name — counts may be slightly inflated.")
    return notes
