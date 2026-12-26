# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Lemon4ksan

"""Unified SPDX license header and LICENSE/NOTICE validation tool (`goose-dev licensing`)."""

from __future__ import annotations

import argparse
import os
import subprocess
from collections.abc import Sequence
from pathlib import Path

from goose_dev.common import detect_copyright_holder, find_repo_root, load_tool_config

COMMENT_STYLES: dict[str, str] = {
    ".goose": "//",
    ".c": "//",
    ".cpp": "//",
    ".h": "//",
    ".hpp": "//",
    ".js": "//",
    ".css": "//",
    ".build": "//",
    ".py": "#",
    ".sh": "#",
    ".ps1": "#",
    ".bat": "::",
    ".cmd": "::",
    ".lua": "--",
}

COMMENT_MARKERS = ("//", "#", "::", "--")

IGNORED_DIRS = frozenset(
    {
        ".git",
        ".corpus",
        ".gemini",
        ".lit",
        ".ruff_cache",
        ".venv",
        ".vscode",
        "__pycache__",
        "bin",
        "build",
        "dist",
        "node_modules",
        "scratch",
        "target",
        "vendor",
    }
)


def is_ignored_path(file_path: Path, repo_root: Path) -> bool:
    """Return True if any directory component under repo_root is ignored."""
    try:
        rel_parts = file_path.relative_to(repo_root).parts[:-1]
    except ValueError:
        rel_parts = file_path.parts[:-1]
    return any(part in IGNORED_DIRS for part in rel_parts)


def load_path_overrides(repo_root: Path) -> dict[str, list[str]]:
    """Read optional `[tool.goose-dev.licensing.path_headers]` overrides from pyproject.toml."""
    cfg = load_tool_config(repo_root)
    lic_cfg = cfg.get("licensing")
    if not isinstance(lic_cfg, dict):
        return {}
    raw = lic_cfg.get("path_headers")
    if not isinstance(raw, dict):
        return {}
    out: dict[str, list[str]] = {}
    for key, val in raw.items():
        if isinstance(key, str) and isinstance(val, list) and all(isinstance(x, str) for x in val):
            out[key.lower()] = list(val)
    return out


def expected_header_lines(
    file_path: Path,
    default_lines: list[str],
    overrides: dict[str, list[str]],
) -> list[str]:
    """Return the expected header lines (without comment prefix) for `file_path`."""
    lower_parts = [p.lower() for p in file_path.parts]
    for marker, custom in overrides.items():
        if marker in lower_parts:
            return custom
    return default_lines


def is_header_comment(line: str, all_markers: set[str]) -> bool:
    """Return True when `line` is a license/copyright comment line (including legacy REM)."""
    s = line.strip()
    s_lower = s.lower()
    is_comment = s_lower.startswith(("rem ", "rem\t")) or any(
        s.startswith(m) for m in COMMENT_MARKERS
    )
    if not is_comment:
        return False
    return "SPDX-License-Identifier:" in s or any(h in s for h in all_markers)


def verify_root_license_files(repo_root: Path, spdx: str, holder: str) -> list[tuple[str, str]]:
    """Verify repository-root LICENSE and NOTICE files."""
    failures: list[tuple[str, str]] = []

    license_path = repo_root / "LICENSE"
    if not license_path.is_file():
        failures.append(("LICENSE", f"missing {spdx} LICENSE file at repository root"))
    else:
        try:
            text = license_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            failures.append(("LICENSE", f"error reading LICENSE: {exc}"))
        else:
            if spdx == "Apache-2.0" and (
                "Apache License" not in text or "Version 2.0, January 2004" not in text
            ):
                failures.append(("LICENSE", "LICENSE does not contain Apache-2.0 header text"))

    notice_path = repo_root / "NOTICE"
    if not notice_path.is_file():
        failures.append(("NOTICE", "missing NOTICE file at repository root"))
    else:
        try:
            text = notice_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            failures.append(("NOTICE", f"error reading NOTICE: {exc}"))
        else:
            if holder and holder not in text:
                failures.append(("NOTICE", f"NOTICE must reference copyright holder '{holder}'"))

    return failures


