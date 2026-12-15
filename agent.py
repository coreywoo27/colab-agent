"""Command-line controller for one named, isolated Colab session per experiment."""

import argparse
import contextlib
import fcntl
import hashlib
import io
import json
import os
import plistlib
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import termios
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path

import assets
import colab_data
import drive_auth
import drive_upload
from transfer import (
    MAX_BYTES,
    MAX_FILES,
    MIN_UPLOAD,
    digest,
    join,
    pack,
    relative,
    unpack,
)

VERSION = "0.1.0"
HERE = Path(__file__).resolve().parent
STATE = Path.home() / ".local/state/colab-agent"
CLI = Path(sys.executable).parent / "colab"
AUTH = os.environ.get("COLAB_AGENT_AUTH", "oauth2")
POLL = 20
MAX_ERRORS = 9
RUNS = "colab-runs"
RUN_ID = re.compile(r"ca-[a-f0-9]{12}")
EXCLUDE = {
    "node_modules",
    "venv",
    "__pycache__",
    RUNS,
    "outputs",
    "checkpoints",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "rclone.conf",
}
SECRET = re.compile(
    r"credential|secret|token[.]|service[-_]?account|[.](?:key|pem|p12|pfx|kdbx)$", re.IGNORECASE
)


class Failure(Exception):
    pass


class Busy(Failure):
    pass


class Transport(Failure):
    pass


class Transient(Transport):
    """Only retry idempotent file transfers after transient failures."""


