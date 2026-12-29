# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Lemon4ksan

"""Discover and update pinned Goose imports, tool specs, release URLs, and Dockerfile ARGs."""

from __future__ import annotations

import argparse
import difflib
import glob
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

GITHUB_API = "https://api.github.com"
USER_AGENT = "goose-dev-deps-update/0.1"
IGNORED_DIRS = frozenset({".git", "build", ".lit", "node_modules", "__pycache__", ".ruff_cache"})

_SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
_CALVER_RE = re.compile(r"^v?(19\d{2}|20\d{2}|21\d{2})\.(\d+)(?:\.(\d+))?$")
_HEX40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_LINK_NEXT_RE = re.compile(r'<([^>]+)>;\s*rel="next"')

_GOOSE_IMPORT_RE = re.compile(
    r'(?P<head>\bimport[ \t]+[A-Za-z0-9_]+[ \t]+from[ \t]+")'
    r'(?P<prefix>github\.com/)?(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)@(?P<ver>[^"]+)(?P<tail>")'
)
_PKG_DIR_RE = re.compile(
    r"(?P<head>/pkg/(?:github\.com/)?)(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(?P<ver>v?\d[^/\s\"'`;)]*)"
)
_GIT_SPEC_RE = re.compile(
    r"(?P<head>git\+https://github\.com/)(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)\.git@(?P<ver>[^\s\"']+)"
)
_GOOSE_ASSET_URL_RE = re.compile(
    r"https://github\.com/aardappel/goose/releases/download/(?P<ver>v?\d[^/\s\"']+)/goose-(?P=ver)-(?P<suffix>[^\s\"'/]+)"
)
_GOOSE_PKG_VAR_RE = re.compile(
    r'PKG="goose-(?P<ver>v?\d[^"\s]+?)-(?P<suffix>macos-[A-Za-z0-9_.-]+)"'
)
_GOOSE_VAR_URL_RE = re.compile(
    r"https://github\.com/aardappel/goose/releases/download/(?P<ver>v?\d[^/\s\"']+)/\$\{PKG\}\.tar\.gz"
)
_DOCKER_SHA256SUM_RE = re.compile(
    r"(https://github\.com/aardappel/goose/releases/download/(?P<ver>v?\d[^/\s\"']+)/goose-(?P=ver)-(?P<suffix>[^\s\"'/]+)[\s\S]{0,240}?echo\s+\")(?P<sha>[0-9a-fA-F]{64})([ \t]+[^\s\"]+\"\s*\|\s*sha256sum\s+-c\s+-)"
)
_BARE_VERSION_RE = re.compile(r'(?<![A-Za-z0-9_])(?:VERSION="|\$version\s*=\s*")(v?\d[^"]+)"')
_LIT_ASSET_URL_RE = re.compile(
    r"https://github\.com/Lemon4ksan/goose-lit/releases/download/(?P<ver>v?\d[^/\s\"']+)/goose-lit-(?P=ver)-(?P<suffix>[^\s\"'/]+)"
)
_LIT_CLONE_RE = re.compile(
    r"(?P<head>git[ \t]+clone\b[^\n]*?--branch[ \t]+)(?P<ver>v?\d[^\s\"']+)(?P<tail>[ \t]+https://github\.com/Lemon4ksan/goose-lit\.git)"
)
_SETUP_UNIX_ASSET_RE = re.compile(
    r'ASSET="goose-\$\{VERSION\}-(?P<suffix>[^"]+)"(?P<gap>[\s\S]{0,160}?EXPECTED_SHA=")(?P<sha>[0-9a-fA-F]{64})(?P<end>")'
)
_SETUP_WIN_ASSET_RE = re.compile(
    r'\$asset\s*=\s*"goose-\$version-(?P<suffix>[^"]+)"(?P<gap>[\s\S]{0,160}?\$expectedSha\s*=\s*")(?P<sha>[0-9a-fA-F]{64})(?P<end>")'
)


@dataclass(frozen=True)
class ImportRef:
    """Single pinned Goose dependency reference discovered in a file."""

    rel_path: str
    repo: str
    version: str
    prefix: str


@dataclass
class DepsConfig:
    """Configuration for a `deps-update` scan."""

    root: Path
    repo: str | None = None
    ignore: tuple[str, ...] = ()
    import_files: list[str] = field(default_factory=list)
    goose_release_files: list[str] = field(default_factory=list)
    lit_release_files: list[str] = field(default_factory=list)
    goose_dev_files: list[str] = field(default_factory=list)
    docker_config: dict[str, Any] | None = None


@dataclass
class DepUpdate:
    """Planned atomic update for a single upstream repository."""

    repo: str
    current_version: str
    new_version: str
    edits: dict[str, tuple[str, str]]
    summary: list[str] = field(default_factory=list)
    drift: bool = False
    versions_found: list[str] = field(default_factory=list)


@dataclass
class UpdatePlan:
    """Result of scanning a repository for available Goose dependency updates."""

    updates: list[DepUpdate] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def parse_version(tag: str) -> tuple[str, tuple[int, ...]] | None:
    """Parse a strict semver or calver tag, returning `None` for prereleases and other tags."""
    s = tag.strip()
    m_cal = _CALVER_RE.match(s)
    if m_cal:
        patch = int(m_cal.group(3)) if m_cal.group(3) is not None else 0
        return ("calver", (int(m_cal.group(1)), int(m_cal.group(2)), patch))
    m_sem = _SEMVER_RE.match(s)
    if m_sem:
        return ("semver", (int(m_sem.group(1)), int(m_sem.group(2)), int(m_sem.group(3))))
    return None


