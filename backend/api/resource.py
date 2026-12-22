"""资源管理器 API 路由 - 场景/元素的批量 CRUD 接口（新前端专用）

设计目标：
1. 前端初始化一次性全量读取（GET /resource/full），避免逐场景多次请求
2. 场景内元素一次批量读取（GET /resource/scenes/{scene_id}/elements），避免逐元素请求
3. 所有操作均按 UUID id 定位，前端不依赖旧版按名称定位

数据模型语义：
- Scene.id / Element.id 为 UUID 字符串主键
- 元素从属于唯一场景（Element.scene_id 外键必填，1:N）
- SceneEdge 表示场景之间的跳转边（source -> target）
"""
import functools
import logging
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, UploadFile, File
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response

from backend.tools.resource_db import ResourceDBManager
from backend.tools.resource_model import Scene, Element
from backend.core.enums import ElementType, MatchType

router = APIRouter()

logger = logging.getLogger("ResourceAPI")

_DEFAULT_TEST_SCENE_DIR = str(Path(__file__).resolve().parent.parent.parent / "test_scene")
_TEST_SCENE_DIR = _DEFAULT_TEST_SCENE_DIR

# 上传图片大小上限（10MB）：旧实现无限制地 `await file.read()` 整份进内存后再解码
_MAX_UPLOAD_BYTES = 10 * 1024 * 1024

# Windows 文件名非法字符（含控制字符）
_WINDOWS_INVALID_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _safe_scene_filename(name: str) -> str:
    """将场景名转换为安全的 Windows 文件名（不含非法字符、去除首尾空格与点）。"""
    safe = _WINDOWS_INVALID_CHARS.sub("_", str(name)).strip(" .")
    return safe or "scene"


def _is_developer_source_layout() -> bool:
    """是否源码 checkout 开发布局（打包/冻结/安装 app slot 一律 False）。"""
    if getattr(sys, "frozen", False):
        return False
    root = Path(__file__).resolve().parent.parent.parent
    if (root / "_build_info.py").exists():
        return False
    return ((root / "pyproject.toml").is_file()
            or (root / "build" / "build_release.py").is_file()
            or (root / ".git").exists())


def _developer_scene_root() -> Path:
    """M-21：底图写根仅允许开发者源码环境；XUAN_TEST_SCENE_DIR 仅供其隔离。"""
    if not _is_developer_source_layout():
        raise HTTPException(
            status_code=403,
            detail="仅开发者源码环境可用：打包/安装布局不提供 test_scene 底图写入")
    override = str(os.environ.get("XUAN_TEST_SCENE_DIR", "") or "").strip()
    if override:
        return Path(override).expanduser().resolve()
    current = Path(_TEST_SCENE_DIR)
    if str(current) != _DEFAULT_TEST_SCENE_DIR:
        # 兼容只读测试 patch 与本地隔离；仍受上面的源码布局门禁保护。
        return current
    return Path(__file__).resolve().parent.parent.parent / "test_scene"


def _scene_read_root() -> Path:
    """读取底图根：测试 patch 优先；隔离 env 仅在源码开发布局生效。"""
    current = Path(_TEST_SCENE_DIR)
    if str(current) != _DEFAULT_TEST_SCENE_DIR:
        return current
    override = str(os.environ.get("XUAN_TEST_SCENE_DIR", "") or "").strip()
    if override and _is_developer_source_layout():
        return Path(override).expanduser().resolve()
    return current

# ===== 元素图片 / 场景底图 =====
@router.get("/elements/{element_id}/image")
def get_element_image(element_id: str):
    """获取元素图像（仅存 4 通道 BGRA 原始字节），转为 PNG 返回，供前端 <img> 或 Canvas 显示"""
    element = _db.get_element_by_id(element_id)
    if element is None:
        raise HTTPException(status_code=404, detail="元素不存在")
    raw = getattr(element, "bgra", None)
    if not raw:
        raise HTTPException(status_code=404, detail="该元素没有图像")
    try:
        import numpy as np
        import cv2
        buf = np.frombuffer(bytes(raw), dtype=np.uint8)
        img = cv2.imdecode(buf, cv2.IMREAD_UNCHANGED)
        if img is None:
            raise HTTPException(status_code=404, detail="图像解码失败")
        ok, png = cv2.imencode(".png", img)
        if not ok:
            raise HTTPException(status_code=500, detail="图像编码失败")
        return Response(content=png.tobytes(), media_type="image/png")
    except ImportError:
        # 无 cv2 时直接返回原始字节（保守降级）
        return Response(content=bytes(raw), media_type="image/png")


@router.post("/elements/{element_id}/image")
async def upload_element_image(element_id: str, file: UploadFile = File(...)):
    """上传/替换元素图像（原始 PNG 字节直接存 bgra，gray/mask 运行时推导），支持 PNG/JPG 等格式

    只读文件是异步的；落库与共享 SceneGraph 同步（cv2 重算 gray/mask，甚至首次构建
    整张场景图 ~1.3s）投递到线程池执行——否则会阻塞事件循环（WS 日志推送同 loop）。
    """
    if _db.get_element_by_id(element_id) is None:
        raise HTTPException(status_code=404, detail="元素不存在")
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="文件为空")
    if len(data) > _MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"图片过大（{len(data) // 1024}KB），上限 {_MAX_UPLOAD_BYTES // 1024}KB")
    await run_in_threadpool(_apply_element_image_upload, element_id, data)
    return {"ok": True}


