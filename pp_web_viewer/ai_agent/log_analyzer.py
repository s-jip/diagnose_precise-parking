import os
import re
from collections import Counter
from typing import Any, Dict, List, Optional, Tuple

_RE_TIMES_BEGIN = re.compile(r"PRECISE\s+PARKING\s+(\d+)\s+TIMES\s+BEGIN", re.IGNORECASE)
_RE_TIMES_END = re.compile(r"PRECISE\s+PARKING\s+(\d+)\s+TIMES\s+END", re.IGNORECASE)
_RE_RD = re.compile(r"\brd\s*=\s*([+-]?\d+(?:\.\d+)?)")
_RE_CLOUD_SIZE = re.compile(r"cloud_size\s*:\s*\[?\s*(\d+)\s*\]?", re.IGNORECASE)
_RE_LIDAR_SYNC = re.compile(
    r"abs\|\s*([A-Za-z0-9_]+)\[\s*([+-]?\d+(?:\.\d+)?)\s*\]\s*-\s*([A-Za-z0-9_]+)\[\s*([+-]?\d+(?:\.\d+)?)\s*\]\s*\|\s*([<>]=?)\s*sync_interval\[\s*([+-]?\d+(?:\.\d+)?)\s*\]",
    re.IGNORECASE,
)
_RE_LIDAR_ISSUE_KW = re.compile(
    r"(crelidcloqueimp|sync_interval|cloud_size|lidar|point[_\s]?cloud|front_cloud|rear_cloud)",
    re.IGNORECASE,
)
_RE_INIT_FROM = re.compile(r"Init\s+Value\s+From\s+([A-Za-z][A-Za-z0-9 _\-]{1,32})", re.IGNORECASE)
_RE_ICP_RES = re.compile(r"icp_score_result\s*:\s*(true|false)", re.IGNORECASE)
_RE_INLIER_CNT = re.compile(r"inlier_count\s*:\s*\[?\s*([+-]?\d+(?:\.\d+)?)")
_RE_INLIER_RATIO = re.compile(r"inlier_ratio\s*:\s*\[?\s*([+-]?\d+(?:\.\d+)?)")
_RE_STD_DEV = re.compile(r"std_dev\s*:\s*\[?\s*([+-]?\d+(?:\.\d+)?)")
_RE_RESP_STATUS = re.compile(r"\[response_status\]\s*:\s*([+-]?\d+)")

_RE_TM_FIELDS = {
    "enable": re.compile(r"\[enable\s*:\s*([^\]]*)\]"),
    "lane": re.compile(r"\[lane\s*:\s*([^\]]*)\]"),
    "qcid": re.compile(r"\[qcid\s*:\s*([^\]]*)\]"),
    "reqId": re.compile(r"\[reqId\s*:\s*([^\]]*)\]"),
    "arrival": re.compile(r"\[arrival\s*:\s*([^\]]*)\]"),
    "con": re.compile(r"\[con\s*:\s*([^\]]*)\]"),
    "blk": re.compile(r"\[blk\s*:\s*([^\]]*)\]"),
    "mode": re.compile(r"\[mode\s*:\s*([^\]]*)\]"),
}

_RE_LINE_TS = re.compile(
    r"(?:\[\d{8}\s+|20\d{2}-\d{2}-\d{2}[-\sT])(\d{2}:\d{2}:\d{2})(?:[.:](\d{1,6}))?"
)
_RE_QUESTION_HM = re.compile(r"(?<!\d)(\d{1,2}):(\d{2})(?::(\d{2}))?(?!\d)")
_RE_NUM_MASK = re.compile(r"[+-]?\d+(?:\.\d+)?")
_RE_LOG_PREFIX = re.compile(
    r"^\[(?:ERROR|WARN|WARNING|INFO)\]\s*\[[^\]]+\]\s*(?:\[tid\s*\d+\]\s*)?(?:\[[^\]]+\]:\s*)?",
    re.IGNORECASE,
)

_RESP_STATUS_MAP = {
    0: "正常",
    1: "点云匹配异常",
    2: "动贝异常",
    3: "自车姿态调整异常",
    5: "精停触发条件不满足",
}


def _extract_hms(text: str) -> str:
    m = _RE_LINE_TS.search(text or "")
    if not m:
        return ""
    ms = (m.group(2) or "")[:3]
    return f"{m.group(1)}.{ms}" if ms else m.group(1)


def _hms_to_sec(hms: str) -> Optional[int]:
    m = re.match(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?", (hms or "").strip())
    if not m:
        return None
    h, mi, s = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)
    if 0 <= h <= 23 and 0 <= mi <= 59 and 0 <= s <= 59:
        return h * 3600 + mi * 60 + s
    return None


def _parse_task_time_sec(ts_str: Any) -> Optional[int]:
    if not ts_str:
        return None
    m = re.search(r"(\d{1,2}):(\d{2}):(\d{2})", str(ts_str))
    if not m:
        return None
    return _hms_to_sec(f"{m.group(1)}:{m.group(2)}:{m.group(3)}")


