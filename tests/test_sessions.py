import json
import os
import plistlib
import sys
from unittest.mock import patch

import test_agent

import agent
import assets
import colab_data
import drive_auth
import drive_upload
import transfer


class Auto(test_agent.Sandbox):
    def setUp(self):
        super().setUp()
        self.timer = self.enterContext(patch.object(agent, "arm_timer"))
        self.disarm = self.enterContext(patch.object(agent, "disarm_timer"))
        self.script = self.root / "main.py"
        self.script.write_text('print("fixture failure")\nraise SystemExit(7)\n')

    def start(self, *flags):
        self.assertEqual(self.run_exp("main.py", ["--auto", *flags]), 1)
        run = self.last()
        self.assertFalse(run.info["released"])
        self.assertTrue(run.info["retryable"])
        return run

    def test_repair_delta_single_vm_and_release(self):
        (self.root / "util.py").write_text("value=2")
        job = self.start("--include", "util.py")
        self.timer.assert_called_once_with(job.name)
        self.assertEqual(job.info["stage"], "train")
        self.assertEqual(job.info["error_code"], "TRAIN_FAILED")
        self.assertEqual(agent.main(["resume", job.name]), 1)
        with self.assertRaisesRegex(agent.Failure, "同一任务"):
            self.run_exp("main.py", ["--auto"])
        with agent.exclusive(job.path), self.assertRaises(agent.Failure):
            agent.main(["retry", job.name])
        self.script.write_text(
            'import util, os\nassert util.value==2 and os.environ["COLAB_ATTEMPT"]=="2"\nprint("ok")'
        )
        self.assertEqual(agent.main(["retry", job.name]), 0)
        second = agent.Run(job.name)
        self.assertTrue(second.info["released"])
        self.assertEqual(second.info["attempt"], 2)
        self.assertEqual(json.loads((second.dest / "manifest.json").read_text())["delta"], ["main.py"])
        self.assertIn("fixture failure", (job.dest / "result/run.log").read_text())
        self.assertEqual((second.dest / "result/run.log").read_text(), "ok\n")
        actions = (job.path / "actions").read_text().splitlines()
        self.assertEqual([actions.count(x) for x in ["new", "exec", "stop"]], [1, 2, 1])
        self.disarm.assert_called_once_with(job.name)
        with self.assertRaises(agent.Failure):
            agent.main(["retry", job.name])

    def test_same_failure_cap(self):
        job = self.start()
        self.assertEqual(agent.main(["retry", job.name]), 1)
        self.assertTrue(agent.Run(job.name).info["released"])
        self.assertEqual(json.loads((agent.Run(job.name).dest / "upload.json").read_text())["total"], 0)

    def test_wrong_account_blocks_stop_and_reclaim(self):
        run = self.start()
        with patch.dict(os.environ, FIXTURE_ACCOUNT="other@example.org", RECLAIMED="yes"):
            for action in ("stop", "confirm-reclaimed", "retry"):
                with self.assertRaises(agent.Failure):
                    agent.main([action, run.name])
        self.assertFalse(agent.Run(run.name).info["released"])
        self.assertNotIn("stop", (run.path / "actions").read_text())
        self.assertNotIn("test@example.org", run.metadata.read_text())

    def test_changed_checkpoint_blocks_restore(self):
        self.assertEqual(self.run_exp("smoke.py", ["--auto"]), 0)
        run = self.last()
        (run.dest / "result/checkpoints/step.json").write_text("{}")
        with self.assertRaisesRegex(agent.Failure, "已被修改"):
            self.run_exp("smoke.py", ["--auto", "--restore", run.name])
        self.assertEqual(len(list(agent.STATE.glob("ca-*/state.json"))), 1)

    def test_preflight_failure_no_training(self):
        self.script.write_text('print("TRAIN RAN")')
        (self.root / "verify.py").write_text('raise ValueError("input checksum mismatch")')
        agent.write_json(
            self.root / "pipeline.json", [{"name": "validate", "kind": "integrity", "script": "verify.py"}]
        )
        job = self.start("--include", "verify.py", "--pipeline", "pipeline.json")
        self.assertEqual(job.info["stage"], "validate")
        self.assertEqual(job.info["error_code"], "DATA_INTEGRITY")
        self.assertNotIn("TRAIN RAN", (job.dest / "result/run.log").read_text())
        (self.root / "verify.py").write_text("print('ok')")
        self.assertEqual(agent.main(["retry", job.name]), 0)

    def test_dependencies_and_stages(self):
        self.enterContext(patch.dict(os.environ, PYTHONPATH=str(self.base)))
        (self.base / "pip.py").write_text('print("install fixture")')
        (self.root / "req.txt").write_text("-r lock.txt")
        (self.root / "lock.txt").write_text("fixture==1")
        (self.root / "stage.py").write_text(
            'from pathlib import Path\nPath("checkpoints/prepared").write_text("ok")'
        )
        agent.write_json(
            self.root / "steps.json",
            [{"name": "prepare", "script": "stage.py", "outputs": ["checkpoints/prepared"]}],
        )
        job = self.start(
            "--requirements",
            "req.txt",
            "--include",
            "stage.py",
            "--include",
            "lock.txt",
            "--pipeline",
            "steps.json",
        )
        self.assertIn("install fixture", (job.dest / "result/run.log").read_text())
        self.script.write_text("raise SystemExit(8)")
        self.assertEqual(agent.main(["retry", job.name]), 1)
        second = agent.Run(job.name)
        receipt = json.loads((second.dest / "result/receipt.json").read_text())
        self.assertTrue(receipt["dependencies_reused"])
        self.assertTrue(receipt["stages"][0]["reused"])
        self.assertNotIn("install fixture", (second.dest / "result/run.log").read_text())
        (self.root / "lock.txt").write_text("fixture==2")
        self.script.write_text("print('done')")
        self.assertEqual(agent.main(["retry", job.name]), 0)
        third = agent.Run(job.name)
        receipt = json.loads((third.dest / "result/receipt.json").read_text())
        self.assertFalse(receipt["dependencies_reused"])
        self.assertFalse(receipt["stages"][0]["reused"])
        self.assertIn("install fixture", (third.dest / "result/run.log").read_text())

    def test_watchdog_compensation_and_isolation(self):
        job = self.start()
        with patch.dict(os.environ, ENDPOINT="wrong"), self.assertRaises(agent.Transport):
            agent.main(["retry", job.name])
        job.save("collected", deadline=0)
        with patch.dict(os.environ, OFFLINE="1"), self.assertRaises(agent.Failure):
            agent.main(["cleanup", job.name])
        self.assertTrue(agent.Run(job.name).info["cleanup_pending"])
        with patch.dict(os.environ, ENDPOINT="wrong"), self.assertRaises(agent.Failure):
            agent.main(["cleanup", job.name])
        self.assertNotIn("stop", (job.path / "actions").read_text())
        agent.main(["cleanup", job.name])
        agent.main(["cleanup", job.name])
        self.assertTrue(agent.Run(job.name).info["released"])
        self.assertEqual((job.path / "actions").read_text().splitlines().count("stop"), 1)

    def test_disconnect_resume_and_reclaim(self):
        self.script.write_text(
            'from pathlib import Path\nPath("checkpoints/last").write_text("saved")\nraise SystemExit(1)'
        )
        with patch.dict(os.environ, FAIL_DOWNLOAD="1"), self.assertRaises(agent.Failure):
            self.run_exp("main.py", ["--auto"])
        job = self.last()
        self.assertEqual(agent.main(["resume", job.name]), 1)
        with self.assertRaises(agent.Failure):
            agent.main(["confirm-reclaimed", job.name])
        with patch.dict(os.environ, OFFLINE="1"), self.assertRaises(agent.Failure):
            agent.main(["confirm-reclaimed", job.name])
        with patch.dict(os.environ, RECLAIMED="1"):
            agent.main(["confirm-reclaimed", job.name])
        self.assertEqual(agent.Run(job.name).info["phase"], "reclaimed")
        self.assertNotIn("stop", (job.path / "actions").read_text())
        self.script.write_text(
            'from pathlib import Path\nassert Path("checkpoints/last").read_text()=="saved"'
        )
        self.assertEqual(self.run_exp("main.py", ["--auto", "--restore", job.name]), 0)

    def test_defaults(self):
        for flags, times in [([], (20, 360)), (["--gpu", "T4"], (5, 60)), (["--tpu", "v5e1"], (5, 60))]:
            args = agent.parse(["plan", "--auto", *flags, str(self.root), "main.py"])
            p = agent.policy(args)
            self.assertEqual((p["repair"], p["maximum"]), times)

    def test_acceptance_and_background_recovery(self):
        self.script.write_text('print("returned zero")')
        run = self.start("--expect", "outputs/result.txt")
        self.assertEqual(run.info["error_code"], "OUTPUT_INVALID")
        self.script.write_text('from pathlib import Path\nPath("outputs/result.txt").write_text("result")')
        with patch.dict(os.environ, FAIL_DOWNLOAD="1"), self.assertRaises(agent.Failure):
            agent.main(["retry", run.name])
        self.assertFalse(agent.Run(run.name).info["released"])
        self.assertEqual(agent.main(["cleanup", run.name]), 0)
        final = agent.Run(run.name)
        self.assertTrue(final.info["released"])
        self.assertEqual((final.dest / "result/outputs/result.txt").read_text(), "result")
        self.assertEqual((run.path / "actions").read_text().splitlines().count("exec"), 2)

    def test_limits_and_structured_failure(self):
        import contextlib
        import io

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(
                agent.main(["--json", "run", "--auto", "--max-repairs", "0", str(self.root), "main.py"]), 1
            )
        result = json.loads(buf.getvalue())
        self.assertEqual(result["error_code"], "TRAIN_FAILED")
        self.assertTrue(result["released"])
        self.assertFalse(result["retryable"])

    def test_smoke_blocks_train(self):
        (self.root / "check.sh").write_text("exit 4")
        agent.write_json(
            self.root / "pipeline.json", [{"name": "smoke", "kind": "smoke", "script": "check.sh"}]
        )
        run = self.start("--include", "check.sh", "--pipeline", "pipeline.json")
        self.assertEqual(run.info["error_code"], "SMOKE_FAILED")
        self.assertNotIn("fixture failure", (run.dest / "result/run.log").read_text())


