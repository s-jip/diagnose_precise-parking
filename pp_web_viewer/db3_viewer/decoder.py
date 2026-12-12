import bisect
import math
import os
import sqlite3
import struct
import threading
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

try:
    import zstandard as zstd
except ImportError:
    zstd = None

_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
_PT_DTYPE = np.dtype([
    ("x", "<f4"),
    ("y", "<f4"),
    ("z", "<f4"),
    ("intensity", "u1"),
    ("ring", "u1"),
    ("t2us", "<u2"),
])

_INDEX_CACHE: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
_MAX_CACHE_BAGS = 4

_LIDAR_FRAME_CACHE: "OrderedDict[Tuple[str, Tuple[float, int], int, int], Tuple[int, bytes, int]]" = OrderedDict()
_MAX_LIDAR_CACHE = 160

_IMAGE_FRAME_CACHE: "OrderedDict[Tuple[str, Tuple[float, int], int], Tuple[bytes, int]]" = OrderedDict()
_MAX_IMAGE_CACHE = 320

_CACHE_LOCK = threading.Lock()
_THREAD_LOCAL = threading.local()


def _get_ro_conn(db3_path: str, sig: Tuple[float, int]) -> sqlite3.Connection:
    conns: Dict[str, Tuple[Tuple[float, int], sqlite3.Connection]] = getattr(_THREAD_LOCAL, "conns", None)
    if conns is None:
        conns = {}
        _THREAD_LOCAL.conns = conns

    hit = conns.get(db3_path)
    if hit and hit[0] == sig:
        return hit[1]
    if hit:
        try:
            hit[1].close()
        except Exception:
            pass

    con = sqlite3.connect(f"file:{db3_path}?mode=ro&immutable=1", uri=True, check_same_thread=False)
    conns[db3_path] = (sig, con)
    if len(conns) > 6:
        old_k = next(iter(conns))
        if old_k != db3_path:
            try:
                conns.pop(old_k)[1].close()
            except Exception:
                pass
    return con


def _maybe_decompress(raw: bytes) -> bytes:
    if not raw or len(raw) < 4 or raw[:4] != _ZSTD_MAGIC:
        return raw
    if zstd is None:
        raise RuntimeError("当前 Python 环境缺少 zstandard 库，请执行: pip install zstandard")
    dctx = getattr(_THREAD_LOCAL, "zstd_dctx", None)
    if dctx is None:
        dctx = zstd.ZstdDecompressor()
        _THREAD_LOCAL.zstd_dctx = dctx
    try:
        return dctx.decompress(raw)
    except Exception:
        with dctx.stream_reader(raw) as reader:
            return reader.read()


def _classify_topic(name: str, mtype: str) -> str:
    low_t = (mtype or "").lower()
    if "compressedimage" in low_t:
        return "image"
    if "pointcloudxyzirt" in low_t:
        return "lidar"
    if "nav_msgs" in low_t and "odometry" in low_t:
        return "odom"
    return "other"


def _pb_read_varint(buf: bytes, i: int) -> Tuple[Optional[int], int]:
    v, shift, n = 0, 0, len(buf)
    while i < n:
        b = buf[i]
        i += 1
        v |= (b & 0x7F) << shift
        if not (b & 0x80):
            return v, i
        shift += 7
        if shift > 70:
            return None, i
    return None, i


def _pb_parse_flat(buf: bytes) -> Optional[Dict[int, Any]]:
    """轻量解析单层 Protobuf 字段，返回 {field_no: value}（重复字段保留最后一次，wire_type=2 保留原始 bytes）。"""
    i, n = 0, len(buf)
    fields: Dict[int, Any] = {}
    while i < n:
        tag, i = _pb_read_varint(buf, i)
        if tag is None:
            return None
        fn, wt = tag >> 3, tag & 7
        if fn <= 0 or fn > 500:
            return None
        if wt == 0:
            v, i = _pb_read_varint(buf, i)
            if v is None:
                return None
            fields[fn] = v
        elif wt == 1:
            if i + 8 > n:
                return None
            fields[fn] = struct.unpack_from("<d", buf, i)[0]
            i += 8
        elif wt == 5:
            if i + 4 > n:
                return None
            fields[fn] = struct.unpack_from("<f", buf, i)[0]
            i += 4
        elif wt == 2:
            ln, i = _pb_read_varint(buf, i)
            if ln is None or i + ln > n:
                return None
            fields[fn] = buf[i : i + ln]
            i += ln
        else:
            return None
    return fields


