import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, File, HTTPException, Query, Response, UploadFile
from pydantic import BaseModel

from .decoder import (
    decode_cameras_batch_binary,
    decode_compressed_image,
    decode_lidars_binary,
    decode_odom_series,
    get_bag_index,
)

APP_ROOT = Path(__file__).resolve().parent.parent
DB3_ROOT = (APP_ROOT / "workspace" / ".db3").resolve()

router = APIRouter(prefix="/api/db3", tags=["db3_viewer"])


def _ensure_db3_root() -> Path:
    DB3_ROOT.mkdir(parents=True, exist_ok=True)
    return DB3_ROOT


def _is_under_db3_root(p: Path) -> bool:
    abs_p = os.path.abspath(str(p))
    abs_root = os.path.abspath(str(DB3_ROOT))
    try:
        return os.path.commonpath([abs_p, abs_root]) == abs_root
    except ValueError:
        return False


def _validate_db3_path(db3_path: str) -> str:
    _ensure_db3_root()
    raw = (db3_path or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="缺少 db3_path 参数")
    p = Path(raw)
    if not p.is_absolute():
        p = DB3_ROOT / raw
    if not _is_under_db3_root(p):
        raise HTTPException(status_code=403, detail="仅允许访问 workspace/.db3 目录内的文件或软链接")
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
async def upload_db3(file: UploadFile = File(...)):
    _ensure_db3_root()
    fname = _safe_filename(file.filename or "upload.db3")
    dst = DB3_ROOT / fname
    if dst.exists() or dst.is_symlink():
        ts = datetime.now().strftime("%H%M%S")
        dst = DB3_ROOT / f"{dst.stem}_{ts}.db3"
    try:
        with open(str(dst), "wb") as out:
            while True:
                chunk = await file.read(4 * 1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
    except Exception as e:
        try:
            if dst.exists():
                dst.unlink()
        except OSError:
            pass
        raise HTTPException(status_code=500, detail=f"上传 .db3 失败: {e}")
    return {"path": os.path.abspath(str(dst)), "name": dst.name}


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


@router.delete("/file")
def delete_db3_file(path: str = Query(...)):
    abs_p = _validate_db3_path(path)
    try:
        os.unlink(abs_p)
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"删除失败: {e}")
    return {"deleted": abs_p}


@router.get("/info")
def db3_info(db3_path: str = Query(...)):
    abs_p = _validate_db3_path(db3_path)
    try:
        idx = get_bag_index(abs_p)
    except Exception as e:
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
