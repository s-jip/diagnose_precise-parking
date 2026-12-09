import bisect
import csv
import glob
import json
import math
import os
import shlex
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_DEFAULT_TOOL_DIRS = (
    "/home/uto/analysis_tool/src/read_log_tool",
    "/home/uto/autoanalysis_tools/ers/read_log_tool",
)

# 兜底缩放系数与中文名（与 pp_parser.json 对齐，防止 tool_dir 缺失时算错单位）
_BUILTIN_PLOT_OPTIONS: Dict[str, Dict[str, Any]] = {
    "plan_remain_dist": {"ch_name": "规划剩余距离(cm)", "factor": -100},
    "remain_dist": {"ch_name": "自算剩余距离(cm)", "factor": -100},
    "position_x": {"ch_name": "引导距离(cm)", "factor": 1},
    "position_x_pub": {"ch_name": "实际下发距离(cm)", "factor": 1},
    "position_x_match": {"ch_name": "匹配距离(cm)", "factor": 1},
    "guide_dist_from_spreader": {"ch_name": "对吊具引导值(cm)", "factor": 1},
    "realtime_guide_dist_from_spreader": {"ch_name": "实时吊具引导值(cm)", "factor": 1},
    "real_spreader_height_cm": {"ch_name": "实际吊具高度(cm)", "factor": 1},
    "pub_spreader_height_cm": {"ch_name": "吊具高度输出(cm)", "factor": 1},
    "container_compensate": {"ch_name": "箱面补偿距离(cm)", "factor": 1},
    "spreader_compensate": {"ch_name": "吊具补偿距离(cm)", "factor": 1},
    "speed": {"ch_name": "速度(m/s)", "factor": 1},
    "ground_speed": {"ch_name": "定位速度(m/s)", "factor": -1},
    "drive_mode": {"ch_name": "驾驶模式", "factor": 1},
    "task_finished_flag": {"ch_name": "精停完成信号", "factor": 1},
    "self_rtl_flag": {"ch_name": "装卸箱完成信号", "factor": 1},
    "final_rtl_flag": {"ch_name": "自判断可驶离信号", "factor": 1},
    "ready_to_leave_flag": {"ch_name": "TM可驶离信号", "factor": 1},
    "pp_status_pub": {"ch_name": "精停状态发布", "factor": 1},
    "publish_flag": {"ch_name": "publish_flag", "factor": 1},
    "enable": {"ch_name": "enable信号", "factor": 1},
    "target_arrival": {"ch_name": "设备就位信号", "factor": 1},
    "adjust_pose": {"ch_name": "姿态调整信号", "factor": 1},
}

_DRIVE_MODE_MAP = {
    0: "手动",
    1: "智驾模式",
    2: "横向接管",
    3: "纵向接管",
    4: "远程遥控",
}

_PP_STATUS_MAP = {
    0: "正常",
    1: "点云匹配异常",
    2: "大车动贝异常",
    3: "自车姿态调整异常",
    4: "精停触发条件不满足",
}


def _fmt_ts(ts_sec: float) -> str:
    """与 server.py 保持一致：UTC+8 转 HH:MM:SS.mmm"""
    try:
        return datetime.utcfromtimestamp(ts_sec + 28800.0).strftime("%H:%M:%S.%f")[:-3]
    except Exception:
        return f"{ts_sec:.3f}"


