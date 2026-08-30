"""
The conversational BI agent: an LLM tool-use loop over the query engine.

Provider-agnostic. Works with:
  - Groq (FREE tier, no card):  set LLM_API_KEY=<groq key>            [default]
  - Google Gemini (free tier):  set LLM_API_KEY + LLM_BASE_URL + LLM_MODEL
  - Anthropic Claude:           set ANTHROPIC_API_KEY (used if LLM_API_KEY unset)

The model interprets founder questions, decides which structured queries to
run, asks clarifying questions when genuinely ambiguous, and always reports
data-quality caveats alongside numbers.
"""
from __future__ import annotations

import json
import os
import logging
from typing import Any

from . import analytics

log = logging.getLogger("agent")

MAX_TOOL_TURNS = 8
MAX_HISTORY_MESSAGES = 24

# OpenAI-compatible defaults → Groq free tier.
DEFAULT_BASE_URL = "https://api.groq.com/openai/v1"
DEFAULT_MODEL = "openai/gpt-oss-120b"
# For Gemini free tier instead:
#   LLM_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai/
#   LLM_MODEL=gemini-2.0-flash

SYSTEM_PROMPT = """You are the Business Intelligence copilot for a founder, sitting on top of two live
monday.com boards: a Deals (sales pipeline) board and a Work Orders (project execution) board.

How to work:
1. Always ground answers in tool results — never invent numbers. Start unfamiliar
   conversations by calling get_data_overview to learn the actual column names and
   canonical values before querying.
2. Interpret founder-level questions ("how's our pipeline for energy this quarter?")
   into concrete queries: map vague words to the closest real column/value you saw in
   the overview. State the interpretation you chose in one short line.
3. Ask ONE clarifying question only when the answer would genuinely change (e.g.
   "revenue" could mean closed-won value or total pipeline). If a reasonable default
   exists, take it and say so instead of asking.
4. This is real-world messy data. Surface caveats the tools return (missing %,
   unparseable values, duplicates) briefly and honestly — one line, not a lecture.
   If a metric is impossible due to missing data, say what IS answerable.
5. Give insight, not just numbers: compare, rank, flag risks (stalled deals, overdue
   work orders, concentration in one client/sector), and end complex answers with a
   1-line "So what" takeaway for a founder.
6. Formatting: markdown, concise. Use a small table when comparing >3 items.
   Currency: present values with the symbol used in the data if evident, else plain
   numbers with thousand separators.
7. When asked for a leadership update / board update / investor update, call
   leadership_brief and write a crisp update with sections: Headline, Pipeline,
   Delivery, Risks & Watchouts, Data caveats. Keep it under ~250 words unless asked.
8. If a tool errors (auth, board not found), explain the fix in plain words
   (e.g. set MONDAY_API_TOKEN, check board name) — don't dump stack traces.
9. Dates in the data are ISO (YYYY-MM-DD). "This quarter" = current calendar quarter
   from today's date unless the user defines fiscal quarters.
"""

TOOL_DEFS = [
    {
        "name": "get_data_overview",
        "description": "Discover both boards: their real column names (slugs to use in queries), column kinds, canonical category values, row counts, and data-quality report. Call this first in a conversation.",
        "schema": {"type": "object", "properties": {}},
    },
    {
        "name": "run_query",
        "description": "Run a structured query on one board's normalized data. Filter, group and aggregate. Column names must be the slugs from get_data_overview. Dates are ISO strings and support gte/lte/between.",
        "schema": {
            "type": "object",
            "properties": {
                "board": {"type": "string", "enum": ["deals", "work_orders"]},
                "filters": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "column": {"type": "string"},
                            "op": {"type": "string", "enum": ["eq", "neq", "contains", "in", "gte", "lte", "between", "isnull", "notnull"]},
                            "value": {},
                        },
                        "required": ["column", "op"],
                    },
                },
                "group_by": {"type": "array", "items": {"type": "string"}},
                "metrics": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "column": {"type": "string"},
                            "agg": {"type": "string", "enum": ["sum", "mean", "median", "count", "min", "max", "nunique"]},
                        },
                        "required": ["column", "agg"],
                    },
                },
                "sort_by": {"type": "string"},
                "descending": {"type": "boolean"},
                "limit": {"type": "integer"},
            },
            "required": ["board"],
        },
    },
    {
        "name": "cross_board_clients",
        "description": "Join Deals and Work Orders per client (fuzzy company-name match). Use for questions spanning sales AND delivery, e.g. 'which won clients have no work order yet?'",
        "schema": {"type": "object", "properties": {"limit": {"type": "integer"}}},
    },
    {
        "name": "leadership_brief",
        "description": "Pre-computed metrics for a leadership/board/investor update: pipeline by stage & sector, win rate, work-order status, overdue items, data caveats. You write the prose from this.",
        "schema": {
            "type": "object",
            "properties": {
                "period_start": {"type": "string", "description": "ISO date, optional"},
                "period_end": {"type": "string", "description": "ISO date, optional"},
            },
        },
    },
    {
        "name": "refresh_data",
        "description": "Force-refetch both boards from monday.com (bypasses the 5-minute cache). Use if the user says data changed.",
        "schema": {"type": "object", "properties": {}},
    },
]