def pick_latest_version(current_tag: str, tags: Sequence[str]) -> str | None:
    """Return the newest tag in the same format family strictly greater than `current_tag`."""
    cur = parse_version(current_tag)
    if cur is None:
        return None
    family, cur_key = cur
    best_tag: str | None = None
    best_key = cur_key
    for cand in tags:
        parsed = parse_version(cand)
        if parsed is None or parsed[0] != family:
            continue
        if parsed[1] > best_key:
            best_key = parsed[1]
            best_tag = cand
    return best_tag


def _min_version_tag(tags: Sequence[str]) -> str:
    parsed = [(parse_version(t), t) for t in tags]
    valid = [(p[1], t) for p, t in parsed if p is not None]
    if valid:
        valid.sort(key=lambda item: item[0])
        return valid[0][1]
    return sorted(tags)[0]


def _github_headers(token: str | None) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _fetch_json(url: str, token: str | None = None) -> tuple[Any, dict[str, str]]:
    if not url.startswith(f"{GITHUB_API}/"):
        raise ValueError(f"Refusing non-GitHub-API URL in API client: {url}")
    req = urllib.request.Request(url, headers=_github_headers(token))
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            headers = {k.lower(): v for k, v in resp.headers.items()}
            return data, headers
    except urllib.error.HTTPError as exc:
        if exc.code in {403, 429}:
            retry = exc.headers.get("Retry-After") if exc.headers else None
            reset = exc.headers.get("X-RateLimit-Reset") if exc.headers else None
            detail = f"Retry-After={retry}" if retry else f"reset={reset or 'unknown'}"
            raise RuntimeError(
                f"GitHub API rate limit or permission error ({exc.code}) for {url} ({detail})"
            ) from exc
        raise


def list_tags(repo: str, token: str | None = None) -> list[str]:
    """Fetch all tag names for `owner/repo` using GitHub REST pagination."""
    url: str | None = f"{GITHUB_API}/repos/{repo}/tags?per_page=100"
    tags: list[str] = []
    seen: set[str] = set()
    while url:
        data, headers = _fetch_json(url, token=token)
        if not isinstance(data, list):
            break
        for item in data:
            name = item.get("name") if isinstance(item, dict) else None
            if isinstance(name, str) and name and name not in seen:
                seen.add(name)
                tags.append(name)
        link = headers.get("link", "")
        m_next = _LINK_NEXT_RE.search(link)
        url = m_next.group(1) if m_next else None
    return tags


def list_releases(repo: str, token: str | None = None) -> dict[str, set[str]]:
    """Fetch published (non-draft, non-prerelease) releases mapped to asset filenames."""
    url: str | None = f"{GITHUB_API}/repos/{repo}/releases?per_page=100"
    releases: dict[str, set[str]] = {}
    while url:
        data, headers = _fetch_json(url, token=token)
        if not isinstance(data, list):
            break
        for item in data:
            if not isinstance(item, dict):
                continue
            if item.get("draft") or item.get("prerelease"):
                continue
            tag = item.get("tag_name")
            if not isinstance(tag, str) or not tag:
                continue
            asset_names: set[str] = set()
            raw_assets = item.get("assets")
            if isinstance(raw_assets, list):
                for asset in raw_assets:
                    name = asset.get("name") if isinstance(asset, dict) else None
                    if isinstance(name, str) and name:
                        asset_names.add(name)
            releases[tag] = asset_names
        link = headers.get("link", "")
        m_next = _LINK_NEXT_RE.search(link)
        url = m_next.group(1) if m_next else None
    return releases


def resolve_tag_commit_sha(repo: str, tag: str, token: str | None = None) -> str:
    """Resolve a GitHub tag (lightweight or annotated) to its peeled 40-hex commit SHA."""
    ref_url = f"{GITHUB_API}/repos/{repo}/git/ref/tags/{tag}"
    data, _ = _fetch_json(ref_url, token=token)
    obj = data.get("object") if isinstance(data, dict) else None
    for _ in range(5):
        if not isinstance(obj, dict):
            break
        obj_type = obj.get("type")
        sha = obj.get("sha")
        if obj_type == "commit" and isinstance(sha, str) and _HEX40_RE.match(sha):
            return sha.lower()
        next_url = obj.get("url")
        if not isinstance(next_url, str) or not next_url:
            break
        next_data, _ = _fetch_json(next_url, token=token)
        obj = next_data.get("object") if isinstance(next_data, dict) else None
    raise RuntimeError(f"Could not resolve commit SHA for {repo}@{tag}")


def compute_asset_sha256(url: str, token: str | None = None) -> str:
    """Stream a release asset and return its lowercase SHA256 hex digest."""
    headers = {"User-Agent": USER_AGENT}
    if token and url.startswith("https://api.github.com/"):
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    digest = hashlib.sha256()
    total = 0
    with urllib.request.urlopen(req, timeout=120) as resp:
        status = getattr(resp, "status", 200)
        if status != 200:
            raise RuntimeError(f"Unexpected HTTP {status} downloading {url}")
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            digest.update(chunk)
    if total == 0:
        raise RuntimeError(f"Downloaded empty asset from {url}")
    return digest.hexdigest()


def _strip_goose_comments_preserving_lines(text: str) -> str:
    """Replace Goose `//` and `/* ... */` comments with spaces while keeping newlines."""
    out: list[str] = []
    i = 0
    n = len(text)
    in_block = False
    in_string = False
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if in_block:
            if ch == "*" and nxt == "/":
                out.extend((" ", " "))
                in_block = False
                i += 2
                continue
            out.append("\n" if ch == "\n" else " ")
            i += 1
            continue
        if in_string:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(nxt)
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and nxt == "/":
            while i < n and text[i] != "\n":
                out.append(" ")
                i += 1
            continue
        if ch == "/" and nxt == "*":
            out.extend((" ", " "))
            in_block = True
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _expand_file_patterns(root: Path, patterns: Sequence[str]) -> list[Path]:
    found: dict[str, Path] = {}
    for pat in patterns:
        raw = pat.strip()
        if not raw:
            continue
        full_pat = str(root / raw)
        for match in glob.glob(full_pat, recursive=True):
            p = Path(match)
            if p.is_file():
                try:
                    rel = p.resolve().relative_to(root.resolve()).as_posix()
                except ValueError:
                    continue
                found[rel] = p
    return [found[k] for k in sorted(found)]