def _extract_vehicle_config(con: sqlite3.Connection) -> Optional[Dict[str, Any]]:
    """从 /vehicle_config/mechanical_info 提取实车尺寸、原点位置及牵引车/挂车分段轮廓。"""
    row = con.execute(
        """
        SELECT m.data FROM messages m
        JOIN topics t ON m.topic_id = t.id
        WHERE t.name = '/vehicle_config/mechanical_info'
        LIMIT 1
        """
    ).fetchone()
    if not row:
        return None

    dec = _maybe_decompress(bytes(row[0]))
    if len(dec) < 16:
        return None

    endian = "<" if dec[1] in (1, 3) else ">"
    top: Optional[Dict[int, Any]] = None
    best_len = 0
    for off in range(4, min(len(dec) - 4, 160), 4):
        ln = struct.unpack_from(endian + "I", dec, off)[0]
        if 16 <= ln <= len(dec) - off - 4 and ln > best_len:
            parsed = _pb_parse_flat(dec[off + 4 : off + 4 + ln])
            if parsed and (4 in parsed or 49 in parsed):
                top = parsed
                best_len = ln
    if not top:
        return None

    def _f(d: Dict[int, Any], k: int, default: float = 0.0) -> float:
        v = d.get(k)
        return float(v) if isinstance(v, (int, float)) and math.isfinite(float(v)) else default

    def _s(d: Dict[int, Any], k: int) -> str:
        v = d.get(k)
        return v.decode("utf-8", "ignore").strip("\x00") if isinstance(v, (bytes, bytearray)) else ""

    sub = _pb_parse_flat(top[49]) if isinstance(top.get(49), (bytes, bytearray)) else {}
    sub = sub or {}

    origin_frame = _s(top, 3)
    vehicle_id = int(top.get(2, 0)) if isinstance(top.get(2), int) else 0
    total_length = _f(top, 4)
    width = _f(top, 5)
    height = _f(sub, 13) or _f(top, 6) or 3.5

    front_x = _f(sub, 2)
    rear_x = _f(sub, 3)
    half_width = _f(sub, 4) or (width * 0.5 if width > 0 else 0.0)

    # 兼容未携带 f49 子结构的旧车型配置
    if front_x <= 0 and total_length > 0:
        front_overhang = _f(top, 7)
        wheelbase = _f(top, 8)
        if "rear_axle" in origin_frame.lower() and wheelbase > 0:
            front_x = wheelbase + front_overhang
            rear_x = front_x - total_length
        else:
            front_x = total_length * 0.5
            rear_x = -total_length * 0.5

    if front_x <= rear_x or half_width <= 0.2:
        return None

    tractor_front_x = _f(sub, 5) or front_x
    tractor_rear_x = _f(sub, 6)
    tractor_hw = (_f(sub, 11) * 0.5) if _f(sub, 11) > 0 else half_width
    tractor_h = _f(sub, 13) or height

    cfg: Dict[str, Any] = {
        "vehicle_id": vehicle_id,
        "origin_frame": origin_frame,
        "length": round(front_x - rear_x, 3),
        "width": round(half_width * 2.0, 3),
        "height": round(height, 3),
        "front_x": round(front_x, 3),
        "rear_x": round(rear_x, 3),
        "half_width": round(half_width, 3),
    }

    # 存在独立挂车段（如 EV75 集疏运牵引车 + 半挂车）
    if tractor_rear_x < tractor_front_x - 1.0 and rear_x < tractor_rear_x - 1.0:
        trailer_len = _f(top, 23)
        trailer_w = _f(top, 24)
        trailer_front_x = (rear_x + trailer_len) if trailer_len > 1.0 else (tractor_rear_x + 0.5)
        trailer_front_x = min(trailer_front_x, tractor_front_x - 1.5)
        cfg["tractor"] = {
            "front_x": round(tractor_front_x, 3),
            "rear_x": round(tractor_rear_x, 3),
            "half_width": round(tractor_hw, 3),
            "height": round(tractor_h, 3),
        }
        cfg["trailer"] = {
            "front_x": round(trailer_front_x, 3),
            "rear_x": round(rear_x, 3),
            "half_width": round((trailer_w * 0.5) if trailer_w > 0.5 else half_width, 3),
            "height": 1.55,
        }

    return cfg


