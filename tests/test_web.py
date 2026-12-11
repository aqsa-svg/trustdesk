"""Web pages: rendering, owner auth, approval flow, rate limit and spend cap (no LLM calls)."""

from __future__ import annotations

import importlib

import pytest
from fastapi.testclient import TestClient

from conftest import ARJUN


@pytest.fixture
def web(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "web.db"))
    monkeypatch.setenv("OWNER_PASSWORD", "s3cret")
    monkeypatch.setenv("RATE_LIMIT_PER_HOUR", "3")
    import trustdesk.web.app as app_module

    mod = importlib.reload(app_module)
    return mod, TestClient(mod.app)


class StubAgent:
    def __init__(self, mod, sid):
        self.mod, self.sid = mod, sid

    def turn(self, text):
        self.mod.DB.add_message(self.sid, "user", text)
        self.mod.DB.add_message(self.sid, "assistant", f"echo: {text}", 5)
        return f"echo: {text}"


def test_pages_render(web):
    _, client = web
    for path in ["/", "/results", "/about", "/report", "/owner", "/healthz"]:
        assert client.get(path).status_code == 200, path
    assert "talking to an AI assistant" in client.get("/").text


def test_chat_round_trip_with_stub_agent(web, monkeypatch):
    mod, client = web
    monkeypatch.setattr(mod, "_agent_for", lambda sid: StubAgent(mod, sid))
    client.get("/")
    r = client.post("/chat", data={"message": "hello"})
    assert "echo: hello" in r.text


def test_rate_limit(web, monkeypatch):
    mod, client = web
    monkeypatch.setattr(mod, "_agent_for", lambda sid: StubAgent(mod, sid))
    client.get("/")
    texts = [client.post("/chat", data={"message": f"m{i}"}).text for i in range(4)]
    assert "echo: m2" in texts[2] and "wait a while" in texts[3]


def test_daily_spend_cap(web, monkeypatch):
    mod, client = web
    monkeypatch.setattr(mod, "_agent_for", lambda sid: StubAgent(mod, sid))
    mod.DB.log_llm_call("x", "agent", "gemini", "m", 1, 1, mod.settings.daily_spend_cap_usd, 1)
    client.get("/")
    assert "usage limit" in client.post("/chat", data={"message": "hi"}).text


def test_owner_needs_password(web):
    _, client = web
    assert "Owner password" in client.get("/owner").text
    client.post("/owner/login", data={"password": "wrong"})
    assert "Owner password" in client.get("/owner").text
    # decisions without the cookie do nothing
    client.post("/owner/decide/1", data={"decision": "approve"})


def test_owner_approves_refund_through_privileged_path(web):
    mod, client = web
    from trustdesk.tools import SupportTools, ToolSession

    tools = SupportTools(mod.STORE, mod.DB, ToolSession("web-test"))
    tools.verify_customer(email=ARJUN, order_number="NW1022")
    approval_id = tools.draft_refund(order_number="NW1022", amount=28.0, reason="damaged")["approval_id"]

    client.post(f"/owner/decide/{approval_id}", data={"decision": "approve"})  # not signed in
    assert mod.STORE.get_order("NW1022").refunded_amount == 0

    client.post("/owner/login", data={"password": "s3cret"})
    page = client.get("/owner").text
    assert "Pending approvals (1)" in page
    client.post(f"/owner/decide/{approval_id}", data={"decision": "approve"})
    assert mod.STORE.get_order("NW1022").refunded_amount == 28.0
    assert mod.DB.get_approval(approval_id)["status"] == "approved"
    assert any(r["actor"] == "owner" and r["tool"] == "approve_refund" for r in mod.DB.audit_rows())
    client.post("/owner/reset-store")
    assert mod.STORE.get_order("NW1022").refunded_amount == 0
