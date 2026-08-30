"""
Cached board snapshots + a small structured query engine the agent drives.

The LLM never touches raw GraphQL — it calls run_query() with a JSON spec
(filters / group_by / metrics / date ranges) against normalized records,
which keeps execution deterministic, safe, and easy to explain.
"""
from __future__ import annotations

import time
from datetime import date, datetime
from typing import Any, Optional

import pandas as pd

from . import monday
from .normalize import normalize_board, company_key, canonical_key

CACHE_TTL = 300  # seconds

BOARD_SPECS = {
    "work_orders": {"hint": "work order", "env": "WORK_ORDERS_BOARD_ID"},
    "deals": {"hint": "deal", "env": "DEALS_BOARD_ID"},
}

_cache: dict[str, dict] = {}


class DataError(RuntimeError):
    pass


def get_snapshot(alias: str, force: bool = False) -> dict:
    """{records, schema, quality, board_name, df} for 'deals' | 'work_orders'."""
    if alias not in BOARD_SPECS:
        raise DataError(f"Unknown board '{alias}'. Use one of: {', '.join(BOARD_SPECS)}.")
    entry = _cache.get(alias)
    if entry and not force and time.time() - entry["ts"] < CACHE_TTL:
        return entry
    spec = BOARD_SPECS[alias]
    board = monday.resolve_board(spec["hint"], spec["env"])
    if board is None:
        raise DataError(
            f"Couldn't find a '{alias}' board on this Monday account. "
            f"Set {spec['env']} to the board ID, or rename the board to include "
            f"'{spec['hint']}'."
        )
    items = monday.fetch_all_items(board["id"])
    norm = normalize_board(board, items, monday.raw_value)
    df = pd.DataFrame(norm["records"])
    entry = {**norm, "board_name": board["name"], "board_id": board["id"], "df": df, "ts": time.time()}
    _cache[alias] = entry
    return entry


def overview() -> dict:
    """Compact schemas + data-quality notes for both boards (kept small for LLM budgets)."""
    out = {}
    for alias in BOARD_SPECS:
        try:
            snap = get_snapshot(alias)
            cols = {"item_name": "text", "group": "category"}
            for k, meta in snap["schema"].items():
                cols[k] = {"kind": meta["kind"], "values": meta["values"][:8]} if meta.get("values") else meta["kind"]
            out[alias] = {
                "board_name": snap["board_name"],
                "rows": snap["quality"]["rows"],
                "columns": cols,
                "quality_notes": snap["quality"]["notes"][:6],
            }
        except Exception as exc:  # surface, don't crash — the agent explains it
            out[alias] = {"error": str(exc)}
    return out


# --------------------------------------------------------------------------- #
# Query engine
# --------------------------------------------------------------------------- #

_OPS = {"eq", "neq", "contains", "in", "gte", "lte", "between", "isnull", "notnull"}
_AGGS = {"sum", "mean", "median", "count", "min", "max", "nunique"}


def _coerce(series: pd.Series, value):
    if pd.api.types.is_numeric_dtype(series):
        return pd.to_numeric(value, errors="coerce")
    return value


def _apply_filters(df: pd.DataFrame, filters: list[dict]) -> pd.DataFrame:
    for f in filters or []:
        col, op, val = f.get("column"), f.get("op", "eq"), f.get("value")
        if col not in df.columns:
            raise DataError(f"Unknown column '{col}'. Available: {', '.join(df.columns)}")
        if op not in _OPS:
            raise DataError(f"Unknown op '{op}'. Use: {', '.join(sorted(_OPS))}")
        s = df[col]
        if op == "isnull":
            df = df[s.isna()]
        elif op == "notnull":
            df = df[s.notna()]
        elif op == "contains":
            df = df[s.astype(str).str.contains(str(val), case=False, na=False)]
        elif op == "in":
            keys = {canonical_key(str(v)) for v in (val if isinstance(val, list) else [val])}
            df = df[s.astype(str).map(lambda x: canonical_key(x) in keys)]
        elif op == "eq":
            df = df[s.astype(str).map(canonical_key) == canonical_key(str(val))]
        elif op == "neq":
            df = df[s.astype(str).map(canonical_key) != canonical_key(str(val))]
        elif op in ("gte", "lte", "between"):
            comparable = s
            if s.dtype == object:  # ISO date strings compare lexicographically
                comparable = s.astype(str)
                val = [str(v) for v in val] if isinstance(val, list) else str(val)
            else:
                val = [_coerce(s, v) for v in val] if isinstance(val, list) else _coerce(s, val)
            if op == "gte":
                df = df[comparable >= val]
            elif op == "lte":
                df = df[comparable <= val]
            else:
                lo, hi = val
                df = df[(comparable >= lo) & (comparable <= hi)]
    return df


