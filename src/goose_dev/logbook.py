# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Lemon4ksan

"""Generate and validate docs/internals.md from source logbook annotations."""

from __future__ import annotations

import argparse
import difflib
import os
import re
import shutil
import subprocess
import sys
import textwrap
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from goose_dev.common import find_repo_root, load_tool_config

SOURCE_EXTS = frozenset({".goose", ".c", ".h"})

DEFAULT_EXCLUDES = frozenset(
    {
        ".git",
        "vendor",
        "tests",
        "examples",
        "bench",
        "tools",
        "scripts",
        "scratch",
        "docs",
        ".lit",
        "build",
        "target",
        ".gemini",
    }
)

DIAGRAM_SCAN_LIMIT = 80
MIN_CLAUSE_LEN = 15
PROSE_WIDTH = 80

TAG_KINDS: tuple[str, ...] = ("Defense", "Invariant", "Quirk")

COMMENT_LINE_RE = re.compile(r"^\s*//(.*)$")
BARE_FENCE_RE = re.compile(r"^={3,}\s*$")
TITLED_FENCE_RE = re.compile(r"^={3,}\s+(.+?)\s+={3,}\s*$")
DIAGRAM_GLYPH_RE = re.compile(r"(?:\+--|┌|│|└|->|<->|==>)")
BOX_BORDER_RE = re.compile(r"[+|┌┐└┘│─]")

TAG_START_RE = re.compile(r"^\s*//\s*(Defense|Invariant|Quirk)\(([^)]*)\):(?:\s*(.*))?$")
COST_CLAUSE_RE = re.compile(r"\b(Cost|Without this|If removed|Removing):\s*", re.IGNORECASE)
INCOMPLETE_MARKER_RE = re.compile(r"\b(TODO|FIXME|HACK|XXX)\b")
INCOMPLETE_PHRASE_RE = re.compile(
    r"\b(simplified for now|placeholder implementation)\b", re.IGNORECASE
)
BUZZWORD_RE = re.compile(
    r"\b(crucial|robust|seamless(?:ly)?|leverage|pivotal|testament|"
    r"meticulous(?:ly)?|intricate|vital role|does not panic|"
    r"will not panic|never panics|comprehensive|delve|game-changer|"
    r"plethora|tapestry)\b",
    re.IGNORECASE,
)
FILE_REF_RE = re.compile(r"^file:([^#]+?)(?:#L(\d+))?$")

ENC_IGNORED_DIRS = frozenset(
    {"vendor", "worktrees", "scratch", "tools", "tests", "build", "bin", ".git", ".gemini"}
)
ENC_TAG_RE = re.compile(r"^//\s*(Defense|Invariant|Quirk)\(([^)]+)\):\s*(.+)$")
ENC_SECTION_RE = re.compile(r"^//\s*={3,}")
ENC_CONT_RE = re.compile(r"^//\s?(.*)$")
ENC_DECL_RE = re.compile(
    r"^(?:(?:inline|checkfree|root)\s+)*(?:fn|struct|enum|const)\s+([A-Za-z_][A-Za-z0-9_]*)"
)
ENC_TAG_DOCS: tuple[tuple[str, str, str], ...] = (
    ("Defense", "defenses.md", "defenses"),
    ("Invariant", "invariants.md", "invariants"),
    ("Quirk", "quirks.md", "quirks"),
)


@dataclass(frozen=True)
class EncTagEntry:
    kind: str
    group: str
    text: str
    rel_path: str
    line: int
    symbol: str


@dataclass(frozen=True)
class EncDiagramEntry:
    rel_path: str
    line: int
    body: str


@dataclass(frozen=True)
class Diagram:
    rel_path: str
    line: int
    title: str
    body: tuple[str, ...]


@dataclass(frozen=True)
class Tag:
    rel_path: str
    line: int
    kind: str
    arg: str
    text: str


@dataclass(frozen=True)
class Violation:
    rel_path: str
    line: int
    rule: str
    message: str

    def format(self) -> str:
        return f"{self.rel_path}:{self.line}: [LOGBOOK] {self.rule}: {self.message}"


def detect_repo_root(explicit_root: str | None) -> Path:
    return find_repo_root(explicit_root)


