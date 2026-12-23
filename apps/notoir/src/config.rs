//! User settings and keybindings files (docs/specs/05, 20): opening them in
//! the editor and applying them when they are saved or changed on disk.

use std::path::{Path, PathBuf};

use notoir_core::keymap::UserBinding;
use notoir_core::notifications::{Notification, NotificationSource, Severity, Translatable};
use notoir_storage::settings_file::{self, LoadedLayer};

use crate::core::{AppCore, Effect, ThemeChoice};
use crate::i18n::Language;
use crate::io::IoResult;

#[derive(Debug)]
pub struct ConfigFiles {
    pub generation: u64,
    pub settings: Result<LoadedLayer, String>,
    pub bindings: Result<Vec<UserBinding>, (usize, String)>,
}

impl AppCore {
    /// Whether `path` is the user settings or keybindings file.
    pub fn is_config_file(&self, path: &Path) -> bool {
        let same = |p: PathBuf| p == path || p.canonicalize().ok().as_deref() == Some(path);
        same(self.paths.user_settings_file()) || same(self.paths.keybindings_file())
    }

    /// Opens a config file, writing `template` first when it does not exist.
    pub fn open_config_file(&mut self, path: PathBuf, template: &'static str) {
        let p = path.clone();
        self.io.submit(move || {
            if !p.exists() {
                if let Some(dir) = p.parent() {
                    let _ = std::fs::create_dir_all(dir);
                }
                if let Err(e) = std::fs::write(&p, template) {
                    tracing::warn!(error = %e, "could not create config file");
                }
            }
            None
        });
        self.open_path(&path, crate::files::OpenAt::default());
    }

    /// Re-reads both files off the UI thread.
    pub fn reload_config(&mut self) {
        self.config_generation += 1;
        let generation = self.config_generation;
        let settings = self.paths.user_settings_file();
        let bindings = self.paths.keybindings_file();
        let previous = self.user_settings.clone();
        // Read after pending setting writes on the same FIFO queue.
        self.io.submit(move || {
            let settings = settings_file::load_settings_file(&settings, Some(&previous))
                .map_err(|e| e.to_string());
            let bindings = match std::fs::read_to_string(&bindings) {
                Ok(t) => settings_file::parse_keybindings(&t).map_err(|e| (e.line, e.to_string())),
                Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(Vec::new()),
                Err(e) => Err((0, e.to_string())),
            };
            Some(IoResult::ConfigReloaded(Box::new(ConfigFiles {
                generation,
                settings,
                bindings,
            })))
        });
    }

    pub fn apply_config(&mut self, files: ConfigFiles) {
        if files.generation != self.config_generation {
            return;
        }
        let now = self.now_ms;
        match files.settings {
            Ok(loaded) => {
                if let Some(e) = &loaded.error {
                    self.notifications.notify(
                        Notification::new(
                            Severity::Warning,
                            Translatable::new("notifications:settingsParse").arg("line", e.line),
                        )
                        .detail(e.to_string())
                        .source(NotificationSource::Settings)
                        .dedupe("settings-parse"),
                        now,
                    );
                }
                self.user_settings = loaded.layer;
                let before_theme = self.settings.str("workbench.theme", None).to_owned();
                let before_lang = self.settings.str("language", None).to_owned();
                self.apply_resolved_settings();
                let theme = self.settings.str("workbench.theme", None).to_owned();
                if theme != before_theme
                    && let Some(choice) = ThemeChoice::from_setting(&theme)
                {
                    self.theme_choice = choice;
                    self.effects.push(Effect::ApplyTheme);
                }
                let lang = self.settings.str("language", None).to_owned();
                if lang != before_lang
                    && let Some(l) = Language::from_code(&lang)
                {
                    self.language = l;
                    self.effects.push(Effect::ApplyLanguage);
                }
            }
            Err(e) => tracing::warn!(error = %e, "could not read settings file"),
        }
        match files.bindings {
            Ok(bindings) => {
                self.keymap = crate::core::build_keymap(
                    &self.commands,
                    &self.plugins.bindings,
                    &bindings,
                    self.platform,
                    &mut self.notifications,
                );
                tracing::info!(count = bindings.len(), "keybindings applied");
                self.user_bindings = bindings;
            }
            Err((line, detail)) => {
                self.notifications.notify(
                    Notification::new(
                        Severity::Warning,
                        Translatable::new("notifications:keybindingsParse").arg("line", line),
                    )
                    .detail(detail)
                    .source(NotificationSource::Settings)
                    .dedupe("keybindings-parse"),
                    now,
                );
            }
        }
    }

    /// Reads `<config>/themes/*.toml` in the background (startup and when
    /// the folder changes).
    pub fn reload_custom_themes(&mut self) {
        let dir = self.paths.themes.clone();
        self.themes_generation += 1;
        let generation = self.themes_generation;
        self.fs.submit(move || {
            Some(IoResult::CustomThemes(
                generation,
                crate::theme::load_custom_dir(&dir),
            ))
        });
    }

    pub fn custom_themes_loaded(
        &mut self,
        generation: u64,
        list: Vec<Result<crate::theme::Theme, (String, String)>>,
    ) {
        // A save, import, removal or newer scan may have superseded this read.
        if generation != self.themes_generation {
            return;
        }
        let mut themes: Vec<crate::theme::Theme> = Vec::new();
        for item in list {
            match item {
                // The first file with an id wins.
                Ok(t) if !themes.iter().any(|x| x.id == t.id) => themes.push(t),
                Ok(t) => tracing::warn!(id = %t.id, "duplicate custom theme id ignored"),
                Err((file, error)) => {
                    tracing::warn!(%file, %error, "invalid custom theme");
                    self.notify(
                        Notification::new(
                            Severity::Warning,
                            Translatable::new("notifications:themeInvalid").arg("file", file),
                        )
                        .detail(error),
                    );
                }
            }
        }
        self.custom_themes = themes;
        if let Some(draft) = &self.theme_manager.draft {
            let id = draft.id.clone();
            if !draft.new && !draft.dirty() {
                self.select_theme_draft(&id);
            } else if draft.path.is_some()
                && self
                    .custom_themes
                    .iter()
                    .find(|t| t.id == id)
                    .is_none_or(|t| t.source != draft.original)
            {
                self.theme_manager.conflict = true;
                self.theme_manager.error = Some(crate::t!("themes:conflict"));
            }
        }
        self.apply_resolved_settings();
        self.themes_generation += 1;
        self.effects.push(Effect::ApplyTheme);
    }
}
