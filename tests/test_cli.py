# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Lemon4ksan

"""Smoke and functional unit tests for all goose-dev CLI subcommands and workflows."""

from __future__ import annotations

import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from goose_dev import (  # noqa: E402
    __version__,
    check_zero_bce,
    cli,
    common,
    evolve,
    ratchet,
    verify_lean,
)


def run_cli_capture(argv: list[str]) -> tuple[int, str, str]:
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    rc = 0
    with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
        try:
            rc = cli.main(argv)
        except SystemExit as exc:
            rc = int(exc.code) if isinstance(exc.code, int) else 1
    return rc, stdout_buf.getvalue(), stderr_buf.getvalue()


class TestCliDispatchAndHelp(unittest.TestCase):
    def test_top_level_help_and_version(self) -> None:
        rc, out, err = run_cli_capture(["--help"])
        self.assertEqual(rc, 0, err)
        for cmd in cli.COMMANDS:
            self.assertIn(cmd, out)

        rc_v, out_v, _ = run_cli_capture(["--version"])
        self.assertEqual(rc_v, 0)
        self.assertEqual(out_v.strip(), f"goose-dev {__version__}")

    def test_unknown_command_returns_2(self) -> None:
        rc, _, err = run_cli_capture(["no-such-command"])
        self.assertEqual(rc, 2)
        self.assertIn("unknown command", err)

    def test_every_subcommand_help_exits_zero(self) -> None:
        for cmd in cli.COMMANDS:
            with self.subTest(command=cmd):
                rc, out, err = run_cli_capture([cmd, "--help"])
                self.assertEqual(rc, 0, err)
                self.assertIn(f"goose-dev {cmd}", out)

    def test_module_subprocess_entrypoint(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(SRC_DIR)
        proc = subprocess.run(
            [sys.executable, "-m", "goose_dev", "--version"],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), f"goose-dev {__version__}")


class TestLicensing(unittest.TestCase):
    def test_self_licensing_passes(self) -> None:
        rc, out, err = run_cli_capture(
            ["licensing", "--repo", str(REPO_ROOT), "--check", "--check-license-files"]
        )
        self.assertEqual(rc, 0, out + err)
        self.assertIn("Violations           : 0", out)

    def test_licensing_detects_missing_and_fixes_headers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "LICENSE").write_text(
                "Apache License\nVersion 2.0, January 2004\n", encoding="utf-8"
            )
            (root / "NOTICE").write_text(
                "demo\nCopyright 2026 The Anser Contributors\n", encoding="utf-8"
            )
            sample = root / "sample.goose"
            sample.write_text("fn ok() -> i64 { return 1; }\n", encoding="utf-8")

            rc_fail, out_fail, _ = run_cli_capture(
                ["licensing", "--repo", str(root), "--check", "--check-license-files"]
            )
            self.assertEqual(rc_fail, 1)
            self.assertIn("sample.goose", out_fail)

            rc_fix, _, _ = run_cli_capture(["licensing", "--repo", str(root), "--fix"])
            self.assertEqual(rc_fix, 0)
            fixed_text = sample.read_text(encoding="utf-8")
            self.assertTrue(fixed_text.startswith("// SPDX-License-Identifier: Apache-2.0\n"))
            self.assertIn("// Copyright (c) 2026 The Anser Contributors\n", fixed_text)

            rc_ok, _, _ = run_cli_capture(
                ["licensing", "--repo", str(root), "--check", "--check-license-files"]
            )
            self.assertEqual(rc_ok, 0)