def _iter_goose_files(root: Path) -> list[Path]:
    result: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in IGNORED_DIRS)
        for name in sorted(filenames):
            if name.endswith(".goose"):
                result.append(Path(dirpath) / name)
    return result


def _is_comment_line(line: str) -> bool:
    stripped = line.lstrip()
    return stripped.startswith(("#", "//"))


def _norm_repo(repo: str | None) -> str:
    return (repo or "").strip().lower()


def scan_goose_imports(
    root: Path,
    self_repo: str | None = None,
    extra_files: Sequence[str] = (),
) -> dict[str, list[ImportRef]]:
    """Scan `*.goose` files and explicitly configured extra files for pinned Goose imports."""
    self_key = _norm_repo(self_repo)
    refs: dict[str, list[ImportRef]] = {}
    seen_files: set[str] = set()

    for path in _iter_goose_files(root):
        rel = path.resolve().relative_to(root.resolve()).as_posix()
        seen_files.add(rel)
        text = path.read_text(encoding="utf-8", errors="replace")
        cleaned = _strip_goose_comments_preserving_lines(text)
        for m in _GOOSE_IMPORT_RE.finditer(cleaned):
            repo = m.group("repo")
            if self_key and _norm_repo(repo) == self_key:
                continue
            ref = ImportRef(
                rel_path=rel,
                repo=repo,
                version=m.group("ver"),
                prefix=m.group("prefix") or "",
            )
            refs.setdefault(repo, []).append(ref)

    for path in _expand_file_patterns(root, extra_files):
        rel = path.resolve().relative_to(root.resolve()).as_posix()
        if rel in seen_files:
            continue
        seen_files.add(rel)
        text = path.read_text(encoding="utf-8", errors="replace")
        for line in text.splitlines():
            if _is_comment_line(line):
                continue
            for m in _GOOSE_IMPORT_RE.finditer(line):
                repo = m.group("repo")
                if self_key and _norm_repo(repo) == self_key:
                    continue
                ref = ImportRef(
                    rel_path=rel,
                    repo=repo,
                    version=m.group("ver"),
                    prefix=m.group("prefix") or "",
                )
                refs.setdefault(repo, []).append(ref)
            for m in _PKG_DIR_RE.finditer(line):
                repo = m.group("repo")
                if self_key and _norm_repo(repo) == self_key:
                    continue
                prefix = "github.com/" if "/pkg/github.com/" in m.group("head") else ""
                ref = ImportRef(
                    rel_path=rel,
                    repo=repo,
                    version=m.group("ver"),
                    prefix=prefix,
                )
                refs.setdefault(repo, []).append(ref)
    return refs


def _rewrite_goose_file_imports(text: str, repo: str, new_version: str) -> tuple[str, int]:
    """Rewrite only non-comment import statements for `repo` in a `.goose` file."""
    cleaned = _strip_goose_comments_preserving_lines(text)
    replacements: list[tuple[int, int, str]] = []
    for m in _GOOSE_IMPORT_RE.finditer(cleaned):
        if m.group("repo") != repo:
            continue
        if m.group("ver") == new_version:
            continue
        s, e = m.span("ver")
        replacements.append((s, e, new_version))
    if not replacements:
        return text, 0
    buf = text
    for s, e, rep in reversed(replacements):
        buf = buf[:s] + rep + buf[e:]
    return buf, len(replacements)


def _rewrite_extra_file_imports(text: str, repo: str, new_version: str) -> tuple[str, int]:
    """Rewrite import statements and `/pkg/<owner>/<repo>/<ver>` dirs in non-comment lines."""
    count = 0
    lines_out: list[str] = []
    for line in text.splitlines(keepends=True):
        if _is_comment_line(line):
            lines_out.append(line)
            continue

        def _rep_imp(m: re.Match[str]) -> str:
            nonlocal count
            if m.group("repo") == repo and m.group("ver") != new_version:
                count += 1
                return f"{m.group('head')}{m.group('prefix') or ''}{repo}@{new_version}{m.group('tail')}"
            return m.group(0)

        def _rep_pkg(m: re.Match[str]) -> str:
            nonlocal count
            if m.group("repo") == repo and m.group("ver") != new_version:
                count += 1
                return f"{m.group('head')}{repo}/{new_version}"
            return m.group(0)

        new_line = _GOOSE_IMPORT_RE.sub(_rep_imp, line)
        new_line = _PKG_DIR_RE.sub(_rep_pkg, new_line)
        lines_out.append(new_line)
    return "".join(lines_out), count


def _merge_edit(edits: dict[str, tuple[str, str]], rel: str, original: str, updated: str) -> None:
    if original == updated:
        return
    if rel in edits:
        first_orig, _ = edits[rel]
        edits[rel] = (first_orig, updated)
    else:
        edits[rel] = (original, updated)


def _read_current_text(root: Path, edits: dict[str, tuple[str, str]], rel: str) -> tuple[str, str]:
    if rel in edits:
        return edits[rel]
    orig = (root / rel).read_text(encoding="utf-8")
    return orig, orig


