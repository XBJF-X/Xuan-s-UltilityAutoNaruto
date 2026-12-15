# -*- coding: utf-8 -*-
"""V18 manifest Ed25519 签名/验签（需要 cryptography；未安装时跳过）。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

try:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    HAS_CRYPTO = True
except ImportError:  # pragma: no cover
    HAS_CRYPTO = False


@unittest.skipUnless(HAS_CRYPTO, "未安装 cryptography，跳过签名测试")
class ManifestSignatureTest(unittest.TestCase):
    def test_public_key_file_and_source_loader(self):
        import os
        from unittest.mock import patch

        from build.make_manifest import sign_payload
        from backend.services.update_v18 import sources

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data = root / "data"
            data.mkdir()
            key_path = root / "key.pem"
            key = Ed25519PrivateKey.generate()
            key_path.write_bytes(key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ))
            payload = {
                "schema": 1, "channel": "stable",
                "release": {"version": "18.0.0", "commit": "a1b2c3d",
                            "min_launcher": "18.0.0"},
                "artifacts": {"app": {
                    "id": "app-18.0.0", "sha256": "a" * 64, "size": 1,
                    "urls": ["https://example.com/app.zip"],
                }},
            }
            envelope = sign_payload(payload, key_path, "release-2026")
            # 发行包/旧本地构建可能写入 UTF-8 BOM；加载端必须容错。
            (data / "manifest_public_key.txt").write_text(
                envelope["public_key"], encoding="utf-8-sig")
            env = {"XUAN_DATA_ROOT": str(data), "XUAN_INSTALL_ROOT": str(root),
                   "XUAN_APP_DIR": str(root)}
            text = json.dumps(envelope, ensure_ascii=False)
            with patch.dict(os.environ, env, clear=False), \
                    patch.object(sources, "fetch_manifest", return_value=text):
                manifest = sources.load_manifest("stable")
                self.assertEqual(manifest["release"]["version"], "18.0.0")
                self.assertIn("_envelope", manifest)

    def test_sign_then_verify_and_reject_tamper(self):
        from build.make_manifest import sign_payload
        from backend.services.update_v18 import manifest as mf

        with tempfile.TemporaryDirectory() as td:
            key_path = Path(td) / "key.pem"
            key = Ed25519PrivateKey.generate()
            key_path.write_bytes(key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ))
            payload = {
                "schema": 1, "channel": "stable",
                "release": {"version": "18.0.0", "commit": "a1b2c3d",
                            "min_launcher": "18.0.0"},
                "artifacts": {"app": {
                    "id": "app-18.0.0", "sha256": "a" * 64, "size": 1,
                    "urls": ["https://example.com/app.zip"],
                }},
            }
            envelope = sign_payload(payload, key_path, "test-key")
            parsed = mf.load_envelope(
                envelope, public_keys={"test-key": envelope["public_key"]})
            self.assertEqual(parsed["release"]["version"], "18.0.0")
            # 发行包只携带单公钥时，允许 key_id 无映射，回退空 key
            parsed2 = mf.load_envelope(
                envelope, public_keys={"": envelope["public_key"]})
            self.assertEqual(parsed2["release"]["version"], "18.0.0")

            tampered = json.loads(json.dumps(envelope))
            tampered["payload"]["release"]["version"] = "18.0.1"
            with self.assertRaises(mf.ManifestError):
                mf.load_envelope(
                    tampered, public_keys={"test-key": envelope["public_key"]})


if __name__ == "__main__":
    unittest.main(verbosity=2)
