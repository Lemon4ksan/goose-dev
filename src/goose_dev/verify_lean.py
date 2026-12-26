# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Lemon4ksan

"""Generate or verify hiss-translated Lean 4 models from declarative target manifests."""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import urllib.request
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from goose_dev.common import find_repo_root, load_tool_config

DEFAULT_HISS_REPO = "Lemon4ksan/hiss"
DEFAULT_HISS_VERSION = "v0.5.0"

DEFAULT_RELEASE_ASSETS: dict[tuple[str, str], tuple[str, str]] = {
    ("Linux", "x86_64"): (
        f"hiss-{DEFAULT_HISS_VERSION}-linux-x64.tar.gz",
        "74e7e2c4f72bfd80a9e8205104560acd21d40cc9afd731d85e751d79df78c43e",
    ),
    ("Darwin", "arm64"): (
        f"hiss-{DEFAULT_HISS_VERSION}-macos-arm64.tar.gz",
        "0b2c8e848cb780312efa1d26e46f3a22d7c8976b2e18d5f4429c12a46d6ab1b1",
    ),
    ("Windows", "AMD64"): (
        f"hiss-{DEFAULT_HISS_VERSION}-windows-x64.zip",
        "aab03c76f2d2b13aa6adf1356edb60c2de78babd480fb5eea032146e4fbaa46a",
    ),
}


@dataclass(frozen=True)
class LeanTarget:
    src: str
    namespace: str
    out: str
    args: tuple[str, ...] = ()


@dataclass(frozen=True)
class LeanManifest:
    gen_dir: Path
    hiss_repo: str
    hiss_version: str
    release_assets: dict[tuple[str, str], tuple[str, str]]
    targets: tuple[LeanTarget, ...]
    lake_package_dir: Path
    lake_target: str


def _parse_targets_list(raw_targets: Any) -> list[LeanTarget]:
    if not isinstance(raw_targets, list):
        raise ValueError("Lean manifest 'targets' must be a list of tables/objects.")
    parsed: list[LeanTarget] = []
    for item in raw_targets:
        if not isinstance(item, dict):
            raise ValueError("Each Lean target entry must be a table/object.")
        src = str(item.get("src", "")).strip()
        ns = str(item.get("namespace", "")).strip()
        out = str(item.get("out", "")).strip()
        if not src or not ns or not out:
            raise ValueError(f"Lean target missing required src/namespace/out fields: {item}")
        raw_args = item.get("args", [])
        if not isinstance(raw_args, list):
            raise ValueError(f"Lean target 'args' must be a list: {item}")
        args = tuple(str(a) for a in raw_args)
        parsed.append(LeanTarget(src=src, namespace=ns, out=out, args=args))
    return parsed


def _parse_release_assets(raw_assets: Any) -> dict[tuple[str, str], tuple[str, str]]:
    if not isinstance(raw_assets, dict):
        return dict(DEFAULT_RELEASE_ASSETS)
    out: dict[tuple[str, str], tuple[str, str]] = {}
    for key, val in raw_assets.items():
        if not isinstance(key, str) or "/" not in key or not isinstance(val, dict):
            continue
        sys_name, arch = key.split("/", 1)
        asset = str(val.get("asset", "")).strip()
        sha = str(val.get("sha256", "")).strip()
        if asset and sha:
            out[(sys_name, arch)] = (asset, sha)
    return out if out else dict(DEFAULT_RELEASE_ASSETS)


def _discover_default_gen_dir(repo_root: Path) -> Path:
    lean_dir = repo_root / "lean"
    if lean_dir.is_dir():
        for cand in sorted(lean_dir.glob("*/Gen")):
            if cand.is_dir():
                return cand
    return lean_dir / "Gen"


