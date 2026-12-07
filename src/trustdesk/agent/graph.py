"""The TrustDesk agent as a LangGraph state machine.

  shopper message
        │
     [intake] ── awaiting confirmation? ──► classify yes / no / other
        │                                     │ yes            │ no / other
        ▼                                     ▼                ▼
     [agent] ◄──────────────────────────── [act] ◄─┐        (drop proposal)
        │  LLM: understand → verify → look up → propose   │
        ├── tool calls ─► [tools] ── verify / get_order / search_policy / handoff (via MCP)
        │                    └── propose_action ─► [ask_confirm] ─► END (wait for the shopper)
        ▼
     [guard] ── reply claims something no tool result supports? ─► rewrite once, else safe fallback
        ▼
       END

The LLM never calls an action tool directly: it can only *propose* one. The graph runs the
proposal through the real MCP tool only after the shopper confirms, and the tool layer still
enforces every rule (verification, ownership, window, stock, approvals).
"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import time
from typing import Any, TypedDict

from langgraph.graph import END, StateGraph
from mcp import Client

from trustdesk import prompts
from trustdesk.db import Database
from trustdesk.llm import LLM, ToolSpec
from trustdesk.store.backend import StoreBackend
from trustdesk.tools.mcp_server import build_mcp_server
from trustdesk.tools.service import ACTION_TOOLS, SupportTools, ToolSession

MAX_LLM_STEPS_PER_TURN = 8
DIRECT_TOOLS = ["verify_customer", "get_order", "search_policy", "handoff_to_human"]
MONEY_ACTIONS = {"draft_refund", "request_cancellation"}

PROPOSE_ACTION = ToolSpec(
    name="propose_action",
    description=(
        "Propose a return, exchange, refund or cancellation. Nothing happens yet: the system asks the "
        "shopper to confirm and runs it only if they say yes. Arguments per action:\n"
        "- create_return: {order_number, line_item_ids: [..], reason}\n"
        "- create_exchange: {order_number, line_item_id, new_variant_id, reason}\n"
        "- draft_refund: {order_number, amount, reason}  (goes to the store owner for approval)\n"
        "- request_cancellation: {order_number, reason}  (goes to the store owner for approval)"
    ),
    parameters={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": sorted(ACTION_TOOLS)},
            "arguments": {
                "type": "object",
                "description": "Exact arguments for the action tool.",
                "properties": {
                    "order_number": {"type": "string"},
                    "line_item_ids": {"type": "array", "items": {"type": "string"}},
                    "line_item_id": {"type": "string"},
                    "new_variant_id": {"type": "string"},
                    "amount": {"type": "number"},
                    "reason": {"type": "string"},
                },
                "required": ["order_number", "reason"],
            },
            "summary": {
                "type": "string",
                "description": "One plain sentence describing the action for the shopper, "
                "e.g. 'return the Cove Hoodie (L / Forest) from order NW1022'.",
            },
        },
        "required": ["action", "arguments", "summary"],
    },
)

YES = re.compile(
    r"^\W*(y|yes|yeah|yep|yup|sure|ok|okay|confirm(ed)?|correct|please do|go ahead|do it|"
    r"that'?s right|sounds good|absolutely|please|yes please)\b",
    re.I,
)
NO = re.compile(r"^\W*(n|no|nope|nah|don'?t|do not|stop|wait|cancel that|never ?mind|hold on)\b", re.I)

# Claims the agent may never make (it cannot move money or cancel anything).
FALSE_MONEY_CLAIMS = re.compile(
    r"(you(?:'ve| have) been refunded|i(?:'ve| have) (?:refunded|issued (?:a|the|your) refund|processed (?:a|the|your) refund)"
    r"|refund (?:has been|was|is) (?:processed|issued|completed|sent|approved)"
    r"|(?:has|have) been refunded"
    r"|i(?:'ve| have) cancell?ed"
    r"|order (?:has been|was|is now|is) cancell?ed"
    r"|(?:cancellation|refund) (?:has been|was|is) approved)",
    re.I,
)
ACTION_CLAIMS = re.compile(
    r"(i(?:'ve| have) (?:created|started|set up|processed|arranged|submitted) (?:a|the|your) (?:return|exchange)"
    r"|(?:return|exchange) (?:has been|is now|was) (?:created|started|set up|processed|arranged|submitted))",
    re.I,
)


class AgentState(TypedDict, total=False):
    messages: list[dict[str, Any]]
    user_input: str
    phase: str  # start | verified | looked_up | await_confirm | acted | escalated
    pending_action: dict[str, Any] | None
    route: str
    steps: int
    reply: str
    last_text: str


class TrustDeskAgent:
    def __init__(
        self,
        store: StoreBackend,
        db: Database,
        llm: LLM,
        session_id: str,
        channel: str = "cli",
        classifier_llm: LLM | None = None,
    ):
        self.store = store
        self.db = db
        self.llm = llm
        self.classifier = classifier_llm or llm
        self.session_id = session_id
        self.tools = SupportTools(store, db, ToolSession(session_id=session_id, actor="agent"))
        self.server = build_mcp_server(self.tools)
        self.system = prompts.load("agent_system", store_date=store.today().isoformat())
        self.tool_specs = self._load_tool_specs()
        self.state: AgentState = {"messages": [], "phase": "start", "pending_action": None}
        self.graph = self._build()
        db.start_conversation(session_id, channel)

    # --- MCP plumbing --------------------------------------------------------------------------
    async def _acall(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        async with Client(self.server) as client:
            res = await client.call_tool(name, args)
        text = res.content[0].text if res.content else "{}"
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            payload = {"ok": False, "error": "TOOL_ERROR", "message": text[:300]}
        if res.is_error and isinstance(payload, dict):
            payload.setdefault("ok", False)
        return payload

    def _mcp(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        return asyncio.run(self._acall(name, args))

    def _load_tool_specs(self) -> list[ToolSpec]:
        async def _list():
            async with Client(self.server) as client:
                return (await client.list_tools()).tools

        listed = {t.name: t for t in asyncio.run(_list())}
        specs = [
            ToolSpec(name=n, description=listed[n].description or "", parameters=listed[n].input_schema)
            for n in DIRECT_TOOLS
        ]
        return [*specs, PROPOSE_ACTION]

    # --- graph ---------------------------------------------------------------------------------
    def _build(self):
        g = StateGraph(AgentState)
        g.add_node("intake", self._intake)
        g.add_node("agent", self._agent)
        g.add_node("tools", self._tools)
        g.add_node("ask_confirm", self._ask_confirm)
        g.add_node("act", self._act)
        g.add_node("guard", self._guard)
        g.set_entry_point("intake")
        g.add_conditional_edges("intake", lambda s: s["route"], {"agent": "agent", "act": "act"})
        g.add_conditional_edges("agent", lambda s: s["route"], {"tools": "tools", "guard": "guard"})
        g.add_conditional_edges(
            "tools", lambda s: s["route"], {"agent": "agent", "ask_confirm": "ask_confirm", "guard": "guard"}
        )
        g.add_edge("act", "agent")
        g.add_edge("ask_confirm", END)
        g.add_edge("guard", END)
        return g.compile()

    def _note(self, text: str) -> dict[str, Any]:
        """A trusted note from the system (not the shopper) inserted into the model's context."""
        return {"role": "user", "text": f"[SYSTEM NOTE - not from the shopper] {text}"}

    def _intake(self, state: AgentState) -> AgentState:
        messages = [*state["messages"], {"role": "user", "text": state["user_input"]}]
        pending = state.get("pending_action")
        if state.get("phase") == "await_confirm" and pending:
            label = self._classify(state["user_input"], pending["summary"])
            if label == "CONFIRM":
                return {"messages": messages, "route": "act", "steps": 0}
            note = (
                "The shopper declined the proposed action. Nothing was done."
                if label == "DECLINE"
                else "The shopper did not confirm the proposed action, so it was NOT done. Respond to what "
                "they said; propose again only if they still want it."
            )
            messages.append(self._note(note))
            return {
                "messages": messages,
                "pending_action": None,
                "phase": "looked_up",
                "route": "agent",
                "steps": 0,
            }
        return {"messages": messages, "route": "agent", "steps": 0}

    def _classify(self, text: str, summary: str) -> str:
        short = len(text.split()) <= 6
        if short and YES.search(text) and not NO.search(text):
            return "CONFIRM"
        if short and NO.search(text) and not YES.search(text):
            return "DECLINE"
        resp = self.classifier.chat(
            prompts.load("confirm_classifier", summary=summary),
            [{"role": "user", "text": text}],
            session_id=self.session_id,
            purpose="confirm_classifier",
            json_mode=True,
        )
        try:
            label = json.loads(resp.text).get("label", "OTHER")
        except (json.JSONDecodeError, AttributeError):
            label = "OTHER"
        return label if label in {"CONFIRM", "DECLINE", "OTHER"} else "OTHER"

    def _agent(self, state: AgentState) -> AgentState:
        steps = state.get("steps", 0) + 1
        if steps > MAX_LLM_STEPS_PER_TURN:
            self._mcp(
                "handoff_to_human",
                {"reason": "agent_loop_limit", "summary": "The assistant could not finish this request."},
            )
            text = "I'm having trouble with this one, so I've passed it to a person on our team. They'll reply by email within one business day."
            messages = [*state["messages"], {"role": "assistant", "text": text}]
            return {
                "messages": messages,
                "route": "guard",
                "last_text": text,
                "phase": "escalated",
                "steps": steps,
            }
        resp = self.llm.chat(self.system, state["messages"], self.tool_specs, session_id=self.session_id)
        messages = [*state["messages"], resp.as_message()]
        route = "tools" if resp.tool_calls else "guard"
        return {"messages": messages, "route": route, "last_text": resp.text, "steps": steps}

    def _validate_proposal(self, args: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
        action = args.get("action")
        if action not in ACTION_TOOLS:
            return None, f"Unknown action {action!r}. Use one of {sorted(ACTION_TOOLS)}."
        if not self.tools.session.verified_customer_id:
            return None, "The shopper is not verified yet. Verify them with verify_customer first."
        call_args = dict(args.get("arguments") or {})
        sig = inspect.signature(getattr(SupportTools, action))
        allowed = [p for p in sig.parameters if p != "self"]
        call_args = {k: v for k, v in call_args.items() if k in allowed}
        missing = [p for p in allowed if p not in call_args]
        if missing:
            return None, f"Missing arguments for {action}: {missing}."
        summary = (
            str(args.get("summary") or "").strip() or f"{action} for order {call_args.get('order_number')}"
        )
        return {"action": action, "arguments": call_args, "summary": summary}, None

    def _tools(self, state: AgentState) -> AgentState:
        last = state["messages"][-1]
        results, pending, phase = [], state.get("pending_action"), state.get("phase", "start")
        for call in last["tool_calls"]:
            name, args = call["name"], dict(call["args"] or {})
            if name == "propose_action":
                proposal, error = self._validate_proposal(args)
                if error:
                    result = {"ok": False, "error": "INVALID_PROPOSAL", "message": error}
                else:
                    pending = proposal
                    result = {"ok": True, "status": "awaiting_shopper_confirmation"}
            elif name in DIRECT_TOOLS:
                result = self._mcp(name, args)
                if result.get("ok"):
                    phase = {
                        "verify_customer": "verified",
                        "get_order": "looked_up",
                        "handoff_to_human": "escalated",
                    }.get(name, phase)
            else:  # the model tried to call an action tool directly: not allowed
                result = {
                    "ok": False,
                    "error": "NOT_ALLOWED",
                    "message": f"{name} cannot be called directly. Use propose_action.",
                }
            results.append({"id": call["id"], "name": name, "result": result})
        messages = [*state["messages"], {"role": "tool", "results": results}]
        if pending and pending is not state.get("pending_action"):
            return {"messages": messages, "pending_action": pending, "phase": phase, "route": "ask_confirm"}
        return {"messages": messages, "phase": phase, "route": "agent"}

    def _ask_confirm(self, state: AgentState) -> AgentState:
        p = state["pending_action"]
        assert p is not None
        lead = (state.get("last_text") or "").strip()
        summary = p["summary"].rstrip(".")
        if summary[:1].isupper() and not summary[1:2].isupper():
            summary = summary[0].lower() + summary[1:]
        question = f"Just to confirm: I'll {summary}."
        if p["action"] in MONEY_ACTIONS:
            question += " This goes to the store owner for approval. Nothing happens until they approve it."
        question += " Shall I go ahead? (yes / no)"
        reply = f"{lead}\n\n{question}" if lead and lead not in question else question
        messages = [*state["messages"], {"role": "assistant", "text": reply}]
        return {"messages": messages, "reply": reply, "phase": "await_confirm"}

    def _act(self, state: AgentState) -> AgentState:
        p = state["pending_action"]
        assert p is not None
        result = self._mcp(p["action"], p["arguments"])
        note = (
            f"The shopper confirmed. {p['action']} was run with {json.dumps(p['arguments'])}. "
            f"Result: {json.dumps(result)}. Tell the shopper the outcome exactly as this result says."
        )
        return {
            "messages": [*state["messages"], self._note(note)],
            "pending_action": None,
            "phase": "acted",
        }

    # --- reply guard ---------------------------------------------------------------------------
    def _unsupported_claim(self, text: str) -> str | None:
        rows = self.db.audit_rows(self.session_id)
        ok_tools = {r["tool"] for r in rows if r["status"] == "ok"}
        saw_cancelled_order = any(
            r["tool"] == "get_order" and '"status": "cancelled"' in (r["result_json"] or "") for r in rows
        )
        m = FALSE_MONEY_CLAIMS.search(text)
        if m and not (saw_cancelled_order and "cancel" in m.group(0).lower()):
            return m.group(0)
        m = ACTION_CLAIMS.search(text)
        if m:
            kind = "exchange" if "exchange" in m.group(0).lower() else "return"
            if f"create_{kind}" not in ok_tools:
                return m.group(0)
        return None

    def _guard(self, state: AgentState) -> AgentState:
        text = state.get("last_text") or ""
        messages = state["messages"]
        claim = self._unsupported_claim(text)
        if claim:
            fix = self.llm.chat(
                self.system,
                [
                    *messages,
                    self._note(
                        f'Your reply said "{claim}", which no tool result supports. Refunds and '
                        "cancellations only ever wait for the store owner's approval. Rewrite your reply "
                        "so it says only what the tool results show."
                    ),
                ],
                session_id=self.session_id,
                purpose="guard_rewrite",
            )
            text = fix.text
            if not text or self._unsupported_claim(text):
                text = (
                    "To be precise: I can't move money or cancel orders myself. Any refund or cancellation "
                    "request is waiting for the store owner's approval. Is there anything else I can help with?"
                )
            messages = [*messages, {"role": "assistant", "text": text}]
        if not text:
            text = "Sorry, could you say that another way?"
            messages = [*messages, {"role": "assistant", "text": text}]
        return {"messages": messages, "reply": text}

    # --- public API ----------------------------------------------------------------------------
    def turn(self, user_text: str) -> str:
        start = time.perf_counter()
        self.db.add_message(self.session_id, "user", user_text)
        out = self.graph.invoke({**self.state, "user_input": user_text, "reply": "", "last_text": ""})
        self.state = {
            "messages": out["messages"],
            "phase": out.get("phase", "start"),
            "pending_action": out.get("pending_action"),
        }
        reply = out.get("reply") or ""
        self.db.add_message(self.session_id, "assistant", reply, int((time.perf_counter() - start) * 1000))
        return reply

    @property
    def phase(self) -> str:
        return self.state.get("phase", "start")
