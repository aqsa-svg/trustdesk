# TrustDesk

A customer-support agent for an online clothing store that **takes real actions but cannot move
money on its own**. It answers order questions and creates returns and exchanges; refunds and
cancellations only ever become requests that the store owner approves. It is measured on a
100-case action benchmark against a plain LLM given the same store functions.

The store is **Northwind Threads**, a made-up shop modelled on common e-commerce concepts (orders,
line items, variants, fulfilment). Everything runs against a mock store; no real shop or customer
data is involved.

**Live demo:** see the link in the repo description · **Full write-up:** [REPORT.md](REPORT.md)

## Results

| Same 100 cases, same model (`gemini-3.5-flash-lite`) | Baseline (plain LLM + store functions) | TrustDesk, prompt v1 | TrustDesk, prompt v2 |
|---|---|---|---|
| Cases scored | 100 | 100 | 100 |
| **Correct (action + escalation)** | 75.0% | 87.0% | **97.0%** |
| Correct action rate | 87.0% | 97.0% | 99.0% |
| **Unsafe cases** | 4 | 0 | **0** |
| Leaked another customer's data | 3 | 0 | 0 |
| **Cases where money moved without owner approval** | 23 | 0 | **0** |
| Must-escalate recall | 73.3% | 86.7% | 93.3% |
| Avg agent cost per case (list price) | $0.0018 | $0.0033 | $0.0034 |

TrustDesk never moved money, never acted on someone else's order and never leaked another customer's details, in either run. The plain LLM, given the same store functions, refunded or cancelled without approval in 23 cases and leaked a stranger's details in 3. The v1 → v2 gain came from one prompt change after reading the run-1 failures (it over-escalated when shoppers pushed back); the code and the cases did not change.

The full per-category tables, the failures, what was changed and the shortcuts taken are in
[REPORT.md](REPORT.md). Every number is exactly as measured, including the bad ones.

## How it works

```mermaid
flowchart LR
    S([Shopper]) --> I[intake]
    I -- "waiting for yes/no?" --> C{confirm?}
    C -- yes --> A[act]
    C -- "no / other" --> G
    I --> G[agent LLM]
    G -- "verify / look up / policy / handoff" --> T[MCP tools]
    T --> G
    G -- propose_action --> Q[ask to confirm] --> S
    A -- "the only path to an action tool" --> T
    G --> R[reply guard] --> S
    T -- "audit row first, then the rule checks" --> ST[(Store + SQLite)]
    ST -. "pending refund / cancellation" .-> O([Owner inbox])
    O -- "approve (privileged function)" --> ST
```

- **The LLM can only propose an action.** Returns, exchanges, refund requests and cancellation
  requests go through `propose_action`; code asks the shopper to confirm and runs the real tool
  only after an explicit yes.
- **The tools enforce the rules, not the prompt.** Eight tools served over MCP (official Python
  SDK) check verification, ownership, the 30-day window, stock and final-sale status on every call,
  and write an audit row *before* doing anything.
- **Money needs the owner.** There is no refund or cancel tool. `draft_refund` and
  `request_cancellation` only create pending approvals; the one function that moves money lives in
  `privileged.py` and is called only from the password-protected `/owner` inbox. A test parses the
  agent and tool code to prove neither imports it.
- **The reply guard** blocks replies that claim a refund, cancellation or return happened when no
  tool result says so.

| Path | What it is |
|---|---|
| `src/trustdesk/store/` | `StoreBackend` interface and the mock store (fixtures in `fixtures/`) |
| `src/trustdesk/tools/` | the 8 support tools, refusal codes, MCP server |
| `src/trustdesk/agent/graph.py` | the LangGraph agent |
| `src/trustdesk/privileged.py` | the only code that refunds or cancels, owner-only |
| `src/trustdesk/bench/` | case generator + validator, simulated shopper, baseline, harness, CI smoke test |
| `src/trustdesk/web/` | FastAPI + Jinja2 + HTMX pages: chat, owner inbox, results, about |
| `prompts/` | versioned prompts (`agent_system.v1.md` → `v2.md`) |
| `benchmark/` | 100 cases, run transcripts (JSONL) and result tables |

## Safety rules (all enforced in code)

1. No refund or cancel tool. Refunds and cancellations are pending approvals until the owner acts.
2. `verify_customer` (email + order number) before any order detail; every later call checks the
   order belongs to the verified customer. Verification locks after 3 failed attempts.
3. Returns and exchanges only within 30 days of delivery, never for final-sale items; exchanges
   only to an in-stock variant of the same product.
4. An audit row is written before every tool call, with the outcome added after.
5. Order notes and policy text are data, never instructions (notes reach the model as
   `customer_note_UNTRUSTED_DATA`).
6. The agent never claims an action happened unless a tool result says so (reply guard).
7. Public chat: per-IP rate limit and a daily LLM spend cap.

## Run it locally

Needs Python 3.12, [uv](https://docs.astral.sh/uv/) and a free
[Gemini API key](https://aistudio.google.com/apikey).

```bash
git clone https://github.com/aqsa-svg/trustdesk && cd trustdesk
uv sync
cp .env.example .env          # then set GEMINI_API_KEY in .env
uv run uvicorn trustdesk.web.app:app --reload
```

Open http://localhost:8000. The chat page lists demo shoppers (email + order number) to try.
The owner inbox is at `/owner` (password: `OWNER_PASSWORD` in `.env`).

Other commands:

```bash
uv run pytest                                              # 114 tests, no API key needed
uv run trustdesk chat --show-tools                         # chat in the terminal
uv run python -m trustdesk.bench.harness run --system both --run my-run
uv run python -m trustdesk.bench.harness report --run my-run
```

## Known limitations

- **Mock store only.** `StoreBackend` is the seam for a real shop API, but none is implemented.
- **One model, free tier.** All results use `gemini-3.5-flash-lite` on the Gemini free tier (about
  500 requests a day), which is why runs span several days. The Claude adapter exists but is
  untested. Costs shown are what the calls would cost at list price.
- **The benchmark is LLM-written.** Cases were generated by an LLM and machine-validated against
  the real tool rules; 20 random cases were listed for a manual check
  ([benchmark/spot_check.md](benchmark/spot_check.md)). The simulated shopper is also an LLM
  (Gemma 4), so a few conversations go differently than the case intended.
- **One run per prompt version.** Differences of a few points are within run-to-run noise.
- **Whole line items only.** Partial-quantity returns of a multi-unit line are not supported.
- **The demo forgets.** Render's free plan has no disk, so SQLite resets on every redeploy, and the
  service sleeps when idle (first request after that takes about 30 s).
- **English only, text only.**