def load_lean_manifest(repo_root: Path, explicit_config: Path | str | None = None) -> LeanManifest:
    """Load Lean target definitions from `--config`, `lean/targets.{toml,json}`, or `pyproject.toml`."""
    data: dict[str, Any] = {}
    if explicit_config:
        cfg_path = Path(explicit_config)
        if not cfg_path.is_absolute():
            cfg_path = (repo_root / cfg_path).resolve()
        if not cfg_path.is_file():
            raise FileNotFoundError(f"Lean manifest not found: {cfg_path}")
        if cfg_path.suffix.lower() == ".json":
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
        else:
            with cfg_path.open("rb") as fp:
                data = tomllib.load(fp)
    else:
        for rel in ("lean/targets.toml", "lean/targets.json"):
            cand = repo_root / rel
            if cand.is_file():
                if cand.suffix == ".json":
                    data = json.loads(cand.read_text(encoding="utf-8"))
                else:
                    with cand.open("rb") as fp:
                        data = tomllib.load(fp)
                break
        if not data:
            tool_cfg = load_tool_config(repo_root)
            lean_cfg = tool_cfg.get("lean")
            if isinstance(lean_cfg, dict):
                data = lean_cfg

    if not data or "targets" not in data:
        raise FileNotFoundError(
            "No Lean targets manifest found. Create `lean/targets.toml`, `lean/targets.json`, "
            "or `[tool.goose-dev.lean]` in `pyproject.toml`."
        )

    raw_gen = str(data.get("gen_dir", "")).strip()
    gen_dir = (repo_root / raw_gen).resolve() if raw_gen else _discover_default_gen_dir(repo_root)
    hiss_repo = str(data.get("hiss_repo", DEFAULT_HISS_REPO)).strip() or DEFAULT_HISS_REPO
    hiss_version = (
        str(data.get("hiss_version", DEFAULT_HISS_VERSION)).strip() or DEFAULT_HISS_VERSION
    )
    assets = _parse_release_assets(data.get("release_assets"))
    targets = tuple(_parse_targets_list(data.get("targets")))
    lake_dir_raw = str(data.get("lake_dir", "lean")).strip() or "lean"
    lake_target = str(data.get("lake_target", "")).strip()

    return LeanManifest(
        gen_dir=gen_dir,
        hiss_repo=hiss_repo,
        hiss_version=hiss_version,
        release_assets=assets,
        targets=targets,
        lake_package_dir=(repo_root / lake_dir_raw).resolve(),
        lake_target=lake_target,
    )


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _exe_name() -> str:
    return "hiss.exe" if os.name == "nt" else "hiss"


