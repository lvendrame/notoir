Look at [CLAUDE.md](CLAUDE.md)

## Required verification before committing and pushing

### Strict local verification gate

**Pushing is strictly forbidden until every required local verification has
completed successfully on the final changes, with zero unexpected warnings and errors.**

- CI is a final confirmation, never a debugging environment or a substitute for
  local reproduction and verification. Do not push speculative fixes, create
  verification-only commits on the remote, or trigger/rerun CI to discover whether
  an unverified change works.
- If a check for one of the host's required local platforms below is unavailable,
  stop and report the missing verification. An unavailable, pending, skipped, or
  failed required check does not satisfy the gate. Do not push to work around that
  gap. Platforms outside the host's local requirements do not block this gate.
- A previous or general instruction to "commit and push" does not waive this gate
  or authorize additional pushes and CI runs for debugging.
- Before any push, present the exact tool versions, commands, exit results,
  reviewed warnings/errors, existing ignored tests, and platform-specific results
  for the final changes. Keep the logs available for review. After a change made
  during verification, rerun the affected checks before considering the gate met.
- Test build/environment helpers locally with representative fixtures and failure
  cases before pushing. Syntax checks alone do not establish correct behavior;
  cover PATH collisions, multiple command matches, and checker version differences
  when relevant.

### Required local platforms

Determine the host operating system before verification:

| Host machine | Required local verification |
|---|---|
| macOS | macOS and Linux |
| Windows | Windows and Linux |
| Linux | Linux |

- On macOS, native Windows validation is not a prerequisite for committing or
  pushing. On Windows, native macOS validation is not a prerequisite.
- Linux checks may run in a local Linux VM or container with the required native
  libraries and display support. Cross-compilation alone does not replace
  executing the checks on a required platform.
- This matrix governs local verification. After a push, inspect all required CI
  jobs across macOS, Windows and Linux as specified below.

### Required checks

Use `python3 scripts/verify.py` to run these checks together and retain the full
logs, versions, exit results and findings in `target/verification/`. See
[local verification](docs/verification.md) for prerequisites and Linux container
selection. A failed, unavailable, interrupted or partial report does not pass
the gate; source changes during a run require a fresh verification run.


- Read `rust-toolchain.toml` and the affected CI workflows. Use the same Rust/Cargo
  version locally and in CI; a stale local `stable` installation is not equivalent.
  Match auxiliary checker versions too, and inspect successful job logs: zero exit
  status alone does not prove the absence of errors or warnings.
- Unexpected warnings and errors are unacceptable. Keep Cargo's `build.warnings = "deny"`
  and Clippy's `-D warnings` enabled. Fix diagnostics rather than suppressing them,
  filtering logs, or selecting an older compiler to avoid them. Check manifest,
  compiler, native-library, linker, and GitHub Action diagnostics.
- Retain complete raw logs for negative tests and explicit software rendering.
  Assert expected diagnostics separately by fixture, severity, source, message
  and occurrence count; every other warning/error fails verification. Expected
  fixture diagnostics are reported, never silently removed or globally ignored.
- Run `cargo fmt --all --check` and `cargo deny check`. On every required local
  platform in the host matrix, run
  `cargo clippy --locked --workspace --all-targets --keep-going -- -D warnings`,
  and `cargo test --locked --workspace --no-fail-fast`. Read the full outputs and
  report ignored tests and any checks that could not run. `--no-run` only verifies
  compilation and must never be reported as an executed test suite.
- Execute the native crash/relaunch fixtures on each required local platform with
  `scripts/crash-suite.py` (Linux uses `scripts/linux-display.sh`). The unified
  verifier includes these checks; their ordinary ignored status is not coverage.
- For required Windows checks, after native build or Windows environment changes,
  verify Microsoft `link.exe` is selected after all setup steps. Keep MSYS2
  `/usr/bin` out of the global PATH;
  execute Unix build tools inside their own shell. Validate native builds without
  a cache as well as with the cache, and check action runtime deprecations.
- After a push, inspect every required job on the exact pushed SHA, including
  Linux/macOS/Windows Clippy, tests and native crash suites, formatting, deny, and Windows packaging
  checks. Investigate failures from their logs, reproduce and fix them locally,
  and repeat the local verification gate before any further push or CI run.
  A green local run or a run from a different SHA does not establish CI success.
- State local and CI results separately. Do not claim completion or warning-free
  cross-platform validation while required jobs are pending, failed, or unverified.

### Verification container cleanup

- At the end of the task, collect all verification logs and reports, then remove
  Linux verification containers created exclusively for this task. This applies
  after successful, failed or interrupted verification; do not leave them running
  or stopped indefinitely. Keep the host-side logs available for review.
- Target containers by their exact known names or IDs. For this task, clean up
  `notoir-explorer-linux-check` and any temporary verification-only containers.
- Never stop, restart, remove or otherwise modify backend Compose containers.
  Do not restart the Docker engine, prune shared resources or remove unrelated
  containers, images or volumes without explicit user authorization.
- If Docker is unavailable and cleanup cannot complete, report the exact
  containers still requiring cleanup. Do not claim they were removed.
