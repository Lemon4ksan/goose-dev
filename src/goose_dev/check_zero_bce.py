# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Lemon4ksan

"""Zero-BCE (bounds-check elimination) gate across non-test shipping `.goose` code."""

from __future__ import annotations

import argparse
import concurrent.futures
import os
import re
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from goose_dev.common import (
    find_goose_binary,
    find_repo_root,
    load_tool_config,
    parse_litconfig,
    parse_litconfig_list,
)

DEFAULT_NON_SHIPPING_PREFIXES = (
    "tests/",
    "test/",
    "examples/",
    "bench/",
    "benches/",
    "tools/",
    "scripts/",
    "vendor/",
    ".gemini/",
    "swarm/",
    "fuzz/",
)

BCE_LINE_RE = re.compile(r"^bce-line:\s+(.+?):(\d+):\s+\d+\s+elided,\s+(\d+)\s+kept\s*$")
FN_MAIN_RE = re.compile(r"^\s*fn\s+main\s*\(", re.MULTILINE)


def normalize_rel_path(repo: Path, raw_path: str) -> str:
    """Normalize a compiler-reported path into a repo-relative POSIX path."""
    norm = raw_path.strip().replace("\\", "/")
    if not norm:
        return ""
    repo_posix = repo.resolve().as_posix().rstrip("/") + "/"
    if os.name == "nt":
        if norm.lower().startswith(repo_posix.lower()):
            return norm[len(repo_posix) :]
    elif norm.startswith(repo_posix):
        return norm[len(repo_posix) :]
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def load_bce_config(
    repo: Path,
    cli_shipping_prefixes: Sequence[str],
    cli_entries: Sequence[str],
) -> tuple[tuple[str, ...], tuple[str, ...], dict[str, list[str]], list[str]]:
    """Load shipping prefixes, non-shipping prefixes, package target maps, and explicit entries."""
    cfg = load_tool_config(repo)
    bce_cfg = cfg.get("bce") if isinstance(cfg.get("bce"), dict) else {}

    shipping = [p.rstrip("/") + "/" for p in cli_shipping_prefixes if p.strip()]
    if not shipping:
        raw_ship = bce_cfg.get("shipping_prefixes", [])
        if isinstance(raw_ship, list):
            shipping = [str(p).rstrip("/") + "/" for p in raw_ship if str(p).strip()]

    non_shipping = list(DEFAULT_NON_SHIPPING_PREFIXES)
    raw_non = bce_cfg.get("non_shipping_prefixes", [])
    if isinstance(raw_non, list):
        non_shipping.extend(str(p).rstrip("/") + "/" for p in raw_non if str(p).strip())

    pkg_targets: dict[str, list[str]] = {}
    raw_map = bce_cfg.get("package_targets", {})
    if isinstance(raw_map, dict):
        for k, v in raw_map.items():
            if isinstance(k, str) and isinstance(v, list):
                pkg_targets[k] = [str(x).replace("\\", "/") for x in v]

    entries = [e.replace("\\", "/") for e in cli_entries if e.strip()]
    if not entries:
        raw_entries = bce_cfg.get("entries", [])
        if isinstance(raw_entries, list):
            entries = [str(x).replace("\\", "/") for x in raw_entries if str(x).strip()]
    if not entries:
        litcfg = parse_litconfig(repo)
        for key in ("sloc_bce_entries", "check_entries"):
            if key in litcfg:
                entries = parse_litconfig_list(litcfg[key])
                if entries:
                    break

    return tuple(shipping), tuple(dict.fromkeys(non_shipping)), pkg_targets, entries


def is_shipping_goose_file(
    rel: str,
    shipping_prefixes: tuple[str, ...],
    non_shipping_prefixes: tuple[str, ...],
) -> bool:
    """Return True if `rel` is a non-test shipping `.goose` file inside the repository."""
    norm = rel.strip().replace("\\", "/")
    if not norm or not norm.endswith(".goose"):
        return False
    if norm.startswith(("/", "../")) or Path(norm).is_absolute():
        return False
    if norm.startswith(non_shipping_prefixes):
        return False
    base = Path(norm).name
    if base.endswith("_test.goose") or base.startswith("test_"):
        return False
    if shipping_prefixes:
        return "/" not in norm or norm.startswith(shipping_prefixes)
    return True


