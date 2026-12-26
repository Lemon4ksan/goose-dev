# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Lemon4ksan

set windows-shell := ["powershell.exe", "-NoLogo", "-Command"]

default: check

lint:
    ruff check src tests

fmt:
    ruff format src tests

fmt-check:
    ruff format --check src tests

license-check:
    python -c "import sys; sys.path.insert(0, 'src'); from goose_dev.cli import main; raise SystemExit(main(['licensing', '--check', '--check-license-files']))"

test:
    python -m unittest discover -s tests -v

check: lint license-check test
