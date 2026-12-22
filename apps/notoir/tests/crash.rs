//! Crash suite (docs/specs/33 §Reliability): runs the real binary with a
//! temporary NOTOIR_HOME, scripts it through the test command channel
//! (`NOTOIR_TEST_COMMANDS=1` + `--command`), kills it with SIGKILL and
//! relaunches. Needs a display, so it is ignored by default:
//! `cargo test -p notoir --test crash -- --ignored`.

use std::cell::Cell;
use std::path::{Path, PathBuf};
use std::process::{Child, Command};
use std::time::{Duration, Instant};

use serde_json::{Value, json};

const TIMEOUT: Duration = Duration::from_secs(30);

struct App {
    home: PathBuf,
    child: Child,
    snapshots: Cell<u64>,
}

impl Drop for App {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

fn command(home: &Path) -> Command {
    let mut c = Command::new(env!("CARGO_BIN_EXE_notoir"));
    c.env("NOTOIR_HOME", home)
        .env("NOTOIR_TEST_COMMANDS", "1")
        .env("NOTOIR_LOG", "info");
    c
}

fn launch(home: &Path, args: &[&str]) -> App {
    // Exercise recovery without first-run UI or background update downloads.
    let settings = home.join("config/settings.toml");
    if !settings.exists() {
        std::fs::create_dir_all(settings.parent().unwrap()).unwrap();
        std::fs::write(&settings, "[update]\nmode = \"off\"\n").unwrap();
    }
    let child = command(home).args(args).spawn().expect("spawn notoir");
    let app = App {
        home: home.to_path_buf(),
        child,
        snapshots: Cell::new(0),
    };
    assert!(
        wait(TIMEOUT, || log(home)
            .lines()
            .filter_map(|line| serde_json::from_str::<Value>(line).ok())
            .any(|entry| {
                entry["fields"]["message"] == "test editor ready"
                    && entry["fields"]["pid"].as_u64() == Some(u64::from(app.child.id()))
            })),
        "editor did not render its first frame\n{}",
        log(home)
    );
    // The startup log precedes GPU/window creation. A reply from the actual
    // editor proves it has run a frame; the PID rejects stale relaunch state.
    wait_state(&app, "editor ready and session loaded", |state| {
        state["pid"].as_u64() == Some(u64::from(app.child.id()))
            && state["session_restoring"] == false
    });
    app
}

/// Sends commands to the running instance through a forwarded launch.
fn send(app: &App, id: &str, args: &str) {
    let mut child = command(&app.home)
        .args(["--command", id, "--args", args])
        .spawn()
        .expect("forward");
    let mut status = None;
    if !wait(TIMEOUT, || {
        status = child.try_wait().expect("forward status");
        status.is_some()
    }) {
        let _ = child.kill();
        let _ = child.wait();
        panic!("forwarded command {id} did not exit\n{}", log(&app.home));
    }
    assert!(status.unwrap().success(), "forwarded command {id} failed");
}

/// Recovery content and tab layout are separate asynchronous writes. Kill
/// only once the tab's owning window is recorded, so relaunch can find it.
fn wait_persisted_tab(app: &App, scratchpad: bool) -> notoir::session::TabSource {
    let mut persisted = None;
    assert!(
        wait(TIMEOUT, || {
            let manifest = notoir_storage::state_db::StateDb::open(&app.home.join("data/state.db"))
                .ok()
                .and_then(|(db, _)| {
                    db.load_session(notoir::application::MANIFEST_KEY)
                        .ok()
                        .flatten()
                })
                .and_then(|json| {
                    serde_json::from_str::<notoir::application::ApplicationSession>(&json).ok()
                });
            persisted = manifest.and_then(|session| {
                session
                    .windows
                    .into_iter()
                    .flat_map(|window| window.session.groups)
                    .flat_map(|group| group.tabs)
                    .find(|tab| {
                        if scratchpad {
                            matches!(tab.source, notoir::session::TabSource::Scratchpad { .. })
                        } else {
                            matches!(tab.source, notoir::session::TabSource::File { .. })
                        }
                    })
                    .map(|tab| tab.source)
            });
            persisted.is_some()
        }),
        "tab ownership was not persisted\n{}",
        log(&app.home)
    );
    persisted.expect("persisted tab")
}

fn committed_scratchpad_matches(home: &Path, id: &str, expected: &str) -> bool {
    notoir_storage::scratchpad::ScratchpadStore::new(home.join("data/scratchpads"))
        .read_content(id)
        .is_ok_and(|text| text == expected)
}

fn committed_file_recovery_matches(home: &Path, pid: u32, path: &Path, expected: &str) -> bool {
    use notoir_storage::recovery::{EntryKind, EntryMeta, Manifest, hash_label};
    let Ok(sessions) = std::fs::read_dir(home.join("data/recovery")) else {
        return false;
    };
    let canonical = std::fs::canonicalize(path).unwrap();
    sessions.flatten().any(|session| {
        let dir = session.path();
        let manifest = std::fs::read(dir.join("manifest.json"))
            .ok()
            .and_then(|bytes| serde_json::from_slice::<Manifest>(&bytes).ok());
        manifest.is_some_and(|manifest| {
            manifest.pid == pid
                && manifest.entries.iter().any(|id| {
                    let metadata = std::fs::read(dir.join("docs").join(format!("{id}.json")))
                        .ok()
                        .and_then(|bytes| serde_json::from_slice::<EntryMeta>(&bytes).ok());
                    metadata.is_some_and(|meta| {
                        meta.kind == EntryKind::File
                            && meta.path.as_deref().map(Path::new) == Some(canonical.as_path())
                            && meta.content_hash
                                == hash_label(notoir_storage::atomic::content_hash(
                                    expected.as_bytes(),
                                ))
                            && std::fs::read_to_string(dir.join("docs").join(format!("{id}.txt")))
                                .is_ok_and(|text| text == expected)
                    })
                })
        })
    })
}

#[test]
fn recovery_checkpoint_requires_committed_metadata_and_manifest() {
    use notoir_storage::recovery::{EntryMeta, RecoverySession};
    let dir = tempfile::tempdir().unwrap();
    let home = dir.path();
    let path = home.join("a.md");
    std::fs::write(&path, "original").unwrap();
    let mut session =
        RecoverySession::create(&home.join("data/recovery"), "test", None, 0).unwrap();
    let pid = std::process::id();
    // The content write completes before metadata and manifest are replaced.
    std::fs::write(session.dir().join("docs/entry.txt"), "edited original").unwrap();
    assert!(!committed_file_recovery_matches(
        home,
        pid,
        &path,
        "edited original"
    ));
    let meta: EntryMeta = serde_json::from_value(json!({
        "format": 1, "kind": "file", "path": std::fs::canonicalize(&path).unwrap(),
        "scratch_id": null, "title": "a.md", "revision": 1, "base_disk_hash": null,
        "base_disk_mtime_ms": null, "encoding": "utf-8", "bom": false,
        "line_ending": "lf", "language": "markdown", "snapshot_at_ms": 0
    }))
    .unwrap();
    session
        .write_entry("entry", meta, "edited original", 0)
        .unwrap();
    assert!(committed_file_recovery_matches(
        home,
        pid,
        &path,
        "edited original"
    ));
    assert!(!committed_file_recovery_matches(
        home,
        pid + 1,
        &path,
        "edited original"
    ));
    std::fs::remove_file(session.dir().join("docs/entry.json")).unwrap();
    assert!(!committed_file_recovery_matches(
        home,
        pid,
        &path,
        "edited original"
    ));
}

#[test]
fn scratchpad_checkpoint_rejects_uncommitted_atomic_temporary_files() {
    let dir = tempfile::tempdir().unwrap();
    let home = dir.path();
    let store = notoir_storage::scratchpad::ScratchpadStore::new(home.join("data/scratchpads"));
    let db = notoir_storage::state_db::StateDb::open_in_memory().unwrap();
    let row = store.create(&db, "Scratch 1", "markdown", 0).unwrap();
    let temporary = store
        .dir()
        .join(format!(".{}.txt.notoir-tmp-in-progress", row.scratch_id));
    std::fs::write(&temporary, "phone 555").unwrap();
    assert!(!committed_scratchpad_matches(
        home,
        &row.scratch_id,
        "phone 555"
    ));
    // Complete the atomic rename: only this committed filename is restorable.
    std::fs::rename(
        &temporary,
        store.dir().join(format!("{}.txt", row.scratch_id)),
    )
    .unwrap();
    assert!(committed_scratchpad_matches(
        home,
        &row.scratch_id,
        "phone 555"
    ));
}

fn snapshot(app: &App) -> Value {
    let sequence = app.snapshots.get();
    app.snapshots.set(sequence + 1);
    let output = app
        .home
        .join(format!("test-state-{}-{sequence}.json", app.child.id()));
    send(
        app,
        "test.ui",
        &json!({"op": "snapshot", "output": output}).to_string(),
    );
    let mut state = None;
    assert!(
        wait(TIMEOUT, || {
            state = std::fs::read(&output)
                .ok()
                .and_then(|bytes| serde_json::from_slice(&bytes).ok());
            state.is_some()
        }),
        "editor did not answer snapshot request\n{}",
        log(&app.home)
    );
    state.unwrap()
}

fn wait_state(app: &App, description: &str, mut ready: impl FnMut(&Value) -> bool) {
    let mut state = Value::Null;
    assert!(
        wait(TIMEOUT, || {
            state = snapshot(app);
            ready(&state)
        }),
        "timed out waiting for {description}\n{state:#}\n{}",
        log(&app.home)
    );
}

fn active_text(state: &Value) -> Option<&str> {
    state["documents"]
        .as_array()?
        .iter()
        .find(|doc| doc["id"] == state["active_document"])?["text"]
        .as_str()
}

fn log(home: &Path) -> String {
    std::fs::read_dir(home.join("logs"))
        .map(|rd| {
            rd.flatten()
                .filter_map(|e| std::fs::read_to_string(e.path()).ok())
                .collect::<Vec<_>>()
                .join("\n")
        })
        .unwrap_or_default()
}

fn wait(timeout: Duration, mut f: impl FnMut() -> bool) -> bool {
    let end = Instant::now() + timeout;
    while Instant::now() < end {
        if f() {
            return true;
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    false
}

fn recovery_texts(home: &Path) -> Vec<String> {
    fn walk(p: &Path, out: &mut Vec<String>) {
        if let Ok(rd) = std::fs::read_dir(p) {
            for e in rd.flatten() {
                let path = e.path();
                if path.is_dir() {
                    walk(&path, out);
                } else if path.extension().is_some_and(|x| x == "txt") {
                    out.push(std::fs::read_to_string(&path).unwrap_or_default());
                }
            }
        }
    }
    let mut out = Vec::new();
    walk(&home.join("data").join("recovery"), &mut out);
    out
}

fn kill(mut app: App) -> PathBuf {
    app.child.kill().expect("SIGKILL");
    let _ = app.child.wait();
    app.home.clone()
}

// Crash with unsaved files (spec 33 §Reliability).
#[test]
#[ignore = "spawns the real app (needs a display); run with --ignored"]
fn kill_with_unsaved_edits_then_restore() {
    let dir = tempfile::tempdir().unwrap();
    let home = dir.path().join("home");
    let file = dir.path().join("a.md");
    std::fs::write(&file, "original").unwrap();
    let app = launch(&home, &[file.to_str().unwrap()]);
    wait_state(&app, "file open before editing", |state| {
        active_text(state) == Some("original")
    });
    wait_persisted_tab(&app, false);
    send(&app, "editor.type", r#"{"text":"edited "}"#);
    wait_state(&app, "edit applied", |state| {
        active_text(state) == Some("edited original")
    });
    // The 1.5 s debounce writes the snapshot without any explicit flush.
    assert!(
        wait(TIMEOUT, || committed_file_recovery_matches(
            &home,
            app.child.id(),
            &file,
            "edited original"
        )),
        "snapshot written"
    );
    let home = kill(app);
    assert_eq!(std::fs::read_to_string(&file).unwrap(), "original");

    let app = launch(&home, &[]);
    wait_state(&app, "crash recovery offered", |state| {
        state["recovery_entries"].as_u64().unwrap_or(0) > 0
    });
    assert!(log(&home).contains("unsaved documents from a crashed session"));
    send(&app, "recovery.restoreAll", "{}");
    wait_state(&app, "recovered text before saving", |state| {
        active_text(state) == Some("edited original")
    });
    send(&app, "file.saveAll", "{}");
    assert!(wait(TIMEOUT, || std::fs::read_to_string(&file).unwrap()
        == "edited original"));
}

// Crash with Scratchpads.
#[test]
#[ignore = "spawns the real app (needs a display); run with --ignored"]
fn kill_with_scratchpad_then_relaunch() {
    let dir = tempfile::tempdir().unwrap();
    let home = dir.path().join("home");
    let app = launch(&home, &[]);
    send(&app, "file.newScratchpad", "{}");
    wait_state(&app, "Scratchpad created", |state| {
        active_text(state) == Some("")
    });
    let notoir::session::TabSource::Scratchpad { id } = wait_persisted_tab(&app, true) else {
        panic!("expected persisted scratchpad");
    };
    send(&app, "editor.type", r#"{"text":"phone 555"}"#);
    assert!(
        wait(TIMEOUT, || committed_scratchpad_matches(
            &home,
            &id,
            "phone 555"
        )),
        "Scratchpad was not persisted\n{}",
        log(&home)
    );
    let home = kill(app);
    assert!(
        committed_scratchpad_matches(&home, &id, "phone 555"),
        "committed scratchpad content was lost after killing the process"
    );
    let app = launch(&home, &[]);
    wait_state(&app, "Scratchpad restored", |state| {
        active_text(state) == Some("phone 555")
    });
    assert!(!log(&home).contains("panicked"));
}

// Corrupt state.db: starts fresh, keeps the corrupt file, recovery still works.
#[test]
#[ignore = "spawns the real app (needs a display); run with --ignored"]
fn corrupt_state_db_starts_fresh() {
    let dir = tempfile::tempdir().unwrap();
    let home = dir.path().join("home");
    std::fs::create_dir_all(home.join("data")).unwrap();
    std::fs::write(
        home.join("data").join("state.db"),
        b"this is not a database",
    )
    .unwrap();
    let app = launch(&home, &[]);
    let kept = std::fs::read_dir(home.join("data"))
        .unwrap()
        .flatten()
        .any(|e| {
            e.file_name()
                .to_string_lossy()
                .starts_with("state.db.corrupt-")
        });
    assert!(kept);
    send(&app, "file.newUntitled", "{}");
    wait_state(&app, "Untitled document created", |state| {
        active_text(state) == Some("")
    });
    send(&app, "editor.type", r#"{"text":"safe"}"#);
    wait_state(&app, "edit applied", |state| {
        active_text(state) == Some("safe")
    });
    send(&app, "recovery.flush", "{}");
    let ok = wait(TIMEOUT, || {
        recovery_texts(&home).iter().any(|t| t == "safe")
    });
    assert!(ok, "{:?}\n{}", recovery_texts(&home), log(&home));
}
