# TrustDesk build report

Numbers in this report are exactly as measured, including bad ones.

## Shortcuts taken (and why)

- **Local tooling without `uv`.** On the build machine, Windows Application Control blocks the
  `uv.exe` binary. The project is still a standard `uv` project (`pyproject.toml`, dependency
  groups; `uv` is used in the Dockerfile and in CI on Linux). Locally I used a Python 3.12 `venv` +
  `pip install -e .` instead. `uv.lock` is generated on Linux (see Block 6).
- **Returns are whole line items.** `create_return` returns every open unit of the chosen line items;
  partial-quantity returns of a multi-unit line are not supported yet.
- **Fixed store date.** The mock store's "today" is fixed at 2026-11-30 (in `fixtures/store.json`)
  so the 30-day window is deterministic for tests and the benchmark.
