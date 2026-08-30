# Pulse — Founder BI Agent on monday.com

A conversational business-intelligence agent for founders. It reads two live
monday.com boards (**Deals** and **Work Orders**), normalizes real-world messy
data on the fly, and answers questions like *"How's our pipeline looking for
energy this quarter?"* — with honest data-quality caveats and a one-line
"so what". It can also draft a full **leadership update** on request.

Nothing from the sample CSVs is hardcoded: the agent discovers boards, columns,
and category values dynamically via the monday.com GraphQL API on every run.

---

## Architecture

```
Browser (static/index.html — chat UI)
        │  POST /api/chat
        ▼
FastAPI (app/main.py) ── sessions (in-memory)
        ▼
Agent loop (app/agent.py)  ←→  Claude API (tool use)
        │  structured tool calls only
        ▼
Query engine (app/analytics.py)
   run_query · cross_board_clients · leadership_inputs · 5-min cache
        ▼
Normalizer (app/normalize.py)
   dates (ISO / DD-MM / "5th Aug" / Excel serials) · money (₹/$/k/M/lakh/Cr)
   fuzzy canonical labels · company-name join keys · data-quality report
        ▼
Monday client (app/monday.py)
   GraphQL · board/column discovery · cursor pagination · retry/backoff
        ▼
monday.com (read-only)
```

**Key design choice:** the LLM never writes GraphQL or pandas. It calls a small
set of structured tools (`get_data_overview`, `run_query`, `cross_board_clients`,
`leadership_brief`, `refresh_data`), so execution is deterministic, safe, and
every number in an answer is traceable to a query.

---

## monday.com setup

1. **Import the two spreadsheets as separate boards**
   (`+ Add → Import data → Excel/CSV`): one for *Work Orders*, one for *Deals*.
   Keep "Work Order" / "Deal" in the board names — the agent finds boards by
   name (or you can pin exact IDs via env vars, see below).
2. **Suggested column types** (the agent adapts either way, but these are cleanest):
   - Dates (created/close/due dates) → **Date**
   - Deal value / amounts → **Numbers** (or Text — the normalizer parses
     `₹1,20,000`, `$1.2M`, `250k`, `3.5 lakh` etc.)
   - Stage / Status / Sector / Priority → **Status** or **Dropdown** (or Text —
     inconsistent labels like `closed won` / `Closed-Won` are fuzzy-merged)
3. **API token**: monday.com → your avatar → **Developers** → *My access
   tokens* → copy. Read scope is sufficient.
4. **Board IDs (optional but recommended)**: open each board; the ID is the
   number in the URL `…/boards/1234567890`.

## Configuration

Copy `.env.example` → `.env` (or set env vars on your host):

| Variable | Required | Notes |
|---|---|---|
| `MONDAY_API_TOKEN` | ✅ | monday.com personal token (read-only use) |
| `LLM_API_KEY` | ✅* | **Free option**: Groq key from console.groq.com (no card) |
| `ANTHROPIC_API_KEY` | ✅* | Alternative: Anthropic Claude (paid). *Set one of the two. |
| `WORK_ORDERS_BOARD_ID` | optional | pins the exact board |
| `DEALS_BOARD_ID` | optional | pins the exact board |
| `LLM_BASE_URL` / `LLM_MODEL` | optional | defaults: Groq + `openai/gpt-oss-120b`; also works with Gemini's OpenAI-compatible endpoint |

## Run locally

```bash
pip install -r requirements.txt
export MONDAY_API_TOKEN=... LLM_API_KEY=...   # Groq key (free)
uvicorn app.main:app --port 8000
# open http://localhost:8000  ·  health check: /api/health
```

Tests: `python -m pytest tests/ -q`

## Deploy (hosted prototype)

**Render (simplest):** push this repo to GitHub → Render → *New Web Service* →
select repo. `render.yaml` is included, so it auto-detects; just fill in the two
secret env vars. Free tier works (cold start ~30 s).

**Docker (Railway / Fly / anywhere):**

```bash
docker build -t pulse-bi . && docker run -p 8000:8000 --env-file .env pulse-bi
```

`/api/health` reports token presence and whether both boards resolved — use it
to verify a deployment before demoing.

## Try asking

- "How's our pipeline looking for the energy sector this quarter?"
- "What's our win rate, and which sector converts best?"
- "Which work orders are overdue right now?"
- "Which closed-won clients don't have a work order yet?" *(cross-board)*
- "Prepare a leadership update for this month."

## Error handling

- Monday 429/5xx/complexity limits → automatic backoff + retry.
- Missing/invalid tokens, missing boards → the agent explains the fix in chat;
  `/api/health` shows the same diagnosis.
- Unparseable values are treated as blank **and counted**, so every answer can
  disclose exactly how much data it's standing on.
