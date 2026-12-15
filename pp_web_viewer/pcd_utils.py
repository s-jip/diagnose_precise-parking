#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import base64
import os
import re
import struct
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple
import numpy as np


def _lzf_decompress(data: bytes) -> bytes:
    """纯 Python LZF 解压，用于支持 PCL binary_compressed 格式的 .pcd"""
    out = bytearray()
    i = 0
    n = len(data)
    while i < n:
        ctrl = data[i]
        i += 1
        if ctrl < 32:
            length = ctrl + 1
            out.extend(data[i : i + length])
            i += length
        else:
            length = ctrl >> 5
            ref = len(out) - ((ctrl & 0x1F) << 8) - 1
            if length == 7:
                length += data[i]
                i += 1
            ref -= data[i]
            i += 1
            length += 2
            for _ in range(length):
                out.append(out[ref])
                ref += 1
    return bytes(out)


def _pcd_dtype_char(t: str, s: int) -> str:
    mapping = {
        ("F", 4): "<f4", ("F", 8): "<f8",
        ("I", 1): "<i1", ("I", 2): "<i2", ("I", 4): "<i4", ("I", 8): "<i8",
        ("U", 1): "<u1", ("U", 2): "<u2", ("U", 4): "<u4", ("U", 8): "<u8",
    }
    return mapping.get((t.upper(), s), "<f4")


def _parse_num_list(text: str) -> List[float]:
    vals: List[float] = []
    if not text:
        return vals
    for part in re.split(r"[,;\s]+", text.strip()):
        if not part:
            continue
        try:
            vals.append(float(part))
        except ValueError:
            continue
    return vals


def _extract_rgb_channels(arr: np.ndarray) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    u32 = np.ascontiguousarray(arr).view(np.uint32)
    r = ((u32 >> 16) & 0xFF).astype(np.int16)
    g = ((u32 >> 8) & 0xFF).astype(np.int16)
    b = (u32 & 0xFF).astype(np.int16)
    return r, g, b


def _mask_matches_values(arr_f: np.ndarray, vals: List[float], atol: float = 1e-3) -> np.ndarray:
    """浮点容差匹配，防止 float32 类型 curvature 等字段因精度误差匹配失败"""
    mask = np.zeros(arr_f.shape[0], dtype=bool)
    for v in vals:
        mask |= np.isclose(arr_f, v, atol=atol, rtol=0.0)
    return mask