def get_repo_files(repo_root: Path, include_untracked: bool = False) -> list[Path]:
    """Retrieve git-tracked files (optionally plus untracked non-ignored files), or walk disk."""
    cmd = ["git", "ls-files"]
    if include_untracked:
        cmd.extend(["--cached", "--others", "--exclude-standard"])
    try:
        out = subprocess.check_output(
            cmd,
            cwd=str(repo_root),
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        seen: set[Path] = set()
        files: list[Path] = []
        for line in out.splitlines():
            rel = line.strip()
            if not rel:
                continue
            path_obj = (repo_root / rel).resolve()
            if path_obj in seen or not path_obj.is_file():
                continue
            if is_ignored_path(path_obj, repo_root):
                continue
            seen.add(path_obj)
            files.append(path_obj)
        if files:
            files.sort()
            return files
    except (OSError, subprocess.SubprocessError):
        pass

    res: list[Path] = []
    for root, dirs, filenames in os.walk(repo_root):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in IGNORED_DIRS)
        for fn in sorted(filenames):
            p = (Path(root) / fn).resolve()
            if not is_ignored_path(p, repo_root):
                res.append(p)
    return res


def has_license_header(
    file_path: Path,
    content: str,
    prefix: str,
    header_lines: list[str],
    all_markers: set[str],
) -> bool:
    """Check canonical SPDX + Copyright header placement with no duplicate body headers."""
    lines = content.splitlines()
    if not lines:
        return False

    expected = [f"{prefix} {h}" for h in header_lines]
    n_hdr = len(expected)
    is_self_tool = file_path.name == "licensing.py"

    if lines[0].startswith("#!"):
        if len(lines) < 2 + n_hdr:
            return False
        if lines[1].strip() != "":
            return False
        for idx, exp in enumerate(expected):
            if lines[2 + idx].rstrip() != exp:
                return False
        if len(lines) > 2 + n_hdr and lines[2 + n_hdr].strip() != "":
            return False
        header_end = 2 + n_hdr
    else:
        if len(lines) < n_hdr:
            return False
        for idx, exp in enumerate(expected):
            if lines[idx].rstrip() != exp:
                return False
        if len(lines) > n_hdr and lines[n_hdr].strip() != "":
            return False
        header_end = n_hdr

    if not is_self_tool:
        for line in lines[header_end:]:
            if is_header_comment(line, all_markers):
                return False

    return True


def format_file_content(
    content: str,
    prefix: str,
    header_lines: list[str],
    all_markers: set[str],
    newline: str,
) -> str:
    """Normalize license header placement and clean surrounding blank lines."""
    raw_lines = content.splitlines()
    shebang = ""
    if raw_lines and raw_lines[0].startswith("#!"):
        shebang = raw_lines[0]
        raw_lines = raw_lines[1:]

    filtered: list[str] = []
    i = 0
    n = len(raw_lines)
    while i < n:
        line = raw_lines[i]
        if is_header_comment(line, all_markers):
            i += 1
            while i < n and is_header_comment(raw_lines[i], all_markers):
                i += 1
            if i < n and raw_lines[i].strip() == "":
                i += 1
            continue
        filtered.append(line)
        i += 1

    while filtered and filtered[0].strip() == "":
        filtered.pop(0)
    while filtered and filtered[-1].strip() == "":
        filtered.pop()

    header_block = [f"{prefix} {h}" for h in header_lines]

    result_lines: list[str] = []
    if shebang:
        result_lines.append(shebang)
        result_lines.append("")
    result_lines.extend(header_block)
    if filtered:
        result_lines.append("")
        result_lines.extend(filtered)

    return newline.join(result_lines) + newline


def detect_newline(content: str) -> str:
    """Detect dominant line ending, defaulting to LF."""
    crlf_count = content.count("\r\n")
    lf_count = content.count("\n") - crlf_count
    return "\r\n" if crlf_count > lf_count else "\n"


