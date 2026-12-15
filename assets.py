"""Drive asset registry. Upload evidence and reader probes have separate lifetimes."""

import json
import re
import tempfile
import time
from pathlib import Path

import colab_data
import drive_auth
import drive_upload
from transfer import digest, pack, relative

STATIC = {
    ".npz",
    ".pt",
    ".pth",
    ".ckpt",
    ".safetensors",
    ".onnx",
    ".h5",
    ".npy",
    ".zip",
    ".gz",
    ".tar",
    ".parquet",
    ".bin",
    ".pkl",
    ".csv",
    ".hdf5",
    ".zst",
}


def candidate(path):
    return path.stat().st_size >= 4 * 1024**2 or path.suffix.lower() in STATIC


def registry(root):
    path = root / "colab-runs" / "drive-assets"
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("资产登记目录不能是链接")
    return path


def receipt(root, sha):
    if not re.fullmatch("[a-f0-9]{64}", sha):
        raise ValueError("需要完整 SHA-256")
    path = registry(root) / (sha + ".json")
    if path.is_symlink():
        raise ValueError("拒绝链接记录")
    return path


def probe(root, spec, token, reader, write):
    sha = spec["sha256"]
    path = receipt(root, sha)
    record = json.loads(path.read_text())
    fid = spec["drive_file_id"]
    if record["file_id"] != fid or record["sha256"] != sha or record["sync"] != "verified":
        raise ValueError("归档登记已变化，请重新 plan")
    state = {"reader": reader, "file_id": fid, "sha256": sha, "checked_at": int(time.time())}
    try:
        item = colab_data.asset_info(fid, sha, token)
        for field in ("archive_bytes", "remote_bytes"):
            if field in record and int(record[field]) != int(item["size"]):
                raise ValueError("登记大小与云端不一致")
        colab_data.probe_range(item, token)
    except (ValueError, RuntimeError, KeyError) as exc:
        hint = f"{exc}。核对 {fid} 原文件及 {reader} 查看和下载权限，新增共享须另获授权。修复后 drive-check --asset WORKSPACE {sha}，不要重传"
        write(path.with_suffix(".reader.json"), dict(state, status="BLOCKED", next_action=hint))
        raise ValueError(hint) from None
    write(path.with_suffix(".reader.json"), dict(state, status="READY", bytes=int(item["size"])))
    return item


def register(root, sha, fid, client, write):
    path = receipt(root, sha)
    item = drive_upload.call(
        client,
        "GET",
        colab_data.API + "/" + colab_data._id(fid),
        params={"fields": drive_upload.FIELDS, "supportsAllDrives": "true"},
    ).json()
    size = int(item["size"])
    if drive_upload.validate(item, sha, size, f"ca-input-{sha}.zip") != fid or size <= 0:
        raise ValueError("文件 ID 或大小不一致")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        old = json.loads(path.read_text())
        if old.get("file_id") != fid or old.get("sha256") != sha:
            raise ValueError("已有不同登记，保留原记录")
    else:
        old = {}
    write(
        path,
        dict(
            old,
            sha256=sha,
            file_id=fid,
            archive_bytes=size,
            remote_bytes=size,
            remote_sha256=sha,
            name=item["name"],
            sync="verified",
            registered_at=int(time.time()),
        ),
    )


def bind(cfg, alias, client, token):
    name = drive_auth.alias(alias)
    folder = cfg["folders"][name]
    if folder == "root":
        raise ValueError("自动上传需指定专用子目录")
    drive_auth.verify_folders(cfg, [name], token)
    obj = drive_upload.call(
        client,
        "GET",
        colab_data.API + "/" + colab_data._id(folder),
        params={"fields": "id,mimeType,trashed,capabilities(canAddChildren)", "supportsAllDrives": "true"},
    ).json()
    if (
        obj["id"] != folder
        or obj["mimeType"] != colab_data.FOLDER
        or obj.get("trashed")
        or not obj["capabilities"].get("canAddChildren")
    ):
        raise ValueError("应用无法写入该目录，请核对 drive.file 范围和目录权限")
    return folder


