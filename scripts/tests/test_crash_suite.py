"""Expected fixture diagnostics never waive unknown native/compiler diagnostics."""
import importlib.util
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import os
import shutil
import subprocess
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
SPEC = importlib.util.spec_from_file_location("crash_suite", Path(__file__).resolve().parents[1] / "crash-suite.py")
crash = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(crash)


def event(target, level, message):
    return json.dumps(dict(target=target, level=level, fields=dict(message=message)))


class CrashDiagnosticsTests(unittest.TestCase):
    def test_cached_artifact_parent_runs_all_cases(self):
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary) / "crash-artifacts"
            parent.mkdir()
            old = parent / "old.log"
            old.write_text("previous run")
            old.unlink()  # Rust cache cleanup removes files but leaves directories.
            def run(case, directory, *args):
                log = directory / f"{case}.log"
                log.write_text("fresh fixture output")
                return dict(case=case, log=str(log), exit_code=0, passed=True,
                            expected_diagnostics=[], unexpected_diagnostics=[])
            for attempt in (1, 2):
                output = parent / f"123-{attempt}"
                with mock.patch.object(crash, "run_case", side_effect=run) as cases, contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(crash.main(["--output", str(output)]), 0)
                self.assertEqual(cases.call_count, 3)
                self.assertTrue(json.loads((output / "report.json").read_text())["passed"])
            self.assertTrue((parent / "123-1/report.json").is_file())

    def test_cached_results_are_never_overwritten(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            old = output / "report.json"
            old.write_text("previous results")
            with mock.patch.object(crash, "run_case") as cases, self.assertRaises(FileExistsError):
                crash.main(["--output", str(output)])
            cases.assert_not_called()
            self.assertEqual(old.read_text(), "previous results")

    def corruption(self):
        return event("notoir_storage::state_db", "ERROR", crash.CORRUPTION)

    def cpu(self, backend="Vulkan"):
        return event("egui_wgpu", "WARN", crash.CPU + f"backend: {backend}, device_type: Cpu, name: fixture")

    def test_corruption_is_required_exactly_once_and_only_in_its_fixture(self):
        for text, case, passed in [(self.corruption(), crash.CASES[0], True),
                                   ("", crash.CASES[0], False),
                                   (self.corruption() + "\n" + self.corruption(), crash.CASES[0], False),
                                   (self.corruption(), crash.CASES[1], False)]:
            with self.subTest(text=text, case=case):
                self.assertEqual(not crash.classify(text, case, False, "Metal")["unexpected_diagnostics"], passed)

    def test_software_diagnostic_requires_explicit_mode_backend_and_launch_count(self):
        for software, backend, count, passed in [(True, "Vulkan", 2, True),
                                               (False, "Vulkan", 2, False),
                                               (True, "Dx12", 2, False),
                                               (True, "Vulkan", 1, False),
                                               (True, "Vulkan", 3, False)]:
            with self.subTest(software=software, backend=backend, count=count):
                report = crash.classify("\n".join([self.cpu()] * count), crash.CASES[1], software, backend)
                self.assertEqual(not report["unexpected_diagnostics"], passed)

    def test_unknown_and_malformed_diagnostics_are_never_accepted(self):
        for text in ["warning: compiler fixture", "ERROR native loader", "WARN [1, 2]",
                     event("another_source", "ERROR", crash.CORRUPTION),
                     event("egui_wgpu", "ERROR", crash.CPU + "backend: Vulkan, device_type: Cpu, name: fixture"),
                     self.cpu().replace("fixture", "fixture changed") + "\nwarning: another issue"]:
            with self.subTest(text=text):
                self.assertTrue(crash.classify(text, crash.CASES[1], True, "Vulkan")["unexpected_diagnostics"])

    def test_libtest_prefix_and_ansi_preserve_diagnostic_evidence(self):
        text = "\x1b[32mtest corrupt ... " + self.corruption() + "\x1b[0m"
        result = crash.classify(text, crash.CASES[0], False, "Metal")
        self.assertFalse(result["unexpected_diagnostics"])
        self.assertIn(crash.CORRUPTION, result["expected_diagnostics"][0]["message"])

    def test_zero_executed_tests_and_nonzero_exit_cannot_pass(self):
        for code, text in [(0, "test result: ok. 0 passed; 0 failed; 0 ignored"),
                           (7, "test result: ok. 1 passed; 0 failed; 0 ignored")]:
            with tempfile.TemporaryDirectory() as directory:
                def process(*args, **kwargs):
                    kwargs["stdout"].write(text.encode())
                    return mock.Mock(returncode=code)
                with mock.patch.object(crash.subprocess, "run", side_effect=process):
                    report = crash.run_case(crash.CASES[1], Path(directory), False, "Metal", {})
                self.assertFalse(report["passed"])
                self.assertEqual(Path(report["log"]).read_text(), text)

    def test_unexpected_zero_exit_diagnostic_fails_and_raw_log_is_unchanged(self):
        text = "test result: ok. 1 passed; 0 failed; 0 ignored\nwarning: unexpected\n"
        with tempfile.TemporaryDirectory() as directory:
            def process(*args, **kwargs):
                kwargs["stdout"].write(text.encode())
                return mock.Mock(returncode=0)
            with mock.patch.object(crash.subprocess, "run", side_effect=process):
                report = crash.run_case(crash.CASES[1], Path(directory), False, "Metal", {})
            self.assertFalse(report["passed"])
            self.assertEqual(Path(report["log"]).read_text(), text)


@unittest.skipIf(os.name == "nt", "Linux display wrapper uses Bash")
class DisplayEnvironmentTests(unittest.TestCase):
    def run_display(self, directory, command):
        (directory / "lvp_icd.json").write_text("{}")
        env = dict(os.environ, PATH=str(directory) + os.pathsep + "/usr/bin:/bin",
                   NOTOIR_VULKAN_ICD_DIR=str(directory))
        return subprocess.run(["bash", str(crash.ROOT / "scripts/linux-display.sh"), "--inside"] + command,
                              env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    def tool(self, directory, name, body):
        path = directory / name
        path.write_text("#!/bin/bash\n" + body + "\n")
        path.chmod(0o755)

    def test_ready_desktop_preserves_child_arguments_and_exit_status(self):
        with tempfile.TemporaryDirectory(prefix="notoir display ") as temporary:
            directory = Path(temporary)
            self.tool(directory, "xsettingsd", "exec sleep 60")
            self.tool(directory, "xwininfo", "echo xsettingsd")
            result = self.run_display(directory, ["bash", "-c", 'printf "%s" "$1"; exit 7', "fixture", "argument with spaces"])
            self.assertEqual(result.returncode, 7, result.stdout)
            self.assertEqual(result.stdout, "argument with spaces")

    def test_dead_settings_service_never_runs_child(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self.tool(directory, "xsettingsd", "exit 1")
            self.tool(directory, "xwininfo", "echo waiting")
            result = self.run_display(directory, ["echo", "CHILD RAN"])
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("CHILD RAN", result.stdout)

    def test_missing_or_ambiguous_cpu_driver_never_runs_child(self):
        for names in ([], ["lvp_icd.a.json", "lvp_icd.b.json"]):
            with tempfile.TemporaryDirectory() as temporary:
                directory = Path(temporary)
                for name in names:
                    (directory / name).write_text("{}")
                result = subprocess.run(["bash", str(crash.ROOT / "scripts/linux-display.sh"),
                                         "--inside", "echo", "CHILD RAN"],
                                        env=dict(os.environ, NOTOIR_VULKAN_ICD_DIR=str(directory)),
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("CHILD RAN", result.stdout)
                self.assertIn("exactly one Mesa lavapipe", result.stdout)

    def test_cpu_manifest_is_selected_even_with_unavailable_hardware_manifests(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self.tool(directory, "xsettingsd", "exec sleep 60")
            self.tool(directory, "xwininfo", "echo xsettingsd")
            (directory / "intel_icd.json").write_text('{"library_path":"unavailable"}')
            result = self.run_display(directory, ["bash", "-c", '[[ "$VK_DRIVER_FILES" == "$1/lvp_icd.json" ]]',
                                                   "fixture", str(directory)])
            self.assertEqual(result.returncode, 0, result.stdout)

    def test_missing_display_prerequisite_is_reported(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / "lvp_icd.json").write_text("{}")
            # An isolated PATH makes absence deterministic on Linux developer desktops.
            for name in ("bash", "grep", "xwininfo"):
                if name == "xwininfo":
                    self.tool(directory, name, "echo unused")
                else:
                    (directory / name).symlink_to(shutil.which(name))
            result = subprocess.run([str(directory / "bash"), str(crash.ROOT / "scripts/linux-display.sh"),
                                     "--inside", "echo", "CHILD RAN"],
                                    env=dict(os.environ, PATH=str(directory), NOTOIR_VULKAN_ICD_DIR=str(directory)), text=True,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Missing display prerequisite: xsettingsd", result.stdout)
