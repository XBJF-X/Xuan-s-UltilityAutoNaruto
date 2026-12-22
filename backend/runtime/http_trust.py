# -*- coding: utf-8 -*-
"""更新链路统一 HTTPS 校验（V18 下载/清单共用）。

背景（2026-12-21 用户反馈）：0.18.6 从 `D:\\Games\\Xuan` 更新 0.18.8 时，
manifest（github.io）已成功拉取，但 artifact（github.com）报
``CERTIFICATE_VERIFY_FAILED: unable to get local issuer certificate``。
旧 `update_v18` 直接 `requests.get()`，只信任 certifi 内置 CA；当用户机器存在
代理/安全软件 HTTPS 扫描、系统根证书与 certifi 不一致时，就会阻断更新。

本模块复用既有“更新必须校验证书”的红线（`UPDATE_VERIFY_TLS=True`，绝不
`verify=False`），只增加：

1. 默认尝试 certifi/requests 默认校验（保持原行为）；
2. 证书校验失败时，用**系统信任库**（``ssl.create_default_context()``，Windows
   上加载系统 ROOT/CA）再试一次，仍保持主机名/有效期校验；
3. 可选显式 CA：``XUAN_CA_BUNDLE`` 指向 PEM 文件（用于受控自签代理）；
4. 失败时汇总 certifi/系统证书库/代理环境（只记布尔，不泄露凭据）诊断信息。

不改变下载内容校验：manifest 仍由 Ed25519 验签、artifact 仍校验 SHA256。
"""
from __future__ import annotations

import logging
import os
import ssl
from typing import Any, Optional
from urllib.parse import urljoin, urlparse

import requests

logger = logging.getLogger("UpdateHTTP")

#: 与 `update_service.UPDATE_VERIFY_TLS` 同一语义：更新链路必须校验证书。
UPDATE_VERIFY_TLS = True

_ENV_CA_BUNDLE = "XUAN_CA_BUNDLE"
_PROXY_ENV_KEYS = (
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", _ENV_CA_BUNDLE,
)


class TLSVerificationError(RuntimeError):
    """证书校验在默认/系统信任库下都失败（保留原始异常与诊断信息）。"""


def _is_certificate_verify_error(exc: BaseException) -> bool:
    """判断异常是否属于证书校验失败（而非普通 TLS 握手/网络错误）。"""
    seen: set[int] = set()
    current: Optional[BaseException] = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ssl.SSLCertVerificationError):
            return True
        text = str(current).lower()
        if ("certificate_verify_failed" in text
                or "certificate verify failed" in text
                or "unable to get local issuer certificate" in text
                or "self-signed certificate" in text
                or "self signed certificate" in text):
            return True
        current = current.__cause__ or current.__context__
    return False


def _system_context() -> ssl.SSLContext:
    """创建加载系统信任库的 TLS 上下文（Windows 加载系统 ROOT/CA）。"""
    return ssl.create_default_context()


def tls_diagnostics() -> str:
    """生成脱敏诊断串：certifi 版本/路径、系统证书库数量、代理/CA 环境开关。

    仅记录环境变量是否存在，不记录代理 URL（可能含账号密码）。
    """
    parts: list[str] = []
    try:
        import certifi

        parts.append(f"certifi={getattr(certifi, '__version__', '?')}@{certifi.where()}")
    except Exception as e:  # pragma: no cover - certifi 缺失时仅降级诊断
        parts.append(f"certifi=<不可用: {e}>")
    try:
        stats = _system_context().cert_store_stats()
        parts.append(f"system_ca={int(stats.get('x509_ca', 0))}")
    except Exception as e:  # pragma: no cover
        parts.append(f"system_ca=<不可用: {e}>")
    env_flags = [name for name in _PROXY_ENV_KEYS if os.environ.get(name)]
    parts.append(f"env={','.join(env_flags) if env_flags else '无'}")
    return "; ".join(parts)


def _do_get(url: str, *, verify: Any, timeout: Any, stream: bool,
            **kwargs) -> requests.Response:
    """实际发起 GET（单测可替换此函数，不访问网络）。"""
    return requests.get(url, verify=verify, timeout=timeout, stream=stream, **kwargs)


_REDIRECT_STATUS = {301, 302, 303, 307, 308}
MAX_REDIRECTS = 5


def _validate_https_url(url: str) -> None:
    parsed = urlparse(str(url))
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise ValueError(f"仅允许 HTTPS URL: {url!r}")
    if parsed.username or parsed.password:
        raise ValueError("更新下载 URL 不允许包含凭据")