def _apply_element_image_upload(element_id: str, data: bytes) -> None:
    """元素图像落库 + 同步共享 SceneGraph（在线程池执行）"""
    ok = _db.update_element_by_id(element_id, bgra=data)
    if not ok:
        raise HTTPException(status_code=500, detail="图像保存失败")
    # 同步共享 SceneGraph 单例：重新推导 gray/mask，保证后续匹配/识别用新图
    updated = _db.get_element_by_id(element_id)
    if updated is not None:
        _sync_graph_element(updated, refresh_image=True)


@router.get("/scenes/{scene_id}/base_image")
def get_scene_base_image(scene_id: str):
    """获取场景底图：优先返回 test_scene/{场景名}.png，不存在则返回 1600x900 白色占位图"""
    scene_name = _db.get_scene_name_by_id(scene_id)
    if scene_name is None:
        raise HTTPException(status_code=404, detail="场景不存在")
    scene_root = _scene_read_root()
    candidates = [
        scene_root / f"{_safe_scene_filename(scene_name)}.png",
        scene_root / f"{_safe_scene_filename(scene_name)}.jpg",
        scene_root / f"{_safe_scene_filename(scene_name)}.jpeg",
    ]
    for p in candidates:
        if p.exists():
            # 按实际扩展名返回正确的媒体类型（png → image/png，jpg/jpeg → image/jpeg）
            media_type = "image/png" if p.suffix.lower() == ".png" else "image/jpeg"
            return Response(content=p.read_bytes(), media_type=media_type)
    # 未找到底图：生成 1600x900 白色占位图
    try:
        import numpy as np
        import cv2
        img = np.full((900, 1600, 3), 255, dtype=np.uint8)
        ok, png = cv2.imencode(".png", img)
        if ok:
            return Response(content=png.tobytes(), media_type="image/png")
    except ImportError:
        pass
    raise HTTPException(status_code=404, detail="未找到场景底图")


@router.post("/scenes/{scene_id}/base_image")
async def upload_scene_base_image(scene_id: str, file: UploadFile = File(...)):
    """上传/替换场景底图：统一转为 PNG 并保存为 test_scene/{场景名}.png

    cv2 解码/编码 + 落盘在线程池执行（大图编解码可达秒级，不能阻塞事件循环）。
    """
    scene_name = _db.get_scene_name_by_id(scene_id)
    if scene_name is None:
        raise HTTPException(status_code=404, detail="场景不存在")
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="文件为空")
    if len(data) > _MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"图片过大（{len(data) // 1024}KB），上限 {_MAX_UPLOAD_BYTES // 1024}KB")
    safe_name = await run_in_threadpool(
        _store_scene_base_image, scene_name, data)
    return {"ok": True, "path": f"test_scene/{safe_name}.png"}


@router.delete("/scenes/{scene_id}/base_image")
def delete_scene_base_image(scene_id: str):
    """删除场景底图：仅开发者源码 test_scene 根内安全操作（M-21）。"""
    scene_name = _db.get_scene_name_by_id(scene_id)
    if scene_name is None:
        raise HTTPException(status_code=404, detail="场景不存在")
    root = _developer_scene_root()
    safe_name = _safe_scene_filename(scene_name)
    removed: list[str] = []
    root_resolved = root.resolve()
    for ext in (".png", ".jpg", ".jpeg"):
        candidate = root / f"{safe_name}{ext}"
        try:
            resolved = candidate.resolve()
            resolved.relative_to(root_resolved)
        except (OSError, ValueError):
            continue
        if resolved.is_file():
            try:
                resolved.unlink()
                removed.append(resolved.name)
            except OSError as e:
                raise HTTPException(
                    status_code=500, detail=f"删除场景底图失败: {e}")
    return {"ok": True, "removed": removed}