def get_bag_index(db3_path: str) -> Dict[str, Any]:
    """只读索引 .db3 的全部话题、各话题起止时间与时间戳数组。"""
    abs_p = os.path.abspath(db3_path)
    st = os.stat(abs_p)
    sig = (st.st_mtime, st.st_size)

    with _CACHE_LOCK:
        cached = _INDEX_CACHE.get(abs_p)
        if cached and cached["sig"] == sig:
            _INDEX_CACHE.move_to_end(abs_p)
            return cached

    con = _get_ro_conn(abs_p, sig)
    topic_rows = con.execute("SELECT id, name, type FROM topics ORDER BY name").fetchall()
    id_to_name: Dict[int, str] = {}
    topics_meta: Dict[int, Dict[str, Any]] = {}
    topic_ts: Dict[str, List[int]] = {}
    topic_ids: Dict[str, List[int]] = {}

    for tid, name, mtype in topic_rows:
        cat = _classify_topic(name, mtype)
        id_to_name[tid] = name
        topics_meta[tid] = {
            "id": tid,
            "name": name,
            "type": mtype,
            "category": cat,
            "count": 0,
            "start_ns": 0,
            "end_ns": 0,
        }
        if cat in ("image", "lidar", "odom"):
            topic_ts[name] = []
            topic_ids[name] = []

    min_ts = None
    max_ts = None
    total_msgs = 0
    for tid, cnt, t0, t1 in con.execute(
        "SELECT topic_id, COUNT(*), MIN(timestamp), MAX(timestamp) FROM messages GROUP BY topic_id"
    ).fetchall():
        if tid in topics_meta:
            topics_meta[tid]["count"] = int(cnt)
            topics_meta[tid]["start_ns"] = int(t0 or 0)
            topics_meta[tid]["end_ns"] = int(t1 or 0)
        total_msgs += int(cnt)
        if t0 is not None:
            min_ts = t0 if (min_ts is None or t0 < min_ts) else min_ts
        if t1 is not None:
            max_ts = t1 if (max_ts is None or t1 > max_ts) else max_ts

    start_ns = int(min_ts or 0)
    end_ns = int(max_ts or 0)
    for meta in topics_meta.values():
        if meta["count"] > 0 and meta["start_ns"] > 0:
            meta["start_rel_ms"] = round((meta["start_ns"] - start_ns) / 1e6, 1)
            meta["end_rel_ms"] = round((meta["end_ns"] - start_ns) / 1e6, 1)
        else:
            meta["start_rel_ms"] = 0.0
            meta["end_rel_ms"] = 0.0

    playable_tids = [tid for tid, meta in topics_meta.items() if meta["category"] in ("image", "lidar", "odom")]
    if playable_tids:
        placeholders = ",".join("?" for _ in playable_tids)
        cur = con.execute(
            f"SELECT topic_id, timestamp, id FROM messages WHERE topic_id IN ({placeholders}) ORDER BY timestamp ASC",
            playable_tids,
        )
        for tid, ts_ns, mid in cur:
            tname = id_to_name[tid]
            topic_ts[tname].append(int(ts_ns))
            topic_ids[tname].append(int(mid))

    duration_s = max(0.0, (end_ns - start_ns) / 1e9)

    def _odom_sort_key(item: Dict[str, Any]) -> Tuple[int, str]:
        n = item["name"].lower()
        if "integratedloc_pose" in n and "backup" not in n:
            return (0, n)
        if "integratedloc_pose" in n:
            return (1, n)
        if "frontend_results" in n:
            return (2, n)
        return (3, n)

    images = sorted([m for m in topics_meta.values() if m["category"] == "image" and m["count"] > 0], key=lambda x: x["name"])
    lidars = sorted([m for m in topics_meta.values() if m["category"] == "lidar" and m["count"] > 0], key=lambda x: x["name"])
    odoms = sorted([m for m in topics_meta.values() if m["category"] == "odom" and m["count"] > 0], key=_odom_sort_key)
    others = [m for m in topics_meta.values() if m["category"] == "other" and m["count"] > 0]

    lidar_range_ms: Optional[List[float]] = None
    if lidars:
        l_min = min(m["start_rel_ms"] for m in lidars)
        l_max = max(m["end_rel_ms"] for m in lidars)
        lidar_range_ms = [round(l_min, 1), round(l_max, 1)]

    image_range_ms: Optional[List[float]] = None
    if images:
        i_min = min(m["start_rel_ms"] for m in images)
        i_max = max(m["end_rel_ms"] for m in images)
        image_range_ms = [round(i_min, 1), round(i_max, 1)]

    vehicle_config = None
    try:
        _vc_con = sqlite3.connect(f"file:{abs_p}?mode=ro&immutable=1", uri=True)
        try:
            vehicle_config = _extract_vehicle_config(_vc_con)
        finally:
            _vc_con.close()
    except Exception:
        vehicle_config = None

    info = {
        "sig": sig,
        "db3_path": abs_p,
        "start_ns": start_ns,
        "end_ns": end_ns,
        "start_epoch_ms": start_ns // 1_000_000,
        "duration_s": round(duration_s, 3),
        "duration_ms": int(round((end_ns - start_ns) / 1e6)),
        "lidar_range_ms": lidar_range_ms,
        "image_range_ms": image_range_ms,
        "total_messages": total_msgs,
        "images": images,
        "lidars": lidars,
        "odoms": odoms,
        "others_count": len(others),
        "topic_ts": topic_ts,
        "topic_ids": topic_ids,
        "zstd_available": zstd is not None,
        "vehicle_config": vehicle_config,
    }

    with _CACHE_LOCK:
        _INDEX_CACHE[abs_p] = info
        if len(_INDEX_CACHE) > _MAX_CACHE_BAGS:
            _INDEX_CACHE.popitem(last=False)
    return info


