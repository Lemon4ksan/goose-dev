# Contributing

## Development workflow

- Use Conventional Commits (`feat:`, `fix:`, `refactor:`, `docs:`, `test:`, `chore:`).
- Keep linear git history (rebase or fast-forward; no merge commits).
- Include Apache-2.0 SPDX headers on every tracked Python, shell, and Justfile source file.
- Keep zero third-party runtime dependencies in `pyproject.toml`.

## Required checks before opening a PR

```bash
ruff check src tests
ruff format --check src tests
PYTHONPATH=src python -m goose_dev licensing --check --check-license-files
PYTHONPATH=src python -m unittest discover -s tests -v
```
