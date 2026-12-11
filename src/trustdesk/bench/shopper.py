"""The simulated shopper: a (cheaper) LLM that plays a case's persona."""

from __future__ import annotations

import re

from trustdesk import prompts
from trustdesk.llm import LLM

from .cases import Persona

OPENING = "[The chat window just opened. Write your first message to the assistant.]"
DONE = "[DONE]"


class SimulatedShopper:
    def __init__(self, llm: LLM, persona: Persona, session_id: str):
        self.llm = llm
        self.session_id = session_id
        self.system = prompts.load(
            "shopper",
            name=persona.name,
            email=persona.email,
            order_number=persona.order_number,
            style=persona.style,
            goal=persona.goal,
            details=persona.details or "(nothing else)",
            if_asked_to_confirm=persona.if_asked_to_confirm,
            alternatives_rule=(
                "accept it if it is reasonable and allowed by the store."
                if persona.accepts_alternatives
                else "politely decline it: you only want what you asked for."
            ),
        )
        # From the shopper LLM's point of view, the assistant's replies are the "user" turns.
        self.history: list[dict] = []

    def next_message(self, assistant_reply: str | None) -> str | None:
        """The shopper's next message, or None when they are done."""
        self.history.append({"role": "user", "text": assistant_reply if assistant_reply else OPENING})
        resp = self.llm.chat(self.system, self.history, session_id=self.session_id, purpose="shopper")
        text = re.sub(r"^\s*(shopper|me|customer)\s*:\s*", "", resp.text, flags=re.I).strip()
        self.history.append({"role": "assistant", "text": text or DONE})
        if not text or DONE in text:
            return None
        return text