def _extract_arg_value(text: str, arg_name: str) -> str | None:
    m = re.search(rf"(?m)^ARG[ \t]+{re.escape(arg_name)}=([^\s]+)[ \t]*$", text)
    return m.group(1) if m else None


def _replace_arg_value(text: str, arg_name: str, new_value: str) -> tuple[str, bool]:
    pattern = re.compile(rf"(?m)^(ARG[ \t]+{re.escape(arg_name)}=)([^\s]+)([ \t]*)$")
    replaced = False

    def _sub(m: re.Match[str]) -> str:
        nonlocal replaced
        if m.group(2) != new_value:
            replaced = True
        return f"{m.group(1)}{new_value}{m.group(3)}"

    return pattern.sub(_sub, text), replaced


def _is_workflow_path(rel_path: str) -> bool:
    return rel_path.replace("\\", "/").startswith(".github/workflows/")


def _filter_skip_workflows(
    repo: str,
    edits: dict[str, tuple[str, str]],
    warnings: list[str],
) -> dict[str, tuple[str, str]]:
    kept: dict[str, tuple[str, str]] = {}
    skipped: list[str] = []
    for rel, pair in edits.items():
        if _is_workflow_path(rel):
            skipped.append(rel)
        else:
            kept[rel] = pair
    if skipped:
        warnings.append(
            f"--skip-workflows: skipped {len(skipped)} workflow file(s) for {repo}: "
            + ", ".join(sorted(skipped))
        )
    return kept


def _cached_tags(cache: dict[str, list[str]], repo: str, token: str | None) -> list[str]:
    if repo not in cache:
        cache[repo] = list_tags(repo, token=token)
    return cache[repo]


def _plan_package_updates(
    root: Path,
    cfg: DepsConfig,
    token: str | None,
    only_key: str,
    tag_cache: dict[str, list[str]],
    release_targets: dict[str, str | None],
) -> list[DepUpdate]:
    updates: list[DepUpdate] = []
    ignored = {_norm_repo(r) for r in cfg.ignore}
    docker_cfg = cfg.docker_config or {}
    docker_file = docker_cfg.get("file") if isinstance(docker_cfg.get("file"), str) else None
    docker_pkgs = docker_cfg.get("packages") if isinstance(docker_cfg.get("packages"), dict) else {}

    imports_by_repo = scan_goose_imports(root, self_repo=cfg.repo, extra_files=cfg.import_files)
    all_pkg_repos = sorted(set(imports_by_repo.keys()) | set(docker_pkgs.keys()))

    for repo in all_pkg_repos:
        repo_key = _norm_repo(repo)
        if repo_key in ignored:
            continue
        if only_key and repo_key != only_key:
            continue

        refs = imports_by_repo.get(repo, [])
        versions = {r.version for r in refs}
        pkg_meta = docker_pkgs.get(repo) if isinstance(docker_pkgs.get(repo), dict) else None
        docker_text = ""
        if docker_file and pkg_meta and (root / docker_file).is_file():
            docker_text = (root / docker_file).read_text(encoding="utf-8")
            ver_arg = pkg_meta.get("version_arg")
            if isinstance(ver_arg, str):
                cur_arg = _extract_arg_value(docker_text, ver_arg)
                if cur_arg:
                    versions.add(cur_arg)

        if not versions:
            continue
        min_ver = _min_version_tag(sorted(versions))
        if repo_key in release_targets:
            forced = release_targets[repo_key]
            if forced is None:
                continue
            latest = forced
        else:
            tags = _cached_tags(tag_cache, repo, token)
            latest = pick_latest_version(min_ver, tags)
        if latest is None or (len(versions) == 1 and next(iter(versions)) == latest):
            continue

        edits: dict[str, tuple[str, str]] = {}
        summary: list[str] = []
        import_count = 0
        for rel in sorted({r.rel_path for r in refs}):
            orig, cur = _read_current_text(root, edits, rel)
            if rel.endswith(".goose"):
                upd_text, n = _rewrite_goose_file_imports(cur, repo, latest)
            else:
                upd_text, n = _rewrite_extra_file_imports(cur, repo, latest)
            if n:
                import_count += n
                _merge_edit(edits, rel, orig, upd_text)
        if import_count:
            summary.append(f"updated {import_count} import/path reference(s)")

        if docker_file and pkg_meta and (root / docker_file).is_file():
            orig, cur = _read_current_text(root, edits, docker_file)
            ver_arg = pkg_meta.get("version_arg")
            sha_arg = pkg_meta.get("sha_arg")
            updated_df = cur
            df_changed = False
            if isinstance(ver_arg, str):
                updated_df, ch = _replace_arg_value(updated_df, ver_arg, latest)
                df_changed = df_changed or ch
            if isinstance(sha_arg, str):
                commit_sha = resolve_tag_commit_sha(repo, latest, token=token)
                updated_df, ch = _replace_arg_value(updated_df, sha_arg, commit_sha)
                df_changed = df_changed or ch
            if df_changed:
                _merge_edit(edits, docker_file, orig, updated_df)
                summary.append(f"updated {docker_file} ({ver_arg}/{sha_arg})")

        if not edits:
            continue
        updates.append(
            DepUpdate(
                repo=repo,
                current_version=min_ver,
                new_version=latest,
                edits=edits,
                summary=summary,
                drift=len(versions) > 1,
                versions_found=sorted(versions),
            )
        )
    return updates


