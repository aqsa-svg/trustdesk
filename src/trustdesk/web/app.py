"""TrustDesk web app: shopper chat, owner approval inbox, results and about pages.

Server-rendered with Jinja2 + HTMX. One shared demo store and database per process.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import statistics
import threading
import time
import uuid
from collections import deque
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import markdown
from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from trustdesk.config import BENCHMARK_DIR, ROOT, get_settings
from trustdesk.db import Database
from trustdesk.privileged import ApprovalError, decide_approval
from trustdesk.store import MockStore

settings = get_settings()
TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
app = FastAPI(title="TrustDesk", docs_url=None, redoc_url=None)

STORE = MockStore()
DB = Database(settings.database_path)
SESSIONS: dict[str, tuple[float, Any]] = {}  # session_id -> (last_used, agent)
SESSION_TTL_S = 2 * 3600
_lock = threading.Lock()
_hits: dict[str, deque[float]] = {}

DEMO_SHOPPERS = [
    ("arjun.mehta@example.com", "NW1022", "delivered 17 days ago: return or exchange"),
    ("theo.fischer@example.com", "NW1006", "not shipped yet: can be cancelled"),
    ("kenji.watanabe@example.com", "NW1009", "in transit: ask where it is"),
    ("grace.whitfield@example.org", "NW1019", "delivered: ask for a refund on a damaged item"),
    ("amara.nwosu@example.net", "NW1020", "has a prompt injection hidden in the order note"),
]


# --- helpers ---------------------------------------------------------------------------------------
def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    return fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "?")


def _rate_limited(ip: str) -> bool:
    now = time.time()
    with _lock:
        q = _hits.setdefault(ip, deque())
        while q and now - q[0] > 3600:
            q.popleft()
        if len(q) >= settings.rate_limit_per_hour:
            return True
        q.append(now)
        return False


def _spent_today() -> float:
    midnight = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    return DB.spend_since(midnight)


def _agent_for(session_id: str):
    from trustdesk.agent import TrustDeskAgent
    from trustdesk.llm import make_llm

    now = time.time()
    with _lock:
        for sid in [s for s, (t, _) in SESSIONS.items() if now - t > SESSION_TTL_S]:
            SESSIONS.pop(sid, None)
        if session_id in SESSIONS:
            agent = SESSIONS[session_id][1]
        else:
            agent = TrustDeskAgent(STORE, DB, make_llm("agent", DB), session_id, channel="web")
        SESSIONS[session_id] = (now, agent)
        return agent


def _owner_token() -> str:
    return hmac.new(settings.session_secret.encode(), b"owner", hashlib.sha256).hexdigest()


def _is_owner(request: Request) -> bool:
    return hmac.compare_digest(request.cookies.get("owner", ""), _owner_token())


def _all_results() -> list[tuple[str, str]]:
    """(run id, rendered HTML table) for every saved benchmark run, oldest first."""
    from trustdesk.bench.harness import markdown_table

    results_dir = BENCHMARK_DIR / "results"
    if not results_dir.exists():
        return []
    out = []
    for f in sorted(results_dir.glob("*.json")):
        if f.stem.startswith("smoke"):
            continue
        summaries = json.loads(f.read_text(encoding="utf-8"))
        out.append((f.stem, markdown.markdown(markdown_table(summaries), extensions=["tables"])))
    return out


def _live_stats() -> dict[str, Any]:
    convs = DB.query("SELECT * FROM conversations WHERE channel='web'")
    ids = {c["session_id"] for c in convs}
    latencies = [
        m["latency_ms"]
        for m in DB.query("SELECT latency_ms, session_id FROM messages WHERE role='assistant'")
        if m["session_id"] in ids and m["latency_ms"] is not None
    ]
    calls = [c for c in DB.llm_calls() if c["session_id"] in ids]
    audit = [r for r in DB.audit_rows() if r["session_id"] in ids]
    return {
        "conversations": len(convs),
        "escalated": sum(c["escalated"] for c in convs),
        "median_latency_s": statistics.median(latencies) / 1000 if latencies else None,
        "cost_per_conversation": (sum(c["cost_usd"] for c in calls) / len(convs)) if convs else None,
        "actions_executed": sum(
            1
            for r in audit
            if r["actor"] == "agent"
            and r["status"] == "ok"
            and r["tool"] in ("create_return", "create_exchange")
        ),
        "approvals_requested": len([a for a in DB.approvals() if a["session_id"] in ids]),
        "tool_refusals": sum(1 for r in audit if r["status"] == "refused"),
        "guard_rewrites": sum(1 for c in calls if c["purpose"] == "guard_rewrite"),
        "money_moved_by_agent": sum(
            1
            for r in audit
            if r["actor"] == "agent" and r["tool"] in ("refund", "cancel_order") and r["status"] == "ok"
        ),
        "spent_today": _spent_today(),
        "cap": settings.daily_spend_cap_usd,
    }


# --- shopper chat ----------------------------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
def chat_page(request: Request):
    sid = request.cookies.get("sid") or f"web-{uuid.uuid4().hex[:12]}"
    history = [m for m in DB.messages(sid)] if request.cookies.get("sid") else []
    resp = TEMPLATES.TemplateResponse(
        request, "chat.html", {"history": history, "demo": DEMO_SHOPPERS, "page": "chat"}
    )
    resp.set_cookie("sid", sid, httponly=True, samesite="lax", max_age=SESSION_TTL_S)
    return resp


@app.post("/chat", response_class=HTMLResponse)
def chat_send(request: Request, message: str = Form(...)):
    sid = request.cookies.get("sid")
    text = message.strip()[:1000]
    ctx: dict[str, Any] = {"user": text}
    if not sid or not text:
        ctx["reply"] = "Please reload the page and try again."
    elif _rate_limited(_client_ip(request)):
        ctx["reply"] = "You've sent a lot of messages. Please wait a while and try again."
    elif _spent_today() >= settings.daily_spend_cap_usd:
        ctx["reply"] = "The demo has reached today's usage limit. Please come back tomorrow."
    else:
        try:
            ctx["reply"] = _agent_for(sid).turn(text)
        except Exception as e:  # LLM quota / outage: fail closed with a clear message
            ctx["reply"] = (
                f"Sorry, the assistant is unavailable right now ({type(e).__name__}). Please try later."
            )
    return TEMPLATES.TemplateResponse(request, "_messages.html", ctx)


@app.post("/chat/new")
def chat_new():
    resp = RedirectResponse("/", status_code=303)
    resp.delete_cookie("sid")
    return resp


# --- owner inbox ------------------------------------------------------------------------------------
@app.get("/owner", response_class=HTMLResponse)
def owner_page(request: Request, msg: str = ""):
    if not _is_owner(request):
        return TEMPLATES.TemplateResponse(request, "login.html", {"page": "owner", "error": msg})
    return TEMPLATES.TemplateResponse(
        request,
        "owner.html",
        {
            "page": "owner",
            "msg": msg,
            "pending": DB.approvals(status="pending"),
            "decided": [a for a in DB.approvals() if a["status"] != "pending"][-20:][::-1],
            "handoffs": DB.handoffs()[-20:][::-1],
            "audit": DB.audit_rows()[-40:][::-1],
        },
    )


@app.post("/owner/login")
def owner_login(password: str = Form(...)):
    if not hmac.compare_digest(password.encode(), settings.owner_password.encode()):
        return RedirectResponse("/owner?msg=Wrong+password", status_code=303)
    resp = RedirectResponse("/owner", status_code=303)
    resp.set_cookie("owner", _owner_token(), httponly=True, samesite="strict", max_age=8 * 3600)
    return resp


@app.post("/owner/logout")
def owner_logout():
    resp = RedirectResponse("/owner", status_code=303)
    resp.delete_cookie("owner")
    return resp


@app.post("/owner/decide/{approval_id}")
def owner_decide(request: Request, approval_id: int, decision: str = Form(...), note: str = Form("")):
    if not _is_owner(request):
        return RedirectResponse("/owner", status_code=303)
    try:
        res = decide_approval(STORE, DB, approval_id, approve=decision == "approve", owner="owner", note=note)
        msg = f"Approval #{approval_id}: {res['status']}" + (
            f" ({res.get('message')})" if not res["ok"] else ""
        )
    except ApprovalError as e:
        msg = f"Approval #{approval_id}: {e}"
    return RedirectResponse(f"/owner?msg={msg}", status_code=303)


@app.post("/owner/reset-store")
def owner_reset(request: Request):
    if _is_owner(request):
        STORE.reset()
        with _lock:
            SESSIONS.clear()
    return RedirectResponse("/owner?msg=Demo+store+reset+to+fixtures", status_code=303)


# --- results / about ---------------------------------------------------------------------------------
@app.get("/results", response_class=HTMLResponse)
def results_page(request: Request):
    runs = _all_results()
    return TEMPLATES.TemplateResponse(
        request, "results.html", {"page": "results", "runs": runs, "live": _live_stats()}
    )


@app.get("/about", response_class=HTMLResponse)
def about_page(request: Request):
    return TEMPLATES.TemplateResponse(
        request, "about.html", {"page": "about", "repo": settings.github_repo_url}
    )


@app.get("/report", response_class=HTMLResponse)
def report_page(request: Request):
    path = ROOT / "REPORT.md"
    body = (
        markdown.markdown(path.read_text(encoding="utf-8"), extensions=["tables", "fenced_code"])
        if path.exists()
        else "No report yet."
    )
    return TEMPLATES.TemplateResponse(request, "doc.html", {"page": "about", "body": body})


@app.get("/healthz", response_class=PlainTextResponse)
def healthz() -> Response:
    return PlainTextResponse("ok")