class Timer(test_agent.Sandbox):
    def test_timer_plist(self):
        name = "ca-123456789abc"
        path = self.base / "local.colab-agent.fixture.plist"
        with patch.object(agent, "timer_path", return_value=path), patch("agent.subprocess.run") as launch:
            agent.arm_timer(name)
            data = plistlib.loads(path.read_bytes())
            self.assertEqual(
                data["ProgramArguments"],
                [sys.executable, "-Es", str(agent.HERE / "agent.py"), "cleanup", name],
            )
            self.assertEqual(data["StartInterval"], 60)
            agent.disarm_timer(name)
            self.assertFalse(path.exists())
            self.assertEqual(launch.call_count, 2)


class Assets(test_agent.Sandbox):
    def setUp(self):
        super().setUp()
        agent.STATE.mkdir()
        agent.write_json(
            agent.STATE / "drive.json",
            {"reader": "reader@demo.iam.gserviceaccount.com", "folders": {"assets": "folder"}},
        )
        agent.write_json(agent.STATE / "drive-project.json", {"project": "test-project"})
        self.enterContext(patch.object(drive_auth, "mint", return_value="fixture"))
        self.enterContext(patch.object(drive_auth, "user_client"))
        self.data = self.root / "sample.npz"
        self.data.write_bytes(b"test" * 5000)
        self.bundle = self.base / "fixture.zip"
        transfer.pack(self.bundle, [(self.data.name, self.data)], persistent=True)
        self.sha = transfer.digest(self.bundle)
        self.size = self.bundle.stat().st_size
        self.item = {
            "name": f"ca-input-{self.sha}.zip",
            "id": "fixture",
            "size": str(self.size),
            "sha256Checksum": self.sha,
            "capabilities": {"canDownload": True},
        }
        self.get = self.enterContext(patch.object(colab_data, "_request"))
        self.response = self.get.return_value.__enter__.return_value
        self.response.json.return_value = self.item
        self.response.status_code = 206
        self.response.headers = {"Content-Range": f"bytes 0-3/{self.size}"}
        self.response.iter_content.side_effect = lambda size: iter([b"PK\x03\x04"])
        self.check = ["drive-check", "--asset", str(self.root), self.sha]
        self.record = assets.receipt(self.root, self.sha)
        self.readiness = self.record.with_suffix(".reader.json")
        self.opts = ["--auto", "--include", self.data.name]

    def register(self):
        with patch.object(drive_upload, "call") as call:
            call.return_value.json.return_value = self.item
            agent.main(["drive-register", str(self.root), self.sha, "fixture"])

    def test_unshared_repair_and_reuse(self):
        self.get.side_effect = RuntimeError("Drive HTTP 404")
        with self.assertRaisesRegex(ValueError, "不要重传"):
            self.register()
        self.assertEqual(json.loads(self.readiness.read_text())["status"], "BLOCKED")
        with patch.object(drive_upload, "upload") as upload:
            with self.assertRaisesRegex(ValueError, "共享"):
                self.run_exp(extra=self.opts)
            self.assertFalse((self.last().path / "actions").exists())
            self.get.side_effect = None
            agent.main(self.check)
            self.assertEqual(json.loads(self.readiness.read_text())["status"], "READY")
            args = agent.parse(["plan", *self.opts, str(self.root), "smoke.py"])
            entries, plan = agent.inputs(self.root, args)
            self.assertEqual(list(entries), ["smoke.py"])
            self.assertEqual(plan["assets"][0]["action"], "reuse")
            upload.assert_not_called()

    def test_bad_range_and_size(self):
        self.register()
        self.response.status_code = 200
        with self.assertRaisesRegex(ValueError, "试读"):
            self.run_exp(extra=self.opts)
        self.assertFalse((self.last().path / "actions").exists())
        self.response.json.return_value = dict(self.item, size="4")
        with self.assertRaisesRegex(ValueError, "大小"):
            agent.main(self.check)

    def test_missing_folder_no_fallback(self):
        with self.assertRaisesRegex(agent.Failure, "绑定"):
            self.run_exp(extra=self.opts)
        self.assertEqual(list(agent.STATE.glob("ca-*")), [])
        args = agent.parse(["plan", *self.opts, "--cli-file", "sample.npz", str(self.root), "smoke.py"])
        self.assertIn("sample.npz", agent.inputs(self.root, args)[0])

    def test_cloud_binding_is_explicit(self):
        src = self.root / "data"
        src.mkdir()
        (src / "sample.npz").write_bytes(b"data")
        with patch.object(drive_auth, "folder_info", return_value={"id": "folder", "driveId": None}):
            agent.main(["drive-add", "assets", "folder", "--local", str(src), "--mode", "stage"])
        args = agent.parse(["plan", "--auto", "--include", "data", str(self.root), "smoke.py"])
        entries, plan = agent.inputs(self.root, args)
        self.assertEqual(list(entries), ["smoke.py"])
        self.assertEqual(plan["stage"], ["assets"])
        self.assertFalse(plan["assets"])

    def test_bound_folder_upload_once_retry_reuses_archive(self):
        with (
            patch.object(drive_auth, "folder_info", return_value={"id": "folder", "driveId": None}),
            patch.object(drive_upload, "call") as call,
        ):
            call.return_value.json.return_value = {
                "id": "folder",
                "mimeType": colab_data.FOLDER,
                "capabilities": {"canAddChildren": True},
            }
            agent.main(["drive-default", "assets"])
            self.assertEqual(agent.default_folder(), "folder")
            self.enterContext(patch.object(agent, "arm_timer"))
            self.enterContext(patch.object(agent, "disarm_timer"))
            self.enterContext(patch.dict(os.environ, PYTHONPATH=str(self.base), ARCHIVE=str(self.bundle)))
            (self.base / "requests.py").write_text("""
import os
from pathlib import Path
class RequestException(Exception): pass
class Response:
    status_code = 200
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def iter_content(self, size):
        with (Path(os.environ["ARCHIVE"]).parent/"downloads").open("a") as f:
            f.write("download\\n")
        yield Path(os.environ["ARCHIVE"]).read_bytes()
def get(url, **kwargs):
    assert url.endswith("/files/fixture")
    return Response()
""")
            script = self.root / "train.py"
            script.write_text(
                'from pathlib import Path\nassert Path("sample.npz").stat().st_size==20000\nraise SystemExit(9)'
            )
            with patch.object(
                drive_upload,
                "upload",
                return_value={
                    "sha256": self.sha,
                    "file_id": "fixture",
                    "sync": "verified",
                    "reused": False,
                    "archive_bytes": self.size,
                },
            ) as upload:
                self.assertEqual(self.run_exp("train.py", self.opts), 1)
                run = self.last()
                self.assertEqual(run.info["exit_code"], 9)
                script.write_text(
                    'from pathlib import Path\nassert Path("sample.npz").stat().st_size==20000'
                )
                self.assertEqual(agent.main(["retry", run.name]), 0)
                self.assertEqual((self.base / "downloads").read_text(), "download\n")
                self.assertEqual(self.run_exp("train.py", self.opts), 0)
                upload.assert_called_once()
                self.assertEqual((self.base / "downloads").read_text(), "download\ndownload\n")

    def test_pinned_public_source(self):
        import remote

        source = {"url": "https://example.org/file", "bytes": 4, "sha256": agent.fingerprint("data")}
        manifest = self.root / "sources.json"
        agent.write_json(manifest, {"cache/data": source})
        self.assertIn("cache/data", assets.public_inputs(manifest, set()))
        with patch("requests.Session") as session:
            client = session.return_value.__enter__.return_value
            response = client.get.return_value.__enter__.return_value
            response.status_code = 200
            response.iter_content.return_value = [b"data"]
            remote.fetch_public(self.root, "cache/data", source)
            self.assertFalse(client.trust_env)
            self.assertFalse(client.get.call_args.kwargs["allow_redirects"])
            with self.assertRaisesRegex(ValueError, "完整性"):
                remote.fetch_public(self.root, "cache/bad", dict(source, sha256="a" * 64))
        agent.write_json(manifest, {"other": dict(source, url="https://example.org/file?private=1")})
        with self.assertRaises(ValueError):
            assets.public_inputs(manifest, set())

    def test_preflight_json(self):
        import contextlib
        import io

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(agent.main(["--json", "run", *self.opts, str(self.root), "smoke.py"]), 1)
        result = json.loads(buf.getvalue())
        self.assertEqual(result["error_code"], "PREFLIGHT_BLOCKED")
        self.assertFalse(result["retryable"])
        self.assertIn("drive-default", result["next_action"])

    def test_legacy_multifile_bundle(self):
        (self.root / "MANIFEST.json").write_text("{}")
        files = ["MANIFEST.json", self.data.name]
        transfer.pack(self.bundle, [(k, self.root / k) for k in files], persistent=True)
        sha = transfer.digest(self.bundle)
        record = assets.receipt(self.root, sha)
        record.parent.mkdir(parents=True)
        agent.write_json(record, {"sha256": sha, "file_id": "fixture", "sync": "verified", "files": files})
        opts = agent.parse(["plan", *self.opts, "--include", "MANIFEST.json", str(self.root), "smoke.py"])
        entries, plan = agent.inputs(self.root, opts)
        self.assertEqual(list(entries), ["smoke.py"])
        self.assertEqual(plan["assets"][0]["action"], "reuse")
        self.assertEqual(plan["assets"][0]["sha256"], sha)

    def test_failed_default_bind_keeps_config(self):
        path = agent.STATE / "drive.json"
        before = path.read_bytes()
        with (
            patch.object(drive_auth, "folder_info", side_effect=RuntimeError("HTTP 404")),
            self.assertRaises(ValueError),
        ):
            agent.main(["drive-default", "assets"])
        self.assertEqual(path.read_bytes(), before)
