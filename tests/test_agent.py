import contextlib
import hashlib
import io
import json
import os
import shlex
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import agent
import colab_data
import drive_auth
import transfer


class Sandbox(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "测试 project"
        self.root.mkdir()
        (self.root / "smoke.py").write_bytes((agent.HERE / "examples/smoke.py").read_bytes())
        cli = self.base / "colab"
        fake = Path(__file__).with_name("fake_colab.py").resolve()
        cli.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(fake))} "$@"\n')
        cli.chmod(0o700)
        self.enterContext(
            patch.multiple(
                agent, CLI=cli, STATE=self.base / "state", POLL=0.05, MAX_ERRORS=5, AUTH="oauth2"
            )
        )
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(contextlib.redirect_stderr(io.StringIO()))

    def run_exp(self, entry="smoke.py", extra=(), args=()):
        return agent.main(["run", *extra, str(self.root), entry, *args])

    def last(self):
        return agent.Run(max(agent.STATE.glob("ca-*"), key=lambda x: x.stat().st_mtime_ns).name)


class Experiment(Sandbox):
    def test_parallel_isolation(self):
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=2) as executor:
            self.assertEqual(list(executor.map(self.run_exp, ["smoke.py", "smoke.py"])), [0, 0])
        runs = list(agent.STATE.glob("ca-*"))
        self.assertEqual(len(runs), 2)
        for path in runs:
            job = agent.Run(path.name)
            self.assertEqual(
                json.loads((job.dest / "result/outputs/summary.json").read_text())["run_id"], path.name
            )
            self.assertTrue(job.info["released"])
            self.assertEqual((job.path / "actions").read_text().splitlines().count("stop"), 1)

    def test_refresh_and_recovery(self):
        job = agent.Run("ca-123456abcdef")
        job.path.mkdir(parents=True)
        job.save("running", reader="reader@demo.iam.gserviceaccount.com", auth="oauth2", renew_at=0)

        def download(suffix, path):
            agent.write_json(path, {"id": job.name, "phase": "running", "elapsed": 100})

        with (
            patch.object(job, "download", side_effect=download),
            patch.object(job, "send_token") as send,
            patch.object(drive_auth, "mint", return_value="short-lived"),
        ):
            job.poll(False)
            send.assert_not_called()
            job.poll(True)
            job.poll(True)
            send.assert_called_once_with("short-lived")
            self.assertNotIn("short-lived", job.metadata.read_text())

    def test_data_scope_and_invalid_alias(self):
        with self.assertRaises(ValueError):
            drive_auth.validate_reader("personal@example.com")
        with self.assertRaises(ValueError):
            drive_auth.alias("../invalid")
        self.assertEqual(
            drive_auth.folder("https://drive.google.com/drive/u/1/folders/AB_abc?usp=sharing"), "AB_abc"
        )
        with self.assertRaises(ValueError):
            self.run_exp(extra=["--stage", "unregistered"])
        self.assertFalse(agent.STATE.exists())

    def test_round_trip_and_restore(self):
        self.assertEqual(self.run_exp(), 0)
        job = self.last()
        self.assertTrue(job.info["released"])
        self.assertEqual(
            json.loads((job.dest / "result/outputs/summary.json").read_text())["total"], 332833500
        )
        self.assertEqual(self.run_exp(extra=["--restore", job.name]), 0)
        second = self.last()
        self.assertNotEqual(second.name, job.name)
        self.assertEqual(
            json.loads((second.dest / "result/outputs/summary.json").read_text())["resumed_from"], 10
        )
        for j in (job, second):
            actions = (j.path / "actions").read_text().splitlines()
            self.assertEqual(actions.count("new"), 1)
            self.assertEqual(actions.count("stop"), 1)

    def test_nonzero_and_shell_argument(self):
        (self.root / "entry.sh").write_text('printf "%s" "$1" > "$COLAB_OUTPUT_DIR/str"\nexit 19\n')
        arg = "$(exit 33) *"
        self.assertEqual(self.run_exp("entry.sh", args=[arg]), 1)
        job = self.last()
        self.assertEqual(job.info["exit_code"], 19)
        self.assertTrue(job.info["released"])
        self.assertEqual((job.dest / "result/outputs/str").read_text(), arg)

    def test_partial_transfer_then_resume(self):
        with patch.dict(os.environ, FAIL_DOWNLOAD="yes"), self.assertRaises(agent.Failure):
            self.run_exp()
        job = self.last()
        self.assertFalse(job.info["released"])
        self.assertFalse((job.dest / "result").exists())
        self.assertEqual(agent.main(["resume", job.name]), 0)
        self.assertEqual(agent.main(["resume", job.name]), 0)
        log = (job.path / "actions").read_text().splitlines()
        self.assertEqual(log.count("exec"), 1)
        self.assertEqual(log.count("stop"), 1)

    def test_upload_failure_is_released(self):
        with patch.dict(os.environ, FAIL_UPLOAD="1"), self.assertRaises(agent.Failure):
            self.run_exp()
        job = self.last()
        self.assertTrue(job.info["released"])
        self.assertTrue((job.path / "released").exists())
        self.assertNotIn("exec", (job.path / "actions").read_text().splitlines())

    def test_exclusions(self):
        sub = self.root / "lib"
        sub.mkdir()
        for f in (".env", "key.pem", "credentials.json", "safe.py"):
            (sub / f).touch()
        (sub / "link").symlink_to(self.base)
        args = agent.parse(["plan", "--include", "lib", str(self.root), "smoke.py"])
        entries, _ = agent.inputs(self.root, args)
        self.assertEqual(set(entries), {"smoke.py", "lib/safe.py"})
        for entry in ("../something.py", "/absolute.py", "lib/link/project.py", "lib/.env"):
            args.entry = entry
            with self.assertRaises((ValueError, agent.Failure)):
                agent.inputs(self.root, args)

    def test_drive_resolution(self):
        with patch.object(agent, "drive_roots", return_value=[self.base]):
            self.assertEqual(agent.workspace("drive://测试 project"), self.root)
            with self.assertRaises(ValueError):
                agent.workspace("drive://../outside")
        with (
            patch.object(agent, "drive_roots", return_value=[self.base, self.root]),
            self.assertRaises(agent.Failure),
        ):
            agent.workspace("drive://测试 project")

    def test_preflight_error_never_allocates(self):
        with patch.object(agent, "pack", side_effect=OSError("offline")), self.assertRaises(OSError):
            self.run_exp()
        self.assertFalse((self.last().path / "actions").exists())

    def test_data_separation(self):
        cfg = {"reader": "reader@project.iam.gserviceaccount.com", "folders": {"my": "x", "team": "y"}}
        agent.STATE.mkdir()
        agent.write_json(agent.STATE / "drive.json", cfg)
        (self.root / "probe.py").write_text(
            'import colab_data, os, json\nassert len(json.loads(os.environ["COLAB_DATA_SOURCES"])) == 2\n'
            'assert colab_data._token() == "DEMO_CREDENTIAL"\n'
        )
        with (
            patch.object(drive_auth, "mint", return_value="DEMO_CREDENTIAL"),
            patch.object(drive_auth, "folder_info", side_effect=lambda x, t: {"id": x, "driveId": None}),
        ):
            self.assertEqual(self.run_exp("probe.py", ["--data", "my", "--data", "team"]), 0)
        job = self.last()
        self.assertFalse((job.path / "vm" / (job.name + "-access.json")).exists())
        for root in (job.path, job.dest):
            for p in root.rglob("*"):
                if p.is_file() and "vm" not in p.parts:
                    self.assertNotIn(b"DEMO_CREDENTIAL", p.read_bytes())

    def test_zip_slip_and_chunks(self):
        archive = self.base / "pack.zip"
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr("../attack", b"x")
        with self.assertRaises(ValueError):
            transfer.unpack(archive, self.base / "dest")
        self.assertFalse((self.base / "attack").exists())
        with patch.object(transfer, "CHUNK", 8):
            hashes = transfer.split(archive, self.base / "chunk")
            self.assertGreater(len(hashes), 1)
            transfer.join(self.base / "chunk", hashes, self.base / "copy")
            self.assertEqual(archive.read_bytes(), (self.base / "copy").read_bytes())