class TestLogbook(unittest.TestCase):
    def test_logbook_generate_and_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "core" / "sample.goose"
            src.parent.mkdir(parents=True)
            src.write_text(
                "// SPDX-License-Identifier: Apache-2.0\n"
                "// Copyright (c) 2026 Lemon4ksan\n\n"
                "// Defense(bounds): Rejects negative offsets before slicing.\n"
                "// Cost: one branch per call.\n"
                "fn read_at(buf: const u8[:], off: i64) -> u8 { return 0; }\n",
                encoding="utf-8",
            )

            rc_gen, _, err_gen = run_cli_capture(["logbook", "--root", str(root)])
            self.assertEqual(rc_gen, 0, err_gen)
            internals = root / "docs" / "internals.md"
            self.assertTrue(internals.is_file())
            self.assertIn("bounds", internals.read_text(encoding="utf-8"))

            rc_chk, _, err_chk = run_cli_capture(["logbook", "--root", str(root), "--check"])
            self.assertEqual(rc_chk, 0, err_chk)

            # Mutating output triggers drift failure in --check mode.
            internals.write_text("# stale\n", encoding="utf-8")
            rc_drift, _, err_drift = run_cli_capture(["logbook", "--root", str(root), "--check"])
            self.assertEqual(rc_drift, 1)
            self.assertIn("drift", err_drift)

    def test_logbook_out_dir_packages_and_lint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "http" / "sample.goose"
            src.parent.mkdir(parents=True)
            src.write_text(
                "// SPDX-License-Identifier: Apache-2.0\n"
                "// ===\n"
                "// A -> B\n"
                "// ===\n"
                "// Defense(bounds): Rejects negative offsets.\n"
                "fn check_bounds(x: i64) -> bool { return x >= 0; }\n",
                encoding="utf-8",
            )
            out_dir = root / "docs" / "logbook"
            rc_gen, out_gen, err_gen = run_cli_capture(
                [
                    "logbook",
                    "--root",
                    str(root),
                    "--out-dir",
                    "docs/logbook",
                    "--packages",
                    "http",
                    "--lint",
                ]
            )
            self.assertEqual(rc_gen, 0, out_gen + err_gen)
            for fname in ("defenses.md", "invariants.md", "quirks.md", "module_maps.md"):
                self.assertTrue((out_dir / fname).is_file())
            self.assertIn("check_bounds", (out_dir / "defenses.md").read_text(encoding="utf-8"))
            self.assertIn("A -> B", (out_dir / "module_maps.md").read_text(encoding="utf-8"))

            rc_ok, _, err_ok = run_cli_capture(
                [
                    "logbook",
                    "--root",
                    str(root),
                    "--out-dir",
                    "docs/logbook",
                    "--packages",
                    "http",
                    "--check",
                ]
            )
            self.assertEqual(rc_ok, 0, err_ok)

            # Orphan markdown file fails --check.
            (out_dir / "orphan.md").write_text("# extra\n", encoding="utf-8")
            rc_orph, _, err_orph = run_cli_capture(
                [
                    "logbook",
                    "--root",
                    str(root),
                    "--out-dir",
                    "docs/logbook",
                    "--packages",
                    "http",
                    "--check",
                ]
            )
            self.assertEqual(rc_orph, 1)
            self.assertIn("[ORPHAN]", err_orph)