def process_file(
    file_path: Path,
    *,
    default_lines: list[str],
    overrides: dict[str, list[str]],
    all_markers: set[str],
    check_only: bool,
    dry_run: bool,
) -> tuple[bool, str]:
    """Validate or rewrite a single source file header."""
    ext = file_path.suffix.lower()
    prefix = COMMENT_STYLES.get(ext)
    if not prefix:
        return True, "skipped (unsupported extension)"

    try:
        content = file_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return False, f"error reading file: {exc}"

    header_lines = expected_header_lines(file_path, default_lines, overrides)
    if has_license_header(file_path, content, prefix, header_lines, all_markers):
        return True, "already licensed"

    if check_only:
        return False, "missing or malformed license header"

    newline = detect_newline(content)
    new_content = format_file_content(content, prefix, header_lines, all_markers, newline)

    if dry_run:
        return True, "would update license header"

    try:
        with file_path.open("w", encoding="utf-8", newline="") as fp:
            fp.write(new_content)
        return True, "updated license header"
    except OSError as exc:
        return False, f"error writing file: {exc}"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="goose-dev licensing",
        description="Enforce and validate SPDX license headers across a Goose repository.",
    )
    parser.add_argument("--repo", type=Path, default=None, help="Repository root directory")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Check headers without modifying files (exit 1 on violation).",
    )
    parser.add_argument(
        "--fix",
        action="store_true",
        help="Apply or normalize license headers across target files (default behavior).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview modifications without writing to disk.",
    )
    parser.add_argument(
        "--check-license-files",
        action="store_true",
        help="Also verify root LICENSE and NOTICE files.",
    )
    parser.add_argument(
        "--include-untracked",
        action="store_true",
        help="Include untracked non-ignored files in git repos.",
    )
    parser.add_argument("--holder", default="", help="Override copyright holder name.")
    parser.add_argument("--spdx", default="", help="Override SPDX license identifier.")
    parser.add_argument("--year", default="", help="Override copyright year.")
    parser.add_argument("--verbose", "-v", action="store_true", help="Show all scanned files.")
    parser.add_argument(
        "--ext",
        action="append",
        help="Filter by extension (e.g. --ext .goose). Repeatable.",
    )
    parser.add_argument(
        "paths",
        nargs="*",
        help="Optional explicit files or directories to scan.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    repo_root = find_repo_root(args.repo)
    cfg = load_tool_config(repo_root)

    spdx = args.spdx or str(cfg.get("spdx", "Apache-2.0"))
    year = args.year or str(cfg.get("year", "2026"))
    holder = detect_copyright_holder(repo_root, args.holder or None)

    default_lines = [
        f"SPDX-License-Identifier: {spdx}",
        f"Copyright (c) {year} {holder}",
    ]
    overrides = load_path_overrides(repo_root)
    all_markers = set(default_lines)
    for custom in overrides.values():
        all_markers.update(custom)

    target_files: list[Path] = []
    if args.paths:
        for raw_p in args.paths:
            path_obj = Path(raw_p)
            if not path_obj.is_absolute():
                path_obj = (repo_root / path_obj).resolve()
            else:
                path_obj = path_obj.resolve()
            if path_obj.is_file():
                target_files.append(path_obj)
            elif path_obj.is_dir():
                for root_dir, dirs, filenames in os.walk(path_obj):
                    dirs[:] = sorted(d for d in dirs if d not in IGNORED_DIRS)
                    for fn in sorted(filenames):
                        target_files.append((Path(root_dir) / fn).resolve())
    else:
        target_files = get_repo_files(repo_root, include_untracked=args.include_untracked)

    allowed_exts = {e.lower() for e in args.ext} if args.ext else None

    processed_count = 0
    updated_count = 0
    already_licensed_count = 0
    violation_count = 0
    skipped_count = 0

    root_failures: list[tuple[str, str]] = []
    if args.check_license_files:
        root_failures = verify_root_license_files(repo_root, spdx, holder)
        for name, msg in root_failures:
            print(f"[FAIL] {name}: {msg}")

    for file_path in target_files:
        ext = file_path.suffix.lower()
        if ext not in COMMENT_STYLES or (allowed_exts and ext not in allowed_exts):
            skipped_count += 1
            continue

        processed_count += 1
        ok, msg = process_file(
            file_path,
            default_lines=default_lines,
            overrides=overrides,
            all_markers=all_markers,
            check_only=args.check,
            dry_run=args.dry_run,
        )

        rel_path = (
            file_path.relative_to(repo_root) if file_path.is_relative_to(repo_root) else file_path
        )
        if not ok:
            violation_count += 1
            print(f"[FAIL] {rel_path}: {msg}")
        elif msg == "already licensed":
            already_licensed_count += 1
            if args.verbose:
                print(f"[OK]   {rel_path}: {msg}")
        elif "updated" in msg or "would update" in msg:
            updated_count += 1
            print(f"[APPLY] {rel_path}: {msg}")
        elif args.verbose:
            print(f"[SKIP] {rel_path}: {msg}")

    total_violations = violation_count + len(root_failures)
    print("\n" + "=" * 60)
    print(f" {repo_root.name} Licensing Summary ({spdx} / {holder})")
    print("=" * 60)
    print(f" Total files examined : {processed_count}")
    print(f" Already licensed     : {already_licensed_count}")
    print(f" Updated / Added      : {updated_count}")
    print(f" Violations           : {total_violations}")
    print(f" Skipped non-source   : {skipped_count}")
    print("=" * 60)

    if args.check and total_violations > 0:
        print(f"\nERROR: {total_violations} licensing violation(s) detected.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
