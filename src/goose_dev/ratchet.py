# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Lemon4ksan

"""CI G-CRAP ratchet delta gate and baseline comparator (`goose-dev ratchet`)."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from goose_dev.common import (
    configure_goose_cc,
    find_or_build_goose_lit,
    find_repo_root,
    using_clutch,
)

__all__ = [
    "build_parser",
    "configure_goose_cc",
    "find_or_build_goose_lit",
    "main",
    "using_clutch",
]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="goose-dev ratchet",
        description="Evaluate or save goose-lit G-CRAP ratchet baselines.",
    )
    parser.add_argument("--repo", type=Path, default=None, help="Repository root directory")
    parser.add_argument("--save", action="store_true", help="Save G-CRAP baseline snapshot")
    parser.add_argument(
        "--delta",
        type=float,
        default=5.0,
        help="Allowable G-CRAP delta tolerance (default: 5.0)",
    )
    parser.add_argument(
        "--cov-profile",
        type=str,
        default="",
        help="Path to real .gcrap-cov profile",
    )
    parser.add_argument(
        "--require-cov",
        action="store_true",
        help="Fail if no real coverage profile is loaded",
    )
    parser.add_argument(
        "--baseline-file",
        type=str,
        default="",
        help="Path to baseline file (default: <repo>/.lit/baseline)",
    )
    parser.add_argument(
        "--target",
        type=str,
        default=".",
        help="Target path passed to `goose-lit crap` (default: .)",
    )
    parser.add_argument(
        "--cc",
        type=str,
        default="",
        help="Explicit C compiler override (sets GOOSE_CC before running goose-lit)",
    )
    parser.add_argument(
        "--no-clutch",
        action="store_true",
        help="Disable automatic clutch C-backend selection (sets GOOSE_NO_CLUTCH=1)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    root = find_repo_root(args.repo)

    baseline_file = Path(args.baseline_file) if args.baseline_file else root / ".lit" / "baseline"
    if not baseline_file.is_absolute():
        baseline_file = (root / baseline_file).resolve()

    if not args.save and not baseline_file.exists():
        print(
            f"Error: Baseline file not found at {baseline_file}. Run with --save first.",
            file=sys.stderr,
        )
        return 1

    lit_bin = find_or_build_goose_lit(root)
    if lit_bin is None:
        print(
            f"Error: goose-lit binary not found in PATH or beside {root.name}.",
            file=sys.stderr,
        )
        return 1

    cov_args: list[str] = []
    if args.cov_profile:
        cov_args.extend(["--cov", args.cov_profile])
    if args.require_cov:
        cov_args.append("--require-cov")

    env = dict(os.environ)
    if args.no_clutch:
        env["GOOSE_NO_CLUTCH"] = "1"
    if args.cc:
        env["GOOSE_CC"] = args.cc
    configure_goose_cc(root, env)

    if args.save:
        baseline_file.parent.mkdir(parents=True, exist_ok=True)
        print(f"Saving G-CRAP baseline snapshot to {baseline_file}...")
        cmd = [
            str(lit_bin),
            "crap",
            args.target,
            "--save-baseline",
            str(baseline_file),
            *cov_args,
        ]
    else:
        print(f"Evaluating CI ratchet gate against {baseline_file} (delta={args.delta})...")
        cmd = [
            str(lit_bin),
            "crap",
            args.target,
            "--baseline",
            str(baseline_file),
            "--delta",
            str(args.delta),
            *cov_args,
        ]

    res = subprocess.run(cmd, cwd=root, env=env, check=False)
    return res.returncode


if __name__ == "__main__":
    raise SystemExit(main())