def _extract_question_target_sec(question: str) -> Tuple[Optional[int], str]:
    m = _RE_QUESTION_HM.search(question or "")
    if not m:
        return None, ""
    h, mi = int(m.group(1)), int(m.group(2))
    s = int(m.group(3)) if m.group(3) is not None else 0
    if not (0 <= h <= 23 and 0 <= mi <= 59 and 0 <= s <= 59):
        return None, ""
    label = f"{h:02d}:{mi:02d}" + (f":{s:02d}" if m.group(3) is not None else "")
    return h * 3600 + mi * 60 + s, label


def _resolve_log_path(context: Dict[str, Any], target_hour: Optional[int] = None) -> str:
    raw_log = context.get("raw_log") or {}
    task = context.get("current_task") or {}
    log_dir = str(context.get("log_dir") or "").strip()

    for cand in (raw_log.get("log_path"), task.get("log_path")):
        c = str(cand or "").strip()
        if c and os.path.isfile(c):
            return c
        if c and log_dir and os.path.isdir(log_dir):
            fname = os.path.basename(c)
            for root, _, files in os.walk(log_dir):
                if fname in files:
                    return os.path.join(root, fname)

    if not log_dir or not os.path.isdir(log_dir):
        return ""

    pp_logs: List[str] = []
    other_logs: List[str] = []
    for root, _, files in os.walk(log_dir):
        for fn in sorted(files):
            if not fn.lower().endswith(".log"):
                continue
            fp = os.path.join(root, fn)
            try:
                if os.path.getsize(fp) == 0:
                    continue
            except OSError:
                continue
            if "uto_precise_parking" in fn.lower():
                pp_logs.append(fp)
            else:
                other_logs.append(fp)

    cands = pp_logs or other_logs
    if not cands:
        return ""
    if target_hour is not None:
        hh_tag = f"_{target_hour:02d}:"
        for fp in cands:
            if hh_tag in os.path.basename(fp):
                return fp
    merged = [fp for fp in cands if "merged_" in os.path.basename(fp).lower()]
    return merged[0] if merged else cands[0]