def _find_nearest_msg(idx_info: Dict[str, Any], topic: str, target_ns: int) -> Optional[Tuple[int, int, int, int]]:
    ts_list = idx_info["topic_ts"].get(topic)
    id_list = idx_info["topic_ids"].get(topic)
    if not ts_list:
        return None
    n = len(ts_list)
    pos = bisect.bisect_left(ts_list, target_ns)
    if pos == 0:
        best = 0
    elif pos >= n:
        best = n - 1
    else:
        best = pos - 1 if (target_ns - ts_list[pos - 1]) <= (ts_list[pos] - target_ns) else pos
    return id_list[best], ts_list[best], best, n


def _decode_compressed_image_blob(raw: bytes) -> Tuple[bytes, int]:
    dec = _maybe_decompress(raw)
    if len(dec) < 24:
        raise ValueError("CompressedImage 数据长度异常")

    endian = "<" if dec[1] == 1 else ">"
    p = 8
    try:
        frame_len = struct.unpack_from(endian + "I", dec, 4 + p)[0]
        p = (p + 4 + frame_len + 3) & ~3

        fmt_len = struct.unpack_from(endian + "I", dec, 4 + p)[0]
        fmt_bytes = dec[4 + p + 4 : 4 + p + 4 + fmt_len]
        fmt_str = fmt_bytes.rstrip(b"\x00").decode("ascii", errors="ignore").lower()
        p = (p + 4 + fmt_len + 3) & ~3

        data_len = struct.unpack_from(endian + "I", dec, 4 + p)[0]
        start = 4 + p + 4
        img_bytes = dec[start : start + data_len]
        if len(img_bytes) >= 4:
            mime_code = 1 if ("png" in fmt_str or img_bytes[:4] == b"\x89PNG") else 0
            return img_bytes, mime_code
    except Exception:
        pass

    soi = dec.find(b"\xff\xd8\xff")
    if soi != -1:
        return dec[soi:], 0
    raise ValueError("无法从 CompressedImage 中解析图像字节")