def _classify_radar_points(
    xyz: np.ndarray,
    extra_cols: Dict[str, np.ndarray],
    filename: str,
    role: str = "other",
    radar_mode: str = "auto",
    radar_field: str = "",
    front_values: str = "",
    rear_values: str = "",
    split_axis: str = "x",
    split_val: float = 0.0,
    swap_radar: bool = False,
) -> Tuple[np.ndarray, str]:
    """
    为每个点生成雷达归属标记: 1=前雷达(蓝), 2=后雷达(红), 0=其他/模板
    默认优先使用 curvature 字段 (1=前雷达, 2=后雷达)
    """
    n = xyz.shape[0]
    if n == 0:
        return np.zeros(0, dtype=np.uint8), "空点云"

    # 模板点云在自动模式下保持绿色，不拆分前后雷达
    if role == "template" and radar_mode == "auto":
        return np.zeros(n, dtype=np.uint8), "模板点云(保持绿色)"

    cols_lower = {k.lower(): k for k in extra_cols.keys()}
    flags = np.zeros(n, dtype=np.uint8)
    rule_desc = ""

    def _classify_curvature_default(arr_f: np.ndarray) -> Tuple[Optional[np.ndarray], str]:
        mask_1 = np.isclose(arr_f, 1.0, atol=1e-3, rtol=0.0)
        mask_2 = np.isclose(arr_f, 2.0, atol=1e-3, rtol=0.0)
        mask_3 = np.isclose(arr_f, 3.0, atol=1e-3, rtol=0.0)
        mask_4 = np.isclose(arr_f, 4.0, atol=1e-3, rtol=0.0)
        has_12 = bool(np.any(mask_1) or np.any(mask_2))
        has_34 = bool(np.any(mask_3) or np.any(mask_4))
        if not has_12 and not has_34:
            return None, ""
        res = np.zeros(n, dtype=np.uint8)
        if has_12 and has_34:
            res[mask_1 | mask_3] = 1
            res[mask_2 | mask_4] = 2
            return res, "curvature字段 (1/3=前/fr蓝, 2/4=后/fl红)"
        if has_34:
            res[mask_3] = 1
            res[mask_4] = 2
            return res, "curvature字段 (3=fr蓝, 4=fl红)"
        res[mask_1] = 1
        res[mask_2] = 2
        return res, "curvature字段 (1=前雷达, 2=后雷达)"

    def classify_by_field(col_key: str, f_str: str, r_str: str) -> Tuple[np.ndarray, str]:
        arr = extra_cols[col_key]
        if col_key.lower() in ("rgb", "rgba"):
            r, _, b = _extract_rgb_channels(arr)
            res = np.where(b > r, 1, np.where(r > b, 2, 0)).astype(np.uint8)
            return res, f"字段 {col_key} (B>R为前, R>B为后)"

        arr_f = arr.astype(np.float64, copy=False)
        f_vals = _parse_num_list(f_str)
        r_vals = _parse_num_list(r_str)

        # 若为 curvature 字段且未手动填写映射值，自动匹配 1/2 或 3/4 映射规则
        if not f_vals and not r_vals and col_key.lower() == "curvature":
            c_flags, c_desc = _classify_curvature_default(arr_f)
            if c_flags is not None:
                return c_flags, c_desc
            f_vals, r_vals = [1.0], [2.0]

        if f_vals or r_vals:
            res = np.zeros(n, dtype=np.uint8)
            if f_vals and r_vals:
                res[_mask_matches_values(arr_f, f_vals)] = 1
                res[_mask_matches_values(arr_f, r_vals)] = 2
                return res, f"字段 {col_key} (前={f_vals}, 后={r_vals})"
            if f_vals:
                mask_f = _mask_matches_values(arr_f, f_vals)
                res = np.where(mask_f, 1, 2).astype(np.uint8)
                return res, f"字段 {col_key} (前={f_vals}, 其余为后)"
            mask_r = _mask_matches_values(arr_f, r_vals)
            res = np.where(mask_r, 2, 1).astype(np.uint8)
            return res, f"字段 {col_key} (后={r_vals}, 其余为前)"

        finite_vals = arr_f[np.isfinite(arr_f)]
        uvals = np.unique(np.round(finite_vals, 3)) if finite_vals.size > 0 else np.array([])
        if len(uvals) == 2:
            res = np.where(_mask_matches_values(arr_f, [float(uvals[0])]), 1, 2).astype(np.uint8)
            return res, f"字段 {col_key} (前={uvals[0]:g}, 后={uvals[1]:g})"
        if len(uvals) > 2:
            if len(uvals) <= 6 and 1.0 in uvals and 2.0 in uvals:
                res = np.zeros(n, dtype=np.uint8)
                res[_mask_matches_values(arr_f, [1.0])] = 1
                res[_mask_matches_values(arr_f, [2.0])] = 2
                return res, f"字段 {col_key} (前=1, 后=2)"
            mid = float(np.median(uvals))
            res = np.where(arr_f <= mid, 1, 2).astype(np.uint8)
            return res, f"字段 {col_key} (<= {mid:g} 为前, > {mid:g} 为后)"
        return np.ones(n, dtype=np.uint8), f"字段 {col_key} 仅单一值({uvals.tolist()})"

    # 1. 指定按字段区分
    if radar_mode == "field" and radar_field:
        real_key = radar_field if radar_field in extra_cols else cols_lower.get(radar_field.lower())
        if real_key:
            flags, rule_desc = classify_by_field(real_key, front_values, rear_values)
        else:
            axis_idx = {"x": 0, "y": 1, "z": 2}.get(split_axis.lower(), 0)
            flags = np.where(xyz[:, axis_idx] >= split_val, 1, 2).astype(np.uint8)
            rule_desc = f"未找到字段 {radar_field}，回退至 {split_axis.upper()}>={split_val:g}"

    # 2. 指定按坐标轴区分
    elif radar_mode == "axis":
        axis_idx = {"x": 0, "y": 1, "z": 2}.get(split_axis.lower(), 0)
        flags = np.where(xyz[:, axis_idx] >= split_val, 1, 2).astype(np.uint8)
        rule_desc = f"坐标轴 {split_axis.upper()} >= {split_val:g} 为前雷达"

    # 3. 自动识别模式：最高优先级检查 curvature=1/2 或 3(fr蓝)/4(fl红)
    else:
        if "curvature" in cols_lower:
            ck = cols_lower["curvature"]
            arr_f = extra_cols[ck].astype(np.float64, copy=False)
            c_flags, c_desc = _classify_curvature_default(arr_f)
            if c_flags is not None:
                flags, rule_desc = c_flags, c_desc

        if not rule_desc:
            if re.search(r"(?i)(?:^|[_-])(front|fwd|fl|fr)(?:[_.-]|$)", filename):
                flags = np.ones(n, dtype=np.uint8)
                rule_desc = "文件名标识(前雷达)"
            elif re.search(r"(?i)(?:^|[_-])(rear|back|bwd|rl|rr)(?:[_.-]|$)", filename):
                flags = np.full(n, 2, dtype=np.uint8)
                rule_desc = "文件名标识(后雷达)"
            else:
                explicit_id_fields = ["lidar_id", "sensor_id", "radar_id", "source_id", "source", "label", "tag", "id"]
                matched_col = None
                for cand in explicit_id_fields:
                    if cand in cols_lower:
                        ck = cols_lower[cand]
                        arr_f = extra_cols[ck].astype(np.float64, copy=False)
                        uvals = np.unique(arr_f[np.isfinite(arr_f)])
                        if 2 <= len(uvals) <= 6:
                            matched_col = ck
                            break
                if matched_col:
                    flags, rule_desc = classify_by_field(matched_col, "", "")
                    rule_desc = "自动:" + rule_desc
                else:
                    axis_idx = {"x": 0, "y": 1, "z": 2}.get(split_axis.lower(), 0)
                    flags = np.where(xyz[:, axis_idx] >= split_val, 1, 2).astype(np.uint8)
                    rule_desc = f"默认坐标轴 {split_axis.upper()}>={split_val:g}(前)/<{split_val:g}(后)"

    if swap_radar:
        flags = np.where(flags == 1, 2, np.where(flags == 2, 1, 0)).astype(np.uint8)
        rule_desc += " [已前后互换]"

    return flags, rule_desc