def _store_scene_base_image(scene_name: str, data: bytes) -> str:
    """把上传字节统一转 PNG 并落盘，返回安全文件名（在线程池执行）"""
    dest_dir = _developer_scene_root()
    try:
        import numpy as np
        import cv2
        buf = np.frombuffer(data, dtype=np.uint8)
        img = cv2.imdecode(buf, cv2.IMREAD_UNCHANGED)
        if img is None:
            raise HTTPException(
                status_code=400, detail="无法解码为图片，请上传 PNG/JPG 等图片文件")
        ok, png = cv2.imencode(".png", img)
        if not ok:
            raise HTTPException(status_code=500, detail="PNG 编码失败")
        data = png.tobytes()
    except ImportError:
        # 无 cv2 环境时降级：仅接受原始 PNG 字节原样保存（注明影响范围）
        if data[:8] != b"\x89PNG\r\n\x1a\n":
            raise HTTPException(status_code=400, detail="缺少 cv2 环境，仅支持上传 PNG")
    safe_name = _safe_scene_filename(scene_name)
    dest = dest_dir / f"{safe_name}.png"
    tmp_path: Path | None = None
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
        root_resolved = dest_dir.resolve()
        if dest.resolve().parent != root_resolved:
            raise HTTPException(status_code=400, detail="非法场景底图路径")
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{safe_name}.", suffix=".tmp.png", dir=str(dest_dir))
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(tmp_path), str(dest))
        tmp_path = None
    except HTTPException:
        raise
    except Exception as e:
        logger.error("场景底图原子写入失败: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail=f"场景底图保存失败: {e}")
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
    return safe_name

_db = ResourceDBManager()


# ===== 状态 =====
@router.get("/status")
def resource_status():
    """资源管理器状态"""
    return {"status": "ok", "module": "resourcemanager", "ready": True}


# ===== 全量批量读取（前端初始化） =====
@router.get("/full")
def get_full():
    """一次性全量读取所有场景及其元素概要（不含二进制图像），供前端初始化

    `include_images=False`：只读元数据（`defer(element.bgra)`），不搬运图片字节——
    本接口从一开始就"不含二进制图像"，加载它纯属浪费（实测一次 349MB 的重复图片，
    换成 selectinload + defer 后峰值 453MB → 4MB）。
    """
    scenes = _db.get_all_scenes(include_images=False)
    return {
        "scenes": [_scene_detail(s) for s in scenes],
    }


# ===== 场景 CRUD =====
@router.get("/scenes")
def list_scenes():
    """全量场景列表（不包含元素，也不读图片字节）"""
    scenes = _db.get_all_scenes(include_images=False)
    return {"scenes": [_scene_summary(s) for s in scenes]}


@router.post("/scenes")
def create_scene(payload: dict):
    """新增场景"""
    name = str(payload.get("name", "")).strip()
    if not name:
        raise HTTPException(status_code=400, detail="场景名称不能为空")
    ok = _db.add_scene(name)
    if not ok:
        raise HTTPException(status_code=400, detail="场景创建失败（可能名称已存在）")
    scene = _db.get_scene_by_name(name)
    if scene is not None:
        _sync_graph_scene_create(getattr(scene, "id", ""), name)
    _invalidate_graph_edges()
    return {"scene": _scene_summary(scene) if scene else {"name": name, "id": None}}


@router.put("/scenes/{scene_id}")
def update_scene(scene_id: str, payload: dict):
    """更新场景（支持改名）"""
    new_name = payload.get("name")
    if new_name is not None:
        new_name = str(new_name).strip()
        if not new_name:
            raise HTTPException(status_code=400, detail="场景名称不能为空")
        ok = _db.rename_scene_by_id(scene_id, new_name)
        if not ok:
            raise HTTPException(status_code=400, detail="场景重命名失败（可能名称已存在）")
        _sync_graph_scene_rename(scene_id, new_name)
        # 边/候选集索引以场景名为键，改名后必须重建
        _invalidate_graph_edges()
    return {"ok": True}


@router.delete("/scenes/{scene_id}")
def delete_scene(scene_id: str):
    """删除场景及其全部元素、跳转边"""
    ok = _db.delete_scene_by_id(scene_id)
    if not ok:
        raise HTTPException(status_code=404, detail="场景不存在")
    _unsync_graph_scene(scene_id)
    # 场景删除会连带删除其全部边 → 候选集索引必须重建
    _invalidate_graph_edges()
    return {"ok": True}


# ===== 场景跳转边 CRUD =====
@router.get("/edges")
def list_edges():
    """全量场景跳转边"""
    edges = _db.get_all_scene_edges()
    return {
        "edges": [
            {"id": e.id, "source_scene_id": e.source_scene_id, "target_scene_id": e.target_scene_id}
            for e in edges
        ]
    }


@router.post("/edges")
def create_edge(payload: dict):
    """新增场景跳转边"""
    source_scene_id = payload.get("source_scene_id")
    target_scene_id = payload.get("target_scene_id")
    if not source_scene_id or not target_scene_id:
        raise HTTPException(status_code=400, detail="缺少 source_scene_id 或 target_scene_id")
    ok = _db.add_scene_edge_by_ids(str(source_scene_id), str(target_scene_id))
    if not ok:
        raise HTTPException(status_code=400, detail="场景跳转边创建失败")
    # 识别链按转移图裁剪候选集，边变化后必须失效索引，否则仍按旧邻居裁剪
    _invalidate_graph_edges()
    return {"ok": True}


@router.delete("/edges")
def delete_edge(payload: dict):
    """删除场景跳转边"""
    source_scene_id = payload.get("source_scene_id")
    target_scene_id = payload.get("target_scene_id")
    if not source_scene_id or not target_scene_id:
        raise HTTPException(status_code=400, detail="缺少 source_scene_id 或 target_scene_id")
    ok = _db.delete_scene_edge_by_ids(str(source_scene_id), str(target_scene_id))
    if not ok:
        raise HTTPException(status_code=404, detail="场景跳转边不存在")
    # 同上：删边后候选集必须重建
    _invalidate_graph_edges()
    return {"ok": True}


# ===== 运行时「待补边」清单（识别兜底学到的缺失跳转，人工确认后落库） =====
def _peek_scene_index():
    """取已构建的场景候选索引；未构建返回 None（**不触发构建**）。"""
    from backend.services.scheduler_service import peek_shared_scene_graph
    from backend.core.legacy.Scene.SceneIndex import peek_scene_index
    graph = peek_shared_scene_graph()
    if graph is None:
        return None
    return peek_scene_index(graph)


@router.get("/scene-edges/pending")
def list_pending_scene_edges():
    """运行时学到的「待补边」：数据库里缺失、但识别时实际发生过的场景跳转。

    场景识别按转移图裁剪候选集，候选集未命中会全量兜底并记住实际跳转，使同一处缺边
    只付一次兜底代价；这里把"建议补上的边"暴露给资源管理器，确认无误后调
    `POST /scene-edges/pending/apply` 落库（**不会自动写库**：学习边可能来自误判）。
    """
    index = _peek_scene_index()
    if index is None:
        return {
            "available": False,
            "reason": "场景候选索引尚未构建（本次运行还没做过识别兜底）",
            "count": 0,
            "edges": [],
        }
    pairs = index.pending_edges()
    return {
        "available": True,
        "reason": "",
        "count": len(pairs),
        "edges": [{"source": src, "target": dst} for src, dst in pairs],
    }


@router.post("/scene-edges/pending/apply")
def apply_pending_scene_edges(payload: dict | None = None):
    """把「待补边」写入场景库（按场景名），成功后从清单移除并失效候选集索引。

    payload.edges 可选：只应用指定子集（``[{"source": ..., "target": ...}]``），缺省全部应用。
    返回 ``applied`` 条数、``failed`` 明细（多为"边已存在"或场景名不存在）与 ``remaining`` 剩余条数。
    """
    index = _peek_scene_index()
    if index is None:
        raise HTTPException(status_code=409, detail="场景候选索引尚未构建，无待补边可应用")
    payload = payload or {}
    raw = payload.get("edges")
    if raw is None:
        pairs = index.pending_edges()
    else:
        if not isinstance(raw, list):
            raise HTTPException(status_code=400, detail="edges 必须是数组")
        pairs = []
        for item in raw:
            item = item or {}
            source = str(item.get("source", "")).strip()
            target = str(item.get("target", "")).strip()
            if not source or not target:
                raise HTTPException(status_code=400, detail="edges 每项都需要 source 与 target")
            pairs.append((source, target))
    if not pairs:
        return {"ok": True, "applied": 0, "failed": [], "remaining": 0}

    applied: list[dict] = []
    failed: list[dict] = []
    for source, target in pairs:
        try:
            ok = _db.add_scene_edge(source, target)
        except Exception as e:
            logger.error("待补边落库失败: %s -> %s", source, target, exc_info=e)
            ok = False
        entry = {"source": source, "target": target}
        (applied if ok else failed).append(entry)

    if applied:
        index.clear_pending_edges(
            [(entry["source"], entry["target"]) for entry in applied])
        # 边变化后候选集索引必须重建，否则识别仍按旧邻居裁剪
        _invalidate_graph_edges()
    if failed:
        logger.warning("待补边部分落库失败（多为边已存在或场景名不存在）: %s", failed)
    return {
        "ok": not failed,
        "applied": len(applied),
        "failed": failed,
        "remaining": len(index.pending_edges()),
    }


# ===== TransitionManager 已实现跳转（供前端场景有向图判断边是否实现，未实现的单向边标红） =====
_transitions_cache: list[dict] | None = None


def _implemented_transitions() -> list[dict]:
    """已注册场景跳转 (source, target)（带缓存，旧 /transitions 与 /graph 共用）。"""
    global _transitions_cache
    if _transitions_cache is None:
        from backend.core.legacy.Scene.TransitionManager import TransitionManager
        tm = TransitionManager(None)
        _transitions_cache = [
            {"source": s, "target": t} for s, t in tm.transition_map.keys()
        ]
    return _transitions_cache


@router.get("/transitions")
def get_implemented_transitions():
    """返回 backend/core/legacy/Scene/TransitionManager.py 中已注册的所有场景跳转 (source, target)。

    仅构建注册表（TransitionManager(None) 只执行 _register_transitions 注册装饰器，
    不依赖 Config/Operationer），返回后可判断 DB 中的每条边是否在 TransitionManager 中实现。
    """
    return {"transitions": _implemented_transitions()}


def _scene_image_names() -> set[str]:
    """test_scene 目录下现有图片文件名集合（一次性 scandir，~1ms/200 场景）。"""
    try:
        return {entry.name.lower() for entry in _scene_read_root().iterdir()
                if entry.is_file() and entry.name.lower().endswith((".png", ".jpg", ".jpeg"))}
    except OSError:
        return set()


def _scene_has_base_image(scene_name: str, image_names: set[str]) -> bool:
    safe = _safe_scene_filename(scene_name)
    for ext in (".png", ".jpg", ".jpeg"):
        if f"{safe}{ext}".lower() in image_names:
            return True
    return False


@router.get("/graph")
def get_resource_graph():
    """场景资源图专用轻量数据（2026-12-08：替代 full+edges+transitions+200 次底图探测）。

    返回场景（id/name/是否有标志元素/是否有底图）、跳转边、已实现跳转；**不含元素字段、
    不读任何图片字节**——旧前端的场景图每次要下载 199 张底图（合计 608MB）只为判断一个
    布尔值，这里改为服务端 scandir 一次。
    """
    rows = _db.get_scene_graph_rows()
    image_names = _scene_image_names()
    symbols = rows.get("symbols") or {}
    scenes = [
        {
            "id": str(scene_id),
            "name": str(name or scene_id),
            "hasSymbol": bool(symbols.get(str(scene_id))),
            "hasBaseImage": _scene_has_base_image(str(name or ""), image_names),
        }
        for scene_id, name in (rows.get("scenes") or [])
    ]
    # 边语义：DB 跳转边 + TransitionManager 是否注册 = 导航边；否则是合法跳转边。
    # 不再用红色“未实现”表示错误：导航只是叠加在跳转边上。
    scene_names = {str(scene_id): str(name or scene_id)
                   for scene_id, name in (rows.get("scenes") or [])}
    transitions = _implemented_transitions()
    transition_pairs = {
        (str(item.get("source") or ""), str(item.get("target") or ""))
        for item in transitions or [] if isinstance(item, dict)
    }
    edges = []
    for edge_id, source, target in (rows.get("edges") or []):
        source_id, target_id = str(source), str(target)
        source_name = scene_names.get(source_id, source_id)
        target_name = scene_names.get(target_id, target_id)
        edges.append({
            "id": edge_id,
            "source_scene_id": source_id,
            "target_scene_id": target_id,
            "kind": ("nav" if (source_name, target_name) in transition_pairs
                     else "jump"),
        })

    # 学习边：只在索引已构建时读取，不触发构建；它是内存候选，不是数据库表。
    learned_edges: list[dict] = []
    try:
        index = _peek_scene_index()
        if index is not None:
            learned_edges = [
                {"source": str(src), "target": str(dst)}
                for src, dst in index.pending_edges()
            ]
    except Exception as e:
        logger.debug("读取学习边失败（资源图按空处理）: %s", e)

    return {"scenes": scenes, "edges": edges,
            "transitions": transitions,
            "learned_edges": learned_edges}


# ===== 场景内元素批量读取 =====
@router.get("/scenes/{scene_id}/elements")
def list_scene_elements(scene_id: str):
    """一次批量读取场景内全部元素（不含二进制图像）"""
    elements = _db.get_scene_elements_by_id(scene_id)
    return {"scene_id": scene_id, "elements": [_element_summary(e) for e in elements]}


# ===== 元素 CRUD（元素从属于唯一场景） =====
@router.post("/elements")
def create_element(payload: dict):
    """新增元素（必须指定所属场景 scene_id）"""
    scene_id = str(payload.get("scene_id", "")).strip()
    name = str(payload.get("name", "")).strip()
    if not scene_id:
        raise HTTPException(status_code=400, detail="缺少 scene_id")
    if not name:
        raise HTTPException(status_code=400, detail="元素名称不能为空")

    fields = _filter_element_fields(payload, include_name=False)
    element = _db.add_element(scene_id, name, **fields)
    if element is None:
        raise HTTPException(status_code=400, detail="元素创建失败（场景不存在或同名元素已存在）")
    _sync_graph_element(element)
    return {"element": _element_summary(element)}


@router.put("/elements/{element_id}")
def update_element(element_id: str, payload: dict):
    """更新元素字段（名称、类型、阈值、坐标等）"""
    fields = _filter_element_fields(payload)
    if not fields:
        raise HTTPException(status_code=400, detail="没有可更新的字段")
    ok = _db.update_element_by_id(element_id, **fields)
    if not ok:
        raise HTTPException(status_code=404, detail="元素不存在或更新失败")
    # 同步共享 SceneGraph 单例：ROI/阈值/名称等字段变更后识别/匹配必须用新值
    updated = _db.get_element_by_id(element_id)
    if updated is not None:
        _sync_graph_element(updated)
    return {"ok": True}


@router.delete("/elements/{element_id}")
def delete_element(element_id: str):
    """删除元素（从场景中移除）"""
    ok = _db.delete_element_by_id(element_id)
    if not ok:
        raise HTTPException(status_code=404, detail="元素不存在")
    _unsync_graph_element(element_id)
    return {"ok": True}


# ===== 场景/元素匹配与 OCR 识别（编辑器内联验证） =====

def _load_scene_image(scene_id: str):
    """加载场景底图（test_scene/{场景名}.png 等），返回 BGR numpy 数组；无底图抛 400"""
    from backend.core.legacy.Scene.SceneGraph import SceneGraph  # noqa: F401 (确保初始化逻辑一致)
    scene = _db.get_scene_by_id(scene_id)
    if scene is None:
        raise HTTPException(status_code=404, detail="场景不存在")
    scene_root = _scene_read_root()
    candidates = [
        scene_root / f"{_safe_scene_filename(scene.name)}.png",
        scene_root / f"{_safe_scene_filename(scene.name)}.jpg",
        scene_root / f"{_safe_scene_filename(scene.name)}.jpeg",
    ]
    for p in candidates:
        if p.exists():
            import numpy as np
            import cv2
            img = cv2.imdecode(np.fromfile(str(p), dtype=np.uint8), cv2.IMREAD_UNCHANGED)
            if img is not None:
                if img.ndim == 3 and img.shape[-1] == 4:
                    img = cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)
                return img
    raise HTTPException(status_code=400, detail="场景不存在底图（test_scene/{场景名}.png），无法执行匹配/识别")


