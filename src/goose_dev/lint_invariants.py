# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Lemon4ksan

"""Static invariant linter for Goose repositories (`goose-dev lint-invariants`).

Automated static enforcement of engineering clarity, anti-aliasing
(zero pass-through wrappers), input/output contracts (// Example:), zero-alloc
loop invariants, formatting geometry, and linear git history.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from goose_dev.common import find_repo_root, load_tool_config

AI_BUZZWORDS = re.compile(
    r"\b(crucial|robust|seamlessly|comprehensive|delve|meticulously|"
    r"pivotal|game-changer|plethora|tapestry|leverage)\b",
    re.IGNORECASE,
)
ROBOTIC_NOISE = re.compile(r"\b(does not panic|will not panic|never panics)\b", re.IGNORECASE)
INCOMPLETE_MARKERS = re.compile(
    r"\b(TODO|FIXME|HACK|XXX)\b|simplified for now|placeholder implementation"
)

SKIP_WALK_DIRS = frozenset({".git", "build", "target", "node_modules", "vendor", ".lit", "bin"})
SKIP_SCAN_SEGS = ("vendor", "goosemarklint", "goose2rfc", "scratch", "bin", "build", ".lit")

TRAIT_EXEMPT_FNS = frozenset(
    {
        "len",
        "count",
        "as_nanos",
        "unix",
        "nanosecond",
        "tz_offset",
        "href",
        "scheme",
        "host",
        "hostname",
        "pathname",
        "search",
        "hash",
        "port",
        "is_valid",
        "protocol",
        "status",
        "text",
        "written",
    }
)

DEAD_CODE_EXEMPT = frozenset(
    {
        "main",
        "init",
        "drop",
        "reset",
        "clear",
        "clone",
        "append",
        "push",
        "len",
        "count",
        "do",
        "get",
        "set",
    }
)

EXAMPLE_EXEMPT_NAMES = frozenset(
    {
        "append",
        "push",
        "clear",
        "reset",
        "do",
        "next",
        "skip",
        "read",
        "write",
        "close",
        "drain",
        "flush",
        "assert",
    }
)

VALID_DEFAULT_VARIANTS = frozenset({"Unknown", "Invalid", "None", "Unsupported", "Other", "Custom"})


@dataclass
class LintContext:
    root: Path
    staged: bool
    strict_examples: bool
    check_dead_code: bool
    check_mechanical_names: bool = True
    check_auth_buf_min_cap: bool = False
    auth_buf_min_cap: int = 1024
    check_header_bloom_sync: bool = False
    staged_lines_by_file: dict[str, set[int]] = field(default_factory=dict)
    repo_token_counts: dict[str, int] = field(default_factory=dict)
    violations: int = 0

    def record(self, text: str, color: str = "") -> None:
        m = re.match(r"^\[LINT\]\s+([^:]+):(\d+)", text)
        if m and self.staged and self.staged_lines_by_file:
            rel_p = m.group(1).replace("\\", "/")
            line_no = int(m.group(2))
            if (
                rel_p in self.staged_lines_by_file
                and line_no not in self.staged_lines_by_file[rel_p]
            ):
                return
        print_colored(text, color)
        self.violations += 1


def print_colored(text: str, color: str = "") -> None:
    colors = {
        "red": "\033[31m",
        "yellow": "\033[33m",
        "green": "\033[32m",
        "cyan": "\033[36m",
        "reset": "\033[0m",
    }
    if sys.stdout.isatty():
        sys.stdout.write(f"{colors.get(color, '')}{text}{colors['reset']}\n")
    else:
        sys.stdout.write(f"{text}\n")


def parse_diff_added_files(diff_stdout: str, root: Path) -> tuple[list[Path], dict[str, set[int]]]:
    files: list[Path] = []
    changed_lines: dict[str, set[int]] = {}
    current_rel = ""
    for d_line in diff_stdout.splitlines():
        if d_line.startswith("+++ b/"):
            current_rel = d_line[6:].strip()
            if current_rel.endswith(".goose") and not current_rel.startswith(
                ("tools/goosemarklint/", "tools/goose2rfc/")
            ):
                changed_lines[current_rel] = set()
                full_p = (root / current_rel).resolve()
                if full_p.exists() and full_p not in files:
                    files.append(full_p)
        elif d_line.startswith("@@ ") and current_rel in changed_lines:
            m = re.search(r"\+(\d+)(?:,(\d+))?", d_line)
            if m:
                s_start = int(m.group(1))
                s_count = int(m.group(2)) if m.group(2) is not None else 1
                changed_lines[current_rel].update(range(s_start, s_start + s_count))
    return files, changed_lines


def collect_staged_files(root: Path) -> tuple[list[Path], dict[str, set[int]]]:
    try:
        res = subprocess.run(
            ["git", "diff", "--cached", "-U0", "--diff-filter=ACM"],
            cwd=root,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        )
    except subprocess.SubprocessError:
        return [], {}
    return parse_diff_added_files(res.stdout, root)


def collect_diff_files(root: Path, base_ref: str) -> tuple[list[Path], dict[str, set[int]]]:
    if not base_ref or base_ref.startswith("-") or not re.match(r"^[A-Za-z0-9._/^~:-]+$", base_ref):
        raise ValueError(f"Invalid --diff-base ref: {base_ref!r}")
    res = subprocess.run(
        ["git", "diff", "-U0", "--diff-filter=ACM", f"{base_ref}...HEAD"],
        cwd=root,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return parse_diff_added_files(res.stdout, root)


def collect_files(args: argparse.Namespace, root: Path) -> tuple[list[Path], dict[str, set[int]]]:
    if args.target_file:
        target_path = Path(args.target_file)
        if not target_path.is_absolute():
            target_path = root / target_path
        if target_path.exists():
            return [target_path.resolve()], {}
        return [], {}
    if args.staged:
        return collect_staged_files(root)
    if args.diff_base:
        return collect_diff_files(root, args.diff_base)

    files: list[Path] = []
    for p in root.rglob("*.goose"):
        rel = p.relative_to(root).parts
        if any(seg in SKIP_SCAN_SEGS or seg.startswith(".") for seg in rel):
            continue
        files.append(p.resolve())
    return files, {}


def build_repo_token_index(root: Path) -> dict[str, int]:
    counts: dict[str, int] = {}
    token_re = re.compile(r"\b[A-Za-z0-9_]+\b")
    for r, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in SKIP_WALK_DIRS]
        for fname in files:
            if not fname.endswith((".goose", ".c")):
                continue
            fpath = Path(r) / fname
            try:
                with fpath.open(encoding="utf-8", errors="replace") as fp:
                    for f_line in fp:
                        code = f_line.split("//", 1)[0].strip()
                        if code:
                            for tok in token_re.findall(code):
                                counts[tok] = counts.get(tok, 0) + 1
            except OSError:
                pass
    return counts


def reconstruct_fn_signature(lines: list[str], idx: int) -> tuple[str, str, str, bool]:
    sig_lines: list[str] = []
    sig_end_idx = idx
    for s in range(idx, min(len(lines), idx + 20)):
        sig_lines.append(re.sub(r"//.*$", "", lines[s]).strip())
        if "{" in lines[s] or ";" in lines[s]:
            sig_end_idx = s
            break
    joined = " ".join(sig_lines)
    m = re.match(
        r"^\s*(?:pub\s+)?(?:inline\s+)?fn\s+(?:::)?([A-Za-z0-9_]+)(?:<[^>]+>)?\s*\(([^)]*)\)\s*(?:->\s*([^{;]+))?",
        joined,
    )
    if not m:
        return "", "", "", False
    ret = m.group(3).strip() if m.group(3) else ""
    return m.group(1), m.group(2), ret, sig_end_idx > idx


def check_pass_through_wrapper(
    ctx: LintContext,
    rel_path: str,
    lines: list[str],
    idx: int,
    fn_counts: dict[str, int],
) -> None:
    line = lines[idx]
    line_num = idx + 1
    m = re.match(r"^\s*(?:pub\s+)?(?:inline\s+)?fn\s+([A-Za-z0-9_]+)\s*\(([^)]*)\)", line)
    if not m:
        return
    cur_fn, raw_params = m.group(1), m.group(2).strip()
    if fn_counts.get(cur_fn, 0) > 1 or cur_fn in ("append", "push", "clear", "reset", "do"):
        return

    param_names: list[str] = []
    if raw_params:
        for p in raw_params.split(","):
            pm = re.match(r"^([A-Za-z0-9_]+)\s*:", p.strip())
            if pm:
                param_names.append(pm.group(1))
    expected_args = ", ".join(param_names)

    callee, call_args = "", ""
    m_single = re.search(r"\{\s*(?:return\s+)?([A-Za-z0-9_:]+)\s*\(([^)]*)\)\s*;\s*\}", line)
    if m_single:
        callee = m_single.group(1)
        call_args = ", ".join(a.strip() for a in m_single.group(2).split(","))
    elif (idx + 2) < len(lines) and re.search(r"\{\s*$", line) and lines[idx + 2].strip() == "}":
        m_multi = re.match(
            r"^(?:return\s+)?([A-Za-z0-9_:]+)\s*\(([^)]*)\)\s*;$",
            lines[idx + 1].strip(),
        )
        if m_multi:
            callee = m_multi.group(1)
            call_args = ", ".join(a.strip() for a in m_multi.group(2).split(","))

    if (
        callee
        and not re.match(r"^(native_|anser_|rt_|wing_|mcp_|pinion_)", callee)
        and param_names
        and call_args == expected_args
        and callee != cur_fn
    ):
        ctx.record(
            f"[LINT] {rel_path}:{line_num} -> Meaningless pass-through function alias '{cur_fn}' "
            f"simply calls '{callee}({call_args})' with identical arguments.",
            "red",
        )


def check_ctor_and_getter_wrappers(
    ctx: LintContext,
    rel_path: str,
    lines: list[str],
    idx: int,
) -> None:
    line = lines[idx]
    line_num = idx + 1

    m_ctor = re.match(
        r"^\s*(?:pub\s+)?(?:inline\s+)?fn\s+([A-Za-z0-9_]+)\s*\(\s*\)\s*->\s*([A-Za-z0-9_:]+)",
        line,
    )
    if m_ctor:
        cur_fn = m_ctor.group(1)
        base_ret = m_ctor.group(2).split(":")[-1]
        body_text = collect_short_body(lines, idx)
        m_ret = re.search(
            r"\{\s*(?:return\s+)?([A-Za-z0-9_:]+)\s*\{\s*(?:\.\.)?\s*\}\s*;\s*\}", body_text
        )
        if m_ret and m_ret.group(1).split(":")[-1] == base_ret:
            ctx.record(
                f"[LINT] {rel_path}:{line_num} -> Redundant 0-arg struct constructor wrapper '{cur_fn}' "
                f"merely returns '{base_ret} {{ .. }}'. Use native struct default syntax directly.",
                "red",
            )

    m_get = re.match(
        r"^\s*(?:pub\s+)?(?:inline\s+)?fn\s+([A-Za-z0-9_]+)\s*\(\s*([A-Za-z0-9_]+)\s*:[^)]*\)\s*->\s*([^{;]+)",
        line,
    )
    if m_get and m_get.group(1) not in TRAIT_EXEMPT_FNS:
        cur_fn, param_name = m_get.group(1), m_get.group(2)
        body_text = collect_short_body(lines, idx)
        m_body = re.search(
            rf"^[^{{]*\{{\s*return\s+({param_name}\.[A-Za-z0-9_.]+)(?:\[[^\]]*\])?\s*;\s*\}}$",
            body_text,
        )
        if m_body:
            ctx.record(
                f"[LINT] {rel_path}:{line_num} -> Trivial single-line field getter '{cur_fn}' "
                f"merely returns '{m_body.group(1)}'. Access struct fields directly at call sites.",
                "red",
            )


def collect_short_body(lines: list[str], start: int) -> str:
    depth = 0
    span: list[str] = []
    for k in range(start, min(len(lines), start + 12)):
        span.append(lines[k].strip())
        depth += lines[k].count("{") - lines[k].count("}")
        if depth <= 0 and ("{" in lines[k] or k > start):
            break
    return " ".join(span)


def check_example_contract(
    ctx: LintContext,
    rel_path: str,
    lines: list[str],
    idx: int,
    fn_name: str,
    params: str,
    ret: str,
) -> None:
    if (
        fn_name in EXAMPLE_EXEMPT_NAMES
        or re.match(
            r"^(new_|is_|has_|can_|check_|verify_|validate_|matches_|match_|eq_|"
            r"get_|set_|find_|lookup_|count_|len|cap|is_empty|available|remaining|"
            r"init_|alloc_|dealloc_|free_|destroy_|clear|reset|close_|open_|"
            r"write|read|send|recv|peek|discard|flush|drain|copy_|fill_|seek|skip|advance_|"
            r"handle_|serve_|feed_|process_|route_|begin_|end_|run_|loop_|poll_|dispatch_|forward_|"
            r"bench_|test_|print_|format_|to_|from_|record_)",
            fn_name,
        )
        or re.search(r"(?:^|_)skip(?:_|$)", fn_name)
        or re.search(
            r"(_write|_read|_send|_recv|_copy|_flush|_drain|_buffer|_handler|_loop|_close)$",
            fn_name,
        )
    ):
        return

    reason = ""
    if re.search(r"\b(idx|pos|offset|cursor|ip)\s*:\s*(i64|u64|i32|u32)&", params):
        reason = "advances a wire/input cursor"
    elif re.search(r"\b(s|raw|buf|src|input)\s*:\s*(?:const\s+)?u8\[:\]", params) and (
        re.search(r"\b(i64|u64|i32|u32)\s*,\s*bool", ret)
        or re.search(r"(?:const\s+)?u8\[:\]\s*,\s*bool", ret)
    ):
        reason = "consumes a wire slice and returns (value, bool)"
    elif re.match(r"^(parse|decode|extract|scan)_", fn_name):
        reason = "parses wire tokens or grammar"
    elif re.match(r"^(unescape|escape|sanitize)_", fn_name):
        reason = "transforms or sanitizes wire input"

    if not reason:
        return

    lookback = max(0, idx - 15)
    if any(re.search(r"//\s*Example(?:s)?:?", lines[k]) for k in range(lookback, idx)):
        return

    ctx.record(
        f"[LINT] {rel_path}:{idx + 1} -> Function '{fn_name}' {reason} "
        f"but is missing an input/output contract block ('// Example:').",
        "yellow",
    )


def check_enum_parser_default(
    ctx: LintContext,
    rel_path: str,
    lines: list[str],
    idx: int,
    fn_name: str,
    params: str,
    ret: str,
) -> None:
    if not (
        re.match(r"^(?:parse|str_to)_[A-Za-z0-9_]+$", fn_name)
        and not fn_name.endswith("_unverified")
        and re.search(r"u8\[:\]", params)
        and re.match(r"^[A-Z][A-Za-z0-9_]*$", ret)
        and not ret.endswith("Error")
    ):
        return

    f_depth = 0
    f_started = False
    last_variant = ""
    for s_idx in range(idx, min(len(lines), idx + 80)):
        s_clean = re.sub(r"//.*$", "", lines[s_idx])
        if "{" in s_clean:
            f_started = True
        f_depth += s_clean.count("{") - s_clean.count("}")
        m_ret = re.search(rf"\breturn\s+{re.escape(ret)}\.([A-Za-z0-9_]+)\s*;", s_clean)
        if m_ret:
            last_variant = m_ret.group(1)
        if f_started and f_depth <= 0:
            break

    if last_variant and last_variant not in VALID_DEFAULT_VARIANTS:
        ctx.record(
            f"[LINT] {rel_path}:{idx + 1} -> Enum parser '{fn_name}' defaults unrecognized input "
            f"to '{ret}.{last_variant}'. Return '{ret}.Unknown' or '({ret}, bool)'.",
            "red",
        )


def check_silent_cap_drop(ctx: LintContext, rel_path: str, lines: list[str], idx: int) -> None:
    code = re.sub(r"//.*$", "", lines[idx])
    if not (
        re.match(r"^\s*if\s+[^{]*\b[A-Za-z0-9_.]+\.len\b[^{]*<=\s*[A-Za-z0-9_.]+\.cap\b\s*\{", code)
        or re.match(
            r"^\s*if\s+[^{]*\b[A-Za-z0-9_.]+\.len\b[^{]*<\s*[A-Za-z0-9_.]+\.cap\b\s*\{", code
        )
    ):
        return

    if_depth = code.count("{") - code.count("}")
    has_else = "return " in code or "else" in code
    scan_idx = idx + 1
    while scan_idx < len(lines) and if_depth > 0 and scan_idx < idx + 25:
        scan_line = re.sub(r"//.*$", "", lines[scan_idx])
        if "return " in scan_line or "break" in scan_line:
            has_else = True
        if if_depth == 1 and re.search(r"\}\s*else\b", scan_line):
            has_else = True
            break
        if_depth += scan_line.count("{") - scan_line.count("}")
        if if_depth <= 0:
            if "else" in scan_line:
                has_else = True
            elif scan_idx + 1 < len(lines):
                next_clean = re.sub(r"//.*$", "", lines[scan_idx + 1]).strip()
                if next_clean.startswith("else"):
                    has_else = True
            break
        scan_idx += 1

    if not has_else:
        ctx.record(
            f"[LINT] {rel_path}:{idx + 1} -> Silent capacity overflow drop ('if ... <= ...cap' without 'else'). "
            f"Use 'guard ... <= ...cap else {{ return ..., false; }}' or handle overflow explicitly.",
            "red",
        )


def check_line_common(
    ctx: LintContext,
    rel_path: str,
    lines: list[str],
    idx: int,
    is_test: bool,
) -> None:
    line = lines[idx]
    line_num = idx + 1

    if "\t" in line:
        ctx.record(
            f"[LINT] {rel_path}:{line_num} -> Tab character '\\t' detected. Use 4 spaces per indent.",
            "red",
        )
    if re.search(r"[ \t]+$", line):
        ctx.record(f"[LINT] {rel_path}:{line_num} -> Trailing whitespace detected.", "yellow")

    if not is_test and len(line) > 120:
        is_exempt = bool(
            "http://" in line
            or "https://" in line
            or re.search(r"//\s*(CHECK|RUN):", line)
            or re.search(r'"[^"]{35,}"', line)
            or re.search(r"^\s*//\s*(RFC|Vector|Table|https?://)", line)
        )
        if not is_exempt:
            ctx.record(
                f"[LINT] {rel_path}:{line_num} -> Line exceeds 120 columns ({len(line)} chars).",
                "yellow",
            )

    m_type = re.match(
        r"^\s*type\s+([A-Za-z0-9_]+)\s*=\s*(?:const\s+)?(u8|u16|u32|u64|i8|i16|i32|i64|bool|f32|f64)(?!\s+in\b)(\[.*\])?",
        line,
    )
    if m_type:
        ctx.record(
            f"[LINT] {rel_path}:{line_num} -> Redundant primitive/slice type alias '{m_type.group(1)}'.",
            "red",
        )

    code_no_comment = re.sub(r"//.*$", "", line)
    m_usize = re.search(r"\b(usize|isize)\b", code_no_comment)
    if m_usize:
        ctx.record(
            f"[LINT] {rel_path}:{line_num} -> Prohibited non-existent type '{m_usize.group(1)}'. "
            f"Use canonical fixed-width types: u64, i64, u32, i32.",
            "red",
        )

    m_imp = re.match(r"^\s*import\s+[A-Za-z0-9_.]+\s+as\s+([A-Za-z0-9_]+)", line)
    if m_imp:
        ctx.record(
            f"[LINT] {rel_path}:{line_num} -> Namespace alias 'as {m_imp.group(1)}' prohibited.",
            "red",
        )

    if re.match(r'^\s*extern\s+"[^"]+"\s+fn\s+', line):
        ctx.record(
            f"[LINT] {rel_path}:{line_num} -> Deprecated prefix extern syntax. "
            f'Use: extern fn foo() = "sym";',
            "red",
        )

    m_comment = re.search(r"//(.*)$", line)
    if m_comment:
        c_text = m_comment.group(1)
        m_buzz = AI_BUZZWORDS.search(c_text)
        if m_buzz:
            ctx.record(
                f"[LINT] {rel_path}:{line_num} -> Banned AI buzzword '{m_buzz.group(1)}' in comment.",
                "red",
            )
        m_noise = ROBOTIC_NOISE.search(c_text)
        if m_noise:
            ctx.record(
                f"[LINT] {rel_path}:{line_num} -> Robotic noise '{m_noise.group(1)}' in comment.",
                "red",
            )
        if not is_test:
            m_inc = INCOMPLETE_MARKERS.search(c_text)
            if m_inc:
                ctx.record(
                    f"[LINT] {rel_path}:{line_num} -> Incomplete marker '{m_inc.group(0)}' prohibited.",
                    "red",
                )


def lint_file(ctx: LintContext, file_path: Path) -> None:
    try:
        rel_path = file_path.relative_to(ctx.root).as_posix()
    except ValueError:
        rel_path = file_path.as_posix()

    is_test = bool(
        re.match(r"^(tests|examples|bench|tools)/", rel_path) or rel_path.endswith("_test.goose")
    )
    try:
        lines = file_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return

    fn_counts: dict[str, int] = {}
    for ln in lines:
        m = re.match(r"^\s*(?:pub\s+)?(?:inline\s+)?fn\s+([A-Za-z0-9_]+)", ln)
        if m:
            fn_counts[m.group(1)] = fn_counts.get(m.group(1), 0) + 1

    consecutive_blanks = 0
    in_fn = False
    fn_start = 0
    fn_name = ""
    fn_depth = 0
    fn_has_loop = False
    in_loop = False
    loop_depth = 0
    in_wire_struct = False
    wire_struct_name = ""
    wire_struct_depth = 0
    fn_out_name = ""
    fn_returns_bool = False
    fn_wrote_out = False

    for i, line in enumerate(lines):
        line_num = i + 1

        if line.strip() == "":
            consecutive_blanks += 1
            if consecutive_blanks >= 2:
                ctx.record(
                    f"[LINT] {rel_path}:{line_num} -> Multiple consecutive blank lines.",
                    "yellow",
                )
            if (
                not is_test
                and in_fn
                and i > (fn_start - 1)
                and re.search(r"\{\s*$", lines[i - 1].strip())
            ):
                ctx.record(
                    f"[LINT] {rel_path}:{line_num} -> Blank line immediately after '{{' prohibited.",
                    "yellow",
                )
        else:
            consecutive_blanks = 0
            if (
                not is_test
                and in_fn
                and line.strip() == "}"
                and i > 0
                and lines[i - 1].strip() == ""
            ):
                ctx.record(
                    f"[LINT] {rel_path}:{line_num} -> Blank line immediately before '}}' prohibited.",
                    "yellow",
                )

        check_line_common(ctx, rel_path, lines, i, is_test)

        if not is_test:
            check_pass_through_wrapper(ctx, rel_path, lines, i, fn_counts)
            check_ctor_and_getter_wrappers(ctx, rel_path, lines, i)

        is_fn_start = bool(
            re.match(r"^\s*(?:pub\s+)?(?:inline\s+)?fn\s+([A-Za-z0-9_:]+)", line)
            and not re.match(r"^\s*extern\b", line)
        )
        if is_fn_start:
            sig_fn, sig_params, sig_ret, is_multiline = reconstruct_fn_signature(lines, i)
            if sig_fn:
                m_out = re.search(
                    r"\b(out(?:_[A-Za-z0-9_]+)?|dst)\s*:\s*(?:B&|u8\[:\]&|u8\[\.\.\d+\]&)",
                    sig_params,
                )
                fn_out_name = m_out.group(1) if m_out else ""
                fn_returns_bool = bool(re.search(r"(?:->\s*|\b)bool\b", sig_ret))
                fn_wrote_out = False

                if (
                    ctx.repo_token_counts
                    and not is_test
                    and sig_fn not in DEAD_CODE_EXEMPT
                    and (
                        not ctx.staged or line_num in ctx.staged_lines_by_file.get(rel_path, set())
                    )
                    and ctx.repo_token_counts.get(sig_fn, 0) <= 1
                ):
                    ctx.record(
                        f"[LINT] {rel_path}:{line_num} -> Dead code: '{sig_fn}' is never referenced.",
                        "red",
                    )

                if ctx.check_mechanical_names and re.match(
                    r"^(add|sub|mul|div|inc|dec)_(one|two|three|four|five|ten|\d+|by_\w+)$", sig_fn
                ):
                    ctx.record(
                        f"[LINT] {rel_path}:{line_num} -> Mechanical function name '{sig_fn}' prohibited.",
                        "red",
                    )

                if not is_test and re.search(
                    r":\s*bool(?:\s*=\s*(?:true|false))?\s*,\s*[A-Za-z0-9_]+\s*:\s*bool",
                    sig_params,
                ):
                    ctx.record(
                        f"[LINT] {rel_path}:{line_num} -> Boolean trap in '{sig_fn}': consecutive 'bool' params.",
                        "red",
                    )

                if (
                    not is_test
                    and not is_multiline
                    and len(line) > 100
                    and len(sig_params.split(",")) >= 5
                ):
                    ctx.record(
                        f"[LINT] {rel_path}:{line_num} -> Single-line signature '{sig_fn}' exceeds 100 cols.",
                        "yellow",
                    )

                if ctx.strict_examples and not is_test:
                    check_example_contract(ctx, rel_path, lines, i, sig_fn, sig_params, sig_ret)

                if not is_test:
                    m_iout = re.search(
                        r"out_[a-zA-Z0-9_]*(?:hex|ha\d+|response_hex)\s*:\s*[^,)]+&", sig_params
                    )
                    if m_iout:
                        ctx.record(
                            f"[LINT] {rel_path}:{line_num} -> C-style out-parameter '{m_iout.group(0)}' in '{sig_fn}'.",
                            "red",
                        )
                    if re.match(r"^(parse|decode|demux)_", sig_fn):
                        m_wrap = re.search(
                            r"\b([A-Za-z0-9_]+:\s*(?:core::)?(?:SliceReader|ByteCursor|WireReader)&)",
                            sig_params,
                        )
                        if m_wrap:
                            ctx.record(
                                f"[LINT] {rel_path}:{line_num} -> Parser '{sig_fn}' uses wrapper '{m_wrap.group(1)}'.",
                                "red",
                            )
                    check_enum_parser_default(ctx, rel_path, lines, i, sig_fn, sig_params, sig_ret)

        if not is_test and not re.match(r"^\s*//", line):
            code_only = re.sub(r"//.*$", "", line)
            if (
                re.search(
                    r"\b(expected_hash|computed_hash|expected_mac|computed_mac|hmac_tag|auth_tag|expected_digest|verify_tag)\s*(?:\[\.\.\])?\s*(==|!=)",
                    code_only,
                )
                or re.search(
                    r"(==|!=)\s*(expected_hash|computed_hash|expected_mac|computed_mac|hmac_tag|auth_tag|expected_digest|verify_tag)\b",
                    code_only,
                )
            ) and not re.search(r"\.len\s*(==|!=)", code_only):
                ctx.record(
                    f"[LINT] {rel_path}:{line_num} -> Potential timing side-channel on tag/digest comparison.",
                    "red",
                )

            m_wstruct = re.match(
                r"^\s*(?:pub\s+)?struct\s+([A-Za-z0-9_]*(?:Frame|Packet|WireHeader))\s*\{", line
            )
            if m_wstruct:
                in_wire_struct = True
                wire_struct_name = m_wstruct.group(1)
                wire_struct_depth = 1
            elif in_wire_struct:
                wire_struct_depth += line.count("{") - line.count("}")
                if wire_struct_depth <= 0:
                    in_wire_struct = False
                elif ": u8[>..]" in line:
                    ctx.record(
                        f"[LINT] {rel_path}:{line_num} -> Dynamic 'u8[>..]' inside wire struct '{wire_struct_name}'.",
                        "red",
                    )

            check_silent_cap_drop(ctx, rel_path, lines, i)

            if re.search(
                r'\b(?:index_of_slice|contains|find)\s*\([^)]*\\"[^)]*\\"', code_only
            ) or re.search(
                r"\b(?:index_of_slice|contains|find)\s*\(\s*(?:json|payload_json|claims_json|raw_json)\b",
                code_only,
            ):
                ctx.record(
                    f"[LINT] {rel_path}:{line_num} -> Naive substring search on structured JSON/wire payload.",
                    "red",
                )

            if ctx.check_auth_buf_min_cap:
                m_toy_buf = re.search(
                    r"\b(auth_header|bearer_buf|token_buf|jwt_buf|dpop_buf|proof_buf|access_token|id_token)\s*:\s*u8\[\.\.(\d+)\]",
                    code_only,
                )
                if m_toy_buf:
                    buf_name = m_toy_buf.group(1)
                    buf_cap = int(m_toy_buf.group(2))
                    if buf_cap < ctx.auth_buf_min_cap:
                        ctx.record(
                            f"[LINT] {rel_path}:{line_num} -> Miniature auth buffer "
                            f"'{buf_name}: u8[..{buf_cap}]' (< {ctx.auth_buf_min_cap} bytes).",
                            "red",
                        )

            if ctx.check_header_bloom_sync and re.search(
                r"\b(out_req|req)\.headers\.push\(", code_only
            ):
                has_bloom = False
                for offset in range(1, 4):
                    if i + offset < len(lines):
                        next_l = re.sub(r"//.*$", "", lines[i + offset])
                        if "bloom_filter" in next_l or "add_header(" in next_l:
                            has_bloom = True
                            break
                if not has_bloom:
                    ctx.record(
                        f"[LINT] {rel_path}:{line_num} -> Request bloom filter desynchronization: "
                        f"'headers.push(...)' without corresponding 'add_header(...bloom_filter, ...)'.",
                        "red",
                    )

        m_fn_entry = re.match(r"^\s*(?:pub\s+)?(?:inline\s+)?fn\s+([A-Za-z0-9_]+)", line)
        if m_fn_entry:
            in_fn = True
            fn_start = line_num
            fn_name = m_fn_entry.group(1)
            fn_depth = 0
            fn_has_loop = False
            in_loop = False
            loop_depth = 0

        if in_fn:
            if not is_test and fn_out_name and fn_returns_bool and not is_fn_start:
                code_c = re.sub(r"//.*$", "", line)
                if re.search(rf"\b{re.escape(fn_out_name)}\.(?:push|append)\b", code_c):
                    fn_wrote_out = True
                elif re.search(rf"\b{re.escape(fn_out_name)}\.(?:clear|resize|truncate)\(", code_c):
                    fn_wrote_out = False
                elif fn_wrote_out and (
                    re.search(
                        r"\bguard\b.*else\s*\{\s*return\s+(?:false|0,\s*false|\w+,\s*false)\s*;\s*\}",
                        code_c,
                    )
                    or re.search(r"^\s*return\s+(?:false|0,\s*false|\w+,\s*false)\s*;", code_c)
                ):
                    ctx.record(
                        f"[LINT] {rel_path}:{line_num} -> Dirty out-buffer leak in '{fn_name}' before error return.",
                        "red",
                    )

            if not is_test and line.strip() and not re.match(r"^\s*//", line):
                indent = len(line) - len(line.lstrip(" "))
                if indent >= 20:
                    ctx.record(
                        f"[LINT] {rel_path}:{line_num} -> Excessive nesting depth (indent {indent} >= 20). Max 3 levels.",
                        "red",
                    )

            if re.match(r"^\s*(while|for)\b", line):
                fn_has_loop = True
                in_loop = True
                loop_depth = fn_depth

            if (
                not is_test
                and in_loop
                and re.match(r"^\s*var\s+[A-Za-z0-9_]+\s*:\s*[A-Za-z0-9_]*\[>\.\.\]", line)
            ):
                ctx.record(
                    f"[LINT] {rel_path}:{line_num} -> Dynamic heap alloc 'var ...: ...[>..]' inside loop.",
                    "red",
                )

            if (
                not is_test
                and re.match(
                    r"^(?:generate|create|new|next|make|build)_.*(?:jti|nonce|cnonce|id|token|rand|uuid|secret|challenge|salt)\b",
                    fn_name,
                )
                and re.match(
                    r"^\s*var\s+(?:state|seed|rng|prng|lcg_state)[A-Za-z0-9_]*\s*:\s*(?:u64|u32|i64)\s*=\s*(?:0x[0-9a-fA-F_]+|\d+)\s*;",
                    re.sub(r"//.*$", "", line),
                )
            ):
                ctx.record(
                    f"[LINT] {rel_path}:{line_num} -> Constant local PRNG state inside '{fn_name}'.",
                    "red",
                )

            if not is_test and i > 0:
                m_alias = re.match(
                    r"^\s*(?:let|var)\s+([A-Za-z0-9_]+)\s*(?::\s*[^=]+)?=\s*([A-Za-z0-9_]+)\s*;$",
                    line,
                )
                m_prev = re.match(
                    r"^\s*(?:let|var)\s+([A-Za-z0-9_]+)\s*(?::\s*[^=]+)?=\s*([^;]+);$",
                    lines[i - 1],
                )
                if (
                    m_alias
                    and m_prev
                    and m_alias.group(2) == m_prev.group(1)
                    and m_alias.group(1) != m_prev.group(1)
                ):
                    ctx.record(
                        f"[LINT] {rel_path}:{line_num} -> Redundant local re-aliasing ('{m_alias.group(1)} = {m_prev.group(1)}').",
                        "red",
                    )

            open_cnt = line.count("{")
            close_cnt = line.count("}")
            fn_depth += open_cnt - close_cnt
            if in_loop and fn_depth <= loop_depth:
                in_loop = False
            if fn_depth <= 0 and (open_cnt > 0 or close_cnt > 0):
                fn_len = line_num - fn_start + 1
                if not is_test and fn_has_loop and fn_len > 65:
                    ctx.record(
                        f"[LINT] {rel_path}:{fn_start} -> Loop-containing function '{fn_name}' exceeds 65 lines ({fn_len} lines).",
                        "yellow",
                    )
                in_fn = False


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="goose-dev lint-invariants",
        description="Static invariant linter for Goose repositories.",
    )
    parser.add_argument("--repo", type=Path, default=None, help="Repository root directory")
    parser.add_argument("--target-file", type=str, default="", help="Single file to check")
    parser.add_argument("--staged", action="store_true", help="Inspect git staged files")
    parser.add_argument(
        "--diff-base",
        type=str,
        default="",
        help="Inspect added/modified lines in git diff <ref>...HEAD",
    )
    parser.add_argument(
        "--strict-examples",
        action="store_true",
        help="Enforce // Example: input/output contracts",
    )
    parser.add_argument(
        "--check-dead-code",
        action="store_true",
        help="Enforce zero dead (unreferenced) functions across scanned files",
    )
    parser.add_argument(
        "--wing-rules",
        action="store_true",
        help="Enable optional protocol/auth lint checks (auth buffer floor + HeaderMap bloom sync)",
    )
    parser.add_argument(
        "--check-auth-buf-min-cap",
        action="store_true",
        help="Reject auth/token/JWT fixed buffers smaller than auth_buf_min_cap (default 1024)",
    )
    parser.add_argument(
        "--check-header-bloom-sync",
        action="store_true",
        help="Reject raw req.headers.push(...) without bloom filter synchronization",
    )
    args = parser.parse_args(argv)

    root = find_repo_root(args.repo)
    if (root / ".git" / "MERGE_HEAD").exists():
        print_colored(
            "[LINT REJECTED] Linear history violation: .git/MERGE_HEAD detected. "
            "Merge commits are prohibited; use rebase or fast-forward.",
            "red",
        )
        return 1

    if sum((bool(args.target_file), bool(args.staged), bool(args.diff_base))) > 1:
        print_colored(
            "[LINT REJECTED] --target-file, --staged, and --diff-base are mutually exclusive.",
            "red",
        )
        return 1

    try:
        files, staged_lines = collect_files(args, root)
    except (ValueError, subprocess.SubprocessError) as exc:
        print_colored(f"[LINT REJECTED] Failed to collect diff files: {exc}", "red")
        return 1
    diff_mode = args.staged or bool(args.diff_base)
    token_counts = build_repo_token_index(root) if (diff_mode or args.check_dead_code) else {}

    tool_cfg = load_tool_config(root)
    raw_lint_cfg = tool_cfg.get("lint")
    lint_cfg = raw_lint_cfg if isinstance(raw_lint_cfg, dict) else {}
    wing_rules = bool(args.wing_rules or lint_cfg.get("wing_rules", False))
    check_mechanical = bool(lint_cfg.get("check_mechanical_names", True))
    check_auth_buf = bool(
        wing_rules or args.check_auth_buf_min_cap or lint_cfg.get("check_auth_buf_min_cap", False)
    )
    raw_min_cap = lint_cfg.get("auth_buf_min_cap", 1024)
    auth_buf_min_cap = (
        int(raw_min_cap) if isinstance(raw_min_cap, int) and raw_min_cap > 0 else 1024
    )
    check_bloom_sync = bool(
        wing_rules or args.check_header_bloom_sync or lint_cfg.get("check_header_bloom_sync", False)
    )

    ctx = LintContext(
        root=root,
        staged=diff_mode,
        strict_examples=args.strict_examples,
        check_dead_code=args.check_dead_code,
        check_mechanical_names=check_mechanical,
        check_auth_buf_min_cap=check_auth_buf,
        auth_buf_min_cap=auth_buf_min_cap,
        check_header_bloom_sync=check_bloom_sync,
        staged_lines_by_file=staged_lines,
        repo_token_counts=token_counts,
    )

    for file_path in files:
        lint_file(ctx, file_path)

    if ctx.violations > 0:
        print_colored(f"\n[LINT REJECTED] Found {ctx.violations} invariant violation(s).", "red")
        return 1

    print_colored(
        "[LINT PASSED] All code clarity, anti-aliasing, geometry, and history invariants satisfied.",
        "green",
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
