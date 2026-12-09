#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only

import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import publish_vdm as publisher


class PackageFileTests(unittest.TestCase):
    url = (
        "https://packages.example.test/api/packages/getBible/"
        "generic/getbiblesword/0.4.0/file"
    )
    credential = "publisher:test"

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.file = Path(directory.name) / "file"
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
        self.binary_name = "getbiblesword-0.4.0-linux-x86_64.tar.gz"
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


class StableChannelTests(unittest.TestCase):
    origin = "https://packages.example.test:8443/api/packages/getBible/generic"

    def run_publisher(self, latest_id, transfer):
        manifest = {
            "version": "0.4.0",
            "release_id": 400,
            "assets": {"binary.tar.gz": "a" * 64, "binary.tar.gz.sha256": "b" * 64},
        }
        environment = {
            "VDM_PACKAGES_USER": "publisher",
            "VDM_PACKAGES_TOKEN": "test",
            "VDM_PACKAGES_URL": "https://packages.example.test:8443/",
        }
        with (
            patch.dict(os.environ, environment),
            patch.object(sys, "argv", ["publish_vdm.py", "v0.4.0"]),
            patch.object(publisher, "stage_release", return_value=manifest),
            patch.object(publisher, "publish_file", side_effect=transfer),
            patch.object(publisher, "gh_api", return_value={"id": latest_id}),
            patch("builtins.print"),
        ):
            publisher.main()

    def test_missing_or_invalid_registry_stops_before_staging(self):
        for origin in (None, "", "http://packages.example.test", "https://user@packages.example.test",
                       "https://packages.example.test/api", "https://packages.example.test?query"):
            with self.subTest(origin=origin):
                environment = {} if origin is None else {"VDM_PACKAGES_URL": origin}
                with (
                    patch.dict(os.environ, environment, clear=True),
                    patch.object(sys, "argv", ["publish_vdm.py", "v0.4.0"]),
                    patch.object(publisher, "stage_release") as stage,
                    self.assertRaisesRegex(RuntimeError, "VDM_PACKAGES_URL"),
                ):
                    publisher.main()
                stage.assert_not_called()

    def test_stable_channel_commits_after_all_versioned_files_are_verified(self):
        urls = []
        self.run_publisher(400, lambda path, url, auth: urls.append(url))
        version_url = f"{self.origin}/getbiblesword/0.4.0"
        self.assertEqual(set(urls[:-2]), {
            f"{version_url}/binary.tar.gz",
            f"{version_url}/binary.tar.gz.sha256",
        })
        self.assertEqual(urls[-2:], [
            f"{version_url}/release.json",
            f"{self.origin}/getbiblesword-stable/0.4.0/release.json",
        ])

    def test_historical_backfill_uses_only_the_versioned_package(self):
        urls = []
        self.run_publisher(500, lambda path, url, auth: urls.append(url))
        version_url = f"{self.origin}/getbiblesword/0.4.0"
        self.assertTrue(all(url.startswith(version_url + "/") for url in urls))
        self.assertEqual(urls[-1], f"{version_url}/release.json")

    def test_partial_publication_never_promotes_a_release(self):
        attempted = []

        def fail_archive(path, url, auth):
            attempted.append(path.name)
            raise RuntimeError("failed readback")

        with self.assertRaisesRegex(RuntimeError, "failed readback"):
            self.run_publisher(400, fail_archive)
        self.assertNotIn("release.json", attempted)


if __name__ == "__main__":
    unittest.main()
