"""Verification runner regressions: actual subprocess failures and discovery fixtures."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SPEC = importlib.util.spec_from_file_location("notoir_verify", Path(__file__).resolve().parents[1] / "verify.py")
verify = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = verify
SPEC.loader.exec_module(verify)


class VerificationTests(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory(prefix="notoir verify fixture "))
        self.root = Path(self.temp)
        self.runner = verify.Runner(self.root, self.root / "logs")
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    def command(self, code):
        return [sys.executable, "-c", code]

    def test_nonzero_failure_does_not_prevent_later_checks(self):
        failed = self.runner.run("failed", self.command("import sys; print('broken'); sys.exit(7)"))
        passed = self.runner.run("later", self.command("print('healthy')"))
        self.assertEqual((failed.status, failed.exit_code, passed.status), ("failed", 7, "passed"))
        self.assertEqual(self.runner.report("macos", False, True, "hash"), 1)

    def test_zero_exit_warning_and_stderr_are_retained(self):
        result = self.runner.run("warning", self.command("import sys; print('normal'); print('warning: fixture', file=sys.stderr)"))
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.exit_code, 0)
        text = Path(result.log).read_text()
        self.assertIn("normal", text)
        self.assertIn("warning: fixture", text)
        self.assertEqual(result.findings[0]["message"], "warning: fixture")

    def test_ansi_diagnostics_and_native_warnings(self):
        for message in ["\x1b[33mwarning[vulnerability]: fixture\x1b[0m", "No accelerated colorspace conversion found from yuv420p to rgba.", "LINK : warning LNK4000: fixture", "GLib-CRITICAL fixture"]:
            with self.subTest(message=message):
                self.assertEqual(len(verify.findings(message)), 1)
        self.assertEqual(verify.findings("test invalid_value_falls_through_with_warning ... ok\nadvisories ok"), [])

    def test_missing_executable_is_unavailable(self):
        result = self.runner.run("missing", [str(self.root / "absent executable")])
        self.assertEqual(result.status, "unavailable")
        self.assertIsNone(result.exit_code)
        self.assertTrue(Path(result.log).is_file())

    def test_checker_version_mismatch_fails_without_using_another_match(self):
        ok = self.runner.probe("checker", self.command("print('cargo-deny 0.20.2')"), r"^cargo-deny 0\.22\.2\s*$")
        self.assertFalse(ok)
        self.assertEqual(self.runner.checks[-1].status, "failed")
        self.assertIn("Version mismatch", self.runner.checks[-1].findings[0]["message"])

    def test_expected_checker_version_passes(self):
        self.assertTrue(self.runner.probe("checker", self.command("print('cargo-deny 0.22.2')"), r"^cargo-deny 0\.22\.2\s*$"))

    def test_path_collisions_and_multiple_matches_preserve_order(self):
        directories = [self.root / "shadow tools", self.root / "correct tools"]
        for directory in directories:
            directory.mkdir()
            executable = directory / "cargo"
            executable.write_text("fixture")
            executable.chmod(0o755)
        search = os.pathsep.join(map(str, directories + directories[:1]))
        self.assertEqual(verify.executables("cargo", search, windows=False), [str(d / "cargo") for d in directories])

    def test_windows_pathext_discovery(self):
        folder = self.root / "Windows tools"
        folder.mkdir()
        (folder / "cargo.EXE").write_text("fixture")
        (folder / "cargo.CMD").write_text("fixture")
        self.assertEqual(verify.executables("cargo", str(folder), windows=True, pathext=".EXE;.CMD"),
                         [str(folder / "cargo.EXE"), str(folder / "cargo.CMD")])

    def test_missing_or_partial_verification_never_establishes_push_gate(self):
        self.runner.run("fine", self.command("print('ok')"))
        self.assertEqual(self.runner.report("linux", True, True, None), 0)
        report = json.loads((self.runner.output / "report.json").read_text())
        self.assertFalse(report["push_gate_passed"])
        self.assertEqual(self.runner.report("macos", False, False, "hash"), 1)
        self.runner.unavailable("linux", "Docker unavailable")
        self.assertEqual(self.runner.report("macos", False, True, "hash"), 1)

    def test_compilation_only_is_not_an_executed_test_suite(self):
        result = self.runner.run("tests", self.command("print('Finished test profile; --no-run')"))
        self.assertEqual(result.status, "failed")
        self.assertIn("No executed tests", result.findings[0]["message"])

    def test_zero_exit_with_failed_test_output_is_rejected(self):
        result = self.runner.run("tests", self.command("print('test result: FAILED. 1 passed; 1 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.1s')"))
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.totals["failed"], 1)

    def test_interrupted_command_is_recorded_as_unavailable(self):
        process = mock.Mock()
        process.wait.side_effect = [KeyboardInterrupt, -15]
        with mock.patch.object(verify.subprocess, "Popen", return_value=process), self.assertRaises(KeyboardInterrupt):
            self.runner.run("interrupted-tests", self.command("pass"))
        self.assertEqual(self.runner.checks[-1].status, "unavailable")
        self.assertEqual(self.runner.checks[-1].command, self.command("pass"))
        process.terminate.assert_called_once()

    def test_executed_test_counts_and_ignored_names_are_recorded(self):
        result = self.runner.run("tests", self.command("print('test desktop_crash ... ignored, needs display\\ntest result: ok. 2 passed; 0 failed; 1 ignored; 0 measured; 0 filtered out; finished in 0.1s')"))
        self.assertEqual(result.status, "passed")
        self.assertEqual(result.totals, {"passed": 2, "failed": 0, "ignored": 1})
        self.assertEqual(result.ignored_tests, ["desktop_crash"])

    def test_container_mount_requires_matching_read_only_repository(self):
        good = [{"Destination": "/source", "Source": str(self.root), "RW": False}]
        self.assertTrue(self.runner.matching_mount(json.dumps(good)))
        good[0]["RW"] = True
        self.assertFalse(self.runner.matching_mount(json.dumps(good)))
        self.assertFalse(self.runner.matching_mount("not json"))
        self.assertFalse(self.runner.matching_mount("{}"))
        self.assertFalse(self.runner.matching_mount("[1]"))
        good[0]["RW"] = False
        good.append({"Destination": "/work", "Source": str(self.root), "Type": "bind"})
        self.assertFalse(self.runner.matching_mount(json.dumps(good)))
        self.assertFalse(self.runner.matching_mount('[{"Destination":"/source","Source":"/different","RW":false}]'))

    def test_complete_linux_report_merges_without_losing_required_check_names(self):
        names = ["mirror-input-timestamps", "version-rustc", "version-cargo", "version-clippy", "version-rustfmt", "version-node", "version-clang", "runner-regressions", "native-media-inputs", "clippy", "tests", "crash-suite", "store-ci-gate", "native-build-helpers"]
        child = {"host": "linux", "native_only": True, "complete": True, "passed": True, "tools": {},
                 "checks": [verify.dataclasses.asdict(verify.Check(name, [], "passed", 0, f"/work/logs/{name}.log", 0)) for name in names]}

        def docker_check(name, command):
            log = self.runner.output / f"{name}.log"
            text = "linux" if name == "docker-platform" else ""
            if name == "docker-mounts":
                text = json.dumps([{"Destination": "/source", "Source": str(self.root), "RW": False}])
            if name == "linux-logs":
                destination = self.runner.output / "linux"
                destination.mkdir()
                (destination / "report.json").write_text(json.dumps(child))
            log.write_text(text)
            check = verify.Check(name, command, "passed", 0, str(log), 0)
            self.runner.checks.append(check)
            return check

        with mock.patch.object(self.runner, "probe", return_value=True), mock.patch.object(self.runner, "run", side_effect=docker_check):
            self.runner.linux("configured-container", "notoir")
        self.assertTrue(all(c.status == "passed" for c in self.runner.checks))
        self.assertEqual({c.name for c in self.runner.checks if c.name.startswith("linux-version")},
                         {"linux-" + name for name in names if name.startswith("version")})

    def test_linux_permission_tests_are_not_run_as_root(self):
        with mock.patch.object(verify.os, "geteuid", return_value=0, create=True), mock.patch.object(self.runner, "run") as run:
            self.runner.native("linux", True, False)
        self.assertEqual([call.args[0] for call in run.call_args_list], ["clippy"])
        check = next(c for c in self.runner.checks if c.name == "tests")
        self.assertEqual(check.status, "unavailable")
        self.assertIn("unprivileged", check.findings[0]["message"])

    def test_refresh_mirror_invalidates_backdated_inputs_without_touching_cache(self):
        source = self.root / "src/lib.rs"
        source.parent.mkdir()
        source.write_text("new source with an old timestamp")
        cached = self.root / "target/debug/cached-test"
        cached.parent.mkdir(parents=True)
        cached.write_text("old executable")
        for path in (source, cached):
            os.utime(path, (1_000_000_000, 1_000_000_000))
        external = self.root / "target/external"
        external.write_text("external")
        os.utime(external, (1_000_000_000, 1_000_000_000))
        if os.name != "nt":
            (source.parent / "external-link").symlink_to(external)
        verify.refresh_input_timestamps(self.root)
        self.assertEqual(source.read_text(), "new source with an old timestamp")
        self.assertGreater(source.stat().st_mtime_ns, cached.stat().st_mtime_ns)
        self.assertEqual(cached.stat().st_mtime_ns, 1_000_000_000_000_000_000)
        self.assertEqual(external.stat().st_mtime_ns, 1_000_000_000_000_000_000)

    def test_native_rejects_cached_binary_missing_current_checkpoint_tests(self):
        def run(name, command):
            log = self.runner.output / f"{name}.log"
            log.write_text("test old_checkpoint ... ok\ntest result: ok. 1 passed; 0 failed; 0 ignored\n")
            check = verify.Check(name, command, "passed", 0, str(log), 0)
            self.runner.checks.append(check)
            return check
        with mock.patch.object(self.runner, "run", side_effect=run):
            self.runner.native("macos", True, False)
        check = next(c for c in self.runner.checks if c.name == "tests")
        self.assertEqual(check.status, "failed")
        self.assertEqual(len(check.findings), 2)
        for regression in verify.CHECKPOINT_REGRESSIONS:
            self.assertTrue(any(regression in issue["message"] for issue in check.findings))

    def test_source_fingerprint_detects_edits_and_ignores_build_logs(self):
        subprocess.run(["git", "init", "--initial-branch=main"], cwd=self.root, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        (self.root / ".gitignore").write_text("/target\n/logs\n")
        source = self.root / "source.txt"
        source.write_text("before")
        before = verify.source_fingerprint(self.root)
        build = self.root / "target"
        build.mkdir()
        (build / "report.json").write_text("generated")
        self.assertEqual(verify.source_fingerprint(self.root), before)
        source.write_text("after")
        self.assertNotEqual(verify.source_fingerprint(self.root), before)

    def test_existing_output_directory_cannot_reuse_a_stale_report(self):
        with self.assertRaises(FileExistsError):
            verify.Runner(self.root, self.runner.output)


if __name__ == "__main__":
    unittest.main()