def decode_compressed_image(db3_path: str, topic: str, target_ns: int) -> Tuple[bytes, str, int, int]:
    idx_info = get_bag_index(db3_path)
    hit = _find_nearest_msg(idx_info, topic, target_ns)
    if hit is None:
        raise KeyError(f"话题不存在或无帧数据: {topic}")
    msg_id, actual_ts, frame_idx, _ = hit
    cache_key = (idx_info["db3_path"], idx_info["sig"], msg_id)

    with _CACHE_LOCK:
        cached = _IMAGE_FRAME_CACHE.get(cache_key)
        if cached is not None:
            _IMAGE_FRAME_CACHE.move_to_end(cache_key)
            img_bytes, mime_code = cached
            return img_bytes, ("image/png" if mime_code == 1 else "image/jpeg"), actual_ts, frame_idx

    con = _get_ro_conn(idx_info["db3_path"], idx_info["sig"])
    row = con.execute("SELECT data FROM messages WHERE id = ?", (msg_id,)).fetchone()
    if not row:
        raise KeyError(f"未找到消息 id={msg_id}")

    img_bytes, mime_code = _decode_compressed_image_blob(bytes(row[0]))
    with _CACHE_LOCK:
        _IMAGE_FRAME_CACHE[cache_key] = (img_bytes, mime_code)
        if len(_IMAGE_FRAME_CACHE) > _MAX_IMAGE_CACHE:
            _IMAGE_FRAME_CACHE.popitem(last=False)

    return img_bytes, ("image/png" if mime_code == 1 else "image/jpeg"), actual_ts, frame_idx


def decode_cameras_batch_binary(
    db3_path: str,
    topics: List[str],
    target_ns: int,
    prev_sig: str = "",
) -> Tuple[Optional[bytes], str]:
    idx_info = get_bag_index(db3_path)
    abs_p = idx_info["db3_path"]
    sig_file = idx_info["sig"]

    picks: List[Tuple[str, int, int, int, int]] = []
    for t in topics:
        hit = _find_nearest_msg(idx_info, t, target_ns)
        if hit is not None:
            picks.append((t, hit[0], hit[1], hit[2], hit[3]))

    frame_sig = ",".join(f"{t}:{mid}" for t, mid, _, _, _ in picks)
    if prev_sig and frame_sig == prev_sig:
        return None, frame_sig
    if not picks:
        return struct.pack("<I", 0), frame_sig

    decoded_map: Dict[int, Tuple[bytes, int]] = {}
    miss_mids: List[int] = []
    with _CACHE_LOCK:
        for _, mid, _, _, _ in picks:
            ck = (abs_p, sig_file, mid)
            val = _IMAGE_FRAME_CACHE.get(ck)
            if val is not None:
                _IMAGE_FRAME_CACHE.move_to_end(ck)
                decoded_map[mid] = val
            else:
                miss_mids.append(mid)

    if miss_mids:
        con = _get_ro_conn(abs_p, sig_file)
        ph = ",".join("?" for _ in miss_mids)
        rows = con.execute(f"SELECT id, data FROM messages WHERE id IN ({ph})", miss_mids).fetchall()
        for mid, blob in rows:
            try:
                res = _decode_compressed_image_blob(bytes(blob))
                decoded_map[int(mid)] = res
                with _CACHE_LOCK:
                    _IMAGE_FRAME_CACHE[(abs_p, sig_file, int(mid))] = res
                    if len(_IMAGE_FRAME_CACHE) > _MAX_IMAGE_CACHE:
                        _IMAGE_FRAME_CACHE.popitem(last=False)
            except Exception:
                continue

    chunks: List[bytes] = []
    valid_cnt = 0
    for tname, mid, actual_ts, fidx, ftotal in picks:
        item = decoded_map.get(mid)
        if not item:
            continue
        img_bytes, mime_code = item
        name_b = tname.encode("utf-8")
        name_pad = (-len(name_b)) & 3
        img_pad = (-len(img_bytes)) & 3

        chunks.append(struct.pack("<I", len(name_b)))
        chunks.append(name_b)
        if name_pad:
            chunks.append(b"\x00" * name_pad)
        chunks.append(struct.pack("<IIIdI", mime_code, fidx, ftotal, actual_ts / 1e9, len(img_bytes)))
        chunks.append(img_bytes)
        if img_pad:
            chunks.append(b"\x00" * img_pad)
        valid_cnt += 1

    return struct.pack("<I", valid_cnt) + b"".join(chunks), frame_sig


