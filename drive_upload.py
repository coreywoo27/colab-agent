"""Mac-only Drive v3 resumable uploads. No personal credentials reach the runtime."""

import fcntl
import hashlib
import json
import re
import sys
import time
from urllib.parse import urlsplit

import requests
from google.auth.exceptions import GoogleAuthError

from colab_data import API, _id
from transfer import digest

UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
FIELDS = "id,name,size,sha256Checksum,trashed,parents"
RETRY = (408, 429, 500, 502, 503, 504)


class DriveError(ValueError):
    pass


def project_id(value):
    if not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", value):
        raise DriveError("需要有效的 Google Cloud 项目 ID")
    return value


def session_location(url):
    # Resume URIs are capabilities. Never send OAuth headers to an arbitrary saved host.
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.netloc != "www.googleapis.com"
        or parsed.path != "/upload/drive/v3/files"
        or not parsed.query
        or parsed.fragment
    ):
        raise DriveError("Drive 续传地址无效，已停止")
    return url


def request(client, method, url, **kwargs):
    try:
        return client.request(method, url, allow_redirects=False, timeout=(15, 100), **kwargs)
    except (requests.RequestException, GoogleAuthError, OSError):
        return None


def fail(response):
    status = response.status_code if response is not None else "network"
    raise DriveError(f"Drive API {status}，检查项目配额、网络、drive.file 权限和目标文件夹")


def retryable(response):
    if response is None or response.status_code in RETRY:
        return True
    if response.status_code != 403:
        return False
    try:
        errors = response.json()["error"]["errors"]
        return any(err["reason"] in ("rateLimitExceeded", "userRateLimitExceeded") for err in errors)
    except (ValueError, KeyError, TypeError):
        return False


def call(client, method, url, **kwargs):
    for attempt in range(5):
        r = request(client, method, url, **kwargs)
        if not retryable(r):
            if r.status_code in (200, 201):
                return r
            fail(r)
        if attempt < 4:
            time.sleep(2**attempt)
    fail(r)


def identity(client):
    data = call(
        client,
        "GET",
        "https://www.googleapis.com/drive/v3/about",
        params={"fields": "user(permissionId)"},
    ).json()
    return _id(data["user"]["permissionId"])


def validate(item, sha, size, name):
    if (
        item.get("trashed")
        or item.get("name") != name
        or int(item.get("size", -1)) != size
        or item.get("sha256Checksum") != sha
    ):
        raise DriveError("云端文件名、字节数或 SHA-256 不一致，拒绝复用或覆盖")
    return _id(item["id"])


def find(client, parent, name):
    params = {
        "q": f"'{_id(parent)}' in parents and trashed = false and name = '{name}'",
        "fields": f"nextPageToken,incompleteSearch,files({FIELDS})",
        "pageSize": 2,
        "supportsAllDrives": "true",
        "includeItemsFromAllDrives": "true",
    }
    data = call(client, "GET", API, params=params).json()
    items = data.get("files", [])
    if data.get("incompleteSearch") or data.get("nextPageToken") or len(items) > 1:
        raise DriveError("目录中存在重名文件或搜索不完整，请核对目标目录")
    return items[0] if items else None


def start(client, parent, name, size, file_id):
    meta = {"id": _id(file_id), "name": name, "parents": [parent], "mimeType": "application/zip"}
    reply = call(
        client,
        "POST",
        UPLOAD,
        json=meta,
        params={"uploadType": "resumable", "supportsAllDrives": "true", "fields": FIELDS},
        headers={"X-Upload-Content-Type": "application/zip", "X-Upload-Content-Length": str(size)},
    )
    return session_location(reply.headers.get("Location", ""))


