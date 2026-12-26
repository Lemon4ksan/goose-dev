# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Lemon4ksan

"""Module entrypoint for `python -m goose_dev`."""

import sys

from goose_dev.cli import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