def get_source_line(repo: Path, rel: str, lineno: int, cache: dict[str, list[str]]) -> str:
    """Return trimmed source line `lineno` (1-indexed) from `repo / rel`."""
    lines = cache.get(rel)
    if lines is None:
        target = repo / rel
        lines = (
            target.read_text(encoding="utf-8", errors="replace").splitlines()
            if target.is_file()
            else []
        )
        cache[rel] = lines
    if 1 <= lineno <= len(lines):
        return lines[lineno - 1].strip()
    return ""


def is_known_stdlib_builtin_bce(
    repo: Path,
    rel: str,
    lineno: int,
    cache: dict[str, list[str]],
) -> bool:
    """Ignore known stock stdlib `args()` builtin bounds check in CLI entrypoints."""
    return (
        rel == "cli/main.goose"
        and get_source_line(repo, rel, lineno, cache) == "let argv = args();"
    )


def staged_files(repo: Path) -> list[str]:
    """Return git staged added/copied/modified file paths."""
    res = subprocess.run(
        ["git", "diff", "--cached", "--name-only", "--diff-filter=ACM"],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if res.returncode != 0:
        return []
    return [line.strip().replace("\\", "/") for line in res.stdout.splitlines() if line.strip()]


def collect_all_targets(repo: Path) -> list[str]:
    """Auto-discover `fn main()` entrypoints and root `.goose` files across the repository."""
    targets: list[str] = []
    for p in sorted(repo.rglob("*.goose")):
        rel = p.relative_to(repo).as_posix()
        if any(
            part in {".git", ".lit", "vendor", ".gemini", "swarm", "bin", "build"}
            for part in p.relative_to(repo).parts
        ):
            continue
        if "/" not in rel or rel == "cli/main.goose":
            targets.append(rel)
            continue
        if rel.startswith(("tests/", "bench/", "examples/")) and "/helpers/" not in rel:
            if not rel.startswith(("tests/lit/", "tests/flights/")):
                targets.append(rel)
            continue
        if rel.startswith("tools/"):
            txt = p.read_text(encoding="utf-8", errors="replace")
            if FN_MAIN_RE.search(txt):
                targets.append(rel)
    return sorted(set(targets))


def collect_targets_for_shipping_files(
    repo: Path,
    files: list[str],
    pkg_targets: dict[str, list[str]],
    default_entries: list[str],
) -> list[str]:
    """Map modified shipping files to compiler check entrypoints."""
    targets: list[str] = []
    seen: set[str] = set()

    def add_target(candidate: str) -> None:
        if candidate not in seen and (repo / candidate).is_file():
            seen.add(candidate)
            targets.append(candidate)

    for rel in files:
        parts = rel.split("/")
        pkg = parts[0] if len(parts) > 1 else ""
        if pkg and pkg in pkg_targets:
            for cand in pkg_targets[pkg]:
                add_target(cand)
            continue
        if rel in pkg_targets:
            for cand in pkg_targets[rel]:
                add_target(cand)
            continue
        for entry in default_entries:
            add_target(entry)

    if not targets:
        if (repo / "cli" / "main.goose").is_file():
            add_target("cli/main.goose")
        for root_goose in sorted(repo.glob("*.goose")):
            add_target(root_goose.name)
        for test_file in (
            sorted((repo / "tests").glob("*_test.goose")) if (repo / "tests").is_dir() else []
        ):
            add_target(test_file.relative_to(repo).as_posix())
    return targets


def parse_bce_output(
    repo: Path,
    output: str,
    shipping_prefixes: tuple[str, ...],
    non_shipping_prefixes: tuple[str, ...],
    line_cache: dict[str, list[str]],
) -> dict[tuple[str, int], int]:
    """Parse `goose check --bce-lines` output into `{(rel_path, line): kept_count}`."""
    hits: dict[tuple[str, int], int] = {}
    for line in output.splitlines():
        m = BCE_LINE_RE.match(line.strip())
        if not m:
            continue
        kept = int(m.group(3))
        if kept <= 0:
            continue
        rel = normalize_rel_path(repo, m.group(1))
        lineno = int(m.group(2))
        if not is_shipping_goose_file(rel, shipping_prefixes, non_shipping_prefixes):
            continue
        if is_known_stdlib_builtin_bce(repo, rel, lineno, line_cache):
            continue
        key = (rel, lineno)
        hits[key] = hits.get(key, 0) + kept
    return hits


def run_bce_check(
    repo: Path,
    target: str,
    offline: bool,
    shipping_prefixes: tuple[str, ...],
    non_shipping_prefixes: tuple[str, ...],
) -> tuple[str, int, str, dict[tuple[str, int], int]]:
    """Run `goose check --bce-lines` for one entrypoint and return kept shipping BCE lines."""
    cmd = [find_goose_binary(), "check"]
    if offline:
        cmd.append("--offline")
    cmd.extend(["--bce-lines", target])

    res = subprocess.run(
        cmd,
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    output = "\n".join(part for part in (res.stdout, res.stderr) if part)
    hits = parse_bce_output(repo, output, shipping_prefixes, non_shipping_prefixes, {})
    return target, res.returncode, output, hits


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="goose-dev check-zero-bce",
        description="Enforce hard 0-BCE gate across non-test shipping .goose code.",
    )
    parser.add_argument("--repo", type=Path, default=None, help="Repository root directory")
    parser.add_argument("--staged", action="store_true", help="Check staged shipping files")
    parser.add_argument("--files", nargs="+", default=[], help="Explicit .goose files to check")
    parser.add_argument("--all", action="store_true", help="Scan all main entrypoints across repo")
    parser.add_argument("--entry", action="append", default=[], help="Explicit check entrypoint(s)")
    parser.add_argument(
        "--shipping-prefix",
        action="append",
        default=[],
        help="Restrict shipping paths to directory prefix(es) (repeatable)",
    )
    parser.add_argument("--jobs", "-j", type=int, default=None, help="Worker thread count")
    parser.add_argument("--online", action="store_true", help="Omit --offline when invoking goose")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    repo = find_repo_root(args.repo)
    shipping_prefixes, non_shipping_prefixes, pkg_targets, default_entries = load_bce_config(
        repo, args.shipping_prefix, args.entry
    )

    if args.all:
        targets = collect_all_targets(repo)
        jobs = args.jobs if args.jobs is not None else min(os.cpu_count() or 4, 4)
    elif args.entry and not args.files and not args.staged:
        targets = [e for e in default_entries if (repo / e).is_file()]
        jobs = args.jobs if args.jobs is not None else 1
    else:
        raw_files = args.files if args.files else staged_files(repo)
        shipping = [
            rel
            for raw in raw_files
            if is_shipping_goose_file(
                rel := normalize_rel_path(repo, raw),
                shipping_prefixes,
                non_shipping_prefixes,
            )
        ]
        if not shipping:
            print("[ZERO-BCE SKIPPED] No non-test shipping .goose files to check.")
            return 0
        targets = collect_targets_for_shipping_files(repo, shipping, pkg_targets, default_entries)
        if not targets:
            print("[ZERO-BCE SKIPPED] No runnable .goose entrypoints found for modified files.")
            return 0
        jobs = args.jobs if args.jobs is not None else 1

    jobs = max(1, jobs)
    offline = not args.online

    if jobs == 1 or len(targets) == 1:
        results = [
            run_bce_check(repo, t, offline, shipping_prefixes, non_shipping_prefixes)
            for t in targets
        ]
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as ex:
            results = list(
                ex.map(
                    lambda t: run_bce_check(
                        repo, t, offline, shipping_prefixes, non_shipping_prefixes
                    ),
                    targets,
                )
            )

    failed = [(target, rc, out) for target, rc, out, _ in results if rc != 0]
    if failed:
        for target, rc, out in failed:
            print(
                f"[ZERO-BCE ERROR] goose check failed for {target} (exit {rc}):",
                file=sys.stderr,
            )
            if out.strip():
                print(out.strip(), file=sys.stderr)
        return 1

    aggregated: dict[tuple[str, int], tuple[int, list[str]]] = {}
    for target, _, _, hits in results:
        for key, kept in hits.items():
            cur_kept, cur_targets = aggregated.get(key, (0, []))
            if target not in cur_targets:
                cur_targets.append(target)
            aggregated[key] = (cur_kept + kept, cur_targets)

    if aggregated:
        line_cache: dict[str, list[str]] = {}
        files_hit: set[str] = set()
        total_kept = 0
        for (rel, lineno), (kept, hit_targets) in sorted(aggregated.items()):
            files_hit.add(rel)
            total_kept += kept
            src_line = get_source_line(repo, rel, lineno, line_cache)
            print(f"  {rel}:{lineno}: {kept} kept (via {', '.join(hit_targets)})")
            if src_line:
                print(f"    {src_line}")
        print(
            f"[ZERO-BCE REJECTED] Found {total_kept} kept bounds check(s) "
            f"across {len(files_hit)} non-test shipping file(s)."
        )
        return 1

    print(
        f"[ZERO-BCE PASSED] 0 kept bounds checks across {len(targets)} target(s) "
        "(non-test shipping code)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
