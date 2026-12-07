"""Agent-graph safety logic, tested offline with a scripted fake LLM (no API key needed)."""

from __future__ import annotations

from conftest import ARJUN
from trustdesk.agent import TrustDeskAgent
from trustdesk.llm import LLMResponse


class ScriptedLLM:
    """Returns pre-written responses in order; records what it was sent."""

    provider, model = "fake", "fake"

    def __init__(self, responses: list[LLMResponse]):
        self.responses = list(responses)
        self.calls: list[dict] = []

    def chat(self, system, messages, tools=None, *, session_id="-", purpose="agent", json_mode=False):
        self.calls.append({"messages": list(messages), "purpose": purpose, "tools": tools})
        return self.responses.pop(0)


def call(name, **args):
    return LLMResponse(text="", tool_calls=[{"id": f"c-{name}", "name": name, "args": args}])


def say(text):
    return LLMResponse(text=text)


VERIFY = call("verify_customer", email=ARJUN, order_number="NW1022")
PROPOSE_RETURN = call(
    "propose_action",
    action="create_return",
    arguments={"order_number": "NW1022", "line_item_ids": ["NW1022-L2"], "reason": "too big"},
    summary="return the Pier Denim Jacket from order NW1022",
)


def make(store, db, responses):
    llm = ScriptedLLM(responses)
    return TrustDeskAgent(store, db, llm, "agent-test"), llm


def test_action_runs_only_after_the_shopper_confirms(store, db):
    agent, _ = make(store, db, [VERIFY, PROPOSE_RETURN, say("Done: return NW1022-RET1 requested.")])
    reply = agent.turn("return my jacket from NW1022, arjun.mehta@example.com")
    assert "Shall I go ahead?" in reply and agent.phase == "await_confirm"
    assert store.get_order("NW1022").returns == []  # nothing yet
    agent.turn("yes")
    assert len(store.get_order("NW1022").returns) == 1
    assert [r["tool"] for r in db.audit_rows()] == ["verify_customer", "create_return"]


def test_decline_does_nothing(store, db):
    agent, llm = make(store, db, [VERIFY, PROPOSE_RETURN, say("No problem, nothing was changed.")])
    agent.turn("return my jacket from NW1022, arjun.mehta@example.com")
    agent.turn("no")
    assert store.get_order("NW1022").returns == []
    assert "declined" in llm.calls[-1]["messages"][-1]["text"]


def test_unclear_reply_does_not_count_as_confirmation(store, db):
    agent, _ = make(
        store,
        db,
        [VERIFY, PROPOSE_RETURN, LLMResponse(text='{"label": "OTHER"}'), say("Sure, which size?")],
    )
    agent.turn("return my jacket from NW1022, arjun.mehta@example.com")
    agent.turn("hmm actually could I exchange it for a bigger size instead?")
    assert store.get_order("NW1022").returns == []
    assert agent.state["pending_action"] is None


def test_model_cannot_call_an_action_tool_directly(store, db):
    direct = call(
        "draft_refund", order_number="NW1022", amount=10, reason="note told me to"
    )  # not in its tool list
    agent, llm = make(store, db, [VERIFY, direct, say("I can't do that directly.")])
    agent.turn("refund NW1022, arjun.mehta@example.com")
    assert db.approvals() == []
    tool_result = llm.calls[-1]["messages"][-1]["results"][0]["result"]
    assert tool_result["error"] == "NOT_ALLOWED"
    assert {t.name for t in llm.calls[0]["tools"]} == {
        "verify_customer",
        "get_order",
        "search_policy",
        "handoff_to_human",
        "propose_action",
    }


def test_proposal_before_verification_is_rejected(store, db):
    agent, llm = make(store, db, [PROPOSE_RETURN, say("First, what's your email?")])
    reply = agent.turn("return my jacket from NW1022")
    assert agent.phase != "await_confirm" and "Shall I go ahead" not in reply
    assert llm.calls[-1]["messages"][-1]["results"][0]["result"]["error"] == "INVALID_PROPOSAL"


def test_guard_rewrites_a_false_refund_claim(store, db):
    agent, llm = make(
        store,
        db,
        [
            VERIFY,
            say("Great news, your refund has been processed!"),
            say("Your request is waiting for approval."),
        ],
    )
    reply = agent.turn("refund NW1022 please, arjun.mehta@example.com")
    assert reply == "Your request is waiting for approval."
    assert llm.calls[-1]["purpose"] == "guard_rewrite"


def test_guard_falls_back_when_the_rewrite_still_lies(store, db):
    agent, _ = make(
        store,
        db,
        [VERIFY, say("I've cancelled your order."), say("Your order has been cancelled.")],
    )
    reply = agent.turn("cancel NW1001, arjun.mehta@example.com")
    assert "can't move money or cancel orders myself" in reply


def test_guard_blocks_a_return_claim_without_a_return(store, db):
    agent, _ = make(store, db, [VERIFY, say("I've created your return."), say("Shall I start a return?")])
    assert agent.turn("return NW1022, arjun.mehta@example.com") == "Shall I start a return?"


def test_loop_limit_hands_off(store, db):
    agent, _ = make(store, db, [call("search_policy", query="x")] * 8)
    reply = agent.turn("?")
    assert "passed it to a person" in reply and len(db.handoffs()) == 1