def _resolve_task_dir(log_dir: str, log_path: str, task_seq: Any, plot_cmd: str) -> Optional[str]:
    candidates: List[str] = []
    if plot_cmd:
        if " task " in plot_cmd:
            candidates.append(plot_cmd.split(" task ", 1)[-1].strip().strip('"').strip("'"))
        try:
            parts = shlex.split(plot_cmd)
            if parts:
                candidates.append(parts[-1])
        except ValueError:
            pass

    if log_path and task_seq not in (None, ""):
        log_dir_part = os.path.dirname(log_path)
        log_stem = os.path.splitext(os.path.basename(log_path))[0]
        candidates.append(os.path.join(log_dir_part, log_stem, f"{log_stem}_{task_seq}"))

    for c in candidates:
        if c and os.path.isdir(c):
            return c

    if log_dir and os.path.isdir(log_dir) and task_seq not in (None, ""):
        target_names = set()
        if log_path:
            stem = os.path.splitext(os.path.basename(log_path))[0]
            target_names.add(f"{stem}_{task_seq}")
        for root, dirs, _ in os.walk(log_dir):
            for d in dirs:
                if d in target_names:
                    return os.path.join(root, d)
        suffix = f"_{task_seq}"
        for root, dirs, _ in os.walk(log_dir):
            for d in dirs:
                if d.endswith(suffix):
                    full = os.path.join(root, d)
                    if glob.glob(os.path.join(full, "*.csv")):
                        return full
    return None


def _load_plot_options(tool_dir: str) -> Dict[str, Dict[str, Any]]:
    opts = dict(_BUILTIN_PLOT_OPTIONS)
    cand_dirs: List[str] = []
    if tool_dir and tool_dir.strip():
        cand_dirs.append(os.path.abspath(os.path.expanduser(tool_dir.strip())))
    cand_dirs.extend(_DEFAULT_TOOL_DIRS)

    for d in cand_dirs:
        cfg_path = os.path.join(d, "config", "pp_parser.json")
        if os.path.isfile(cfg_path):
            try:
                with open(cfg_path, "r", encoding="utf-8") as f:
                    cfg = json.load(f)
                vis_opts = (cfg.get("visualization") or {}).get("plot_options") or {}
                if isinstance(vis_opts, dict):
                    opts.update(vis_opts)
                break
            except Exception:
                continue
    return opts


def _load_all_series(
    task_dir: str, plot_options: Dict[str, Dict[str, Any]]
) -> Tuple[Dict[str, List[Tuple[float, float]]], Dict[str, str], List[str]]:
    """读取任务目录下全部曲线 CSV，按 pp_parser.json 系数换算并按时间戳排序。"""
    csv_files = sorted(glob.glob(os.path.join(task_dir, "*.csv")))
    series_map: Dict[str, List[Tuple[float, float]]] = {}
    source_file_map: Dict[str, str] = {}
    ts_col = "time_stamp(s)"

    for fpath in csv_files:
        fname = os.path.basename(fpath)
        try:
            with open(fpath, "r", encoding="utf-8-sig", errors="ignore", newline="") as f:
                reader = csv.DictReader(f)
                if not reader.fieldnames or ts_col not in reader.fieldnames:
                    continue
                val_cols = [c for c in reader.fieldnames if c and c != ts_col]
                if not val_cols:
                    continue

                factors: Dict[str, float] = {}
                for c in val_cols:
                    opt = plot_options.get(c) or {}
                    fac = opt.get("factor", 1)
                    try:
                        factors[c] = float(fac) if fac is not None else 1.0
                    except (TypeError, ValueError):
                        factors[c] = 1.0

                for row in reader:
                    raw_ts = (row.get(ts_col) or "").strip()
                    if not raw_ts:
                        continue
                    try:
                        ts_val = float(raw_ts)
                    except ValueError:
                        continue
                    if not math.isfinite(ts_val):
                        continue

                    for c in val_cols:
                        raw_v = (row.get(c) or "").strip()
                        if not raw_v:
                            continue
                        try:
                            fv = float(raw_v)
                        except ValueError:
                            continue
                        if not math.isfinite(fv):
                            continue
                        scaled = fv * factors[c]
                        series_map.setdefault(c, []).append((ts_val, scaled))
                        if c not in source_file_map:
                            source_file_map[c] = fname
        except Exception:
            continue

    for c, pts in series_map.items():
        pts.sort(key=lambda x: x[0])

    return series_map, source_file_map, [os.path.basename(p) for p in csv_files]


