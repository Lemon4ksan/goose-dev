# goose-dev agent guide

`goose-dev` packages the 7 shared Python governance tools and 4 reusable GitHub Actions workflows used across `anser-web/*` and `Lemon4ksan/*` Goose repositories.

## Key entry points

- CLI dispatcher: `src/goose_dev/cli.py` (`main`)
- Shared repo discovery and config: `src/goose_dev/common.py` (`find_repo_root`, `load_tool_config`, `detect_copyright_holder`)
- Subcommands: `src/goose_dev/{licensing,logbook,lint_invariants,verify_lean,evolve,check_zero_bce,ratchet}.py`
- Reusable workflows: `workflows/{goose-ci,pr-template,release-please,lean}.yml`
- Tests: `tests/test_cli.py`

## Invariants

- Python 3.12+ stdlib only; no third-party packages in `[project.dependencies]`.
- Never derive the target repository from `Path(__file__)`; always use `find_repo_root`.
- Every source file carries an Apache-2.0 SPDX header verified by `python -m goose_dev licensing --check --check-license-files`.
- `ruff check src tests`, `ruff format --check src tests`, and `python -m unittest discover -s tests -v` must exit 0.
