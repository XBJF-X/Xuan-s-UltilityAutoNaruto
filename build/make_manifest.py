# -*- coding: utf-8 -*-
"""V18 发布制品打包与签名 manifest 生成。

输出：
  build/pages/updates/<channel>/win-x64/latest.json
  build/out/app-<version>-<commit>.zip
  build/out/deps-<deps-id>.zip
  build/out/assets-<assets-id>.zip

用法（本地/CI）：
  python build/make_manifest.py --version 18.0.0 --channel stable \
    --base-url https://github.com/OWNER/REPO/releases/download/v18.0.0 \
    --private-key /path/to/key.pem --key-id release-2026
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import zipfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / "build"
RELEASE = BUILD / "release"
OUT = BUILD / "out"
PAGES = BUILD / "pages"

ZIP_DATE = (1980, 1, 1, 0, 0, 0)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _add_tree(zf: zipfile.ZipFile, source: Path, arc_root: str = "") -> int:
    count = 0
    for path in sorted(source.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(source).as_posix()
        arc = f"{arc_root}/{rel}" if arc_root else rel
        info = zipfile.ZipInfo(arc, date_time=ZIP_DATE)
        info.compress_type = zipfile.ZIP_DEFLATED
        info.external_attr = 0o644 << 16
        with open(path, "rb") as f:
            zf.writestr(info, f.read())
        count += 1
    return count


def make_zip(source: Path, dest: Path, arc_root: str = "") -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        count = _add_tree(zf, source, arc_root)
    if count == 0:
        tmp.unlink(missing_ok=True)
        raise SystemExit(f"制品为空: {source}")
    os.replace(tmp, dest)
    return dest


def read_install_state() -> dict:
    path = RELEASE / "state" / "install.json"
    if not path.is_file():
        raise SystemExit("缺少 build/release/state/install.json，请先 assemble")
    return json.loads(path.read_text(encoding="utf-8"))


def build_packs(version: str, commit: str, installer: Path | None,
                base_url: str, out_dir: Path) -> dict:
    state = read_install_state()
    active = state.get("active") or {}
    app_slot = str(active.get("app") or "")
    deps_slot = str(active.get("deps") or "")
    assets_slot = str(active.get("assets") or "")
    app_dir = RELEASE / "app" / "versions" / app_slot
    deps_dir = RELEASE / "deps" / "versions" / deps_slot
    assets_dir = RELEASE / "assets" / "versions" / assets_slot
    if not app_dir.is_dir():
        raise SystemExit(f"缺少 app slot: {app_dir}")
    if not deps_dir.is_dir():
        raise SystemExit(f"缺少 deps slot: {deps_dir}")
    if not assets_dir.is_dir():
        raise SystemExit(f"缺少 assets slot: {assets_dir}")

    out_dir.mkdir(parents=True, exist_ok=True)
    app_zip = make_zip(app_dir, out_dir / f"app-{version}-{commit}.zip")
    deps_zip = make_zip(deps_dir, out_dir / f"deps-{deps_slot}.zip")
    assets_zip = make_zip(assets_dir, out_dir / f"assets-{assets_slot}.zip")

    base = base_url.rstrip("/")
    artifacts = {}
    for kind, zip_path, artifact_id in (
            ("app", app_zip, app_slot),
            ("deps", deps_zip, deps_slot),
            ("assets", assets_zip, assets_slot)):
        artifacts[kind] = {
            "id": artifact_id,
            "sha256": sha256_file(zip_path),
            "size": zip_path.stat().st_size,
            "urls": [f"{base}/{zip_path.name}"],
        }
    installer_info = None
    if installer and installer.is_file():
        inst_name = f"XuanInstaller_V{version}.exe"
        installer_info = {
            "version": version,
            "sha256": sha256_file(installer),
            "size": installer.stat().st_size,
            "urls": [f"{base}/{inst_name}"],
        }
    return {"artifacts": artifacts, "installer": installer_info}


def load_private_key(path: Path):
    try:
        from cryptography.hazmat.primitives import serialization
    except ImportError as e:
        raise SystemExit("生成签名需要 cryptography：pip install cryptography") from e
    return serialization.load_pem_private_key(path.read_bytes(), password=None)


def public_key_b64(private_key_path: Path) -> str:
    from cryptography.hazmat.primitives import serialization
    key = load_private_key(private_key_path)
    public = key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return base64.b64encode(public).decode("ascii")


def sign_payload(payload: dict, private_key_path: Path, key_id: str) -> dict:
    from cryptography.hazmat.primitives import serialization
    key = load_private_key(private_key_path)
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                           separators=(",", ":")).encode("utf-8")
    signature = key.sign(canonical)
    public = key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return {
        "payload": payload,
        "signature": base64.b64encode(signature).decode("ascii"),
        "key_id": key_id,
        "public_key": base64.b64encode(public).decode("ascii"),
    }


def build_manifest(version: str, channel: str, base_url: str,
                   installer: Path | None, private_key: Path | None,
                   key_id: str, commit: str = "",
                   min_launcher: str = "") -> dict:
    packs = build_packs(version, commit or "local", installer, base_url, OUT)
    payload = {
        "schema": 1,
        "channel": channel,
        "release": {
            "version": version,
            "commit": commit or "local",
            "published_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "min_launcher": min_launcher or version,
            "min_runtime": "cp312-win-x64-base",
        },
        "artifacts": packs["artifacts"],
        "installer": packs.get("installer"),
        "rollout": {"percent": 100, "blocked_versions": []},
    }
    if private_key is None:
        return {"payload": payload, "signature": "", "key_id": key_id}
    return sign_payload(payload, private_key, key_id)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--version", required=True)
    parser.add_argument("--channel", default="stable")
    parser.add_argument("--base-url", required=True,
                        help="artifact 下载基地址（GitHub Release 或自建源）")
    parser.add_argument("--installer", default="")
    parser.add_argument("--private-key", default="")
    parser.add_argument("--key-id", default="release")
    parser.add_argument("--commit", default="")
    parser.add_argument("--min-launcher", default="",
                        help="要求的最低 launcher 版本；app-only 更新应沿用旧值")
    parser.add_argument("--output", default="")
    parser.add_argument("--public-key-out", default="",
                        help="把私钥对应的 Ed25519 公钥写到该文件（供安装包携带）")
    parser.add_argument("--print-public-key", action="store_true",
                        help="只输出私钥对应的公钥 base64")
    args = parser.parse_args()
    installer = Path(args.installer) if args.installer else None
    key = Path(args.private_key) if args.private_key else None
    if args.print_public_key:
        if key is None:
            raise SystemExit("--print-public-key 需要 --private-key")
        print(public_key_b64(key))
        return 0
    if args.public_key_out:
        if key is None:
            raise SystemExit("--public-key-out 需要 --private-key")
        out_key = Path(args.public_key_out)
        out_key.parent.mkdir(parents=True, exist_ok=True)
        out_key.write_text(public_key_b64(key), encoding="utf-8")
    envelope = build_manifest(args.version, args.channel, args.base_url,
                              installer, key, args.key_id, args.commit,
                              args.min_launcher)
    out = Path(args.output) if args.output else (
        PAGES / "updates" / args.channel / "win-x64" / "latest.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(envelope, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    if envelope.get("signature"):
        (out.parent / "public_key.txt").write_text(
            str(envelope.get("public_key") or ""), encoding="utf-8")
    print(f"manifest -> {out}")
    print(json.dumps(envelope.get("payload", {}).get("artifacts", {}),
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