def _decode_single_lidar_blob(raw: bytes, max_pts: int) -> Optional[Tuple[int, bytes, int]]:
    dec = _maybe_decompress(raw)
    if len(dec) < 68:
        return None
    height, width, point_step = struct.unpack_from("<III", dec, 28)
    frame_type = int(dec[42])
    step = point_step if point_step >= 16 else 16
    cap = (len(dec) - 68) // step
    n_decl = int(height) * int(width)
    count = min(n_decl, cap) if n_decl > 0 else cap
    if count <= 0:
        return None

    arr = np.frombuffer(dec, dtype=_PT_DTYPE, count=count, offset=68)
    x = arr["x"]
    y = arr["y"]
    z = arr["z"]
    mask = (
        np.isfinite(x) & np.isfinite(y) & np.isfinite(z)
        & ((x != 0.0) | (y != 0.0) | (z != 0.0))
        & (np.abs(x) < 120.0) & (np.abs(y) < 120.0) & (z > -6.0) & (z < 35.0)
    )
    valid = arr[mask]
    nv = len(valid)
    if nv == 0:
        return None
    if nv > max_pts:
        idx = np.linspace(0, nv - 1, max_pts, dtype=np.int32)
        valid = valid[idx]
        nv = len(valid)

    out = np.empty((nv, 4), dtype="<f4")
    out[:, 0] = valid["x"]
    out[:, 1] = valid["y"]
    out[:, 2] = valid["z"]
    out[:, 3] = valid["intensity"].astype(np.float32)
    return nv, out.tobytes(), frame_type


