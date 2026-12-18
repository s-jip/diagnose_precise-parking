import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, File, Form, HTTPException, Query, Response, UploadFile
from pydantic import BaseModel

from .decoder import (
    decode_cameras_batch_binary,
    decode_compressed_image,
    decode_lidars_binary,
    decode_odom_series,
    get_bag_index,
    export_lidar_frames_to_pcd,
)

APP_ROOT = Path(__file__).resolve().parent.parent
DB3_DIR_NAME = "-db3"
WORKSPACE_ROOT = (APP_ROOT / "workspace").resolve()
DB3_ROOT = (WORKSPACE_ROOT / DB3_DIR_NAME).resolve()

router = APIRouter(prefix="/api/db3", tags=["db3_viewer"])


def _ensure_db3_root() -> Path:
    DB3_ROOT.mkdir(parents=True, exist_ok=True)
    return DB3_ROOT


def _is_under_dir(p: Path, root: Path) -> bool:
    abs_p = os.path.abspath(str(p))
    abs_root = os.path.abspath(str(root))
    try:
        return os.path.commonpath([abs_p, abs_root]) == abs_root
    except ValueError:
        return False


def _is_valid_issue_dir(log_dir: str) -> Optional[Path]:
    raw = (log_dir or "").strip()
    if not raw or not os.path.isdir(raw):
        return None
    p = Path(raw).resolve()
    if not _is_under_dir(p, WORKSPACE_ROOT) or p == WORKSPACE_ROOT:
        return None
    tmp_root = (WORKSPACE_ROOT / "_tmp").resolve()
    if _is_under_dir(p, tmp_root):
        return None
    return p


def _resolve_target_db3_dir(log_dir: str) -> Path:
    issue_dir = _is_valid_issue_dir(log_dir)
    if issue_dir is not None:
        target = issue_dir / DB3_DIR_NAME
        target.mkdir(parents=True, exist_ok=True)
        return target
    return _ensure_db3_root()


def _validate_db3_path(db3_path: str) -> str:
    raw = (db3_path or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="缺少 db3_path 参数")
    p = Path(raw)
    if not p.is_absolute():
        p = DB3_ROOT / raw
    if not _is_under_dir(p, WORKSPACE_ROOT):
        raise HTTPException(status_code=403, detail="仅允许访问 workspace 目录内的 .db3 文件")
    if not os.path.isfile(str(p)) or not str(p).lower().endswith(".db3"):
        raise HTTPException(status_code=404, detail=f".db3 文件不存在: {p}")
    return os.path.abspath(str(p))


def _resolve_target_ns(abs_p: str, rel_ms: Optional[float], ts_ns: Optional[int]) -> int:
    if rel_ms is not None:
        idx = get_bag_index(abs_p)
        return idx["start_ns"] + int(round(float(rel_ms) * 1_000_000.0))
    if ts_ns is not None:
        return int(ts_ns)
    raise HTTPException(status_code=400, detail="缺少 rel_ms 或 ts_ns 参数")


def _safe_filename(name: str) -> str:
    base = os.path.basename(name or "bag.db3").strip()
    base = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", base)
    if not base.lower().endswith(".db3"):
        base += ".db3"
    return base


class LinkLocalRequest(BaseModel):
    source_path: str


@router.get("/for_dir")
def list_db3_for_dir(log_dir: str = Query("")):
    """查询指定日志单号目录下的 .db3 子目录文件（仅扫描 workspace/<项目>/<车号>/<日期>/<单号>/.db3）。"""
    issue_dir = _is_valid_issue_dir(log_dir)
    if issue_dir is None:
        return {"db3_dir": "", "files": []}

    db3_dir = issue_dir / DB3_DIR_NAME
    if not db3_dir.is_dir():
        legacy_dir = issue_dir / ".db3"
        if legacy_dir.is_dir():
            db3_dir = legacy_dir
        else:
            return {"db3_dir": str(db3_dir), "files": []}

    items: List[Dict[str, Any]] = []
    for fn in sorted(os.listdir(str(db3_dir))):
        if not fn.lower().endswith(".db3"):
            continue
        full = os.path.join(str(db3_dir), fn)
        if not os.path.isfile(full):
            continue
        try:
            st = os.stat(full)
            size_mb = round(st.st_size / (1024 * 1024), 1)
            mtime_ts = st.st_mtime
        except OSError:
            size_mb = 0.0
            mtime_ts = 0.0
        low = fn.lower()
        priority = 0 if "merge_sensor" in low else (1 if "sensor" in low else 2)
        items.append({
            "name": fn,
            "path": os.path.abspath(full),
            "size_mb": size_mb,
            "_priority": priority,
            "_mtime": mtime_ts,
        })

    items.sort(key=lambda x: (x["_priority"], -x["_mtime"], x["name"]))
    for it in items:
        it.pop("_priority", None)
        it.pop("_mtime", None)
    return {"db3_dir": str(db3_dir), "files": items}