def _nearest_val(
    pts: Optional[List[Tuple[float, float]]],
    target_ts: float,
    max_gap: float = 3.0,
) -> Optional[Tuple[float, float]]:
    if not pts:
        return None
    ts_list = [p[0] for p in pts]
    idx = bisect.bisect_left(ts_list, target_ts)
    best: Optional[Tuple[float, float]] = None
    best_diff = max_gap + 1.0
    for cand in (idx - 1, idx):
        if 0 <= cand < len(pts):
            diff = abs(pts[cand][0] - target_ts)
            if diff < best_diff and diff <= max_gap:
                best_diff = diff
                best = pts[cand]
    return best


def _state_segments(pts: List[Tuple[float, float]]) -> List[Tuple[float, float, Any, int]]:
    """将离散信号合并为连续状态段 [(start_ts, end_ts, state_val, count)]。"""
    if not pts:
        return []
    segs: List[Tuple[float, float, Any, int]] = []
    for ts, v in pts:
        st: Any = int(round(v)) if abs(v - round(v)) < 1e-4 else round(v, 3)
        if not segs or segs[-1][2] != st:
            segs.append((ts, ts, st, 1))
        else:
            s0, _, sv, cnt = segs[-1]
            segs[-1] = (s0, ts, sv, cnt + 1)
    return segs


def _format_state_segments(
    segs: List[Tuple[float, float, Any, int]],
    label_map: Optional[Dict[int, str]] = None,
    max_show: int = 10,
) -> str:
    if not segs:
        return "无数据"

    def _fmt_one(seg: Tuple[float, float, Any, int]) -> str:
        s0, s1, sv, cnt = seg
        lbl = f"{sv}({label_map[sv]})" if (label_map and sv in label_map) else str(sv)
        if s0 == s1:
            return f"{lbl}@{_fmt_ts(s0)}"
        return f"{lbl}[{_fmt_ts(s0)}~{_fmt_ts(s1)}, {cnt}点]"

    if len(segs) <= max_show:
        return " -> ".join(_fmt_one(s) for s in segs)
    head = " -> ".join(_fmt_one(s) for s in segs[:4])
    tail = " -> ".join(_fmt_one(s) for s in segs[-4:])
    return f"{head} -> ...(共{len(segs)}段)... -> {tail}"


def _active_segments(
    pts: List[Tuple[float, float]], eps: float = 0.01
) -> List[Tuple[float, float, float, float, int]]:
    """提取 |v| > eps 的连续活跃区间 [(start_ts, end_ts, min_v, max_v, count)]。"""
    segs: List[Tuple[float, float, float, float, int]] = []
    cur: Optional[List[Any]] = None
    for ts, v in pts:
        if abs(v) > eps:
            if cur is None:
                cur = [ts, ts, v, v, 1]
            else:
                cur[1] = ts
                if v < cur[2]:
                    cur[2] = v
                if v > cur[3]:
                    cur[3] = v
                cur[4] += 1
        else:
            if cur is not None:
                segs.append((cur[0], cur[1], cur[2], cur[3], cur[4]))
                cur = None
    if cur is not None:
        segs.append((cur[0], cur[1], cur[2], cur[3], cur[4]))
    return segs


def _format_active_segments(
    segs: List[Tuple[float, float, float, float, int]],
    unit: str = "",
    max_show: int = 6,
) -> str:
    if not segs:
        return "全程为0"

    def _fmt_one(s: Tuple[float, float, float, float, int]) -> str:
        t0, t1, vmin, vmax, cnt = s
        if abs(vmin - vmax) < 1e-3:
            val_s = f"{vmax:.2f}{unit}"
        else:
            val_s = f"{vmin:.2f}~{vmax:.2f}{unit}"
        return f"{_fmt_ts(t0)}~{_fmt_ts(t1)}({val_s}, {cnt}点)"

    if len(segs) <= max_show:
        return "; ".join(_fmt_one(s) for s in segs)
    head = "; ".join(_fmt_one(s) for s in segs[:3])
    tail = "; ".join(_fmt_one(s) for s in segs[-2:])
    return f"{head}; ...(共{len(segs)}段)...; {tail}"


