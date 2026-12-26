# Architecture

`goose-dev` is a zero-dependency Python 3.12 package (`src/goose_dev/`) paired with reusable GitHub Actions workflow templates (`workflows/`).

## Module layout

- `src/goose_dev/common.py`: repository root resolution (`find_repo_root`), `[tool.goose-dev]` loader via stdlib `tomllib`, copyright holder detection from `NOTICE`, `.litconfig` parser, `GOOSE_CC` / `clutch` configuration, and `goose` / `goose-lit` discovery.
- `src/goose_dev/cli.py`: top-level command table and argument forwarding to each subcommand module.
- `src/goose_dev/licensing.py`: SPDX header parser/normalizer supporting `//`, `#`, `::`, and `--` comment styles, shebang preservation, legacy `REM` cleanup, per-path header overrides, and root `LICENSE`/`NOTICE` checks.
- `src/goose_dev/logbook.py`: parses `=== Title ===` ASCII diagrams and `Defense(...)`/`Invariant(...)`/`Quirk(...)` annotations across git-tracked `.goose`, `.c`, and `.h` sources, validates `Cost:` clauses and `file:` line links, and emits or checks `docs/internals.md`.
- `src/goose_dev/lint_invariants.py`: static invariant checks on staged, diff-base, or full-repo `.goose` files (engineering clarity, anti-aliasing, `// Example:` contracts, loop allocation ban, nesting ceiling, function geometry, merge-commit ban).
- `src/goose_dev/verify_lean.py`: loads declarative Lean target manifests (`lean/targets.toml`, `lean/targets.json`, or `[tool.goose-dev.lean]`), resolves or downloads SHA-256 verified `hiss` binaries, diffs generated `.lean` files against committed outputs, flags stale generated files, and optionally runs `lake build`.
- `src/goose_dev/evolve.py`: compiler-backed evolutionary optimization loop using stock `goose check --stats --bce-lines --stacks` (or `--export-facts` when available), `goose-lit`, and a persistent Pareto ledger under `.lit/evolve/`.
- `src/goose_dev/check_zero_bce.py`: runs `goose check --bce-lines` across mapped or auto-discovered entrypoints and fails on any kept bounds checks in non-test shipping `.goose` files.
- `src/goose_dev/ratchet.py`: wraps `goose-lit crap` for `--save` and `--delta` baseline gating.

## Design constraints

- Zero third-party Python dependencies so `uvx` and `python -m goose_dev` start immediately without native wheel builds.
- Every tool must resolve paths relative to the caller's target repository (`--repo` or `Path.cwd()`), never relative to `__file__`.
- Workflows in `workflows/` use `on: workflow_call` with minimal `contents: read` permissions (except `release-please.yml`, which requires `contents: write` and `pull-requests: write`).