def write_json(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as stream:
        tmp = Path(stream.name)
        try:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def drive_roots():
    folders = (Path.home() / "Library/CloudStorage").glob("GoogleDrive-*")
    return sorted(
        {
            (p / d).resolve()
            for p in folders
            for d in ("My Drive", "我的云端硬盘", "我的雲端硬碟")
            if (p / d).is_dir()
        }
    )


def workspace(value):
    if value.startswith("drive://"):
        roots = drive_roots()
        if len(roots) != 1:
            raise Failure("无法唯一确定 Google Drive 账号，请用完整的本地工作区路径")
        path = (roots[0] / relative(value[8:])).resolve(strict=True)
        if not path.is_relative_to(roots[0]):
            raise Failure("路径超出 Drive 目录")
    else:
        path = Path(value).expanduser().resolve(strict=True)
    if not path.is_dir() or path in (Path("/"), Path.home()) or (path / RUNS).is_symlink():
        raise Failure("需要独立项目目录，结果目录不能是符号链接")
    return path


def checked(root, name):
    p = root
    for component in relative(name).parts:
        p = p / component
        if p.is_symlink():
            raise Failure(f"拒绝符号链接 {p}")
    return p


def selected(root, items, *, required=(), restore_id=None, persistent=False):
    entries = {}
    skipped = []
    total = 0

    def add(path, name, explicit=False, restore=False):
        nonlocal total
        if (
            path.is_symlink()
            or name.name.startswith(".")
            or SECRET.search(name.name)
            or (not restore and name.name.lower() in EXCLUDE)
        ):
            if explicit:
                raise Failure(f"输入路径被排除 {name}")
            skipped.append(str(name))
            return
        if path.is_dir():
            for p in sorted(path.iterdir()):
                add(p, name / p.name, restore=restore)
        elif path.is_file():
            if str(name) not in entries:
                entries[str(name)] = path
                total += path.stat().st_size
                if len(entries) > MAX_FILES:
                    raise Failure("单包超过 50000 个文件，请分片准备数据")
                if not persistent and total > MAX_BYTES:
                    raise Failure("CLI 输入超过 2 GiB，请将训练数据移至 drive-upload、--stage 或 --data")
        else:
            raise Failure(f"输入不存在或不是普通文件 {path}")

    for item in items:
        name = relative(item)
        if any(c.startswith(".") or c.lower() in EXCLUDE or SECRET.search(c) for c in name.parts):
            raise Failure(f"输入路径被排除 {name}")
        path = checked(root, item)
        if item in required and not path.is_file():
            raise Failure(f"需要文件 {item}")
        add(path, name, explicit=True)
    if restore_id:
        old = checked(root, f"{RUNS}/{restore_id}")
        attempts = checked(old, "attempts")
        roots = sorted(
            (f for f in attempts.glob("*") if f.name.isdigit()), key=lambda f: int(f.name), reverse=True
        ) + [old]
        for folder in [
            p for base in roots for p in [base / "result", *sorted(base.glob("snapshot-*"), reverse=True)]
        ]:
            ckpt = checked(old, str(folder.relative_to(old)) + "/checkpoints")
            if ckpt.is_dir() and any(ckpt.iterdir()):
                add(ckpt, Path("checkpoints"), explicit=True, restore=True)
                break
        if any(k.startswith("checkpoints/") for k in entries):
            index = STATE / restore_id / (fingerprint(str(folder)) + ".checkpoints.json")
            if index.exists():
                expected = json.loads(index.read_text())
                if expected != {
                    name: digest(src) for name, src in entries.items() if name.startswith("checkpoints/")
                }:
                    raise Failure("检查点已被修改，请核对原任务快照")
        if not any(k.startswith("checkpoints/") for k in entries):
            raise Failure("没有可恢复的检查点文件")
    if not entries:
        raise Failure("没有可传输的文件")
    return entries, {
        "bytes": total,
        "files": sorted(entries),
        "skipped": skipped,
        "cloud_only_bytes": sum(
            p.stat().st_size for p in entries.values() if getattr(p.stat(), "st_flags", 0) & 0x40000000
        ),
    }


def publish(args):
    """Publish explicitly selected stable data with Drive for Desktop, without a VM."""
    root = workspace(args.workspace)
    folder = workspace(args.destination)
    entries, record = selected(root, args.paths, persistent=True)
    record.update(destination=args.destination, transport="drive-desktop", source_paths=args.paths)
    if args.dry_run:
        return record
    if record["cloud_only_bytes"]:
        raise Failure("包含仅在云端的文件。请直接使用 --data 或 --stage，避免在 Mac 下载整套数据")
    if shutil.disk_usage(folder).free < record["bytes"] + 128 * 1024**2:
        raise Failure("打包空间不足，请将数据分片或直接使用 --data")
    registry = checked(root, f"{RUNS}/archives")
    registry.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder, prefix=".colab-publish-") as temp:
        tmp = Path(temp) / "publishing.tmp"
        pack(tmp, sorted(entries.items()), persistent=True)
        sha = digest(tmp)
        filename = f"ca-input-{sha}.zip"
        target = checked(folder, filename)
        # Concurrent identical writes have the same bytes. Never replace a conflicting file.
        with checked(registry, ".publish.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            reused = target.exists()
            if reused:
                if getattr(target.stat(), "st_flags", 0) & 0x40000000:
                    raise Failure(f"已有仅在云端的候选归档 {filename}，请用 --archive 核实，避免下载")
                if digest(target) != sha:
                    raise Failure("目标同名文件校验不一致，保留现有文件")
            else:
                tmp.rename(target)
            record.update(
                sha256=sha,
                name=filename,
                archive_bytes=target.stat().st_size,
                reused=reused,
                sync="unconfirmed",
                recorded_at=int(time.time()),
            )
            if args.destination.startswith("drive://"):
                record["mount_path"] = str(Path("MyDrive") / relative(args.destination[8:]) / filename)
            receipt = checked(registry, sha + ".json")
            write_json(receipt, record)
    return dict(record, receipt=str(receipt))


def default_folder():
    path = STATE / "drive.json"
    return drive_auth.config(path).get("asset_folder") if path.exists() else None


def publish_drive(args):
    root = workspace(args.workspace)
    entries, record = selected(root, args.paths, persistent=True)
    parent = drive_auth.folder(args.folder or default_folder() or "root")
    if not 1 <= args.chunk_mib <= 64:
        raise Failure("--chunk-mib 范围为 1 到 64")
    record.update(transport="drive-resumable", parent=parent, source_paths=args.paths)
    if args.dry_run:
        return record
    project = configured_project()
    if record["cloud_only_bytes"]:
        raise Failure("含仅在云端的文件。请用 --data 或 --stage，避免下载到 Mac")
    if shutil.disk_usage(STATE).free < record["bytes"] + 128 * 1024**2:
        raise Failure("本地临时打包空间不足，请分片或直接使用 --data")
    registry = checked(root, f"{RUNS}/drive-assets")
    registry.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=STATE, prefix="packing-") as temp:
        archive = Path(temp) / "input.zip"
        pack(archive, sorted(entries.items()), persistent=True)
        record["input_hashes"] = {k: digest(v) for k, v in entries.items()}
        sha = digest(archive)
        if getattr(args, "expected", sha) != sha:
            raise Failure("资产在 plan 后发生变化")
        existing = assets.receipt(root, sha)
        if existing.exists() and not getattr(args, "explicit_destination", False):
            spec = asset_spec(root, sha)
            with drive_auth.user_client(project, AUTH) as client, exclusive(registry, ".publish.lock"):
                assets.register(root, sha, spec["drive_file_id"], client, write_json)
            return dict(json.loads(existing.read_text()), reused=True, receipt=str(existing))
        with drive_auth.user_client(project, AUTH) as client:
            result = drive_upload.upload(
                client, project, parent, archive, STATE, write_json, args.chunk_mib
            )
        record.update(result)
        receipt = checked(registry, record["sha256"] + ".json")
        # Preserve the original upload evidence across deduplication. A new target
        # for the same content keeps a separate copy of the previous reference.
        with checked(registry, ".publish.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if receipt.exists():
                old = json.loads(receipt.read_text())
                if old.get("file_id") == record["file_id"] and record["reused"]:
                    for key in ("recorded_at", "resume_from", "session_restarts", "retries"):
                        if key in old:
                            record[key] = old[key]
                    record["last_verified_at"] = result["recorded_at"]
                elif old.get("file_id") != record["file_id"]:
                    history = checked(registry, "history")
                    history.mkdir(exist_ok=True)
                    write_json(
                        history / (receipt.stem + "-" + colab_data._id(old["file_id"]) + ".json"), old
                    )
            write_json(receipt, record)
    return dict(record, receipt=str(receipt))


def configured_project():
    path = STATE / "drive-project.json"
    if not path.is_file():
        raise Failure("请先执行 drive-project PROJECT_ID 设置 Mac 上传配额项目")
    return drive_upload.project_id(json.loads(path.read_text())["project"])


def asset_spec(root, sha):
    if not re.fullmatch("[0-9a-f]{64}", sha):
        raise Failure("Drive 归档需要完整 SHA-256")
    receipt = checked(root, f"{RUNS}/drive-assets/{sha}.json")
    record = json.loads(receipt.read_text())
    if record.get("sha256") != sha or record.get("sync") != "verified":
        raise Failure("Drive 归档记录不匹配或未完成验证")
    return {"drive_file_id": colab_data._id(record["file_id"]), "sha256": sha}


def archive_specs(args):
    specs = []
    for value in args.archive:
        alias, _, sha = value.partition(":")
        if not re.fullmatch("[0-9a-f]{64}", sha):
            raise Failure("--archive 需要 目录别名:完整SHA256")
        specs.append({"alias": drive_auth.alias(alias), "sha256": sha})
    specs.extend(asset_spec(args.workspace, sha) for sha in args.drive_asset)
    for value in args.mount_archive:
        path = relative(value)
        match = re.fullmatch(r"ca-input-([0-9a-f]{64})[.]zip", path.name)
        if not match or path.parts[0] not in ("MyDrive", "Shareddrives"):
            raise Failure("--mount-archive 需要 MyDrive/目录/ca-input-<SHA256>.zip 或 Shareddrives 路径")
        specs.append({"mount_path": str(path), "sha256": match[1]})
    if len({s["sha256"] for s in specs}) != len(specs):
        raise Failure("重复引用同一归档")
    return specs


def inputs(root, args):
    args.workspace = root
    args.entry = str(relative(args.entry))
    if args.requirements:
        args.requirements = str(relative(args.requirements))
    chosen = list(args.include)
    cloud = []
    if args.auto and (STATE / "drive.json").exists():
        config = drive_auth.config(STATE / "drive.json")
        for item in args.include:
            local = str(checked(root, item))
            binding = config.get("local_routes", {}).get(local)
            if binding:
                chosen.remove(item)
                alias = binding["alias"]
                if alias not in args.data + args.stage:
                    getattr(args, binding["mode"]).append(alias)
                cloud.append(
                    {"path": item, "alias": alias, "mode": "data" if alias in args.data else "stage"}
                )
    entries, details = selected(
        root,
        [args.entry, *chosen] + ([args.requirements] if args.requirements else []),
        required=(args.entry, args.requirements),
        restore_id=args.restore,
        persistent=args.auto,
    )
    if not 128 <= args.chunk_kib <= 8192 or not 10 <= args.upload_timeout <= 3600:
        raise Failure("分块范围 128–8192 KiB，单次上传超时范围 10–3600 秒")
    if args.entry.startswith("-") or not args.entry.endswith((".py", ".sh", ".ipynb")):
        raise Failure("入口应为工作区中的 .py、.sh 或 .ipynb 文件")
    if args.entry.endswith(".ipynb") and args.args:
        raise Failure("Notebook 不支持传入命令行参数")
    sources = [drive_auth.alias(x) for x in args.data + args.stage]
    if len(sources) != len(set(sources)):
        raise Failure("同一数据集只能选择一种加载方式")
    routes = []
    if args.auto:
        if args.mount_archive:
            raise Failure("自动模式不允许个人挂载")
        if details["cloud_only_bytes"] or any(
            getattr(p.stat(), "st_flags", 0) & 0x40000000 for p in entries.values()
        ):
            raise Failure("仅云端文件请移出 --include，用 --data 或 --stage 对应的授权别名")
        routes = assets.route(root, entries, args, {"asset_folder": default_folder()})
        for route in routes:
            sha = route["sha256"]
            if sha in {value.partition(":")[2] for value in args.archive}:
                route.update(action="archive", folder=None)
            elif route["action"] == "reuse" and sha not in args.drive_asset:
                args.drive_asset.append(sha)
        details.update(files=sorted(entries), bytes=sum(p.stat().st_size for p in entries.values()))
        if details["bytes"] > MAX_BYTES:
            raise Failure("CLI 包过大")
    archives = archive_specs(args)
    sources.extend(spec["alias"] for spec in archives if "alias" in spec)
    if sources or args.drive_asset:
        configured = drive_auth.config(STATE / "drive.json")["folders"]
        if set(sources) - set(configured):
            raise Failure("请先使用 drive-add 绑定数据别名")
    public = (
        assets.public_inputs(
            checked(root, args.public_inputs),
            set(details["files"]) | {k for r in routes for k in r["files"]},
        )
        if args.public_inputs
        else {}
    )
    for expected in args.expect:
        path = relative(expected)
        if len(path.parts) < 2 or path.parts[0] != "outputs" or any(k.startswith(".") for k in path.parts):
            raise Failure("--expect 需要 outputs 下的非隐藏文件")
    return entries, {
        **details,
        "cloud": cloud,
        "public": public,
        "expect": args.expect,
        "auto": args.auto,
        "assets": routes,
        "hashes": {k: digest(v) for k, v in entries.items()} if args.auto else {},
        "policy": policy(args),
        "pipeline": pipeline(root, args, entries),
        "dependencies": dependency_hashes(entries, args.requirements) if args.auto or args.pipeline else {},
        "cli_upload": {
            "chunk_kib": args.chunk_kib,
            "timeout": args.upload_timeout,
            "archive_candidates": [name for name, path in entries.items() if assets.candidate(path)],
        },
        "archives": archives,
        "entry": args.entry,
        "args": args.args,
        "hardware": args.gpu or args.tpu or "CPU",
        "requirements": args.requirements,
        "restore": args.restore,
        "data": args.data,
        "stage": args.stage,
        "snapshot_seconds": args.snapshot_seconds,
    }


def command(directory, auth, *args):
    return [str(CLI), "--auth", auth, "--config", str(directory / "sessions.json"), *args]


def invoke(cmd, timeout=120):
    try:
        run = subprocess.run(
            cmd,
            check=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            text=True,
            errors="replace",
        )
    except subprocess.TimeoutExpired:
        raise Transient(f"colab {cmd[5]} 超时") from None
    msg = run.stdout.lower()
    if any(
        s in msg
        for s in (
            "authorization code",
            "no valid default credentials",
            "could not save the oauth token",
            "invalid_grant",
        )
    ):
        raise Failure("需要本人在 Mac 终端执行 ~/.local/bin/colab-agent login 或检查 ADC 授权")
    if run.returncode:
        # A CLI traceback or HTTP exception can contain a runtime proxy token.
        if "proxyerror" in msg or "tunnel connection failed" in msg:
            raise Transient("连接 Google 的代理失败，请检查网络和系统代理后重试")
        status = re.search(
            r"\b(4\d\d|5\d\d)\s+(?:client error|server error|request timeout|too many requests|payload too large|bad gateway|service unavailable|gateway timeout)",
            msg,
        )
        if status:
            code = int(status[1])
            error = Transient if code in (408, 413, 429, 500, 502, 503, 504) else Transport
            raise error(f"colab {cmd[5]} HTTP {code}")
        if any(
            x in msg
            for x in (
                "timed out",
                "timeout",
                "connection reset",
                "connection aborted",
                "broken pipe",
                "temporarily unavailable",
                "connection refused",
                "remote disconnected",
                "max retries exceeded",
                "unexpected_eof",
            )
        ):
            raise Transient(f"colab {cmd[5]} 网络超时或连接中断")
        hint = next(
            (
                x
                for x in (
                    "401",
                    "403",
                    "404",
                    "429",
                    "503",
                    "quota",
                    "not found",
                    "too many",
                    "timeout",
                    "connection",
                    "permission",
                )
                if x in msg
            ),
            "",
        )
        raise Transport(f"colab {cmd[5]} 失败，退出码 {run.returncode} {hint}".strip())
    return run.stdout.strip()


def verify(auth, interactive=False):
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    if auth not in ("oauth2", "adc"):
        raise Failure("COLAB_AGENT_AUTH 仅支持 oauth2 和 adc")
    if interactive and auth == "oauth2" and sys.stdin.isatty():
        print("请打开 Google 授权地址，核对账号和权限，授权码仅粘贴到本终端，输入不会回显。", flush=True)
        before = termios.tcgetattr(0)
        hidden = termios.tcgetattr(0)
        hidden[3] &= ~termios.ECHO
        try:
            termios.tcsetattr(0, termios.TCSADRAIN, hidden)
            result = subprocess.run(command(STATE, auth, "sessions"), check=False)
        finally:
            termios.tcsetattr(0, termios.TCSADRAIN, before)
            print()
        if result.returncode:
            raise Failure("授权未完成")
    # In 0.8.1, sessions may swallow an ADC SystemExit on an empty local store.
    if auth == "adc":
        invoke(command(STATE, auth, "whoami"))
    invoke(command(STATE, auth, "sessions"))


def asset_keys(plan):
    return {r["sha256"]: r["files"] for r in plan["assets"]}


def dependency_hashes(entries, requirements):
    deps = {}

    def visit(name):
        if name in deps:
            return
        if name not in entries:
            raise Failure(f"请用 --include 选择依赖文件 {name}")
        deps[name] = digest(entries[name])
        for line in entries[name].read_text().splitlines():
            match = re.match(r"^\s*(?:-r|-c|--requirement|--constraint)[=\s]*([^\s#]+)", line)
            if match:
                visit(str(relative(str(Path(name).parent / match[1]))))

    if requirements:
        visit(requirements)
    return deps


def policy(args):
    accelerated = bool(args.gpu or args.tpu)
    repair = args.repair_minutes if args.repair_minutes is not None else (5 if accelerated else 20)
    maximum = args.max_minutes if args.max_minutes is not None else (60 if accelerated else 360)
    if not (
        0 <= repair <= 120
        and 1 <= maximum <= 1440
        and 0 <= args.max_repairs <= 20
        and 1 <= args.same_failure <= 20
    ):
        raise Failure("修复窗口 0–120 分钟，总时限 1–1440 分钟，修复 0–20 次，同错 1–20 次")
    if not args.auto and (
        args.static or args.cli_file or args.repair_minutes is not None or args.max_minutes is not None
    ):
        raise Failure("自动传输及时间限制需要 --auto")
    return (
        {"repair": repair, "maximum": maximum, "repairs": args.max_repairs, "same": args.same_failure}
        if args.auto
        else None
    )


def pipeline(root, args, entries):
    if not args.pipeline:
        return []
    steps = json.loads(checked(root, args.pipeline).read_text())
    if not isinstance(steps, list) or not steps:
        raise Failure("pipeline 需要非空阶段列表")
    names = set()
    outputs = set()
    for step in steps:
        if not isinstance(step, dict) or set(step) - {
            "name",
            "kind",
            "script",
            "args",
            "inputs",
            "outputs",
        }:
            raise Failure("阶段定义含未知字段")
        name = drive_auth.alias(step["name"])
        if name in names or step.get("kind", "prepare") not in (
            "prepare",
            "integrity",
            "smoke",
            "preflight",
        ):
            raise Failure("阶段名称重复或类型无效")
        names.add(name)
        if step["script"] not in entries or not step["script"].endswith((".py", ".sh")):
            raise Failure("阶段脚本需要 --include")
        for key in ("inputs", "outputs", "args"):
            if not isinstance(step.get(key, []), list) or not all(
                isinstance(x, str) for x in step.get(key, [])
            ):
                raise Failure("阶段参数需要字符串列表")
        if not set(step.get("inputs", [])) <= entries.keys():
            raise Failure("阶段依赖需要列入 CLI 输入")
        for key in step.get("outputs", []):
            path = relative(key)
            if (
                path.parts[0] != "checkpoints"
                or len(path.parts) < 2
                or any(k.startswith(".") for k in path.parts)
                or path.name.startswith("ca-stage-")
                or path in outputs
            ):
                raise Failure("阶段缓存只允许 checkpoints 下独立的可见文件，ca-stage- 前缀保留")
            outputs.add(path)
    return steps


@contextlib.contextmanager
def exclusive(folder, name="monitor.lock"):
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    with checked(folder, name).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Busy("任务正在处理，请用 status 查看") from None
        yield


def prepare_assets(args, plan):
    uploads = [r for r in plan["assets"] if r["action"] == "upload"]
    if not uploads:
        return
    cfg = drive_auth.config(STATE / "drive.json")
    folder = cfg.get("asset_folder")
    if not folder or any(r["folder"] != folder for r in uploads):
        raise Failure("未绑定自动上传目录，请先 drive-add 和 drive-default，禁止回退 CLI")
    token = drive_auth.mint(cfg["reader"], AUTH)
    aliases = {spec["alias"] for spec in plan["archives"] if "alias" in spec}
    folders = drive_auth.verify_folders(cfg, sorted(aliases | set(args.data + args.stage)), token)
    for spec in plan["archives"]:
        if "alias" in spec:
            item = colab_data.find_archive(folders[spec["alias"]], spec["sha256"], token)
            colab_data.probe_range(item, token)
        if "drive_file_id" in spec:
            assets.probe(args.workspace, spec, token, cfg["reader"], write_json)
    with drive_auth.user_client(configured_project(), AUTH) as client:
        assets.bind(dict(cfg, folders={"target": folder}), "target", client, token)
    for route in uploads:
        opts = argparse.Namespace(
            workspace=str(args.workspace),
            paths=list(route["files"]),
            folder=folder,
            chunk_mib=4,
            dry_run=False,
            expected=route["sha256"],
        )
        record = publish_drive(opts)
        spec = asset_spec(args.workspace, record["sha256"])
        assets.probe(args.workspace, spec, token, cfg["reader"], write_json)
        plan["archives"].append(spec)
        args.drive_asset.append(record["sha256"])


def fingerprint(value):
    return hashlib.sha256(value.encode()).hexdigest()


def account_key(auth):
    # Compare only the opaque digest. Never include whoami output in plans or exceptions.
    output = invoke(command(STATE, auth, "whoami"))
    match = re.search(r"^Email:\s+(\S+@\S+)$", output, re.MULTILINE)
    if not match:
        raise Failure("无法核对 Colab 身份，请确认已授权 userinfo.email")
    return fingerprint(match[1].casefold())


def timer_path(name):
    return Path.home() / "Library/LaunchAgents" / f"local.colab-agent.{identifier(name)}.plist"


def arm_timer(name):
    path = timer_path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    label = path.stem
    with path.open("xb") as f:
        plistlib.dump(
            {
                "Label": label,
                "ProgramArguments": [sys.executable, "-Es", str(HERE / "agent.py"), "cleanup", name],
                "StartInterval": 60,
                "RunAtLoad": True,
                "ProcessType": "Background",
            },
            f,
        )
    try:
        subprocess.run(
            ["/bin/launchctl", "bootstrap", f"gui/{os.getuid()}", str(path)], check=True, timeout=20
        )
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def disarm_timer(name):
    path = timer_path(name)
    if path.is_file():
        path.unlink()
        subprocess.run(
            ["/bin/launchctl", "bootout", f"gui/{os.getuid()}/{path.stem}"], timeout=20, check=False
        )


@dataclass(frozen=True)
class Attempt:
    """An immutable submission within one CLI session, with its own wire and result paths."""

    session: str
    number: int

    @property
    def wire(self):
        return self.session if self.number == 1 else f"{self.session}-a{self.number}"

    def directory(self, root):
        base = checked(root, f"{RUNS}/{self.session}")
        return base if self.number == 1 else checked(base, f"attempts/{self.number}")


class Run:
    """Session owner. The CLI selector is stable across attempts."""

    def __init__(self, name):
        self.name = identifier(name)
        self.path = STATE / name
        self.metadata = self.path / "state.json"
        self.info = json.loads(self.metadata.read_text()) if self.metadata.exists() else {}
        if self.info and self.info.get("id") != self.name:
            raise Failure("本地任务编号不匹配")

    def save(self, phase, **kwargs):
        with exclusive(self.path, "state.lock"):
            if self.metadata.exists():
                current = json.loads(self.metadata.read_text())
                if (
                    current.get("released")
                    and current.get("phase") != "preparing"
                    and not kwargs.get("released")
                ):
                    raise Failure("任务已释放")
            self.info.update(id=self.name, phase=phase, **kwargs)
            write_json(self.metadata, self.info)
        print(json.dumps(self.info, ensure_ascii=False), flush=True)

    def cmd(self, action, *args):
        return command(self.path, self.info["auth"], action, "-s", self.name, *args)

    def remote(self, suffix):
        return f"/content/{self.wire}{suffix}"

    @property
    def attempt(self):
        return Attempt(self.name, self.info.get("attempt", 1))

    @property
    def wire(self):
        return self.attempt.wire

    def ownership(self, initial=False):
        if not initial and self.info.get("account") != account_key(self.info["auth"]):
            raise Transport("Colab 身份变化，拒绝操作原 VM")
        listing = invoke(command(self.path, self.info["auth"], "sessions"))
        names = re.findall(r"^\[([^\]]+)\] (\S+) \| Hardware:", listing, re.MULTILINE)
        endpoints = [fingerprint(v) for k, v in names if k == self.name]
        if len(endpoints) != 1 or (not initial and endpoints[0] != self.info.get("owner")):
            raise Transport("无法确认原 VM 归属，请核对 sessions。断线不代表回收")
        return endpoints[0]

    def cleanup(self):
        if not self.info.get("auto"):
            return
        if self.info.get("released"):
            if self.info["phase"] != "preparing" and timer_path(self.name).exists():
                disarm_timer(self.name)
            return
        if time.time() < self.info["deadline"]:
            if self.info["phase"] in ("submitted", "running"):
                try:
                    with exclusive(self.path):
                        self.info = json.loads(self.metadata.read_text())
                        if self.info["phase"] in ("submitted", "running"):
                            self.ownership()
                            self.poll(True)
                except Busy:
                    return
            if time.time() < self.info["deadline"]:
                return
        with exclusive(self.path, "control.lock"):
            self.info = json.loads(self.metadata.read_text())
            if self.info.get("released") or time.time() < self.info["deadline"]:
                return
            self.expire()

    def expire(self):
        try:
            self._stop()
        except (Failure, OSError) as exc:
            if self.info.get("released"):
                raise
            self.save(
                self.info["phase"],
                cleanup_pending=True,
                error_code="CLEANUP_PENDING",
                next_action=f"检查网络、授权和归属后 cleanup {self.name}，可能仍在计费",
            )
            raise Failure("回收未确认，等待补偿") from exc

    @property
    def dest(self):
        root = Path(self.info["workspace"])
        return self.attempt.directory(root)

    def stop(self):
        with exclusive(self.path, "control.lock"):
            self.info = json.loads(self.metadata.read_text())
            self._stop()

    def _stop(self):
        if self.info.get("released"):
            return
        if self.info.get("auto"):
            if self.info.get("binding_pending"):
                if account_key(self.info["auth"]) != self.info["account"]:
                    raise Transport("原账号未确认")
                self.save(self.info["phase"], owner=self.ownership(initial=True), binding_pending=False)
            else:
                self.ownership()
        invoke(self.cmd("stop"))
        self.save(
            self.info["phase"] if self.info["phase"] in ("collected", "setup_failed") else "stopped",
            released=True,
            cleanup_pending=False,
            retryable=False,
            next_action="inspect_result" if self.info.get("result") else "inspect_state",
        )
        if self.info.get("auto"):
            disarm_timer(self.name)
        if self.info.get("result"):
            write_json(self.dest / "attempt.json", self.info)

    def send_token(self, token):
        with tempfile.TemporaryDirectory(dir=self.path) as temp:
            path = Path(temp) / "access.json"
            write_json(path, {"access_token": token})
            for attempt in range(3):
                try:
                    invoke(self.cmd("upload", str(path), self.remote("-access.json")))
                    break
                except Transient:
                    if attempt == 2:
                        raise
                    time.sleep(2**attempt)

    def upload_inputs(self, archive, args):
        """Only advance the file cursor after an acknowledged PUT or a matching read-back."""
        size = args.chunk_kib * 1024
        total = archive.stat().st_size
        part = archive.with_suffix(".bin")
        hashes = []
        offset = 0
        stats = {"total": total, "confirmed": 0, "parts": 0, "retries": 0, "recovered": 0}
        try:
            with archive.open("rb") as src:
                while offset < total:
                    for attempt in range(4):
                        src.seek(offset)
                        data = src.read(size)
                        if not data:
                            raise Failure("本地输入包被截断")
                        part.write_bytes(b"\xff" + data)
                        sha = digest(part)
                        # A late reply for a larger payload cannot overwrite a smaller retry.
                        suffix = f"-in-{len(hashes)}-{sha[:16]}.bin"
                        try:
                            invoke(
                                self.cmd("upload", str(part), self.remote(suffix)),
                                timeout=args.upload_timeout,
                            )
                            break
                        except Transient as exc:
                            try:
                                probe = part.with_suffix(".probe")
                                invoke(self.cmd("download", self.remote(suffix), str(probe)), timeout=30)
                                if digest(probe) == sha:
                                    stats["recovered"] += 1
                                    break
                            except Transport:
                                pass
                            if attempt == 3:
                                raise Failure(
                                    f"上传在 {offset}/{total} 字节处失败，建议将复用文件改走 Drive 归档。{exc}"
                                ) from None
                            stats["retries"] += 1
                            if "429" not in str(exc):
                                size = max(MIN_UPLOAD, size // 2)
                            print(
                                f"{self.name} 上传中断，重试偏移 {offset}，分块 {size // 1024} KiB",
                                flush=True,
                            )
                            time.sleep(2**attempt)
                    offset += len(data)
                    hashes.append(sha)
                    stats.update(confirmed=offset, parts=len(hashes), chunk_bytes=size)
                    print(f"{self.name} upload {offset}/{total}", flush=True)
        finally:
            write_json(self.dest / "upload.json", stats)
        return hashes

    def send(self, entries, plan, args, retry=False):
        if not retry:
            self.save(
                "preparing",
                workspace=str(args.workspace),
                auth=AUTH,
                released=True,
                stage="preflight",
                error_code=None,
                retryable=False,
                next_action="plan",
                auto=args.auto,
                attempt=1,
                policy=plan["policy"],
            )
            write_json(self.path / "options.json", dict(vars(args), workspace=str(args.workspace)))
        previous = None
        if retry:
            self.ownership()
            report = self.poll(False)
            if (
                report["phase"] != "finished"
                or not report.get("exit_code")
                or not report.get("cache_ready")
            ):
                raise Failure("原尝试未确认失败或缓存不可用")
            receipt = json.loads(checked(self.dest, "result/receipt.json").read_text())
            if any(
                report.get(k) != receipt.get(k)
                for k in ("id", "attempt", "hashes", "cache_sha256", "exit_code")
            ):
                raise Failure("原 VM 和本地失败回执不符")
            previous = json.loads((self.path / (self.wire + ".manifest.json")).read_text())
            if previous["wire"] != self.wire:
                raise Failure("尝试编号不符")
            if any(
                previous[k] != plan[k] for k in ("archives", "hardware", "stage", "data", "public", "cloud")
            ) or asset_keys(previous) != asset_keys(plan):
                raise Failure("静态资产或算力变化，需重新 plan")
            plan["removed"] = sorted(set(previous["hashes"]) - set(plan["hashes"]))
            entries = {
                k: v
                for k, v in entries.items()
                if previous["hashes"].get(k) != plan["hashes"][k] and not k.startswith("checkpoints/")
            }
            write_json(self.dest / "attempt.json", self.info)
            self.info.update(
                attempt=self.info["attempt"] + 1,
                snapshot=0,
                result=None,
                exit_code=None,
                error_code=None,
                retryable=False,
                next_action="resume",
                stage="setup",
            )
        plan["delta"] = sorted(entries)
        if shutil.disk_usage(self.path).free < plan["bytes"] + 128 * 1024**2:
            raise Failure("Mac 临时空间不足，请用 --data 让 Colab 直接读取 Drive")
        self.dest.mkdir(parents=True, exist_ok=retry)
        with tempfile.TemporaryDirectory(dir=self.path) as temp:
            base = Path(temp)
            archive = base / "input.zip"
            pack(archive, entries.items())
            plan.update(
                id=self.name, input_sha256=digest(archive), cli=invoke(command(STATE, AUTH, "version"))
            )
            job = {k: plan[k] for k in ("id", "entry", "args", "requirements", "snapshot_seconds")}
            job.update(
                attempt=self.info["attempt"],
                wire=self.wire,
                hashes=plan["hashes"],
                pipeline=plan["pipeline"],
                previous=previous["wire"] if previous else None,
                delta=plan["delta"],
            )
            job.update(
                auto=args.auto,
                dependencies=plan["dependencies"],
                public=plan["public"],
                expect=plan["expect"],
                asset_hashes={k: v for r in plan["assets"] for k, v in r["files"].items()},
            )
            if retry:
                job["cache_sha256"] = report["cache_sha256"]
            plan["wire"] = self.wire
            write_json(self.dest / "manifest.json", plan)
            job["archives"] = [dict(spec) for spec in plan["archives"]]
            sources = set(args.data + args.stage)
            sources.update(spec["alias"] for spec in job["archives"] if "alias" in spec)
            needs_reader = bool(sources or args.drive_asset)
            if needs_reader:
                cfg = drive_auth.config(STATE / "drive.json")
                if retry and self.info.get("reader") != cfg["reader"]:
                    raise Failure("读盘身份发生变化")
                self.info.update(reader=cfg["reader"], renew_at=time.time() + 2700)
                token = drive_auth.mint(cfg["reader"], AUTH)
                job["sources"] = drive_auth.verify_folders(cfg, sorted(sources), token)
                if retry and previous.get("sources") != job["sources"]:
                    raise Failure("数据目录绑定变化")
                plan["sources"] = job["sources"]
                write_json(self.dest / "manifest.json", plan)
                for spec in job["archives"]:
                    if "alias" in spec:
                        spec["file"] = colab_data.find_archive(
                            job["sources"][spec["alias"]], spec["sha256"], token
                        )
                        colab_data.probe_range(spec["file"], token)
                    elif "drive_file_id" in spec:
                        spec["file"] = assets.probe(args.workspace, spec, token, cfg["reader"], write_json)
                job["stage"] = args.stage
                job["stream"] = bool(args.data)
                job["module"] = (HERE / "colab_data.py").read_text()
            write_json(self.path / (self.wire + ".manifest.json"), plan)
            source = (HERE / "transfer.py").read_text() + "\n" + (HERE / "remote.py").read_text()
            driver = self.path / (self.wire + ".driver.py")
            hardware = ["--gpu", args.gpu] if args.gpu else ["--tpu", args.tpu] if args.tpu else []
            if not retry:
                if args.auto:
                    hard = time.time() + plan["policy"]["maximum"] * 60
                    self.info.update(hard_deadline=hard, deadline=hard)
                    self.info["account"] = account_key(AUTH)
                    arm_timer(self.name)
                self.save(
                    "allocating", released=False, stage="allocation", next_action="核对任务编号，不重复申请"
                )
                try:
                    invoke(self.cmd("new", *hardware), timeout=300)
                    if args.auto:
                        self.save("allocated", binding_pending=True)
                        self.info["owner"] = self.ownership(initial=True)
                        self.info["binding_pending"] = False
                except (Failure, KeyboardInterrupt):
                    self.save(
                        "allocation_unknown",
                        deadline=time.time(),
                        error_code="ALLOCATION_UNKNOWN",
                        next_action="核对 sessions，勿重复申请",
                    )
                    raise
            if retry:
                with exclusive(self.path, "control.lock"):
                    current = json.loads(self.metadata.read_text())
                    if (
                        current["released"]
                        or not current["retryable"]
                        or time.time() >= current["deadline"]
                    ):
                        raise Failure("修复窗口已结束")
                    self.info["deadline"] = self.info["hard_deadline"]
                    self.save("uploading", stage="upload", next_action="等待提交")
            else:
                self.save("uploading", stage="upload", next_action="等待提交")
            try:
                if entries:
                    job["inputs"] = self.upload_inputs(archive, args)
                else:
                    job["inputs"] = []
                    write_json(
                        self.dest / "upload.json",
                        {"total": 0, "confirmed": 0, "parts": 0, "retries": 0, "recovered": 0},
                    )
                job["tagged"] = True
                if args.mount_archive:
                    print("请核对授权账号。挂载会让此 VM 中的代码访问整个 Drive。", flush=True)
                    subprocess.run(self.cmd("drivemount"), check=True, timeout=630)
                if needs_reader and (not retry or args.data):
                    if time.time() >= self.info["renew_at"]:
                        token = drive_auth.mint(cfg["reader"], AUTH)
                        self.info["renew_at"] = time.time() + 2700
                    self.send_token(token)
                driver.write_text(
                    f"exec({source!r}, scope := {{}})\nscope['remote']({job!r}, scope['Path']('/content'))\n"
                )
                if args.auto and time.time() >= self.info["deadline"]:
                    raise Failure("已达总时限")
                self.save("submitted", stage="submitted", next_action=f"resume {self.name}")
                with (self.path / (self.wire + ".transport.log")).open("wb") as stream:
                    return subprocess.Popen(
                        self.cmd("exec", "--timeout", "0", "-f", str(driver)),
                        stdin=subprocess.DEVNULL,
                        stdout=stream,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                    )
            except (Exception, KeyboardInterrupt):
                if self.info.get("phase") == "submitted" and isinstance(
                    sys.exc_info()[1], KeyboardInterrupt
                ):
                    raise
                self.save(
                    "setup_failed",
                    deadline=time.time(),
                    error_code="SETUP_FAILED",
                    next_action="核对释放状态",
                )
                self.stop()
                raise

    def download(self, suffix, local):
        invoke(self.cmd("download", self.remote(suffix), str(local)), timeout=360)

    def collect(self, report):
        n, hashes = report["snapshot"], report["hashes"]
        if (
            type(n) is not int
            or n < 1
            or not isinstance(hashes, list)
            or not 1 <= len(hashes) <= 260
            or not all(isinstance(x, str) and re.fullmatch("[0-9a-f]{64}", x) for x in hashes)
        ):
            raise Failure("无效的远端分块清单")
        final = report["phase"] == "finished"
        target = self.dest / ("result" if final else f"snapshot-{n:06d}")
        if target.is_symlink():
            raise Failure("拒绝写入链接目录")
        if not target.exists():
            prefix = self.path / f"out-{n}"
            for i, h in enumerate(hashes):
                part = Path(f"{prefix}-{i}.bin")
                if not part.exists() or digest(part) != h:
                    self.download(f"-out-{n}-{i}.bin", part)
                    if digest(part) != h:
                        raise Transport(f"下载校验失败，分块 {i}")
            archive = self.path / "download.zip"
            join(prefix, hashes, archive)
            with tempfile.TemporaryDirectory(dir=self.dest) as tmp:
                extracted = Path(tmp) / "data"
                unpack(archive, extracted)
                if final and not (extracted / "run.log").is_file():
                    raise Failure("远端结果缺少 run.log")
                write_json(extracted / "receipt.json", {k: v for k, v in report.items() if k != "tail"})
                checkpoints = {
                    str(p.relative_to(extracted)): digest(p)
                    for p in (extracted / "checkpoints").rglob("*")
                    if p.is_file()
                }
                write_json(self.path / (fingerprint(str(target)) + ".checkpoints.json"), checkpoints)
                extracted.rename(target)
            archive.unlink()
            for i in range(len(hashes)):
                Path(f"{prefix}-{i}.bin").unlink()
        receipt = json.loads(checked(target, "receipt.json").read_text())
        if target.is_symlink() or receipt.get("hashes") != hashes or receipt.get("id") != self.name:
            raise Failure("结果路径已占用或校验不匹配")
        previous = self.info.get("snapshot")
        if final:
            if (
                type(report["exit_code"]) is not int
                or receipt.get("exit_code") != report["exit_code"]
                or receipt.get("attempt", 1) != self.info.get("attempt", 1)
            ):
                raise Failure("结果退出码或尝试编号不匹配")
            local_manifest = self.path / (self.wire + ".manifest.json")
            manifest = json.loads(
                (
                    local_manifest if local_manifest.exists() else checked(self.dest, "manifest.json")
                ).read_text()
            )
            if report["exit_code"] == 0:
                for name in manifest.get("expect", []):
                    artifact = checked(target, name)
                    if not artifact.is_file() or digest(artifact) != report.get("output_hashes", {}).get(
                        name
                    ):
                        raise Failure(f"结果验收失败 {name}")
            if report["exit_code"] == 0 and report.get("verified_archives", []) != [
                a["sha256"] for a in manifest["archives"]
            ]:
                raise Failure("结果缺少归档验证记录")
            failed = report["exit_code"] != 0
            stage = report.get("stage", "train")
            error = report.get("error_code") if failed else None
            extra = {"stage": stage, "error_code": error, "retryable": False, "next_action": "release"}
            if failed and self.info.get("auto"):
                policy = self.info["policy"]
                failures = dict(self.info.get("failures", {}))
                key = fingerprint(str((stage, error, report["exit_code"], report.get("signature", ""))))
                failures[key] = failures.get(key, 0) + 1
                finished = min(time.time(), report.get("finished_at", time.time()))
                deadline = min(self.info["hard_deadline"], finished + policy["repair"] * 60)
                can = bool(
                    report.get("cache_ready")
                    and failures[key] < policy["same"]
                    and self.info["attempt"] <= policy["repairs"]
                    and deadline > time.time()
                )
                extra.update(
                    failures=failures,
                    retryable=can,
                    deadline=deadline if can else time.time(),
                    next_action=f"retry {self.name}" if can else "inspect_result",
                )
            if self.info.get("auto") and not failed:
                extra["deadline"] = time.time()
            self.save("collected", snapshot=n, exit_code=report["exit_code"], result=str(target), **extra)
            write_json(self.dest / "attempt.json", self.info)
        else:
            self.save("running", snapshot=n, stage=report.get("stage", "running"))
        # These are rolling scratch snapshots, never the user's result directory.
        if previous and not final:
            old = self.dest / f"snapshot-{previous:06d}"
            if old.is_dir() and not old.is_symlink():
                try:
                    original = json.loads(checked(old, "receipt.json").read_text())
                    if original.get("id") == self.name and original.get("snapshot") == previous:
                        shutil.rmtree(old)
                except (OSError, ValueError, Failure):
                    print("旧的临时检查点已保留", file=sys.stderr)

    def poll(self, collect):
        local = self.path / "progress.json"
        with tempfile.TemporaryDirectory(dir=self.path) as tmp:
            incoming = Path(tmp) / "incoming.json"
            self.download(".json", incoming)
            report = json.loads(incoming.read_text())
            if report["id"] != self.name or report.get("attempt", 1) != self.info.get("attempt", 1):
                raise Failure("远端任务编号不一致")
            incoming.replace(local)
        phase = report["phase"]
        print(f"{self.name} {phase} {report['elapsed']}s", flush=True)
        if phase == "pack_error":
            raise Failure(f"结果打包失败，实例已保留。请检查 {local} 中的日志尾部")
        if (
            collect
            and phase == "running"
            and "reader" in self.info
            and not report.get("reader_done")
            and time.time() >= self.info["renew_at"]
        ):
            try:
                self.send_token(drive_auth.mint(self.info["reader"], self.info["auth"]))
            except ValueError as exc:
                raise Transport(str(exc)) from None
            self.save("running", renew_at=time.time() + 2700)
        if collect and report.get("snapshot", 0) > self.info.get("snapshot", 0):
            self.collect(report)
        return report

    def follow(self, process=None):
        errors = 0
        last, changed = None, time.monotonic()
        while self.info["phase"] != "collected":
            current = json.loads(self.metadata.read_text())
            if current.get("auto") and time.time() >= current["deadline"]:
                self.cleanup()
                raise Failure("已达到运行时限")
            if current.get("released"):
                raise Failure("任务已被停止")
            if self.info["phase"] not in ("submitted", "running"):
                raise Failure("没有可接回的执行记录，请核对状态和实例")
            try:
                report = self.poll(True)
                errors = 0
                if report["elapsed"] != last:
                    last, changed = report["elapsed"], time.monotonic()
                elif time.monotonic() - changed > 900:
                    raise Failure("远端状态已 15 分钟未更新，请检查原实例")
            except (Transport, json.JSONDecodeError) as exc:
                errors += 1
                if errors >= MAX_ERRORS:
                    raise Failure(f"连续读取失败，请检查网络和实例，使用 resume {self.name} 重连。{exc}")
                print(f"等待远端状态 ({errors}/{MAX_ERRORS}) {exc}", file=sys.stderr)
            if self.info["phase"] != "collected":
                delay = min(120, POLL * max(1, errors))
                if process and process.poll() is None:
                    try:
                        process.wait(timeout=delay)
                    except subprocess.TimeoutExpired:
                        pass
                else:
                    time.sleep(delay)
        # Keep the instance until the local result is durably published.
        if process and process.poll() is None:
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                pass
        if self.info.get("retryable") and time.time() < self.info["deadline"]:
            return 1
        for attempt in range(3):
            try:
                self.stop()
                break
            except Transport:
                if attempt == 2:
                    raise
                time.sleep(POLL)
        return 0 if self.info["exit_code"] == 0 else 1


def identifier(text):
    if not RUN_ID.fullmatch(text):
        raise argparse.ArgumentTypeError("无效任务编号")
    return text


def parse(argv):
    p = argparse.ArgumentParser(
        description="Colab 实验控制器",
        epilog="非交互命令前加 --json 输出单个 JSON 对象，例如 colab-agent --json plan --auto examples smoke.py",
    )
    p.add_argument("--version", action="version", version=f"colab-agent {VERSION}")
    commands = p.add_subparsers(dest="action", required=True)
    for op in ["login", "doctor", "list"]:
        commands.add_parser(op)
    commands.add_parser("drive-project", help="验证并记住本机上传使用的配额项目").add_argument(
        "project", nargs="?"
    )
    upload = commands.add_parser("drive-upload", help="直接上传可复用归档到 Drive，重跑同一命令续传")
    upload.add_argument("--dry-run", action="store_true")
    upload.add_argument("--chunk-mib", type=int, default=4)
    upload.add_argument(
        "--folder", default=None, help="Drive 文件夹 ID 或链接，默认已绑定资产目录，未绑定时为个人根目录"
    )
    upload.add_argument("workspace")
    upload.add_argument("paths", nargs="+")
    commands.add_parser("drive-create")
    commands.add_parser("drive-default").add_argument("alias")
    register = commands.add_parser("drive-register")
    for key in ("workspace", "sha", "file_id"):
        register.add_argument(key)
    commands.add_parser("drive-init").add_argument("reader")
    add = commands.add_parser("drive-add")
    add.add_argument("alias")
    add.add_argument("folder")
    add.add_argument("--local", help="本机已确认对应同一 Drive 目录的绝对路径")
    add.add_argument("--mode", choices=["data", "stage"], default="data")
    check = commands.add_parser("drive-check")
    check.add_argument("aliases", nargs="*")
    check.add_argument(
        "--asset",
        nargs=2,
        metavar=("WORKSPACE", "SHA256"),
        help="检查单文件共享、下载权限和 SHA-256，不申请实例",
    )
    archive = commands.add_parser("archive", help="将可复用输入打包到指定 Drive 桌面目录，不申请 VM")
    archive.add_argument("--dry-run", action="store_true")
    archive.add_argument("workspace")
    archive.add_argument("destination")
    archive.add_argument("paths", nargs="+")
    for op in ["status", "resume", "stop", "retry", "cleanup", "diagnose", "confirm-reclaimed"]:
        commands.add_parser(op).add_argument("id", type=identifier)
    for op in ["plan", "run"]:
        cmd = commands.add_parser(op)
        acc = cmd.add_mutually_exclusive_group()
        acc.add_argument("--gpu", choices=["T4", "L4", "A100", "H100", "G4"], type=str.upper)
        acc.add_argument("--tpu", choices=["v5e1", "v6e1"], type=str.lower)
        cmd.add_argument("--auto", action="store_true", help="按摘要路由，启用限时原 VM 修复和独立超时回收")
        cmd.add_argument("--cli-file", action="append", default=[], help="将已选文件显式留在 CLI 包")
        cmd.add_argument("--static", action="append", default=[], help="将已选文件标为静态资产")
        cmd.add_argument("--pipeline", help="项目阶段 JSON 文件")
        cmd.add_argument("--expect", action="append", default=[])
        cmd.add_argument("--public-inputs", help="显式声明 HTTPS、大小和摘要的项目清单")
        cmd.add_argument("--repair-minutes", type=int)
        cmd.add_argument("--max-minutes", type=int)
        cmd.add_argument("--max-repairs", type=int, default=3)
        cmd.add_argument("--same-failure", type=int, default=2)
        cmd.add_argument("--requirements")
        cmd.add_argument("--include", action="append", default=[])
        cmd.add_argument("--chunk-kib", type=int, default=1024, help="CLI 上传初始分块，默认 1024 KiB")
        cmd.add_argument("--upload-timeout", type=int, default=90, help="每次 CLI 分块上传的进程超时秒数")
        cmd.add_argument(
            "--archive", action="append", default=[], help="只读 Drive 目录别名:SHA256，可重复"
        )
        cmd.add_argument(
            "--mount-archive", action="append", default=[], help="仅本人交互运行，挂载完整 Drive 并取归档"
        )
        cmd.add_argument(
            "--drive-asset",
            action="append",
            default=[],
            help="按工作区 drive-upload 记录读取已共享的单文件，传入 SHA-256",
        )
        cmd.add_argument("--data", action="append", default=[], help="Drive 分片读取别名，可重复")
        cmd.add_argument("--stage", action="append", default=[], help="预载数据别名到 VM，可重复")
        cmd.add_argument("--restore", type=identifier)
        cmd.add_argument("--snapshot-seconds", type=int, default=300)
        cmd.add_argument("workspace")
        cmd.add_argument("entry")
        cmd.add_argument("args", nargs=argparse.REMAINDER)
    return p.parse_args(argv)


ERRORS = (Failure, OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile, subprocess.SubprocessError)


def structured(argv):
    """One machine-readable document on stdout. Keep transport and user logs out of it."""
    if not argv or argv[0] in ("login", "--json"):
        raise Failure("--json 需要非交互子命令")
    stream = io.StringIO()
    error = None
    try:
        with contextlib.redirect_stdout(stream):
            code = main(argv)
    except ERRORS as exc:
        error = exc
        code = 1
    raw = stream.getvalue().strip()
    records = []
    try:
        data = json.loads(raw)
    except ValueError:
        for line in raw.splitlines():
            if line.startswith("{"):
                try:
                    records.append(json.loads(line))
                except ValueError:
                    continue
        data = records[-1] if records else {}
    if len(argv) > 1 and RUN_ID.fullmatch(argv[1]) and not data and error is None:
        data = Run(argv[1]).info
    if argv[0] == "list":
        data = {"runs": records or ([data] if data else [])}
    if argv[0] in ("drive-upload", "archive"):
        data = {"asset": data}
    if argv[0] == "plan":
        data = {"plan": data}
    result = {"stage": argv[0], "error_code": None, "retryable": False, "next_action": "inspect", **data}
    if error is not None:
        if len(argv) > 1 and RUN_ID.fullmatch(argv[1]):
            with contextlib.suppress(Failure, ValueError, OSError):
                result.update(Run(argv[1]).info)
        before = result.get("stage") in ("run", "plan", "preflight") or argv[0].startswith("drive-")
        result.update(stage="preflight" if before else result["stage"], message=str(error))
        if not result.get("error_code") or isinstance(error, Transport):
            result["error_code"] = (
                "PREFLIGHT_BLOCKED"
                if before
                else "TRANSPORT"
                if isinstance(error, Transport)
                else "CONTROLLER_ERROR"
            )
        if before:
            result["next_action"] = str(error)
        if isinstance(error, Transport) and argv[0] == "retry":
            result.update(retryable=False, next_action="核对原实例归属及网络后 diagnose")
    elif not data and raw:
        result["message"] = raw
    if argv[0] == "plan" and data["plan"]:
        result.update(next_action="drive-default" if data["plan"]["blockers"] else "review_plan")
    print(json.dumps(result, ensure_ascii=False))
    return code


def main(argv):
    os.umask(0o077)
    if argv[:1] == ["--json"]:
        return structured(argv[1:])
    args = parse(argv)
    if args.action == "archive":
        print(json.dumps(publish(args), ensure_ascii=False, indent=2))
        return 0
    if args.action == "drive-project":
        project = drive_upload.project_id(args.project) if args.project else configured_project()
        with drive_auth.user_client(project, AUTH) as client:
            drive_upload.identity(client)
        if args.project:
            STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
            write_json(STATE / "drive-project.json", {"project": project})
        print(f"已验证 Drive API 配额项目 {project}，未申请实例")
        return 0
    if args.action == "drive-upload":
        try:
            args.explicit_destination = bool(args.folder)
            print(json.dumps(publish_drive(args), ensure_ascii=False, indent=2))
        except KeyboardInterrupt:
            raise Failure("Drive 上传已中断，保持输入不变并重跑同一命令续传") from None
        return 0
    if args.action.startswith("drive-"):
        path = STATE / "drive.json"
        STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
        if args.action == "drive-init":
            reader = drive_auth.validate_reader(args.reader)
            if path.exists() and drive_auth.config(path)["reader"] != reader:
                raise Failure("已有其他读盘账号，请先核对配置，不会覆盖")
            drive_auth.mint(reader, AUTH)
            if not path.exists():
                write_json(path, {"reader": reader, "folders": {}})
            print("专用账号签发只读凭据成功，可读取已共享的 --drive-asset，或用 drive-add 绑定已共享目录")
            return 0
        cfg = drive_auth.config(path)
        if args.action == "drive-create":
            with drive_auth.user_client(configured_project(), AUTH) as client:
                folder = assets.initialize(client)
            print(
                json.dumps(
                    {
                        "folder": folder,
                        "reader": cfg["reader"],
                        "next_action": "经授权后核对只读权限，再 drive-add assets "
                        + folder
                        + " 和 drive-default assets",
                    },
                    ensure_ascii=False,
                )
            )
            return 0
        if args.action == "drive-default":
            with drive_auth.user_client(configured_project(), AUTH) as client:
                cfg["asset_folder"] = assets.bind(
                    cfg, args.alias, client, drive_auth.mint(cfg["reader"], AUTH)
                )
            write_json(path, cfg)
            print(json.dumps({"asset_folder": cfg["asset_folder"], "reader": cfg["reader"]}))
            return 0
        if args.action == "drive-register":
            root = workspace(args.workspace)
            with (
                drive_auth.user_client(configured_project(), AUTH) as client,
                exclusive(assets.registry(root), ".publish.lock"),
            ):
                assets.register(root, args.sha, args.file_id, client, write_json)
            args.asset = [str(root), args.sha]
            args.aliases = []
        if args.action in ("drive-check", "drive-register") and args.asset:
            if args.aliases:
                raise Failure("--asset 请单独检查")
            root, sha = args.asset
            spec = asset_spec(workspace(root), sha)
            item = assets.probe(
                workspace(root), spec, drive_auth.mint(cfg["reader"], AUTH), cfg["reader"], write_json
            )
            print(f"READY 专用账号可下载归档，{item['size']} 字节，SHA-256 {sha}")
            return 0
        if args.action == "drive-add":
            name = drive_auth.alias(args.alias)
            folder = drive_auth.folder(args.folder)
            if cfg["folders"].get(name, folder) != folder:
                raise Failure("此别名已用于其他文件夹，请选择新别名")
            cfg["folders"][name] = folder
            if args.local:
                local = workspace(args.local)
                paths = cfg.setdefault("local_routes", {})
                if str(local) in paths and paths[str(local)]["alias"] != name:
                    raise Failure("本地目录已有不同绑定")
                paths[str(local)] = {"alias": name, "mode": args.mode}
            names = [name]
        else:
            names = args.aliases or list(cfg["folders"])
        token = drive_auth.mint(cfg["reader"], AUTH)
        if not names:
            print("只读令牌签发成功，未登记目录。单文件权限在 run 前检查")

        for name, folder in drive_auth.verify_folders(cfg, names, token).items():
            print(name, "Shared drive" if folder["driveId"] else "My Drive", "可列目录")
        if args.action == "drive-add":
            write_json(path, cfg)
        return 0
    if args.action in ("doctor", "login"):
        print(invoke(command(STATE, AUTH, "version")), "Drive roots:", len(drive_roots()))
        verify(AUTH, args.action == "login")
        print(f"Colab {AUTH} 已验证，未申请运行时")
        return 0
    if args.action == "list":
        for path in sorted(STATE.glob("ca-*/state.json"), key=lambda x: x.stat().st_mtime):
            print(json.dumps(json.loads(path.read_text()), ensure_ascii=False))
        return 0
    if args.action in ("plan", "run"):
        if args.snapshot_seconds < 30:
            raise Failure("检查点间隔至少 30 秒")
        args.workspace = workspace(args.workspace)
        if args.restore and args.auto:
            old = Run(args.restore)
            if not old.info.get("released") or old.info["workspace"] != str(args.workspace):
                raise Failure("先确认原任务已释放或已回收且工作区匹配")
        entries, plan = inputs(args.workspace, args)
        if args.action == "plan":
            plan["blockers"] = [
                r["sha256"] for r in plan["assets"] if r["action"] == "upload" and not r["folder"]
            ]
            print(json.dumps(plan, ensure_ascii=False, indent=2))
            return 0
        if args.mount_archive and not sys.stdin.isatty():
            raise Failure("个人 Drive 挂载需要本人在终端确认，尚未分配实例。无人值守请用 --archive")
        verify(AUTH)
        key = fingerprint(json.dumps([str(args.workspace), args.entry, args.args]))
        guard = exclusive(STATE, key + ".lock") if args.auto else contextlib.nullcontext()
        with guard, contextlib.ExitStack() as monitoring:
            if args.auto:
                for path in STATE.glob("ca-*/state.json"):
                    active = json.loads(path.read_text())
                    if active.get("task_key") == key and not active["released"]:
                        raise Failure(
                            f"已有未释放的同一任务 {path.parent.name}，先 diagnose，再 resume 或 retry"
                        )
                prepare_assets(args, plan)
            run = Run("ca-" + secrets.token_hex(6))
            run.path.mkdir(mode=0o700)
            if args.auto:
                run.info.update(task_key=key)
            monitoring.enter_context(exclusive(run.path))
            process = run.send(entries, plan, args)
            keep = monitoring.pop_all()
        with keep:
            return run.follow(process)
    run = Run(args.id)
    if not run.info:
        raise Failure("本机没有此任务记录")
    if args.action in ("status", "diagnose"):
        print(json.dumps(run.info, ensure_ascii=False))
        if args.action == "status" and run.info["phase"] in ("submitted", "running"):
            status = run.poll(False)
            print(
                json.dumps(
                    dict(
                        run.info,
                        stage=status.get("stage", "running"),
                        elapsed=status["elapsed"],
                        progress=str(run.path / "progress.json"),
                    ),
                    ensure_ascii=False,
                )
            )
        return 0
    if args.action == "cleanup":
        run.cleanup()
        return 0
    if args.action == "stop":
        run.stop()
        return 0
    with exclusive(run.path):
        run = Run(args.id)
        if args.action == "confirm-reclaimed":
            if not run.info.get("owner") or run.info.get("released"):
                raise Failure("没有待确认的 VM")
            if run.info.get("account") != account_key(run.info["auth"]):
                raise Failure("Colab 身份变化，不能据此确认回收")
            listing = invoke(command(run.path, run.info["auth"], "sessions"))
            rows = re.findall(r"^\[([^\]]+)\] (\S+) \| Hardware:", listing, re.MULTILINE)
            if not rows and "[colab] No active sessions found on server." not in listing:
                raise Failure("无法验证云端列表")
            if any(k == run.name or fingerprint(v) == run.info["owner"] for k, v in rows):
                raise Failure("原实例仍存在，请 resume 或 retry")
            run.save(
                "reclaimed",
                released=True,
                retryable=False,
                next_action="核对检查点后 --restore " + run.name,
            )
            disarm_timer(run.name)
            return 0
        if args.action == "retry":
            if (
                run.info["phase"] != "collected"
                or not run.info.get("retryable")
                or run.info.get("released")
            ):
                raise Failure("没有可重试的失败记录，请 diagnose")
            if time.time() >= run.info["deadline"]:
                run.cleanup()
                raise Failure("修复窗口已结束")
            options = argparse.Namespace(**json.loads((run.path / "options.json").read_text()))
            options.workspace = workspace(options.workspace)
            if str(options.workspace) != run.info["workspace"] or AUTH != run.info["auth"]:
                raise Failure("身份配置或工作区变化")
            entries, plan = inputs(options.workspace, options)
            process = run.send(entries, plan, options, retry=True)
            return run.follow(process)
        if (
            run.info.get("auto")
            and not run.info.get("released")
            and run.info["phase"] in ("submitted", "running")
        ):
            run.ownership()
        return run.follow()


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        sys.exit("本地监看已中断。请用 list 检查任务，再用 resume 接回或 stop 释放指定实例。")
    except ERRORS as exc:
        if sys.argv[1:2] and sys.argv[1].startswith("drive-"):
            sys.exit(str(exc))
        sys.exit(f"{exc}\n请用 list 检查未释放的任务。")