class TestLintInvariants(unittest.TestCase):
    def test_lint_invariants_pass_and_reject(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clean_file = root / "clean.goose"
            clean_file.write_text(
                "// SPDX-License-Identifier: Apache-2.0\n"
                "// Copyright (c) 2026 Lemon4ksan\n\n"
                "// Adds two integers.\n"
                "fn add_pair(a: i64, b: i64) -> i64 {\n"
                "    return a + b;\n"
                "}\n",
                encoding="utf-8",
            )
            rc_ok, out_ok, _ = run_cli_capture(
                ["lint-invariants", "--repo", str(root), "--target-file", str(clean_file)]
            )
            self.assertEqual(rc_ok, 0, out_ok)

            bad_file = root / "bad.goose"
            bad_file.write_text(
                "// This is a crucial helper. TODO: clean up.\n"
                "fn bad_fn() -> i64 {\n"
                "    for i in 10 {\n"
                "        var tmp: u8[>..] = [];\n"
                "    }\n"
                "    return 0;\n"
                "}\n",
                encoding="utf-8",
            )
            rc_bad, out_bad, _ = run_cli_capture(
                ["lint-invariants", "--repo", str(root), "--target-file", str(bad_file)]
            )
            self.assertEqual(rc_bad, 1)
            self.assertIn("LINT REJECTED", out_bad)

    def test_lint_invariants_optional_wing_rules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "auth_check.goose"
            src.write_text(
                "// SPDX-License-Identifier: Apache-2.0\n"
                "// Copyright (c) 2026 Lemon4ksan\n\n"
                "fn add_one(x: i64) -> i64 { return x + 1; }\n"
                "fn check_tok(req: Req&) {\n"
                "    var jwt_buf: u8[..256] = [];\n"
                "    req.headers.push(jwt_buf);\n"
                "}\n",
                encoding="utf-8",
            )
            # Without [tool.goose-dev.lint] wing_rules, Rule 1e still triggers, Rules 17/19 do not.
            rc_def, out_def, _ = run_cli_capture(
                ["lint-invariants", "--repo", str(root), "--target-file", str(src)]
            )
            self.assertEqual(rc_def, 1)
            self.assertIn("Mechanical function name", out_def)
            self.assertNotIn("Miniature auth buffer", out_def)
            self.assertNotIn("bloom filter desynchronization", out_def)

            # Enabling [tool.goose-dev.lint] wing_rules activates Rules 17 and 19.
            (root / "pyproject.toml").write_text(
                "[tool.goose-dev.lint]\nwing_rules = true\n",
                encoding="utf-8",
            )
            rc_wing, out_wing, _ = run_cli_capture(
                ["lint-invariants", "--repo", str(root), "--target-file", str(src)]
            )
            self.assertEqual(rc_wing, 1)
            self.assertIn("Miniature auth buffer", out_wing)
            self.assertIn("bloom filter desynchronization", out_wing)


class TestVerifyLean(unittest.TestCase):
    def test_verify_lean_manifest_list_and_missing_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rc_missing, _, err_missing = run_cli_capture(
                ["verify-lean", "--repo", str(root), "--list"]
            )
            self.assertEqual(rc_missing, 1)
            self.assertIn("No Lean targets manifest found", err_missing)

            lean_dir = root / "lean"
            lean_dir.mkdir()
            (lean_dir / "targets.toml").write_text(
                'gen_dir = "lean/DemoProofs/Gen"\n'
                'hiss_version = "v0.5.0"\n'
                'lake_target = "DemoProofs"\n\n'
                "[[targets]]\n"
                'src = "core/math.goose"\n'
                'namespace = "DemoProofs.Gen.Math"\n'
                'out = "Math.lean"\n'
                'args = ["--follow-imports"]\n',
                encoding="utf-8",
            )

            rc_list, out_list, err_list = run_cli_capture(
                ["verify-lean", "--repo", str(root), "--list"]
            )
            self.assertEqual(rc_list, 0, err_list)
            self.assertIn("Math.lean\tDemoProofs.Gen.Math\tcore/math.goose", out_list)

            manifest = verify_lean.load_lean_manifest(root)
            self.assertEqual(len(manifest.targets), 1)
            self.assertEqual(manifest.lake_target, "DemoProofs")

    def test_verify_lean_generate_check_and_stale_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "core").mkdir()
            (root / "core" / "math.goose").write_text(
                "fn id(x: i64) -> i64 { return x; }\n", encoding="utf-8"
            )
            (root / "lean").mkdir()
            (root / "lean" / "targets.toml").write_text(
                'gen_dir = "lean/DemoProofs/Gen"\n'
                'lake_target = "DemoProofs"\n\n'
                "[[targets]]\n"
                'src = "core/math.goose"\n'
                'namespace = "DemoProofs.Gen.Math"\n'
                'out = "Math.lean"\n',
                encoding="utf-8",
            )
            if os.name == "nt":
                mock_hiss = root / "mock_hiss.cmd"
                mock_hiss.write_text(
                    "@echo off\r\n"
                    f'"{sys.executable}" -c "import sys; from pathlib import Path; '
                    "o = sys.argv[sys.argv.index('-o') + 1]; "
                    "Path(o).write_text('-- generated\\nnamespace Demo\\n', encoding='utf-8')\" %*\r\n",
                    encoding="utf-8",
                )
            else:
                mock_hiss = root / "mock_hiss.sh"
                mock_hiss.write_text(
                    "#!/bin/sh\n"
                    f'exec "{sys.executable}" -c "import sys; from pathlib import Path; '
                    "o = sys.argv[sys.argv.index('-o') + 1]; "
                    "Path(o).write_text('-- generated\\nnamespace Demo\\n', encoding='utf-8')\" \"$@\"\n",
                    encoding="utf-8",
                )
                mock_hiss.chmod(0o755)

            rc_gen, out_gen, err_gen = run_cli_capture(
                ["verify-lean", "--repo", str(root), "--hiss-bin", str(mock_hiss)]
            )
            self.assertEqual(rc_gen, 0, out_gen + err_gen)
            gen_file = root / "lean" / "DemoProofs" / "Gen" / "Math.lean"
            self.assertTrue(gen_file.is_file())

            rc_ok, out_ok, err_ok = run_cli_capture(
                ["verify-lean", "--repo", str(root), "--hiss-bin", str(mock_hiss), "--check"]
            )
            self.assertEqual(rc_ok, 0, out_ok + err_ok)

            # Stale generated file must fail --check.
            stale = root / "lean" / "DemoProofs" / "Gen" / "Stale.lean"
            stale.write_text("-- stale\n", encoding="utf-8")
            rc_stale, out_stale, _ = run_cli_capture(
                ["verify-lean", "--repo", str(root), "--hiss-bin", str(mock_hiss), "--check"]
            )
            self.assertEqual(rc_stale, 1)
            self.assertIn("STALE GENERATED", out_stale)