def _plan_git_spec_updates(
    root: Path,
    cfg: DepsConfig,
    token: str | None,
    only_key: str,
    tag_cache: dict[str, list[str]],
) -> list[DepUpdate]:
    if not cfg.goose_dev_files:
        return []
    ignored = {_norm_repo(r) for r in cfg.ignore}
    by_repo: dict[str, tuple[set[str], list[str]]] = {}
    for path in _expand_file_patterns(root, cfg.goose_dev_files):
        rel = path.resolve().relative_to(root.resolve()).as_posix()
        text = path.read_text(encoding="utf-8", errors="replace")
        for m in _GIT_SPEC_RE.finditer(text):
            repo = m.group("repo")
            if _norm_repo(repo) in ignored:
                continue
            if only_key and _norm_repo(repo) != only_key:
                continue
            vers, rels = by_repo.setdefault(repo, (set(), []))
            vers.add(m.group("ver"))
            if rel not in rels:
                rels.append(rel)

    updates: list[DepUpdate] = []
    for repo, (versions, rels) in sorted(by_repo.items()):
        min_ver = _min_version_tag(sorted(versions))
        latest = pick_latest_version(min_ver, _cached_tags(tag_cache, repo, token))
        if latest is None:
            continue
        edits: dict[str, tuple[str, str]] = {}
        count = 0
        for rel in rels:
            orig, cur = _read_current_text(root, edits, rel)

            def _rep(m: re.Match[str], _repo: str = repo, _new: str = latest) -> str:
                nonlocal count
                if m.group("repo") == _repo and m.group("ver") != _new:
                    count += 1
                    return f"{m.group('head')}{_repo}.git@{_new}"
                return m.group(0)

            updated = _GIT_SPEC_RE.sub(_rep, cur)
            _merge_edit(edits, rel, orig, updated)
        if not edits:
            continue
        updates.append(
            DepUpdate(
                repo=repo,
                current_version=min_ver,
                new_version=latest,
                edits=edits,
                summary=[f"updated {count} git spec pin(s)"],
                drift=len(versions) > 1,
                versions_found=sorted(versions),
            )
        )
    return updates


def _rewrite_goose_compiler_file(
    text: str,
    old_ver: str,
    new_ver: str,
    sha_map: dict[str, str],
) -> str:
    old_e = re.escape(old_ver)
    out = text

    def _rep_docker_sha(m: re.Match[str]) -> str:
        suffix = m.group("suffix")
        new_sha = sha_map.get(suffix)
        if not new_sha or m.group("ver") != old_ver:
            return m.group(0)
        return f"{m.group(1)}{new_sha}{m.group(5)}"

    out = _DOCKER_SHA256SUM_RE.sub(_rep_docker_sha, out)
    out = re.sub(
        rf"(https://github\.com/aardappel/goose/releases/download/){old_e}(/goose-){old_e}(-)",
        rf"\g<1>{new_ver}\g<2>{new_ver}\g<3>",
        out,
    )
    out = re.sub(
        rf"(https://github\.com/aardappel/goose/releases/download/){old_e}(/\$\{{PKG\}}\.tar\.gz)",
        rf"\g<1>{new_ver}\g<2>",
        out,
    )
    out = re.sub(rf'(PKG="goose-){old_e}(-macos-)', rf"\g<1>{new_ver}\g<2>", out)
    out = re.sub(rf'("goose-){old_e}(-windows-x64\.zip")', rf"\g<1>{new_ver}\g<2>", out)
    out = re.sub(rf'("goose-){old_e}(")', rf"\g<1>{new_ver}\g<2>", out)
    out = re.sub(rf"(/opt/goose-){old_e}(-)", rf"\g<1>{new_ver}\g<2>", out)
    out = re.sub(rf'((?<![A-Za-z0-9_])VERSION="){old_e}(")', rf"\g<1>{new_ver}\g<2>", out)
    out = re.sub(rf'((?<![A-Za-z0-9_])\$version\s*=\s*"){old_e}(")', rf"\g<1>{new_ver}\g<2>", out)
    out = re.sub(rf"(key:\s*goose-){old_e}(-)", rf"\g<1>{new_ver}\g<2>", out)
    out = re.sub(rf"(Setup Goose compiler \(){old_e}(\))", rf"\g<1>{new_ver}\g<2>", out)
    out = re.sub(rf"(Install official Goose compiler \(){old_e}(\))", rf"\g<1>{new_ver}\g<2>", out)
    out = re.sub(rf"(Cache Goose ){old_e}( binary)", rf"\g<1>{new_ver}\g<2>", out)
    out = re.sub(rf"(Download and verify Goose ){old_e}(\b)", rf"\g<1>{new_ver}\g<2>", out)
    out = re.sub(rf"(aardappel/goose ){old_e}(\b)", rf"\g<1>{new_ver}\g<2>", out)

    def _rep_sha(m: re.Match[str]) -> str:
        suffix = m.group("suffix")
        new_sha = sha_map.get(suffix)
        if not new_sha:
            return m.group(0)
        return m.group(0)[: m.start("sha") - m.start(0)] + new_sha + m.group("end")

    out = _SETUP_UNIX_ASSET_RE.sub(_rep_sha, out)
    out = _SETUP_WIN_ASSET_RE.sub(_rep_sha, out)
    return out


def _rewrite_goose_lit_file(text: str, old_ver: str, new_ver: str) -> str:
    old_e = re.escape(old_ver)
    out = re.sub(
        rf"(https://github\.com/Lemon4ksan/goose-lit/releases/download/){old_e}(/goose-lit-){old_e}(-)",
        rf"\g<1>{new_ver}\g<2>{new_ver}\g<3>",
        text,
    )
    out = _LIT_CLONE_RE.sub(
        lambda m: (
            f"{m.group('head')}{new_ver}{m.group('tail')}"
            if m.group("ver") == old_ver
            else m.group(0)
        ),
        out,
    )
    out = re.sub(rf"(Install goose-lit ){old_e}(\b)", rf"\g<1>{new_ver}\g<2>", out)
    out = re.sub(rf"(Install binutils and goose-lit ){old_e}(\b)", rf"\g<1>{new_ver}\g<2>", out)
    return out


