"""FastAPI entrypoint: serves the chat UI and the /api/chat agent endpoint."""
from __future__ import annotations

import logging
import os
import uuid
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import agent, analytics

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")

app = FastAPI(title="Monday BI Agent", version="1.0")

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

# In-memory sessions (fine for a prototype; swap for Redis in production).
SESSIONS: dict[str, list] = {}
MAX_SESSIONS = 500


class ChatRequest(BaseModel):
    session_id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    message: str = Field(min_length=1, max_length=4000)


@app.post("/api/chat")
def api_chat(req: ChatRequest):
    if agent.provider() == "none":
        raise HTTPException(500, "Server misconfigured: set LLM_API_KEY (Groq, free) or ANTHROPIC_API_KEY.")
    history = SESSIONS.get(req.session_id, [])
    try:
        text, updated = agent.chat(history, req.message.strip())
    except Exception as exc:  # last-resort guard: never 500 with a stack trace
        logging.exception("chat failed")
        return JSONResponse(
            {"session_id": req.session_id,
             "reply": f"Something went wrong talking to the data layer: {exc}. "
                      "Check the server's Monday/Anthropic credentials and try again."},
            status_code=200,
        )
    if len(SESSIONS) > MAX_SESSIONS:
        SESSIONS.pop(next(iter(SESSIONS)))
    SESSIONS[req.session_id] = updated
    return {"session_id": req.session_id, "reply": text}


@app.get("/api/health")
def health():
    status = {"llm_provider": agent.provider(),
              "monday_token": bool(os.environ.get("MONDAY_API_TOKEN"))}
    try:
        ov = analytics.overview()
        status["boards"] = {k: (v.get("board_name") or v.get("error")) for k, v in ov.items()}
        status["ok"] = (all("error" not in v for v in ov.values())
                        and status["llm_provider"] != "none" and status["monday_token"])
    except Exception as exc:
        status["ok"], status["error"] = False, str(exc)
    return status


@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html")


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
