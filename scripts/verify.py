#!/usr/bin/env python3
"""Run the local AGENTS.md gate and retain complete logs and a combined report."""
from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import time
import tomllib
import uuid

ROOT = Path(__file__).resolve().parents[1]
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
DIAGNOSTIC = re.compile(
    r"(?:^|\s)(?:warning|error)(?:\[[^]]+\])?:|\b(?:WARN|ERROR|CRITICAL)\b|"
    r"\bwarning LNK\d+|No accelerated colorspace conversion|"
    r"Could not update timestamps for discarded samples|##\[warning\]"
)
CHECKPOINT_REGRESSIONS = ("scratchpad_checkpoint_rejects_uncommitted_atomic_temporary_files",
                          "recovery_checkpoint_requires_committed_metadata_and_manifest")


def executables(name: str, search_path: str | None = None, windows: bool | None = None,
                pathext: str | None = None) -> list[str]:
    """Record all executable matches; never silently bypass a shadowing tool."""
    windows = os.name == "nt" if windows is None else windows
    extensions = [""]
    if windows and not Path(name).suffix:
        extensions = (pathext or os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD")).split(";")
    matches = []
    for directory in (search_path if search_path is not None else os.environ.get("PATH", "")).split(os.pathsep):
        if not directory:
            continue
        for extension in extensions:
            candidate = Path(directory) / (name + extension)
            if candidate.is_file() and (windows or os.access(candidate, os.X_OK)):
                resolved = str(candidate.absolute())
                if resolved not in matches:
                    matches.append(resolved)
    return matches


def findings(text: str) -> list[dict]:
    return [{"line": i, "message": ANSI.sub("", line)}
            for i, line in enumerate(text.splitlines(), 1)
            if DIAGNOSTIC.search(ANSI.sub("", line))]


def source_fingerprint(root: Path) -> str:
    listing = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
                             cwd=root, check=True, stdout=subprocess.PIPE).stdout
    digest = hashlib.sha256()
    for name in sorted(set(listing.split(b"\0")) - {b""}):
        path = root / os.fsdecode(name)
        digest.update(name + b"\0")
        if path.is_symlink():
            digest.update(b"L" + os.fsencode(os.readlink(path)))
        elif path.is_file():
            digest.update(b"F" + str(path.stat().st_mode & 0o777).encode() + b"\0" + path.read_bytes())
        else:
            digest.update(b"<deleted>")
    return digest.hexdigest()


def refresh_input_timestamps(root: Path) -> int:
    """Make mirrored inputs newer than cached builds, even after backdated edits.

    rsync preserves source mtimes. Cargo can otherwise consider an old binary
    fresh when changed content arrives with an older timestamp than that binary.
    This operates only in the disposable Linux mirror, never the host checkout.
    """
    count = 0
    for directory, dirs, files in os.walk(root, followlinks=False):
        if Path(directory) == root:
            dirs[:] = [name for name in dirs if name not in {"target", ".git", ".aws", ".codex", ".agents"}]
        dirs[:] = [name for name in dirs if name != "__pycache__"]
        for name in files:
            path = Path(directory) / name
            if path.is_file() and not path.is_symlink():
                os.utime(path, None)
                count += 1
    return count


@dataclasses.dataclass
class Check:
    name: str
    command: list[str]
    status: str
    exit_code: int | None
    log: str
    seconds: float
    findings: list[dict] = dataclasses.field(default_factory=list)
    ignored_tests: list[str] = dataclasses.field(default_factory=list)
    totals: dict = dataclasses.field(default_factory=dict)
    expected_diagnostics: list[dict] = dataclasses.field(default_factory=list)


