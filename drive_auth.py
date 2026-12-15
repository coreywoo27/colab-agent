"""Mac only. Issue a short-lived, read-only Drive credential for a dedicated reader."""

import contextlib
import io
import json
import re
import sys
from unittest.mock import patch

from colab_data import folder_info

SCOPE = "https://www.googleapis.com/auth/drive.readonly"


def validate_reader(account):
    if not re.fullmatch(
        r"[a-z][a-z0-9-]{4,28}[a-z0-9]@[a-z][a-z0-9-]+[.]iam[.]gserviceaccount[.]com", account
    ):
        raise ValueError("请提供专用只读服务账号邮箱")
    return account


def mint(account, auth):
    from colab_cli.auth import AuthProvider, get_credentials
    from google.auth import impersonated_credentials
    from google.auth.transport.requests import Request

    project = validate_reader(account).split("@")[1].split(".")[0]
    try:
        # No interactive OAuth or debug dumps in an agent process.
        with (
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
            patch.object(sys, "stdin", io.StringIO("")),
        ):
            session = get_credentials(provider=AuthProvider(auth))
            source = session.credentials.with_quota_project(project)
            reader = impersonated_credentials.Credentials(
                source_credentials=source, target_principal=account, target_scopes=[SCOPE], lifetime=3600
            )
            reader.refresh(Request())
            return reader.token
    except (Exception, SystemExit):  # noqa: BLE001 - never relay credential errors
        raise ValueError(
            "无法签发只读 Drive 凭据，请检查 Colab 授权、cloud-platform 范围、IAM Credentials API、"
            "Token Creator 和项目 serviceusage.services.use 权限"
        ) from None


def alias(value):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}", value):
        raise ValueError("数据别名仅允许英文、数字、下划线和短横线")
    return value


def folder(value):
    match = re.fullmatch(
        r"(?:https://drive[.]google[.]com/drive/(?:u/\d+/)?folders/)?([\w-]+)(?:[?].*)?", value
    )
    if not match:
        raise ValueError("数据源需要 Google Drive 的文件夹 ID 或 folders 链接")
    return match[1]


def config(path):
    if not path.is_file():
        raise ValueError("尚未配置训练数据，请先执行 drive-init，目录另用 drive-add 绑定")
    return json.loads(path.read_text())


def verify_folders(settings, names, token):
    result = {}
    for name in names:
        try:
            result[name] = folder_info(settings["folders"][name], token)
        except KeyError:
            raise ValueError(f"未配置数据集 {name}") from None
        except RuntimeError as exc:
            raise ValueError(f"{name} {exc}") from None
    return result


def user_client(project, auth):
    """The CLI's OAuth session is only used on the Mac, with an explicit quota project."""
    from colab_cli.auth import AuthProvider, get_credentials
    from google.auth.transport.requests import AuthorizedSession

    try:
        with (
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
            patch.object(sys, "stdin", io.StringIO("")),
        ):
            source = get_credentials(provider=AuthProvider(auth)).credentials
            client = AuthorizedSession(source.with_quota_project(project))
    except (Exception, SystemExit):  # noqa: BLE001 - credentials must not be logged
        raise ValueError("请检查 Colab OAuth 授权") from None
    if not source.has_scopes(["https://www.googleapis.com/auth/drive.file"]):
        raise ValueError("当前账号缺少 drive.file 权限，未访问 Drive")
    return client