# ===== 共享 Recognizer 单例 =====
# 复用全局共享 SceneGraph + 共享 OnnxOcr，避免每次「执行匹配/OCR」请求
# 重新解码全部元素图、重新加载 OCR 模型（峰值内存可达 ~200MB）。
_recognizer_singleton = None


def _get_recognizer():
    """获取模块级共享 Recognizer（惰性构建，线程安全由 GIL + 幂等赋值保证）。"""
    global _recognizer_singleton
    if _recognizer_singleton is None:
        from backend.core.legacy.Recognizer import Recognizer
        from backend.services.scheduler_service import get_shared_scene_graph
        _recognizer_singleton = Recognizer(get_shared_scene_graph())
    return _recognizer_singleton


def _hold_ocr(func):
    """资源页执行"匹配/OCR"期间持有 OCR 资源，避免被后台释放掉正在用的引擎。

    只是引用计数 +1/-1（异常路径也保证 -1），失败不影响主流程。
    """
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        runtime = None
        try:
            from backend.runtime import ocr_runtime
            ocr_runtime.acquire("resource-page")
            runtime = ocr_runtime
        except Exception as e:
            logger.debug("登记 OCR 占用失败（忽略）: %s", e)
        try:
            return func(*args, **kwargs)
        finally:
            if runtime is not None:
                try:
                    runtime.release("resource-page")
                except Exception as e:
                    logger.debug("释放 OCR 占用失败（忽略）: %s", e)
    return wrapper


