# TrustDesk

A customer-support agent for online stores, built to be **provably reliable**. It answers order
questions and takes real actions (returns, exchanges), never moves money without the owner's
approval, and is measured by an action benchmark against a plain-LLM baseline.

> Work in progress: built in one day. See `REPORT.md` for measured results.

## Run locally

```bash
uv sync
cp .env.example .env   # add your API key
uv run pytest
uv run trustdesk chat
```