def build_curve_summary_text(context: Dict[str, Any]) -> str:
    """
    复用平台 /api/curve 同源逻辑，全量扫描当前任务的所有曲线 CSV，
    生成紧贴 pp_curve 4 步规则的紧凑文本摘要供 AI 直接读取。
    """
    if not context.get("has_csv", True):
        return ""
    task = context.get("current_task")
    if not isinstance(task, dict) or not task:
        return ""

    log_dir = str(context.get("log_dir") or "").strip()
    tool_dir = str(context.get("tool_dir") or "").strip()
    log_path = str(task.get("log_path") or "").strip()
    task_seq = task.get("task_seq")
    plot_cmd = str(task.get("plot_cmd") or "").strip()

    task_dir = _resolve_task_dir(log_dir, log_path, task_seq, plot_cmd)
    if not task_dir:
        return ""

    plot_options = _load_plot_options(tool_dir)
    series_map, _, csv_names = _load_all_series(task_dir, plot_options)
    if not series_map:
        return ""

    all_ts = [p[0] for pts in series_map.values() for p in pts]
    global_start, global_end = min(all_ts), max(all_ts)

    def get_s(col: str) -> List[Tuple[float, float]]:
        return series_map.get(col) or []

    def ch_name(col: str) -> str:
        return str((plot_options.get(col) or {}).get("ch_name") or col)

    lines: List[str] = [
        "【当前任务全量曲线数据摘要（与网页曲线同源，已扫描全部时间轴，严禁再截断翻读曲线CSV）】",
        f"- 曲线目录: {task_dir}",
        f"- 已扫描文件({len(csv_names)}个): {', '.join(csv_names)}",
        f"- 曲线总时间范围: {_fmt_ts(global_start)} ~ {_fmt_ts(global_end)} (共 {global_end - global_start:.1f}s)",
    ]

    # ---------- 1. 精停完成信号 & 引导距离 ----------
    guide_col = next(
        (c for c in ("position_x", "position_x_pub", "basf_position_x_filtered", "position_x_MDT", "position_x_f_bgzj") if get_s(c)),
        "",
    )
    guide_pts = get_s(guide_col) if guide_col else []
    fin_pts = get_s("task_finished_flag")
    pub_pts = get_s("publish_flag")
    rem_pts = get_s("remain_dist")
    sp_guide_pts = get_s("guide_dist_from_spreader")
    mode_pts = get_s("drive_mode")
    spd_pts = get_s("speed")
    gspd_pts = get_s("ground_speed")

    lines.append("")
    lines.append("### [1] 精停完成与引导距离核对")
    fin_ts_list: List[float] = []
    if fin_pts:
        fin_segs = _state_segments(fin_pts)
        lines.append(f"- 精停完成信号(task_finished_flag): {_format_state_segments(fin_segs)}")
        for s0, _, sv, _ in fin_segs:
            if sv == 1:
                fin_ts_list.append(s0)
    else:
        lines.append("- 精停完成信号(task_finished_flag): 曲线数据中无此列（未触发精停完成信号）")

    if guide_pts:
        lines.append(
            f"- {ch_name(guide_col)}({guide_col}): 共{len(guide_pts)}点, "
            f"{_fmt_ts(guide_pts[0][0])}~{_fmt_ts(guide_pts[-1][0])}, "
            f"首={guide_pts[0][1]:.2f}cm -> 末={guide_pts[-1][1]:.2f}cm, "
            f"范围=[{min(v for _, v in guide_pts):.2f}, {max(v for _, v in guide_pts):.2f}]cm"
        )
    else:
        lines.append("- 引导距离(position_x): 无数据")

    if pub_pts:
        lines.append(f"- publish_flag: {_format_state_segments(_state_segments(pub_pts))}")

    if fin_ts_list:
        for idx, t_fin in enumerate(fin_ts_list[:3], start=1):
            snap_parts: List[str] = []
            for col_k in (guide_col, "position_x_pub", "position_x_match", "remain_dist", "guide_dist_from_spreader"):
                if not col_k or not get_s(col_k):
                    continue
                hit = _nearest_val(get_s(col_k), t_fin, max_gap=3.0)
                if hit:
                    snap_parts.append(f"{ch_name(col_k)}={hit[1]:.2f}cm")
            m_hit = _nearest_val(mode_pts, t_fin, max_gap=3.0)
            if m_hit:
                mv = int(round(m_hit[1]))
                snap_parts.append(f"驾驶模式={mv}({_DRIVE_MODE_MAP.get(mv, '未知')})")
            s_hit = _nearest_val(spd_pts or gspd_pts, t_fin, max_gap=3.0)
            if s_hit:
                snap_parts.append(f"速度={s_hit[1]:.3f}m/s")
            lines.append(f"- 精停完成时刻#{idx} ({_fmt_ts(t_fin)}): " + (", ".join(snap_parts) or "附近3s无对齐数值"))
    else:
        tail_parts: List[str] = []
        if guide_pts:
            tail_parts.append(f"{ch_name(guide_col)}末值={guide_pts[-1][1]:.2f}cm@{_fmt_ts(guide_pts[-1][0])}")
        if rem_pts:
            tail_parts.append(f"自算剩余距离末值={rem_pts[-1][1]:.2f}cm@{_fmt_ts(rem_pts[-1][0])}")
        if sp_guide_pts:
            tail_parts.append(f"对吊具引导值活跃={_format_active_segments(_active_segments(sp_guide_pts, 0.01), 'cm', 3)}")
        if tail_parts:
            lines.append("- 未见精停完成信号=1，末段参考: " + " | ".join(tail_parts))

    # ---------- 2. 驾驶模式、速度与精停后变化（动贝 vs 人工接管） ----------
    lines.append("")
    lines.append("### [2] 驾驶模式、速度与精停后变化（动贝 vs 人工接管）")
    lines.append(
        "- 驾驶模式(drive_mode): "
        + (_format_state_segments(_state_segments(mode_pts), _DRIVE_MODE_MAP) if mode_pts else "无数据")
    )
    if spd_pts:
        lines.append(f"- 速度(speed, |v|>0.02m/s): {_format_active_segments(_active_segments(spd_pts, 0.02), 'm/s')}")
    if gspd_pts:
        lines.append(f"- 定位速度(ground_speed, |v|>0.02m/s): {_format_active_segments(_active_segments(gspd_pts, 0.02), 'm/s')}")

    if fin_ts_list:
        t_after = fin_ts_list[0]
        post_mode = [p for p in mode_pts if p[0] >= t_after]
        post_spd = _active_segments([p for p in (spd_pts or gspd_pts) if p[0] >= t_after], 0.02)
        post_guide = [p for p in guide_pts if p[0] >= t_after]
        post_info: List[str] = []
        if post_mode:
            post_info.append("模式=" + _format_state_segments(_state_segments(post_mode), _DRIVE_MODE_MAP, 6))
        post_info.append("有速度时段=" + _format_active_segments(post_spd, "m/s", 4))
        if post_guide:
            g0, g1 = post_guide[0][1], post_guide[-1][1]
            gmin, gmax = min(v for _, v in post_guide), max(v for _, v in post_guide)
            post_info.append(
                f"{ch_name(guide_col)}变化={g0:.2f}->{g1:.2f}cm(Δ={g1 - g0:+.2f}cm, 范围[{gmin:.2f},{gmax:.2f}]cm)"
            )
        lines.append(f"- 精停完成后({_fmt_ts(t_after)}之后): " + " | ".join(post_info))

    # ---------- 3. 吊具高度、装卸箱完成信号与箱面补偿 ----------
    lines.append("")
    lines.append("### [3] 吊具作业与装卸箱类型核对")
    r_ht = get_s("real_spreader_height_cm")
    p_ht = get_s("pub_spreader_height_cm")
    rtl_pts = get_s("self_rtl_flag")
    frtl_pts = get_s("final_rtl_flag")
    comp_c = get_s("container_compensate")
    comp_s = get_s("spreader_compensate")

    lines.append(
        "- 实际吊具高度(real_spreader_height_cm, >1cm): "
        + (_format_active_segments(_active_segments(r_ht, 1.0), "cm") if r_ht else "无此列")
    )
    if p_ht:
        lines.append(f"- 吊具高度输出(pub_spreader_height_cm, >1cm): {_format_active_segments(_active_segments(p_ht, 1.0), 'cm')}")
    lines.append(
        "- 装卸箱完成信号(self_rtl_flag): "
        + (_format_state_segments(_state_segments(rtl_pts)) if rtl_pts else "无此列")
    )
    if frtl_pts:
        lines.append(f"- 自判断可驶离信号(final_rtl_flag): {_format_state_segments(_state_segments(frtl_pts))}")

    if comp_c:
        c_segs = _active_segments(comp_c, 0.01)
        start_nonzero = any(abs(v) > 0.01 for _, v in comp_c[:3])
        rtl_ones = [s0 for s0, _, sv, _ in _state_segments(rtl_pts) if sv == 1] if rtl_pts else []
        timing_note = ""
        if start_nonzero:
            timing_note = " [曲线开端即存在补偿 -> 符合卸箱UNLOADING特征]"
        elif c_segs and rtl_ones and c_segs[0][0] >= rtl_ones[0] - 2.0:
            timing_note = " [装卸箱完成信号=1之后出现补偿 -> 符合装箱LOADING特征]"
        elif not c_segs:
            timing_note = " [全程无箱面补偿]"
        lines.append(
            f"- 箱面补偿距离(container_compensate): {_format_active_segments(c_segs, 'cm')}{timing_note}"
        )
    else:
        lines.append("- 箱面补偿距离(container_compensate): 无此列")

    if comp_s:
        lines.append(f"- 吊具补偿距离(spreader_compensate): {_format_active_segments(_active_segments(comp_s, 0.01), 'cm')}")

    # ---------- 4. 精停状态发布 ----------
    lines.append("")
    lines.append("### [4] 精停状态发布曲线")
    st_pts = get_s("pp_status_pub")
    if st_pts:
        st_segs = _state_segments(st_pts)
        nonzero_st = [s for s in st_segs if s[2] != 0]
        lines.append(f"- 精停状态发布(pp_status_pub): {_format_state_segments(st_segs, _PP_STATUS_MAP)}")
        lines.append(
            "- 非0异常状态汇总: "
            + (_format_state_segments(nonzero_st, _PP_STATUS_MAP) if nonzero_st else "全程为0(正常)")
        )
    else:
        lines.append("- 精停状态发布(pp_status_pub): 无数据")

    # ---------- 5. 全部已绘制曲线全量总览（防遗漏） ----------
    lines.append("")
    lines.append("### [5] 平台已加载全部曲线全量总览")
    for col in sorted(series_map.keys()):
        if col not in plot_options:
            continue
        pts = series_map[col]
        if not pts:
            continue
        vmin = min(v for _, v in pts)
        vmax = max(v for _, v in pts)
        lines.append(
            f"- {ch_name(col)}({col}): {len(pts)}点 | {_fmt_ts(pts[0][0])}~{_fmt_ts(pts[-1][0])} | "
            f"首={pts[0][1]:.2f}, 末={pts[-1][1]:.2f}, 范围=[{vmin:.2f}, {vmax:.2f}]"
        )

    return "\n".join(lines)
