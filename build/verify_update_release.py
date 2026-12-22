# -*- coding: utf-8 -*-
"""校验一个已上传到 GitHub Release 的 V18 更新包，并准备 Pages stable 产物。

用于 ``promote-release.yml``：

1. 用受信任的 Ed25519 公钥验证 ``latest.json`` 签名；
2. 校验 tag 与 manifest release.version 一致；
3. 校验 app / deps / assets / installer 资产的大小与 SHA-256；
4. 带 installer 的 Release 才允许 ``--make-latest true``；
5. 可选把 manifest 与公钥写入 Pages 产物目录。

退出码：0 通过，1 校验失败。失败信息以 ``RELEASE_VERIFY_FAILED:`` 开头。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from pathlib import Path
from urllib.parse import urlparse

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.services.update_v18.manifest import (  # noqa: E402
    ManifestError,
    load_manifest_from_text,
)

ARTIFACT_KINDS = ("app", "deps", "assets")


class VerifyError(Exception):
    """可读的校验失败。"""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _basename(url: str) -> str:
    name = Path(urlparse(str(url)).path).name
    if not name:
        raise VerifyError(f"URL 没有文件名: {url!r}")
    return name


def _asset_path(assets_dir: Path, name: str) -> Path:
    # 只取 URL 的最终文件名，禁止 ../ 或绝对路径
    if name in ("", ".", "..") or "/" in name or "\\" in name:
        raise VerifyError(f"非法资产文件名: {name!r}")
    path = assets_dir / name
    if not path.is_file():
        raise VerifyError(f"Release 缺少资产文件: {name}")
    return path


def _verify_artifact(assets_dir: Path, kind: str, item: dict) -> dict:
    urls = item.get("urls") or []
    if not urls:
        raise VerifyError(f"{kind} 缺少下载 URL")
    checked = []
    for url in urls:
        name = _basename(url)
        path = _asset_path(assets_dir, name)
        size = path.stat().st_size
        expected_size = item.get("size")
        if expected_size is not None and int(expected_size) != size:
            raise VerifyError(
                f"{kind} 大小不匹配: {name} 实际={size} 期望={expected_size}")
        actual_sha = _sha256(path)
        expected_sha = str(item.get("sha256") or "").lower()
        if actual_sha != expected_sha:
            raise VerifyError(
                f"{kind} SHA-256 不匹配: {name} 实际={actual_sha} 期望={expected_sha}")
        checked.append({"kind": kind, "file": name, "size": size,
                        "sha256": actual_sha})
    return {"kind": kind, "files": checked}


def _verify_installer(assets_dir: Path, item: dict) -> dict:
    urls = item.get("urls") or []
    if not urls:
        raise VerifyError("installer 缺少下载 URL")
    checked = []
    for url in urls:
        name = _basename(url)
        path = _asset_path(assets_dir, name)
        expected_size = item.get("size")
        if expected_size is not None and int(expected_size) != path.stat().st_size:
            raise VerifyError(
                f"installer 大小不匹配: {name} 实际={path.stat().st_size} "
                f"期望={expected_size}")
        actual_sha = _sha256(path)
        expected_sha = str(item.get("sha256") or "").lower()
        if actual_sha != expected_sha:
            raise VerifyError(
                f"installer SHA-256 不匹配: {name} 实际={actual_sha} 期望={expected_sha}")
        checked.append({"kind": "installer", "file": name,
                        "size": path.stat().st_size, "sha256": actual_sha})
    return {"kind": "installer", "files": checked}


def verify_release(tag: str, assets_dir: Path, public_key: str,
                   *, make_latest: bool = False,
                   channel: str = "stable") -> dict:
    """执行完整校验并返回摘要；失败抛 ``VerifyError`` / ``ManifestError``。"""
    tag = str(tag or "").strip()
    if not tag:
        raise VerifyError("缺少 release tag")
    if not public_key.strip():
        raise VerifyError("缺少受信任的 manifest 公钥")
    assets_dir = Path(assets_dir)
    manifest_path = assets_dir / "latest.json"
    if not manifest_path.is_file():
        raise VerifyError(f"Release 缺少 latest.json: {manifest_path}")
    text = manifest_path.read_text(encoding="utf-8-sig")
    try:
        data = load_manifest_from_text(text, {"": public_key.strip()})
    except ManifestError as e:
        raise VerifyError(f"manifest 验签/校验失败: {e}") from e

    version = str(data["release"]["version"])
    if tag != f"v{version}":
        raise VerifyError(f"tag 与 manifest 不一致: tag={tag} version={version}")
    if data.get("channel") != channel:
        raise VerifyError(
            f"manifest channel 不匹配: {data.get('channel')!r} != {channel!r}")

    checked: list[dict] = []
    for kind in ARTIFACT_KINDS:
        item = data.get("artifacts", {}).get(kind)
        if item is not None:
            checked.append(_verify_artifact(assets_dir, kind, item))
    installer = data.get("installer")
    if installer:
        checked.append(_verify_installer(assets_dir, installer))
        if make_latest:
            expected_name = f"XuanInstaller_V{version}.exe"
            names = {_basename(u) for u in installer.get("urls") or []}
            if expected_name not in names:
                raise VerifyError(
                    "make_latest=true 要求 installer 资产名为 "
                    f"{expected_name}（V17 latest 按 XuanInstaller_V*.exe 查找），"
                    f"实际={sorted(names)}")
    elif make_latest:
        raise VerifyError(
            "make_latest=true 要求 Release 带完整 installer（V17 latest 升级入口）")
    return {
        "tag": tag,
        "version": version,
        "channel": channel,
        "commit": str(data["release"].get("commit") or ""),
        "installer": bool(installer),
        "make_latest": bool(make_latest),
        "checked": checked,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tag", required=True,
                        help="Release tag，例如 v0.18.3")
    parser.add_argument("--assets-dir", required=True,
                        help="gh release download 下载的资产目录")
    parser.add_argument("--public-key", default="",
                        help="受信任的 Ed25519 公钥 base64；也可用 MANIFEST_PUBLIC_KEY")
    parser.add_argument("--make-latest", default="false",
                        choices=("true", "false"),
                        help="是否将 Release 设为 latest；无 installer 时必须为 false")
    parser.add_argument("--channel", default="stable")
    parser.add_argument("--pages-dir", default="",
                        help="可选：把 latest.json/public_key.txt 写入该 Pages 目录")
    args = parser.parse_args(argv)

    public_key = args.public_key.strip()
    if not public_key:
        import os
        public_key = str(os.environ.get("MANIFEST_PUBLIC_KEY") or "").strip()
    try:
        summary = verify_release(
            args.tag, Path(args.assets_dir), public_key,
            make_latest=args.make_latest == "true", channel=args.channel)
    except ManifestError as e:
        print(f"RELEASE_VERIFY_FAILED: {e}", file=sys.stderr)
        return 1
    except VerifyError as e:
        print(f"RELEASE_VERIFY_FAILED: {e}", file=sys.stderr)
        return 1

    if args.pages_dir:
        pages_dir = Path(args.pages_dir)
        pages_dir.mkdir(parents=True, exist_ok=True)
        src = Path(args.assets_dir) / "latest.json"
        shutil.copyfile(src, pages_dir / "latest.json")
        (pages_dir / "public_key.txt").write_text(public_key, encoding="utf-8")
        summary["pages_dir"] = str(pages_dir)

    print("RELEASE_VERIFY_OK")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
