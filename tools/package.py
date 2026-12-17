"""Build the macOS distribution from an explicit file list, with stable ZIP metadata."""

import hashlib
import re
import stat
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILES = [
    ".gitignore",
    "CHANGELOG.md",
    "LICENSE",
    "README.md",
    "agent.py",
    "assets.py",
    "colab-agent",
    "colab_data.py",
    "docs/guide.md",
    "docs/maintenance.md",
    "drive_auth.py",
    "drive_upload.py",
    "examples/drive_probe.py",
    "examples/smoke.py",
    "global.md",
    "install.command",
    "remote.py",
    "requirements.in",
    "requirements.lock",
    "setup-reader.sh",
    "skills/colab-agent/SKILL.md",
    "skills/colab-agent/agents/openai.yaml",
    "tests/fake_colab.py",
    "tests/install.sh",
    "tests/launchd.py",
    "tests/test_agent.py",
    "tests/test_drive_upload.py",
    "tests/test_sessions.py",
    "tests/test_upload.py",
    "tools/package.py",
    "transfer.py",
    "verify.command",
]
EXECUTABLES = {"colab-agent", "install.command", "verify.command", "setup-reader.sh"}


def build():
    version = re.search(r'^VERSION = "(\d+\.\d+\.\d+)"$', (ROOT / "agent.py").read_text(), re.MULTILINE)
    if not version:
        raise ValueError("Missing version")
    dest = ROOT / "dist"
    if dest.is_symlink():
        raise ValueError("Refusing symlinked dist")
    dest.mkdir(exist_ok=True)
    archive = dest / f"colab-agent-v{version[1]}-macos.zip"
    checksums = dest / "SHA256SUMS"
    if archive.is_symlink() or checksums.is_symlink():
        raise ValueError("Refusing symlinked output")
    with zipfile.ZipFile(archive, "w") as package:
        for name in sorted(FILES):
            source = ROOT / name
            if not source.is_file() or source.resolve() != source:
                raise ValueError(f"Missing or linked source: {name}")
            entry = zipfile.ZipInfo(f"colab-agent/{name}")
            entry.create_system = 3
            mode = 0o755 if name in EXECUTABLES else 0o644
            entry.external_attr = (stat.S_IFREG | mode) << 16
            package.writestr(
                entry, source.read_bytes(), compress_type=zipfile.ZIP_DEFLATED, compresslevel=9
            )
    checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
    checksums.write_text(f"{checksum}  {archive.name}\n", encoding="ascii")
    print(checksums.read_text().strip())


if __name__ == "__main__":
    build()