def load_pcd_xyz(
    pcd_path: str,
    role: str = "other",
    radar_mode: str = "auto",
    radar_field: str = "",
    front_values: str = "",
    rear_values: str = "",
    split_axis: str = "x",
    split_val: float = 0.0,
    swap_radar: bool = False,
) -> Dict[str, Any]:
    """读取任意格式 .pcd，返回 XYZ、前后雷达标记及全部字段摘要"""
    with open(pcd_path, "rb") as f:
        header_lines = []
        while True:
            line = f.readline()
            if not line:
                raise ValueError(f"无效的 PCD 文件头: {pcd_path}")
            decoded = line.decode("ascii", errors="ignore").strip()
            header_lines.append(decoded)
            if decoded.upper().startswith("DATA"):
                break
        raw_body = f.read()

    meta: Dict[str, List[str]] = {}
    for line in header_lines:
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        meta[parts[0].upper()] = parts[1:]

    fields = meta.get("FIELDS", [])
    sizes = [int(x) for x in meta.get("SIZE", [])]
    types = meta.get("TYPE", [])
    counts = [int(x) for x in meta.get("COUNT", ["1"] * len(fields))]
    points_num = int(meta.get("POINTS", ["0"])[0])
    data_mode = meta.get("DATA", ["ascii"])[0].lower()

    if not all(k in fields for k in ("x", "y", "z")):
        raise ValueError(f"PCD 缺少 x/y/z 字段: {fields}")

    ix, iy, iz = fields.index("x"), fields.index("y"), fields.index("z")
    extra_cols: Dict[str, np.ndarray] = {}

    if data_mode == "ascii":
        valid_lines = []
        for line in raw_body.decode("ascii", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split()
            if len(parts) > max(ix, iy, iz):
                valid_lines.append(parts)
        n_rows = len(valid_lines)
        xyz = np.zeros((n_rows, 3), dtype=np.float32)
        for r_idx, parts in enumerate(valid_lines):
            xyz[r_idx, 0] = float(parts[ix])
            xyz[r_idx, 1] = float(parts[iy])
            xyz[r_idx, 2] = float(parts[iz])
        for f_idx, fname in enumerate(fields):
            if fname in ("x", "y", "z", "_"):
                continue
            vals = []
            ok = True
            for parts in valid_lines:
                if f_idx >= len(parts):
                    ok = False
                    break
                try:
                    vals.append(float(parts[f_idx]))
                except ValueError:
                    ok = False
                    break
            if ok and len(vals) == n_rows:
                extra_cols[fname] = np.asarray(vals, dtype=np.float32)

    elif data_mode == "binary":
        dt_fields = []
        used_names = set()
        name_map: Dict[str, str] = {}
        for idx, (name, sz, tp, cnt) in enumerate(zip(fields, sizes, types, counts)):
            safe_name = name
            if safe_name == "_" or safe_name in used_names:
                safe_name = f"_pad_{idx}"
            used_names.add(safe_name)
            name_map[safe_name] = name
            dt = _pcd_dtype_char(tp, sz)
            dt_fields.append((safe_name, dt) if cnt == 1 else (safe_name, dt, (cnt,)))

        struct_dt = np.dtype(dt_fields)
        n_avail = min(points_num, len(raw_body) // struct_dt.itemsize)
        arr = np.frombuffer(raw_body[: n_avail * struct_dt.itemsize], dtype=struct_dt)
        xyz = np.column_stack([arr["x"], arr["y"], arr["z"]]).astype(np.float32)
        for safe_name, orig_name in name_map.items():
            if orig_name in ("x", "y", "z", "_") or safe_name.startswith("_pad_"):
                continue
            if arr[safe_name].ndim == 1:
                extra_cols[orig_name] = arr[safe_name]

    elif data_mode == "binary_compressed":
        comp_size, _ = struct.unpack("<II", raw_body[:8])
        uncomp = _lzf_decompress(raw_body[8 : 8 + comp_size])
        offset = 0
        cols_all: Dict[str, np.ndarray] = {}
        for name, sz, tp, cnt in zip(fields, sizes, types, counts):
            block_bytes = points_num * sz * cnt
            if cnt == 1 and name != "_" and offset + block_bytes <= len(uncomp):
                dt = _pcd_dtype_char(tp, sz)
                cols_all[name] = np.frombuffer(uncomp[offset : offset + block_bytes], dtype=dt)[:points_num]
            offset += block_bytes
        xyz = np.column_stack([cols_all["x"], cols_all["y"], cols_all["z"]]).astype(np.float32)
        for name, arr in cols_all.items():
            if name not in ("x", "y", "z"):
                extra_cols[name] = arr
    else:
        raise ValueError(f"不支持的 PCD DATA 格式: {data_mode}")

    # 同步过滤 NaN / Inf 点
    if len(xyz) > 0:
        valid_mask = np.isfinite(xyz).all(axis=1)
        xyz = xyz[valid_mask]
        extra_cols = {k: v[valid_mask] for k, v in extra_cols.items() if len(v) == len(valid_mask)}

    # 统计可用附加字段，便于前端下拉展示
    field_summary: List[Dict[str, Any]] = []
    for k, arr in extra_cols.items():
        if len(arr) == 0:
            continue
        if k.lower() in ("rgb", "rgba"):
            field_summary.append({"name": k, "info": "RGB颜色通道"})
            continue
        arr_f = arr.astype(np.float64, copy=False)
        fin = arr_f[np.isfinite(arr_f)]
        if fin.size == 0:
            continue
        uvals = np.unique(fin)
        if len(uvals) <= 12:
            field_summary.append({
                "name": k,
                "unique": [round(float(v), 4) for v in uvals],
            })
        else:
            field_summary.append({
                "name": k,
                "min": round(float(fin.min()), 4),
                "max": round(float(fin.max()), 4),
                "unique_count": int(len(uvals)),
            })

    if len(xyz) == 0:
        return {
            "path": pcd_path,
            "filename": os.path.basename(pcd_path),
            "format": data_mode,
            "fields": fields,
            "field_summary": field_summary,
            "point_count": 0,
            "front_count": 0,
            "rear_count": 0,
            "other_count": 0,
            "radar_rule": "空点云",
            "centroid": [0.0, 0.0, 0.0],
            "bbox_min": [0.0, 0.0, 0.0],
            "bbox_max": [0.0, 0.0, 0.0],
            "xyz_b64": "",
            "radar_b64": "",
        }

    radar_flags, radar_rule = _classify_radar_points(
        xyz=xyz,
        extra_cols=extra_cols,
        filename=os.path.basename(pcd_path),
        role=role,
        radar_mode=radar_mode,
        radar_field=radar_field,
        front_values=front_values,
        rear_values=rear_values,
        split_axis=split_axis,
        split_val=split_val,
        swap_radar=swap_radar,
    )

    xyz = np.ascontiguousarray(xyz, dtype=np.float32)
    radar_flags = np.ascontiguousarray(radar_flags, dtype=np.uint8)
    return {
        "path": pcd_path,
        "filename": os.path.basename(pcd_path),
        "format": data_mode,
        "fields": [f for f in fields if f != "_"],
        "field_summary": field_summary,
        "point_count": int(xyz.shape[0]),
        "front_count": int(np.sum(radar_flags == 1)),
        "rear_count": int(np.sum(radar_flags == 2)),
        "other_count": int(np.sum(radar_flags == 0)),
        "radar_rule": radar_rule,
        "centroid": [round(float(v), 4) for v in xyz.mean(axis=0)],
        "bbox_min": [round(float(v), 4) for v in xyz.min(axis=0)],
        "bbox_max": [round(float(v), 4) for v in xyz.max(axis=0)],
        "xyz_b64": base64.b64encode(xyz.tobytes()).decode("ascii"),
        "radar_b64": base64.b64encode(radar_flags.tobytes()).decode("ascii"),
    }


def _parse_pcd_dir_time(dirname: str) -> Optional[datetime]:
    m = re.search(r"(\d{4}-\d{2}-\d{2}-\d{2}_\d{2}_\d{2})", dirname)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), "%Y-%m-%d-%H_%M_%S")
    except ValueError:
        return None