def decode_lidars_binary(
    db3_path: str,
    topics: List[str],
    target_ns: int,
    max_points_per_cloud: int = 12000,
    prev_sig: str = "",
    max_gap_ms: int = 1500,
) -> Tuple[Optional[bytes], str]:
    """
    批量解码多个 uto/idl/PointCloudXYZIRT* 话题。
    当 target_ns 与最近雷达帧时间差超过 max_gap_ms 时返回空包（避免在无点云时段用远端帧假冻结）。
    """
    idx_info = get_bag_index(db3_path)
    abs_p = idx_info["db3_path"]
    sig_file = idx_info["sig"]
    max_pts = max(1000, min(int(max_points_per_cloud), 60000))
    max_gap_ns = int(max_gap_ms) * 1_000_000 if max_gap_ms and max_gap_ms > 0 else 0

    picks: List[Tuple[str, int, int, int, int]] = []
    for t in topics:
        hit = _find_nearest_msg(idx_info, t, target_ns)
        if hit is not None:
            if max_gap_ns > 0 and abs(hit[1] - target_ns) > max_gap_ns:
                continue
            picks.append((t, hit[0], hit[1], hit[2], hit[3]))

    if not picks:
        frame_sig = "EMPTY"
        if prev_sig == frame_sig:
            return None, frame_sig
        return struct.pack("<I", 0), frame_sig

    frame_sig = ",".join(f"{t}:{mid}" for t, mid, _, _, _ in picks) + f"|{max_pts}"
    if prev_sig and frame_sig == prev_sig:
        return None, frame_sig

    decoded_map: Dict[int, Tuple[int, bytes, int]] = {}
    miss_mids: List[int] = []
    with _CACHE_LOCK:
        for _, mid, _, _, _ in picks:
            ck = (abs_p, sig_file, mid, max_pts)
            val = _LIDAR_FRAME_CACHE.get(ck)
            if val is not None:
                _LIDAR_FRAME_CACHE.move_to_end(ck)
                decoded_map[mid] = val
            else:
                miss_mids.append(mid)

    if miss_mids:
        con = _get_ro_conn(abs_p, sig_file)
        ph = ",".join("?" for _ in miss_mids)
        rows = con.execute(f"SELECT id, data FROM messages WHERE id IN ({ph})", miss_mids).fetchall()
        for mid, blob in rows:
            try:
                res = _decode_single_lidar_blob(bytes(blob), max_pts)
                if res is not None:
                    decoded_map[int(mid)] = res
                    with _CACHE_LOCK:
                        _LIDAR_FRAME_CACHE[(abs_p, sig_file, int(mid), max_pts)] = res
                        if len(_LIDAR_FRAME_CACHE) > _MAX_LIDAR_CACHE:
                            _LIDAR_FRAME_CACHE.popitem(last=False)
            except Exception:
                continue

    chunks: List[bytes] = []
    valid_clouds = 0
    for tname, mid, actual_ts, fidx, ftotal in picks:
        item = decoded_map.get(mid)
        if not item:
            continue
        nv, pts_bytes, frame_type = item
        name_b = tname.encode("utf-8")
        pad = (-len(name_b)) & 3
        chunks.append(struct.pack("<I", len(name_b)))
        chunks.append(name_b)
        if pad:
            chunks.append(b"\x00" * pad)
        chunks.append(struct.pack("<IIIId", nv, frame_type, fidx, ftotal, actual_ts / 1e9))
        chunks.append(pts_bytes)
        valid_clouds += 1

    return struct.pack("<I", valid_clouds) + b"".join(chunks), frame_sig