def _candidate_verifications() -> list[tuple[str, Any, bool]]:
    """返回 [(标签, verify 参数, 是否允许因证书错误继续下一项)]。

    * XUAN_CA_BUNDLE 显式 CA（文件存在时）优先；
    * 然后 requests 默认/环境 CA（verify=True）；
    * 最后系统信任库（ssl.SSLContext）。
    """
    candidates: list[tuple[str, Any, bool]] = []
    custom = str(os.environ.get(_ENV_CA_BUNDLE) or "").strip()
    if custom and os.path.isfile(custom):
        candidates.append((f"自定义 CA({_ENV_CA_BUNDLE})", custom, True))
    candidates.append(("requests 默认 CA", UPDATE_VERIFY_TLS, True))
    try:
        ctx = _system_context()
        candidates.append(("系统信任库", ctx, False))
    except Exception as e:  # pragma: no cover - 极端环境无系统库
        logger.debug("创建系统 TLS 信任库失败（跳过该后备）: %s", e)
    return candidates


def get(url: str, *, timeout: Any = 60.0, stream: bool = False,
        logger_: Optional[logging.Logger] = None,
        **kwargs) -> requests.Response:
    """GET 一个 HTTPS 资源，带证书校验失败后的系统信任库兜底。

    - 任何路径都开启证书校验（默认 `UPDATE_VERIFY_TLS=True` 或系统 SSLContext）；
    - 仅在证书校验类失败时切换信任源；普通网络/HTTP 错误直接抛出；
    - 全部信任源都失败时抛 ``TLSVerificationError``，包含主机名、脱敏诊断与原始错误。
    """
    log = logger_ or logger
    _validate_https_url(str(url))
    current_url = str(url)
    host = urlparse(current_url).hostname or urlparse(current_url).netloc
    attempts: list[str] = []
    last_cert_error: Optional[BaseException] = None
    candidates = _candidate_verifications()
    response = None
    for hop in range(MAX_REDIRECTS + 1):
        _validate_https_url(current_url)
        host = urlparse(current_url).hostname or urlparse(current_url).netloc
        response = None
        for idx, (label, verify_mode, can_fallback) in enumerate(candidates):
            try:
                response = _do_get(
                    current_url, verify=verify_mode, timeout=timeout,
                    stream=stream, allow_redirects=False, **kwargs)
                break
            except Exception as exc:
                cert_error = _is_certificate_verify_error(exc)
                # 自定义 CA 路径异常（如文件不可读）也允许回退到默认 CA
                custom_path_error = (
                    label.startswith("自定义 CA")
                    and isinstance(exc, (OSError, requests.exceptions.RequestException))
                    and not cert_error)
                if not cert_error and not custom_path_error:
                    raise
                attempts.append(f"{label}: {type(exc).__name__}: {exc}")
                if cert_error:
                    last_cert_error = exc
                has_next = idx < len(candidates) - 1
                if not has_next or not can_fallback:
                    break
                if cert_error:
                    log.warning(
                        "HTTPS %s 证书校验失败（%s），改用%s重试（仍开启证书校验）",
                        host, label, candidates[idx + 1][0])
                else:
                    log.warning(
                        "HTTPS %s 自定义 CA 不可用（%s），改用%s重试",
                        host, exc, candidates[idx + 1][0])
                continue
        if response is None:
            break
        status = getattr(response, "status_code", 0)
        if status in _REDIRECT_STATUS:
            headers = getattr(response, "headers", None) or {}
            location = str(headers.get("Location") or headers.get("location") or "").strip()
            if not location:
                raise ValueError(f"HTTPS 重定向缺少 Location: {status}")
            next_url = urljoin(current_url, location)
            _validate_https_url(next_url)
            close = getattr(response, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
            if hop >= MAX_REDIRECTS:
                raise ValueError(f"HTTPS 重定向次数超过上限（{MAX_REDIRECTS}）")
            current_url = next_url
            continue
        final_url = str(getattr(response, "url", "") or "")
        if final_url:
            _validate_https_url(final_url)
        return response
    if response is not None:
        # 极端情况：response 非重定向但循环异常退出不应发生；按正常响应返回。
        return response
    detail = "；".join(attempts[-3:])
    diag = tls_diagnostics()
    message = (
        f"HTTPS 证书校验失败（{host}）：{detail}；诊断: {diag}")
    raise TLSVerificationError(message) from last_cert_error


__all__ = [
    "UPDATE_VERIFY_TLS", "TLSVerificationError", "get",
    "tls_diagnostics",
]
