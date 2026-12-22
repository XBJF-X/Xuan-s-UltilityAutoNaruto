# -*- coding: utf-8 -*-
"""V18 更新链路 TLS 信任兜底回归（全 fake，不访问网络）。

现场（2026-12-21）：0.18.6 更新 0.18.8 时 manifest（github.io）成功，
artifact（github.com）报 `CERTIFICATE_VERIFY_FAILED: unable to get local
issuer certificate`。修复：默认 certifi/requests 校验失败后，用系统信任库
重试一次，始终校验证书；仍失败时输出脱敏诊断。
"""
import hashlib
import os
import ssl
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import sys

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

import requests  # noqa: E402
from backend.runtime import http_trust  # noqa: E402
from backend.services.update_v18 import sources, stager  # noqa: E402


def _ssl_err(detail="certificate verify failed: unable to get local issuer certificate"):
    return requests.exceptions.SSLError(
        f"HTTPSConnectionPool(host='github.com', port=443): "
        f"Max retries exceeded (Caused by SSLError(SSLCertVerificationError(1, "
        f"'[SSL: CERTIFICATE_VERIFY_FAILED] {detail}')))")


class _FakeResponse:
    def __init__(self, status=200, content=b"", chunks=None):
        self.status_code = status
        self.content = content
        self._chunks = list(chunks) if chunks is not None else (
            [content] if content else [])

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def iter_content(self, chunk_size=1024):
        for chunk in self._chunks:
            yield chunk


