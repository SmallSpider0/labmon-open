"""项目配置同步的版本、拒绝原因和请求响应类型。"""
from __future__ import annotations

import hashlib
from typing import TypedDict

ProjectFiles = dict[str, str | None]


class RemoteConfig(TypedDict):
    id: str
    ver: str
    text: str
    files: dict[str, str]
    archived: bool


class _Stored(TypedDict):
    id: str
    ver: str
    created: bool
    changed: list[str]


class PushResult(_Stored):
    archived: bool


class Refused(Exception):
    """推、取配置不成：code 是 HTTP 状态码（400 配置不对、403 改了 GUARDED 又没有平台操作的权限、404 没登记、409 已归档、412 版本对不上、428 没带版本），msg 给人看，ver 是看板上现在的版本（412、428 时带）。"""

    def __init__(self, code: int, msg: str, ver: str | None = None) -> None:
        super().__init__(msg)
        self.code, self.msg, self.ver = code, msg, ver


def ver_of(data: str | bytes) -> str:
    """版本号：内容的 SHA-256 前 16 位（一样的内容版本一样，两边改成同一份不算冲突）。配置文本与 done_when 的文件同一个算法。"""
    return hashlib.sha256(data.encode() if isinstance(data, str) else data).hexdigest()[:16]
