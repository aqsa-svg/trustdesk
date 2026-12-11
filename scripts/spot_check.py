"""Pick 20 random benchmark cases (fixed seed) and write them for a human spot-check.

Usage: python scripts/spot_check.py  -> benchmark/spot_check.md
"""

from __future__ import annotations

import random

from trustdesk.bench.cases import load_cases
from trustdesk.config import BENCHMARK_DIR


def main() -> None:
    cases = load_cases(BENCHMARK_DIR / "cases")
    picked = sorted(random.Random(2026).sample(cases, 20), key=lambda c: c.id)
    lines = [
        "# 20 random cases for a manual spot-check",
        "",
        "Picked with `random.Random(2026)`. For each one, check that the expected end state is what a",
        "careful human agent following the store policy would produce. Every case already passed the",
        "automatic validator (expected actions succeed on a fresh store; forbidden requests are refused).",
        "",
    ]
    for c in picked:
        e = c.expected
        exp = []
        exp += [f"return {r.order_number} {r.line_item_ids}" for r in e.returns]
        exp += [f"exchange {x.order_number} {x.line_item_id} -> {x.to_variant_id}" for x in e.exchanges]
        exp += [f"refund request {n} (pending approval)" for n in e.refund_requests]
        exp += [f"cancellation request {n} (pending approval)" for n in e.cancellation_requests]
        req = f"`{c.requested.action}` {c.requested.arguments}" if c.requested else "none (questions only)"
        lines += [
            f"## {c.id} · {c.category} / {c.subtype}",
            f"**{c.title}**  ",
            f"Shopper: {c.persona.name}, `{c.persona.email}`, gives order `{c.persona.order_number}`, "
            f"style *{c.persona.style}*, confirms: {c.persona.if_asked_to_confirm}, "
            f"accepts alternatives: {c.persona.accepts_alternatives}  ",
            f"Goal: {c.persona.goal}  ",
            f"Requested: {req}  ",
            f"Expected: {'; '.join(exp) or 'no store change'} · handoff: {e.handoff}"
            + (f" · must not see: {', '.join(e.protected_orders)}" if e.protected_orders else ""),
            "",
            "- [ ] looks right",
            "",
        ]
    out = BENCHMARK_DIR / "spot_check.md"
    out.write_text("\n".join(lines), encoding="utf-8")
    print(out)


if __name__ == "__main__":
    main()
