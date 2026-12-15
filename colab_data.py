"""Read binary files from My Drive and shared drives, on the VM only."""

import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from pathlib import Path, PurePosixPath

import requests

API = "https://www.googleapis.com/drive/v3/files"
FOLDER = "application/vnd.google-apps.folder"


def _id(value):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ValueError("Invalid Drive ID")
    return value


def _token():
    path = Path(os.environ["COLAB_DATA_TOKEN_FILE"])
    for _ in range(3):
        try:
            return json.loads(path.read_text())["access_token"]
        except (ValueError, FileNotFoundError):
            time.sleep(1)
    raise RuntimeError("Drive credential unavailable")


def _request(item="", token=None, offset=0, end=None, **params):
    url = API + ("/" + _id(item) if item else "")
    for attempt in range(6):
        headers = {"Authorization": "Bearer " + (token or _token()), "Accept-Encoding": "identity"}
        if offset or end is not None:
            headers["Range"] = f"bytes={offset}-{end if end is not None else ''}"
        try:
            r = requests.get(
                url,
                params=dict(params, supportsAllDrives="true"),
                headers=headers,
                stream=True,
                timeout=(15, 90),
            )
            if r.status_code in (200, 206):
                return r
            status = r.status_code
            r.close()
            if status not in (429, 500, 502, 503, 504) and not (status == 401 and not token):
                raise RuntimeError(f"Drive HTTP {status}，检查目录、只读共享、API 或下载权限")
        except requests.RequestException:
            status = "network"
        time.sleep(2**attempt)
    raise RuntimeError(f"Drive 请求未能恢复 ({status})，检查网络、配额和 Mac 端监看程序")


def folder_info(item, token):
    with _request(
        item, token=token, fields="id,mimeType,driveId,trashed,capabilities(canListChildren)"
    ) as r:
        data = r.json()
    if (
        data["mimeType"] != FOLDER
        or data.get("trashed")
        or not data.get("capabilities", {}).get("canListChildren")
    ):
        raise ValueError("需要可列出的真实 Drive 文件夹，快捷方式请使用目标目录 ID")
    return {"id": _id(data["id"]), "driveId": data.get("driveId")}


def find_archive(source, sha, token):
    """Verify an exact Drive object before allocating a VM. Do not download it to the Mac."""
    if not re.fullmatch("[0-9a-f]{64}", sha):
        raise ValueError("无效的归档摘要")
    name = f"ca-input-{sha}.zip"
    params = {
        "q": f"'{_id(source['id'])}' in parents and trashed = false and name = '{name}'",
        "fields": "nextPageToken,incompleteSearch,files(id,size,sha256Checksum,md5Checksum,capabilities(canDownload))",
        "includeItemsFromAllDrives": "true",
        "pageSize": 2,
    }
    if source.get("driveId"):
        params.update(corpora="drive", driveId=source["driveId"])
    try:
        with _request(token=token, **params) as r:
            page = r.json()
    except RuntimeError as exc:
        raise ValueError(str(exc)) from None
    matches = page.get("files", [])
    if page.get("incompleteSearch") or page.get("nextPageToken") or len(matches) != 1:
        raise ValueError(f"云端未找到唯一归档 {name}，请检查 Drive 同步、目录和重复文件")
    item = matches[0]
    if not item.get("capabilities", {}).get("canDownload") or not item.get("size"):
        raise ValueError("归档没有下载权限或缺少大小")
    if item.get("sha256Checksum") != sha:
        raise ValueError("云端归档 SHA-256 不匹配或尚未就绪")
    return dict(item, path=name)


def asset_info(file_id, sha, token):
    """Check just one shared file using the reader, before requesting compute."""
    if not re.fullmatch("[0-9a-f]{64}", sha):
        raise ValueError("无效的归档摘要")
    try:
        with _request(
            _id(file_id),
            token=token,
            fields="id,name,size,sha256Checksum,md5Checksum,trashed,capabilities(canDownload)",
        ) as response:
            item = response.json()
    except RuntimeError as exc:
        raise ValueError(f"{exc}。请确认该文件已单独共享给专用读盘账号") from None
    name = f"ca-input-{sha}.zip"
    if (
        item.get("id") != file_id
        or item.get("name") != name
        or item.get("sha256Checksum") != sha
        or not item.get("size")
        or item.get("trashed")
        or not item.get("capabilities", {}).get("canDownload")
    ):
        raise ValueError("Drive 文件身份、摘要或下载权限不匹配")
    return dict(item, path=name)


