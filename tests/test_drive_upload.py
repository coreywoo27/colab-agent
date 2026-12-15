import json
from unittest.mock import Mock, patch

import requests
import test_agent

import agent
import colab_data
import drive_auth
import drive_upload as drive
from transfer import digest

MIB = 1024**2
LOCATION = drive.UPLOAD + "?upload_id=FIXTURE_PRIVATE"


def reply(status=200, data=None, **headers):
    return Mock(status_code=status, headers=headers, json=Mock(return_value=data))


class DriveTransfer(test_agent.Sandbox):
    def setUp(self):
        super().setUp()
        self.zip = self.base / "payload.zip"
        self.zip.write_bytes(b"a" * MIB + b"last")
        self.sha = digest(self.zip)
        self.item = {
            "id": "file",
            "name": f"ca-input-{self.sha}.zip",
            "size": str(MIB + 4),
            "sha256Checksum": self.sha,
            "capabilities": {"canDownload": True},
        }
        self.client = Mock()
        self.enterContext(patch.object(drive.time, "sleep"))
        self.query = [reply(data={"user": {"permissionId": "owner"}}), reply(data={"files": []})]
        self.begin = [*self.query, reply(data={"ids": ["file"]}), reply(Location=LOCATION)]
        self.first = reply(308, Range=f"bytes=0-{MIB - 1}")

    def transfer(self, *responses):
        self.client.request.reset_mock()
        self.client.request.side_effect = responses
        return drive.upload(
            self.client, "test-project", "root", self.zip, agent.STATE, agent.write_json, 1
        )

    def ranges(self):
        return [
            c.kwargs["headers"]["Content-Range"]
            for c in self.client.request.call_args_list
            if c.args[0] == "PUT"
        ]

    def test_restart_queries_drive_instead_of_local_offset(self):
        with self.assertRaises(KeyboardInterrupt):
            self.transfer(*self.begin, self.first, KeyboardInterrupt())
        [cp] = (agent.STATE / "drive-uploads").glob("*.json")
        self.assertEqual(cp.stat().st_mode & 0o777, 0o600)
        obj = json.loads(cp.read_text())
        obj["confirmed"] = 17
        agent.write_json(cp, obj)
        done = self.transfer(*self.query, self.first, reply(201, self.item))
        self.assertEqual(self.ranges(), [f"bytes */{MIB + 4}", f"bytes {MIB}-{MIB + 3}/{MIB + 4}"])
        self.assertEqual(done["resume_from"], MIB)
        self.assertNotIn("FIXTURE_PRIVATE", json.dumps(done))
        self.assertFalse(cp.exists())
        for call in self.client.request.call_args_list:
            self.assertFalse(call.kwargs["allow_redirects"])

    def test_ack_loss_recovers_partial_progress(self):
        received = MIB - 10
        data = self.transfer(
            *self.begin,
            requests.ReadTimeout(LOCATION),
            reply(308, Range=f"bytes=0-{received - 1}"),
            reply(200, self.item),
        )
        self.assertEqual(data["retries"], 1)
        self.assertEqual(self.ranges()[-1], f"bytes {received}-{MIB + 3}/{MIB + 4}")
        self.assertEqual(self.client.request.call_args.kwargs["data"], b"a" * 10 + b"last")

    def test_expired_session_rechecks_then_uses_same_file_id(self):
        result = self.transfer(
            *self.begin,
            reply(404),
            reply(data={"files": []}),
            reply(Location=LOCATION),
            self.first,
            reply(200, self.item),
        )
        self.assertEqual(result["session_restarts"], 1)
        self.assertEqual(
            [c.kwargs["json"]["id"] for c in self.client.request.call_args_list if c.args[0] == "POST"],
            ["file", "file"],
        )

    def test_duplicate_is_verified_before_reuse(self):
        data = self.transfer(self.query[0], reply(data={"files": [self.item]}))
        self.assertTrue(data["reused"])
        self.assertFalse(self.ranges())
        for items in ([dict(self.item, sha256Checksum="wrong")], [self.item, self.item]):
            with self.assertRaises(drive.DriveError):
                self.transfer(self.query[0], reply(data={"files": items}))

    def test_reject_bad_location_and_bad_ranges(self):
        for value in (
            LOCATION.replace("www.googleapis.com", "untrusted.invalid"),
            LOCATION.replace("https:", "http:"),
            LOCATION.replace("files?", "other?"),
        ):
            with self.assertRaises(drive.DriveError) as err:
                self.transfer(*self.begin[:-1], reply(Location=value))
            self.assertNotIn("FIXTURE_PRIVATE", str(err.exception))
            self.assertFalse(self.ranges())
        with self.assertRaises(drive.DriveError):
            self.transfer(*self.begin, reply(308, Range=f"bytes=0-{MIB + 1}"))

    def test_rate_limit_retries_without_shrinking(self):
        throttle = reply(403, {"error": {"errors": [{"reason": "userRateLimitExceeded"}]}})
        done = self.transfer(*self.begin, throttle, reply(308), self.first, reply(200, self.item))
        self.assertEqual(done["retries"], 1)
        self.assertEqual(self.ranges()[0], self.ranges()[2])

    def test_limits_and_failed_completion(self):
        with self.assertRaises(drive.DriveError):
            self.transfer(*self.begin, *[reply(503) for _ in range(6)])
        with self.assertRaises(drive.DriveError):
            self.transfer(*self.query, reply(200, dict(self.item, id="changed")))
        with self.assertRaises(drive.DriveError):
            self.transfer(*self.query, reply(200, dict(self.item, size="3")))
        with self.assertRaises(drive.DriveError) as failure:
            self.transfer(*self.query, reply(403))
        self.assertNotIn("FIXTURE_PRIVATE", str(failure.exception))
        self.assertEqual(len(self.ranges()), 1)

    def test_project_is_explicit_and_dry_run_is_local(self):
        with (
            patch("colab_cli.auth.get_credentials") as get,
            patch("google.auth.transport.requests.AuthorizedSession") as session,
        ):
            identity = get.return_value.credentials
            drive_auth.user_client("test-project", "oauth2")
            identity.with_quota_project.assert_called_once_with("test-project")
            session.assert_called_once_with(identity.with_quota_project.return_value)
            get.reset_mock()
            agent.main(["drive-upload", "--dry-run", str(self.root), "smoke.py"])
            get.assert_not_called()
            self.assertFalse(agent.STATE.exists())

    def test_unshared_asset_and_tampered_receipt_fail_before_vm(self):
        agent.STATE.mkdir()
        agent.write_json(
            agent.STATE / "drive.json", {"reader": "reader@demo.iam.gserviceaccount.com", "folders": {}}
        )
        directory = self.root / agent.RUNS / "drive-assets"
        directory.mkdir(parents=True)
        receipt = directory / f"{self.sha}.json"
        agent.write_json(receipt, {"file_id": "file", "sha256": self.sha, "sync": "verified"})
        with (
            patch.object(drive_auth, "mint", return_value="mock"),
            patch.object(colab_data, "_request") as read,
        ):
            read.side_effect = RuntimeError("Drive HTTP 404")
            with self.assertRaisesRegex(ValueError, "共享"):
                self.run_exp(extra=["--drive-asset", self.sha])
            self.assertFalse((self.last().path / "actions").exists())
            read.side_effect = None
            read.return_value.__enter__.return_value.json.side_effect = [
                dict(self.item, trashed=True),
                self.item,
            ]
            check = ["drive-check", "--asset", str(self.root), self.sha]
            with self.assertRaises(ValueError):
                agent.main(check)
            media = read.return_value.__enter__.return_value
            media.status_code = 206
            media.headers = {"Content-Range": "bytes 0-3/" + str(MIB + 4)}
            media.iter_content.return_value = iter([b"PK\x03\x04"])
            self.assertEqual(agent.main(check), 0)
            agent.write_json(receipt, {"file_id": "file", "sha256": "b" * 64, "sync": "verified"})
            with self.assertRaises(agent.Failure):
                agent.main(check)