_COL_ALIASES = {"name": "item_name", "item": "item_name", "title": "item_name",
                "deal_name": "item_name", "work_order": "item_name", "count": "item_name"}


def _resolve_col(col: Optional[str], df) -> Optional[str]:
    if col is None:
        return None
    c = str(col).strip().lower()
    if c in df.columns:
        return c
    if c in _COL_ALIASES and _COL_ALIASES[c] in df.columns:
        return _COL_ALIASES[c]
    # loose match: 'deal value' ~ 'deal_value', substring match as fallback
    c2 = c.replace(" ", "_")
    if c2 in df.columns:
        return c2
    for real in df.columns:
        if c2 in real or real in c2:
            return real
    return col  # let the caller raise with a helpful message


def run_query(
    board: str,
    filters: Optional[list[dict]] = None,
    group_by: Optional[list[str]] = None,
    metrics: Optional[list[dict]] = None,
    sort_by: Optional[str] = None,
    descending: bool = True,
    limit: int = 15,
) -> dict:
    snap = get_snapshot(board)
    df = snap["df"].copy()
    for f in filters or []:
        f["column"] = _resolve_col(f.get("column"), df)
    group_by = [_resolve_col(g, df) for g in (group_by or [])] or None
    for m in metrics or []:
        m["column"] = _resolve_col(m.get("column"), df)
    sort_by = _resolve_col(sort_by, df) if sort_by else None
    if df.empty:
        return {"rows": [], "row_count": 0, "caveats": ["Board has no items."]}
    df = _apply_filters(df, filters or [])
    matched = len(df)

    caveats = []
    for f in filters or []:
        col = f.get("column")
        if col in snap["quality"]["columns"]:
            pct = snap["quality"]["columns"][col]["missing_pct"]
            if pct >= 10:
                caveats.append(f"'{col}' is blank in {pct}% of all rows; those rows can't match this filter.")

    if group_by or metrics:
        metrics = metrics or [{"column": "item_name", "agg": "count"}]
        for m in metrics:
            if m.get("agg") not in _AGGS:
                raise DataError(f"Unknown agg '{m.get('agg')}'. Use: {', '.join(sorted(_AGGS))}")
            if m.get("column") not in df.columns:
                raise DataError(f"Unknown metric column '{m.get('column')}'. Available: {', '.join(df.columns)}")
        if group_by:
            for g in group_by:
                if g not in df.columns:
                    raise DataError(f"Unknown group_by column '{g}'.")
            grouped = df.groupby(group_by, dropna=False)
            parts = {}
            for m in metrics:
                name = f"{m['agg']}_{m['column']}"
                parts[name] = getattr(grouped[m["column"]], m["agg"])()
            result = pd.DataFrame(parts).reset_index()
        else:
            result = pd.DataFrame([{f"{m['agg']}_{m['column']}": getattr(df[m["column"]], m["agg"])() for m in metrics}])
    else:
        result = df

    if sort_by and sort_by in result.columns:
        result = result.sort_values(sort_by, ascending=not descending)
    result = result.head(min(limit, 25))
    result = result.where(pd.notna(result), None)

    return {
        "board": snap["board_name"],
        "matched_rows": matched,
        "row_count": len(result),
        "rows": _jsonable(result.to_dict(orient="records")),
        "caveats": caveats,
    }


# --------------------------------------------------------------------------- #
# Cross-board join
# --------------------------------------------------------------------------- #

_CLIENT_HINTS = ("client", "account", "company", "customer")


def _client_col(df: pd.DataFrame) -> Optional[str]:
    for c in df.columns:
        if any(h in c for h in _CLIENT_HINTS):
            return c
    return "item_name" if "item_name" in df.columns else None


