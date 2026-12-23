import importlib.util
import io
from pathlib import Path
import tarfile
import tempfile
import unittest

SPEC = importlib.util.spec_from_file_location("collect_logs", Path(__file__).resolve().parents[1] / "collect-linux-logs.py")
collect = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(collect)


class CollectionTests(unittest.TestCase):
    def test_nested_logs_are_retained_verbatim(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = root / "logs.tar"
            with tarfile.open(archive, "w") as stream:
                member = tarfile.TarInfo("crash/raw.log")
                data = b"WARN expected fixture\n\x00full bytes\n"
                member.size = len(data)
                stream.addfile(member, io.BytesIO(data))
            collect.extract(archive, root / "out")
            self.assertEqual((root / "out/crash/raw.log").read_bytes(), data)

    def test_unsafe_or_corrupt_archives_fail_before_extraction(self):
        for name, kind in [("../escape", tarfile.REGTYPE), ("/escape", tarfile.REGTYPE),
                           ("link", tarfile.SYMTYPE), ("link", tarfile.LNKTYPE)]:
            with self.subTest(name=name, kind=kind), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                archive = root / "logs.tar"
                with tarfile.open(archive, "w") as stream:
                    member = tarfile.TarInfo(name)
                    member.type = kind
                    stream.addfile(member)
                with self.assertRaises(ValueError):
                    collect.extract(archive, root / "out")
                self.assertFalse((root / "out").exists())
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "bad.tar").write_bytes(b"incomplete")
            with self.assertRaises(tarfile.ReadError):
                collect.extract(root / "bad.tar", root / "out")
