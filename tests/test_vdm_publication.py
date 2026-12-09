#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only

import hashlib
import json
import os
import subprocess
from contextlib import chdir
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import publish_vdm as publisher


PACKAGE_ORIGIN = (os.getenv("VDM_PACKAGES_URL") or "https://get.vastdevelopmentmethod.com").rstrip("/")
REGISTRY = f"{PACKAGE_ORIGIN}/api/packages/getBible/generic"
ARCHIVE = "getbiblesword-0.4.0-linux-x86_64.tar.gz"


class PackageFileTests(unittest.TestCase):
    url = f"{REGISTRY}/getbiblesword/0.4.0/{ARCHIVE}"
    credential = "publisher:test"

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.file = Path(directory.name) / ARCHIVE
        self.file.write_bytes(b"verified upstream contents")

    def test_already_published_bytes_are_verified_anonymously(self):
        def read(url, destination=None, source=None, auth=None):
            self.assertIsNone(source)
            self.assertIsNone(auth)
            destination.write_bytes(self.file.read_bytes())
            return 200

        with patch.object(publisher, "http_transfer", side_effect=read) as transfer:
            publisher.publish_file(self.file, self.url, self.credential)
        transfer.assert_called_once()

    def test_conflicting_bytes_are_never_replaced(self):
        def read(url, destination=None, source=None, auth=None):
            self.assertIsNone(source, "an existing package file must never be overwritten")
            self.assertIsNone(auth)
            destination.write_bytes(b"different upstream contents")
            return 200

        with patch.object(publisher, "http_transfer", side_effect=read):
            with self.assertRaises(RuntimeError):
                publisher.publish_file(self.file, self.url, self.credential)

    def test_lost_upload_response_is_reconciled_by_anonymous_readback(self):
        registry = {}
        uploads = []

        def transfer(url, destination=None, source=None, auth=None):
            if source is not None:
                self.assertEqual(auth, self.credential)
                uploads.append(source)
                registry["file"] = Path(source).read_bytes()
                return 0  # The origin stored the file, but the client lost the response.
            self.assertIsNone(auth)
            if "file" not in registry:
                return 404
            destination.write_bytes(registry["file"])
            return 200

        with patch.object(publisher, "http_transfer", side_effect=transfer):
            publisher.publish_file(self.file, self.url, self.credential)
        self.assertEqual(uploads, [self.file])


class ReleaseManifestTests(unittest.TestCase):
    tag = "v0.4.0"
    commit = "1234567890abcdef1234567890abcdef12345678"

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.source_name = "getbiblesword-0.4.0-source.tar.gz"
        self.binary_name = ARCHIVE
        (self.directory / self.source_name).write_bytes(b"exact release source")
        self.upstream = {}
        for name in (
            self.binary_name,
            "getbiblesword-0.4.0-linux-arm64.tar.gz",
            "sword-1.9.0.tar.gz",
        ):
            payload = name.encode()
            self.upstream[name] = payload
            self.upstream[name + ".sha256"] = self.checksum_line(name, payload)

    @staticmethod
    def checksum_line(name, payload):
        return f"{hashlib.sha256(payload).hexdigest()}  {name}\n".encode()

    def stage_release(self):
        assets = []
        for name, payload in self.upstream.items():
            (self.directory / name).write_bytes(payload)
            assets.append(
                {
                    "name": name,
                    "size": len(payload),
                    "state": "uploaded",
                    "digest": "sha256:" + hashlib.sha256(payload).hexdigest(),
                }
            )
        return {
            "tag_name": self.tag,
            "id": 408865725,
            "draft": False,
            "prerelease": False,
            "assets": assets,
        }

    def test_manifest_binds_the_source_commit_and_all_distributed_bytes(self):
        metadata = self.stage_release()
        publisher.prepare_release(self.tag, metadata, self.commit, self.directory)
        source = (self.directory / self.source_name).read_bytes()
        source_checksum = (self.directory / (self.source_name + ".sha256")).read_bytes()
        self.assertEqual(source_checksum, self.checksum_line(self.source_name, source))
        expected = {
            **self.upstream,
            self.source_name: source,
            self.source_name + ".sha256": source_checksum,
        }
        manifest = json.loads((self.directory / "release.json").read_text())
        self.assertEqual(manifest["schema"], "getbiblesword-distribution/v1")
        self.assertEqual(manifest["version"], "0.4.0")
        self.assertEqual(manifest["tag"], self.tag)
        self.assertEqual(manifest["source_commit"], self.commit)
        self.assertEqual(manifest["release_id"], metadata["id"])
        self.assertEqual(
            manifest["assets"],
            {name: hashlib.sha256(data).hexdigest() for name, data in expected.items()},
        )

    def test_rejects_archive_modified_after_release_metadata_was_fetched(self):
        metadata = self.stage_release()
        path = self.directory / self.binary_name
        path.write_bytes(b"x" * path.stat().st_size)
        with self.assertRaises(RuntimeError):
            publisher.prepare_release(self.tag, metadata, self.commit, self.directory)
        self.assertFalse((self.directory / "release.json").exists())

    def test_rejects_checksum_sidecar_that_disagrees_with_the_release_archive(self):
        self.upstream[self.binary_name + ".sha256"] = self.checksum_line(self.binary_name, b"wrong file")
        metadata = self.stage_release()
        with self.assertRaises(RuntimeError):
            publisher.prepare_release(self.tag, metadata, self.commit, self.directory)
        self.assertFalse((self.directory / "release.json").exists())