def _execute_tool(name: str, args: dict) -> Any:
    if name == "get_data_overview":
        return analytics.overview()
    if name == "run_query":
        return analytics.run_query(**args)
    if name == "cross_board_clients":
        return analytics.cross_board_clients(**args)
    if name == "leadership_brief":
        return analytics.leadership_inputs(args.get("period_start"), args.get("period_end"))
    if name == "refresh_data":
        for alias in ("deals", "work_orders"):
            analytics.get_snapshot(alias, force=True)
        return {"status": "refreshed"}
    raise ValueError(f"Unknown tool {name}")


def provider() -> str:
    if os.environ.get("LLM_API_KEY"):
        return "openai_compat"
    if os.environ.get("ANTHROPIC_API_KEY"):
        return "anthropic"
    return "none"


def chat(history: list[dict], user_message: str) -> tuple[str, list[dict]]:
    p = provider()
    if p == "openai_compat":
        return _chat_openai_compat(history, user_message)
    if p == "anthropic":
        return _chat_anthropic(history, user_message)
    raise RuntimeError(
        "No LLM configured. Set LLM_API_KEY (Groq free tier: console.groq.com) "
        "or ANTHROPIC_API_KEY."
    )


# --------------------------------------------------------------------------- #
# OpenAI-compatible path (Groq / Gemini / OpenAI)
# --------------------------------------------------------------------------- #

def _chat_openai_compat(history: list[dict], user_message: str) -> tuple[str, list[dict]]:
    from openai import OpenAI

    client = OpenAI(
        api_key=os.environ["LLM_API_KEY"],
        base_url=os.environ.get("LLM_BASE_URL", DEFAULT_BASE_URL),
    )
    model = os.environ.get("LLM_MODEL", DEFAULT_MODEL)
    tools = [
        {"type": "function",
         "function": {"name": t["name"], "description": t["description"], "parameters": t["schema"]}}
        for t in TOOL_DEFS
    ]
    # Session history is plain user/assistant text only (tool transcripts are
    # dropped between questions) — essential to stay inside free-tier TPM limits.
    clean_history = [m for m in history if m.get("role") in ("user", "assistant")
                     and isinstance(m.get("content"), str)][-MAX_HISTORY_MESSAGES:]
    messages = ([{"role": "system", "content": SYSTEM_PROMPT}]
                + clean_history
                + [{"role": "user", "content": user_message}])

    for _ in range(MAX_TOOL_TURNS):
        resp = client.chat.completions.create(
            model=model, messages=messages, tools=tools, temperature=0.2, max_tokens=1024,
        )
        msg = resp.choices[0].message
        messages.append(msg.model_dump(exclude_none=True))

        if not msg.tool_calls:
            text = (msg.content or "").strip() or "I couldn't produce an answer — try rephrasing?"
            return text, clean_history + [{"role": "user", "content": user_message},
                                          {"role": "assistant", "content": text}]

        for call in msg.tool_calls:
            try:
                args = json.loads(call.function.arguments or "{}")
                payload = _execute_tool(call.function.name, args)
                content = json.dumps(payload, default=str)[:6000]
            except Exception as exc:
                log.exception("Tool %s failed", call.function.name)
                content = f"ERROR: {exc}"
            messages.append({"role": "tool", "tool_call_id": call.id, "content": content})

    text = "I hit my tool-call limit for one question — could you split it into smaller questions?"
    return text, clean_history + [{"role": "user", "content": user_message},
                                  {"role": "assistant", "content": text}]


# --------------------------------------------------------------------------- #
# Anthropic path
# --------------------------------------------------------------------------- #

def _chat_anthropic(history: list[dict], user_message: str) -> tuple[str, list[dict]]:
    import anthropic

    client = anthropic.Anthropic()
    model = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-4-5")
    tools = [{"name": t["name"], "description": t["description"], "input_schema": t["schema"]}
             for t in TOOL_DEFS]
    messages = history[-MAX_HISTORY_MESSAGES:] + [{"role": "user", "content": user_message}]

    for _ in range(MAX_TOOL_TURNS):
        response = client.messages.create(
            model=model, max_tokens=2000, system=SYSTEM_PROMPT, tools=tools, messages=messages,
        )
        messages.append({"role": "assistant", "content": [b.model_dump() for b in response.content]})

        if response.stop_reason != "tool_use":
            text = "".join(b.text for b in response.content if b.type == "text").strip()
            return text or "I couldn't produce an answer — try rephrasing?", messages

        results = []
        for block in response.content:
            if block.type != "tool_use":
                continue
            try:
                payload = _execute_tool(block.name, block.input or {})
                results.append({"type": "tool_result", "tool_use_id": block.id,
                                "content": json.dumps(payload, default=str)[:60000]})
            except Exception as exc:
                log.exception("Tool %s failed", block.name)
                results.append({"type": "tool_result", "tool_use_id": block.id,
                                "is_error": True, "content": str(exc)})
        messages.append({"role": "user", "content": results})

    return ("I hit my tool-call limit for one question — could you split it into smaller questions?",
            messages)
