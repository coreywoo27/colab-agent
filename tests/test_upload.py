import hashlib
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

import test_agent

import agent
import colab_data
import drive_auth
import transfer


class Upload(test_agent.Sandbox):
    def make_inputs(self):
        payload = os.urandom(680000)
        (self.root / "subset.npz").write_bytes(payload)
        (self.root / "verify.py").write_text(
            "from pathlib import Path\nimport hashlib\n"
            f'assert hashlib.sha256(Path("subset.npz").read_bytes()).hexdigest() == "{hashlib.sha256(payload).hexdigest()}"\n'
            'Path("outputs/ok").touch()\n'
        )

    def launch_with_fault(self, fault):
        self.make_inputs()
        with patch.dict(os.environ, UPLOAD_FAULT=fault):
            return self.run_exp("verify.py", ["--chunk-kib", "256", "--include", "subset.npz"])

    def test_adaptive_retries_only_failed_chunk(self):
        self.assertEqual(self.launch_with_fault("timeout"), 0)
        job = self.last()
        requests = (job.path / "uploads").read_text().splitlines()
        self.assertEqual(sum("-in-0-" in x for x in requests), 1)
        self.assertIn("-in-1-", requests[1])
        self.assertIn("-in-1-", requests[2])
        self.assertTrue(requests[2].endswith(" 131073"))
        self.assertNotEqual(requests[1].split()[0], requests[2].split()[0])
        stats = json.loads((job.dest / "upload.json").read_text())
        self.assertEqual(stats["confirmed"], stats["total"])
        self.assertEqual(stats["retries"], 1)
        self.assertTrue((job.dest / "result/outputs/ok").exists())

    def test_accepted_upload_lost_reply(self):
        self.assertEqual(self.launch_with_fault("ack-lost"), 0)
        job = self.last()
        stats = json.loads((job.dest / "upload.json").read_text())
        self.assertEqual(stats["recovered"], 1)
        self.assertEqual(stats["retries"], 0)
        self.assertEqual(len((job.path / "uploads").read_text().splitlines()), 3)

    def test_permission_error_does_not_retry(self):
        with self.assertRaises(agent.Transport):
            self.launch_with_fault("denied")
        job = self.last()
        self.assertEqual(len((job.path / "uploads").read_text().splitlines()), 2)
        self.assertTrue(job.info["released"])
        self.assertNotIn("exec", (job.path / "actions").read_text().splitlines())

    def publish(self):
        dest = self.base / "MyDrive" / "archives"
        dest.mkdir(parents=True, exist_ok=True)
        with patch.object(agent, "drive_roots", return_value=[dest.parent]):
            return agent.publish(
                agent.parse(["archive", str(self.root), "drive://archives", "subset.npz"])
            )

    def test_archive_reuse_and_no_cli_data(self):
        self.make_inputs()
        record = self.publish()
        self.assertFalse(record["reused"])
        self.assertEqual(record["sync"], "unconfirmed")
        self.assertEqual(json.loads(Path(record["receipt"]).read_text())["files"], ["subset.npz"])
        os.utime(self.root / "subset.npz", (123456, 123456))
        self.assertTrue(self.publish()["reused"])
        with (
            patch.dict(os.environ, TEST_MOUNT=str(self.base)),
            patch.object(sys.stdin, "isatty", return_value=True),
        ):
            self.assertEqual(self.run_exp("verify.py", ["--mount-archive", record["mount_path"]]), 0)
        job = self.last()
        self.assertTrue((job.dest / "result/outputs/ok").exists())
        receipt = json.loads((job.dest / "result/receipt.json").read_text())
        self.assertEqual(receipt["verified_archives"], [record["sha256"]])
        manifest = json.loads((job.dest / "manifest.json").read_text())
        self.assertEqual(manifest["files"], ["verify.py"])
        self.assertLess(manifest["bytes"], 1024)
        (self.root / "subset.npz").write_bytes(b"new")
        self.assertNotEqual(self.publish()["sha256"], record["sha256"])

    def test_mount_requires_interactive_consent(self):
        self.make_inputs()
        record = self.publish()
        with patch.object(sys.stdin, "isatty", return_value=False), self.assertRaises(agent.Failure):
            self.run_exp("verify.py", ["--mount-archive", record["mount_path"]])
        self.assertFalse(agent.STATE.exists())

    def test_bad_archive_never_executes_training(self):
        self.make_inputs()
        record = self.publish()
        (self.base / record["mount_path"]).write_bytes(b"changed")
        with (
            patch.dict(os.environ, TEST_MOUNT=str(self.base)),
            patch.object(sys.stdin, "isatty", return_value=True),
        ):
            self.assertEqual(self.run_exp("verify.py", ["--mount-archive", record["mount_path"]]), 1)
        job = self.last()
        self.assertIn("SHA-256", (job.dest / "result/run.log").read_text())
        self.assertFalse((job.dest / "result/outputs/ok").exists())
        self.assertTrue(job.info["released"])

    def test_archive_collision_does_not_replace_code(self):
        self.make_inputs()
        record = self.publish()
        wd = self.base / "wd"
        wd.mkdir()
        target = wd / "subset.npz"
        target.write_bytes(b"original")
        with self.assertRaises(FileExistsError):
            transfer.unpack(self.base / record["mount_path"], wd, merge=True)
        self.assertEqual(target.read_bytes(), b"original")

    def test_drive_archive_must_be_synced_before_allocation(self):
        agent.STATE.mkdir()
        agent.write_json(
            agent.STATE / "drive.json",
            {"reader": "reader@demo.iam.gserviceaccount.com", "folders": {"train": "abc"}},
        )
        with (
            patch.object(drive_auth, "mint", return_value="mock"),
            patch.object(drive_auth, "folder_info", return_value={"id": "abc"}),
            patch.object(colab_data, "_request") as get,
        ):
            get.return_value.__enter__.return_value.json.return_value = {"files": []}
            with self.assertRaisesRegex(ValueError, "同步"):
                self.run_exp(extra=["--archive", "train:" + "a" * 64])
            self.assertFalse((self.last().path / "actions").exists())

    def test_archive_lookup_rejects_ambiguity_or_wrong_hash(self):
        sha = "5" * 64
        good = {"sha256Checksum": sha, "size": "123", "id": "file", "capabilities": {"canDownload": True}}
        with patch.object(colab_data, "_request") as get:
            get.return_value.__enter__.return_value.json.side_effect = [
                {"files": [good, good]},
                {"files": [dict(good, sha256Checksum="bad")]},
                {"files": [good]},
            ]
            source = {"id": "folder", "driveId": "shared"}
            for _ in range(2):
                with self.assertRaises(ValueError):
                    colab_data.find_archive(source, sha, "mock")
            result = colab_data.find_archive(source, sha, "mock")
            self.assertEqual(result["id"], "file")
            self.assertEqual(get.call_args.kwargs["driveId"], "shared")

    def test_reader_download_and_unpack_end_to_end(self):
        self.make_inputs()
        record = self.publish()
        sha = record["sha256"]
        folder = self.base / "fixture"
        folder.mkdir()
        # Only the simulated VM's network transport is replaced. Exercise the real
        # download subprocess, credential file, integrity check and extraction.
        (folder / "requests.py").write_text("""
import os
from pathlib import Path
class RequestException(Exception): pass
class Response:
    status_code = 200
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def iter_content(self, size):
        yield Path(os.environ["TEST_ARCHIVE"]).read_bytes()
def get(url, **kwargs):
    assert url.endswith("/files/fixture")
    assert kwargs["headers"]["Authorization"] == "Bearer mock"
    return Response()
""")
        agent.STATE.mkdir()
        agent.write_json(
            agent.STATE / "drive.json",
            {"reader": "reader@demo.iam.gserviceaccount.com", "folders": {"train": "abc"}},
        )
        with (
            patch.dict(
                os.environ, PYTHONPATH=str(folder), TEST_ARCHIVE=str(self.base / record["mount_path"])
            ),
            patch.object(drive_auth, "mint", return_value="mock"),
            patch.object(drive_auth, "folder_info", return_value={"id": "abc"}),
            patch.object(colab_data, "_request") as get,
        ):
            get.return_value.__enter__.return_value.json.return_value = {
                "files": [
                    {
                        "id": "fixture",
                        "size": str(record["archive_bytes"]),
                        "sha256Checksum": sha,
                        "capabilities": {"canDownload": True},
                    }
                ]
            }
            media = get.return_value.__enter__.return_value
            media.status_code = 206
            media.headers = {"Content-Range": "bytes 0-3/" + str(record["archive_bytes"])}
            media.iter_content.return_value = iter([b"PK\x03\x04"])
            self.assertEqual(self.run_exp("verify.py", ["--archive", "train:" + sha]), 0)
        job = self.last()
        self.assertTrue((job.dest / "result/outputs/ok").exists())
        self.assertNotIn("drivemount", (job.path / "actions").read_text())
        self.assertEqual(
            json.loads((job.dest / "result/receipt.json").read_text())["verified_archives"], [sha]
        )