class Drive(unittest.TestCase):
    def test_paging_and_shared_drive(self):
        item = {
            "name": "a.tar",
            "id": "1",
            "size": "3",
            "mimeType": "application/x-tar",
            "capabilities": {"canDownload": True},
        }
        with patch.object(colab_data, "_request") as get:
            get.return_value.__enter__.return_value.json.side_effect = [
                {"nextPageToken": "next"},
                {"files": [item]},
            ]
            self.assertEqual(next(iter(colab_data._walk("root", Path(), "shared")))["path"], "a.tar")
            self.assertEqual(get.call_args.kwargs["pageToken"], "next")
            self.assertEqual(get.call_args.kwargs["driveId"], "shared")
            self.assertEqual(get.call_args.kwargs["includeItemsFromAllDrives"], "true")

    def test_shards_and_resume(self):
        def blocks():
            yield b"ab"
            raise colab_data.requests.ConnectionError()

        item = {"id": "abc", "size": "3", "md5Checksum": hashlib.md5(b"abc").hexdigest(), "path": "x.tar"}
        with (
            tempfile.TemporaryDirectory() as root,
            patch.dict(os.environ, COLAB_DATA_DIR=root),
            patch.object(colab_data, "files", return_value=[item]),
            patch.object(colab_data, "_request") as get,
            patch.object(colab_data.time, "sleep"),
        ):
            resp = get.return_value.__enter__.return_value
            type(resp).status_code = unittest.mock.PropertyMock(side_effect=[200, 206])
            resp.iter_content.side_effect = [blocks(), [b"c"]]
            for path in colab_data.shards("train", ".tar"):
                self.assertEqual(path.read_bytes(), b"abc")
            self.assertFalse(path.exists())
            self.assertEqual(get.call_args.kwargs["offset"], 2)

    def test_scopes_and_token_isolation(self):
        with (
            patch("colab_cli.auth.get_credentials") as source,
            patch("google.auth.impersonated_credentials.Credentials") as make,
        ):
            make.return_value.token = "short-lived"
            token = drive_auth.mint("reader@demo.iam.gserviceaccount.com", "oauth2")
            self.assertEqual(token, "short-lived")
            self.assertEqual(
                make.call_args.kwargs["target_scopes"], ["https://www.googleapis.com/auth/drive.readonly"]
            )
            self.assertEqual(make.call_args.kwargs["lifetime"], 3600)
            source.return_value.credentials.with_quota_project.assert_called_once_with("demo")
