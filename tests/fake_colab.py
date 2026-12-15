"""Local transport double. Run the same remote driver in a per-session sandbox."""

import os
import shutil
import sys
from pathlib import Path

_, auth, provider, flag, config, action, *args = sys.argv
base = Path(config).parent
assert auth == "--auth" and flag == "--config"
if action == "sessions" and base.name.startswith("ca-"):
    if os.environ.get("OFFLINE"):
        sys.exit("connection reset")
    if os.environ.get("RECLAIMED") or (base / "released").exists():
        print("[colab] No active sessions found on server.")
    elif (base / "vm").exists():
        print(
            f"[{base.name}] {os.environ.get('ENDPOINT', base.name + '-vm')} | Hardware: CPU | Shape: default | Variant: DEFAULT"
        )
    sys.exit(0)
if action == "whoami":
    print("Email:         " + os.environ.get("FIXTURE_ACCOUNT", "test@example.org"))
    sys.exit(0)
if action in ("sessions", "version"):
    print("fixture")
    sys.exit(0)
selector, name, *args = args
assert selector == "-s" and name == base.name and name.startswith("ca-")
vm = base / "vm"
with (base / "actions").open("a") as f:
    print(action, file=f)
if action == "new":
    vm.mkdir()
elif action == "stop":
    assert not args
    (base / "released").touch()
elif action == "upload":
    if os.environ.get("FAIL_UPLOAD"):
        sys.exit(1)
    assert args[1].startswith("/content/" + name)
    if "-in-" in args[1]:
        with (base / "uploads").open("a") as f:
            print(Path(args[1]).name, Path(args[0]).stat().st_size, file=f)
    fault = os.environ.get("UPLOAD_FAULT")
    if fault and "-in-1-" in args[1] and not (base / "fault").exists():
        (base / "fault").touch()
        if fault == "ack-lost":
            shutil.copyfile(args[0], vm / Path(args[1]).name)
        print("403 Client Error" if fault == "denied" else "Read timed out")
        sys.exit(1)
    shutil.copyfile(args[0], vm / Path(args[1]).name)
elif action == "drivemount":
    assert not args
    (vm / "drive").symlink_to(os.environ["TEST_MOUNT"])
elif action == "download":
    assert args[0].startswith("/content/" + name)
    src = vm / Path(args[0]).name
    if not src.exists():
        sys.exit(1)
    if os.environ.get("FAIL_DOWNLOAD") and src.suffix == ".bin":
        Path(args[1]).write_bytes(b"broken")
    else:
        shutil.copyfile(src, args[1])
elif action == "exec":
    assert args[:3] == ["--timeout", "0", "-f"]
    script = Path(args[3]).read_text().replace("scope['Path']('/content')", f"scope['Path']({str(vm)!r})")
    exec(script)  # noqa: S102 - run the local test driver in the fake VM
else:
    raise AssertionError(action)
