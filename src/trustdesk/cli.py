"""Command line: `trustdesk chat`, `trustdesk owner ...`, `trustdesk bench ...`."""

from __future__ import annotations

import json
import uuid

import typer

from trustdesk.config import get_settings
from trustdesk.db import Database

app = typer.Typer(no_args_is_help=True, add_completion=False)
owner_app = typer.Typer(no_args_is_help=True, help="Store-owner approval inbox.")
app.add_typer(owner_app, name="owner")


def _db() -> Database:
    return Database(get_settings().database_path)


@app.command()
def chat(show_tools: bool = typer.Option(False, "--show-tools", help="Print tool calls and audit rows.")):
    """Chat with TrustDesk in the terminal (fresh mock store each run)."""
    from trustdesk.agent import TrustDeskAgent
    from trustdesk.llm import make_llm
    from trustdesk.store import MockStore

    db = _db()
    session_id = f"cli-{uuid.uuid4().hex[:8]}"
    agent = TrustDeskAgent(MockStore(), db, make_llm("agent", db), session_id, channel="cli")
    typer.echo(f"TrustDesk (session {session_id}). You're talking to an AI assistant. Ctrl+C to quit.\n")
    seen = 0
    while True:
        try:
            text = input("you> ").strip()
        except (EOFError, KeyboardInterrupt):
            typer.echo()
            break
        if not text:
            continue
        typer.echo(f"\nassistant> {agent.turn(text)}\n")
        if show_tools:
            rows = db.audit_rows(session_id)
            for r in rows[seen:]:
                typer.echo(f"   [audit #{r['id']}] {r['tool']} {r['args_json']} -> {r['status']}")
            seen = len(rows)
    calls = db.llm_calls(session_id)
    typer.echo(
        f"{len(calls)} LLM calls, {sum(c['input_tokens'] for c in calls)} in / "
        f"{sum(c['output_tokens'] for c in calls)} out tokens, ${sum(c['cost_usd'] for c in calls):.4f} list price"
    )


@owner_app.command("list")
def owner_list(status: str = "pending"):
    """List approvals (pending by default)."""
    for a in _db().approvals(status=status or None):
        typer.echo(json.dumps(a))


@owner_app.command("audit")
def owner_audit(session_id: str):
    """Print the audit log of one session."""
    for r in _db().audit_rows(session_id):
        typer.echo(json.dumps(r))


if __name__ == "__main__":
    app()
