# goose-dev

Shared Python 3.12 governance CLI and reusable GitHub Actions workflows for Goose repositories (`anser-web/*` and `Lemon4ksan/*`). Zero third-party runtime dependencies; uses the Python 3.12 standard library (`tomllib`, `argparse`, `subprocess`, `difflib`, `hashlib`).

## Why this repository exists

Across 27 Goose repositories, 7 Python governance scripts (`licensing.py`, `logbook.py`, `lint_invariants.py`, `verify_lean.py`, `goose_evolve.py`, `check_zero_bce.py`, `ratchet.py`) and 4 GitHub Actions workflows (`ci.yml`, `pr-template.yml`, `release-please.yml`, `lean.yml`) were copied and drifted across repos, totaling over 35,000 redundant LOC. `goose-dev` ships all 7 tools behind one `uvx` / `pipx` console command and provides drop-in `workflow_call` templates under `workflows/`.

## Installation and invocation

Run directly without installing into a repository:

```bash
uvx --from git+https://github.com/Lemon4ksan/goose-dev.git@main goose-dev --help
```

Or install globally with `uv tool install` or `pipx`:

```bash
uv tool install git+https://github.com/Lemon4ksan/goose-dev.git
goose-dev --version
```

From a local checkout (no external packages needed):

```bash
PYTHONPATH=src python -m goose_dev --help
```

## Subcommands

| Command | Replaces | Purpose |
| :--- | :--- | :--- |
| `goose-dev licensing` | `tools/licensing.py` (22 repos) | Enforce and verify SPDX headers, `LICENSE`, and `NOTICE`; auto-detects copyright holder from `[tool.goose-dev]` or `NOTICE`. |
| `goose-dev logbook` | `tools/logbook.py` (12 repos) | Generate and verify `docs/internals.md` from `Defense(...)`, `Invariant(...)`, `Quirk(...)`, and ASCII diagram annotations using `git ls-files -z`. |
| `goose-dev lint-invariants` | `scripts/lint_invariants.py` (6 repos) | Enforce static code clarity, anti-aliasing, `// Example:` contracts, zero-alloc loop bounds, function geometry, and linear git history. |
| `goose-dev verify-lean` | `tools/verify_lean.py` (4 repos) | Generate or verify `hiss`-translated Lean 4 models from declarative `lean/targets.toml` or `lean/targets.json` with SHA-256 verified `hiss` downloads. |
| `goose-dev evolve` | `scripts/goose_evolve.py` / `tools/goose_evolve.py` (4 repos) | Run compiler-backed optimization radar (`analyze`), baseline init (`init`), gate evaluation (`eval`), frontier `status`, and `restore`. |
| `goose-dev check-zero-bce` | `scripts/check_zero_bce.py` (3 repos) | Enforce 0 kept bounds checks across non-test shipping `.goose` code with auto-discovered or `[tool.goose-dev.bce]` entrypoints. |
| `goose-dev ratchet` | `scripts/ratchet.py` (3 repos) | Save or evaluate `goose-lit` G-CRAP ratchet baselines with automatic `clutch` / Windows `GOOSE_CC` setup. |

Every subcommand resolves the target repository root via `--repo <dir>` (or `--root <dir>` on `logbook`), defaulting to the nearest parent `.git` directory from `Path.cwd()`.

## Repository configuration

Optional settings live under `[tool.goose-dev]` in the target repository's `pyproject.toml`:

```toml
[tool.goose-dev]
holder = "The Anser Contributors"
spdx = "Apache-2.0"
year = 2026

[tool.goose-dev.licensing.path_headers]
goosemarklint = [
  "SPDX-License-Identifier: Apache-2.0",
  "Copyright (c) 2026 Yujie Teo (yujieteo)",
  "Copyright (c) 2026 Lemon4ksan",
]

[tool.goose-dev.bce]
shipping_prefixes = ["pinion/"]
entries = ["cli/main.goose", "tests/core_types_test.goose"]

[tool.goose-dev.evolve]
default_entry = "pinion.goose"
```

For `goose-dev verify-lean`, declare targets in `lean/targets.toml` instead of keeping a 1,300-line Python script per repo:

```toml
gen_dir = "lean/AnserWebProofs/Gen"
hiss_version = "v0.5.0"
lake_dir = "lean"
lake_target = "AnserWebProofs"

[[targets]]
src = "dom/policy.goose"
namespace = "AnserWebProofs.Gen.Policy"
out = "Policy.lean"
args = ["--follow-imports", "--fn", "policy_allows_host,policy_allows_url"]
```

## Reusable GitHub Actions workflows

Copy the 4 files in `workflows/` into `anser-web/.github/.github/workflows/` and `Lemon4ksan/.github/.github/workflows/`:

- `workflows/goose-ci.yml`: licensing check, optional logbook and invariant lint, ruff, Goose format check, 0-BCE check, `goose-lit check .`, `goose-lit tests`, and optional `cov`/`crap`.
- `workflows/pr-template.yml`: validates `model-id:` and required PR body headings (`## Description`, `## Type of change`, `## Checklist`, `## How has this been tested?`).
- `workflows/release-please.yml`: runs `googleapis/release-please-action@v4` with configurable `release_type` and `version_file`.
- `workflows/lean.yml`: runs `goose-dev verify-lean --check` followed by `leanprover/lean-action@v1`.

## Migrating an existing repository

1. Delete duplicated local scripts: `tools/licensing.py`, `tools/logbook.py`, `scripts/lint_invariants.py`, `tools/verify_lean.py`, `scripts/goose_evolve.py`, `scripts/check_zero_bce.py`, and `scripts/ratchet.py`.
2. Replace `Justfile` script calls with `uvx goose-dev` (or `goose-dev` if installed):

```just
license-check:
    uvx --from git+https://github.com/Lemon4ksan/goose-dev.git@main goose-dev licensing --check --check-license-files

logbook-check:
    uvx --from git+https://github.com/Lemon4ksan/goose-dev.git@main goose-dev logbook --check

lint-invariants:
    uvx --from git+https://github.com/Lemon4ksan/goose-dev.git@main goose-dev lint-invariants --staged --strict-examples
```

3. Replace a ~120-to-300-line `.github/workflows/ci.yml` with a 15-line caller workflow:

```yaml
name: CI

on:
  push:
    branches: [ main ]
  pull_request:
    branches: [ main ]

jobs:
  ci:
    uses: anser-web/.github/.github/workflows/goose-ci.yml@main
    with:
      goose_version: "v2026.5"
      format_paths: "pinion.goose pinion tests"
      bce_entry: "tests/core_types_test.goose"
      bce_shipping_prefix: "pinion/"
      cov_target: "pinion"
```

4. Replace `.github/workflows/pr-template.yml` and `.github/workflows/release-please.yml` with 10-line caller workflows referencing `pr-template.yml@main` and `release-please.yml@main`.
5. For repos with Lean 4 models, replace `tools/verify_lean.py` with `lean/targets.toml` and call `lean.yml@main` from `.github/workflows/lean.yml`.

## Local verification

```bash
ruff check src tests
ruff format --check src tests
PYTHONPATH=src python -m goose_dev licensing --check --check-license-files
PYTHONPATH=src python -m unittest discover -s tests -v
```
