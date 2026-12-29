# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Lemon4ksan

"""Unit tests for `goose_dev.deps_update`."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from goose_dev import deps_update  # noqa: E402


def _make_fake_fetch(
    *,
    tags: dict[str, list[str]] | None = None,
    releases: dict[str, list[dict]] | None = None,
    refs: dict[tuple[str, str], dict] | None = None,
    objects: dict[str, dict] | None = None,
    assets: dict[str, bytes] | None = None,
):
    tags = tags or {}
    releases = releases or {}
    refs = refs or {}
    objects = objects or {}
    assets = assets or {}

    def fake_json(url: str, token: str | None = None):
        if "/releases?" in url:
            repo = url.split("/repos/")[1].split("/releases?")[0]
            if repo in releases:
                return (releases[repo], {})
            # Default: synthesize published releases from tags + matching assets.
            rel_list = []
            for t in tags.get(repo, []):
                prefix = f"https://github.com/{repo}/releases/download/{t}/"
                names = [u[len(prefix) :] for u in assets if u.startswith(prefix)]
                rel_list.append(
                    {
                        "tag_name": t,
                        "draft": False,
                        "prerelease": False,
                        "assets": [{"name": n} for n in names],
                    }
                )
            return (rel_list, {})
        if "/tags?" in url:
            repo = url.split("/repos/")[1].split("/tags?")[0]
            return ([{"name": t} for t in tags.get(repo, [])], {})
        if "/git/ref/tags/" in url:
            repo = url.split("/repos/")[1].split("/git/ref/tags/")[0]
            tag = url.split("/git/ref/tags/")[1]
            if (repo, tag) not in refs:
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
            return (refs[(repo, tag)], {})
        if url in objects:
            return (objects[url], {})
        raise AssertionError(f"Unexpected JSON URL: {url}")

    def fake_sha(url: str, token: str | None = None) -> str:
        if url not in assets:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        return hashlib.sha256(assets[url]).hexdigest()

    return fake_json, fake_sha


class TestVersionParsing(unittest.TestCase):
    def test_parse_and_pick_latest_semver_and_calver(self) -> None:
        self.assertEqual(deps_update.parse_version("v0.7.0"), ("semver", (0, 7, 0)))
        self.assertEqual(deps_update.parse_version("1.2.3"), ("semver", (1, 2, 3)))
        self.assertEqual(deps_update.parse_version("v2026.5"), ("calver", (2026, 5, 0)))
        self.assertEqual(deps_update.parse_version("v2026.10.2"), ("calver", (2026, 10, 2)))
        self.assertIsNone(deps_update.parse_version("v1.0.0-rc.1"))
        self.assertIsNone(deps_update.parse_version("v0.1.0-alpha"))
        self.assertIsNone(deps_update.parse_version("nightly"))

        # Semver pin ignores prereleases and calver tags.
        self.assertEqual(
            deps_update.pick_latest_version(
                "v0.7.0", ["v0.6.0", "v0.7.0", "v0.8.0", "v0.9.0-rc.1", "v2026.9"]
            ),
            "v0.8.0",
        )
        # Already latest returns None.
        self.assertIsNone(deps_update.pick_latest_version("v0.8.0", ["v0.7.0", "v0.8.0"]))
        # Calver pin ignores semver tags.
        self.assertEqual(
            deps_update.pick_latest_version(
                "v2026.5", ["v2026.4", "v2026.5", "v2026.7", "v2026.10", "v3000.1.0"]
            ),
            "v2026.10",
        )
        # Refuse calver -> semver mismatch.
        self.assertIsNone(deps_update.pick_latest_version("v2026.5", ["v9999.0.0"]))


class TestImportScanning(unittest.TestCase):
    def test_scan_goose_imports_skips_comments_and_self(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "wing_base.goose").write_text(
                "// Example:\n"
                '// import wing_base from "github.com/Lemon4ksan/goose-wing@v0.8.0";\n'
                "/*\n"
                'import bogus from "Lemon4ksan/goose-url@v0.0.1";\n'
                "*/\n"
                'import core from "Lemon4ksan/goose-core@v0.1.0";\n'
                'import self_mod from "github.com/Lemon4ksan/goose-wing@v0.8.0";\n',
                encoding="utf-8",
            )
            (root / "sub").mkdir()
            (root / "sub" / "a.goose").write_text(
                'import lit from "github.com/Lemon4ksan/goose-lit@v0.1.0";\n',
                encoding="utf-8",
            )
            (root / ".github" / "workflows").mkdir(parents=True)
            (root / ".github" / "workflows" / "ci.yml").write_text(
                "steps:\n"
                "  - run: |\n"
                '      # import ignored from "SorinS/goose-crypto@v0.1.0";\n'
                '      import crypto from "SorinS/goose-crypto@v0.9.9";\n',
                encoding="utf-8",
            )
            # Fixture NOT in extra_files must not be scanned.
            (root / "scripts" / "ci").mkdir(parents=True)
            (root / "scripts" / "ci" / "tested-tree_test.sh").write_text(
                'ARG WING_VERSION=v0.7.0\nimport w from "github.com/Lemon4ksan/goose-wing@v0.7.0";\n',
                encoding="utf-8",
            )

            found = deps_update.scan_goose_imports(
                root,
                self_repo="Lemon4ksan/goose-wing",
                extra_files=[".github/workflows/ci.yml"],
            )
            self.assertEqual(
                set(found.keys()),
                {"Lemon4ksan/goose-core", "Lemon4ksan/goose-lit", "SorinS/goose-crypto"},
            )
            self.assertEqual(len(found["Lemon4ksan/goose-core"]), 1)
            self.assertEqual(found["Lemon4ksan/goose-core"][0].version, "v0.1.0")
            self.assertEqual(found["Lemon4ksan/goose-core"][0].prefix, "")
            self.assertEqual(found["Lemon4ksan/goose-lit"][0].prefix, "github.com/")
            self.assertEqual(found["SorinS/goose-crypto"][0].rel_path, ".github/workflows/ci.yml")

    def test_scan_import_files_matches_inline_printf_and_pkg_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bench" / "speedup").mkdir(parents=True)
            df = root / "bench" / "speedup" / "Dockerfile"
            df.write_text(
                "RUN printf 'import crypto from \"SorinS/goose-crypto@v0.9.9\";\\n' > s.goose\n"
                'RUN mkdir -p "$GOOSE_HOME/pkg/github.com/Lemon4ksan/goose-wing/v0.5.0"\n',
                encoding="utf-8",
            )
            found = deps_update.scan_goose_imports(root, extra_files=["bench/*/Dockerfile"])
            self.assertIn("SorinS/goose-crypto", found)
            self.assertEqual(found["SorinS/goose-crypto"][0].version, "v0.9.9")

    def test_drift_normalizes_all_occurrences(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.goose").write_text(
                'import wing from "github.com/Lemon4ksan/goose-wing@v0.5.0";\n', encoding="utf-8"
            )
            (root / "b.goose").write_text(
                'import wing from "github.com/Lemon4ksan/goose-wing@v0.7.0";\n', encoding="utf-8"
            )
            cfg = deps_update.DepsConfig(root=root, repo="Example/app")
            fake_json, fake_sha = _make_fake_fetch(
                tags={"Lemon4ksan/goose-wing": ["v0.5.0", "v0.7.0", "v0.8.0"]}
            )
            with (
                mock.patch.object(deps_update, "_fetch_json", side_effect=fake_json),
                mock.patch.object(deps_update, "compute_asset_sha256", side_effect=fake_sha),
            ):
                plan = deps_update.plan_updates(root, cfg)

            self.assertEqual(len(plan.updates), 1)
            upd = plan.updates[0]
            self.assertTrue(upd.drift)
            self.assertEqual(upd.current_version, "v0.5.0")
            self.assertEqual(upd.new_version, "v0.8.0")
            changed = deps_update.apply_update(root, upd)
            self.assertEqual([p.as_posix() for p in changed], ["a.goose", "b.goose"])
            self.assertIn("goose-wing@v0.8.0", (root / "a.goose").read_text(encoding="utf-8"))
            self.assertIn("goose-wing@v0.8.0", (root / "b.goose").read_text(encoding="utf-8"))


class TestTagPeelingAndRewrites(unittest.TestCase):
    def test_resolve_tag_commit_sha_peels_annotated_tag(self) -> None:
        commit_sha = "1" * 40
        tag_obj_url = "https://api.github.com/repos/Lemon4ksan/goose-wing/git/tags/aaa"
        fake_json, _ = _make_fake_fetch(
            refs={
                ("Lemon4ksan/goose-wing", "v0.8.0"): {
                    "object": {"type": "tag", "sha": "2" * 40, "url": tag_obj_url}
                }
            },
            objects={
                tag_obj_url: {
                    "object": {"type": "commit", "sha": commit_sha, "url": "unused"},
                }
            },
        )
        with mock.patch.object(deps_update, "_fetch_json", side_effect=fake_json):
            got = deps_update.resolve_tag_commit_sha("Lemon4ksan/goose-wing", "v0.8.0")
        self.assertEqual(got, commit_sha)

    def test_update_setup_goose_recomputes_all_four_sha256s(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            act = root / ".github" / "actions" / "setup-goose" / "action.yml"
            act.parent.mkdir(parents=True)
            act.write_text(
                "name: Setup Goose compiler (v2026.5)\n"
                "description: Downloads aardappel/goose v2026.5.\n"
                "      - name: Cache Goose v2026.5 binary\n"
                "        key: goose-v2026.5-release-v1-${{ runner.os }}-${{ runner.arch }}\n"
                '        VERSION="v2026.5"\n'
                '          ASSET="goose-${VERSION}-linux-x64.tar.gz"\n'
                '          EXPECTED_SHA="0000000000000000000000000000000000000000000000000000000000000001"\n'
                '          ASSET="goose-${VERSION}-macos-arm64.tar.gz"\n'
                '          EXPECTED_SHA="0000000000000000000000000000000000000000000000000000000000000002"\n'
                '          ASSET="goose-${VERSION}-macos-x64.tar.gz"\n'
                '          EXPECTED_SHA="0000000000000000000000000000000000000000000000000000000000000003"\n'
                '        $version = "v2026.5"\n'
                '        $asset = "goose-$version-windows-x64.zip"\n'
                '        $expectedSha = "0000000000000000000000000000000000000000000000000000000000000004"\n',
                encoding="utf-8",
            )
            base = "https://github.com/aardappel/goose/releases/download/v2026.7"
            assets = {
                f"{base}/goose-v2026.7-linux-x64.tar.gz": b"linux",
                f"{base}/goose-v2026.7-macos-arm64.tar.gz": b"arm64",
                f"{base}/goose-v2026.7-macos-x64.tar.gz": b"x64",
                f"{base}/goose-v2026.7-windows-x64.zip": b"win",
            }
            cfg = deps_update.DepsConfig(
                root=root,
                repo="Lemon4ksan/goose-wing",
                goose_release_files=[".github/actions/setup-goose/action.yml"],
            )
            fake_json, fake_sha = _make_fake_fetch(
                tags={"aardappel/goose": ["v2026.5", "v2026.7"]},
                assets=assets,
            )
            with (
                mock.patch.object(deps_update, "_fetch_json", side_effect=fake_json),
                mock.patch.object(deps_update, "compute_asset_sha256", side_effect=fake_sha),
            ):
                plan = deps_update.plan_updates(root, cfg)

            self.assertEqual(len(plan.updates), 1)
            self.assertEqual(plan.updates[0].repo, "aardappel/goose")
            deps_update.apply_update(root, plan.updates[0])
            updated = act.read_text(encoding="utf-8")
            self.assertNotIn("v2026.5", updated)
            self.assertIn("Setup Goose compiler (v2026.7)", updated)
            for payload in assets.values():
                self.assertIn(hashlib.sha256(payload).hexdigest(), updated)

            # Missing asset skips bump with a warning instead of partial rewrite.
            del assets[f"{base}/goose-v2026.7-windows-x64.zip"]
            act.write_text(act.read_text(encoding="utf-8").replace("v2026.7", "v2026.5"), "utf-8")
            with (
                mock.patch.object(deps_update, "_fetch_json", side_effect=fake_json),
                mock.patch.object(deps_update, "compute_asset_sha256", side_effect=fake_sha),
            ):
                plan_missing = deps_update.plan_updates(root, cfg)
            self.assertEqual(plan_missing.updates, [])
            self.assertTrue(
                any("404" in w or "missing" in w.lower() for w in plan_missing.warnings)
            )

    def test_update_docker_args_syncs_version_and_sha_atomically(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            df = root / "scripts" / "ci" / "Dockerfile.linux"
            df.parent.mkdir(parents=True)
            df.write_text(
                "FROM debian:trixie-slim@sha256:abcd\n"
                "ARG GOOSE_VERSION=v2026.5\n"
                "ARG GOOSE_SHA256=1111111111111111111111111111111111111111111111111111111111111111\n"
                "ARG WING_VERSION=v0.7.0\n"
                "ARG WING_SHA=0c67e009dd62215366aba582bd219a4a607e35f0\n"
                "ARG UNRELATED_VERSION=v1.0.0\n",
                encoding="utf-8",
            )
            fixture = root / "scripts" / "ci" / "tested-tree_test.sh"
            fixture.write_text("ARG WING_VERSION=v0.7.0\n", encoding="utf-8")
            (root / "main.goose").write_text(
                'import wing from "github.com/Lemon4ksan/goose-wing@v0.7.0";\n',
                encoding="utf-8",
            )
            docker_cfg = {
                "file": "scripts/ci/Dockerfile.linux",
                "packages": {
                    "Lemon4ksan/goose-wing": {"version_arg": "WING_VERSION", "sha_arg": "WING_SHA"}
                },
                "releases": {
                    "aardappel/goose": {
                        "version_arg": "GOOSE_VERSION",
                        "sha256_arg": "GOOSE_SHA256",
                        "asset": "goose-{ver}-linux-x64.tar.gz",
                    }
                },
            }
            new_wing_sha = "a" * 40
            new_goose_bytes = b"new-goose"
            fake_json, fake_sha = _make_fake_fetch(
                tags={
                    "Lemon4ksan/goose-wing": ["v0.7.0", "v0.8.0"],
                    "aardappel/goose": ["v2026.5", "v2026.7"],
                },
                refs={
                    ("Lemon4ksan/goose-wing", "v0.8.0"): {
                        "object": {"type": "commit", "sha": new_wing_sha, "url": ""}
                    }
                },
                assets={
                    "https://github.com/aardappel/goose/releases/download/v2026.7/goose-v2026.7-linux-x64.tar.gz": new_goose_bytes
                },
            )
            cfg = deps_update.DepsConfig(
                root=root, repo="TaskFlow-Systems/chimera", docker_config=docker_cfg
            )
            with (
                mock.patch.object(deps_update, "_fetch_json", side_effect=fake_json),
                mock.patch.object(deps_update, "compute_asset_sha256", side_effect=fake_sha),
            ):
                plan = deps_update.plan_updates(root, cfg)

            by_repo = {u.repo: u for u in plan.updates}
            self.assertEqual(set(by_repo.keys()), {"Lemon4ksan/goose-wing", "aardappel/goose"})
            for upd in plan.updates:
                deps_update.apply_update(root, upd)

            out_df = df.read_text(encoding="utf-8")
            self.assertIn("ARG WING_VERSION=v0.8.0", out_df)
            self.assertIn(f"ARG WING_SHA={new_wing_sha}", out_df)
            self.assertIn("ARG GOOSE_VERSION=v2026.7", out_df)
            self.assertIn(f"ARG GOOSE_SHA256={hashlib.sha256(new_goose_bytes).hexdigest()}", out_df)
            self.assertIn("ARG UNRELATED_VERSION=v1.0.0", out_df)
            self.assertEqual(fixture.read_text(encoding="utf-8"), "ARG WING_VERSION=v0.7.0\n")
            self.assertIn("goose-wing@v0.8.0", (root / "main.goose").read_text(encoding="utf-8"))

    def test_skip_workflows_filters_workflow_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wf = root / ".github" / "workflows" / "ci.yml"
            wf.parent.mkdir(parents=True)
            wf.write_text(
                '  GOOSE_DEV_SPEC: "git+https://github.com/Lemon4ksan/goose-dev.git@v0.1.0"\n'
                '  import lit from "github.com/Lemon4ksan/goose-lit@v0.1.0";\n',
                encoding="utf-8",
            )
            (root / "a.goose").write_text(
                'import lit from "github.com/Lemon4ksan/goose-lit@v0.1.0";\n', encoding="utf-8"
            )
            cfg = deps_update.DepsConfig(
                root=root,
                repo="Lemon4ksan/goose-wing",
                import_files=[".github/workflows/ci.yml"],
                goose_dev_files=[".github/workflows/ci.yml"],
            )
            fake_json, fake_sha = _make_fake_fetch(
                tags={
                    "Lemon4ksan/goose-dev": ["v0.1.0", "v0.2.0"],
                    "Lemon4ksan/goose-lit": ["v0.1.0", "v0.2.0"],
                }
            )
            with (
                mock.patch.object(deps_update, "_fetch_json", side_effect=fake_json),
                mock.patch.object(deps_update, "compute_asset_sha256", side_effect=fake_sha),
            ):
                plan = deps_update.plan_updates(root, cfg, skip_workflows=True)

            self.assertEqual([u.repo for u in plan.updates], ["Lemon4ksan/goose-lit"])
            self.assertEqual(list(plan.updates[0].edits.keys()), ["a.goose"])
            self.assertTrue(any("skip-workflows" in w for w in plan.warnings))

    def test_update_goose_lit_clone_and_urls_and_dockerfile_urls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ci = root / ".github" / "workflows" / "ci.yml"
            ci.parent.mkdir(parents=True)
            ci.write_text(
                "git clone --depth 1 --branch v0.1.0 https://github.com/Lemon4ksan/goose-lit.git ../goose-lit\n"
                "curl -sSL https://github.com/Lemon4ksan/goose-lit/releases/download/v0.1.0/goose-lit-v0.1.0-linux-x64.tar.gz\n",
                encoding="utf-8",
            )
            df = root / "tools" / "demo" / "Dockerfile"
            df.parent.mkdir(parents=True)
            df.write_text(
                "curl https://github.com/aardappel/goose/releases/download/v2026.5/goose-v2026.5-linux-x64.tar.gz\n"
                "ln -sf /opt/goose-v2026.5-linux-x64/goose /usr/local/bin/goose\n",
                encoding="utf-8",
            )
            cfg = deps_update.DepsConfig(
                root=root,
                repo="Lemon4ksan/goose-wing",
                lit_release_files=[".github/workflows/ci.yml"],
                goose_release_files=["tools/**/Dockerfile*"],
            )
            fake_json, fake_sha = _make_fake_fetch(
                tags={
                    "Lemon4ksan/goose-lit": ["v0.1.0", "v0.2.0"],
                    "aardappel/goose": ["v2026.5", "v2026.7"],
                },
                releases={
                    "Lemon4ksan/goose-lit": [
                        {
                            "tag_name": "v0.2.0",
                            "draft": False,
                            "prerelease": False,
                            "assets": [{"name": "goose-lit-v0.2.0-linux-x64.tar.gz"}],
                        }
                    ],
                    "aardappel/goose": [
                        {
                            "tag_name": "v2026.7",
                            "draft": False,
                            "prerelease": False,
                            "assets": [{"name": "goose-v2026.7-linux-x64.tar.gz"}],
                        }
                    ],
                },
            )
            with (
                mock.patch.object(deps_update, "_fetch_json", side_effect=fake_json),
                mock.patch.object(deps_update, "compute_asset_sha256", side_effect=fake_sha),
            ):
                plan = deps_update.plan_updates(root, cfg)

            for upd in plan.updates:
                deps_update.apply_update(root, upd)
            ci_out = ci.read_text(encoding="utf-8")
            self.assertIn("--branch v0.2.0 https://github.com/Lemon4ksan/goose-lit.git", ci_out)
            self.assertIn("releases/download/v0.2.0/goose-lit-v0.2.0-linux-x64.tar.gz", ci_out)
            df_out = df.read_text(encoding="utf-8")
            self.assertIn("releases/download/v2026.7/goose-v2026.7-linux-x64.tar.gz", df_out)
            self.assertIn("/opt/goose-v2026.7-linux-x64/goose", df_out)

    def test_release_updates_use_published_releases_not_bare_tags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ci = root / ".github" / "workflows" / "ci.yml"
            ci.parent.mkdir(parents=True)
            ci.write_text(
                "curl -sSL https://github.com/aardappel/goose/releases/download/v2026.5/goose-v2026.5-linux-x64.tar.gz\n",
                encoding="utf-8",
            )
            cfg = deps_update.DepsConfig(
                root=root,
                repo="Lemon4ksan/goose-edge",
                goose_release_files=[".github/workflows/ci.yml"],
            )
            fake_json, fake_sha = _make_fake_fetch(
                tags={"aardappel/goose": ["v2026.5", "v2026.6", "v2026.7"]},
                releases={
                    "aardappel/goose": [
                        {
                            "tag_name": "v2026.6",
                            "draft": False,
                            "prerelease": False,
                            "assets": [{"name": "goose-v2026.6-linux-x64.tar.gz"}],
                        },
                        {
                            "tag_name": "v2026.5",
                            "draft": False,
                            "prerelease": False,
                            "assets": [{"name": "goose-v2026.5-linux-x64.tar.gz"}],
                        },
                    ]
                },
            )
            with (
                mock.patch.object(deps_update, "_fetch_json", side_effect=fake_json),
                mock.patch.object(deps_update, "compute_asset_sha256", side_effect=fake_sha),
            ):
                plan = deps_update.plan_updates(root, cfg)

            self.assertEqual(len(plan.updates), 1)
            self.assertEqual(plan.updates[0].new_version, "v2026.6")

    def test_goose_lit_merges_imports_and_release_into_single_update(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.goose").write_text(
                'import lit from "github.com/Lemon4ksan/goose-lit@v0.1.0";\n', encoding="utf-8"
            )
            ci = root / ".github" / "workflows" / "ci.yml"
            ci.parent.mkdir(parents=True)
            ci.write_text(
                "curl -sSL https://github.com/Lemon4ksan/goose-lit/releases/download/v0.1.0/goose-lit-v0.1.0-linux-x64.tar.gz\n",
                encoding="utf-8",
            )
            df = root / "scripts" / "ci" / "Dockerfile.linux"
            df.parent.mkdir(parents=True)
            df.write_text(
                "ARG GOOSE_LIT_VERSION=v0.1.0\n"
                "ARG GOOSE_LIT_SHA256=0000000000000000000000000000000000000000000000000000000000000000\n",
                encoding="utf-8",
            )
            cfg = deps_update.DepsConfig(
                root=root,
                repo="Example/app",
                lit_release_files=[".github/workflows/ci.yml"],
                docker_config={
                    "file": "scripts/ci/Dockerfile.linux",
                    "releases": {
                        "Lemon4ksan/goose-lit": {
                            "version_arg": "GOOSE_LIT_VERSION",
                            "sha256_arg": "GOOSE_LIT_SHA256",
                            "asset": "goose-lit-{ver}-linux-x64.tar.gz",
                        }
                    },
                },
            )
            lit_bytes = b"lit-v020"
            fake_json, fake_sha = _make_fake_fetch(
                # Bare tag v0.3.0 has no published release; v0.2.0 is the newest release.
                tags={"Lemon4ksan/goose-lit": ["v0.1.0", "v0.2.0", "v0.3.0"]},
                releases={
                    "Lemon4ksan/goose-lit": [
                        {
                            "tag_name": "v0.2.0",
                            "draft": False,
                            "prerelease": False,
                            "assets": [{"name": "goose-lit-v0.2.0-linux-x64.tar.gz"}],
                        }
                    ]
                },
                assets={
                    "https://github.com/Lemon4ksan/goose-lit/releases/download/v0.2.0/goose-lit-v0.2.0-linux-x64.tar.gz": lit_bytes
                },
            )
            with (
                mock.patch.object(deps_update, "_fetch_json", side_effect=fake_json),
                mock.patch.object(deps_update, "compute_asset_sha256", side_effect=fake_sha),
            ):
                plan = deps_update.plan_updates(root, cfg)

            self.assertEqual([u.repo for u in plan.updates], ["Lemon4ksan/goose-lit"])
            upd = plan.updates[0]
            self.assertEqual(upd.new_version, "v0.2.0")
            self.assertEqual(
                sorted(upd.edits.keys()),
                [".github/workflows/ci.yml", "a.goose", "scripts/ci/Dockerfile.linux"],
            )
            body = deps_update.render_pr_body(upd)
            self.assertIn("scripts/ci/Dockerfile.linux", body)
            self.assertIn("a.goose", body)

    def test_update_dockerfile_sha256sum_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            df = root / "tools" / "autobahn" / "Dockerfile"
            df.parent.mkdir(parents=True)
            df.write_text(
                "# 2. Install official Goose compiler (v2026.5)\n"
                "RUN curl -fsSL -o /tmp/goose.tar.gz \\\n"
                "        https://github.com/aardappel/goose/releases/download/v2026.5/goose-v2026.5-linux-x64.tar.gz && \\\n"
                '    echo "2a35f7bc94b9c1d43c3afd1c411b72dfa40449a9ae5e1d24d9c89eb21a99f9f6  /tmp/goose.tar.gz" | sha256sum -c - && \\\n'
                "    ln -sf /opt/goose-v2026.5-linux-x64/goose /usr/local/bin/goose\n",
                encoding="utf-8",
            )
            new_bytes = b"goose-2026-6-linux"
            cfg = deps_update.DepsConfig(
                root=root,
                repo="Lemon4ksan/goose-wing",
                goose_release_files=["tools/**/Dockerfile*"],
            )
            fake_json, fake_sha = _make_fake_fetch(
                assets={
                    "https://github.com/aardappel/goose/releases/download/v2026.6/goose-v2026.6-linux-x64.tar.gz": new_bytes
                },
                tags={"aardappel/goose": ["v2026.5", "v2026.6"]},
            )
            with (
                mock.patch.object(deps_update, "_fetch_json", side_effect=fake_json),
                mock.patch.object(deps_update, "compute_asset_sha256", side_effect=fake_sha),
            ):
                plan = deps_update.plan_updates(root, cfg)

            self.assertEqual(len(plan.updates), 1)
            deps_update.apply_update(root, plan.updates[0])
            out = df.read_text(encoding="utf-8")
            self.assertIn("Install official Goose compiler (v2026.6)", out)
            self.assertIn("goose-v2026.6-linux-x64.tar.gz", out)
            self.assertIn(hashlib.sha256(new_bytes).hexdigest(), out)
            self.assertNotIn(
                "2a35f7bc94b9c1d43c3afd1c411b72dfa40449a9ae5e1d24d9c89eb21a99f9f6", out
            )

    def test_update_edge_macos_pkg_and_windows_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ci = root / ".github" / "workflows" / "ci.yml"
            ci.parent.mkdir(parents=True)
            ci.write_text(
                '  PKG="goose-v2026.5-macos-arm64"\n'
                '  PKG="goose-v2026.5-macos-x64"\n'
                '  curl -sSL "https://github.com/aardappel/goose/releases/download/v2026.5/${PKG}.tar.gz"\n'
                '  $zip = Join-Path $env:RUNNER_TEMP "goose-v2026.5-windows-x64.zip"\n'
                '  $dst = Join-Path $env:RUNNER_TEMP "goose-v2026.5"\n'
                "  curl.exe -sSL -o $zip https://github.com/aardappel/goose/releases/download/v2026.5/goose-v2026.5-windows-x64.zip\n",
                encoding="utf-8",
            )
            cfg = deps_update.DepsConfig(
                root=root,
                repo="Lemon4ksan/goose-edge",
                goose_release_files=[".github/workflows/ci.yml"],
            )
            fake_json, fake_sha = _make_fake_fetch(
                tags={"aardappel/goose": ["v2026.5", "v2026.6"]},
                releases={
                    "aardappel/goose": [
                        {
                            "tag_name": "v2026.6",
                            "draft": False,
                            "prerelease": False,
                            "assets": [
                                {"name": "goose-v2026.6-macos-arm64.tar.gz"},
                                {"name": "goose-v2026.6-macos-x64.tar.gz"},
                                {"name": "goose-v2026.6-windows-x64.zip"},
                            ],
                        }
                    ]
                },
            )
            with (
                mock.patch.object(deps_update, "_fetch_json", side_effect=fake_json),
                mock.patch.object(deps_update, "compute_asset_sha256", side_effect=fake_sha),
            ):
                plan = deps_update.plan_updates(root, cfg)

            self.assertEqual(len(plan.updates), 1)
            deps_update.apply_update(root, plan.updates[0])
            out = ci.read_text(encoding="utf-8")
            self.assertNotIn("v2026.5", out)
            self.assertIn('PKG="goose-v2026.6-macos-arm64"', out)
            self.assertIn('PKG="goose-v2026.6-macos-x64"', out)
            self.assertIn("releases/download/v2026.6/${PKG}.tar.gz", out)
            self.assertIn('"goose-v2026.6-windows-x64.zip"', out)
            self.assertIn('"goose-v2026.6"', out)

            # Missing macOS asset must skip the bump cleanly.
            ci.write_text(out.replace("v2026.6", "v2026.5"), encoding="utf-8")
            fake_json_miss, fake_sha_miss = _make_fake_fetch(
                tags={"aardappel/goose": ["v2026.5", "v2026.6"]},
                releases={
                    "aardappel/goose": [
                        {
                            "tag_name": "v2026.6",
                            "draft": False,
                            "prerelease": False,
                            "assets": [{"name": "goose-v2026.6-windows-x64.zip"}],
                        }
                    ]
                },
            )
            with (
                mock.patch.object(deps_update, "_fetch_json", side_effect=fake_json_miss),
                mock.patch.object(deps_update, "compute_asset_sha256", side_effect=fake_sha_miss),
            ):
                plan_miss = deps_update.plan_updates(root, cfg)
            self.assertEqual(plan_miss.updates, [])
            self.assertTrue(any("macos-arm64" in w for w in plan_miss.warnings))

    def test_unrelated_version_vars_ignored_and_do_not_poison_min_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ci = root / ".github" / "workflows" / "ci.yml"
            ci.parent.mkdir(parents=True)
            ci.write_text(
                '  OPENSSL_VERSION="3.5.9"\n'
                '  CURL_VERSION="8.0.0"\n'
                '  VERSION="v2026.5"\n'
                "  curl https://github.com/aardappel/goose/releases/download/v2026.5/goose-v2026.5-linux-x64.tar.gz\n",
                encoding="utf-8",
            )
            cfg = deps_update.DepsConfig(
                root=root,
                repo="Example/app",
                goose_release_files=[".github/workflows/ci.yml"],
            )
            fake_json, fake_sha = _make_fake_fetch(
                tags={"aardappel/goose": ["v2026.5", "v2026.6"]},
                releases={
                    "aardappel/goose": [
                        {
                            "tag_name": "v2026.6",
                            "draft": False,
                            "prerelease": False,
                            "assets": [{"name": "goose-v2026.6-linux-x64.tar.gz"}],
                        }
                    ]
                },
            )
            with (
                mock.patch.object(deps_update, "_fetch_json", side_effect=fake_json),
                mock.patch.object(deps_update, "compute_asset_sha256", side_effect=fake_sha),
            ):
                plan = deps_update.plan_updates(root, cfg)

            self.assertEqual(len(plan.updates), 1)
            self.assertFalse(plan.updates[0].drift)
            deps_update.apply_update(root, plan.updates[0])
            out = ci.read_text(encoding="utf-8")
            self.assertIn('OPENSSL_VERSION="3.5.9"', out)
            self.assertIn('CURL_VERSION="8.0.0"', out)
            self.assertIn('VERSION="v2026.6"', out)

    def test_scan_import_files_discovers_pkg_dir_pins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            df = root / "bench" / "speedup" / "Dockerfile"
            df.parent.mkdir(parents=True)
            df.write_text(
                'RUN mkdir -p "$GOOSE_HOME/pkg/github.com/Lemon4ksan/goose-wing/v0.5.0"\n'
                "# /pkg/github.com/Lemon4ksan/goose-core/v0.0.1\n",
                encoding="utf-8",
            )
            found = deps_update.scan_goose_imports(root, extra_files=["bench/*/Dockerfile"])
            self.assertEqual(set(found.keys()), {"Lemon4ksan/goose-wing"})
            self.assertEqual(found["Lemon4ksan/goose-wing"][0].version, "v0.5.0")

    def test_fetch_json_rejects_non_github_api_host_with_token(self) -> None:
        with self.assertRaises(ValueError):
            deps_update._fetch_json("https://evil.example/repos/a/b/tags", token="secret-tok")

    def test_render_pr_body_satisfies_pr_template(self) -> None:
        upd = deps_update.DepUpdate(
            repo="Lemon4ksan/goose-wing",
            current_version="v0.7.0",
            new_version="v0.8.0",
            edits={"main.goose": ("a", "b")},
            summary=["updated 1 import"],
        )
        body = deps_update.render_pr_body(upd)
        self.assertIn("model-id: goose-dev-deps-update", body)
        for heading in (
            "## Description",
            "## Type of change",
            "## Checklist",
            "## How has this been tested?",
        ):
            self.assertIn(heading, body)

    def test_cli_dry_run_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "app.goose"
            src.write_text('import core from "Lemon4ksan/goose-core@v0.1.0";\n', encoding="utf-8")
            fake_json, fake_sha = _make_fake_fetch(
                tags={"Lemon4ksan/goose-core": ["v0.1.0", "v0.2.0"]}
            )
            out = io.StringIO()
            with (
                mock.patch.object(deps_update, "_fetch_json", side_effect=fake_json),
                mock.patch.object(deps_update, "compute_asset_sha256", side_effect=fake_sha),
                contextlib.redirect_stdout(out),
            ):
                rc = deps_update.main(
                    ["--root", str(root), "--repo", "Example/app", "--dry-run", "--format", "json"]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(out.getvalue())
            self.assertEqual(payload["updates"][0]["repo"], "Lemon4ksan/goose-core")
            self.assertEqual(payload["updates"][0]["new_version"], "v0.2.0")
            self.assertIn("v0.1.0", src.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