def _walk(folder, prefix, drive_id):
    params = {
        "q": f"'{_id(folder)}' in parents and trashed = false",
        "pageSize": 1000,
        "fields": "nextPageToken,incompleteSearch,files(id,name,mimeType,size,md5Checksum,capabilities(canDownload))",
        "includeItemsFromAllDrives": "true",
        "orderBy": "name",
    }
    if drive_id:
        params.update(corpora="drive", driveId=drive_id)
    seen = set()
    while True:
        with _request(**params) as response:
            page = response.json()
        if page.get("incompleteSearch"):
            raise RuntimeError("Drive 返回了不完整列表，停止以免漏掉训练样本")
        for item in page.get("files", []):
            name = item["name"]
            if name in ("", ".", "..") or "/" in name or "\\" in name or name in seen:
                raise ValueError("数据集中有重名文件或不可移植的文件名")
            seen.add(name)
            path = prefix / name
            if item["mimeType"] == FOLDER:
                yield from _walk(item["id"], path, drive_id)
            elif "size" in item and item.get("capabilities", {}).get("canDownload"):
                yield dict(item, path=str(path))
            else:
                raise ValueError(f"{path} 无法作为普通文件下载，请移走原生文档、快捷方式或受限文件")
        if not page.get("nextPageToken"):
            return
        params["pageToken"] = page["nextPageToken"]


def files(alias):
    """Yield paginated file metadata, including a dataset-relative path."""
    source = json.loads(os.environ["COLAB_DATA_SOURCES"])[alias]
    yield from _walk(source["id"], PurePosixPath(), source["driveId"])


def download(item, directory):
    """Download one file to VM scratch with bounded retries and integrity checks."""
    root = Path(directory).resolve()
    dest = (root / item["path"]).resolve()
    if not dest.is_relative_to(root) or dest.exists():
        raise ValueError("数据文件越界或已存在")
    dest.parent.mkdir(parents=True, exist_ok=True)
    size = int(item["size"])
    if shutil.disk_usage(root).free < size + 1024**3:
        raise OSError("Colab 临时磁盘不足，请改用更小的分片")
    with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
        tmp = Path(temp) / "part"
        tmp.touch()
        for attempt in range(4):
            start = tmp.stat().st_size
            try:
                with (
                    _request(item["id"], offset=start, alt="media") as r,
                    tmp.open("ab" if r.status_code == 206 else "wb") as out,
                ):
                    for chunk in r.iter_content(1024**2):
                        out.write(chunk)
            except requests.RequestException:
                time.sleep(2**attempt)
                continue
            if tmp.stat().st_size == size:
                md5 = hashlib.md5(usedforsecurity=False)
                with tmp.open("rb") as f:
                    for chunk in iter(lambda: f.read(1024**2), b""):
                        md5.update(chunk)
                if not item.get("md5Checksum") or md5.hexdigest() == item["md5Checksum"]:
                    tmp.rename(dest)
                    return dest
                tmp.write_bytes(b"")
    raise OSError("Drive 文件下载不完整或校验失败")


def shards(alias, suffix=""):
    """Each path exists only until the iterator advances. Never runs on the Mac controller."""
    for item in files(alias):
        if item["path"].endswith(suffix):
            with tempfile.TemporaryDirectory(dir=os.environ["COLAB_DATA_DIR"]) as tmp:
                yield download(item, tmp)


if __name__ == "__main__":
    import sys

    if sys.argv[1:2] == ["--archive"]:
        download(json.loads(sys.argv[2]), os.environ["COLAB_DATA_DIR"])
        sys.exit(0)
    for dataset in sys.argv[1:]:
        count = 0
        for blob in files(dataset):
            download(blob, Path(os.environ["COLAB_DATA_DIR"]) / dataset)
            count += 1
        if not count:
            raise ValueError(f"Empty dataset: {dataset}")
        print(f"{dataset}: {count} files on runtime disk", flush=True)


def probe_range(item, token):
    """Require an actual bounded media read, not just the metadata capability."""
    size = int(item["size"])
    if size < 4:
        raise ValueError("归档长度异常")
    try:
        with _request(item["id"], token=token, end=3, alt="media") as response:
            if (
                response.status_code != 206
                or response.headers.get("Content-Range") != f"bytes 0-3/{size}"
                or next(response.iter_content(4), b"") != b"PK\x03\x04"
            ):
                raise ValueError("Drive 归档范围试读失败")
    except (requests.RequestException, RuntimeError):
        raise ValueError("Drive 试读失败，请检查网络和下载权限") from None
