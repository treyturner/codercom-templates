import io
import tarfile
import tempfile
import unittest
from pathlib import Path

from template_sources import source_matches_active


class TemplateSourceTests(unittest.TestCase):
    def setUp(self):
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = scratch / "template"
        self.source.mkdir()
        self.archive = scratch / "active.tar"
        self.main = self.source / "main.tf"
        self.main.write_bytes(b"terraform {}\n")
        with tarfile.open(self.archive, "w") as archive:
            entry = tarfile.TarInfo("./main.tf")
            entry.uid = 1234
            entry.mtime = 1
            entry.size = self.main.stat().st_size
            archive.addfile(entry, io.BytesIO(self.main.read_bytes()))

    def test_matches_despite_archive_metadata_and_ignored_files(self):
        (self.source / ".terraform").mkdir()
        (self.source / ".terraform" / "provider").touch()
        (self.source / "terraform.tfstate.backup").touch()
        self.assertTrue(source_matches_active(self.source, self.archive))

    def test_detects_file_content_mode_and_removal(self):
        self.main.write_bytes(b"terraform { required_version = \"1.13.5\" }\n")
        self.assertFalse(source_matches_active(self.source, self.archive))
        self.main.write_bytes(b"terraform {}\n")
        self.main.chmod(0o755)
        self.assertFalse(source_matches_active(self.source, self.archive))
        self.main.unlink()
        self.assertFalse(source_matches_active(self.source, self.archive))

    def test_detects_terraform_inputs_missing_from_active_archive(self):
        for name in (".terraform.lock.hcl", "terraform.tfvars"):
            with self.subTest(name=name):
                extra = self.source / name
                extra.touch()
                self.assertFalse(source_matches_active(self.source, self.archive))
                extra.unlink()

    def test_invalid_archive_errors(self):
        self.archive.write_bytes(b"invalid archive")
        with self.assertRaises(tarfile.ReadError):
            source_matches_active(self.source, self.archive)