def _find_scene_in_graph(recognizer, scene_id: str):
    """从 recognizer.scene_graph 中按场景 id 查找共享场景对象（含 gray/mask 元素）。"""
    for scene in recognizer.scene_graph.scenes.values():
        if str(getattr(scene, "id", "")) == str(scene_id):
            return scene
    return None


@router.post("/scenes/{scene_id}/match")
@_hold_ocr
def match_scene(scene_id: str):
    """场景执行匹配：加载底图并调用 recognizer.scene() 识别当前底图属于哪个场景

    未匹配时附带 ``failure``：当前场景每个标志元素的最高相似度/阈值/最高响应框，
    供编辑器显示"差多少"并可打开模板匹配热力图（调阈值用）。
    """
    scene = _db.get_scene_by_id(scene_id)
    if scene is None:
        raise HTTPException(status_code=404, detail="场景不存在")
    scene_img = _load_scene_image(scene_id)
    recognizer = _get_recognizer()
    try:
        recognized = recognizer.scene(scene_img, bool_debug=False)
        recognized_name = recognized.name if hasattr(recognized, "name") else str(recognized)
        matched = recognized_name == scene.name
        result = {
            "ok": True,
            "scene_id": scene_id,
            "scene_name": scene.name,
            "recognized": recognized_name,
            "matched": matched,
        }
        if not matched:
            graph_scene = _find_scene_in_graph(recognizer, scene_id)
            if graph_scene is not None:
                try:
                    failure = recognizer.scene_failure_details(graph_scene, scene_img)
                except Exception as e:  # noqa: BLE001 - 诊断失败不应破坏主匹配结果
                    logger.warning("场景失败诊断出错（scene_id=%s）: %s", scene_id, e)
                    failure = {"reason": "debug_error", "error": str(e), "symbols": []}
            else:
                failure = {"reason": "scene_not_in_graph", "symbols": []}
            if failure.get("reason") == "recognized_other":
                failure["reason"] = "other_scene"
            failure["recognized"] = recognized_name
            result["failure"] = failure
        return result
    except Exception as e:
        logger.error("场景匹配失败（scene_id=%s）: %s", scene_id, e, exc_info=e)
        return {"ok": False, "matched": False, "error": str(e)}


