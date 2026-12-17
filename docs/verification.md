# Local verification

Run the repository gate with one command (Python 3.11 or newer):

```sh
python3 scripts/verify.py
```

The runner checks formatting and dependency policy, validates tool versions, runs workspace Clippy and tests, and runs the native build helper regressions. On Windows it also runs the Windows packaging/policy regressions, selects an MSVC-compatible Clang-CL C compiler and verifies the selected Microsoft linker. macOS and Windows hosts require Linux checks in a configured local Docker container; Linux hosts require Linux checks only.

Each run creates a fresh `target/verification/<timestamp>-<id>/` directory containing:

- `report.md`: results, warnings/errors, ignored tests, tool versions and all PATH matches.
- `report.json`: the same results with commands, exit codes, durations and test totals.
- Complete, unfiltered logs for every command, including copied Linux logs.

Checks continue after independent failures so the report captures all inconsistencies. Exit status is nonzero for a failed or unavailable check, a version mismatch, warnings/errors even with a zero command exit, or source edits during verification. A compilation-only test build never satisfies the test gate. Existing ignored tests are reported explicitly.

## Prerequisites

Install the Rust toolchain from `rust-toolchain.toml`, Node and cargo-deny versions from `scripts/verification.json`, and the platform's native development libraries. The cargo-deny pin matches the checker bundled by CI's `EmbarkStudios/cargo-deny-action@v2`; review that pin whenever the action changes. Install LLVM/Clang-CL on Windows and expose `clang-cl.exe` on PATH. Use a Developer Command Prompt, with Microsoft `link.exe` selected and MSYS2 `/usr/bin` absent from the global PATH.

An explicitly installed checker can be selected without changing the global PATH:

```sh
python3 scripts/verify.py --cargo-deny /path/to/cargo-deny
```

For macOS/Windows, keep a Linux verification container running with:

- This repository mounted read-only at `/source`.
- A disposable writable `/work` directory or Docker volume, with no host bind mounts under `/work`.
- An unprivileged verification user owning `/work` and the Cargo cache. Root bypasses the file-permission tests and cannot satisfy the test gate. The runner uses the container’s configured `USER`, falling back to a `notoir` account; `--linux-user NAME` selects another account.
- Python 3.11+, the pinned Rust/Node versions, Clang, rsync, the GTK/ALSA/Wayland/font/Vulkan development/runtime dependencies, Xvfb and xauth.
- FFmpeg built using `scripts/build-media-runtime.sh`; `/work/target/native/media-env.sh` must exist. See [media development](media-development.md).
- Rust's `x86_64-pc-windows-msvc` cross-target for the helper's COFF linker fixtures. These fixtures do not execute Windows binaries.

The runner discovers a unique running container with the matching read-only `/source` mount. Select one explicitly when necessary:

```sh
python3 scripts/verify.py --linux-container notoir-verify-linux
```

It validates repository-native headers/source inputs before compilation, mirrors current sources, including deletions, into disposable `/work`, preserves the `target` cache, loads the media environment, and runs Linux checks under Xvfb. Node may be installed in `/opt/node24/bin` or on the container's normal PATH. A configured low-memory linker wrapper may live in `/opt/notoir-verify/bin`; the selected C driver and linker versions/PATH matches are recorded. Missing prerequisites are logged as unavailable and block the gate; the runner does not install tools or silently substitute platforms.

`--jobs 1` is the default to avoid parallel linker memory exhaustion in small VMs. `--output PATH` selects a fresh output directory under `target/` or outside the repository. `--native-only` is an internal component mode used by the container; its report never establishes the full push gate.

## Runner regressions

```sh
python3 -m unittest discover -s scripts/tests -p 'test_*.py' -v
```

Fixtures cover PATH shadowing/multiple matches, Windows executable extensions, checker version differences, zero-exit warnings, subprocess failures, missing tools, ignored/executed tests, compilation-only output, stale/partial reports, source changes, safe container mount selection, native cache cleanup/order, and missing/corrupt native inputs.

The runner neither commits nor pushes. Present its final report before pushing, then inspect every required CI job on the exact pushed SHA as required by `AGENTS.md`.