class Runner:
    def __init__(self, root: Path, output: Path, jobs: int = 1):
        self.root, self.output = root, output
        self.output.mkdir(parents=True, exist_ok=False)
        self.checks: list[Check] = []
        self.tools: dict = {}
        self.env = dict(os.environ, CARGO_BUILD_WARNINGS="deny", CARGO_BUILD_JOBS=str(jobs), PYTHONDONTWRITEBYTECODE="1")

    def unavailable(self, name: str, reason: str) -> Check:
        log = self.output / f"{name}.log"
        log.write_text(reason + "\n", encoding="utf-8")
        result = Check(name, [], "unavailable", None, str(log), 0,
                       [{"line": 1, "message": reason}])
        self.checks.append(result)
        print(f"UNAVAILABLE {name}: {reason}", flush=True)
        return result

    def run(self, name: str, command: list[str]) -> Check:
        print(f"RUN {name}: {subprocess.list2cmdline(command)}", flush=True)
        log = self.output / f"{name}.log"
        started = time.monotonic()
        try:
            # No shell, no diagnostic filtering: stdout and stderr are retained verbatim.
            with log.open("wb") as stream:
                process = subprocess.Popen(command, cwd=self.root, env=self.env,
                                           stdout=stream, stderr=subprocess.STDOUT)
                try:
                    code = process.wait()
                except KeyboardInterrupt:
                    process.terminate()
                    code = process.wait()
                    self.checks.append(Check(name, command, "unavailable", code, str(log),
                                             round(time.monotonic() - started, 3),
                                             [{"line": 1, "message": "Check interrupted before completion."}]))
                    raise
            text = log.read_text(encoding="utf-8", errors="replace")
            issues = findings(text)
            ignored = re.findall(r"^test (.+?) \.\.\. ignored.*$", ANSI.sub("", text), re.M)
            totals = re.findall(r"test result: (?:ok|FAILED)\. (\d+) passed; (\d+) failed; (\d+) ignored", text)
            summary = dict(zip(["passed", "failed", "ignored"],
                               [sum(int(row[i]) for row in totals) for i in range(3)])) if totals else {}
            if summary.get("failed", 0):
                issues.append({"line": 1, "message": f"Test output reports {summary['failed']} failures, regardless of command exit status."})
            if name == "tests" and code == 0 and not summary.get("passed", 0):
                issues.append({"line": 1, "message": "No executed tests found; compilation alone does not satisfy the gate."})
            result = Check(name, command, "passed" if code == 0 and not issues else "failed",
                           code, str(log), round(time.monotonic() - started, 3), issues, ignored, summary)
        except OSError as error:
            log.write_text(str(error) + "\n", encoding="utf-8")
            result = Check(name, command, "unavailable", None, str(log),
                           round(time.monotonic() - started, 3), [{"line": 1, "message": str(error)}])
        self.checks.append(result)
        print(f"{result.status.upper()} {name} ({result.seconds:.1f}s); log: {log}", flush=True)
        return result

    def probe(self, name: str, command: list[str], expected: str | None = None) -> bool:
        self.tools[name] = {"command": command, "path_matches": executables(command[0])}
        check = self.run(f"version-{name}", command)
        text = Path(check.log).read_text(encoding="utf-8", errors="replace")
        self.tools[name]["output"] = text.strip()
        if check.status == "passed" and expected and not re.search(expected, text):
            check.status = "failed"
            check.findings.append({"line": 1, "message": f"Version mismatch: expected {expected!r}; got {text.strip()!r}"})
            print(f"FAILED version-{name}: expected version does not match", flush=True)
        return check.status == "passed"

    def native(self, host: str, rust_ok: bool, node_ok: bool):
        if rust_ok:
            self.run("clippy", ["cargo", "clippy", "--locked", "--workspace", "--all-targets", "--keep-going", "--", "-D", "warnings"])
            if host == "linux" and os.geteuid() == 0:
                self.unavailable("tests", "Linux permission regressions require an unprivileged user; root bypasses the permissions being tested.")
                self.unavailable("crash-suite", "Native crash tests require the unprivileged Linux verification environment.")
            else:
                workspace = self.run("tests", ["cargo", "test", "--locked", "--workspace", "--no-fail-fast"])
                text = Path(workspace.log).read_text(encoding="utf-8", errors="replace")
                for regression in CHECKPOINT_REGRESSIONS:
                    if not re.search(r"^test " + re.escape(regression) + r" \.\.\. ok$", ANSI.sub("", text), re.M):
                        workspace.status = "failed"
                        workspace.findings.append({"line": 1, "message": f"Required checkpoint regression did not execute: {regression}; reject stale or incomplete test binaries."})
                crash = [sys.executable, "scripts/crash-suite.py", "--output", str(self.output / "crash")]
                if host == "linux":
                    crash.append("--software-renderer")
                    crash = ["bash", "scripts/linux-display.sh"] + crash
                result = self.run("crash-suite", crash)
                try:
                    report = json.loads((self.output / "crash/report.json").read_text())
                    result.expected_diagnostics = [dict(event, case=case["case"], log=case["log"])
                                                   for case in report["cases"]
                                                   for event in case["expected_diagnostics"]]
                    passed = sum(case["passed"] for case in report["cases"])
                    result.totals = {"passed": passed, "failed": len(report["cases"]) - passed, "ignored": 0}
                    if not report["passed"] or passed != 3:
                        result.status = "failed"
                        result.findings.append({"line": 1, "message": "Native crash report did not establish all three executed scenarios."})
                except (OSError, ValueError, KeyError, TypeError) as error:
                    result.status = "failed"
                    result.findings.append({"line": 1, "message": f"Missing or invalid native crash report: {error}"})
        else:
            self.unavailable("clippy", "Required toolchain/native preflight failed; refusing an unverified build.")
            self.unavailable("tests", "Required toolchain/native preflight failed; required tests did not run.")
            self.unavailable("crash-suite", "Required toolchain/native preflight failed; native crash tests did not run.")
        if node_ok and rust_ok:
            self.run("store-ci-gate", ["node", "--test", "scripts/tests/store-ci-gate.test.cjs"])
            if host == "windows":
                for filename in ["store-client", "windows-signing", "msix", "msvc-environment"]:
                    self.run(filename, ["pwsh", "-NoProfile", "-File", f"scripts/tests/{filename}.Tests.ps1"])
                self.run("store-policy", ["cargo", "test", "--locked", "-p", "notoir", "--features", "microsoft-store", "--test", "microsoft_store"])
            else:
                self.run("native-build-helpers", ["node", "--test", "scripts/tests/native-build-failures.test.cjs"])
        else:
            self.unavailable("native-build-helpers", "Required Node/Rust versions are unavailable; native helper regressions did not run.")

    def linux(self, container: str | None, user: str | None = None):
        if not self.probe("docker", ["docker", "--version"]):
            self.unavailable("linux", "Docker is required for Linux checks on this host.")
            return
        mode = self.run("docker-platform", ["docker", "info", "--format", "{{.OSType}}"])
        if mode.status != "passed" or Path(mode.log).read_text().strip() != "linux":
            self.unavailable("linux", "Docker must be running in Linux container mode.")
            return
        if not container:
            inventory = self.run("docker-containers", ["docker", "ps", "-q"])
            if inventory.status != "passed":
                self.unavailable("linux", "Could not discover a Linux verification container.")
                return
            candidates = []
            for number, ident in enumerate(Path(inventory.log).read_text().split()):
                check = self.run(f"docker-mounts-{number}", ["docker", "inspect", "--format", "{{json .Mounts}}", ident])
                if check.status == "passed" and self.matching_mount(Path(check.log).read_text()):
                    candidates.append(ident)
            if len(candidates) != 1:
                self.unavailable("linux", f"Found {len(candidates)} configured containers for this repository. Pass --linux-container NAME; mount the repository read-only at /source and configure /work/target/native/media-env.sh.")
                return
            container = candidates[0]
        else:
            check = self.run("docker-mounts", ["docker", "inspect", "--format", "{{json .Mounts}}", container])
            if check.status != "passed" or not self.matching_mount(Path(check.log).read_text()):
                self.unavailable("linux", "The selected container needs this repository read-only at /source and a disposable /work without host bind mounts.")
                return
        if not user:
            identity = self.run("docker-user", ["docker", "inspect", "--format", "{{.Config.User}}", container])
            if identity.status != "passed":
                self.unavailable("linux", "Could not determine the container's verification user.")
                return
            configured = Path(identity.log).read_text().strip()
            user = configured if configured not in ("", "root", "0", "0:0") else "notoir"
        run_id = self.output.name
        destination = f"/work/target/verification/{run_id}/native"
        # Fixed shell program; repository paths and container names remain separate argv values.
        script = '''set -euo pipefail
mkdir -p /work
rsync -a --no-owner --no-group --delete --exclude=target --exclude=.git --exclude=.aws --exclude=.codex --exclude=.agents /source/ /work/
cd /work
source target/native/media-env.sh
export PATH=/opt/notoir-verify/bin:/opt/node24/bin:$PATH
export HOME=$(getent passwd "$(id -u)" | cut -d: -f6)
export XDG_RUNTIME_DIR=/tmp/notoir-verify-runtime-$(id -u) LIBGL_ALWAYS_SOFTWARE=1 WGPU_BACKEND=vulkan
mkdir -p "$XDG_RUNTIME_DIR"
chmod 700 "$XDG_RUNTIME_DIR"
exec xvfb-run -a python3 scripts/verify.py --native-only --refresh-input-timestamps --jobs "$1" --output "$2"
'''
        execution = self.run("linux-execution", ["docker", "exec", "--user", user, container, "bash", "-c", script, "notoir-verify", self.env["CARGO_BUILD_JOBS"], destination])
        copied = self.run("linux-logs", [sys.executable, "scripts/collect-linux-logs.py", container, destination, str(self.output / "linux")])
        if copied.status != "passed":
            self.unavailable("linux", "Linux logs/report could not be collected; required verification is incomplete.")
            return
        try:
            child = json.loads((self.output / "linux" / "report.json").read_text())
            if child.get("host") != "linux" or not child.get("native_only"):
                raise ValueError("Unexpected Linux report scope")
            self.tools["linux"] = child["tools"]
            for item in child["checks"]:
                data = dict(item)
                data["name"] = "linux-" + data["name"]
                data["log"] = str(self.output / "linux" / Path(data["log"]).name)
                data["expected_diagnostics"] = [dict(event, log=str(self.output / "linux/crash" / Path(event["log"]).name))
                                                for event in data.get("expected_diagnostics", [])]
                self.checks.append(Check(**data))
            required = {"mirror-input-timestamps", "version-rustc", "version-cargo", "version-clippy", "version-rustfmt", "version-node", "version-clang", "runner-regressions", "native-media-inputs", "clippy", "tests", "crash-suite", "store-ci-gate", "native-build-helpers"}
            present = {c["name"] for c in child["checks"]}
            if not child.get("complete") or not child.get("passed") or execution.exit_code != 0 or not required <= present:
                self.unavailable("linux-complete", "Linux verification did not complete successfully; see individual Linux checks.")
        except (OSError, ValueError, KeyError, TypeError) as error:
            self.unavailable("linux-report", f"Invalid or incomplete Linux report: {error}")

    def matching_mount(self, text: str) -> bool:
        try:
            mounts = json.loads(text)
            if not isinstance(mounts, list) or not all(isinstance(m, dict) for m in mounts):
                return False
            # /work is a disposable mirror; never delete files in a host bind mount.
            if any(m.get("Type") == "bind" and
                   (m.get("Destination") == "/work" or m.get("Destination", "").startswith("/work/"))
                   for m in mounts):
                return False
            return any(m.get("Destination") == "/source" and not m.get("RW", True)
                       and os.path.normcase(os.path.normpath(m.get("Source", ""))) == os.path.normcase(str(self.root))
                       for m in mounts)
        except (ValueError, TypeError):
            return False

    def report(self, host: str, native_only: bool, complete: bool, fingerprint: str | None):
        passed = complete and bool(self.checks) and all(c.status == "passed" for c in self.checks)
        payload = {"host": host, "native_only": native_only, "complete": complete,
                   "passed": passed, "push_gate_passed": passed and not native_only,
                   "source_fingerprint": fingerprint, "tools": self.tools,
                   "checks": [dataclasses.asdict(c) for c in self.checks]}
        (self.output / "report.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        lines = ["# Local verification", "", f"Host: {host}. Scope: {'native component only' if native_only else 'full local platform matrix'}.",
                 f"Result: {'PASSED' if passed else 'FAILED / INCOMPLETE'}. Push gate: {'passed' if payload['push_gate_passed'] else 'not established'}.", "",
                 "| Check | Result | Exit | Log |", "|---|---|---:|---|"]
        for check in self.checks:
            relative = os.path.relpath(check.log, self.output).replace(os.sep, "/")
            lines.append(f"| {check.name} | {check.status} | {check.exit_code} | [{relative}]({relative}) |")
        lines.extend(["", "## Findings", ""])
        for check in self.checks:
            for issue in check.findings:
                lines.append(f"- {check.name}, line {issue['line']}: {issue['message']}")
            if check.exit_code not in (None, 0) and not check.findings:
                lines.append(f"- {check.name}: exit {check.exit_code}; inspect the complete log.")
            if check.totals:
                lines.append(f"- {check.name}: {check.totals}")
            if check.ignored_tests:
                lines.append(f"- {check.name} ignored tests: " + ", ".join(check.ignored_tests))
            if check.expected_diagnostics:
                lines.append(f"- {check.name}: {len(check.expected_diagnostics)} explicitly asserted fixture diagnostics; full details in report.json and crash/report.json.")
        lines.extend(["", "## Tool versions and PATH matches", "", "```json", json.dumps(self.tools, indent=2), "```", ""])
        (self.output / "report.md").write_text("\n".join(lines), encoding="utf-8")
        return 0 if passed else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--linux-container", help="Configured Linux container; otherwise discover a unique matching /source mount")
    parser.add_argument("--linux-user", help="Unprivileged container user; defaults to configured USER or 'notoir'")
    parser.add_argument("--cargo-deny", help="Explicit cargo-deny executable (must match scripts/verification.json)")
    parser.add_argument("--jobs", type=int, default=1, help="Cargo build jobs per platform; default 1 avoids parallel linker OOM")
    parser.add_argument("--native-only", action="store_true", help="Run one native component; never establishes the full push gate")
    parser.add_argument("--refresh-input-timestamps", action="store_true", help="Internal: invalidate stale Cargo inputs in a disposable Linux mirror")
    args = parser.parse_args(argv)
    if args.jobs < 1:
        parser.error("--jobs must be positive")
    host = {"Darwin": "macos", "Windows": "windows", "Linux": "linux"}.get(platform.system(), "unsupported")
    if args.refresh_input_timestamps and (not args.native_only or host != "linux"):
        parser.error("--refresh-input-timestamps is only valid for the native Linux mirror component")
    output = (args.output or ROOT / "target/verification" / (dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:8])).resolve()
    if ROOT in output.parents and ROOT / "target" not in output.parents:
        parser.error("--output must be under target/ or outside the repository so logs do not change the checked source")
    runner = Runner(ROOT, output, args.jobs)
    print(f"Verification logs: {output}", flush=True)
    complete, fingerprint = False, None
    try:
        if args.refresh_input_timestamps:
            runner.run("mirror-input-timestamps", [sys.executable, "-c",
                       "from pathlib import Path; from scripts.verify import refresh_input_timestamps; "
                       "print('Refreshed mirror inputs:', refresh_input_timestamps(Path.cwd()))"])
        config = json.loads((ROOT / "scripts/verification.json").read_text())
        rust = tomllib.loads((ROOT / "rust-toolchain.toml").read_text())["toolchain"]["channel"]
        if host == "unsupported":
            runner.unavailable("host", "Unsupported host operating system")
            return runner.report(host, args.native_only, False, None)
        if not args.native_only:
            fingerprint = source_fingerprint(ROOT)
        version = re.escape(rust)
        rust_ok = runner.probe("rustc", ["rustc", "--version"], rf"^rustc {version}\s")
        rust_ok = runner.probe("cargo", ["cargo", "--version"], rf"^cargo {version}\s") and rust_ok
        minor = rust.split(".")[1]
        rust_ok = runner.probe("clippy", ["cargo", "clippy", "--version"], rf"^clippy 0\.1\.{minor}\s") and rust_ok
        rust_revision = re.search(r"\(([0-9a-f]+) ", runner.tools["rustc"]["output"])
        fmt_ok = runner.probe("rustfmt", ["cargo", "fmt", "--version"],
                              r"\(" + rust_revision[1] if rust_revision else r"^rustfmt ")
        node_ok = runner.probe("node", ["node", "--version"], rf"^v{re.escape(config['node'])}\s*$")
        runner.probe("clang", ["clang", "--version"])
        if host == "linux":
            runner.probe("cc", ["cc", "--version"])
            linker = "ld.lld" if executables("ld.lld") else "ld"
            runner.probe("linker", [linker, "--version"])
        runner.run("runner-regressions", [sys.executable, "-m", "unittest", "discover", "-s", "scripts/tests", "-p", "test_*.py", "-v"])
        if host == "windows":
            rust_ok = runner.probe("msvc-linker", ["link.exe", "/?"], r"Microsoft.*Linker") and rust_ok
            compiler = runner.env.get("CC_x86_64_pc_windows_msvc")
            if not compiler:
                matches = executables("clang-cl.exe")
                compiler = matches[0] if matches else "clang-cl.exe"
            compatible = runner.probe("windows-c-compiler", [compiler, "--version"],
                                      r"(?s)^clang version \d+\..*Target: x86_64-pc-windows-msvc(?:\r?\n|$)")
            rust_ok = compatible and rust_ok
            if compatible:
                runner.env["CC_x86_64_pc_windows_msvc"] = compiler
            if any("msys" in p.lower() and p.replace("\\", "/").rstrip("/").lower().endswith("/usr/bin") for p in os.environ.get("PATH", "").split(os.pathsep)):
                runner.unavailable("windows-path", "MSYS2 /usr/bin must not be on the global PATH.")
                rust_ok = False
        if not args.native_only:
            if rust_ok and fmt_ok:
                runner.run("format", ["cargo", "fmt", "--all", "--check"])
            else:
                runner.unavailable("format", "Pinned Rust/rustfmt is unavailable.")
            deny = [args.cargo_deny] if args.cargo_deny else ["cargo", "deny"]
            if runner.probe("cargo-deny", deny + ["--version"], rf"^cargo-deny {re.escape(config['cargo_deny'])}\s*$"):
                runner.run("deny", deny + ["check", "--deny", "warnings"])
            else:
                runner.unavailable("deny", "Install the CI-matched cargo-deny version or pass --cargo-deny PATH.")
        media_prefix = runner.env.get("FFMPEG_DIR")
        if media_prefix and Path(media_prefix).resolve().is_relative_to((ROOT / "target/native").resolve()):
            media = runner.run("native-media-inputs", [sys.executable, "scripts/verify-media-runtime.py", "--prefix", media_prefix])
            rust_ok = media.status == "passed" and rust_ok
        runner.native(host, rust_ok, node_ok)
        if not args.native_only and host in ("macos", "windows"):
            runner.linux(args.linux_container, args.linux_user)
        if not args.native_only and source_fingerprint(ROOT) != fingerprint:
            runner.unavailable("source-consistency", "Source files changed during verification. Rerun on the final changes.")
        complete = True
    except KeyboardInterrupt:
        runner.unavailable("interrupted", "Verification interrupted; unfinished checks do not satisfy the gate.")
    except Exception as error:
        runner.unavailable("runner-error", f"{type(error).__name__}: {error}")
    code = runner.report(host, args.native_only, complete, fingerprint)
    print(f"Report: {output / 'report.md'}", flush=True)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