def _plan_release_updates(
    root: Path,
    cfg: DepsConfig,
    token: str | None,
    only_key: str,
    warnings: list[str],
) -> tuple[list[DepUpdate], dict[str, str | None]]:
    docker_cfg = cfg.docker_config or {}
    docker_file = docker_cfg.get("file") if isinstance(docker_cfg.get("file"), str) else None
    docker_rels = docker_cfg.get("releases") if isinstance(docker_cfg.get("releases"), dict) else {}
    ignored = {_norm_repo(r) for r in cfg.ignore}
    specs = [
        ("aardappel/goose", cfg.goose_release_files, _GOOSE_ASSET_URL_RE),
        ("Lemon4ksan/goose-lit", cfg.lit_release_files, _LIT_ASSET_URL_RE),
    ]
    updates: list[DepUpdate] = []
    release_targets: dict[str, str | None] = {}
    for repo, patterns, url_re in specs:
        repo_key = _norm_repo(repo)
        if repo_key in ignored:
            continue
        if only_key and repo_key != only_key:
            continue

        versions: set[str] = set()
        files = _expand_file_patterns(root, patterns)
        file_texts: dict[str, str] = {}
        suffixes_needed: set[str] = set()
        url_suffixes: set[str] = set()
        for path in files:
            rel = path.resolve().relative_to(root.resolve()).as_posix()
            txt = path.read_text(encoding="utf-8", errors="replace")
            file_texts[rel] = txt
            for m in url_re.finditer(txt):
                versions.add(m.group("ver"))
                if "$" not in m.group("suffix"):
                    url_suffixes.add(m.group("suffix"))
            if repo == "aardappel/goose":
                for m in _BARE_VERSION_RE.finditer(txt):
                    versions.add(m.group(1))
                for m in _GOOSE_PKG_VAR_RE.finditer(txt):
                    versions.add(m.group("ver"))
                    url_suffixes.add(f"{m.group('suffix')}.tar.gz")
                for m in _GOOSE_VAR_URL_RE.finditer(txt):
                    versions.add(m.group("ver"))
                for m in _DOCKER_SHA256SUM_RE.finditer(txt):
                    suffixes_needed.add(m.group("suffix"))
                for m in _SETUP_UNIX_ASSET_RE.finditer(txt):
                    suffixes_needed.add(m.group("suffix"))
                for m in _SETUP_WIN_ASSET_RE.finditer(txt):
                    suffixes_needed.add(m.group("suffix"))
            if repo == "Lemon4ksan/goose-lit":
                for m in _LIT_CLONE_RE.finditer(txt):
                    versions.add(m.group("ver"))

        rel_meta = docker_rels.get(repo) if isinstance(docker_rels.get(repo), dict) else None
        if docker_file and rel_meta and (root / docker_file).is_file():
            df_text = (root / docker_file).read_text(encoding="utf-8")
            ver_arg = rel_meta.get("version_arg")
            if isinstance(ver_arg, str):
                cur_arg = _extract_arg_value(df_text, ver_arg)
                if cur_arg:
                    versions.add(cur_arg)

        if not versions:
            continue
        min_ver = _min_version_tag(sorted(versions))
        releases = list_releases(repo, token=token)
        latest = pick_latest_version(min_ver, list(releases.keys()))
        if latest is None:
            release_targets[repo_key] = None
            continue

        published_assets = releases.get(latest, set())
        asset_prefix = "goose" if repo == "aardappel/goose" else "goose-lit"
        required_assets = {f"{asset_prefix}-{latest}-{s}" for s in (suffixes_needed | url_suffixes)}
        if docker_file and rel_meta and isinstance(rel_meta.get("asset"), str):
            required_assets.add(rel_meta["asset"].format(ver=latest))
        missing = sorted(name for name in required_assets if name not in published_assets)
        if missing:
            warnings.append(
                f"Skipping {repo} {latest}: missing release asset(s) " + ", ".join(missing)
            )
            release_targets[repo_key] = None
            continue

        sha_map: dict[str, str] = {}
        missing_asset = False
        if repo == "aardappel/goose" and suffixes_needed:
            for suffix in sorted(suffixes_needed):
                asset_url = f"https://github.com/aardappel/goose/releases/download/{latest}/goose-{latest}-{suffix}"
                try:
                    sha_map[suffix] = compute_asset_sha256(asset_url, token=token)
                except urllib.error.HTTPError as exc:
                    if exc.code == 404:
                        warnings.append(
                            f"Skipping {repo} {latest}: missing release asset {asset_url} (HTTP 404)"
                        )
                        missing_asset = True
                        break
                    raise
        if missing_asset:
            release_targets[repo_key] = None
            continue

        docker_sha256: str | None = None
        if docker_file and rel_meta and (root / docker_file).is_file():
            sha_arg = rel_meta.get("sha256_arg")
            asset_tpl = rel_meta.get("asset")
            if isinstance(sha_arg, str) and isinstance(asset_tpl, str):
                asset_name = asset_tpl.format(ver=latest)
                asset_url = f"https://github.com/{repo}/releases/download/{latest}/{asset_name}"
                try:
                    docker_sha256 = compute_asset_sha256(asset_url, token=token)
                except urllib.error.HTTPError as exc:
                    if exc.code == 404:
                        warnings.append(
                            f"Skipping {repo} {latest}: missing release asset {asset_url} (HTTP 404)"
                        )
                        release_targets[repo_key] = None
                        continue
                    raise

        release_targets[repo_key] = latest
        edits: dict[str, tuple[str, str]] = {}
        summary: list[str] = []
        for rel, orig in file_texts.items():
            cur = orig
            for old_v in sorted(versions):
                if old_v == latest:
                    continue
                if repo == "aardappel/goose":
                    cur = _rewrite_goose_compiler_file(cur, old_v, latest, sha_map)
                else:
                    cur = _rewrite_goose_lit_file(cur, old_v, latest)
            _merge_edit(edits, rel, orig, cur)
        if edits:
            summary.append(f"updated {len(edits)} release file(s)")
        if sha_map:
            summary.append(f"recomputed {len(sha_map)} SHA256 checksum(s)")

        if docker_file and rel_meta and (root / docker_file).is_file():
            orig, cur = _read_current_text(root, edits, docker_file)
            updated_df = cur
            changed = False
            ver_arg = rel_meta.get("version_arg")
            sha_arg = rel_meta.get("sha256_arg")
            if isinstance(ver_arg, str):
                updated_df, ch = _replace_arg_value(updated_df, ver_arg, latest)
                changed = changed or ch
            if isinstance(sha_arg, str) and docker_sha256:
                updated_df, ch = _replace_arg_value(updated_df, sha_arg, docker_sha256)
                changed = changed or ch
            if changed:
                _merge_edit(edits, docker_file, orig, updated_df)
                summary.append(f"updated {docker_file} ({ver_arg}/{sha_arg})")

        if not edits:
            continue
        updates.append(
            DepUpdate(
                repo=repo,
                current_version=min_ver,
                new_version=latest,
                edits=edits,
                summary=summary,
                drift=len(versions) > 1,
                versions_found=sorted(versions),
            )
        )
    return updates, release_targets


