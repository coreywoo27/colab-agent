"""Opt-in macOS integration test: real launchd, isolated state and a synthetic CLI."""

import os
import secrets
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agent


def check():
    os.umask(0o077)
    name = "ca-" + secrets.token_hex(6)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        label = f"local.colab-agent.fixture.{name}"
        timer = root / (label + ".plist")
        fake = Path(__file__).with_name("fake_colab.py").resolve()
        (root / "fake.py").write_bytes(fake.read_bytes())
        cli = root / "colab"
        cli.write_text(
            f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(root / "fake.py"))} "$@"\n'
        )
        cli.chmod(0o700)
        for module in ("agent", "assets", "colab_data", "drive_upload", "drive_auth", "transfer"):
            (root / (module + ".py")).write_bytes((agent.HERE / (module + ".py")).read_bytes())
        # Override both state and CLI before handling any command. The subprocess cannot use a real VM.
        (root / "agent.py").write_text(
            (root / "agent.py")
            .read_text()
            .replace(
                'if __name__ == "__main__":',
                f'STATE=HERE/"state"\nCLI=HERE/"colab"\ntimer_path=lambda _: HERE/"{timer.name}"\nif __name__ == "__main__":',
            )
        )
        with patch.multiple(agent, STATE=root / "state", HERE=root, timer_path=lambda _: timer):
            run = agent.Run(name)
            (run.path / "vm").mkdir(parents=True)
            run.save(
                "collected",
                auto=True,
                released=False,
                auth="oauth2",
                deadline=0,
                owner=agent.fingerprint(name + "-vm"),
                account=agent.fingerprint("test@example.org"),
            )
            try:
                agent.arm_timer(name)
                for _ in range(100):
                    if agent.Run(name).info["released"] and not timer.exists():
                        break
                    time.sleep(0.2)
                assert agent.Run(name).info["released"] and (run.path / "actions").read_text() == "stop\n"
                print("launchd cleanup OK")
            finally:
                subprocess.run(
                    ["/bin/launchctl", "bootout", f"gui/{os.getuid()}/{label}"],
                    check=False,
                    stderr=subprocess.DEVNULL,
                )


if __name__ == "__main__":
    check()
