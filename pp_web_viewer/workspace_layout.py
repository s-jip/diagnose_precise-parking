import csv
import os
import re
import shutil
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, Optional

APP_ROOT = Path(__file__).resolve().parent
WORKSPACE_DIR = APP_ROOT / "workspace"
TMP_STAGING_ROOT = WORKSPACE_DIR / "_tmp"

# 常见中文项目名到标准项目简称的兜底映射（可按团队项目随时补充）
PROJECT_ALIAS_MAP = {
    "小洋北": "XYB",
    "aiv-小洋北": "XYB",
    "aiv_小洋北": "XYB",
}


def sanitize_segment(value: str, fallback: str) -> str:
    s = (value or "").strip()
    s = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", s)
    s = re.sub(r"\s+", "_", s)
    s = s.strip("._ ")
    return s or fallback


def normalize_jira_code(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    m = re.search(r"([A-Za-z]{2,10}-\d{2,10})", s)
    if m:
        return m.group(1).upper()
    if s.isdigit():
        return f"HH-{s}"
    return sanitize_segment(s, "")


def _normalize_date(text: str) -> str:
    if not text:
        return ""
    m = re.search(r"(20\d{2})[-_/.](\d{2})[-_/.](\d{2})", text)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    m8 = re.search(r"(20\d{2})(\d{2})(\d{2})", text)
    if m8:
        return f"{m8.group(1)}-{m8.group(2)}-{m8.group(3)}"
    return ""


def _extract_from_csv(root_dir: Path) -> Dict[str, str]:
    info: Dict[str, str] = {}
    csv_files = list(root_dir.rglob("uto_precise_parking_all_logs_statistics.csv"))
    if not csv_files:
        return info
    try:
        with open(str(csv_files[0]), "r", encoding="utf-8-sig", errors="replace") as f:
            reader = csv.DictReader(f)
            for row in reader:
                if not info.get("project_name") and (row.get("project_name") or "").strip():
                    info["project_name"] = row["project_name"].strip()
                if not info.get("vehicle") and (row.get("license_plate") or "").strip():
                    info["vehicle"] = row["license_plate"].strip()
                if not info.get("date"):
                    d = _normalize_date(row.get("task_begin_time") or row.get("task_end_time") or "")
                    if d:
                        info["date"] = d
                if info.get("project_name") and info.get("vehicle") and info.get("date"):
                    break
    except Exception:
        pass
    return info


_RE_LOG_PROJECT = [
    re.compile(r"(?i)\[Project\s+Param\]\s*project_name\s*[:=]\s*[\"'\[]?\s*([A-Za-z0-9_\-]{2,32})"),
    re.compile(r"(?i)(?<![A-Za-z0-9_])project_name\s*[\]:=\s]+\[?[\"']?\s*([A-Za-z0-9_\-]{2,32})"),
    re.compile(r"(?i)(?<![A-Za-z0-9_])project\s*[\]:=]+\s*\[?[\"']?\s*([A-Za-z0-9_\-]{2,32})"),
]
_RE_LOG_VEHICLE = [
    re.compile(r"(?i)\[Project\s+Param\]\s*license_plate\s*[:=]\s*[\"'\[]?\s*([A-Za-z0-9_\-]+)"),
    re.compile(r"(?i)\[Mechanical\s+Info\]\s*vehicle_id\s*[:=]\s*[\"'\[]?\s*([A-Za-z0-9_\-]+)"),
    re.compile(r"(?i)(?<![A-Za-z0-9_])(?:license_plate|vehicle_id|car_id)\s*[\]:=\s]+\[?[\"']?\s*([A-Za-z0-9_\-]{1,24})"),
]
_INVALID_META_TOKENS = {
    "not", "null", "none", "nan", "true", "false", "config", "param",
    "read", "name", "unknown", "dir", "path", "file", "info", "id",
}


def _extract_from_raw_logs(root_dir: Path) -> Dict[str, str]:
    info: Dict[str, str] = {}
    pp_logs = []
    other_logs = []
    try:
        for p in sorted(root_dir.rglob("*.log")):
            try:
                if not p.is_file() or p.stat().st_size == 0:
                    continue
            except OSError:
                continue
            if "uto_precise_parking" in p.name.lower():
                pp_logs.append(p)
            else:
                other_logs.append(p)
    except Exception:
        return info

    for log_path in (pp_logs + other_logs)[:12]:
        if info.get("project_name") and info.get("vehicle") and info.get("date"):
            break
        try:
            with open(str(log_path), "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    low = line.lower()
                    if not info.get("project_name") and "project" in low:
                        for pat in _RE_LOG_PROJECT:
                            m = pat.search(line)
                            if m and m.group(1).lower() not in _INVALID_META_TOKENS:
                                info["project_name"] = m.group(1)
                                break
                    if not info.get("vehicle") and ("license_plate" in low or "vehicle_id" in low or "car_id" in low):
                        for pat in _RE_LOG_VEHICLE:
                            m = pat.search(line)
                            if m and m.group(1).lower() not in _INVALID_META_TOKENS:
                                info["vehicle"] = m.group(1)
                                break
                    if not info.get("date"):
                        d = _normalize_date(line)
                        if d:
                            info["date"] = d
                    if info.get("project_name") and info.get("vehicle") and info.get("date"):
                        break
        except OSError:
            continue
    return info


def _extract_from_files_and_hints(root_dir: Path, hints: str) -> Dict[str, str]:
    info: Dict[str, str] = {}
    sample_names = [hints]
    try:
        for idx, p in enumerate(root_dir.rglob("*")):
            if idx >= 400:
                break
            sample_names.append(p.name)
    except Exception:
        pass

    joined = "\n".join(s for s in sample_names if s)

    # 1. 项目简称（如 AIVXYB / XYB-5807_2026_12_07）
    m_proj = re.search(r"(?:^|[/\\_\s=&%])AIV([A-Z]{2,8})(?:[/\\_\s&%]|$)", joined)
    if not m_proj:
        m_proj = re.search(r"(?:^|[/\\_\s=&%])([A-Z]{2,8})-\d{4}_20\d{2}", joined)
    if m_proj:
        info["project_name"] = m_proj.group(1).upper()

    # 2. 车号（优先匹配点云文件名里的 4 位车号，如 pcd_8207_，其次匹配 [8207] 或 -8207_5807）
    m_veh = re.search(r"pcd_(\d{4})_", joined, re.IGNORECASE)
    if not m_veh:
        m_veh = re.search(r"\[(\d{4})\]", joined)
    if not m_veh:
        m_veh = re.search(r"-(\d{4})_\d{4}", joined)
    if m_veh:
        info["vehicle"] = m_veh.group(1)

    # 3. 日期（优先匹配 2026-12-07 / 2026_12_07）
    d = _normalize_date(joined)
    if d:
        info["date"] = d

    # 4. 问题单号（如果手动上传的文件名里带了 HH-257699 也能自动识别）
    m_jid = re.search(r"(?<![A-Za-z0-9])(HH-\d{4,10})(?!\d)", joined, re.IGNORECASE)
    if m_jid:
        info["jira_id"] = m_jid.group(1).upper()

    return info


def _resolve_project_name(raw_project: str, detected_project: str) -> str:
    if detected_project:
        return sanitize_segment(detected_project, "unknown_project")
    rp = (raw_project or "").strip()
    if rp:
        low = rp.lower()
        for k, v in PROJECT_ALIAS_MAP.items():
            if k in low:
                return v
        return sanitize_segment(rp, "unknown_project")
    return "unknown_project"


def _resolve_vehicle(raw_vehicle: str, detected_vehicle: str) -> str:
    if detected_vehicle:
        return sanitize_segment(detected_vehicle, "unknown_vehicle")
    rv = (raw_vehicle or "").strip()
    if rv:
        m = re.search(r"-(\d{4})(?:_|$)", rv)
        if m:
            return m.group(1)
        return sanitize_segment(rv, "unknown_vehicle")
    return "unknown_vehicle"


def create_staging_dir(prefix: str = "job") -> Path:
    """在 workspace/_tmp/ 下创建临时目录用于下载或上传解压。"""
    TMP_STAGING_ROOT.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y%m%d_%H%M%S")
    rand = os.urandom(3).hex()
    d = TMP_STAGING_ROOT / f"{prefix}_{ts}_{rand}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def finalize_workspace_dir(
    staging_dir: Path,
    project_name: str = "",
    vehicle: str = "",
    date_str: str = "",
    jira_id: str = "",
    extra_hints: str = "",
) -> Dict[str, Any]:
    """
    统一归档入口：将 staging_dir 移动至 workspace/项目名称/车号/日期/问题单号。
    若同路径已存在（例如同单号下载了多个日志包），自动追加时间戳后缀避免覆盖。
    """
    decoded_hints = urllib.parse.unquote(extra_hints or "")
    csv_meta = _extract_from_csv(staging_dir)
    log_meta = _extract_from_raw_logs(staging_dir)
    file_meta = _extract_from_files_and_hints(staging_dir, decoded_hints)

    final_project = _resolve_project_name(
        raw_project=project_name,
        detected_project=csv_meta.get("project_name") or log_meta.get("project_name") or file_meta.get("project_name") or "",
    )
    final_vehicle = _resolve_vehicle(
        raw_vehicle=vehicle,
        detected_vehicle=csv_meta.get("vehicle") or log_meta.get("vehicle") or file_meta.get("vehicle") or "",
    )
    final_date = (
        _normalize_date(date_str)
        or csv_meta.get("date")
        or log_meta.get("date")
        or file_meta.get("date")
        or "unknown_date"
    )

    norm_jid = normalize_jira_code(jira_id) or normalize_jira_code(file_meta.get("jira_id", ""))
    final_jira = norm_jid if norm_jid else f"manual_{time.strftime('%H%M%S')}"

    parent_dir = WORKSPACE_DIR / final_project / final_vehicle / final_date
    parent_dir.mkdir(parents=True, exist_ok=True)

    target_dir = parent_dir / final_jira
    if target_dir.exists():
        # 同单号再次拉取不同日志包（如同时下 a1 和 b1）时，追加时分秒防止覆盖
        target_dir = parent_dir / f"{final_jira}_{time.strftime('%H%M%S')}"
        idx = 2
        while target_dir.exists():
            target_dir = parent_dir / f"{final_jira}_{time.strftime('%H%M%S')}_{idx}"
            idx += 1

    # Python 3.8 下 shutil.move 必须传 str
    shutil.move(str(staging_dir), str(target_dir))

    return {
        "log_dir": str(target_dir),
        "project_name": final_project,
        "vehicle": final_vehicle,
        "date": final_date,
        "jira_id": target_dir.name,
    }