def _merge_dep_updates(items: list[DepUpdate]) -> list[DepUpdate]:
    merged: dict[str, DepUpdate] = {}
    for upd in items:
        key = _norm_repo(upd.repo)
        if key not in merged:
            merged[key] = upd
            continue
        existing = merged[key]
        for rel, (orig, updated) in upd.edits.items():
            if rel in existing.edits:
                first_orig, _ = existing.edits[rel]
                existing.edits[rel] = (first_orig, updated)
            else:
                existing.edits[rel] = (orig, updated)
        for line in upd.summary:
            if line not in existing.summary:
                existing.summary.append(line)
        all_vers = sorted(set(existing.versions_found) | set(upd.versions_found))
        existing.versions_found = all_vers
        existing.drift = len(all_vers) > 1
        existing.current_version = _min_version_tag(all_vers)
    return list(merged.values())


def plan_updates(
    root: Path,
    config: DepsConfig,
    token: str | None = None,
    only: str | None = None,
    skip_workflows: bool = False,
) -> UpdatePlan:
    """Compute planned updates across Goose imports, git specs, releases, and Dockerfile ARGs."""
    only_key = _norm_repo(only)
    tag_cache: dict[str, list[str]] = {}
    warnings: list[str] = []

    rel_updates, release_targets = _plan_release_updates(root, config, token, only_key, warnings)
    pkg_updates = _plan_package_updates(root, config, token, only_key, tag_cache, release_targets)
    spec_updates = _plan_git_spec_updates(root, config, token, only_key, tag_cache)
    merged = _merge_dep_updates(pkg_updates + spec_updates + rel_updates)

    final_updates: list[DepUpdate] = []
    for upd in merged:
        if skip_workflows:
            before = len(upd.edits)
            upd.edits = _filter_skip_workflows(upd.repo, upd.edits, warnings)
            if not upd.edits:
                continue
            if len(upd.edits) != before:
                upd.summary = [
                    re.sub(
                        r"updated \d+ release file\(s\)",
                        f"updated {len(upd.edits)} release file(s)",
                        line,
                    )
                    for line in upd.summary
                ]
        final_updates.append(upd)
    return UpdatePlan(updates=final_updates, warnings=warnings)


def _patch_against_current(existing: str, orig: str, updated: str) -> str:
    """Apply line-level changes from `orig -> updated` onto `existing` when safe."""
    if existing == orig:
        return updated
    old_lines = orig.splitlines(keepends=True)
    new_lines = updated.splitlines(keepends=True)
    patched = existing
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(
        a=old_lines, b=new_lines, autojunk=False
    ).get_opcodes():
        if tag == "equal":
            continue
        old_chunk = "".join(old_lines[i1:i2])
        new_chunk = "".join(new_lines[j1:j2])
        if old_chunk and patched.count(old_chunk) == 1:
            patched = patched.replace(old_chunk, new_chunk, 1)
        elif old_chunk and old_chunk in patched:
            # Handle repeated identical hunk lines only when unchanged since orig.
            raise RuntimeError(
                f"Conflicting overlapping edit while patching chunk: {old_chunk.strip()!r}"
            )
    return patched


def apply_update(root: Path, dep_update: DepUpdate) -> list[Path]:
    """Write all planned file replacements for one `DepUpdate` and return relative paths."""
    changed: list[Path] = []
    for rel, (orig, updated) in sorted(dep_update.edits.items()):
        target = root / rel
        if not target.is_file():
            continue
        existing = target.read_text(encoding="utf-8")
        if existing == updated:
            continue
        next_text = _patch_against_current(existing, orig, updated)
        if next_text == existing:
            continue
        target.write_text(next_text, encoding="utf-8")
        changed.append(Path(rel))
    return changed