def upload(client, project, parent, archive, state, write, chunk_mib=4):
    """Return only the verified receipt. Keep the session URL in private state until completion."""
    if not 1 <= chunk_mib <= 64:
        raise DriveError("--chunk-mib 范围为 1 到 64")
    owner = identity(client)
    parent = _id(parent)
    sha = digest(archive)
    name = f"ca-input-{sha}.zip"
    size = archive.stat().st_size
    key = hashlib.sha256(f"{project}:{owner}:{parent}:{sha}".encode()).hexdigest()
    jobs = state / "drive-uploads"
    jobs.mkdir(mode=0o700, parents=True, exist_ok=True)
    checkpoint = jobs / f"{key}.json"
    progress = {
        "transport": "drive-resumable",
        "project": project,
        "parent": parent,
        "name": name,
        "sha256": sha,
        "archive_bytes": size,
        "resume_from": 0,
        "retries": 0,
        "session_restarts": 0,
    }

    def finish(item, reused=False):
        fid = validate(item, sha, size, name)
        checkpoint.unlink(missing_ok=True)
        return dict(
            progress,
            file_id=fid,
            sync="verified",
            reused=reused,
            remote_sha256=item["sha256Checksum"],
            remote_bytes=int(item["size"]),
            recorded_at=int(time.time()),
        )

    with (jobs / f"{key}.lock").open("a") as lock, archive.open("rb") as data:
        fcntl.flock(lock, fcntl.LOCK_EX)
        found = find(client, parent, name)
        if found:
            return finish(found, True)
        previous = checkpoint.exists()
        if previous:
            saved = json.loads(checkpoint.read_text())
            if saved["sha256"] != sha or saved["size"] != size or saved["key"] != key:
                raise DriveError("续传记录与当前归档不一致")
            url = session_location(saved["url"])
            file_id = _id(saved["file_id"])
        else:
            ids = call(client, "GET", API + "/generateIds", params={"count": 1, "space": "drive"}).json()
            file_id = _id(ids["ids"][0])
            url = start(client, parent, name, size, file_id)
            saved = {
                "file_id": file_id,
                "url": url,
                "key": key,
                "sha256": sha,
                "size": size,
                "confirmed": 0,
            }
            write(checkpoint, saved)
        probe = previous
        offset = 0
        stalls = 0
        chunk_size = chunk_mib * 1024**2
        while True:
            if probe:
                payload = b""
                byte_range = f"bytes */{size}"
            else:
                data.seek(offset)
                payload = data.read(chunk_size)
                if not payload:
                    raise DriveError("输入已改变，无法续传")
                byte_range = f"bytes {offset}-{offset + len(payload) - 1}/{size}"
            reply = request(
                client,
                "PUT",
                url,
                headers={
                    "Content-Range": byte_range,
                    "Content-Type": "application/zip",
                    "Content-Length": str(len(payload)),
                },
                data=payload,
            )
            code = reply.status_code if reply is not None else 0
            if code in (200, 201):
                item = reply.json()
                if item.get("id") != file_id:
                    raise DriveError("Drive 归档 ID 不匹配")
                return finish(item)
            if code == 308:
                accepted = reply.headers.get("Range")
                match = re.fullmatch(r"bytes=0-(\d+)", accepted) if accepted else None
                if accepted and not match:
                    raise DriveError("Drive 的续传 Range 格式异常")
                confirmed = int(match[1]) + 1 if match else 0
                if (
                    confirmed < offset
                    or confirmed > size
                    or (not probe and confirmed > offset + len(payload))
                ):
                    raise DriveError("Drive 返回了越界的续传位置")
                if previous:
                    progress["resume_from"] = confirmed
                    previous = False
                    print(f"Drive resume_from={confirmed} total={size}", file=sys.stderr, flush=True)
                if confirmed > offset:
                    stalls = 0
                elif not probe or confirmed == size:
                    stalls += 1
                offset = confirmed
                saved["confirmed"] = offset
                write(checkpoint, saved)
                print(f"Drive confirmed={offset} total={size}", file=sys.stderr, flush=True)
                probe = offset == size
            elif code in (404, 410):
                found = find(client, parent, name)
                if found:
                    return finish(found)
                if progress["session_restarts"]:
                    fail(reply)
                progress["session_restarts"] += 1
                progress["resume_from"] = 0
                url = start(client, parent, name, size, file_id)
                saved.update(url=url, confirmed=0)
                write(checkpoint, saved)
                print("Drive 上传会话已过期，从头重新传输", file=sys.stderr, flush=True)
                previous = probe = False
                offset = 0
            elif retryable(reply):
                stalls += 1
                progress["retries"] += 1
                if code not in (403, 429):
                    unit = 256 * 1024
                    chunk_size = max(1, chunk_size // (2 * unit)) * unit
                probe = True
            else:
                fail(reply)
            if stalls >= 6:
                raise DriveError("Drive 多次未取得进展，续传状态已保留，恢复网络后重跑原命令")
            if stalls:
                time.sleep(min(16, 2 ** (stalls - 1)))