class _Base(unittest.TestCase):
    def setUp(self):
        self._env_backup = {
            k: os.environ.get(k) for k in (
                "XUAN_CA_BUNDLE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
                "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")}
        for k in self._env_backup:
            os.environ.pop(k, None)

    def tearDown(self):
        for k, v in self._env_backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class TrustFallbackTest(_Base):
    def test_default_success_uses_verified_requests(self):
        calls = []

        def fake_get(url, **kwargs):
            calls.append(kwargs)
            return _FakeResponse(200, b"ok")

        with mock.patch.object(http_trust, "_do_get", side_effect=fake_get):
            resp = http_trust.get("https://github.com/x", timeout=7, stream=True)
        self.assertEqual(resp.content, b"ok")
        self.assertEqual(len(calls), 1)
        self.assertIs(calls[0]["verify"], True,
                      "首选必须走 requests 默认证书校验")
        self.assertIs(calls[0]["verify"], http_trust.UPDATE_VERIFY_TLS)
        self.assertTrue(calls[0]["stream"])
        self.assertEqual(calls[0]["timeout"], 7)

    def test_cert_failure_retries_with_system_trust(self):
        calls = []

        def fake_get(url, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                raise _ssl_err()
            return _FakeResponse(200, b"ok")

        with self.assertLogs("UpdateHTTP", level="WARNING") as cm:
            with mock.patch.object(http_trust, "_do_get", side_effect=fake_get):
                resp = http_trust.get("https://github.com/x", timeout=7)
        self.assertEqual(resp.content, b"ok")
        self.assertEqual(len(calls), 2)
        self.assertIs(calls[0]["verify"], True)
        self.assertIsInstance(calls[1]["verify"], ssl.SSLContext,
                              "证书校验失败后应改用系统信任库（仍校验证书）")
        self.assertTrue(any("系统信任库" in line for line in cm.output))

    def test_all_trust_sources_fail_raises_with_diagnostics(self):
        calls = []

        def fake_get(url, **kwargs):
            calls.append(kwargs)
            raise _ssl_err()

        with mock.patch.object(http_trust, "_do_get", side_effect=fake_get):
            with self.assertRaises(http_trust.TLSVerificationError) as ctx:
                http_trust.get("https://github.com/x", timeout=7)
        msg = str(ctx.exception)
        self.assertIn("证书校验失败", msg)
        self.assertIn("github.com", msg)
        self.assertIn("certifi=", msg)
        self.assertIn("system_ca=", msg)
        self.assertIn("CERTIFICATE_VERIFY_FAILED", msg)
        self.assertEqual(len(calls), 2)
        for call in calls:
            self.assertIsNot(call.get("verify"), False,
                             "任何情况下都不能 verify=False")
        self.assertIsNotNone(ctx.exception.__cause__)

    def test_non_certificate_ssl_error_does_not_retry(self):
        calls = []

        def fake_get(url, **kwargs):
            calls.append(kwargs)
            raise requests.exceptions.SSLError(
                "TLSV1_ALERT_PROTOCOL_VERSION: tlsv1 alert protocol version")

        with mock.patch.object(http_trust, "_do_get", side_effect=fake_get):
            with self.assertRaises(requests.exceptions.SSLError):
                http_trust.get("https://github.com/x", timeout=7)
        self.assertEqual(len(calls), 1, "非证书类 TLS 错误不做系统库重试")

    def test_plain_http_rejected_before_network(self):
        with mock.patch.object(http_trust, "_do_get") as getter:
            with self.assertRaises(ValueError):
                http_trust.get("http://example.com/a")
        getter.assert_not_called()

    def test_custom_ca_bundle_takes_priority(self):
        with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False,
                                         encoding="utf-8") as f:
            f.write("-----BEGIN CERTIFICATE-----\nFAKE\n-----END CERTIFICATE-----\n")
            path = f.name
        self.addCleanup(lambda: os.path.exists(path) and os.unlink(path))
        os.environ["XUAN_CA_BUNDLE"] = path
        calls = []

        def fake_get(url, **kwargs):
            calls.append(kwargs)
            return _FakeResponse(200, b"ok")

        with mock.patch.object(http_trust, "_do_get", side_effect=fake_get):
            resp = http_trust.get("https://example.com/a")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["verify"], path)

    def test_custom_ca_failure_falls_back_to_default(self):
        with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False,
                                         encoding="utf-8") as f:
            f.write("fake")
            path = f.name
        self.addCleanup(lambda: os.path.exists(path) and os.unlink(path))
        os.environ["XUAN_CA_BUNDLE"] = path
        calls = []

        def fake_get(url, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                raise _ssl_err()
            return _FakeResponse(200, b"ok")

        with self.assertLogs("UpdateHTTP", level="WARNING"):
            with mock.patch.object(http_trust, "_do_get", side_effect=fake_get):
                resp = http_trust.get("https://example.com/a")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["verify"], path)
        self.assertIs(calls[1]["verify"], True)

    def test_diagnostics_redacts_proxy_values(self):
        os.environ["HTTPS_PROXY"] = "http://user:secret@proxy:8080"
        diag = http_trust.tls_diagnostics()
        self.assertIn("HTTPS_PROXY", diag)
        self.assertNotIn("secret", diag)
        self.assertNotIn("proxy:8080", diag)


