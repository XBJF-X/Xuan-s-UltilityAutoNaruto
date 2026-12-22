# -*- coding: utf-8 -*-
"""V18 签名 manifest：解析、验签、schema 校验与更新计划。

manifest 是客户端更新的唯一入口；Release / Pages / 自建服务器只负责托管。
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

SCHEMA_VERSION = 1
SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
VERSION_RE = re.compile(r"^[0-9]+(?:\.[0-9]+){1,3}(?:[-+][0-9A-Za-z.-]+)?$")
ARTIFACT_KINDS = ("app", "deps", "assets", "runtime")


class ManifestError(ValueError):
    """manifest 结构/签名/内容非法。"""


def canonical_json(payload: dict) -> bytes:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def envelope_digest(envelope: dict) -> str:
    """已接收 envelope 的稳定摘要；用于把验签输入与 update.json 绑定。"""
    return hashlib.sha256(canonical_json(envelope)).hexdigest()


def verified_summary(data: dict) -> dict:
    """返回验签通过后 launcher 需要的规范化摘要（不含 URL 等无关字段）。"""
    artifacts = {}
    for kind, item in (data.get("artifacts") or {}).items():
        artifacts[str(kind)] = {
            "id": str(item.get("id") or ""),
            "sha256": str(item.get("sha256") or ""),
            "size": int(item.get("size") or 0),
        }
    installer = data.get("installer")
    clean_inst = None
    if isinstance(installer, dict):
        clean_inst = {
            "sha256": str(installer.get("sha256") or ""),
            "version": str(installer.get("version") or ""),
        }
        if installer.get("size") is not None:
            clean_inst["size"] = int(installer.get("size") or 0)
    release = data.get("release") or {}
    return {
        "version": str(release.get("version") or ""),
        "channel": str(data.get("channel") or ""),
        "commit": str(release.get("commit") or ""),
        "artifacts": artifacts,
        "installer": clean_inst,
    }


def _b64decode(value: str) -> bytes:
    try:
        return base64.b64decode(str(value), validate=True)
    except (ValueError, binascii.Error) as e:
        raise ManifestError(f"base64 非法: {e}") from e


def verify_ed25519(payload: dict, signature: str, public_key_b64: str) -> None:
    """用 Ed25519 公钥验签；cryptography 未安装时 fail-closed。"""
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PublicKey,
        )
    except ImportError as e:  # pragma: no cover - 发行包必须带 cryptography
        raise ManifestError("缺少 cryptography，无法验签（拒绝更新）") from e
    key = Ed25519PublicKey.from_public_bytes(_b64decode(public_key_b64))
    try:
        key.verify(_b64decode(signature), canonical_json(payload))
    except InvalidSignature as e:
        raise ManifestError("manifest 签名验证失败") from e


def _require_https(url: str) -> None:
    parsed = urlparse(str(url or ""))
    if parsed.scheme != "https" or not parsed.netloc:
        raise ManifestError(f"artifact URL 必须是 https: {url!r}")
    if parsed.username or parsed.password:
        raise ManifestError("artifact URL 不允许包含凭据")


def _validate_artifact(name: str, item: Any) -> dict:
    if not isinstance(item, dict):
        raise ManifestError(f"artifacts.{name} 必须是对象")
    artifact_id = str(item.get("id") or "").strip()
    if not artifact_id or "/" in artifact_id or "\\" in artifact_id:
        raise ManifestError(f"artifacts.{name}.id 非法")
    sha = str(item.get("sha256") or "").strip().lower()
    if not SHA256_RE.fullmatch(sha):
        raise ManifestError(f"artifacts.{name}.sha256 非法")
    try:
        size = int(item.get("size"))
    except (TypeError, ValueError) as e:
        raise ManifestError(f"artifacts.{name}.size 非法") from e
    if size <= 0 or size > 2 * 1024 * 1024 * 1024:
        raise ManifestError(f"artifacts.{name}.size 越界")
    urls = item.get("urls")
    if not isinstance(urls, list) or not urls:
        raise ManifestError(f"artifacts.{name}.urls 不能为空")
    clean_urls = []
    for url in urls:
        text = str(url or "")
        _require_https(text)
        clean_urls.append(text)
    return {"id": artifact_id, "sha256": sha, "size": size, "urls": clean_urls}


def validate_payload(payload: Any) -> dict:
    if not isinstance(payload, dict):
        raise ManifestError("manifest payload 必须是对象")
    if int(payload.get("schema") or 0) != SCHEMA_VERSION:
        raise ManifestError("manifest schema 不支持")
    channel = str(payload.get("channel") or "").strip()
    if not channel:
        raise ManifestError("manifest.channel 缺失")
    release = payload.get("release")
    if not isinstance(release, dict):
        raise ManifestError("manifest.release 缺失")
    version = str(release.get("version") or "").strip()
    if not VERSION_RE.fullmatch(version):
        raise ManifestError(f"release.version 非法: {version!r}")
    for key in ("commit", "min_launcher"):
        if not str(release.get(key) or "").strip():
            raise ManifestError(f"release.{key} 缺失")
    # 至少要有 app；installer 可选
    artifacts_raw = payload.get("artifacts")
    if not isinstance(artifacts_raw, dict) or not artifacts_raw:
        raise ManifestError("manifest.artifacts 缺失")
    artifacts = {}
    for name, item in artifacts_raw.items():
        if name not in ARTIFACT_KINDS:
            raise ManifestError(f"未知 artifact 类型: {name}")
        artifacts[name] = _validate_artifact(name, item)
    if "app" not in artifacts:
        raise ManifestError("manifest.artifacts.app 缺失")
    installer = payload.get("installer")
    if installer is not None:
        if not isinstance(installer, dict):
            raise ManifestError("manifest.installer 必须是对象")
        inst_urls = installer.get("urls")
        if not isinstance(inst_urls, list) or not inst_urls:
            raise ManifestError("manifest.installer.urls 缺失")
        for url in inst_urls:
            _require_https(str(url or ""))
        inst_sha = str(installer.get("sha256") or "").lower()
        if not SHA256_RE.fullmatch(inst_sha):
            raise ManifestError("manifest.installer.sha256 非法")
        clean_installer = {"version": str(installer.get("version") or version),
                           "sha256": inst_sha,
                           "urls": [str(u) for u in inst_urls]}
        # size 为可选新增字段：0.18.9 及更早签名 manifest 没有它，仍须可更新；
        # 新版本由 make_manifest 写入后参与签名，客户端可用它做下载进度总大小。
        if "size" in installer:
            try:
                inst_size = int(installer.get("size"))
            except (TypeError, ValueError) as e:
                raise ManifestError("manifest.installer.size 非法") from e
            if inst_size <= 0 or inst_size > 2 * 1024 * 1024 * 1024:
                raise ManifestError("manifest.installer.size 越界")
            clean_installer["size"] = inst_size
        installer = clean_installer
    return {
        "schema": SCHEMA_VERSION,
        "channel": channel,
        "release": dict(release),
        "artifacts": artifacts,
        "installer": installer,
        "rollout": payload.get("rollout") if isinstance(payload.get("rollout"), dict) else {},
        "source": payload.get("source") if isinstance(payload.get("source"), dict) else {},
    }


def load_envelope(data: str | bytes | dict,
                  public_keys: dict[str, str] | None = None,
                  key_id: str = "") -> dict:
    """解析并验证签名 envelope {"payload","signature","key_id"}。

    ``public_keys``: key_id -> base64 公钥；也支持环境变量
    ``XUAN_MANIFEST_PUBLIC_KEY``（base64，单 key 时 key_id 可空）。
    """
    if isinstance(data, dict):
        envelope = data
    else:
        try:
            envelope = json.loads(data.decode("utf-8") if isinstance(data, bytes)
                                  else str(data))
        except Exception as e:
            raise ManifestError(f"manifest 不是有效 JSON: {e}") from e
    if not isinstance(envelope, dict):
        raise ManifestError("manifest envelope 非法")
    payload = envelope.get("payload")
    signature = str(envelope.get("signature") or "")
    used_key_id = str(envelope.get("key_id") or key_id or "")
    if not signature:
        raise ManifestError("manifest.signature 缺失")
    keys = dict(public_keys or {})
    if not keys:
        env_key = str(os.environ.get("XUAN_MANIFEST_PUBLIC_KEY") or "").strip()
        if env_key:
            keys = {"": env_key}
    if used_key_id:
        # 单 key 发行包可能只在 data/ 放了公钥（无 key_id 映射），此时回退空 key
        public_key = keys.get(used_key_id, "") or keys.get("", "")
    else:
        # 只有一个 key 时允许不指定 key_id
        public_key = next(iter(keys.values()), "")
    if not public_key:
        raise ManifestError(f"未配置 manifest 公钥: key_id={used_key_id!r}")
    verify_ed25519(payload, signature, public_key)
    return validate_payload(payload)


def artifact_is_current(install_state: dict, kind: str, artifact_id: str) -> bool:
    """当前安装的该层是否已是 manifest 中的 artifact。

    ``install.json`` 早期只给 app 写了 ``slot``（如 ``app-0.18.3``）而没写
    ``id``；artifact id 与 slot 同名（app-/deps-/assets- 前缀）。有 ``id`` 时
    以 id 为准，缺失时回退 slot，避免升级到当前版本后重复提示同一个更新。
    """
    current = install_state.get(kind)
    if not isinstance(current, dict):
        return False
    artifact_id = str(artifact_id or "")
    if not artifact_id:
        return False
    current_id = str(current.get("id") or "")
    if current_id:
        return current_id == artifact_id
    return str(current.get("slot") or "") == artifact_id


def _version_tuple(value: str) -> tuple[int, ...]:
    parts = []
    for part in str(value or "").lstrip("vV").split("."):
        digits = "".join(ch for ch in part if ch.isdigit())
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts)


def version_sort_key(value: str) -> tuple:
    """版本号语义排序键（数字分段 + 稳定字符串兜底；不按字典序）。"""
    text = str(value or "").strip().lstrip("vV")
    parts = []
    for part in text.replace("-", ".").split("."):
        digits = "".join(ch for ch in part if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    # 数字段逐位比较，避免 ("0","18","10") 与 ("0","18","9") 字典序错乱
    return (tuple(parts), text)


def build_update_plan(install_state: dict, manifest: dict) -> dict:
    """根据当前安装状态生成更新计划；不做 schema 之外的状态猜测。"""
    release = manifest.get("release") or {}
    artifacts = manifest.get("artifacts") or {}
    current_version = str((install_state.get("app") or {}).get("version") or "")
    current_launcher = str((install_state.get("installer") or {}).get("version") or "")
    min_launcher = str(release.get("min_launcher") or "")
    plan: dict = {
        "mode": "app",
        "version": str(release.get("version") or ""),
        "channel": str(manifest.get("channel") or ""),
        "artifacts": [],
        "installer": manifest.get("installer"),
        "requires_installer": False,
        "noop": False,
    }
    if (min_launcher and current_launcher
            and _version_tuple(current_launcher) < _version_tuple(min_launcher)):
        # launcher 低于 manifest 要求的最小版本 -> 必须走安装包
        plan["requires_installer"] = True
    if plan["requires_installer"]:
        if not plan["installer"]:
            raise ManifestError("当前安装需要完整安装包，但 manifest 没有 installer")
        plan["mode"] = "installer"
        return plan
    selected = []
    for kind in ("app", "deps", "assets"):
        item = artifacts.get(kind)
        if item is None:
            continue
        if artifact_is_current(install_state, kind, item["id"]):
            continue
        selected.append({"kind": kind, **item})
    if not selected:
        plan["noop"] = True
        return plan
    plan["artifacts"] = selected
    if current_version and plan["version"] == current_version and not selected:
        plan["noop"] = True
    return plan


def load_manifest_from_text(text: str, public_keys: dict[str, str] | None = None) -> dict:
    return load_envelope(text, public_keys=public_keys)


def public_keys_from_env() -> dict[str, str]:
    raw = str(os.environ.get("XUAN_MANIFEST_PUBLIC_KEYS") or "").strip()
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items()}
        except Exception:
            pass
    single = str(os.environ.get("XUAN_MANIFEST_PUBLIC_KEY") or "").strip()
    if single:
        return {"": single}
    # 发行包可携带公钥文件；不把私钥/签名工具放进客户端。
    try:
        from backend.runtime import app_paths
        for path in (app_paths.data_root() / "manifest_public_key.txt",
                     Path(app_paths.data_root()) / "manifest_public_key.txt"):
            if path.is_file():
                key = path.read_text(encoding="utf-8-sig").strip()
                if key:
                    return {"": key}
    except Exception:
        pass
    return {}


__all__ = [
    "ManifestError", "SCHEMA_VERSION", "canonical_json", "verify_ed25519",
    "envelope_digest", "verified_summary", "version_sort_key",
    "validate_payload", "load_envelope", "load_manifest_from_text",
    "build_update_plan", "artifact_is_current", "public_keys_from_env",
    "_version_tuple",
]