@router.get("/scenes/{scene_id}/match-heatmap/{element_id}")
@_hold_ocr
def match_scene_heatmap(scene_id: str, element_id: str):
    """生成某标志元素对当前底图的模板匹配热力图（PNG）。

    仅支持 IMG/TEMPLATE 标志元素；SIFT/OCR/非标志元素返回 400 并说明原因。
    热力图用于场景识别失败时定位最高响应区域、判断阈值是否偏高。
    """
    scene = _db.get_scene_by_id(scene_id)
    if scene is None:
        raise HTTPException(status_code=404, detail="场景不存在")
    recognizer = _get_recognizer()
    graph_scene = _find_scene_in_graph(recognizer, scene_id)
    element = None
    if graph_scene is not None:
        for candidate in getattr(graph_scene, "elements", []) or []:
            if str(getattr(candidate, "id", "")) == str(element_id):
                element = candidate
                break
    if element is None:
        raise HTTPException(status_code=404, detail="元素不存在或不属于该场景")
    if not getattr(element, "symbol", False):
        raise HTTPException(status_code=400, detail="仅标志元素支持匹配热力图")
    if int(getattr(element, "type", -1)) != int(ElementType.IMG):
        raise HTTPException(status_code=400, detail="仅 IMG 类型标志元素支持模板匹配热力图")
    if int(getattr(element, "match_type", -1)) != int(MatchType.TEMPLATE):
        raise HTTPException(status_code=400, detail="仅模板匹配（TEMPLATE）标志元素支持热力图")
    scene_img = _load_scene_image(scene_id)
    png, metrics = recognizer.template_match_heatmap(element, scene_img)
    if png is None:
        detail = metrics.get("error") or "无法生成热力图（模板/ROI 尺寸不合法）"
        raise HTTPException(status_code=400, detail=detail)
    return Response(content=png, media_type="image/png")


def _find_element_in_graph(recognizer, element_id: str):
    """从 recognizer.scene_graph 中按 id 查找元素（SceneGraph 已预处理 gray/mask）"""
    for scene in recognizer.scene_graph.scenes.values():
        for e in scene.elements:
            if e.id == element_id:
                return e
    return None


def _invalidate_graph_edges():
    """场景/边变更后失效共享 SceneGraph 上的「候选集索引」（识别按转移图裁剪用）。

    不失效的后果：识别仍按旧邻居裁剪候选集（新增的边不生效、删除的边仍被扫描）。
    只作用于**已构建**的共享图（`peek_shared_scene_graph` 不触发构建），
    避免为一次资源编辑付出全量解码（~1.3s）的代价。
    """
    from backend.services.scheduler_service import peek_shared_scene_graph
    from backend.core.legacy.Scene.SceneIndex import invalidate_scene_index
    graph = peek_shared_scene_graph()
    if graph is not None:
        invalidate_scene_index(graph)


# ===== 共享 SceneGraph 单例同步 =====
# 共享 SceneGraph 首次构建时缓存了全部 Element 内存对象（含 ROI/阈值/gray/mask）。
# 资源管理器中增删改元素/场景后必须同步该缓存，否则「执行匹配/OCR」仍用旧数据
# （表现为"微调区域保存后识别又返回上次结果"）。
_GRAPH_SYNC_FIELDS = (
    "name", "symbol", "type", "threshold", "ratio_x", "ratio_y",
    "match_type", "roi_x", "roi_y", "roi_width", "roi_height",
    "ocr_min_score", "coordinate_x", "coordinate_y",
)


