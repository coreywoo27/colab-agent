"""Confirm direct data access using a tiny test folder, with no bulk download."""

import hashlib
import json
import os
import sys
from pathlib import Path

import colab_data

dataset = sys.argv[1]
item = next(colab_data.files(dataset))
if int(item["size"]) > 1024**2:
    raise ValueError("请单独建立只放一个 1 MiB 以内样本的测试文件夹")
path = colab_data.download(item, os.environ["COLAB_DATA_DIR"])
report = {"bytes": path.stat().st_size, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
(Path(os.environ["COLAB_OUTPUT_DIR"]) / "probe.json").write_text(json.dumps(report))