def _parse_taskmgr_line(line: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for k, pat in _RE_TM_FIELDS.items():
        m = pat.search(line)
        if m:
            out[k] = m.group(1).strip()
    return out


def _is_error_line(line: str) -> bool:
    if "[ERROR]" in line or "[error]" in line:
        return True
    low = line.lower()
    if "error" not in low:
        return False
    # 排除正常统计字段名
    if "fit_error" in low and "[error]" not in low:
        return False
    return bool(re.search(r"(?<![a-z_])error(?![a-z_])", low))


def _norm_err_key(line: str) -> str:
    body = _RE_LOG_PREFIX.sub("", line.strip())
    body = _RE_NUM_MASK.sub("#", body)
    return body[:110]


def _short_err_text(line: str) -> str:
    body = _RE_LOG_PREFIX.sub("", line.strip())
    return body[:160] + ("..." if len(body) > 160 else "")


def _is_qc_device(device_id: str, qcid: str) -> bool:
    s = f"{device_id} {qcid}".upper()
    if "QC" in s or "岸桥" in s:
        return True
    # 小洋北等岸桥编号常为纯 3 位数字如 104 / 105（而场桥多为 RMG/RTG/724L）
    q = (qcid or device_id or "").strip()
    if re.fullmatch(r"1\d{2}", q):
        return True
    return False


def _hms_to_float_sec(hms: str) -> Optional[float]:
    m = re.match(r"^(\d{1,2}):(\d{2}):(\d{2})(?:\.(\d+))?", (hms or "").strip())
    if not m:
        return None
    h, mi, s = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if not (0 <= h <= 23 and 0 <= mi <= 59 and 0 <= s <= 59):
        return None
    frac = float("0." + m.group(4)) if m.group(4) else 0.0
    return h * 3600.0 + mi * 60.0 + s + frac


def _new_lidar_stats() -> Dict[str, Any]:
    return {
        "cre_lines": 0,
        "cloud_sizes": [],
        "zero_cloud_cnt": 0,
        "zero_cloud_samples": [],
        "low_cloud_cnt": 0,
        "low_cloud_samples": [],
        "sync_total": 0,
        "sync_diffs": [],
        "sync_intervals": set(),
        "sync_bad_cnt": 0,
        "sync_bad_samples": [],
        "zero_ts_cnt": 0,
        "zero_ts_samples": [],
        "prev_ts": None,
        "prev_line": 0,
        "gap_cnt": 0,
        "max_gap": 0.0,
        "gap_samples": [],
        "warn_buckets": {},
    }


def _feed_lidar_line(stats: Dict[str, Any], lineno: int, line: str, hms: str) -> None:
    if "creLidCloQueImp" in line:
        stats["cre_lines"] += 1
        cur_ts: Optional[float] = None
        matched_any = False

        m_sync = _RE_LIDAR_SYNC.search(line)
        if m_sync:
            matched_any = True
            n1, t1_s, n2, t2_s, op, iv_s = m_sync.groups()
            t1, t2, iv = float(t1_s), float(t2_s), float(iv_s)
            diff = abs(t1 - t2)
            stats["sync_total"] += 1
            stats["sync_diffs"].append(diff)
            stats["sync_intervals"].add(round(iv, 4))

            if t1 <= 0.0 or t2 <= 0.0:
                stats["zero_ts_cnt"] += 1
                if len(stats["zero_ts_samples"]) < 5:
                    stats["zero_ts_samples"].append((lineno, hms, n1, t1, n2, t2))
            if op in (">", ">=") or diff >= iv:
                stats["sync_bad_cnt"] += 1
                if len(stats["sync_bad_samples"]) < 6:
                    stats["sync_bad_samples"].append((lineno, hms, diff, iv, op))

            cand_ts = max(t1, t2)
            if cand_ts > 1e9:
                cur_ts = cand_ts

        m_cs = _RE_CLOUD_SIZE.search(line)
        if m_cs:
            matched_any = True
            cs = int(m_cs.group(1))
            stats["cloud_sizes"].append(cs)
            if cs == 0:
                stats["zero_cloud_cnt"] += 1
                if len(stats["zero_cloud_samples"]) < 6:
                    stats["zero_cloud_samples"].append((lineno, hms, cs))
            elif cs < 100:
                stats["low_cloud_cnt"] += 1
                if len(stats["low_cloud_samples"]) < 6:
                    stats["low_cloud_samples"].append((lineno, hms, cs))

        if cur_ts is None:
            cur_ts = _hms_to_float_sec(hms)
        if cur_ts is not None:
            if stats["prev_ts"] is not None:
                gap = cur_ts - stats["prev_ts"]
                if 1.5 < gap < 3600.0:
                    stats["gap_cnt"] += 1
                    if gap > stats["max_gap"]:
                        stats["max_gap"] = gap
                    if len(stats["gap_samples"]) < 5:
                        stats["gap_samples"].append((stats["prev_line"], lineno, hms, gap))
            stats["prev_ts"] = cur_ts
            stats["prev_line"] = lineno

        if not matched_any:
            key = _norm_err_key(line)
            b = stats["warn_buckets"].setdefault(
                key, {"count": 0, "first_line": lineno, "first_ts": hms, "text": _short_err_text(line)}
            )
            b["count"] += 1
        return

    # 捕获同日志文件内与雷达/点云/同步相关的 WARN 或 ERROR
    if ("[WARN]" in line or "[WARNING]" in line or _is_error_line(line)) and _RE_LIDAR_ISSUE_KW.search(line):
        key = _norm_err_key(line)
        b = stats["warn_buckets"].setdefault(
            key, {"count": 0, "first_line": lineno, "first_ts": hms, "text": _short_err_text(line)}
        )
        b["count"] += 1


def _format_lidar_summary(stats: Dict[str, Any], is_active_task: bool) -> List[str]:
    out: List[str] = []
    reasons: List[str] = []

    if stats["cre_lines"] == 0 and not stats["cloud_sizes"]:
        if is_active_task:
            reasons.append("雷达无数据(任务区间内未打印 creLidCloQueImp 点云帧)")
    if stats["zero_cloud_cnt"] > 0:
        reasons.append(f"雷达空点云(cloud_size=0 共 {stats['zero_cloud_cnt']} 帧)")
    if stats["zero_ts_cnt"] > 0:
        reasons.append(f"单侧雷达无数据/时间戳为0(共 {stats['zero_ts_cnt']} 帧)")
    if stats["sync_bad_cnt"] > 0:
        reasons.append(f"时间同步异常(|rear-front|超 sync_interval 共 {stats['sync_bad_cnt']} 帧)")
    if stats["low_cloud_cnt"] > 0:
        reasons.append(f"点云不足(<100点 共 {stats['low_cloud_cnt']} 帧)")
    if stats["gap_cnt"] > 0:
        reasons.append(f"雷达数据断流(帧间隔>1.5s 共 {stats['gap_cnt']} 次，最大 {stats['max_gap']:.2f}s)")
    if stats["warn_buckets"] and not reasons:
        reasons.append(f"存在雷达相关 WARN/ERROR 告警({len(stats['warn_buckets'])} 类)")

    if reasons:
        out.append("- 雷达数据综合判定: 异常 -> 细分原因: " + "；".join(reasons))
    elif stats["cre_lines"] == 0 and not is_active_task:
        out.append("- 雷达数据综合判定: 该时间窗未打印 creLidCloQueImp（未触发精停时通常不进入点云同步）且无雷达告警")
    else:
        out.append("- 雷达数据综合判定: 正常（时间同步、点云数量与连续性均无异常）")

    # 1) 时间同步明细
    if stats["sync_total"] > 0:
        diffs = stats["sync_diffs"]
        iv_str = "/".join(f"{v:.3f}s" for v in sorted(stats["sync_intervals"]))
        sync_line = (
            f"- 雷达时间同步(creLidCloQueImp): 共 {stats['sync_total']} 帧, "
            f"|rear-front| 范围=[{min(diffs):.6f}s, {max(diffs):.6f}s], 均值={sum(diffs)/len(diffs):.6f}s, "
            f"阈值 sync_interval={iv_str}"
        )
        if stats["sync_bad_cnt"] > 0:
            samp = "; ".join(
                f"差值={d:.4f}s {op} {iv:.3f}s (@[行 {ln}] {ts})"
                for ln, ts, d, iv, op in stats["sync_bad_samples"]
            )
            sync_line += f" | 超限 {stats['sync_bad_cnt']} 帧: {samp}"
        else:
            sync_line += " | 全部满足 < sync_interval"
        out.append(sync_line)

    if stats["zero_ts_cnt"] > 0:
        samp = "; ".join(
            f"{n1}={t1:.3f}, {n2}={t2:.3f} (@[行 {ln}] {ts})"
            for ln, ts, n1, t1, n2, t2 in stats["zero_ts_samples"]
        )
        out.append(f"  * 单侧雷达时间戳异常(<=0): {samp}")

    # 2) 点云数量明细
    cs_list = stats["cloud_sizes"]
    if cs_list:
        cs_line = (
            f"- 点云数量(cloud_size): 共 {len(cs_list)} 帧, "
            f"范围=[{min(cs_list)}, {max(cs_list)}], 均值={sum(cs_list)/len(cs_list):.0f}"
        )
        if stats["zero_cloud_cnt"] > 0:
            samp = "; ".join(f"cloud_size=0 (@[行 {ln}] {ts})" for ln, ts, _ in stats["zero_cloud_samples"])
            cs_line += f" | 空点云(=0)共 {stats['zero_cloud_cnt']} 帧: {samp}"
        if stats["low_cloud_cnt"] > 0:
            samp = "; ".join(f"cloud_size={v} (@[行 {ln}] {ts})" for ln, ts, v in stats["low_cloud_samples"])
            cs_line += f" | 点云不足(<100点)共 {stats['low_cloud_cnt']} 帧: {samp}"
        if stats["zero_cloud_cnt"] == 0 and stats["low_cloud_cnt"] == 0:
            cs_line += " | 无空点云或点云不足(<100点)情况"
        out.append(cs_line)
    elif is_active_task:
        out.append("- 点云数量(cloud_size): 本次任务区间内未打印任何点云帧（疑似雷达无数据）")

    # 3) 帧间断流明细
    if stats["gap_cnt"] > 0:
        samp = "; ".join(
            f"[行 {p_ln}]->[行 {ln}] 间隔 {g:.2f}s ({ts})"
            for p_ln, ln, ts, g in stats["gap_samples"]
        )
        out.append(f"- 雷达帧间断流(>1.5s): 共 {stats['gap_cnt']} 次, 最大 {stats['max_gap']:.2f}s | {samp}")

    # 4) 其他雷达相关 WARN/ERROR
    if stats["warn_buckets"]:
        ordered = sorted(stats["warn_buckets"].values(), key=lambda x: (-x["count"], x["first_line"]))
        for item in ordered[:4]:
            out.append(f"  * 雷达告警 [行 {item['first_line']}] ({item['first_ts']}, 共{item['count']}次): {item['text']}")

    return out


def _analyze_task_branch(
    log_path: str,
    task: Dict[str, Any],
    next_task_line: int,
    anchor_hint: int = 0,
) -> Optional[str]:
    """分支 A：有精停任务次数，严格在本次任务行区间内全量提取 3 步核对指标。"""
    task_seq = task.get("task_seq")
    hint_line = int(anchor_hint or task.get("task_line_num") or 0)
    begin_line = 0
    begin_seq = str(task_seq or "")

    # 第 1 遍快速定位精确 TIMES BEGIN 行号
    with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
        for lineno, line in enumerate(f, start=1):
            if "TIMES BEGIN" in line:
                m = _RE_TIMES_BEGIN.search(line)
                if m:
                    if hint_line > 0 and abs(lineno - hint_line) <= 10:
                        begin_line = lineno
                        begin_seq = m.group(1)
                        break
                    if task_seq is not None and m.group(1) == str(task_seq) and begin_line == 0:
                        begin_line = lineno
                        begin_seq = m.group(1)
                        if hint_line <= 0:
                            break
            if hint_line > 0 and lineno > hint_line + 20 and begin_line > 0:
                break

    if begin_line <= 0:
        return None

    pre_start = max(1, begin_line - 50)
    strict_pre_start = max(1, begin_line - 10)
    upper_bound = next_task_line if (next_task_line and next_task_line > begin_line) else 0

    pre10_rds: List[Tuple[int, str, float]] = []
    pre50_rds: List[Tuple[int, str, float]] = []
    first_enable: Optional[Tuple[int, str, Dict[str, str]]] = None
    pre_enable: Optional[Tuple[int, str, Dict[str, str]]] = None

    lidar_stats = _new_lidar_stats()
    init_counter: Counter = Counter()
    init_samples: Dict[str, List[Tuple[int, str]]] = {}

    icp_true_cnt = 0
    icp_false_samples: List[Dict[str, Any]] = []
    icp_true_inliers: List[int] = []
    icp_true_ratios: List[float] = []
    icp_true_stds: List[float] = []
    pending_icp_fail: Optional[Tuple[int, Dict[str, Any]]] = None

    resp_counter: Counter = Counter()
    resp_nonzero_first: Dict[int, Tuple[int, str, int]] = {}  # code -> (first_line, first_ts, last_line)

    error_buckets: Dict[str, Dict[str, Any]] = {}
    end_line = begin_line
    seen_times_end_at = 0

    with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
        for lineno, line in enumerate(f, start=1):
            if lineno < pre_start:
                continue
            if upper_bound and lineno >= upper_bound:
                break
            if lineno > begin_line and "TIMES BEGIN" in line:
                break
            if seen_times_end_at and lineno > seen_times_end_at + 15:
                break

            # 任务起点前：提取 rd 与兜底 enable
            if lineno < begin_line:
                if "rd =" in line or "rd=" in line:
                    m_rd = _RE_RD.search(line)
                    if m_rd:
                        val = float(m_rd.group(1))
                        ts = _extract_hms(line)
                        pre50_rds.append((lineno, ts, val))
                        if lineno >= strict_pre_start:
                            pre10_rds.append((lineno, ts, val))
                if lineno >= strict_pre_start and "TASKMGR:" in line and "[enable:" in line:
                    pre_enable = (lineno, _extract_hms(line), _parse_taskmgr_line(line))
                if lineno >= strict_pre_start and _is_error_line(line):
                    key = _norm_err_key(line)
                    b = error_buckets.setdefault(
                        key, {"count": 0, "first_line": lineno, "first_ts": _extract_hms(line), "text": _short_err_text(line)}
                    )
                    b["count"] += 1
                continue

            end_line = lineno
            if "TIMES END" in line and _RE_TIMES_END.search(line):
                seen_times_end_at = lineno

            # 补充紧跟在 icp_score_result:false 后 1-2 行的失败原因
            if pending_icp_fail is not None:
                fail_ln, fail_rec = pending_icp_fail
                if lineno - fail_ln <= 2:
                    if _is_error_line(line) or "fail" in line.lower() or "reason" in line.lower():
                        fail_rec["extra_err"] = _short_err_text(line)
                        pending_icp_fail = None
                else:
                    pending_icp_fail = None

            # 1) 开头第一行 enable 信息
            if first_enable is None and "TASKMGR:" in line and "[enable:" in line:
                first_enable = (lineno, _extract_hms(line), _parse_taskmgr_line(line))

            # 2) 雷达数据状态（creLidCloQueImp 时间同步 / cloud_size / 断流 / 雷达告警）
            _feed_lidar_line(lidar_stats, lineno, line, _extract_hms(line))

            # 3) Init Value From
            if "Init Value From" in line:
                m_iv = _RE_INIT_FROM.search(line)
                if m_iv:
                    src = m_iv.group(1).strip(" .,:;")
                    init_counter[src] += 1
                    lst = init_samples.setdefault(src, [])
                    if len(lst) < 5:
                        lst.append((lineno, _extract_hms(line)))

            # 4) icp_score_result
            if "icp_score_result" in line:
                m_icp = _RE_ICP_RES.search(line)
                if m_icp:
                    ok = m_icp.group(1).lower() == "true"
                    m_cnt = _RE_INLIER_CNT.search(line)
                    m_rat = _RE_INLIER_RATIO.search(line)
                    m_std = _RE_STD_DEV.search(line)
                    if ok:
                        icp_true_cnt += 1
                        if m_cnt:
                            icp_true_inliers.append(int(float(m_cnt.group(1))))
                        if m_rat:
                            icp_true_ratios.append(float(m_rat.group(1)))
                        if m_std:
                            icp_true_stds.append(float(m_std.group(1)))
                    else:
                        rec: Dict[str, Any] = {
                            "line": lineno,
                            "ts": _extract_hms(line),
                            "inlier_count": m_cnt.group(1) if m_cnt else "-",
                            "inlier_ratio": m_rat.group(1) if m_rat else "-",
                            "std_dev": m_std.group(1) if m_std else "-",
                            "raw_tail": _short_err_text(line),
                            "extra_err": "",
                        }
                        icp_false_samples.append(rec)
                        pending_icp_fail = (lineno, rec)

            # 5) response_status]:
            if "[response_status]:" in line or "[response_status] :" in line:
                m_rs = _RE_RESP_STATUS.search(line)
                if m_rs:
                    code = int(m_rs.group(1))
                    resp_counter[code] += 1
                    if code != 0:
                        if code not in resp_nonzero_first:
                            resp_nonzero_first[code] = (lineno, _extract_hms(line), lineno)
                        else:
                            fl, fts, _ = resp_nonzero_first[code]
                            resp_nonzero_first[code] = (fl, fts, lineno)

            # 6) 附近 ERROR
            if _is_error_line(line):
                key = _norm_err_key(line)
                b = error_buckets.setdefault(
                    key, {"count": 0, "first_line": lineno, "first_ts": _extract_hms(line), "text": _short_err_text(line)}
                )
                b["count"] += 1

    # 拼装紧凑摘要
    eff_enable = first_enable or pre_enable
    qcid_val = (eff_enable[2].get("qcid", "") if eff_enable else "")
    dev_val = str(task.get("target_device_id") or "")
    is_qc = _is_qc_device(dev_val, qcid_val)
    rd_thresh = 8.0 if is_qc else 4.0
    dev_type_label = "QC岸桥(门限<8m)" if is_qc else "通用设备(门限<4m)"

    lines: List[str] = [
        "【当前任务全量日志预提取摘要（已严格按任务行号区间全量扫描，常规排查直接使用，无需全文件grep）】",
        f"- 原文日志: {log_path}",
        f"- 扫描区间: [行 {begin_line}] (PRECISE PARKING {begin_seq} TIMES BEGIN) ~ [行 {end_line}]"
        + (f" (TIMES END @ [行 {seen_times_end_at}])" if seen_times_end_at else ""),
    ]

    # [1] 触发前 rd
    lines.append("")
    lines.append("### [1] 触发前剩余距离 (rd)")
    if pre10_rds:
        last_ln, last_ts, last_rd = pre10_rds[-1]
        min_rd = min(x[2] for x in pre10_rds)
        ok_str = "满足触发门限" if min_rd < rd_thresh else f"超出{dev_type_label}"
        lines.append(
            f"- 起点前10行命中 {len(pre10_rds)} 条 rd：最近值 rd={last_rd:.3f}m (@[行 {last_ln}] {last_ts})，"
            f"最小值={min_rd:.3f}m | 设备判定: {dev_type_label} -> {ok_str}"
        )
    elif pre50_rds:
        last_ln, last_ts, last_rd = pre50_rds[-1]
        ok_str = "满足触发门限" if last_rd < rd_thresh else f"超出{dev_type_label}"
        lines.append(
            f"- 起点前10行无 rd 打印；向前扩展至50行找到最近 rd={last_rd:.3f}m (@[行 {last_ln}] {last_ts}) "
            f"| 设备判定: {dev_type_label} -> {ok_str}"
        )
    else:
        lines.append(f"- 起点前50行内未找到 rd= 记录（设备参考: {dev_type_label}）")

    # [2] 开头 enable 行
    lines.append("")
    lines.append("### [2] 开头 enable 与任务基础字段核对")
    if eff_enable:
        eln, ets, ed = eff_enable
        tag = "任务起点后首行" if first_enable else "任务起点前10行兜底"
        lines.append(
            f"- {tag} TASKMGR (@[行 {eln}] {ets}): "
            f"enable={ed.get('enable', '-')}, arrival={ed.get('arrival', '-')}, "
            f"lane={ed.get('lane', '-')}, qcid={ed.get('qcid', '-') or '(空)'}, "
            f"reqId={ed.get('reqId', '-')}, con={ed.get('con', '-')}, blk={ed.get('blk', '-') or '(空)'}, mode={ed.get('mode', '-')}"
        )
    else:
        lines.append("- 本次任务区间内未找到 TASKMGR enable 行")

    # [3] 过程关键链路指标
    lines.append("")
    lines.append("### [3] 任务过程关键链路指标")
    # 3.1 雷达数据综合核查（时间同步 / 点云数量 / 雷达无数据或断流）
    lines.extend(_format_lidar_summary(lidar_stats, is_active_task=True))

    # 3.2 Init Value From
    if init_counter:
        parts = []
        for src, cnt in init_counter.most_common():
            samps = ", ".join(f"[行 {ln}]" for ln, _ in init_samples.get(src, [])[:3])
            note = "（首帧匹配成功）" if "predict" in src.lower() else ("（首帧匹配失败，需检查初值计算函数）" if "remain" in src.lower() else "")
            parts.append(f"{src} ×{cnt}{note} ({samps})")
        lines.append("- 初值来源(Init Value From): " + " | ".join(parts))
    else:
        lines.append("- 初值来源(Init Value From): 本次任务未打印")

    # 3.3 icp_score_result
    total_icp = icp_true_cnt + len(icp_false_samples)
    if total_icp > 0:
        icp_head = f"- ICP匹配评分(icp_score_result): true={icp_true_cnt}次, false={len(icp_false_samples)}次"
        if icp_true_inliers and icp_true_ratios and icp_true_stds:
            icp_head += (
                f" (正常帧参考: inlier_count=[{min(icp_true_inliers)}~{max(icp_true_inliers)}], "
                f"inlier_ratio=[{min(icp_true_ratios):.3f}~{max(icp_true_ratios):.3f}], "
                f"std_dev=[{min(icp_true_stds):.4f}~{max(icp_true_stds):.4f}])"
            )
        lines.append(icp_head)
        for rec in icp_false_samples[:6]:
            extra = f" | 后续报错: {rec['extra_err']}" if rec["extra_err"] else ""
            lines.append(
                f"  * false (@[行 {rec['line']}] {rec['ts']}): "
                f"inlier_count={rec['inlier_count']}, inlier_ratio={rec['inlier_ratio']}, std_dev={rec['std_dev']} | 原文: {rec['raw_tail']}{extra}"
            )
        if len(icp_false_samples) > 6:
            lines.append(f"  * ...(共 {len(icp_false_samples)} 次 false，已展示前 6 次)")
    else:
        lines.append("- ICP匹配评分(icp_score_result): 本次任务未打印")

    # 3.4 response_status
    if resp_counter:
        dist_s = ", ".join(
            f"{code}({_RESP_STATUS_MAP.get(code, '未知')})×{cnt}"
            for code, cnt in sorted(resp_counter.items())
        )
        lines.append(f"- 状态响应码(response_status]:): {dist_s}")
        for code, (fl, fts, ll) in sorted(resp_nonzero_first.items()):
            lines.append(
                f"  * 异常码 {code}({_RESP_STATUS_MAP.get(code, '未知')}): "
                f"首次@[行 {fl}] ({fts}), 末次@[行 {ll}], 共 {resp_counter[code]} 次"
            )
    else:
        lines.append("- 状态响应码(response_status]:): 本次任务未打印")

    # [4] 附近 ERROR 摘要
    lines.append("")
    lines.append("### [4] 任务区间及起点附近 ERROR 摘要（已去重）")
    if error_buckets:
        ordered = sorted(error_buckets.values(), key=lambda x: (-x["count"], x["first_line"]))
        for item in ordered[:8]:
            lines.append(
                f"- [行 {item['first_line']}] ({item['first_ts']}, 共{item['count']}次): {item['text']}"
            )
        if len(ordered) > 8:
            lines.append(f"- ...(另有 {len(ordered) - 8} 类低频 ERROR)")
    else:
        lines.append("- 本次任务区间内无 ERROR 日志")

    return "\n".join(lines)


def _analyze_time_window_branch(
    log_path: str,
    target_sec: Optional[int],
    target_label: str,
    reason_note: str,
) -> str:
    """分支 B：无精停任务次数 / 无 CSV / 提问时间不在任务起止范围内，按时间窗口或全文提取触发条件与 ERROR。"""
    window_half = 60  # 目标时间前后 ±60s
    rd_records: List[Tuple[int, str, float]] = []
    tm_states: List[Tuple[int, str, Dict[str, str]]] = []
    last_tm_sig: Optional[Tuple[str, ...]] = None
    tm_total = 0
    enable_vals: Counter = Counter()
    arrival_vals: Counter = Counter()
    lidar_stats = _new_lidar_stats()
    error_buckets: Dict[str, Dict[str, Any]] = {}
    matched_lines = 0
    first_hit_line = 0
    last_hit_line = 0
    current_sec: Optional[int] = None

    with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
        for lineno, line in enumerate(f, start=1):
            hms = _extract_hms(line)
            if hms:
                sec = _hms_to_sec(hms)
                if sec is not None:
                    current_sec = sec

            if target_sec is not None:
                if current_sec is None or abs(current_sec - target_sec) > window_half:
                    continue

            matched_lines += 1
            if first_hit_line == 0:
                first_hit_line = lineno
            last_hit_line = lineno

            if "rd =" in line or "rd=" in line:
                m_rd = _RE_RD.search(line)
                if m_rd:
                    rd_records.append((lineno, hms, float(m_rd.group(1))))

            if "TASKMGR:" in line and "[enable:" in line:
                tm_total += 1
                d = _parse_taskmgr_line(line)
                enable_vals[d.get("enable", "") or "(空)"] += 1
                arrival_vals[d.get("arrival", "") or "(空)"] += 1
                sig = (
                    d.get("enable", ""),
                    d.get("arrival", ""),
                    d.get("lane", ""),
                    d.get("qcid", ""),
                    d.get("reqId", ""),
                    d.get("con", ""),
                )
                if sig != last_tm_sig:
                    last_tm_sig = sig
                    if len(tm_states) < 10:
                        tm_states.append((lineno, hms, d))

            _feed_lidar_line(lidar_stats, lineno, line, hms)

            if _is_error_line(line):
                key = _norm_err_key(line)
                b = error_buckets.setdefault(
                    key, {"count": 0, "first_line": lineno, "first_ts": hms, "text": _short_err_text(line)}
                )
                b["count"] += 1

    scope_desc = (
        f"目标时间 {target_label} 前后 ±1 分钟（命中 {matched_lines} 行，[行 {first_hit_line}]~[行 {last_hit_line}]）"
        if target_sec is not None and matched_lines > 0
        else (f"目标时间 {target_label} 前后 ±1 分钟未命中任何日志行" if target_sec is not None else f"整份日志全量扫描（共 {matched_lines} 行）")
    )

    lines: List[str] = [
        "【原文日志未触发/时间段预提取摘要（分支B：直接核对触发条件与附近ERROR）】",
        f"- 触发分支原因: {reason_note}",
        f"- 原文日志: {log_path}",
        f"- 扫描范围: {scope_desc}",
        "",
        "### [1] 触发前剩余距离 (rd) 核对",
    ]

    if rd_records:
        min_item = min(rd_records, key=lambda x: x[2])
        first_item, last_item = rd_records[0], rd_records[-1]
        lines.append(
            f"- 共 {len(rd_records)} 条 rd 记录：最小 rd={min_item[2]:.3f}m (@[行 {min_item[0]}] {min_item[1]})，"
            f"首条={first_item[2]:.3f}m (@[行 {first_item[0]}]) -> 末条={last_item[2]:.3f}m (@[行 {last_item[0]}])"
        )
    else:
        lines.append("- 该范围内未出现 rd= 记录")

    lines.append("")
    lines.append("### [2] TASKMGR 触发与设备到位信号核对")
    if tm_states:
        en_s = ", ".join(f"{k}×{v}" for k, v in enable_vals.most_common())
        ar_s = ", ".join(f"{k}×{v}" for k, v in arrival_vals.most_common())
        flags = []
        if arrival_vals.get("1", 0) == 0:
            flags.append("【设备到位信号缺失(arrival始终非1)】")
        if enable_vals.get("1", 0) == 0:
            flags.append("【精停使能未触发(enable始终非1)】")
        flag_txt = (" -> " + " ".join(flags)) if flags else ""
        lines.append(f"- 窗口统计(共 {tm_total} 条): enable={{{en_s}}}, arrival={{{ar_s}}}{flag_txt}")
        for ln, ts, d in tm_states:
            lines.append(
                f"- [行 {ln}] ({ts}): enable={d.get('enable', '-')}, arrival={d.get('arrival', '-')}, "
                f"lane={d.get('lane', '-')}, qcid={d.get('qcid', '-') or '(空)'}, "
                f"reqId={d.get('reqId', '-')}, con={d.get('con', '-')}, blk={d.get('blk', '-') or '(空)'}, mode={d.get('mode', '-')}"
            )
    else:
        lines.append("- 该范围内未出现 TASKMGR enable 行")

    lines.append("")
    lines.append("### [3] 该时间段雷达数据核查")
    lines.extend(_format_lidar_summary(lidar_stats, is_active_task=False))

    lines.append("")
    lines.append("### [4] 该时间段附近 ERROR 摘要（已去重）")
    if error_buckets:
        ordered = sorted(error_buckets.values(), key=lambda x: (-x["count"], x["first_line"]))
        for item in ordered[:10]:
            lines.append(
                f"- [行 {item['first_line']}] ({item['first_ts']}, 共{item['count']}次): {item['text']}"
            )
        if len(ordered) > 10:
            lines.append(f"- ...(另有 {len(ordered) - 10} 类低频 ERROR)")
    else:
        lines.append("- 该范围内无 ERROR 日志")

    return "\n".join(lines)


def build_log_summary_text(question: str, context: Dict[str, Any]) -> str:
    """
    根据当前任务现场与用户提问，自动选择分支 A（任务区间全量提取）或分支 B（时间段/未触发提取），
    生成紧凑、带 [行 xxx] 坐标的原文日志摘要注入 Prompt。
    """
    q_sec, q_label = _extract_question_target_sec(question)
    target_hour = (q_sec // 3600) if q_sec is not None else None
    log_path = _resolve_log_path(context, target_hour=target_hour)
    if not log_path:
        return ""

    has_csv = bool(context.get("has_csv", True))
    task = context.get("current_task") if isinstance(context.get("current_task"), dict) else None
    next_task_line = int(context.get("next_task_line_num") or 0)

    # 判断用户提问中指定的时间是否落在当前任务起止范围之外
    time_outside_task = False
    if task and q_sec is not None:
        b_sec = _parse_task_time_sec(task.get("task_begin_time"))
        e_sec = _parse_task_time_sec(task.get("task_end_time"))
        if b_sec is not None and e_sec is not None:
            if q_sec < b_sec - 60 or q_sec > e_sec + 60:
                time_outside_task = True

    raw_log_ctx = context.get("raw_log") or {}
    anchor_hint = 0
    if raw_log_ctx.get("log_path") and os.path.realpath(str(raw_log_ctx.get("log_path"))) == os.path.realpath(log_path):
        anchor_hint = int(raw_log_ctx.get("anchor_line") or 0)

    # 分支 A：有 CSV + 已选中任务 + 提问时间未超出任务范围 -> 尝试按任务 TIMES BEGIN 精准提取
    if has_csv and task and not time_outside_task:
        summary = _analyze_task_branch(log_path, task, next_task_line, anchor_hint=anchor_hint)
        if summary:
            return summary

    # 分支 B：无 CSV / 无选中任务 / 无 TIMES BEGIN / 提问时间不在任务起止范围内
    if time_outside_task:
        reason = f"提问时间 {q_label} 不在当前选中任务起止时间范围内"
    elif not has_csv:
        reason = "当前为无 CSV 模式（无标准精停任务次数）"
    elif not task:
        reason = "尚未选中具体精停任务"
    else:
        reason = "当前日志中未找到对应的 TIMES BEGIN 精停任务起点"

    return _analyze_time_window_branch(log_path, q_sec, q_label, reason)