def decode_odom_series(db3_path: str, topic: str, step_ms: int = 200) -> List[Dict[str, Any]]:
    idx_info = get_bag_index(db3_path)
    start_ns = idx_info["start_ns"]
    ts_list = idx_info["topic_ts"].get(topic)
    id_list = idx_info["topic_ids"].get(topic)
    if not ts_list:
        return []

    step_ns = max(50, int(step_ms)) * 1_000_000
    selected_ids: List[int] = []
    selected_ts: Dict[int, int] = {}
    last_t = -1
    for t_ns, mid in zip(ts_list, id_list):
        if last_t < 0 or (t_ns - last_t) >= step_ns:
            selected_ids.append(mid)
            selected_ts[mid] = t_ns
            last_t = t_ns
    if id_list[-1] not in selected_ts:
        selected_ids.append(id_list[-1])
        selected_ts[id_list[-1]] = ts_list[-1]

    con = _get_ro_conn(idx_info["db3_path"], idx_info["sig"])
    rows: List[Tuple[int, bytes]] = []
    for i in range(0, len(selected_ids), 400):
        batch = selected_ids[i : i + 400]
        ph = ",".join("?" for _ in batch)
        rows.extend(con.execute(f"SELECT id, data FROM messages WHERE id IN ({ph})", batch).fetchall())

    rows.sort(key=lambda r: selected_ts.get(int(r[0]), 0))
    raw_items: List[Tuple[float, float, float, float, float, float, float, float, float]] = []
    for mid, blob in rows:
        try:
            dec = _maybe_decompress(bytes(blob))
            if len(dec) < 400:
                continue
            endian = "<" if dec[1] == 1 else ">"
            p = 8
            f_len = struct.unpack_from(endian + "I", dec, 4 + p)[0]
            p = (p + 4 + f_len + 3) & ~3
            c_len = struct.unpack_from(endian + "I", dec, 4 + p)[0]
            p = (p + 4 + c_len + 7) & ~7

            off = 4 + p
            if off + 56 + 288 + 48 > len(dec):
                continue
            px, py, pz, qx, qy, qz, qw = struct.unpack_from(endian + "7d", dec, off)
            vx, vy, vz, _, _, wz = struct.unpack_from(endian + "6d", dec, off + 56 + 288)
            yaw_rad = math.atan2(2.0 * (qw * qz + qx * qy), 1.0 - 2.0 * (qy * qy + qz * qz))
            speed = math.hypot(vx, vy)
            ts_ns = selected_ts[int(mid)]
            raw_items.append((
                (ts_ns - start_ns) / 1e6, px, py, pz, yaw_rad, speed, vx, vy, wz
            ))
        except Exception:
            continue

    if not raw_items:
        return []

    # 自动识别经纬度(度/弧度)或局部米制坐标，并旋转对齐到初始车头朝向(+X)
    px0, py0, pz0, yaw0 = raw_items[0][1], raw_items[0][2], raw_items[0][3], raw_items[0][4]
    span_x = max(abs(it[1] - px0) for it in raw_items)
    span_y = max(abs(it[2] - py0) for it in raw_items)
    t_low = (topic or "").lower()
    if 1.0 < abs(px0) <= 90.0 and 1.0 < abs(py0) <= 180.0 and span_x < 0.05 and span_y < 0.05:
        coord_mode = "latlon_deg"
    elif "frontend" in t_low and 0.05 < abs(px0) <= 1.58 and 0.05 < abs(py0) <= 3.15 and span_x < 0.01 and span_y < 0.01:
        coord_mode = "latlon_rad"
    else:
        coord_mode = "xy_m"

    c0, s0 = math.cos(yaw0), math.sin(yaw0)
    cos_lat0 = math.cos(math.radians(px0) if coord_mode == "latlon_deg" else px0)
    r_earth = 6378137.0

    series: List[Dict[str, Any]] = []
    for rel_ms, px, py, pz, yaw_rad, speed, vx, vy, wz in raw_items:
        if coord_mode == "latlon_deg":
            east = math.radians(py - py0) * r_earth * cos_lat0
            north = math.radians(px - px0) * r_earth
        elif coord_mode == "latlon_rad":
            east = (py - py0) * r_earth * cos_lat0
            north = (px - px0) * r_earth
        else:
            east = px - px0
            north = py - py0

        x_m = east * c0 + north * s0
        y_m = -east * s0 + north * c0
        rel_yaw = math.atan2(math.sin(yaw_rad - yaw0), math.cos(yaw_rad - yaw0))
        series.append({
            "rel_ms": round(rel_ms, 1),
            "px": round(px, 6),
            "py": round(py, 6),
            "pz": round(pz, 3),
            "x_m": round(x_m, 4),
            "y_m": round(y_m, 4),
            "z_m": round(pz - pz0, 3),
            "rel_yaw": round(rel_yaw, 5),
            "yaw_deg": round(math.degrees(yaw_rad), 2),
            "speed": round(speed, 3),
            "vx": round(vx, 3),
            "vy": round(vy, 3),
            "wz": round(wz, 3),
        })

    # 若包内 twist 全为 0，则按相邻位置差分估算实时车速
    if max(s["speed"] for s in series) < 1e-3 and len(series) >= 2:
        for i in range(len(series)):
            j0 = max(0, i - 1)
            j1 = min(len(series) - 1, i + 1)
            dt = (series[j1]["rel_ms"] - series[j0]["rel_ms"]) / 1000.0
            if dt > 0.01:
                dx = series[j1]["x_m"] - series[j0]["x_m"]
                dy = series[j1]["y_m"] - series[j0]["y_m"]
                cy = math.cos(series[i]["rel_yaw"])
                sy = math.sin(series[i]["rel_yaw"])
                vx_est = (dx * cy + dy * sy) / dt
                spd_est = math.hypot(dx, dy) / dt
                series[i]["speed"] = round(spd_est, 3)
                series[i]["vx"] = round(vx_est, 3)

    return series