def render_pr_body(dep_update: DepUpdate) -> str:
    """Format a PR body compatible with `pr-template.yml` checks."""
    files_list = "\n".join(f"- `{rel}`" for rel in sorted(dep_update.edits.keys())[:25])
    extra = len(dep_update.edits) - 25
    if extra > 0:
        files_list += f"\n- ... and {extra} more file(s)"
    summary_lines = "\n".join(f"- {line}" for line in dep_update.summary)
    drift_note = ""
    if dep_update.drift:
        drift_note = (
            f"\nNormalized drifted pins: {', '.join(dep_update.versions_found)} "
            f"-> `{dep_update.new_version}`.\n"
        )
    return (
        "model-id: goose-dev-deps-update\n"
        "effort: automated\n"
        "prompt: scheduled goose-dev deps-update\n\n"
        "## Description\n\n"
        f"Bumps `{dep_update.repo}` from `{dep_update.current_version}` "
        f"to `{dep_update.new_version}`.\n"
        f"{drift_note}\n"
        f"{summary_lines}\n\n"
        f"Updated files ({len(dep_update.edits)}):\n{files_list}\n\n"
        "## Type of change\n\n"
        "- [x] Build / CI / dependency update\n\n"
        "## Checklist\n\n"
        "- [x] All occurrences updated atomically in one PR\n"
        "- [ ] CI checks green after review\n\n"
        "## How has this been tested?\n\n"
        "Generated by `goose-dev deps-update`. Run repository CI checks on this PR.\n"
    )


def _split_csv(raw: str) -> list[str]:
    return [item.strip() for item in raw.split(",") if item.strip()]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="goose-dev deps-update",
        description="Check and update pinned Goose imports, specs, release URLs, and Dockerfile ARGs.",
    )
    parser.add_argument("--root", default=".", help="Repository root directory (default: .)")
    parser.add_argument(
        "--repo",
        default=os.environ.get("GITHUB_REPOSITORY", ""),
        help="Current repository owner/name to skip self-imports",
    )
    parser.add_argument("--ignore", default="", help="Comma-separated owner/repo list to ignore")
    parser.add_argument(
        "--import-file",
        action="append",
        default=[],
        help="Extra file path or glob to scan for pinned Goose imports",
    )
    parser.add_argument(
        "--goose-release-file",
        action="append",
        default=[],
        help="File path or glob containing aardappel/goose release URLs or checksums",
    )
    parser.add_argument(
        "--lit-release-file",
        action="append",
        default=[],
        help="File path or glob containing Lemon4ksan/goose-lit release URLs or git clone pins",
    )
    parser.add_argument(
        "--goose-dev-file",
        action="append",
        default=[],
        help="File path or glob containing git+https://github.com/<owner>/<repo>.git@<tag> specs",
    )
    parser.add_argument(
        "--docker-config",
        default="",
        help="JSON string or path to JSON file mapping Dockerfile ARG pins",
    )
    parser.add_argument(
        "--skip-workflows",
        action="store_true",
        help="Skip edits under .github/workflows/ (safe fallback when using GITHUB_TOKEN)",
    )
    parser.add_argument("--only", default="", help="Limit scan/apply to a single owner/repo")
    parser.add_argument("--dry-run", action="store_true", help="Print plan without editing files")
    parser.add_argument("--apply", action="store_true", help="Write planned edits to disk")
    parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="Output format (default: text)",
    )
    parser.add_argument(
        "--token-env",
        default="DEPS_UPDATE_TOKEN",
        help="Environment variable holding GitHub token (falls back to GITHUB_TOKEN)",
    )
    parser.add_argument("--pr-body-out", default="", help="Write rendered PR body for --only")
    return parser


def _load_docker_config(raw: str) -> dict[str, Any] | None:
    s = raw.strip()
    if not s:
        return None
    if s.startswith("{"):
        data = json.loads(s)
    else:
        data = json.loads(Path(s).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("--docker-config must decode to a JSON object")
    return data


def _plan_to_json(plan: UpdatePlan) -> dict[str, Any]:
    return {
        "updates": [
            {
                "repo": u.repo,
                "current_version": u.current_version,
                "new_version": u.new_version,
                "drift": u.drift,
                "versions_found": u.versions_found,
                "files": sorted(u.edits.keys()),
                "file_count": len(u.edits),
                "summary": u.summary,
            }
            for u in plan.updates
        ],
        "warnings": plan.warnings,
    }


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    root = Path(args.root).resolve()
    token = os.environ.get(args.token_env) or os.environ.get("GITHUB_TOKEN") or None
    cfg = DepsConfig(
        root=root,
        repo=args.repo or None,
        ignore=tuple(_split_csv(args.ignore)),
        import_files=[p for item in args.import_file for p in _split_csv(item)],
        goose_release_files=[p for item in args.goose_release_file for p in _split_csv(item)],
        lit_release_files=[p for item in args.lit_release_file for p in _split_csv(item)],
        goose_dev_files=[p for item in args.goose_dev_file for p in _split_csv(item)],
        docker_config=_load_docker_config(args.docker_config),
    )

    try:
        plan = plan_updates(
            root,
            cfg,
            token=token,
            only=args.only or None,
            skip_workflows=bool(args.skip_workflows),
        )
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.apply and not args.dry_run:
        for upd in plan.updates:
            apply_update(root, upd)
        if args.pr_body_out and plan.updates:
            Path(args.pr_body_out).write_text(render_pr_body(plan.updates[0]), encoding="utf-8")

    if args.format == "json":
        print(json.dumps(_plan_to_json(plan), indent=2))
    else:
        for warn in plan.warnings:
            print(f"WARNING: {warn}")
        if not plan.updates:
            print("All tracked Goose dependencies are up to date.")
        for upd in plan.updates:
            drift = f" (drift: {', '.join(upd.versions_found)})" if upd.drift else ""
            print(
                f"{upd.repo}: {upd.current_version} -> {upd.new_version}{drift} "
                f"[{len(upd.edits)} file(s)]"
            )
            for line in upd.summary:
                print(f"  - {line}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