def _invalidate_scene_element_dict(scene):
    """失效 Scene.element_dict 的 cached_property 缓存（改名/增删元素后需重建）"""
    try:
        if "element_dict" in scene.__dict__:
            del scene.__dict__["element_dict"]
    except Exception:
        pass


def _refresh_graph_element_image(target, new_bgra_bytes):
    """IMG 元素 bgra 变更后复用统一图像处理（L-06：gray/mask 后释放 bgra）。"""
    if not new_bgra_bytes:
        return False
    try:
        from backend.core.scene_graph import apply_element_bgra
        if not apply_element_bgra(target, new_bgra_bytes):
            logger.warning("刷新 SceneGraph 元素图像失败：BGRA 解码为空")
            return False
        return True
    except Exception as e:
        logger.warning(f"刷新 SceneGraph 元素图像失败: {e}")
        return False


def _sync_graph_element(updated: Element, refresh_image: bool = False):
    """将最新元素字段同步到共享 SceneGraph 单例。

    - 共享 SceneGraph 为模块级单例，首次构建时缓存全部元素内存对象；
    - 元素在资源管理器中更新后不同步，识别/匹配仍用旧 ROI/阈值；
    - refresh_image=True（图片上传）时从 bgra 重新推导 gray/mask。
    """
    try:
        from backend.services.scheduler_service import get_shared_scene_graph
        graph = get_shared_scene_graph()
    except Exception as e:
        logger.warning("同步 SceneGraph 元素失败（无法取得共享图）: %s", e)
        return False
    scene = next((s for s in graph.scenes.values() if s.id == updated.scene_id), None)
    if scene is None:
        # M-25：共享图已构建但新场景尚未同步时，从数据库补建场景后继续，
        # 仍找不到则明确报错，不再静默丢弃元素同步。
        db_scene = None
        try:
            db_scene = _db.get_scene_by_id(updated.scene_id)
        except Exception as e:
            logger.warning("同步 SceneGraph 元素查询场景失败: %s", e)
        if db_scene is None:
            logger.error("同步 SceneGraph 元素[%s]失败：场景 %s 不存在",
                         getattr(updated, "id", ""), updated.scene_id)
            return False
        try:
            scene = Scene(id=db_scene.id, name=db_scene.name, elements=[])
        except Exception:
            scene = Scene(id=db_scene.id, name=db_scene.name)
            scene.elements = []
        graph.scenes[db_scene.name] = scene
    target = next((e for e in scene.elements if e.id == updated.id), None)
    if target is None:
        # 新建元素首次同步：直接追加
        scene.elements.append(updated)
        if updated.type == ElementType.IMG and getattr(updated, "bgra", None):
            _refresh_graph_element_image(updated, getattr(updated, "bgra", None))
        target = updated
    else:
        for f in _GRAPH_SYNC_FIELDS:
            try:
                setattr(target, f, getattr(updated, f))
            except Exception:
                pass
        if refresh_image:
            _refresh_graph_element_image(target, getattr(updated, "bgra", None))
    _invalidate_scene_element_dict(scene)
    return True


def _unsync_graph_element(element_id: str):
    """从共享 SceneGraph 单例移除元素（元素删除后）"""
    try:
        from backend.services.scheduler_service import get_shared_scene_graph
        graph = get_shared_scene_graph()
    except Exception:
        return
    for scene in graph.scenes.values():
        before = len(scene.elements)
        scene.elements = [e for e in scene.elements if e.id != element_id]
        if len(scene.elements) != before:
            _invalidate_scene_element_dict(scene)
            return


def _sync_graph_scene_create(scene_id: str, name: str) -> bool:
    """M-25：已构建共享 SceneGraph 时同步新建场景（不强制触发首次构建）。"""
    try:
        from backend.services.scheduler_service import peek_shared_scene_graph
        graph = peek_shared_scene_graph()
    except Exception as e:
        logger.debug("读取共享 SceneGraph 失败（忽略新建场景同步）: %s", e)
        return False
    if graph is None:
        return True
    scene_id = str(scene_id or "")
    name = str(name or "")
    if not name:
        return False
    try:
        existing = next(
            (s for s in graph.scenes.values()
             if str(getattr(s, "id", "")) == scene_id and scene_id),
            None)
        if existing is not None:
            for key, value in list(graph.scenes.items()):
                if value is existing and key != name:
                    del graph.scenes[key]
            existing.name = name
            graph.scenes[name] = existing
            return True
        try:
            new_scene = Scene(id=scene_id or str(name), name=name, elements=[])
        except Exception:
            new_scene = Scene(id=scene_id or str(name), name=name)
            new_scene.elements = []
        graph.scenes[name] = new_scene
        logger.info("已同步新建场景到共享 SceneGraph：%s", name)
        return True
    except Exception as e:
        logger.warning("同步新建场景[%s]到共享 SceneGraph 失败: %s", name, e)
        return False


def _sync_graph_scene_rename(scene_id: str, new_name: str):
    """同步共享 SceneGraph 中的场景改名（graph.scenes 以场景名为 key）"""
    try:
        from backend.services.scheduler_service import get_shared_scene_graph
        graph = get_shared_scene_graph()
    except Exception:
        return
    for old_key, s in list(graph.scenes.items()):
        if s.id == scene_id:
            if old_key != new_name:
                del graph.scenes[old_key]
                s.name = new_name
                graph.scenes[new_name] = s
            return


