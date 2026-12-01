import gzip
import io
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile


VERIFIER = Path(__file__).with_name("verify_dist.py")
PROJECT = """
[project]
name = "ringcentral"
version = "1.2.3"
requires-python = ">=3.11"
dependencies = ["certifi>=2026.10.19", "requests>=2.33.0,<3", "urllib3>=2.8.0,<3",
                "observable~=1.0.3"]

[project.urls]
Documentation = "https://example.com/docs"
"Issue Tracker" = "https://example.com/issues"
"""
METADATA = b"""Metadata-Version: 2.4
Name: ringcentral
Version: 1.2.3
Requires-Python: >=3.11
Requires-Dist: certifi>=2026.10.19
Requires-Dist: Requests <3, >=2.33.0
Requires-Dist: urllib3>=2.8.0,<3
Requires-Dist: observable~=1.0.3
Classifier: Programming Language :: Python :: 3
Classifier: Programming Language :: Python :: 3.11
Classifier: Programming Language :: Python :: 3 :: Only
Classifier: Programming Language :: Python :: Implementation :: CPython
Project-URL: Documentation, https://example.com/docs
Project-URL: Issue Tracker, https://example.com/issues

"""
SDK_FILES = ("ringcentral/test/testcase.py", "ringcentral/test/spy.py", "ringcentral/sdk_test.py")
SOURCE_FILES = (
    "README.md",
    "LICENSE.md",
    "pyproject.toml",
    "setup.cfg",
    "ringcentral.egg-info/PKG-INFO",
    "ringcentral.egg-info/SOURCES.txt",
    "ringcentral.egg-info/dependency_links.txt",
    "ringcentral.egg-info/requires.txt",
    "ringcentral.egg-info/top_level.txt",
)