def _classify_pcd_role(filename: str) -> str:
    low = filename.lower()
    if "template_used_" in low or "template" in low:
        return "template"
    if "first_frame_" in low:
        return "first_frame"
    if "after_disable_" in low:
        return "after_disable"
    return "other"


def _matches_task_seq(filename: str, task_seq: int) -> bool:
    """
    严格按以下三种命名规则匹配次数（不区分大小写），并排除所有含 sync 的点云文件：
      - template_used_<次数>_
      - first_frame_<次数>_
      - after_disable_<次数>_
    """
    if "sync" in filename.lower():
        return False
    seq = re.escape(str(task_seq))
    pattern = rf"(?i)(?:^|_)(?:template_used|first_frame|after_disable)_{seq}_"
    return re.search(pattern, filename) is not None


def _extract_log_hour_tag(log_path: Optional[str]) -> str:
    """从 uto_precise_parking_20261201_09:00.log 提取整点标记 20261201_09:00"""
    if not log_path:
        return ""
    m = re.search(r"(\d{8}_\d{2}:\d{2})", os.path.basename(log_path))
    return m.group(1) if m else ""


def find_pcd_files_for_task(
    search_roots: List[str],
    task_seq: int,
    task_begin_time: Optional[str] = None,
    log_path: Optional[str] = None,
    fallback_when_unmatched: bool = False,
) -> Tuple[List[str], List[Dict[str, str]], List[str]]:
    """
    三级检索策略（均排除含 sync 的点云）：
      1. 优先搜索标准目录 uto_precise_parking_pcd_*
      2. 其次搜索当前任务对应 .log 所在的同级目录（如 precise_parking/）
      3. 最后兜底搜索整个日志包内任意包含 .pcd 文件的其他子目录
      4. 当 fallback_when_unmatched=True（无CSV模式）且精确次数未命中时，自动加载同整点或首批核心点云
    """
    standard_dirs: List[str] = []
    other_pcd_dirs: List[str] = []
    seen_dirs = set()
    dir_to_pcds: Dict[str, List[str]] = {}

    for root in search_roots:
        if not root or not os.path.isdir(root):
            continue
        for cur_root, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if d not in ("-db3", ".db3")]
            valid_pcds = sorted(
                f for f in files
                if f.lower().endswith(".pcd") and "sync" not in f.lower()
            )
            if not valid_pcds:
                continue
            abs_dir = os.path.abspath(cur_root)
            if abs_dir in seen_dirs:
                continue
            seen_dirs.add(abs_dir)
            dir_to_pcds[abs_dir] = valid_pcds
            if os.path.basename(abs_dir).startswith("uto_precise_parking_pcd_"):
                standard_dirs.append(abs_dir)
            else:
                other_pcd_dirs.append(abs_dir)

    target_dt = None
    if task_begin_time:
        for fmt in ("%Y-%m-%d-%H:%M:%S:%f", "%Y-%m-%d-%H:%M:%S"):
            try:
                target_dt = datetime.strptime(task_begin_time.strip(), fmt)
                break
            except ValueError:
                continue

    def std_dir_sort_key(dpath: str):
        dt = _parse_pcd_dir_time(os.path.basename(dpath))
        if target_dt is None or dt is None:
            return (1, 0, dpath)
        diff = (target_dt - dt).total_seconds()
        if diff >= 0:
            return (0, diff, dpath)
        return (1, abs(diff), dpath)

    standard_dirs.sort(key=std_dir_sort_key)

    log_file_dir = os.path.abspath(os.path.dirname(log_path)) if log_path else ""
    other_pcd_dirs.sort(key=lambda d: (0 if (log_file_dir and d == log_file_dir) else 1, d))

    ordered_dirs = standard_dirs + other_pcd_dirs
    role_order = {"template": 0, "first_frame": 1, "after_disable": 2, "other": 3}
    log_hour_tag = _extract_log_hour_tag(log_path)

    matched_files: List[Dict[str, str]] = []
    all_pcd_files: List[str] = []
    seen_files = set()

    for dpath in ordered_dirs:
        is_std = os.path.basename(dpath).startswith("uto_precise_parking_pcd_")
        source_tag = "标准目录" if is_std else ("日志同级目录" if dpath == log_file_dir else "全包兜底检索")
        cur_matches = []
        for fname in dir_to_pcds.get(dpath, []):
            fpath = os.path.join(dpath, fname)
            if fpath not in seen_files:
                seen_files.add(fpath)
                all_pcd_files.append(fpath)
            if _matches_task_seq(fname, task_seq):
                cur_matches.append({
                    "role": _classify_pcd_role(fname),
                    "filename": fname,
                    "path": fpath,
                    "dir": os.path.basename(dpath),
                    "source": source_tag,
                })

        if cur_matches and not matched_files:
            if log_hour_tag:
                hour_filtered = [m for m in cur_matches if log_hour_tag in m["filename"]]
                if hour_filtered:
                    cur_matches = hour_filtered
            cur_matches.sort(key=lambda x: (role_order.get(x["role"], 9), x["filename"]))
            matched_files = cur_matches

    # 无 CSV 模式下若精确次数未命中，兜底加载同整点（或全包）的三类核心点云
    if not matched_files and fallback_when_unmatched and ordered_dirs:
        for dpath in ordered_dirs:
            cands = []
            for fname in dir_to_pcds.get(dpath, []):
                role = _classify_pcd_role(fname)
                if role in ("template", "first_frame", "after_disable"):
                    cands.append({
                        "role": role,
                        "filename": fname,
                        "path": os.path.join(dpath, fname),
                        "dir": os.path.basename(dpath),
                        "source": "无CSV兜底匹配",
                    })
            if not cands:
                continue
            if log_hour_tag:
                hour_cands = [c for c in cands if log_hour_tag in c["filename"]]
                if hour_cands:
                    cands = hour_cands
            cands.sort(key=lambda x: (role_order.get(x["role"], 9), x["filename"]))
            matched_files = cands[:6]
            break

    # 模板兜底：1) 先按任务开始时间的精确 HH_MM 匹配；2) 未命中再放宽至前后 2 分钟（自动处理跨小时/跨日）
    if not any(m.get("role") == "template" for m in matched_files) and task_begin_time:
        base_dt = None
        has_date = False
        begin_sec = None

        if target_dt is not None:
            base_dt = target_dt
            has_date = True
            begin_sec = target_dt.second
        else:
            m_t = re.search(
                r"(?:(\d{4})-(\d{2})-(\d{2})[-\sT])?(\d{1,2}):(\d{2})(?::(\d{2}))?",
                str(task_begin_time).strip(),
            )
            if m_t:
                begin_sec = int(m_t.group(6)) if m_t.group(6) is not None else None
                try:
                    if m_t.group(1):
                        base_dt = datetime(
                            int(m_t.group(1)), int(m_t.group(2)), int(m_t.group(3)),
                            int(m_t.group(4)), int(m_t.group(5)), begin_sec or 0,
                        )
                        has_date = True
                    else:
                        base_dt = datetime(
                            2000, 1, 1,
                            int(m_t.group(4)), int(m_t.group(5)), begin_sec or 0,
                        )
                except ValueError:
                    base_dt = None

        if base_dt is not None:
            # 构造允许的时间窗口：精确分钟 (0) 与前后两分钟 (-2, -1, +1, +2)
            target_hm_map = {}
            for offset in (0, -1, 1, -2, 2):
                cand_dt = base_dt + timedelta(minutes=offset)
                cand_hh = f"{cand_dt.hour:02d}"
                cand_mm = f"{cand_dt.minute:02d}"
                cand_ymd = cand_dt.strftime("%Y%m%d") if has_date else ""
                target_hm_map[(cand_hh, cand_mm)] = (offset, cand_dt, cand_ymd)

            pat = re.compile(
                r"_(\d{1,2})_(\d{2})_(\d{1,2})_Template_used_0(?:_|\.)",
                re.IGNORECASE,
            )
            matched_dirs = {os.path.dirname(m["path"]) for m in matched_files if m.get("path")}
            existing_paths = {m.get("path") for m in matched_files}
            tmpl_cands = []

            for fpath in all_pcd_files:
                if fpath in existing_paths:
                    continue
                fname = os.path.basename(fpath)
                m_fn = pat.search(fname)
                if not m_fn:
                    continue
                fn_hh = m_fn.group(1).zfill(2)
                fn_mm = m_fn.group(2)
                hit = target_hm_map.get((fn_hh, fn_mm))
                if not hit:
                    continue

                offset, cand_dt, cand_ymd = hit
                is_fuzzy = 0 if offset == 0 else 1
                dir_miss = 0 if (not matched_dirs or os.path.dirname(fpath) in matched_dirs) else 1
                date_miss = 0 if (not cand_ymd or cand_ymd in fname) else 1

                cand_sec = int(m_fn.group(3))
                if begin_sec is not None and 0 <= cand_sec <= 59:
                    sec_diff = abs(
                        (cand_dt.replace(second=cand_sec, microsecond=0) - base_dt.replace(microsecond=0)).total_seconds()
                    )
                else:
                    sec_diff = abs(offset) * 60

                tmpl_cands.append((
                    (is_fuzzy, dir_miss, date_miss, sec_diff, abs(offset), fname),
                    fpath, fn_hh, fn_mm, offset,
                ))

            if tmpl_cands:
                tmpl_cands.sort(key=lambda x: x[0])
                _, best_path, best_hh, best_mm, best_offset = tmpl_cands[0]
                offset_tag = "" if best_offset == 0 else f" {best_offset:+d}分"
                matched_files.insert(0, {
                    "role": "template",
                    "filename": os.path.basename(best_path),
                    "path": best_path,
                    "dir": os.path.basename(os.path.dirname(best_path)),
                    "source": f"模板兜底({best_hh}:{best_mm}{offset_tag} Template_used_0)",
                })

    return ordered_dirs, matched_files, all_pcd_files[:500]