def _unsync_graph_scene(scene_id: str):
    """从共享 SceneGraph 单例移除场景（场景删除后）"""
    try:
        from backend.services.scheduler_service import get_shared_scene_graph
        graph = get_shared_scene_graph()
    except Exception:
        return
    for key, s in list(graph.scenes.items()):
        if s.id == scene_id:
            del graph.scenes[key]
            return


@router.post("/elements/{element_id}/match")
@_hold_ocr
def match_element(element_id: str):
    """元素执行匹配：加载其所属场景底图并对该元素执行 element_match

    注意：必须使用 recognizer.scene_graph 中已推导 gray/mask 的元素对象，
    不能直接用 _db 查询的元素（其 gray/mask 为空导致 AttributeError）。
    """
    element = _db.get_element_by_id(element_id)
    if element is None:
        raise HTTPException(status_code=404, detail="元素不存在")
    if element.type != ElementType.IMG:
        raise HTTPException(status_code=400, detail="仅 IMG 类型元素可执行匹配")
    scene_img = _load_scene_image(element.scene_id)
    recognizer = _get_recognizer()
    graph_element = _find_element_in_graph(recognizer, element_id)
    if graph_element is None:
        logger.warning("元素匹配失败（element_id=%s）: SceneGraph 中找不到该元素（可能无 BGRA 图像）", element_id)
        return {"ok": False, "matched": False, "error": "SceneGraph 中找不到该元素（可能无 BGRA 图像）"}
    try:
        matches = recognizer.element_match(scene_img, graph_element, bool_debug=False)
        return {
            "ok": True,
            "matched": len(matches) > 0,
            "count": len(matches),
            "positions": [[int(a), int(b), int(c), int(d)] for a, b, c, d in matches[:10]],
        }
    except Exception as e:
        logger.error("元素匹配失败（element_id=%s）: %s", element_id, e, exc_info=e)
        return {"ok": False, "matched": False, "error": str(e)}


@router.post("/elements/{element_id}/ocr")
@_hold_ocr
def ocr_element(element_id: str):
    """元素执行 OCR 识别：加载其所属场景底图，对该 OCR 元素的 ROI 区域执行 area_ocr"""
    element = _db.get_element_by_id(element_id)
    if element is None:
        raise HTTPException(status_code=404, detail="元素不存在")
    if element.type != ElementType.OCR_AREA:
        raise HTTPException(status_code=400, detail="仅 OCR 区域类型元素可执行识别")
    scene_img = _load_scene_image(element.scene_id)
    recognizer = _get_recognizer()
    # OCR 识别仅依赖 ROI/ocr_min_score 等标量字段（不需要 gray/mask），直接用数据库最新
    # 元素对象，避免共享 SceneGraph 单例缓存旧 ROI 导致"微调区域保存后识别结果不变"。
    try:
        results = recognizer.area_ocr(scene_img, element, bool_debug=False)
        return {
            "ok": True,
            "results": [
                {"text": text, "box": [int(v) for v in box]}
                for text, box, _score in results
            ],
        }
    except Exception as e:
        logger.error("OCR 识别失败（element_id=%s）: %s", element_id, e, exc_info=e)
        return {"ok": False, "error": str(e)}


# ===== 内部序列化工具 =====

def _scene_summary(s: Scene) -> dict:
    return {"id": s.id, "name": s.name}


def _scene_detail(s: Scene) -> dict:
    return {
        "id": s.id,
        "name": s.name,
        "elements": [_element_summary(e) for e in s.elements],
    }


def _element_summary(e: Element) -> dict:
    return {
        "id": e.id,
        "name": e.name,
        "scene_id": e.scene_id,
        "symbol": e.symbol,
        "element_type": int(e.type.value if hasattr(e.type, "value") else e.type),
        "match_type": int(e.match_type.value if hasattr(e.match_type, "value") else e.match_type),
        "threshold": e.threshold,
        "ratio_x": e.ratio_x,
        "ratio_y": e.ratio_y,
        "roi_x": e.roi_x,
        "roi_y": e.roi_y,
        "roi_width": e.roi_width,
        "roi_height": e.roi_height,
        "ocr_min_score": e.ocr_min_score,
        "coordinate_x": e.coordinate_x,
        "coordinate_y": e.coordinate_y,
    }


def _filter_element_fields(payload: dict, include_name: bool = True) -> dict:
    """从请求体中筛出 Element 的合法字段并做类型转换

    include_name=False 时忽略 name（创建场景元素时 name 已作为独立必填参数传入，
    避免与 add_element(scene_id, name, **fields) 的位置参数冲突）。
    """
    type_map: dict[str, Any] = {}
    if "symbol" in payload:
        type_map["symbol"] = bool(payload["symbol"])
    if "element_type" in payload:
        try:
            type_map["type"] = ElementType(int(payload["element_type"]))
        except (ValueError, TypeError):
            type_map["type"] = ElementType.IMG
    if "match_type" in payload:
        try:
            type_map["match_type"] = MatchType(int(payload["match_type"]))
        except (ValueError, TypeError):
            type_map["match_type"] = MatchType.TEMPLATE
    for field in ("threshold", "ratio_x", "ratio_y", "ocr_min_score"):
        if field in payload and payload[field] is not None:
            type_map[field] = float(payload[field])
    for field in ("roi_x", "roi_y", "roi_width", "roi_height", "coordinate_x", "coordinate_y"):
        if field in payload and payload[field] is not None:
            type_map[field] = int(payload[field])
    if include_name and "name" in payload:
        name = str(payload["name"]).strip()
        if name:
            type_map["name"] = name

    allowed = set(Element.__fields__) - {"id", "scene_id", "created_at", "updated_at"}
    return {k: v for k, v in type_map.items() if k in allowed}
