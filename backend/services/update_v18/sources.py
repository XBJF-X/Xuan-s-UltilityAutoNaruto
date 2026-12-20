# -*- coding: utf-8 -*-
"""V18 manifest / artifact 来源。

V18 不依赖 GitHub branches API，也不依赖 releases/latest：
- manifest 是 GitHub Pages / 自建静态源上的固定 JSON；
- artifact 可由 Release / 自建对象存储提供。
"""
from __future__ import annotations

import json
import os

from backend.runtime import http_trust
from backend.services.update_v18.manifest import (
    ManifestError, load_manifest_from_text, public_keys_from_env,
)

#: 默认 manifest 地址；可在 setting.ini / 环境变量中覆盖
DEFAULT_MANIFEST_URL = (
    "https://xbjf-x.github.io/Xuan-s-UltilityAutoNaruto/"
    "updates/stable/win-x64/latest.json"
)
ENV_MANIFEST_URL = "XUAN_MANIFEST_URL"
ENV_MANIFEST_FALLBACK = "XUAN_MANIFEST_FALLBACK_URL"


def manifest_urls() -> list[str]:
    urls: list[str] = []
    primary = str(os.environ.get(ENV_MANIFEST_URL) or DEFAULT_MANIFEST_URL).strip()
    if primary:
        urls.append(primary)
    fallback = str(os.environ.get(ENV_MANIFEST_FALLBACK) or "").strip()
    if fallback:
        urls.append(fallback)
    unique: list[str] = []
    for url in urls:
        if url not in unique:
            unique.append(url)
    return unique


def fetch_manifest(url: str, timeout: float = 15.0) -> str:
    if not str(url).lower().startswith("https://"):
        raise ManifestError("manifest URL 必须是 https")
    resp = http_trust.get(url, timeout=timeout)
    if resp.status_code != 200:
        raise ManifestError(f"manifest 请求失败 HTTP {resp.status_code}: {url}")
    try:
        return resp.content.decode("utf-8")
    except UnicodeDecodeError as e:
        raise ManifestError(f"manifest 编码非法: {e}") from e


def load_manifest(channel: str = "stable") -> dict:
    """依次尝试 manifest 源；全部失败抛 ManifestError。"""
    errors: list[str] = []
    keys = public_keys_from_env()
    for url in manifest_urls():
        try:
            text = fetch_manifest(url)
            raw = json.loads(text)
            data = load_manifest_from_text(text, public_keys=keys)
            data["_envelope"] = raw
            if channel and str(data.get("channel") or "") != channel:
                errors.append(f"{url}: channel={data.get('channel')!r} != {channel!r}")
                continue
            data["_manifest_url"] = url
            return data
        except Exception as e:
            errors.append(f"{url}: {e}")
            continue
    raise ManifestError("manifest 源不可用: " + "；".join(errors))


def source_descriptions() -> list[str]:
    return manifest_urls()


__all__ = [
    "DEFAULT_MANIFEST_URL", "ENV_MANIFEST_URL", "ENV_MANIFEST_FALLBACK",
    "manifest_urls", "fetch_manifest", "load_manifest", "source_descriptions",
]