class UpdateV18IntegrationTest(_Base):
    def test_stage_download_falls_back_to_system_trust(self):
        payload = b"hello-app-pack"
        sha = hashlib.sha256(payload).hexdigest()
        calls = []

        def fake_get(url, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                raise _ssl_err()
            return _FakeResponse(200, chunks=[payload[:5], payload[5:]])

        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "app.zip"
            with self.assertLogs("UpdateHTTP", level="WARNING"):
                with mock.patch.object(http_trust, "_do_get", side_effect=fake_get):
                    out = stager.download_file(
                        "https://github.com/XBJF-X/Xuan/releases/download/v0.18.8/app.zip",
                        dest, expected_sha256=sha, expected_size=len(payload),
                        timeout=5)
            self.assertEqual(out, dest)
            self.assertEqual(dest.read_bytes(), payload)
            self.assertEqual(len(calls), 2)
            self.assertIsInstance(calls[1]["verify"], ssl.SSLContext)

    def test_manifest_fetch_routes_through_trust_helper(self):
        resp = _FakeResponse(200, b'{"payload": 1}')
        with mock.patch.object(sources.http_trust, "get", return_value=resp) as getter:
            text = sources.fetch_manifest("https://example.github.io/latest.json",
                                          timeout=9)
        getter.assert_called_once_with(
            "https://example.github.io/latest.json", timeout=9)
        self.assertEqual(text, '{"payload": 1}')

    def test_stage_artifact_reports_last_tls_error(self):
        def fake_get(url, **kwargs):
            raise _ssl_err()

        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(http_trust, "_do_get", side_effect=fake_get):
                with self.assertRaises(http_trust.TLSVerificationError):
                    stager.download_file("https://github.com/a.zip", Path(td) / "a.zip")
        # stage_artifact 会把它包成“所有 artifact 下载失败: ...”，保留根因文本
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(http_trust, "_do_get", side_effect=fake_get):
                with self.assertRaises(stager.ManifestError) as ctx:
                    stager.stage_artifact({
                        "id": "app-x", "sha256": "a" * 64, "size": 1,
                        "urls": ["https://github.com/a.zip"],
                    }, Path(td) / "out")
        self.assertIn("所有 artifact 下载失败", str(ctx.exception))
        self.assertIn("证书校验失败", str(ctx.exception))


class _RedirectResponse:
    def __init__(self, status=302, location="", url=""):
        self.status_code = status
        self.headers = {"Location": location} if location else {}
        self.url = url
        self.closed = False

    def close(self):
        self.closed = True


class RedirectTrustTest(_Base):
    def test_http_redirect_is_rejected_without_following(self):
        calls = []

        def fake_get(url, **kwargs):
            calls.append((url, kwargs))
            return _RedirectResponse(302, "http://example.com/plain.zip", url=url)

        with mock.patch.object(http_trust, "_do_get", side_effect=fake_get):
            with self.assertRaises(ValueError):
                http_trust.get("https://example.com/start")
        self.assertEqual(len(calls), 1, "降级到 http 的重定向必须在发出第二跳前拒绝")
        self.assertEqual(calls[0][0], "https://example.com/start")
        self.assertIs(calls[0][1].get("allow_redirects"), False,
                      "必须禁用 requests 自动跟随重定向")

    def test_https_redirect_followed_and_relative_location_supported(self):
        calls = []

        def fake_get(url, **kwargs):
            calls.append((url, kwargs))
            if len(calls) == 1:
                return _RedirectResponse(302, "/next/latest.json", url=url)
            return _FakeResponse(200, b"ok")

        with mock.patch.object(http_trust, "_do_get", side_effect=fake_get):
            resp = http_trust.get("https://example.com/start")
        self.assertEqual(resp.content, b"ok")
        self.assertEqual([url for url, _ in calls],
                         ["https://example.com/start",
                          "https://example.com/next/latest.json"])
        self.assertTrue(all(kwargs.get("allow_redirects") is False
                            for _, kwargs in calls))

    def test_redirect_loop_and_too_many_redirects_rejected(self):
        calls = []

        def fake_get(url, **kwargs):
            calls.append(url)
            return _RedirectResponse(302, "https://example.com/loop", url=url)

        with mock.patch.object(http_trust, "_do_get", side_effect=fake_get):
            with self.assertRaises(ValueError):
                http_trust.get("https://example.com/start")
        self.assertEqual(len(calls), http_trust.MAX_REDIRECTS + 1)

    def test_final_response_url_must_be_https(self):
        def fake_get(url, **kwargs):
            resp = _FakeResponse(200, b"ok")
            resp.url = "http://example.com/downgraded"
            return resp

        with mock.patch.object(http_trust, "_do_get", side_effect=fake_get):
            with self.assertRaises(ValueError):
                http_trust.get("https://example.com/start")


if __name__ == "__main__":
    unittest.main(verbosity=2)