def route(root, entries, args, cfg):
    """Choose only exact file sets. Never import other files from a partially matching bundle."""
    forced = {str(relative(x)) for x in args.cli_file}
    static = {str(relative(x)) for x in args.static}
    if (
        forced & static
        or not (forced | static) <= entries.keys()
        or static & {args.entry, args.requirements}
    ):
        raise ValueError("传输覆盖冲突或路径未选中")
    pending = {
        k: v
        for k, v in entries.items()
        if k not in forced
        and not k.startswith("checkpoints/")
        and k not in (args.entry, args.requirements)
        and (candidate(v) or k in static)
    }
    routes = []
    if not pending:
        return routes
    hashes = {k: digest(v) for k, v in pending.items()}
    records = []
    for path in sorted(registry(root).glob("*.json")):
        if not re.fullmatch("[a-f0-9]{64}", path.stem):
            continue
        obj = json.loads(receipt(root, path.stem).read_text())
        if obj.get("sync") == "verified" and obj.get("sha256") == path.stem and obj.get("files"):
            records.append(obj)
    for obj in sorted(records, key=lambda o: (o["sha256"] not in args.drive_asset, -len(o["files"]))):
        keys = sorted(obj["files"])
        if (
            not set(keys) & pending.keys()
            or not set(keys) <= entries.keys()
            or set(keys) & forced
            or any(
                k not in pending and entries[k].suffix.lower() not in {".json", ".yaml", ".yml", ".txt"}
                for k in keys
            )
            or any(k.startswith("checkpoints/") or k in (args.entry, args.requirements) for k in keys)
        ):
            continue
        selected = {k: hashes[k] if k in hashes else digest(entries[k]) for k in keys}
        if obj.get("input_hashes") != selected:
            if "input_hashes" in obj:
                continue
            with tempfile.TemporaryDirectory() as tmp:
                target = Path(tmp) / "legacy.zip"
                pack(target, [(k, entries[k]) for k in keys], persistent=True)
                if digest(target) != obj["sha256"]:
                    continue
        routes.append({"action": "reuse", "sha256": obj["sha256"], "files": selected})
        for k in keys:
            pending.pop(k, None)
            del entries[k]
    # One independently versioned asset per file. Old registrations without a file list
    # can still be matched by deterministic ZIP hash.
    for key, path in pending.items():
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "asset.zip"
            pack(target, [(key, path)], persistent=True)
            sha = digest(target)
        exists = receipt(root, sha).exists()
        routes.append(
            {
                "action": "reuse" if exists else "upload",
                "sha256": sha,
                "files": {key: hashes[key]},
                "folder": None if exists else cfg.get("asset_folder"),
            }
        )
        del entries[key]
    return routes


def initialize(client):
    """Create a dedicated empty folder only. Never change permissions."""
    name = "colab-agent-assets"
    found = drive_upload.find(client, "root", name)
    if found:
        return colab_data._id(found["id"])
    ids = drive_upload.call(
        client, "GET", colab_data.API + "/generateIds", params={"count": 1, "space": "drive"}
    ).json()
    fid = colab_data._id(ids["ids"][0])
    obj = drive_upload.call(
        client,
        "POST",
        colab_data.API,
        json={"id": fid, "name": name, "mimeType": colab_data.FOLDER, "parents": ["root"]},
        params={"fields": "id"},
    ).json()
    if obj.get("id") != fid:
        raise ValueError("新目录 ID 未确认，请核对 Drive")
    return fid


def public_inputs(path, reserved):
    from urllib.parse import urlsplit

    sources = json.loads(path.read_text())
    if not isinstance(sources, dict) or not sources:
        raise ValueError("需要项目声明的公开输入清单")
    for name, source in sources.items():
        key = relative(name)
        if (
            str(key) != name
            or name in reserved
            or any(k.startswith(".") for k in key.parts)
            or key.parts[0] in ("checkpoints", "outputs", "colab-runs")
        ):
            raise ValueError("公开输入路径冲突或不可用")
        if not isinstance(source, dict) or set(source) != {"url", "sha256", "bytes"}:
            raise ValueError("公开输入需指定 url、sha256 和 bytes")
        url = urlsplit(source["url"])
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username is not None
            or url.query
            or url.fragment
            or type(source["bytes"]) is not int
            or source["bytes"] <= 0
            or not re.fullmatch("[a-f0-9]{64}", source["sha256"])
        ):
            raise ValueError("请提供无凭据的 HTTPS 地址、正整数大小及完整 SHA-256")
    return sources
