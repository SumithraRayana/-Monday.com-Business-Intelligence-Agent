# Decision Log — Pulse (monday.com BI Agent)

## Key assumptions

1. **Boards are discoverable, not hardcoded.** The agent resolves boards by env-var
   ID or fuzzy name match ("work order", "deal"), then reads *whatever columns
   actually exist* via GraphQL. Column meanings (date/number/category) are inferred
   from monday column types plus title heuristics. This means the agent keeps
   working if the evaluator renames columns or adds new ones — which felt closer to
   the spirit of "handle messy real-world data" than binding to the sample CSVs.
2. **The data is Indian-flavored and mixed-format.** Money can appear as
   `₹1,20,000`, `$1.2M`, `250k`, `3.5 lakh`, `2 Cr`; dates as `05/08/25`,
   `5th Aug 2025`, ISO, or Excel serials. Ambiguous `DD/MM` vs `MM/DD` defaults to
   day-first (Indian convention), with ISO detected explicitly first.
3. **"Revenue" defaults to closed-won deal value; "pipeline" to open deal value.**
   The agent states its interpretation in one line and only asks a clarifying
   question when a default would genuinely change the answer.
4. **"This quarter" = current calendar quarter** unless the user defines fiscal.

## Trade-offs and why

- **Structured tools instead of LLM-generated SQL/pandas.** The model calls a
  fixed query API (`filters / group_by / metrics`) over normalized records.
  *Cost:* less expressive than free-form code. *Gain:* no code-injection surface,
  deterministic and debuggable results, and every number traceable to one query.
  For founder-level questions the query grammar covers essentially everything.
- **Normalize at read time, don't write back.** The brief is read-only, and
  mutating a source of truth from a prototype is risky. Instead each snapshot
  produces a per-column quality report (missing %, unparseable count, duplicates)
  that the agent quotes as caveats — data honesty over silent "fixing".
- **Fuzzy canonicalization (difflib ≥0.88) for labels and company names.**
  Merges `closed won`/`Closed-Won`/`negotation` and joins `Acme Pvt Ltd` ↔ `ACME`
  across boards. *Risk:* rare over-merges of genuinely similar names; accepted
  because unmatched variants otherwise fragment every group-by.
- **In-memory sessions + 5-minute board cache.** Right-sized for a prototype and
  monday's complexity budget; swap for Redis if multi-instance.
- **Stack: FastAPI + pandas + provider-agnostic LLM tool-use (Groq free tier by default; Anthropic supported), vanilla-JS frontend.** Small
  surface area, no build step, deployable free on Render/Railway in minutes;
  Python because the normalization layer is the heart of the project.

## How I interpreted "leadership updates"

A founder's Monday-morning artifact, not a dashboard: ask *"prepare a leadership
update"* and the agent composes a ~250-word brief with **Headline → Pipeline
(value, stage mix, win rate, sector concentration) → Delivery (WO status,
overdue items) → Risks & Watchouts → Data caveats**. The numbers come from one
deterministic `leadership_brief` tool (so they're reproducible); the LLM only
writes the prose. Output is markdown, ready to paste into email/Slack.

## With more time

1. **Charts in chat** (agent returns a chart spec the UI renders) and a
   scheduled weekly brief emailed automatically.
2. **Streaming responses** and visible "thinking" (which queries ran) for trust.
3. **Semantic column mapping via the LLM** at snapshot time instead of title
   heuristics, for arbitrary boards.
4. **Evaluation harness:** a set of golden Q→A pairs over a frozen snapshot to
   regression-test agent accuracy.
5. **Redis sessions + auth** in front of the prototype.