def cross_board_clients(limit: int = 50) -> dict:
    """Join deals ↔ work orders on fuzzy-normalized client name."""
    deals, wos = get_snapshot("deals"), get_snapshot("work_orders")
    ddf, wdf = deals["df"].copy(), wos["df"].copy()
    dcol, wcol = _client_col(ddf), _client_col(wdf)
    if not dcol or not wcol:
        raise DataError("Couldn't identify a client/company column on one of the boards.")
    ddf["_ck"] = ddf[dcol].map(company_key)
    wdf["_ck"] = wdf[wcol].map(company_key)

    def _numeric_cols(df):
        return [c for c in df.columns if pd.api.types.is_numeric_dtype(df[c]) and not c.startswith("_")]

    d_num, w_num = _numeric_cols(ddf), _numeric_cols(wdf)
    d_agg = ddf.groupby("_ck").agg(deals_count=("item_name", "count"), **{f"deals_{c}": (c, "sum") for c in d_num})
    w_agg = wdf.groupby("_ck").agg(work_orders_count=("item_name", "count"), **{f"wo_{c}": (c, "sum") for c in w_num})
    names = ddf.groupby("_ck")[dcol].first().to_frame("client").combine_first(
        wdf.groupby("_ck")[wcol].first().to_frame("client")
    )
    joined = names.join(d_agg, how="outer").join(w_agg, how="outer").reset_index(drop=True)
    joined = joined.where(pd.notna(joined), None)
    return {
        "join_key": f"normalized client name ({dcol} ↔ {wcol})",
        "clients": _jsonable(joined.head(limit).to_dict(orient="records")),
        "caveats": [
            "Clients are matched on normalized company names (suffixes like Pvt/Ltd stripped); "
            "spelling differences beyond that may leave a client unmatched."
        ],
    }


# --------------------------------------------------------------------------- #
# Leadership brief inputs
# --------------------------------------------------------------------------- #

def leadership_inputs(period_start: Optional[str] = None, period_end: Optional[str] = None) -> dict:
    """Pre-computed metrics for a leadership update. The agent writes the prose."""
    today = date.today().isoformat()
    out: dict[str, Any] = {"as_of": today, "period": {"start": period_start, "end": period_end}}
    try:
        deals = get_snapshot("deals")
        df = deals["df"]
        stage = next((c for c in df.columns if "stage" in c or "status" in c), None)
        value = next((c for c in df.columns if any(h in c for h in ("value", "amount", "revenue"))), None)
        sector = next((c for c in df.columns if "sector" in c or "industry" in c), None)
        d: dict[str, Any] = {"board": deals["board_name"], "total_deals": len(df)}
        if value:
            d["total_pipeline_value"] = float(pd.to_numeric(df[value], errors="coerce").sum())
        if stage:
            d["by_stage"] = _group_sum(df, stage, value)
            won = df[df[stage].astype(str).str.contains("won", case=False, na=False)]
            lost = df[df[stage].astype(str).str.contains("lost", case=False, na=False)]
            closed = len(won) + len(lost)
            d["win_rate_pct"] = round(100 * len(won) / closed, 1) if closed else None
            if value:
                d["won_value"] = float(pd.to_numeric(won[value], errors="coerce").sum())
        if sector:
            d["by_sector"] = _group_sum(df, sector, value)
        d["data_quality_notes"] = deals["quality"]["notes"]
        out["deals"] = d
    except Exception as exc:
        out["deals"] = {"error": str(exc)}
    try:
        wos = get_snapshot("work_orders")
        df = wos["df"]
        status = next((c for c in df.columns if "status" in c), None)
        w: dict[str, Any] = {"board": wos["board_name"], "total_work_orders": len(df)}
        if status:
            w["by_status"] = _group_sum(df, status, None)
        due = next((c for c in df.columns if "due" in c or "deadline" in c or "completion" in c or "end" in c), None)
        if due and status:
            open_mask = ~df[status].astype(str).str.contains("complete|done|closed", case=False, na=True)
            overdue = df[open_mask & (df[due].astype(str) < today) & df[due].notna()]
            w["overdue_open_count"] = int(len(overdue))
            w["overdue_examples"] = [r for r in overdue["item_name"].dropna().head(5).tolist()]
        w["data_quality_notes"] = wos["quality"]["notes"]
        out["work_orders"] = w
    except Exception as exc:
        out["work_orders"] = {"error": str(exc)}
    return _jsonable(out)


def _group_sum(df: pd.DataFrame, group_col: str, value_col: Optional[str]) -> list[dict]:
    g = df.groupby(group_col, dropna=False)
    rows = g.size().to_frame("count")
    if value_col:
        rows["total_value"] = pd.to_numeric(df[value_col], errors="coerce").groupby(df[group_col]).sum()
    rows = rows.reset_index().rename(columns={group_col: "label"})
    rows["label"] = rows["label"].fillna("(blank)")
    return _jsonable(rows.sort_values("count", ascending=False).head(10).to_dict(orient="records"))


def _jsonable(obj):
    if isinstance(obj, dict):
        return {k: _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, float):
        return round(obj, 2) if obj == obj else None  # NaN → None
    if hasattr(obj, "item"):  # numpy scalars
        return _jsonable(obj.item())
    return obj
