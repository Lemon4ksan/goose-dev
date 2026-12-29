# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Lemon4ksan

"""Top-level CLI dispatcher for `goose-dev`."""

from __future__ import annotations

import sys
from collections.abc import Callable, Sequence

from goose_dev import (
    __version__,
    check_zero_bce,
    deps_update,
    evolve,
    licensing,
    lint_invariants,
    logbook,
    ratchet,
    verify_lean,
)

COMMANDS: dict[str, tuple[str, Callable[[Sequence[str] | None], int]]] = {
    "licensing": (
        "Enforce and validate SPDX license headers, LICENSE, and NOTICE",
        licensing.main,
    ),
    "logbook": (
        "Generate and validate docs/internals.md from source logbook annotations",
        logbook.main,
    ),
    "lint-invariants": (
        "Run static invariant checks (clarity, anti-aliasing, geometry, history)",
        lint_invariants.main,
    ),
    "verify-lean": (
        "Generate or verify hiss-translated Lean 4 models from declarative targets",
        verify_lean.main,
    ),
    "evolve": (
        "Run compiler-backed optimization radar and Pareto evolution campaigns",
        evolve.main,
    ),
    "check-zero-bce": (
        "Enforce zero kept bounds checks across non-test shipping .goose files",
        check_zero_bce.main,
    ),
    "ratchet": (
        "Evaluate or save goose-lit G-CRAP ratchet baselines",
        ratchet.main,
    ),
    "deps-update": (
        "Check and update pinned Goose imports, specs, release URLs, and Dockerfile ARGs",
        deps_update.main,
    ),
}


def print_help() -> None:
    lines = [
        f"goose-dev {__version__}",
        "",
        "Usage: goose-dev <command> [args...]",
        "",
        "Commands:",
    ]
    for name, (desc, _) in COMMANDS.items():
        lines.append(f"  {name:<18} {desc}")
    lines.extend(
        [
            "",
            "Options:",
            "  -h, --help         Show this help message and exit",
            "  -V, --version      Show version and exit",
            "",
            "Run `goose-dev <command> --help` for command-specific options.",
        ]
    )
    print("\n".join(lines))


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in {"-h", "--help", "help"}:
        if len(args) >= 2 and args[0] == "help" and args[1] in COMMANDS:
            return COMMANDS[args[1]][1](["--help"])
        print_help()
        return 0
    if args[0] in {"-V", "--version", "version"}:
        print(f"goose-dev {__version__}")
        return 0

    cmd = args[0]
    entry = COMMANDS.get(cmd)
    if entry is None:
        print(f"Error: unknown command '{cmd}'. Run `goose-dev --help`.", file=sys.stderr)
        return 2
    return int(entry[1](args[1:]))


if __name__ == "__main__":
    raise SystemExit(main())