def _download_hiss(cache_dir: Path, manifest: LeanManifest) -> Path:
    system = platform.system()
    machine = platform.machine()
    key = (system, machine)
    if key == ("Linux", "amd64"):
        key = ("Linux", "x86_64")
    elif key == ("Windows", "x86_64"):
        key = ("Windows", "AMD64")
    if key not in manifest.release_assets:
        raise RuntimeError(
            f"No prebuilt hiss release asset for {system}/{machine}; set HISS_BIN instead."
        )
    asset_name, expected_sha = manifest.release_assets[key]
    version_dir = cache_dir / manifest.hiss_version
    exe_path = version_dir / _exe_name()
    stamp_path = version_dir / ".sha256"
    if (
        exe_path.is_file()
        and stamp_path.is_file()
        and stamp_path.read_text(encoding="utf-8").strip() == expected_sha
    ):
        return exe_path

    url = (
        f"https://github.com/{manifest.hiss_repo}/releases/download/"
        f"{manifest.hiss_version}/{asset_name}"
    )
    version_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        archive_path = Path(tmp) / asset_name
        print(f"Downloading {url}...")
        urllib.request.urlretrieve(url, archive_path)
        actual_sha = _sha256_file(archive_path)
        if actual_sha != expected_sha:
            raise RuntimeError(
                f"SHA-256 mismatch for {asset_name}: expected {expected_sha}, got {actual_sha}"
            )
        exe = _exe_name()
        extracted: Path | None = None
        if asset_name.endswith(".zip"):
            with zipfile.ZipFile(archive_path) as zf:
                for info in zf.infolist():
                    if Path(info.filename).name == exe and not info.is_dir():
                        with zf.open(info) as src, exe_path.open("wb") as dst:
                            shutil.copyfileobj(src, dst)
                        extracted = exe_path
                        break
        else:
            with tarfile.open(archive_path, "r:gz") as tf:
                for member in tf.getmembers():
                    if member.isfile() and Path(member.name).name == exe:
                        src = tf.extractfile(member)
                        if src is None:
                            continue
                        with src, exe_path.open("wb") as dst:
                            shutil.copyfileobj(src, dst)
                        extracted = exe_path
                        break
        if extracted is None:
            raise RuntimeError(f"Could not find {exe} inside {asset_name}")
    if os.name != "nt":
        exe_path.chmod(exe_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    stamp_path.write_text(expected_sha + "\n", encoding="utf-8")
    return exe_path


def _hiss_version_matches(exe: Path, hiss_version: str) -> bool:
    expected = hiss_version.lstrip("v")
    try:
        res = subprocess.run(
            [str(exe), "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if res.returncode != 0:
        return False
    combined = f"{res.stdout}\n{res.stderr}"
    return bool(re.search(rf"(?:^|\s)v?{re.escape(expected)}(?:\s|$)", combined))


def find_hiss_bin(repo_root: Path, explicit: str | None, manifest: LeanManifest) -> Path:
    """Resolve `hiss` from `--hiss-bin`, `HISS_BIN`, `bin/`, PATH, or pinned release cache."""
    if explicit:
        p = Path(explicit)
        if not p.is_file():
            raise FileNotFoundError(f"--hiss-bin points to missing file: {p}")
        return p

    env_bin = os.environ.get("HISS_BIN")
    if env_bin:
        p = Path(env_bin)
        if not p.is_file():
            raise FileNotFoundError(f"HISS_BIN points to missing file: {p}")
        return p

    local_bin = repo_root / "bin" / _exe_name()
    if local_bin.is_file() and _hiss_version_matches(local_bin, manifest.hiss_version):
        return local_bin

    on_path = shutil.which(_exe_name())
    if on_path:
        path_bin = Path(on_path)
        if _hiss_version_matches(path_bin, manifest.hiss_version):
            return path_bin

    cache_root = Path(os.environ.get("HISS_CACHE_DIR", repo_root / "lean" / ".lake" / "hiss-bin"))
    return _download_hiss(cache_root, manifest)


def run_target(hiss_bin: Path, repo_root: Path, target: LeanTarget, out_path: Path) -> None:
    """Run `hiss lean` for one target and write generated `.lean` output to `out_path`."""
    cmd = [
        str(hiss_bin),
        "lean",
        target.src,
        "--namespace",
        target.namespace,
        "--strict",
        "-o",
        str(out_path.resolve()),
    ]
    if "--follow-imports" in target.args:
        cmd.extend(["--root", "."])
    cmd.extend(target.args)
    res = subprocess.run(
        cmd,
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(
            f"hiss failed for {target.src} (exit {res.returncode}):\n{res.stderr.strip()}"
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="goose-dev verify-lean",
        description="Generate or verify hiss-translated Lean 4 models from declarative targets.",
    )
    parser.add_argument("--repo", type=Path, default=None, help="Repository root directory")
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Path to lean targets manifest (default: lean/targets.toml, lean/targets.json, or pyproject.toml)",
    )
    parser.add_argument(
        "--hiss-bin",
        default=None,
        help="Explicit path to hiss binary (overrides HISS_BIN, bin/, PATH, release download)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Fail if generated Lean files differ from committed files or stale files exist",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="List configured Lean targets and exit",
    )
    parser.add_argument(
        "--target",
        action="append",
        default=[],
        help="Filter by output filename or source path (repeatable)",
    )
    parser.add_argument(
        "--build",
        action="store_true",
        help="Run `lake build` after generating or checking models",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    repo_root = find_repo_root(args.repo)
    try:
        manifest = load_lean_manifest(repo_root, args.config)
    except (FileNotFoundError, ValueError, tomllib.TOMLDecodeError, json.JSONDecodeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    filters = set(args.target)
    selected = [t for t in manifest.targets if not filters or t.out in filters or t.src in filters]
    if filters and not selected:
        print(
            f"Error: no Lean targets matched filter(s): {', '.join(sorted(filters))}",
            file=sys.stderr,
        )
        return 1

    if args.list:
        for t in selected:
            print(f"{t.out}\t{t.namespace}\t{t.src}")
        return 0

    try:
        hiss_bin = find_hiss_bin(repo_root, args.hiss_bin, manifest)
    except (FileNotFoundError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    manifest.gen_dir.mkdir(parents=True, exist_ok=True)
    expected_names = {t.out for t in manifest.targets}

    if args.check:
        mismatches = 0
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            for t in selected:
                expected_path = manifest.gen_dir / t.out
                actual_path = tmp_dir / t.out
                try:
                    run_target(hiss_bin, repo_root, t, actual_path)
                except RuntimeError as exc:
                    print(f"Error: {exc}", file=sys.stderr)
                    return 1
                if not expected_path.is_file():
                    print(f"MISSING GENERATED: {expected_path.relative_to(repo_root)}")
                    mismatches += 1
                    continue
                exp_bytes = expected_path.read_bytes()
                act_bytes = actual_path.read_bytes()
                if exp_bytes != act_bytes:
                    diff = difflib.unified_diff(
                        exp_bytes.decode("utf-8", errors="replace").splitlines(keepends=True),
                        act_bytes.decode("utf-8", errors="replace").splitlines(keepends=True),
                        fromfile=str(expected_path.relative_to(repo_root)),
                        tofile=f"generated/{t.out}",
                    )
                    sys.stdout.writelines(diff)
                    mismatches += 1
            if not filters:
                for existing in sorted(manifest.gen_dir.glob("*.lean")):
                    if existing.name not in expected_names:
                        print(f"STALE GENERATED: {existing.relative_to(repo_root)}")
                        mismatches += 1
        if mismatches:
            return 1
    else:
        for t in selected:
            out_path = manifest.gen_dir / t.out
            try:
                run_target(hiss_bin, repo_root, t, out_path)
            except RuntimeError as exc:
                print(f"Error: {exc}", file=sys.stderr)
                return 1
            print(f"Generated {out_path.relative_to(repo_root)}")

    if args.build:
        lake_cmd = ["lake", "build"]
        if manifest.lake_target:
            lake_cmd.append(manifest.lake_target)
        res = subprocess.run(lake_cmd, cwd=manifest.lake_package_dir, check=False)
        return res.returncode

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