class VerifyDistTest(unittest.TestCase):
    def setUp(self):
        self.project_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.dist = self.project_dir / "dist"
        self.dist.mkdir()
        (self.project_dir / "pyproject.toml").write_text(PROJECT, encoding="utf-8")
        self.wheel = self.dist / "ringcentral-1.2.3-py3-none-any.whl"
        self.source = self.dist / "ringcentral-1.2.3.tar.gz"

    def write_distributions(
        self, wheel_metadata=METADATA, source_metadata=METADATA, source_files=SDK_FILES,
    ):
        with ZipFile(self.wheel, "w") as wheel:
            wheel.writestr("ringcentral-1.2.3.dist-info/METADATA", wheel_metadata)
            for name in SDK_FILES:
                wheel.writestr(name, "")
        with tarfile.open(self.source, "w:gz") as source:
            for name in SOURCE_FILES + source_files:
                source.addfile(tarfile.TarInfo(f"ringcentral-1.2.3/{name}"))
            info = tarfile.TarInfo("ringcentral-1.2.3/PKG-INFO")
            info.size = len(source_metadata)
            source.addfile(info, io.BytesIO(source_metadata))

    def run_verifier(self, *args):
        return subprocess.run(
            [sys.executable, "-E", str(VERIFIER), str(self.dist), *args],
            cwd=self.project_dir,
            capture_output=True,
            text=True,
        )

    def test_reports_missing_artifacts(self):
        result = self.run_verifier()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("expected one RingCentral wheel and one source archive", result.stderr)
        self.assertIn("found 0 wheels and 0 source archives", result.stderr)

    def test_rejects_wheels_for_multiple_versions(self):
        self.write_distributions()
        extra_wheel = self.dist / "ringcentral-1.2.4-py3-none-any.whl"
        extra_wheel.touch()
        result = self.run_verifier("--version", "1.2.3")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("found 2 wheels and 1 source archives", result.stderr)
        self.assertIn(extra_wheel.name, result.stderr)

    def test_rejects_the_wrong_intended_version_for_consistent_artifacts(self):
        self.write_distributions()
        result = self.run_verifier("--version", "1.2.4")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("pyproject.toml: expected release version 1.2.4, found 1.2.3", result.stderr)

    def test_verifies_consistent_artifacts_with_or_without_an_explicit_version(self):
        self.write_distributions()
        for args in ((), ("--version", "1.2.3")):
            with self.subTest(args=args):
                result = self.run_verifier(*args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"Verified {self.wheel.name} (1.2.3)", result.stdout)
                self.assertIn(f"Verified {self.source.name} (1.2.3)", result.stdout)

    def test_verifies_utf8_project_urls_in_both_archives(self):
        ascii_url = "https://example.com/docs"
        utf8_url = "https://example.com/café"
        (self.project_dir / "pyproject.toml").write_text(
            PROJECT.replace(ascii_url, utf8_url), encoding="utf-8",
        )
        metadata = METADATA.replace(ascii_url.encode("utf-8"), utf8_url.encode("utf-8"))
        self.write_distributions(wheel_metadata=metadata, source_metadata=metadata)
        result = self.run_verifier()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_identifies_an_archive_with_invalid_utf8_metadata(self):
        invalid_metadata = METADATA + b"Invalid UTF-8: \xff\n"
        for path, wheel_metadata, source_metadata in (
            (self.wheel, invalid_metadata, METADATA),
            (self.source, METADATA, invalid_metadata),
        ):
            with self.subTest(path=path):
                self.write_distributions(wheel_metadata, source_metadata)
                result = self.run_verifier()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"{path.name}: invalid distribution metadata", result.stderr)

    def test_rejects_artifact_filenames_with_the_wrong_version(self):
        self.write_distributions()
        wrong_wheel = self.dist / "ringcentral-1.2.4-py3-none-any.whl"
        self.wheel.rename(wrong_wheel)
        result = self.run_verifier()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"{wrong_wheel.name}: expected ringcentral-1.2.3-*.whl", result.stderr)

        wrong_wheel.rename(self.wheel)
        wrong_source = self.dist / "ringcentral-1.2.4.tar.gz"
        self.source.rename(wrong_source)
        result = self.run_verifier()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"{wrong_source.name}: expected ringcentral-1.2.3.tar.gz", result.stderr)

    def test_rejects_a_version_mismatch_in_wheel_metadata(self):
        self.write_distributions(wheel_metadata=METADATA.replace(b"Version: 1.2.3", b"Version: 1.2.4"))
        result = self.run_verifier("--version", "1.2.3")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"{self.wheel.name}: Version should be '1.2.3', found '1.2.4'", result.stderr)

    def test_rejects_a_missing_dependency_in_source_metadata(self):
        self.write_distributions(source_metadata=METADATA.replace(b"Requires-Dist: observable~=1.0.3\n", b""))
        result = self.run_verifier()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"{self.source.name}: Requires-Dist differs from pyproject.toml", result.stderr)

    def test_rejects_a_source_archive_missing_a_wheel_file(self):
        self.write_distributions(source_files=SDK_FILES[:-1])
        result = self.run_verifier()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"{self.source.name}: unexpected source archive contents", result.stderr)
        self.assertIn("missing: ['ringcentral-1.2.3/ringcentral/sdk_test.py']", result.stderr)

    def test_identifies_a_source_archive_with_non_file_metadata(self):
        self.write_distributions()
        archive_bytes = io.BytesIO(gzip.decompress(self.source.read_bytes()))
        with tarfile.open(fileobj=archive_bytes, mode="a") as source:
            directory = tarfile.TarInfo("ringcentral-1.2.3/PKG-INFO")
            directory.type = tarfile.DIRTYPE
            source.addfile(directory)
        self.source.write_bytes(gzip.compress(archive_bytes.getvalue()))
        result = self.run_verifier()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"{self.source.name}: ringcentral-1.2.3/PKG-INFO is not a regular file", result.stderr)

    def test_identifies_an_unreadable_archive(self):
        for path in (self.wheel, self.source):
            with self.subTest(path=path):
                self.write_distributions()
                path.write_bytes(b"not an archive")
                result = self.run_verifier()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"{path.name}: could not read", result.stderr)

    def test_identifies_a_wheel_with_an_undecodable_member_name(self):
        self.write_distributions()
        with ZipFile(self.wheel, "a") as wheel:
            wheel.writestr("ringcentral/é.py", "")
        self.wheel.write_bytes(self.wheel.read_bytes().replace(b"\xc3\xa9", b"\xc3\xff"))
        result = self.run_verifier()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"{self.wheel.name}: could not read wheel", result.stderr)