class InstallGuideTests(unittest.TestCase):
    def test_historical_backfill_uses_original_guide_and_new_release_uses_its_tagged_guide(self):
        with tempfile.TemporaryDirectory() as temporary, chdir(temporary):
            def git(*args):
                return subprocess.check_output(['git', *args], text=True).strip()

            git('init', '-q')
            git('config', 'user.name', 'Test')
            git('config', 'user.email', 'test@example.org')
            git('commit', '--allow-empty', '-qm', 'Release before install guide')
            old_commit = git('rev-parse', 'HEAD')
            guide = Path('docs/package-install.md.in')
            guide.parent.mkdir()
            for revision in ('First', 'Second', 'Third'):
                guide.write_text(f'{revision}: @REGISTRY_ORIGIN@/package/@VERSION@\n', encoding='utf-8')
                git('add', str(guide))
                git('commit', '-qm', revision)
                if revision == 'Second':
                    release_commit = git('rev-parse', 'HEAD')

            for commit, expected in ((old_commit, 'First'), (release_commit, 'Second')):
                with self.subTest(commit=commit):
                    publisher.write_install_guide(commit, '0.4.0', 'https://packages.example', Path('.'))
                    self.assertEqual(Path('INSTALL.md').read_text(), f'{expected}: https://packages.example/package/0.4.0\n')


class PublicationOrderTests(unittest.TestCase):
    def run_publisher(self, transfer):
        manifest = {
            "version": "0.4.0",
            "release_id": 400,
            "source_commit": "c" * 40,
            "assets": {ARCHIVE: "a" * 64, ARCHIVE + ".sha256": "b" * 64},
        }
        environment = {
            "VDM_PACKAGES_USER": "publisher",
            "VDM_PACKAGES_TOKEN": "test",
            "VDM_PACKAGES_URL": PACKAGE_ORIGIN,
        }
        with (
            patch.dict(os.environ, environment),
            patch.object(sys, "argv", ["publish_vdm.py", "v0.4.0"]),
            patch.object(publisher, "stage_release", return_value=manifest),
            patch.object(publisher, "write_install_guide"),
            patch.object(publisher, "publish_file", side_effect=transfer),
            patch("builtins.print"),
        ):
            publisher.main()

    def test_versioned_manifest_is_published_last_in_the_same_package(self):
        urls = []
        self.run_publisher(lambda path, url, auth: urls.append(url))
        version_url = f"{REGISTRY}/getbiblesword/0.4.0"
        self.assertEqual(urls, [
            f"{version_url}/{ARCHIVE}",
            f"{version_url}/{ARCHIVE}.sha256",
            f"{version_url}/INSTALL.md",
            f"{version_url}/release.json",
        ])

    def test_partial_publication_stops_before_the_completion_manifest(self):
        attempted = []

        def fail_archive(path, url, auth):
            attempted.append(path.name)
            raise RuntimeError("failed readback")

        with self.assertRaisesRegex(RuntimeError, "failed readback"):
            self.run_publisher(fail_archive)
        self.assertNotIn("release.json", attempted)


if __name__ == "__main__":
    unittest.main()