def normalize_excludes(extra: Sequence[str]) -> tuple[set[str], tuple[str, ...]]:
    names = set(DEFAULT_EXCLUDES)
    prefixes: list[str] = []
    for raw in extra:
        cleaned = raw.replace("\\", "/").strip().strip("/")
        if not cleaned:
            continue
        if "/" in cleaned:
            prefixes.append(cleaned)
        else:
            names.add(cleaned)
    return names, tuple(sorted(set(prefixes)))


def is_excluded(
    rel_posix: str, excluded_names: set[str], excluded_prefixes: tuple[str, ...]
) -> bool:
    parts = rel_posix.split("/")[:-1]
    if any(part in excluded_names for part in parts):
        return True
    return any(rel_posix.startswith(prefix + "/") for prefix in excluded_prefixes)


def collect_git_source_files(
    repo_root: Path, excluded_names: set[str], excluded_prefixes: tuple[str, ...]
) -> list[tuple[str, Path]] | None:
    if not (repo_root / ".git").exists():
        return None
    try:
        proc = subprocess.run(
            [
                "git",
                "-C",
                str(repo_root),
                "ls-files",
                "-z",
                "--",
                "*.goose",
                "*.c",
                "*.h",
            ],
            check=True,
            capture_output=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None

    found: list[tuple[str, Path]] = []
    for raw in proc.stdout.split(b"\0"):
        if not raw:
            continue
        rel_posix = Path(raw.decode("utf-8", errors="surrogateescape")).as_posix()
        abs_path = repo_root / rel_posix
        if abs_path.suffix.lower() not in SOURCE_EXTS or not abs_path.is_file():
            continue
        if is_excluded(rel_posix, excluded_names, excluded_prefixes):
            continue
        found.append((rel_posix, abs_path))

    found.sort(key=lambda item: item[0])
    return found


def collect_source_files(
    repo_root: Path, excluded_names: set[str], excluded_prefixes: tuple[str, ...]
) -> list[tuple[str, Path]]:
    git_files = collect_git_source_files(repo_root, excluded_names, excluded_prefixes)
    if git_files is not None:
        return git_files

    found: list[tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(repo_root):
        dir_rel = Path(dirpath).relative_to(repo_root).as_posix()
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            if d in excluded_names:
                continue
            cand = d if dir_rel == "." else f"{dir_rel}/{d}"
            if any(cand == p or cand.startswith(p + "/") for p in excluded_prefixes):
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for fn in sorted(filenames):
            abs_path = Path(dirpath) / fn
            if abs_path.suffix.lower() not in SOURCE_EXTS:
                continue
            rel_posix = abs_path.relative_to(repo_root).as_posix()
            if is_excluded(rel_posix, excluded_names, excluded_prefixes):
                continue
            found.append((rel_posix, abs_path))

    found.sort(key=lambda item: item[0])
    return found


def strip_comment(line: str) -> str | None:
    m = COMMENT_LINE_RE.match(line)
    if not m:
        return None
    body = m.group(1)
    if body.startswith(" "):
        body = body[1:]
    return body.rstrip()


def trim_block(block: list[str]) -> list[str]:
    end = len(block)
    while end > 0:
        stripped = block[end - 1].strip()
        if not stripped or BARE_FENCE_RE.match(stripped):
            end -= 1
        else:
            break
    start = 0
    while start < end and not block[start].strip():
        start += 1
    return block[start:end]


def parse_diagrams(rel_path: str, lines: Sequence[str]) -> list[Diagram]:
    diagrams: list[Diagram] = []
    scan_end = min(len(lines), DIAGRAM_SCAN_LIMIT)
    i = 0
    while i < scan_end:
        first = strip_comment(lines[i])
        if first is None:
            i += 1
            continue
        first_trimmed = first.strip()

        m_titled = TITLED_FENCE_RE.match(first_trimmed)
        if m_titled and any(ch not in "= " for ch in m_titled.group(1)):
            title = m_titled.group(1).strip()
            end = i + 1
            raw_body: list[str] = []
            while end < len(lines):
                body_line = strip_comment(lines[end])
                if body_line is None:
                    break
                raw_body.append(body_line)
                end += 1
            body = trim_block(raw_body)
            if body:
                diagrams.append(
                    Diagram(rel_path=rel_path, line=i + 1, title=title, body=tuple(body))
                )
            i = end
            continue

        if BARE_FENCE_RE.match(first_trimmed):
            end = i + 1
            raw_body = []
            while end < len(lines):
                body_line = strip_comment(lines[end])
                if body_line is None:
                    break
                raw_body.append(body_line)
                end += 1
            body = trim_block(raw_body)
            glyph_lines = sum(1 for ln in body if DIAGRAM_GLYPH_RE.search(ln))
            if glyph_lines >= 2:
                title = "Diagram"
                first_body = body[0].strip()
                if (
                    first_body
                    and not DIAGRAM_GLYPH_RE.search(first_body)
                    and not BOX_BORDER_RE.search(first_body)
                    and re.search(r"[A-Za-z0-9]", first_body)
                    and len(body) > 1
                ):
                    title = first_body
                    body = trim_block(body[1:])
                diagrams.append(
                    Diagram(rel_path=rel_path, line=i + 1, title=title, body=tuple(body))
                )
            i = end
            continue

        i += 1

    return diagrams


def parse_tags(rel_path: str, lines: Sequence[str]) -> list[Tag]:
    tags: list[Tag] = []
    i = 0
    total = len(lines)
    while i < total:
        m = TAG_START_RE.match(lines[i])
        if not m:
            i += 1
            continue
        kind = m.group(1)
        arg = m.group(2).strip()
        parts: list[str] = []
        first_text = (m.group(3) or "").strip()
        if first_text:
            parts.append(first_text)

        j = i + 1
        while j < total:
            if TAG_START_RE.match(lines[j]):
                break
            cont = strip_comment(lines[j])
            if cont is None:
                break
            cont_trimmed = cont.strip()
            if not cont_trimmed:
                break
            if BARE_FENCE_RE.match(cont_trimmed) or TITLED_FENCE_RE.match(cont_trimmed):
                break
            parts.append(cont_trimmed)
            j += 1

        tags.append(
            Tag(
                rel_path=rel_path,
                line=i + 1,
                kind=kind,
                arg=arg,
                text=" ".join(parts),
            )
        )
        i = j

    return tags


def validate_file_ref(
    tag: Tag, repo_root: Path, line_count_cache: dict[Path, int]
) -> Violation | None:
    m = FILE_REF_RE.match(tag.arg)
    if not m:
        return Violation(
            tag.rel_path,
            tag.line,
            "broken-ref",
            f"invalid file reference '{tag.arg}' (expected file:<relpath>[#L<n>])",
        )
    target_rel = m.group(1).replace("\\", "/").strip()
    if target_rel.startswith("/") or re.match(r"^[A-Za-z]:", target_rel):
        return Violation(
            tag.rel_path,
            tag.line,
            "broken-ref",
            f"file reference '{target_rel}' must be relative to repository root",
        )
    target = (repo_root / target_rel).resolve()
    if not target.is_relative_to(repo_root):
        return Violation(
            tag.rel_path,
            tag.line,
            "broken-ref",
            f"file reference '{target_rel}' escapes repository root",
        )
    if not target.is_file():
        return Violation(
            tag.rel_path,
            tag.line,
            "broken-ref",
            f"referenced file '{target_rel}' does not exist",
        )
    line_str = m.group(2)
    if line_str is not None:
        line_no = int(line_str)
        if target not in line_count_cache:
            content = target.read_text(encoding="utf-8", errors="replace")
            line_count_cache[target] = len(content.splitlines())
        line_count = line_count_cache[target]
        if line_no < 1 or line_no > line_count:
            return Violation(
                tag.rel_path,
                tag.line,
                "broken-ref",
                f"line L{line_no} out of range for '{target_rel}' (1..{line_count})",
            )
    return None


def validate_tag(tag: Tag, repo_root: Path, line_count_cache: dict[Path, int]) -> list[Violation]:
    issues: list[Violation] = []

    if not tag.arg:
        issues.append(
            Violation(
                tag.rel_path,
                tag.line,
                "empty-arg",
                f"{tag.kind}(...) requires a non-empty parameter",
            )
        )
    elif tag.kind == "Invariant" and tag.arg.startswith("file:"):
        ref_issue = validate_file_ref(tag, repo_root, line_count_cache)
        if ref_issue is not None:
            issues.append(ref_issue)

    for field_text in (tag.arg, tag.text):
        m_inc = INCOMPLETE_MARKER_RE.search(field_text)
        if m_inc:
            issues.append(
                Violation(
                    tag.rel_path,
                    tag.line,
                    "incomplete-marker",
                    f"marker '{m_inc.group(1)}' is not allowed in logbook tags",
                )
            )
            break

    m_phrase = INCOMPLETE_PHRASE_RE.search(tag.text)
    if m_phrase:
        issues.append(
            Violation(
                tag.rel_path,
                tag.line,
                "incomplete-marker",
                f"phrase '{m_phrase.group(1)}' is not allowed in logbook tags",
            )
        )

    m_buzz = BUZZWORD_RE.search(tag.text)
    if m_buzz:
        issues.append(
            Violation(
                tag.rel_path,
                tag.line,
                "buzzword",
                f"banned filler term '{m_buzz.group(0)}'",
            )
        )

    m_cost = COST_CLAUSE_RE.search(tag.text)
    if m_cost is None:
        if len(tag.text) < MIN_CLAUSE_LEN:
            issues.append(
                Violation(
                    tag.rel_path,
                    tag.line,
                    "short-reason",
                    f"reason text must be at least {MIN_CLAUSE_LEN} chars (got {len(tag.text)})",
                )
            )
        issues.append(
            Violation(
                tag.rel_path,
                tag.line,
                "missing-cost",
                "missing cost-of-removal clause ('Cost:', 'Without this:', 'If removed:', or 'Removing:')",
            )
        )
    else:
        reason = tag.text[: m_cost.start()].strip()
        cost = tag.text[m_cost.end() :].strip()
        if len(reason) < MIN_CLAUSE_LEN:
            issues.append(
                Violation(
                    tag.rel_path,
                    tag.line,
                    "short-reason",
                    f"reason text must be at least {MIN_CLAUSE_LEN} chars (got {len(reason)})",
                )
            )
        if len(cost) < MIN_CLAUSE_LEN:
            issues.append(
                Violation(
                    tag.rel_path,
                    tag.line,
                    "short-cost",
                    f"cost clause after '{m_cost.group(1)}:' must be at least {MIN_CLAUSE_LEN} chars (got {len(cost)})",
                )
            )

    return issues


def wrap_prose(text: str) -> str:
    return textwrap.fill(
        text,
        width=PROSE_WIDTH,
        break_long_words=False,
        break_on_hyphens=False,
    )


def inline_code(value: str) -> str:
    if "`" not in value:
        return f"`{value}`"
    longest = max(len(m.group(0)) for m in re.finditer(r"`+", value))
    fence = "`" * (longest + 1)
    padded = f" {value} " if value.startswith("`") or value.endswith("`") else value
    return f"{fence}{padded}{fence}"


def code_fence(body_lines: Sequence[str]) -> str:
    longest = 0
    for ln in body_lines:
        for m in re.finditer(r"`+", ln):
            if len(m.group(0)) > longest:
                longest = len(m.group(0))
    return "`" * max(3, longest + 1)


def relative_link(repo_root: Path, out_dir: Path, rel_path: str, line: int) -> str:
    target = repo_root / rel_path
    try:
        rel_from_out = Path(os.path.relpath(target, out_dir)).as_posix()
    except ValueError:
        rel_from_out = f"../{rel_path}"
    return f"{rel_from_out}#L{line}"


def render_tag_body(text: str) -> list[str]:
    m_cost = COST_CLAUSE_RE.search(text)
    if m_cost is None:
        return [wrap_prose(text)]
    reason = text[: m_cost.start()].strip()
    label = m_cost.group(1)
    cost = text[m_cost.end() :].strip()
    blocks: list[str] = []
    if reason:
        blocks.append(wrap_prose(reason))
    if cost:
        blocks.append(wrap_prose(f"{label}: {cost}"))
    return blocks


def render_markdown(
    repo_root: Path,
    out_path: Path,
    file_count: int,
    diagrams: Sequence[Diagram],
    tags: Sequence[Tag],
) -> str:
    out_dir = out_path.resolve().parent
    counts = {kind: 0 for kind in TAG_KINDS}
    for tag in tags:
        counts[tag.kind] += 1

    out: list[str] = [
        "# Codebase internals",
        "",
        "Generated by `tools/logbook.py`. Do not edit by hand.",
        "",
        f"Files scanned: {file_count}",
        f"Diagrams: {len(diagrams)}",
        f"Defense tags: {counts['Defense']}",
        f"Invariant tags: {counts['Invariant']}",
        f"Quirk tags: {counts['Quirk']}",
        "",
        "## Diagrams",
        "",
    ]

    if not diagrams:
        out.extend(["None.", ""])
    else:
        by_file: dict[str, list[Diagram]] = {}
        for diag in diagrams:
            by_file.setdefault(diag.rel_path, []).append(diag)
        for rel_path in sorted(by_file):
            out.extend([f"### {inline_code(rel_path)}", ""])
            for diag in by_file[rel_path]:
                href = relative_link(repo_root, out_dir, rel_path, diag.line)
                label = f"{rel_path}:{diag.line}"
                fence = code_fence(diag.body)
                out.append(f"{diag.title} ([{inline_code(label)}]({href}))")
                out.append("")
                out.append(f"{fence}text")
                out.extend(diag.body)
                out.append(fence)
                out.append("")

    for kind in TAG_KINDS:
        out.extend([f"## {kind}", ""])
        kind_tags = [t for t in tags if t.kind == kind]
        if not kind_tags:
            out.extend(["None.", ""])
            continue
        by_file_tags: dict[str, list[Tag]] = {}
        for tag in kind_tags:
            by_file_tags.setdefault(tag.rel_path, []).append(tag)
        for rel_path in sorted(by_file_tags):
            out.extend([f"### {inline_code(rel_path)}", ""])
            for tag in by_file_tags[rel_path]:
                href = relative_link(repo_root, out_dir, rel_path, tag.line)
                label = f"{rel_path}:{tag.line}"
                out.append(f"[{inline_code(label)}]({href}) ({inline_code(tag.arg)})")
                out.append("")
                for para in render_tag_body(tag.text):
                    out.append(para)
                    out.append("")

    while out and out[-1] == "":
        out.pop()
    return "\n".join(out) + "\n"


def _enc_wrap(text: str, indent: str = "") -> list[str]:
    return textwrap.wrap(
        text,
        width=PROSE_WIDTH,
        initial_indent=indent,
        subsequent_indent=indent,
        break_long_words=False,
        break_on_hyphens=False,
    )


def _find_anchor(lines: list[str], start: int) -> str:
    for idx in range(start, min(len(lines), start + 20)):
        stripped = lines[idx].strip()
        if not stripped or stripped.startswith("//"):
            continue
        match = ENC_DECL_RE.match(stripped)
        return match.group(1) if match else ""
    return ""


def collect_package_sources(
    repo_root: Path,
    packages: Sequence[str] | None,
    excluded_names: set[str],
    excluded_prefixes: tuple[str, ...],
) -> list[tuple[Path, Path]]:
    if not packages:
        return [
            (abs_path, repo_root)
            for rel_path, abs_path in collect_source_files(
                repo_root, excluded_names, excluded_prefixes
            )
            if rel_path.endswith(".goose")
        ]

    found: list[tuple[Path, Path]] = []
    seen: set[Path] = set()
    for raw in packages:
        target = (Path(raw) if Path(raw).is_absolute() else repo_root / raw).resolve()
        if not target.exists():
            raise FileNotFoundError(f"Package or file not found: {raw}")
        is_file = target.is_file()
        base = (
            repo_root
            if target.is_relative_to(repo_root)
            else (target.parent if is_file else target)
        )
        candidates = [target] if is_file else sorted(target.rglob("*.goose"))
        for path in candidates:
            resolved = path.resolve()
            if resolved.suffix != ".goose" or resolved in seen:
                continue
            rel = resolved.relative_to(base)
            if ENC_IGNORED_DIRS & set(rel.parts[:-1]):
                continue
            seen.add(resolved)
            found.append((resolved, base))
    return found


def parse_encyclopedia_file(
    path: Path, base: Path
) -> tuple[list[EncTagEntry], list[EncDiagramEntry]]:
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    rel = path.relative_to(base).as_posix()
    tags: list[EncTagEntry] = []
    diagrams: list[EncDiagramEntry] = []

    idx = 0
    while idx < min(len(lines), DIAGRAM_SCAN_LIMIT):
        if not ENC_SECTION_RE.match(lines[idx]):
            idx += 1
            continue
        end = idx + 1
        while (
            end < len(lines)
            and lines[end].startswith("//")
            and not ENC_SECTION_RE.match(lines[end])
        ):
            end += 1
        if end < len(lines) and ENC_SECTION_RE.match(lines[end]) and end > idx + 1:
            raw_block = lines[idx : end + 1]
            non_empty = [ln for ln in raw_block if ln.strip() != "//"]
            cut = 3 if all(ln.startswith("// ") for ln in non_empty) else 2
            body = "\n".join("" if ln.strip() == "//" else ln[cut:].rstrip() for ln in raw_block)
            diagrams.append(EncDiagramEntry(rel_path=rel, line=idx + 1, body=body))
            idx = end + 1
        else:
            idx = end if end > idx + 1 else idx + 1

    idx = 0
    while idx < len(lines):
        match = ENC_TAG_RE.match(lines[idx].lstrip())
        if not match:
            idx += 1
            continue
        parts = [match.group(3).strip()]
        end = idx + 1
        while end < len(lines):
            stripped = lines[end].lstrip()
            if ENC_TAG_RE.match(stripped) or ENC_SECTION_RE.match(stripped):
                break
            cont = ENC_CONT_RE.match(stripped)
            if not cont or not cont.group(1).strip():
                break
            parts.append(cont.group(1).strip())
            end += 1
        text = " ".join(" ".join(parts).split())
        anchor = _find_anchor(lines, end)
        tags.append(EncTagEntry(match.group(1), match.group(2).strip(), text, rel, idx + 1, anchor))
        idx = end
    return tags, diagrams


def build_encyclopedia_outputs(
    sources: Sequence[tuple[Path, Path]],
    out_dir: Path,
    repo_root: Path,
    *,
    title_prefix: str = "Logbook",
    generator_label: str = "goose-dev logbook",
) -> dict[str, str]:
    tags_by_kind: dict[str, list[EncTagEntry]] = defaultdict(list)
    diagrams: list[EncDiagramEntry] = []
    for path, base in sources:
        file_tags, file_diagrams = parse_encyclopedia_file(path, base)
        for tag in file_tags:
            tags_by_kind[tag.kind].append(tag)
        diagrams.extend(file_diagrams)

    outputs: dict[str, str] = {}
    for kind, filename, suffix in ENC_TAG_DOCS:
        intro = f"Generated from `// {kind}(...):` tags by `{generator_label}`."
        out = [f"# {title_prefix}: {suffix}", "", *_enc_wrap(f"{intro} Do not edit manually."), ""]
        entries = sorted(tags_by_kind[kind], key=lambda e: (e.group, e.rel_path, e.line))
        if not entries:
            out.extend(["No tagged entries yet.", ""])
        else:
            grouped: dict[str, list[EncTagEntry]] = defaultdict(list)
            for entry in entries:
                grouped[entry.group].append(entry)
            for group in sorted(grouped):
                out.extend([f"## {group}", ""])
                for entry in grouped[group]:
                    href = relative_link(repo_root, out_dir, entry.rel_path, entry.line)
                    link = f"[{entry.rel_path}:{entry.line}]({href})"
                    sym = f" (`{entry.symbol}`)" if entry.symbol else ""
                    out.extend([f"- {link}{sym}:", *_enc_wrap(entry.text, indent="  ")])
                out.append("")
        outputs[filename] = "\n".join(out)

    intro = f"Generated from module-top `// ===` diagrams by `{generator_label}`."
    out = [f"# {title_prefix}: module maps", "", *_enc_wrap(f"{intro} Do not edit manually."), ""]
    if not diagrams:
        out.extend(["No module diagrams yet.", ""])
    else:
        by_file: dict[str, list[EncDiagramEntry]] = defaultdict(list)
        for item in sorted(diagrams, key=lambda d: (d.rel_path, d.line)):
            by_file[item.rel_path].append(item)
        for rel_path in sorted(by_file):
            out.extend([f"## {rel_path}", ""])
            for item in by_file[rel_path]:
                ticks = [3, *(len(m) + 1 for m in re.findall(r"`+", item.body))]
                fence = "`" * max(ticks)
                href = relative_link(repo_root, out_dir, item.rel_path, item.line)
                link = f"[{item.rel_path}:{item.line}]({href})"
                out.extend([f"Source: {link}", "", f"{fence}text", item.body, fence, ""])
    outputs["module_maps.md"] = "\n".join(out)
    return outputs


def check_encyclopedia_outputs(out_dir: Path, expected: dict[str, str]) -> int:
    failed = False
    for name in sorted(expected):
        target = out_dir / name
        if not target.is_file():
            sys.stderr.write(f"[MISSING] {target}\n")
            failed = True
            continue
        actual = target.read_text(encoding="utf-8")
        if actual != expected[name]:
            diff = difflib.unified_diff(
                actual.splitlines(keepends=True),
                expected[name].splitlines(keepends=True),
                fromfile=f"a/{name}",
                tofile=f"b/{name}",
            )
            sys.stderr.write(f"[STALE] {target}\n{''.join(diff)}")
            failed = True
    if out_dir.is_dir():
        for existing in sorted(out_dir.rglob("*.md")):
            rel = existing.relative_to(out_dir)
            if len(rel.parts) > 1 or rel.name not in expected:
                sys.stderr.write(f"[ORPHAN] {existing}\n")
                failed = True
    return 1 if failed else 0


def find_goosemarklint(repo_root: Path) -> Path | None:
    found = shutil.which("goosemarklint")
    if found:
        return Path(found)
    exe = "goosemarklint.exe" if sys.platform == "win32" else "goosemarklint"
    candidates = (
        repo_root / "bin" / exe,
        repo_root / "goosemarklint" / exe,
        repo_root / "goosemarklint" / "bin" / exe,
        repo_root.parent / "goosemarklint" / exe,
        repo_root.parent / "goosemarklint" / "bin" / exe,
    )
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="goose-dev logbook",
        description=(
            "Generate and validate docs/internals.md or multi-file docs/logbook/*.md "
            "from source logbook annotations."
        ),
    )
    parser.add_argument(
        "--root",
        "--repo",
        dest="root",
        default=None,
        help="Repository root directory (default: nearest git root or current directory).",
    )
    parser.add_argument(
        "--out",
        default="",
        help="Single-file output Markdown path relative to --root or absolute (default: docs/internals.md).",
    )
    parser.add_argument(
        "--out-dir",
        default="",
        help="Multi-file logbook output directory (writes defenses.md, invariants.md, quirks.md, module_maps.md).",
    )
    parser.add_argument(
        "--packages",
        nargs="+",
        default=None,
        help="Package directories or .goose files to scan (used with --out-dir).",
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        help="Additional directory name or relative path to exclude (repeatable).",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Validate annotations and verify output matches generated bytes without writing.",
    )
    parser.add_argument(
        "--lint",
        action="store_true",
        help="Run goosemarklint on generated Markdown files if installed.",
    )
    args = parser.parse_args(argv)

    repo_root = detect_repo_root(args.root)
    if not repo_root.is_dir():
        print(
            f"{repo_root}:0: [LOGBOOK] bad-root: repository root does not exist",
            file=sys.stderr,
        )
        return 1

    tool_cfg = load_tool_config(repo_root)
    raw_lb = tool_cfg.get("logbook")
    lb_cfg = raw_lb if isinstance(raw_lb, dict) else {}

    out_dir_raw = args.out_dir
    if not out_dir_raw and not args.out:
        cfg_out_dir = lb_cfg.get("out_dir")
        if isinstance(cfg_out_dir, str) and cfg_out_dir.strip():
            out_dir_raw = cfg_out_dir.strip()

    excluded_names, excluded_prefixes = normalize_excludes(args.exclude)

    if out_dir_raw:
        out_dir = Path(out_dir_raw)
        if not out_dir.is_absolute():
            out_dir = repo_root / out_dir
        out_dir = out_dir.resolve()
        packages = args.packages
        if packages is None:
            cfg_pkgs = lb_cfg.get("packages")
            if isinstance(cfg_pkgs, list) and cfg_pkgs:
                packages = [str(p) for p in cfg_pkgs if str(p).strip()]
        title_prefix = str(lb_cfg.get("title_prefix", "Logbook")).strip() or "Logbook"
        gen_label = (
            str(lb_cfg.get("generator_label", "goose-dev logbook")).strip() or "goose-dev logbook"
        )
        try:
            sources = collect_package_sources(
                repo_root, packages, excluded_names, excluded_prefixes
            )
        except FileNotFoundError as exc:
            sys.stderr.write(f"[ERROR] {exc}\n")
            return 1
        expected = build_encyclopedia_outputs(
            sources,
            out_dir,
            repo_root,
            title_prefix=title_prefix,
            generator_label=gen_label,
        )
        if args.check:
            rc = check_encyclopedia_outputs(out_dir, expected)
            if rc == 0:
                print(f"[OK] Logbook docs up to date in {out_dir}.")
            return rc
        out_dir.mkdir(parents=True, exist_ok=True)
        written: list[str] = []
        for name in sorted(expected):
            target = out_dir / name
            target.write_text(expected[name], encoding="utf-8", newline="\n")
            written.append(str(target))
        if args.lint:
            marklint = find_goosemarklint(repo_root)
            if marklint is None:
                print("[INFO] goosemarklint not found; skipping --lint.")
            else:
                res = subprocess.run([str(marklint), "check", *written], cwd=repo_root, check=False)
                if res.returncode != 0:
                    return res.returncode
        print(f"[OK] Generated {len(written)} logbook file(s) in {out_dir}.")
        return 0

    out_path = Path(args.out or "docs/internals.md")
    if not out_path.is_absolute():
        out_path = repo_root / out_path
    out_path = out_path.resolve()

    files = collect_source_files(repo_root, excluded_names, excluded_prefixes)

    diagrams: list[Diagram] = []
    tags: list[Tag] = []
    violations: list[Violation] = []
    line_count_cache: dict[Path, int] = {}

    for rel_path, abs_path in files:
        content = abs_path.read_text(encoding="utf-8", errors="replace")
        lines = content.splitlines()
        diagrams.extend(parse_diagrams(rel_path, lines))
        file_tags = parse_tags(rel_path, lines)
        for tag in file_tags:
            violations.extend(validate_tag(tag, repo_root, line_count_cache))
        tags.extend(file_tags)

    if violations:
        for issue in violations:
            print(issue.format(), file=sys.stderr)
        return 1

    expected_text = render_markdown(repo_root, out_path, len(files), diagrams, tags)
    expected_bytes = expected_text.encode("utf-8")

    if args.check:
        try:
            out_rel = out_path.relative_to(repo_root).as_posix()
        except ValueError:
            out_rel = out_path.as_posix()
        if not out_path.is_file():
            print(
                f"{out_rel}:1: [LOGBOOK] missing-output: file does not exist; run without --check",
                file=sys.stderr,
            )
            return 1
        actual_bytes = out_path.read_bytes()
        if actual_bytes != expected_bytes:
            print(
                f"{out_rel}:1: [LOGBOOK] drift: file differs from generated output; run without --check",
                file=sys.stderr,
            )
            return 1
        return 0

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "wb") as fp:
        fp.write(expected_bytes)
    if args.lint:
        marklint = find_goosemarklint(repo_root)
        if marklint is None:
            print("[INFO] goosemarklint not found; skipping --lint.")
        else:
            res = subprocess.run(
                [str(marklint), "check", str(out_path)], cwd=repo_root, check=False
            )
            if res.returncode != 0:
                return res.returncode
    return 0


if __name__ == "__main__":
    sys.exit(main())
