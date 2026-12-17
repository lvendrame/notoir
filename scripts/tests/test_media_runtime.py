import hashlib
import importlib.util
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location('media_runtime', ROOT / 'scripts/verify-media-runtime.py')
media = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(media)


class MediaRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory(prefix='media cache fixture '))
        self.root = Path(self.temp)
        self.prefix = self.root / 'target/native/ffmpeg/test-target'
        self.archive = self.root / 'target/native/ffmpeg-source-9.1.tar.xz'
        self.checksum = hashlib.sha256(b'pinned source fixture').hexdigest()
        self.prepare_native()

    def prepare_native(self):
        for name in media.HEADERS:
            path = self.prefix / 'include' / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('header fixture')
        self.archive.write_bytes(b'pinned source fixture')

    def clean_rust_cache(self):
        # A partial rust-cache hit recursively removes non-Cargo target files.
        # Native inputs have no Cargo profile markers and are all pruned.
        for path in (self.root / 'target/native').rglob('*'):
            if path.is_file():
                path.unlink()

    def test_valid_runtime_and_source_are_accepted(self):
        self.assertEqual(media.validate(self.prefix, self.archive, self.checksum), [])

    def test_partial_rust_restore_after_native_setup_reproduces_ci_failure(self):
        self.clean_rust_cache()
        errors = media.validate(self.prefix, self.archive, self.checksum)
        self.assertEqual(len(errors), len(media.HEADERS) + 1)
        self.assertTrue(any('libavutil/avutil.h' in message for message in errors))
        self.assertTrue(any('source archive' in message for message in errors))

    def test_all_workflow_cache_paths_leave_native_inputs_intact(self):
        checked = 0
        for file in (ROOT / '.github/workflows').glob('*.yml'):
            for steps in media.workflow_steps(file.read_text()):
                if './.github/actions/media-runtime' not in steps:
                    continue
                checked += 1
                for mode in ['miss', 'exact', 'partial']:
                    with self.subTest(workflow=file.name, mode=mode):
                        self.prepare_native()
                        for step in steps:
                            if step.startswith('Swatinem/rust-cache@') and mode == 'partial':
                                self.clean_rust_cache()
                            elif step == './.github/actions/media-runtime':
                                self.prepare_native()
                        self.assertEqual(media.validate(self.prefix, self.archive, self.checksum), [])
        self.assertGreaterEqual(checked, 6)
        self.assertEqual(media.workflow_issues(ROOT), [])

    def test_workflow_checker_rejects_late_rust_cache_restore(self):
        directory = self.root / '.github/workflows'
        directory.mkdir(parents=True)
        (directory / 'bad.yml').write_text('jobs:\n  build:\n    steps:\n      - uses: ./.github/actions/media-runtime\n      - uses: Swatinem/rust-cache@v2\n')
        self.assertEqual(len(media.workflow_issues(self.root)), 1)

    def test_missing_and_empty_headers_are_rejected(self):
        header = self.prefix / 'include/libavutil/avutil.h'
        for empty in [True, False]:
            if empty:
                header.write_bytes(b'')
            else:
                header.unlink()
            errors = media.validate(self.prefix, self.archive, self.checksum)
            self.assertEqual(len(errors), 1)
            self.assertIn('avutil.h', errors[0])

    def test_source_checksum_is_not_bypassed_for_cached_builds(self):
        self.archive.write_bytes(b'corrupted fixture')
        self.assertTrue(any('checksum mismatch' in e for e in media.validate(self.prefix, self.archive, self.checksum)))

    def test_real_build_recipe_has_parseable_source_pins(self):
        version, checksum = media.pinned_source(ROOT / 'scripts/build-media-runtime.sh')
        self.assertEqual(version, '9.1')
        self.assertEqual(len(checksum), 64)

    def test_run_block_examples_are_not_treated_as_workflow_steps(self):
        text = 'jobs:\n  build:\n    steps:\n      - uses: Swatinem/rust-cache@v2\n      - uses: ./.github/actions/media-runtime\n      - run: |\n          steps:\n            - uses: Swatinem/rust-cache@v2\n'
        self.assertEqual(media.workflow_steps(text), [['Swatinem/rust-cache@v2', './.github/actions/media-runtime']])


if __name__ == '__main__':
    unittest.main()