class TestCheckZeroBce(unittest.TestCase):
    def test_parse_bce_output_filters_shipping_and_tests(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pkg").mkdir()
            (root / "pkg" / "core.goose").write_text(
                "fn f(a: u8[:]) -> u8 { return a[0]; }\n", encoding="utf-8"
            )
            sample_out = "\n".join(
                [
                    "bce-line: pkg/core.goose:1: 3 elided, 2 kept",
                    "bce-line: pkg/core.goose:2: 4 elided, 0 kept",
                    "bce-line: tests/core_test.goose:10: 1 elided, 5 kept",
                ]
            )
            hits = check_zero_bce.parse_bce_output(
                root,
                sample_out,
                ("pkg/",),
                check_zero_bce.DEFAULT_NON_SHIPPING_PREFIXES,
                {},
            )
            self.assertEqual(hits, {("pkg/core.goose", 1): 2})

    def test_skip_when_no_shipping_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rc, out, _ = run_cli_capture(
                ["check-zero-bce", "--repo", str(root), "--files", "tests/foo_test.goose"]
            )
            self.assertEqual(rc, 0)
            self.assertIn("ZERO-BCE SKIPPED", out)


class TestRatchetAndEvolve(unittest.TestCase):
    def test_ratchet_missing_baseline_fails_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rc, _, err = run_cli_capture(["ratchet", "--repo", tmp])
            self.assertEqual(rc, 1)
            self.assertIn("Baseline file not found", err)

    def test_ratchet_cc_flag_and_reexports(self) -> None:
        args = ratchet.build_parser().parse_args(["--cc", "clang", "--no-clutch"])
        self.assertEqual(args.cc, "clang")
        self.assertTrue(args.no_clutch)
        self.assertIs(ratchet.using_clutch, common.using_clutch)
        self.assertIs(ratchet.configure_goose_cc, common.configure_goose_cc)
        self.assertIs(ratchet.find_or_build_goose_lit, common.find_or_build_goose_lit)

    def test_evolve_auto_detect_and_bench_parser(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "demo.goose").write_text("namespace demo;\n", encoding="utf-8")
            mod = root / "pkg" / "hot.goose"
            mod.parent.mkdir()
            mod.write_text("fn step() -> i64 { return 1; }\n", encoding="utf-8")

            detected = evolve.auto_detect_entry(root, mod)
            self.assertEqual(detected.resolve(), (root / "demo.goose").resolve())

        metrics = evolve.parse_bench_metrics(
            "BENCH parse_fast ns_op=12.5 mb_s=810.0\n", "parse_fast"
        )
        self.assertIsNotNone(metrics)
        assert metrics is not None
        self.assertAlmostEqual(metrics["ns_op"], 12.5)
        self.assertAlmostEqual(metrics["mb_s"], 810.0)

    def test_litconfig_parser_and_holder_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".litconfig").write_text(
                '# comment\nsloc_bce_entries = ["cli/main.goose", "tests/a_test.goose"]\n',
                encoding="utf-8",
            )
            cfg = common.parse_litconfig(root)
            self.assertEqual(
                common.parse_litconfig_list(cfg["sloc_bce_entries"]),
                ["cli/main.goose", "tests/a_test.goose"],
            )


class TestReusableWorkflows(unittest.TestCase):
    def test_workflows_present_and_reusable(self) -> None:
        wf_dir = REPO_ROOT / "workflows"
        expected = ("goose-ci.yml", "pr-template.yml", "release-please.yml", "lean.yml")
        for name in expected:
            path = wf_dir / name
            with self.subTest(workflow=name):
                self.assertTrue(path.is_file(), f"Missing reusable workflow: {name}")
                text = path.read_text(encoding="utf-8")
                self.assertIn("workflow_call:", text)
                self.assertIn("permissions:", text)
                self.assertNotIn("\t", text)

        lean_wf = (wf_dir / "lean.yml").read_text(encoding="utf-8")
        self.assertIn("strict_pure_kernel:", lean_wf)
        self.assertIn("skipKernelTC", lean_wf)
        self.assertIn("import\\s+Mathlib", lean_wf)
        self.assertIn("#print axioms", lean_wf)
        self.assertIn("Classical.choice", lean_wf)


if __name__ == "__main__":
    unittest.main()
