#!/usr/bin/env python3
"""Execute native crash fixtures, retaining raw logs and asserting diagnostics."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import uuid

from verify import ANSI, ROOT, findings

CASES = ("corrupt_state_db_starts_fresh", "kill_with_scratchpad_then_relaunch",
         "kill_with_unsaved_edits_then_restore")
CORRUPTION = "state database unreadable; starting fresh"
CPU = "Software rasterizer detected - loss of performance expected. "
BACKENDS = {"Linux": ("vulkan", "Vulkan"), "Windows": ("dx12", "Dx12"), "Darwin": ("metal", "Metal")}


def classify(text: str, case: str, software: bool, backend: str) -> dict:
    expected, unexpected = [], []
    corruption_count = 0
    cpu_count = 0
    for diagnostic in findings(text):
        line = diagnostic["message"]
        # libtest can prefix the first event with "test NAME ... ".
        try:
            entry = json.loads(line[line.index("{"):])
        except (ValueError, TypeError):
            entry = {}
        if not isinstance(entry, dict):
            entry = {}
        fields = entry.get("fields", {})
        if not isinstance(fields, dict):
            fields = {}
        message = fields.get("message", "")
        target, level = entry.get("target"), entry.get("level")
        if (case == CASES[0] and target == "notoir_storage::state_db"
                and level == "ERROR" and message == CORRUPTION):
            corruption_count += 1
            expected.append(dict(diagnostic, reason="deliberately corrupt database fixture"))
        elif (software and target == "egui_wgpu" and level == "WARN"
              and isinstance(message, str)
              and message.startswith(CPU + f"backend: {backend}, device_type: Cpu, ")):
            cpu_count += 1
            expected.append(dict(diagnostic, reason="explicit software rendering environment"))
        else:
            unexpected.append(diagnostic)
    # Corrupt fixture launches once; the kill/relaunch fixtures launch twice.
    if corruption_count != (1 if case == CASES[0] else 0):
        unexpected.append({"message": "Corruption diagnostic count did not match the fixture."})
    if software and cpu_count != (1 if case == CASES[0] else 2):
        unexpected.append({"message": "Software adapter diagnostic count did not match application launches."})
    return {"expected_diagnostics": expected, "unexpected_diagnostics": unexpected}


def run_case(case: str, output: Path, software: bool, backend: str, env: dict) -> dict:
    command = ["cargo", "test", "--locked", "-p", "notoir", "--test", "crash", "--",
               case, "--exact", "--ignored", "--nocapture", "--test-threads=1"]
    log = output / f"{case}.log"
    with log.open("wb") as stream:
        try:
            code = subprocess.run(command, cwd=ROOT, env=env, stdout=stream,
                                  stderr=subprocess.STDOUT).returncode
        except OSError as error:
            stream.write(str(error).encode())
            code = 127
    text = log.read_text(encoding="utf-8", errors="replace")
    result = dict(case=case, command=command, exit_code=code, log=str(log),
                  **classify(text, case, software, backend))
    # A renamed/removed ignored fixture must not silently become a zero-test pass.
    result["passed"] = (code == 0 and not result["unexpected_diagnostics"] and
                        "test result: ok. 1 passed; 0 failed; 0 ignored" in ANSI.sub("", text))
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--software-renderer", action="store_true",
                        help="Assert the known CPU adapter diagnostic on every application launch")
    args = parser.parse_args(argv)
    backend_env, backend = BACKENDS[platform.system()]
    output = (args.output or ROOT / "target/crash-artifacts" / uuid.uuid4().hex[:12]).resolve()
    output.mkdir(parents=True, exist_ok=False)
    env = dict(os.environ, NOTOIR_LOG_FORMAT="json", WGPU_BACKEND=backend_env,
               CARGO_BUILD_WARNINGS="deny")
    results = []
    for case in CASES:
        result = run_case(case, output, args.software_renderer, backend, env)
        results.append(result)
        print(f"{'PASSED' if result['passed'] else 'FAILED'} {case}: exit {result['exit_code']}; "
              f"expected diagnostics {len(result['expected_diagnostics'])}; "
              f"unexpected diagnostics {len(result['unexpected_diagnostics'])}; log {result['log']}", flush=True)
    report = dict(passed=all(r["passed"] for r in results), backend=backend,
                  software_renderer=args.software_renderer, cases=results)
    (output / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"Native crash diagnostics report: {output / 'report.json'}", flush=True)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
