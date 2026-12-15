"""Appended to transfer.py and executed as one foreground Colab kernel cell."""

import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import time
import traceback
import zipfile

if "pack" not in globals():  # At runtime the controller prepends transfer.py in the same cell.
    from transfer import digest, join, pack, relative, split, unpack


def files_in(folder):
    if folder.is_symlink():
        raise ValueError("不能将符号链接作为输出目录")
    for p in sorted(folder.rglob("*")):
        if p.is_symlink():
            raise ValueError(f"结果包含符号链接 {p.name}")
        if p.is_file() and not any(x.startswith(".") for x in p.relative_to(folder).parts):
            yield p


def signature(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def verified_path(folder, name):
    path = folder / relative(name)
    if path.resolve() != path or not path.is_file():
        raise ValueError(f"缓存文件无效 {name}")
    return path


def restore_files(old, wd, index, link=False):
    for key, sha in index.items():
        src = verified_path(old, key)
        if digest(src) != sha:
            raise ValueError(f"缓存内容变化 {key}")
        dest = wd / relative(key)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if link:
            os.link(src, dest)
        else:
            with src.open("rb") as source, dest.open("xb") as target:
                shutil.copyfileobj(source, target)


def stages(job, wd, report, env, out, execute, publish, base):
    chain = base
    for stage in job["pipeline"]:
        script = stage["script"]
        kind = stage.get("kind", "prepare")
        report.update(
            stage=stage["name"],
            error_code={
                "integrity": "DATA_INTEGRITY",
                "preflight": "PREFLIGHT_FAILED",
                "smoke": "SMOKE_FAILED",
            }.get(kind, "PREPARE_FAILED"),
        )
        publish("running")
        inputs = {key: digest(verified_path(wd, key)) for key in [script, *stage.get("inputs", [])]}
        key = signature([chain, stage, inputs])
        outputs = stage.get("outputs", [])
        marker = wd / "checkpoints" / ("ca-stage-" + stage["name"] + ".json")
        reusable = bool(outputs and kind == "prepare" and not job.get("stream"))
        hit = False
        if reusable and marker.is_file() and not marker.is_symlink():
            try:
                saved = json.loads(marker.read_text())
                hit = saved["key"] == key and saved["outputs"] == {
                    k: digest(verified_path(wd, k)) for k in outputs
                }
            except (KeyError, OSError, ValueError, TypeError):
                pass
        if not hit:
            marker.unlink(missing_ok=True)
            for path in outputs:
                target = wd / relative(path)
                if target.resolve() != target:
                    raise ValueError("阶段输出含链接")
                target.unlink(missing_ok=True)
            code = execute(
                ["bash" if script.endswith(".sh") else sys.executable, script, *stage.get("args", [])],
                env,
                out,
            )
            if code:
                return code
        hashes = {k: digest(verified_path(wd, k)) for k in outputs}
        if reusable and not hit:
            tmp = marker.with_name("." + marker.name + ".tmp")
            with tmp.open("x") as f:
                json.dump({"key": key, "outputs": hashes}, f)
            tmp.replace(marker)
        chain = signature([key, hashes])
        report.setdefault("stages", []).append({"name": stage["name"], "key": key, "reused": hit})
    return 0


def fetch_public(wd, key, source):
    import requests

    target = wd / relative(key)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.resolve() != target or target.exists():
        raise ValueError("公开来源路径冲突")
    with requests.Session() as client:
        client.trust_env = False
        with (
            client.get(source["url"], stream=True, allow_redirects=False, timeout=(15, 90)) as response,
            target.open("xb") as f,
        ):
            if response.status_code != 200:
                raise ValueError("公开来源无法直接下载")
            for chunk in response.iter_content(1024**2):
                if f.tell() + len(chunk) > source["bytes"]:
                    raise ValueError("公开来源超出声明大小")
                f.write(chunk)
    if target.stat().st_size != source["bytes"] or digest(target) != source["sha256"]:
        raise ValueError("公开来源完整性验证失败")


def remote(job, root):
    name = job.get("wire", job["id"])
    prior = job.get("previous")
    wd = root / name
    log = root / f"{name}.log"
    status = root / f"{name}.json"
    started = time.monotonic()
    report = {
        "id": job["id"],
        "attempt": job.get("attempt", 1),
        "stage": "inputs",
        "error_code": "INPUT_INTEGRITY",
        "phase": "starting",
        "python": platform.python_version(),
    }
    number = 0

    def publish(phase):
        report.update(phase=phase, elapsed=int(time.monotonic() - started))
        with log.open("rb") as f:
            f.seek(max(0, f.seek(0, 2) - 4096))
            report["tail"] = f.read().decode(errors="replace")
        tmp = status.with_suffix(".tmp")
        tmp.write_text(json.dumps(report))
        tmp.replace(status)

    def snapshot(final):
        nonlocal number
        number += 1
        prefix = root / f"{name}-out-{number}"
        entries = [(str(p.relative_to(wd)), p) for p in files_in(wd / "checkpoints")]
        if final:
            entries.extend((str(p.relative_to(wd)), p) for p in files_in(wd / "outputs"))
            entries.append(("run.log", log))
        archive = root / f"{name}.zip"
        pack(archive, entries)
        hashes = split(archive, prefix)
        archive.unlink()
        report.update(snapshot=number, hashes=hashes)
        for old in root.glob(f"{name}-out-{number - 2}-*.bin"):
            old.unlink()

    def execute(argv, env, out):
        with subprocess.Popen(
            argv,
            cwd=wd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        ) as proc:
            last_save = time.monotonic()
            previous = []
            while True:
                try:
                    return proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
                if time.monotonic() - last_save >= job["snapshot_seconds"]:
                    try:
                        current = [
                            (str(p), p.stat().st_mtime_ns, p.stat().st_size)
                            for p in files_in(wd / "checkpoints")
                        ]
                        if current and current != previous:
                            snapshot(False)
                            previous = current
                    except (OSError, ValueError) as exc:
                        print(f"Checkpoint skipped: {exc}", file=out, flush=True)
                    last_save = time.monotonic()
                publish("running")

    # A second submission must not truncate a live run or restart an experiment.
    with log.open("x", buffering=1) as out:
        publish("starting")
        code = 1
        try:
            prefix = root / f"{name}-in"
            bundle = root / f"{name}.zip"
            if prior and not job["inputs"] and not job["delta"]:
                wd.mkdir()
            else:
                join(prefix, job["inputs"], bundle, tagged=job.get("tagged", False))
                unpack(bundle, wd)
                bundle.unlink()
            for part in root.glob(f"{name}-in-*.bin"):
                part.unlink()
            for folder in ("outputs", "checkpoints"):
                (wd / folder).mkdir(exist_ok=True)
            cache = {}
            if prior:
                old = root / prior
                cache_path = root / f"{prior}-cache.json"
                if digest(cache_path) != job["cache_sha256"]:
                    raise ValueError("缓存清单已变化")
                cache = json.loads(cache_path.read_text())
                unchanged = {
                    k: v
                    for k, v in job["hashes"].items()
                    if k not in job["delta"] and not k.startswith("checkpoints/")
                }
                restore_files(old, wd, unchanged)
                for src in files_in(old / "checkpoints"):
                    target = wd / src.relative_to(old)
                    target.parent.mkdir(exist_ok=True, parents=True)
                    with src.open("rb") as source, target.open("xb") as dest:
                        shutil.copyfileobj(source, dest)
            for key, sha in job.get("hashes", {}).items():
                if prior and key.startswith("checkpoints/"):
                    continue
                if digest(verified_path(wd, key)) != sha:
                    raise ValueError(f"输入摘要不一致 {key}")
            env = dict(
                os.environ,
                COLAB_OUTPUT_DIR=str(wd / "outputs"),
                COLAB_CHECKPOINT_DIR=str(wd / "checkpoints"),
                COLAB_RUN_ID=job["id"],
                COLAB_ATTEMPT=str(report["attempt"]),
                PYTHONUNBUFFERED="1",
            )
            if "module" in job:
                library = root / f"{name}-lib"
                library.mkdir()
                (library / "colab_data.py").write_text(job["module"])
                data = root / (job["id"] + "-data")
                data.mkdir(exist_ok=bool(prior))
                access = root / f"{name}-access.json"
                if prior and not job.get("stream"):
                    report["reader_done"] = True
                else:
                    access.chmod(0o600)
                env.update(
                    COLAB_DATA_DIR=str(data),
                    COLAB_DATA_TOKEN_FILE=str(access),
                    COLAB_DATA_SOURCES=json.dumps(job["sources"]),
                    PYTHONPATH=str(library) + os.pathsep + env.get("PYTHONPATH", ""),
                )
            entry = job["entry"]
            if entry.endswith(".ipynb"):
                argv = [
                    sys.executable,
                    "-m",
                    "nbconvert",
                    "--to",
                    "notebook",
                    "--execute",
                    "--ExecutePreprocessor.timeout=-1",
                    "--output-dir",
                    str(wd / "outputs"),
                    "--output",
                    "executed.ipynb",
                    str(wd / entry),
                ]
            else:
                argv = ["bash" if entry.endswith(".sh") else sys.executable, entry, *job["args"]]
            publish("running")
            code = 0
            report.update(stage="assets", error_code="DATA_INTEGRITY")
            if prior:
                restore_files(old, wd, cache["assets"], link=True)
                for field in ("verified_archives", "archive_integrity"):
                    report[field] = cache[field]
                if report["verified_archives"] != [a["sha256"] for a in job["archives"]]:
                    raise ValueError("归档缓存清单不匹配")
                for key, sha in cache["preloaded"].items():
                    if digest(verified_path(data, key)) != sha:
                        raise ValueError("预载数据已变化")
            else:
                cache = {"assets": {}, "preloaded": {}}
            for spec in [] if prior else job.get("archives", []):
                if "mount_path" in spec:
                    mount = (root / "drive").resolve(strict=True)
                    package = (mount / relative(spec["mount_path"])).resolve(strict=True)
                    if not package.is_relative_to(mount):
                        raise ValueError("归档路径超出 Drive 挂载点")
                else:
                    code = execute(
                        [
                            sys.executable,
                            str(library / "colab_data.py"),
                            "--archive",
                            json.dumps(spec["file"]),
                        ],
                        env,
                        out,
                    )
                    if code:
                        raise RuntimeError("Drive 归档下载失败")
                    package = data / spec["file"]["path"]
                actual = digest(package)
                size = package.stat().st_size
                if actual != spec["sha256"]:
                    raise ValueError("归档 SHA-256 不匹配，实验未执行")
                report.setdefault("archive_integrity", []).append({"sha256": actual, "bytes": size})
                unpack(package, wd, merge=True)
                if job.get("auto"):
                    with zipfile.ZipFile(package) as z:
                        for key in z.namelist():
                            cache["assets"][key] = digest(verified_path(wd, key))
                if "mount_path" not in spec:
                    package.unlink()
                report.setdefault("verified_archives", []).append(spec["sha256"])
                publish("running")
            for key, source in job.get("public", {}).items():
                if not prior:
                    fetch_public(wd, key, source)
                    cache["assets"][key] = source["sha256"]
                if cache["assets"].get(key) != source["sha256"]:
                    raise ValueError("公开来源缓存摘要不匹配")
                report.setdefault("verified_public", {})[key] = source["sha256"]
            for key, sha in job.get("asset_hashes", {}).items():
                if cache["assets"].get(key) != sha:
                    raise ValueError(f"归档成员不匹配 {key}")
            if not prior and job.get("stage"):
                code = execute([sys.executable, str(library / "colab_data.py"), *job["stage"]], env, out)
                if code == 0 and job.get("auto"):
                    cache["preloaded"] = {str(p.relative_to(data)): digest(p) for p in files_in(data)}
            if "module" in job and not job.get("stream", True):
                access.unlink(missing_ok=True)
                env.pop("COLAB_DATA_TOKEN_FILE")
                report["reader_done"] = True
                publish("running")
            if code == 0:
                cache.update(
                    verified_archives=report.get("verified_archives", []),
                    archive_integrity=report.get("archive_integrity", []),
                )
                req = job["requirements"]
                dep_key = signature([platform.python_version(), job.get("dependencies", {}), req])
                report.update(
                    stage="dependencies", error_code="DEPENDENCY_FAILED", dependencies_reused=False
                )
                if req:
                    if cache.get("installed") == dep_key:
                        report["dependencies_reused"] = True
                    else:
                        cache.pop("installed", None)
                        publish("running")
                        code = execute(
                            [sys.executable, "-m", "pip", "install", "--no-input", "-r", req], env, out
                        )
                        if code == 0:
                            cache["installed"] = dep_key
                if job.get("auto"):
                    cache_path = root / f"{name}-cache.json"
                    with cache_path.open("x") as f:
                        json.dump(cache, f)
                    report.update(cache_ready=True, cache_sha256=digest(cache_path))
                if code == 0 and job.get("pipeline"):
                    base = signature(
                        [
                            dep_key,
                            cache["verified_archives"],
                            cache["preloaded"],
                            job.get("sources", {}),
                            job.get("public", {}),
                        ]
                    )
                    code = stages(job, wd, report, env, out, execute, publish, base)
                if code == 0:
                    report.update(stage="train", error_code="TRAIN_FAILED")
                    publish("running")
                    code = execute(argv, env, out)
                if code == 0:
                    if job.get("expect"):
                        report.update(stage="acceptance", error_code="OUTPUT_INVALID")
                        report["output_hashes"] = {
                            key: digest(verified_path(wd, key)) for key in job["expect"]
                        }
                    report["error_code"] = None
        except Exception:  # noqa: BLE001 - report any remote failure to the controller
            code = 1
            traceback.print_exc(file=out)
        (root / f"{name}-access.json").unlink(missing_ok=True)
        report.update(exit_code=code, finished_at=int(time.time()))
        publish("packing")
        if code:
            tail = report.get("tail", "").strip().splitlines()
            report["signature"] = signature(tail[-1:] if tail else [])
        try:
            snapshot(True)
        except Exception:  # noqa: BLE001 - report any remote failure to the controller
            traceback.print_exc(file=out)
            publish("pack_error")
            return
        publish("finished")
