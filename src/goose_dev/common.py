# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Lemon4ksan

"""Shared repository discovery, configuration loading, and Goose toolchain helpers."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tomllib
from collections.abc import MutableMapping
from pathlib import Path
from typing import Any


def find_repo_root(explicit: Path | str | None = None) -> Path:
    """Resolve a repository root from an explicit path or by walking upward to `.git`."""
    if explicit is not None and str(explicit).strip():
        return Path(explicit).expanduser().resolve()
    cwd = Path.cwd().resolve()
    for cand in (cwd, *cwd.parents):
        if (cand / ".git").exists():
            return cand
    return cwd


def load_tool_config(repo_root: Path) -> dict[str, Any]:
    """Load `[tool.goose-dev]` from `pyproject.toml`, returning `{}` if absent or unreadable."""
    pyproject = repo_root / "pyproject.toml"
    if not pyproject.is_file():
        return {}
    try:
        with pyproject.open("rb") as fp:
            data = tomllib.load(fp)
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    tool = data.get("tool")
    if not isinstance(tool, dict):
        return {}
    cfg = tool.get("goose-dev")
    return cfg if isinstance(cfg, dict) else {}


def detect_copyright_holder(repo_root: Path, explicit: str | None = None) -> str:
    """Detect the canonical copyright holder from CLI flag, pyproject.toml, or NOTICE."""
    if explicit and explicit.strip():
        return explicit.strip()
    cfg = load_tool_config(repo_root)
    cfg_holder = cfg.get("holder")
    if isinstance(cfg_holder, str) and cfg_holder.strip():
        return cfg_holder.strip()
    notice = repo_root / "NOTICE"
    if notice.is_file():
        try:
            text = notice.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        m = re.search(r"Copyright\s+(?:\(c\)\s*)?\d{4}(?:-\d{4})?\s+(.+?)\s*$", text, re.MULTILINE)
        if m:
            holder = m.group(1).strip().rstrip(".")
            if holder:
                return holder
        if "Anser" in text:
            return "The Anser Contributors"
    return "Lemon4ksan"


def parse_litconfig(repo_root: Path) -> dict[str, str]:
    """Read flat `key = value` pairs from `.litconfig` if present."""
    cfg_path = repo_root / ".litconfig"
    if not cfg_path.is_file():
        return {}
    result: dict[str, str] = {}
    try:
        lines = cfg_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {}
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith(("#", ";", "//")):
            continue
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        key = k.strip()
        val = v.strip()
        for comment_mark in ("#", ";", "//"):
            idx = val.find(comment_mark)
            if idx >= 0:
                val = val[:idx].strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        if key:
            result[key] = val
    return result


def parse_litconfig_list(raw: str) -> list[str]:
    """Parse a comma-separated or `[a, b]` `.litconfig` list value."""
    s = raw.strip()
    if s.startswith("[") and s.endswith("]"):
        s = s[1:-1].strip()
    out: list[str] = []
    for item in s.split(","):
        tok = item.strip().strip('"').strip("'").replace("\\", "/")
        while tok.startswith("./"):
            tok = tok[2:]
        if tok:
            out.append(tok)
    return out


def using_clutch(env: MutableMapping[str, str] | None = None) -> bool:
    """Return True when clutch C-backend compilation should be used."""
    active = os.environ if env is None else env
    if active.get("GOOSE_NO_CLUTCH") == "1":
        return False
    explicit = active.get("GOOSE_CC", "").strip().lower()
    if explicit and explicit not in {"gcc", "gcc.exe"}:
        return "clutch" in explicit
    return shutil.which("clutch") is not None


def configure_goose_cc(root: Path, env: MutableMapping[str, str]) -> str:
    """Configure default GOOSE_CC to clutch when available, else Windows fallback."""
    cur = env.get("GOOSE_CC", "").strip()
    if cur and cur.lower() not in {"gcc", "gcc.exe"}:
        return cur
    if env.get("GOOSE_NO_CLUTCH") != "1":
        clutch_bin = shutil.which("clutch")
        if clutch_bin:
            env["GOOSE_CC"] = clutch_bin
            return clutch_bin
    if cur:
        return cur
    if sys.platform == "win32":
        cc_win = root / "tools" / "cc_windows.cmd"
        fallback = cc_win if cc_win.exists() else (root / "tools" / "gcc_noavx.cmd")
        if fallback.exists():
            env["GOOSE_CC"] = str(fallback)
            return env["GOOSE_CC"]
    return ""


def find_goose_binary() -> str:
    """Locate the `goose` compiler executable from PATH or `~/.goose/*`."""
    found = shutil.which("goose")
    if found:
        return found
    home = Path.home()
    pattern = ".goose/*/goose.exe" if sys.platform == "win32" else ".goose/*/goose"
    candidates = sorted(home.glob(pattern))
    if candidates:
        return str(candidates[0])
    return "goose"


def find_or_build_goose_lit(root: Path, *, allow_build: bool = True) -> Path | None:
    """Locate `goose-lit` from PATH, Windows registry PATH, local bin/, or sibling repo."""
    cmd = shutil.which("goose-lit")
    if cmd:
        return Path(cmd)

    if sys.platform == "win32":
        try:
            import winreg

            for hive, subkey in [
                (winreg.HKEY_CURRENT_USER, r"Environment"),
                (
                    winreg.HKEY_LOCAL_MACHINE,
                    r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment",
                ),
            ]:
                try:
                    with winreg.OpenKey(hive, subkey) as key:
                        val, _ = winreg.QueryValueEx(key, "PATH")
                        for p in val.split(";"):
                            candidate = Path(p.strip()) / "goose-lit.exe"
                            if candidate.is_file():
                                return candidate
                except OSError:
                    pass
        except ImportError:
            pass

    exe_name = "goose-lit.exe" if sys.platform == "win32" else "goose-lit"
    for cand in (root / "bin" / exe_name, root.parent / "goose-lit" / "bin" / exe_name):
        if cand.is_file():
            return cand

    if allow_build:
        lit_src = root.parent / "goose-lit" / "bin.goose"
        if lit_src.is_file():
            out_bin = root.parent / "goose-lit" / "bin" / exe_name
            out_bin.parent.mkdir(parents=True, exist_ok=True)
            print(f"Building native goose-lit runner at {out_bin}...")
            res = subprocess.run(
                [
                    find_goose_binary(),
                    "build",
                    "--cc",
                    "gcc",
                    "-O2",
                    "-o",
                    str(out_bin),
                    str(lit_src),
                ],
                check=False,
            )
            if res.returncode == 0 and out_bin.is_file():
                return out_bin
    return None