@router.get("/files")
def list_db3_files():
    _ensure_db3_root()
    items: List[Dict[str, Any]] = []
    for root, _, files in os.walk(str(DB3_ROOT), followlinks=False):
        for fn in files:
            if not fn.lower().endswith(".db3"):
                continue
            full = os.path.join(root, fn)
            is_link = os.path.islink(full)
            if not os.path.isfile(full):
                continue
            try:
                st = os.stat(full)
                size_mb = round(st.st_size / (1024 * 1024), 1)
                mtime_ts = st.st_mtime
                mtime_str = datetime.fromtimestamp(mtime_ts).strftime("%Y-%m-%d %H:%M")
            except OSError:
                size_mb = 0.0
                mtime_ts = 0.0
                mtime_str = ""
            rel = os.path.relpath(full, str(DB3_ROOT))
            items.append({
                "name": rel,
                "path": os.path.abspath(full),
                "size_mb": size_mb,
                "mtime": mtime_str,
                "is_symlink": is_link,
                "target": os.path.realpath(full) if is_link else "",
                "_mtime": mtime_ts,
            })
    items.sort(key=lambda x: -x["_mtime"])
    for it in items:
        it.pop("_mtime", None)
    return {"db3_root": str(DB3_ROOT), "files": items}


@router.post("/upload")
async def upload_db3(file: UploadFile = File(...), log_dir: str = Form("")):
    """流式上传 .db3 到当前日志单号目录/.db3（未加载单号时回退 workspace/.db3）。"""
    target_dir = _resolve_target_db3_dir(log_dir)
    fname = _safe_filename(file.filename or "upload.db3")
    dst = target_dir / fname
    tmp_part = target_dir / f".{fname}.{os.getpid()}.part"
    try:
        with open(str(tmp_part), "wb") as out:
            while True:
                chunk = await file.read(4 * 1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
        os.replace(str(tmp_part), str(dst))
    except Exception as e:
        try:
            if tmp_part.exists():
                tmp_part.unlink()
        except OSError:
            pass
        raise HTTPException(status_code=500, detail=f"上传 .db3 失败: {e}")
    return {
        "path": os.path.abspath(str(dst)),
        "name": dst.name,
        "rel_path": os.path.relpath(str(dst), str(WORKSPACE_ROOT)),
    }


@router.post("/link_local")
def link_local_db3(req: LinkLocalRequest):
    _ensure_db3_root()
    src = os.path.abspath(os.path.expanduser((req.source_path or "").strip()))
    if not src or not os.path.exists(src):
        raise HTTPException(status_code=404, detail=f"本地路径不存在: {src}")

    targets: List[str] = []
    if os.path.isfile(src):
        if not src.lower().endswith(".db3"):
            raise HTTPException(status_code=400, detail="指定文件不是 .db3 格式")
        targets.append(src)
    elif os.path.isdir(src):
        for fn in sorted(os.listdir(src)):
            fp = os.path.join(src, fn)
            if fn.lower().endswith(".db3") and os.path.isfile(fp):
                targets.append(fp)
    if not targets:
        raise HTTPException(status_code=404, detail=f"目录中未找到 .db3 文件: {src}")

    linked: List[Dict[str, str]] = []
    for fp in targets:
        fname = _safe_filename(os.path.basename(fp))
        dst = DB3_ROOT / fname
        if dst.is_symlink() and os.path.realpath(str(dst)) == os.path.realpath(fp):
            linked.append({"name": dst.name, "path": os.path.abspath(str(dst))})
            continue
        if dst.exists() or dst.is_symlink():
            ts = datetime.now().strftime("%H%M%S")
            dst = DB3_ROOT / f"{dst.stem}_{ts}.db3"
        os.symlink(fp, str(dst))
        linked.append({"name": dst.name, "path": os.path.abspath(str(dst))})

    return {"linked": linked, "count": len(linked)}


@router.get("/info")
def db3_info(db3_path: str = Query(...)):
    abs_p = _validate_db3_path(db3_path)
    try:
        idx = get_bag_index(abs_p)
    except Exception as e:
        err_low = str(e).lower()
        if any(k in err_low for k in ("malformed", "not a database", "corrupt", "disk image")):
            raise HTTPException(
                status_code=400,
                detail=f".db3 文件已损坏或未下载完整（{e}），请删除该残缺文件后重新下载或上传完整包。",
            )
        raise HTTPException(status_code=500, detail=f"读取 .db3 索引失败: {e}")
    return {
        "db3_path": idx["db3_path"],
        "start_ns": idx["start_ns"],
        "end_ns": idx["end_ns"],
        "start_epoch_ms": idx["start_epoch_ms"],
        "duration_s": idx["duration_s"],
        "duration_ms": idx["duration_ms"],
        "lidar_range_ms": idx["lidar_range_ms"],
        "image_range_ms": idx["image_range_ms"],
        "total_messages": idx["total_messages"],
        "images": idx["images"],
        "lidars": idx["lidars"],
        "odoms": idx["odoms"],
        "others_count": idx["others_count"],
        "zstd_available": idx["zstd_available"],
    }


@router.get("/image")
def db3_image(
    db3_path: str = Query(...),
    topic: str = Query(...),
    rel_ms: Optional[float] = Query(None),
    ts_ns: Optional[int] = Query(None),
):
    abs_p = _validate_db3_path(db3_path)
    target_ns = _resolve_target_ns(abs_p, rel_ms, ts_ns)
    try:
        img_bytes, mime, actual_ts, frame_idx = decode_compressed_image(abs_p, topic, target_ns)
    except Exception as e:
        raise HTTPException(status_code=404, detail=str(e))
    return Response(
        content=img_bytes,
        media_type=mime,
        headers={
            "X-Frame-Ts": str(actual_ts),
            "X-Frame-Idx": str(frame_idx),
            "Cache-Control": "no-store",
        },
    )


@router.get("/cameras_batch")
def db3_cameras_batch(
    db3_path: str = Query(...),
    topics: str = Query(...),
    rel_ms: Optional[float] = Query(None),
    ts_ns: Optional[int] = Query(None),
    prev_sig: str = Query(""),
):
    abs_p = _validate_db3_path(db3_path)
    target_ns = _resolve_target_ns(abs_p, rel_ms, ts_ns)
    topic_list = [t.strip() for t in topics.split(",") if t.strip()]
    if not topic_list:
        return Response(content=b"\x00\x00\x00\x00", media_type="application/octet-stream")
    try:
        payload, sig = decode_cameras_batch_binary(abs_p, topic_list, target_ns, prev_sig=prev_sig)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    if payload is None:
        return Response(status_code=204, headers={"X-Frame-Sig": sig, "Cache-Control": "no-store"})
    return Response(
        content=payload,
        media_type="application/octet-stream",
        headers={"X-Frame-Sig": sig, "Cache-Control": "no-store"},
    )


@router.get("/lidars")
def db3_lidars(
    db3_path: str = Query(...),
    topics: str = Query(...),
    rel_ms: Optional[float] = Query(None),
    ts_ns: Optional[int] = Query(None),
    max_points: int = Query(12000),
    prev_sig: str = Query(""),
    max_gap_ms: int = Query(1500),
):
    abs_p = _validate_db3_path(db3_path)
    target_ns = _resolve_target_ns(abs_p, rel_ms, ts_ns)
    topic_list = [t.strip() for t in topics.split(",") if t.strip()]
    if not topic_list:
        return Response(content=b"\x00\x00\x00\x00", media_type="application/octet-stream")
    try:
        payload, sig = decode_lidars_binary(
            abs_p,
            topic_list,
            target_ns,
            max_points_per_cloud=max_points,
            prev_sig=prev_sig,
            max_gap_ms=max_gap_ms,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    if payload is None:
        return Response(status_code=204, headers={"X-Frame-Sig": sig, "Cache-Control": "no-store"})
    return Response(
        content=payload,
        media_type="application/octet-stream",
        headers={"X-Frame-Sig": sig, "Cache-Control": "no-store"},
    )


@router.get("/odom")
def db3_odom(
    db3_path: str = Query(...),
    topic: str = Query(...),
    step_ms: int = Query(200),
):
    abs_p = _validate_db3_path(db3_path)
    try:
        series = decode_odom_series(abs_p, topic, step_ms=step_ms)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"topic": topic, "count": len(series), "series": series}


@router.post("/export_pcds")
def db3_export_pcds(
    db3_path: str = Query(...),
    topics: str = Query(...),
    names: str = Query(""),
):
    """将当前选中的雷达话题每一帧导出为 .pcd，直接存放在 .db3 所在的 -db3 文件夹中。"""
    import json

    abs_p = _validate_db3_path(db3_path)
    topic_list = [t.strip() for t in topics.split(",") if t.strip()]
    if not topic_list:
        raise HTTPException(status_code=400, detail="请至少先选中 1 路雷达再保存 PCD")

    display_names: Dict[str, str] = {}
    if names.strip():
        try:
            loaded = json.loads(names)
            if isinstance(loaded, dict):
                display_names = {str(k): str(v) for k, v in loaded.items()}
        except Exception:
            display_names = {}

    out_dir = os.path.dirname(abs_p)
    try:
        result = export_lidar_frames_to_pcd(
            abs_p,
            topic_list,
            out_dir,
            display_names=display_names,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"导出雷达 PCD 失败: {e}")
    return result