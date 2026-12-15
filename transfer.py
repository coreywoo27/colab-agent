"""Standard-library wire format shared by the Mac and the Colab kernel."""

import hashlib
import shutil
import stat
import zipfile
from pathlib import Path, PurePosixPath

CHUNK = 8 * 1024**2
MIN_UPLOAD = 128 * 1024
MAX_BYTES = 2 * 1024**3
MAX_FILES = 50000


def relative(name):
    p = PurePosixPath(name)
    if (
        not p.parts
        or p.is_absolute()
        or ".." in p.parts
        or "\\" in name
        or any(ord(c) < 32 for c in name)
    ):
        raise ValueError(f"不安全的相对路径 {name!r}")
    return p


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024**2), b""):
            h.update(block)
    return h.hexdigest()


def pack(archive, entries, *, persistent=False):
    total = 0
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as z:
        for count, (name, path) in enumerate(entries, 1):
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"只传输普通文件 {name}")
            total += info.st_size
            if (not persistent and total > MAX_BYTES) or count > MAX_FILES:
                raise ValueError("文件过多或超过 CLI 单包 2 GiB 限制")
            name = str(relative(name))
            if not persistent:
                z.write(path, name)
                continue
            # Stable bytes across changes to local mtimes and POSIX permissions.
            meta = zipfile.ZipInfo(name)
            meta.file_size = info.st_size
            meta.compress_type = (
                zipfile.ZIP_STORED
                if path.suffix.lower() in (".npz", ".zip", ".gz", ".jpg", ".png", ".xz", ".zst")
                else zipfile.ZIP_DEFLATED
            )
            with path.open("rb") as src, z.open(meta, "w") as dst:
                shutil.copyfileobj(src, dst, length=1024**2)
            if meta.file_size != info.st_size or path.stat().st_mtime_ns != info.st_mtime_ns:
                raise ValueError(f"打包时输入发生变化 {name}")


def unpack(archive, target, *, merge=False):
    """Only create regular files in a fresh directory. Never restore links or modes."""
    target.mkdir(exist_ok=merge)
    limit = shutil.disk_usage(target).free - 512 * 1024**2 if merge else MAX_BYTES
    total = 0
    with zipfile.ZipFile(archive) as z:
        for count, entry in enumerate(z.infolist(), 1):
            total += entry.file_size
            if total > limit or count > MAX_FILES:
                raise ValueError("解压超出限制")
            name = relative(entry.filename)
            if any(x.startswith(".") for x in name.parts) or (
                merge and name.parts[0] in ("outputs", "checkpoints", "colab-runs")
            ):
                raise ValueError("包中含隐藏文件或保留目录")
            dest = target / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            with z.open(entry) as src, dest.open("xb") as out:
                shutil.copyfileobj(src, out)


def split(archive, prefix):
    hashes = []
    with archive.open("rb") as src:
        while block := src.read(CHUNK):
            part = Path(f"{prefix}-{len(hashes)}.bin")
            # Force binary transport even if one chunk happens to be valid UTF-8.
            part.write_bytes(b"\xff" + block)
            hashes.append(digest(part))
    return hashes


def join(prefix, hashes, archive, *, tagged=False):
    if not 1 <= len(hashes) <= (MAX_BYTES + 16 * 1024**2) // (MIN_UPLOAD if tagged else CHUNK) + 4:
        raise ValueError("分块数超出限制")
    with archive.open("wb") as dst:
        for i, expected in enumerate(hashes):
            tag = f"-{expected[:16]}" if tagged else ""
            part = Path(f"{prefix}-{i}{tag}.bin")
            if digest(part) != expected:
                raise ValueError(f"分块 {i} 校验失败")
            with part.open("rb") as src:
                if src.read(1) != b"\xff":
                    raise ValueError("分块格式错误")
                shutil.copyfileobj(src, dst)
