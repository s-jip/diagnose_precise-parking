#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import glob
import json
import os
import shlex
import shutil
import subprocess
import traceback
import zipfile
from datetime import datetime
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd
from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from pcd_utils import find_pcd_files_for_task, load_pcd_xyz
import tarfile

import re
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple
import bisect
from array import array

from fastapi import Form
from workspace_layout import create_staging_dir, finalize_workspace_dir

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
WORKSPACE_DIR = os.path.join(BASE_DIR, "workspace")
os.makedirs(WORKSPACE_DIR, exist_ok=True)

app = FastAPI(title="精停日志与点云可视化平台")
app.mount("/static", StaticFiles(directory=os.path.join(BASE_DIR, "static")), name="static")

try:
    from ai_agent.router import router as ai_agent_router
    app.include_router(ai_agent_router)
except Exception as _ai_err:
    print(f"[AI Agent] 模块未加载: {_ai_err}")


try:
    from jira_fetcher.router import router as jira_fetcher_router
    app.include_router(jira_fetcher_router)
except Exception as _jira_err:
    print(f"[Jira Fetcher] 模块未加载: {_jira_err}")


try:
    from db3_viewer.router import router as db3_viewer_router
    app.include_router(db3_viewer_router)
except Exception as _db3_err:
    print(f"[DB3 Viewer] 模块未加载: {_db3_err}")


class LoadRequest(BaseModel):
    log_dir: str
    tool_dir: str = ""
    project_name: str = ""
    force_reparse: bool = False
    jira_id: Optional[str] = None

def _clean_val(v: Any) -> Any:
    """将 numpy/pandas 类型及 NaN/Inf 转为合法 JSON 值"""
    if v is None:
        return None
    if isinstance(v, (float, np.floating)):
        if pd.isna(v) or not np.isfinite(v):
            return None
        return float(v)
    if isinstance(v, (np.integer,)):
        return int(v)
    if isinstance(v, (np.bool_,)):
        return bool(v)
    if pd.isna(v):
        return None
    return v


def _unzip_all(target_dir: str) -> List[str]:
    """递归解压目录下所有 .zip / .tar.gz / .tgz / .tar；位于 workspace 内的压缩包解压后自动删除以防重复解析"""
    extracted = []
    delete_after = _is_subpath(target_dir, WORKSPACE_DIR)

    for _ in range(5):
        found_any = False
        for root, _, files in os.walk(target_dir):
            for fname in list(files):
                low = fname.lower()
                fpath = os.path.join(root, fname)
                if not os.path.isfile(fpath):
                    continue
                if low.endswith(".zip"):
                    out_dir = os.path.join(root, os.path.splitext(fname)[0])
                    if not delete_after and os.path.exists(out_dir) and os.listdir(out_dir):
                        continue
                    os.makedirs(out_dir, exist_ok=True)
                    with zipfile.ZipFile(fpath, "r") as zf:
                        zf.extractall(out_dir)
                    if delete_after:
                        try:
                            os.remove(fpath)
                        except OSError:
                            pass
                    extracted.append(fpath)
                    found_any = True
                elif low.endswith((".tar.gz", ".tgz", ".tar")):
                    stem = fname[:-7] if low.endswith(".tar.gz") else os.path.splitext(fname)[0]
                    out_dir = os.path.join(root, stem)
                    if not delete_after and os.path.exists(out_dir) and os.listdir(out_dir):
                        continue
                    os.makedirs(out_dir, exist_ok=True)
                    mode = "r:gz" if low.endswith((".tar.gz", ".tgz")) else "r:"
                    with tarfile.open(fpath, mode) as tf:
                        tf.extractall(out_dir)
                    if delete_after:
                        try:
                            os.remove(fpath)
                        except OSError:
                            pass
                    extracted.append(fpath)
                    found_any = True
        if not found_any:
            break
    return extracted


_RE_DIR_SAFE = re.compile(r"[^\w\-.]+")
_RE_META_PROJECT = [
    re.compile(r"(?i)\[Project\s+Param\]\s*project_name\s*[:=]\s*[\"'\[]?\s*([A-Za-z0-9_\-]{2,32})"),
    re.compile(r"(?i)(?<![A-Za-z0-9_])project_name\s*[\]:=\s]+\[?[\"']?\s*([A-Za-z0-9_\-]{2,32})"),
    re.compile(r"(?i)(?<![A-Za-z0-9_])project\s*[\]:=]+\s*\[?[\"']?\s*([A-Za-z0-9_\-]{2,32})"),
]
_RE_META_LICENSE_PLATE = [
    re.compile(r"(?i)\[Project\s+Param\]\s*license_plate\s*[:=]\s*[\"'\[]?\s*([A-Za-z0-9_\-]+)"),
    re.compile(r"(?i)(?<![A-Za-z0-9_])license_plate\s*[\]:=\s]+\[?[\"']?\s*([A-Za-z0-9_\-]{1,24})"),
]
_RE_META_DATE_SEP = re.compile(r"(?<!\d)(20\d{2})[-_/.](\d{2})[-_/.](\d{2})(?!\d)")
_RE_META_DATE_COMPACT = re.compile(r"(?<!\d)(20\d{2})(\d{2})(\d{2})(?!\d)")
_RE_META_JIRA_ID = re.compile(r"(?<![A-Za-z0-9])(HH-\d{4,10})(?!\d)", re.IGNORECASE)


def _is_subpath(child_path: str, parent_path: str) -> bool:
    try:
        return os.path.commonpath([os.path.abspath(child_path), os.path.abspath(parent_path)]) == os.path.abspath(parent_path)
    except ValueError:
        return False


def _sanitize_dir_part(val: Optional[str], default: str) -> str:
    if not val:
        return default
    s = str(val).strip()
    if s.endswith(".0") and s[:-2].isdigit():
        s = s[:-2]
    if not s or s.lower() in (
        "nan", "none", "null", "unknown", "unknown_project", "unknown_vehicle",
        "unknown_car", "unknown_date", "-", "not", "config", "param", "read",
    ):
        return default
    s = _RE_DIR_SAFE.sub("_", s).strip("._-")
    return s or default


def _norm_date_ymd(raw: str) -> Optional[str]:
    if not raw:
        return None
    m1 = _RE_META_DATE_SEP.search(raw)
    if m1:
        y, mo, d = m1.group(1), m1.group(2), m1.group(3)
        if 1 <= int(mo) <= 12 and 1 <= int(d) <= 31:
            return f"{y}-{mo}-{d}"
    m2 = _RE_META_DATE_COMPACT.search(raw)
    if m2:
        y, mo, d = m2.group(1), m2.group(2), m2.group(3)
        if 1 <= int(mo) <= 12 and 1 <= int(d) <= 31:
            return f"{y}-{mo}-{d}"
    return None


def _extract_upload_metadata(target_dir: str) -> Dict[str, Optional[str]]:
    """
    自动从解压后的目录中提取：项目名称 (project_name)、车号 (license_plate)、日志日期 (log_date)
    车号严格仅取自：统计 CSV 的 license_plate 列 -> 原文 .log 的 license_plate 字段。
    """
    project_name: Optional[str] = None
    license_plate: Optional[str] = None
    log_date: Optional[str] = None

    # 1. 若已有统计 CSV（含子目录），优先直接读取
    csv_candidates: List[str] = []
    root_csv = os.path.join(target_dir, "uto_precise_parking_all_logs_statistics.csv")
    if os.path.isfile(root_csv):
        csv_candidates.append(root_csv)
    else:
        for cur_root, _, files in os.walk(target_dir):
            if "uto_precise_parking_all_logs_statistics.csv" in files:
                csv_candidates.append(os.path.join(cur_root, "uto_precise_parking_all_logs_statistics.csv"))
                break

    if csv_candidates:
        try:
            df = pd.read_csv(csv_candidates[0], nrows=30)
            if "project_name" in df.columns:
                vals = [str(v).strip() for v in df["project_name"].dropna().tolist() if str(v).strip()]
                if vals:
                    project_name = vals[0]
            if "license_plate" in df.columns:
                vals = [str(v).strip() for v in df["license_plate"].dropna().tolist() if str(v).strip()]
                if vals:
                    license_plate = vals[0]
            for col in ("task_begin_time", "task_end_time"):
                if col in df.columns and not log_date:
                    for v in df[col].dropna().tolist():
                        dt = _norm_date_ymd(str(v))
                        if dt:
                            log_date = dt
                            break
        except Exception:
            pass

    # 2. 收集日志文件与文件名线索（文件名不再参与车号提取）
    pp_logs: List[str] = []
    other_logs: List[str] = []
    all_names: List[str] = []
    for cur_root, _, files in os.walk(target_dir):
        rel_root = os.path.relpath(cur_root, target_dir)
        if rel_root != ".":
            all_names.append(rel_root)
        for fname in sorted(files):
            all_names.append(fname)
            low = fname.lower()
            fpath = os.path.join(cur_root, fname)
            if low.endswith(".log"):
                try:
                    if os.path.getsize(fpath) == 0:
                        continue
                except OSError:
                    continue
                if "uto_precise_parking" in low:
                    pp_logs.append(fpath)
                else:
                    other_logs.append(fpath)
            if not project_name:
                m_pt = _RE_PCD_PROTOTXT_META.search(fname)
                if m_pt:
                    project_name = m_pt.group(1)
            if not log_date and "uto_precise_parking" in low:
                dt = _norm_date_ymd(fname)
                if dt:
                    log_date = dt

    # 3. 扫描原文日志提取项目名、license_plate 与日期
    invalid_tokens = {
        "not", "null", "none", "nan", "true", "false", "config", "param",
        "read", "name", "unknown", "dir", "path", "file", "info", "id",
    }
    for lpath in (pp_logs + other_logs)[:12]:
        if project_name and license_plate and log_date:
            break
        try:
            with open(lpath, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    low_line = line.lower()
                    if not project_name and "project" in low_line:
                        for pat in _RE_META_PROJECT:
                            m = pat.search(line)
                            if m and m.group(1).lower() not in invalid_tokens:
                                project_name = m.group(1)
                                break
                    if not license_plate and "license_plate" in low_line:
                        for pat in _RE_META_LICENSE_PLATE:
                            m = pat.search(line)
                            if m and m.group(1).lower() not in invalid_tokens:
                                license_plate = m.group(1)
                                break
                    if not log_date:
                        dt = _norm_date_ymd(line)
                        if dt:
                            log_date = dt
                    if project_name and license_plate and log_date:
                        break
        except OSError:
            continue

    # 4. 目录/文件名仅兜底日期与单号，不兜底车号
    for name in all_names:
        if not log_date:
            dt = _norm_date_ymd(name)
            if dt:
                log_date = dt

    jira_id: Optional[str] = None
    for name in all_names:
        m_jid = _RE_META_JIRA_ID.search(name)
        if m_jid:
            jira_id = m_jid.group(1).upper()
            break

    return {
        "project_name": project_name,
        "license_plate": license_plate,
        "log_date": log_date,
        "jira_id": jira_id,
    }


def _normalize_jira_part(raw: Optional[str]) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    m = re.search(r"([A-Za-z]{2,10}-\d{2,10})", s)
    if m:
        return m.group(1).upper()
    if s.isdigit():
        return f"HH-{s}"
    return _sanitize_dir_part(s, "")


def _build_organized_workspace_dir(
    project_name: Optional[str],
    license_plate: Optional[str],
    log_date: Optional[str],
    jira_id: Optional[str] = None,
) -> Tuple[str, Dict[str, str]]:
    """
    统一归档规则：./workspace/<项目名称>/<车号>/<日志日期>/<问题单号>/
    日期严格取问题单/日志日期；解析前拿不到日期时暂放 unknown_date，绝不使用上传当天日期。
    """
    proj = _sanitize_dir_part(project_name, "unknown_project")
    plate = _sanitize_dir_part(license_plate, "unknown_vehicle")
    date_part = _sanitize_dir_part(log_date, "unknown_date")
    jira_part = _normalize_jira_part(jira_id) or f"manual_{datetime.now().strftime('%H%M%S')}"

    parent_dir = os.path.join(os.path.abspath(WORKSPACE_DIR), proj, plate, date_part)
    candidate = os.path.join(parent_dir, jira_part)
    if os.path.exists(candidate):
        ts_suffix = datetime.now().strftime("%H%M%S")
        candidate = os.path.join(parent_dir, f"{jira_part}_{ts_suffix}")
        suffix = 2
        while os.path.exists(candidate):
            candidate = os.path.join(parent_dir, f"{jira_part}_{ts_suffix}_{suffix}")
            suffix += 1

    return candidate, {
        "project_name": proj,
        "license_plate": plate,
        "log_date": date_part,
        "jira_id": os.path.basename(candidate),
    }


def _cleanup_empty_ws_parents(dir_path: str) -> None:
    """搬迁后自动清理 workspace 下留空的旧中间目录"""
    abs_ws = os.path.abspath(WORKSPACE_DIR)
    cur = os.path.dirname(os.path.abspath(dir_path))
    while cur != abs_ws and _is_subpath(cur, abs_ws):
        try:
            if not os.listdir(cur):
                os.rmdir(cur)
            else:
                break
        except OSError:
            break
        cur = os.path.dirname(cur)


def _clean_old_parse_outputs(abs_log_dir: str) -> None:
    """强制重新解析前仅清理旧的统计 CSV 与无 CSV 标记，绝不删除任何日志文件或目录"""
    for fname in ("uto_precise_parking_all_logs_statistics.csv", ".pp_parsed_no_csv"):
        p = os.path.join(abs_log_dir, fname)
        if os.path.isfile(p):
            try:
                os.remove(p)
            except OSError:
                pass

    for root, dirs, files in os.walk(abs_log_dir):
        has_raw_pp_log = any(
            f.lower().endswith(".log") and "uto_precise_parking" in f.lower() and not f.startswith("merged_")
            for f in files
        )
        if not has_raw_pp_log:
            continue
        for f in list(files):
            if f.startswith("merged_uto_precise_parking") or f in (
                ".pp_all_hours_timeline.txt",
                ".pp_all_hours_timeline.meta.json",
            ):
                try:
                    os.remove(os.path.join(root, f))
                except OSError:
                    pass
        for d in list(dirs):
            if d.startswith("merged_uto_precise_parking"):
                shutil.rmtree(os.path.join(root, d), ignore_errors=True)
                dirs.remove(d)


def _deduplicate_tasks_df(df: pd.DataFrame) -> pd.DataFrame:
    """按 (task_seq, task_begin_time, task_end_time) 去重，优先保留元信息完整且来自 merged_ 日志的记录"""
    if df.empty or "task_seq" not in df.columns:
        return df

    def _norm(v: Any) -> str:
        if v is None or pd.isna(v):
            return ""
        s = str(v).strip()
        return "" if s.lower() in ("nan", "none", "null") else s

    meta_cols = [c for c in ("software_version", "project_name", "license_plate", "target_device_id", "work_status") if c in df.columns]
    best_by_key: Dict[Tuple[str, ...], Tuple[Tuple[int, int, int], int]] = {}
    keep_order: List[Tuple[str, ...]] = []

    for idx, row in df.iterrows():
        seq_s = _norm(row.get("task_seq"))
        begin_s = _norm(row.get("task_begin_time"))
        end_s = _norm(row.get("task_end_time"))
        if begin_s:
            key = (seq_s, begin_s, end_s)
        else:
            key = (seq_s, _norm(row.get("task_line_num")), os.path.basename(_norm(row.get("log_path"))))

        meta_score = sum(1 for c in meta_cols if _norm(row.get(c)))
        is_merged = 1 if "merged_" in os.path.basename(_norm(row.get("log_path"))).lower() else 0
        score = (meta_score, is_merged, -int(idx))

        if key not in best_by_key:
            best_by_key[key] = (score, idx)
            keep_order.append(key)
        elif score > best_by_key[key][0]:
            best_by_key[key] = (score, idx)

    return df.loc[[best_by_key[k][1] for k in keep_order]].reset_index(drop=True)


def _fill_missing_pkg_meta(df: pd.DataFrame, abs_log_dir: str) -> pd.DataFrame:
    """
    补齐同日志包内因整点日志切分缺失的车辆级公共字段（project_name / license_plate / software_version）：
    1. 优先用同一 CSV 内相邻非空任务前向/后向补全（ffill -> bfill）；
    2. 若整张表均缺失，再从 workspace/<项目>/<车号>/... 目录名兜底补齐。
    """
    if df.empty:
        return df

    df = df.copy()

    def _is_blank(v: Any) -> bool:
        if v is None or pd.isna(v):
            return True
        s = str(v).strip()
        return (not s) or s.lower() in ("nan", "none", "null", "-")

    dir_fallback: Dict[str, str] = {}
    abs_ws = os.path.abspath(WORKSPACE_DIR)
    abs_dir = os.path.abspath(abs_log_dir)
    if _is_subpath(abs_dir, abs_ws) and abs_dir != abs_ws:
        rel_parts = os.path.relpath(abs_dir, abs_ws).split(os.sep)
        if len(rel_parts) >= 2:
            if rel_parts[0] and rel_parts[0] != "unknown_project":
                dir_fallback["project_name"] = rel_parts[0]
            if rel_parts[1] and rel_parts[1] not in ("unknown_vehicle", "unknown_car"):
                dir_fallback["license_plate"] = rel_parts[1]

    for col in ("project_name", "license_plate", "software_version"):
        if col not in df.columns:
            continue
        cleaned = df[col].apply(lambda v: np.nan if _is_blank(v) else v)
        filled = cleaned.ffill().bfill()
        if filled.isna().all() and col in dir_fallback:
            filled = filled.fillna(dir_fallback[col])
        df[col] = filled

    return df


def _relocate_dir_and_fix_csv(old_dir: str, new_dir: str) -> str:
    """将目录搬迁至最终路径，并同步更新统计 CSV 内记录的旧路径前缀"""
    old_abs = os.path.abspath(old_dir)
    new_abs = os.path.abspath(new_dir)
    if old_abs == new_abs:
        return old_abs

    os.makedirs(os.path.dirname(new_abs), exist_ok=True)
    shutil.move(old_abs, new_abs)
    _cleanup_empty_ws_parents(old_abs)

    csv_path = os.path.join(new_abs, "uto_precise_parking_all_logs_statistics.csv")
    if os.path.isfile(csv_path):
        try:
            with open(csv_path, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()
            if old_abs in content:
                with open(csv_path, "w", encoding="utf-8") as f:
                    f.write(content.replace(old_abs, new_abs))
        except OSError:
            pass

    return new_abs


def _maybe_relocate_unknown_ws_dir(
    abs_log_dir: str,
    project_name: Optional[str],
    license_plate: Optional[str],
    log_date: Optional[str],
) -> str:
    """若目录位于 workspace 且仍含 unknown_*，且本次提取到了真实字段，则自动归位至标准 4 级目录"""
    abs_ws = os.path.abspath(WORKSPACE_DIR)
    abs_dir = os.path.abspath(abs_log_dir)
    if not _is_subpath(abs_dir, abs_ws) or abs_dir == abs_ws:
        return abs_dir

    rel_parts = os.path.relpath(abs_dir, abs_ws).split(os.sep)
    if len(rel_parts) < 4:
        return abs_dir

    old_proj, old_plate, old_date, existing_jira = rel_parts[0], rel_parts[1], rel_parts[2], rel_parts[3]
    unknown_set = {"unknown_project", "unknown_vehicle", "unknown_car", "unknown_date"}
    if not any(p in unknown_set for p in (old_proj, old_plate, old_date)):
        return abs_dir

    new_proj = _sanitize_dir_part(project_name, "unknown_project") if old_proj == "unknown_project" else old_proj
    new_plate = _sanitize_dir_part(license_plate, "unknown_vehicle") if old_plate in ("unknown_vehicle", "unknown_car") else old_plate
    norm_d = _norm_date_ymd(log_date or "") if old_date == "unknown_date" else old_date
    new_date = _sanitize_dir_part(norm_d, "unknown_date") if old_date == "unknown_date" else old_date

    # 没有任何一个 unknown_* 字段得到实际补全，跳过搬迁防止自身撞名加后缀
    if (new_proj, new_plate, new_date) == (old_proj, old_plate, old_date):
        return abs_dir

    new_dir, _ = _build_organized_workspace_dir(new_proj, new_plate, new_date, existing_jira)
    if os.path.abspath(new_dir) == abs_dir:
        return abs_dir
    return _relocate_dir_and_fix_csv(abs_dir, new_dir)


def _resolve_jira_id_for_dir(abs_log_dir: str) -> str:
    """
    优先读取目录下 .jira_meta.json 中记录的 jira_id；
    其次根据统一归档路径 workspace/<项目>/<车号>/<日期>/<问题单号> 提取问题单号：
    - manual_* / 旧日期时间戳目录 / 未识别出单号 -> 返回 "未说明"
    - HH-257699 或 HH-257699_140715 -> 返回 "HH-257699"
    - 其他自定义填写的单号 -> 原样返回
    """
    meta = _read_jira_meta_for_dir(abs_log_dir)
    meta_jid = str(meta.get("jira_id") or "").strip()
    if meta_jid:
        if meta_jid == "未说明" or meta_jid.lower().startswith("manual_"):
            return "未说明"
        m_meta_std = re.match(r"^([A-Za-z]{2,10}-\d{2,10})$", meta_jid)
        return m_meta_std.group(1).upper() if m_meta_std else meta_jid

    abs_ws = os.path.abspath(WORKSPACE_DIR)
    abs_dir = os.path.abspath(abs_log_dir)

    if _is_subpath(abs_dir, abs_ws) and abs_dir != abs_ws:
        rel_parts = os.path.relpath(abs_dir, abs_ws).split(os.sep)
        if len(rel_parts) >= 4:
            leaf = rel_parts[3].strip()
            if not leaf or leaf.lower().startswith("manual_"):
                return "未说明"
            # 去掉同单号重复下载时追加的 _HHMMSS / _HHMMSS_2 后缀
            m_std = re.match(r"^([A-Za-z]{2,10}-\d{2,10})(?:_\d{6}(?:_\d+)?)?$", leaf)
            if m_std:
                return m_std.group(1).upper()
            if re.match(r"^20\d{2}-\d{2}-\d{2}_\d{8}_\d{6}", leaf):
                return "未说明"
            return re.sub(r"_\d{6}(?:_\d+)?$", "", leaf) or leaf

    # 非 4 级标准目录时，尝试从目录名中兜底匹配 HH-xxxx
    m_jid = _RE_META_JIRA_ID.search(os.path.basename(abs_dir))
    if m_jid:
        return m_jid.group(1).upper()
    return "未说明"


def _read_jira_meta_for_dir(abs_log_dir: str) -> Dict[str, Any]:
    """读取日志目录下的 .jira_meta.json（若不存在则返回空字典）"""
    meta_path = os.path.join(os.path.abspath(abs_log_dir), ".jira_meta.json")
    if not os.path.isfile(meta_path):
        return {}
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _read_pp_plot_config(tool_dir: str) -> Dict[str, Any]:
    """直接读取 config/pp_parser.json 中的 visualization 配置，绕开 Plotly 版本差异"""
    effective_dir = _resolve_effective_tool_dir(tool_dir)
    config_path = os.path.join(effective_dir, "config", "pp_parser.json")
    if not os.path.exists(config_path):
        return {"plot_options": {}, "fig_option": {}, "config_found": False, "config_path": config_path}
    with open(config_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    vis = cfg.get("visualization", {})
    return {
        "plot_options": vis.get("plot_options", {}),
        "fig_option": vis.get("fig_option", {}),
        "config_found": True,
        "config_path": config_path,
    }


def _resolve_task_dir(log_dir: str, log_path: str, task_seq: int, plot_cmd: str) -> Optional[str]:
    """定位单次精停任务解析目录（兼容跨机器拷贝导致的路径差异）"""
    candidates = []
    if plot_cmd:
        if " task " in plot_cmd:
            candidates.append(plot_cmd.split(" task ", 1)[-1].strip().strip('"').strip("'"))
        try:
            parts = shlex.split(plot_cmd)
            if parts:
                candidates.append(parts[-1])
        except ValueError:
            pass

    if log_path:
        log_dir_part = os.path.dirname(log_path)
        log_stem = os.path.splitext(os.path.basename(log_path))[0]
        candidates.append(os.path.join(log_dir_part, log_stem, f"{log_stem}_{task_seq}"))

    for c in candidates:
        if c and os.path.isdir(c):
            return c

    # 兜底：在当前加载的 log_dir 下按目录名搜索
    if os.path.isdir(log_dir):
        target_names = set()
        if log_path:
            stem = os.path.splitext(os.path.basename(log_path))[0]
            target_names.add(f"{stem}_{task_seq}")
        for root, dirs, _ in os.walk(log_dir):
            for d in dirs:
                if d in target_names:
                    return os.path.join(root, d)
        # 二级兜底：匹配任意以 _<task_seq> 结尾且内含 csv 的目录
        suffix = f"_{task_seq}"
        for root, dirs, _ in os.walk(log_dir):
            for d in dirs:
                if d.endswith(suffix):
                    full = os.path.join(root, d)
                    if glob.glob(os.path.join(full, "*.csv")):
                        return full
    return None


def _resolve_log_file(log_dir: str, log_path: str) -> Optional[str]:
    if log_path and os.path.isfile(log_path):
        return log_path
    if log_path and os.path.isdir(log_dir):
        fname = os.path.basename(log_path)
        for root, _, files in os.walk(log_dir):
            if fname in files:
                return os.path.join(root, fname)
    return None


_RE_HOURLY_PP_LOG = re.compile(
    r"uto_precise_parking_(\d{8})[_-](\d{2})[:_-]?(\d{2})(?:[:_-]?(\d{2}))?.*\.log$",
    re.IGNORECASE,
)


def _collect_hourly_pp_logs(log_dir: str, real_path: str) -> List[str]:
    """收集当前日志目录下全部非空整点 uto_precise_parking_*.log（排除 merged_*），按时间顺序排列。"""
    base_low = os.path.basename(real_path).lower()
    if "uto_precise_parking" not in base_low:
        return []

    def _scan_dir(target_dir: str, recursive: bool) -> List[Tuple[Tuple[str, str, str, str, str], str]]:
        found: List[Tuple[Tuple[str, str, str, str, str], str]] = []
        seen_real = set()
        walker = os.walk(target_dir) if recursive else [(target_dir, [], os.listdir(target_dir))]
        for root, _, files in walker:
            for fn in files:
                low = fn.lower()
                if fn.startswith(".") or low.startswith("merged_") or not low.endswith(".log"):
                    continue
                m = _RE_HOURLY_PP_LOG.search(fn)
                if not m:
                    continue
                fp = os.path.join(root, fn)
                rp = os.path.realpath(fp)
                if rp in seen_real:
                    continue
                try:
                    if not os.path.isfile(fp) or os.path.getsize(fp) == 0:
                        continue
                except OSError:
                    continue
                seen_real.add(rp)
                key = (m.group(1), m.group(2), m.group(3), m.group(4) or "00", fn)
                found.append((key, fp))
        found.sort(key=lambda x: x[0])
        return found

    parent_dir = os.path.dirname(os.path.abspath(real_path))
    items = _scan_dir(parent_dir, recursive=False) if os.path.isdir(parent_dir) else []

    # 若同级目录只有 1 个整点文件，再检查本次 log_dir 内是否有拆开放置的其他整点文件
    if len(items) < 2 and log_dir and os.path.isdir(log_dir):
        all_items = _scan_dir(os.path.abspath(log_dir), recursive=True)
        if 2 <= len(all_items) <= 24:
            items = all_items

    return [fp for _, fp in items]


def _resolve_continuous_raw_log(log_dir: str, real_path: str, line_num: int) -> Tuple[str, int]:
    """
    若存在多个整点 uto_precise_parking_*.log（含无精停任务的整点），
    按时间顺序拼接为连续时间线缓存 .pp_all_hours_timeline.txt，并将 line_num 精确重映射。
    """
    import json

    hourly_files = _collect_hourly_pp_logs(log_dir, real_path)
    if len(hourly_files) < 2:
        return real_path, max(1, int(line_num or 1))

    cache_dir = os.path.dirname(os.path.abspath(hourly_files[0]))
    timeline_path = os.path.join(cache_dir, ".pp_all_hours_timeline.txt")
    meta_path = os.path.join(cache_dir, ".pp_all_hours_timeline.meta.json")

    sig = []
    for fp in hourly_files:
        st = os.stat(fp)
        sig.append([os.path.realpath(fp), st.st_size, st.st_mtime_ns])

    meta: Optional[Dict[str, Any]] = None
    if os.path.isfile(timeline_path) and os.path.isfile(meta_path):
        try:
            with open(meta_path, "r", encoding="utf-8") as mf:
                loaded = json.load(mf)
            if loaded.get("sig") == sig:
                meta = loaded
        except Exception:
            meta = None

    if meta is None:
        offsets: Dict[str, int] = {}
        line_counts: Dict[str, int] = {}
        first_lines: Dict[str, str] = {}
        cur_lines = 0
        tmp_path = timeline_path + f".tmp.{os.getpid()}"
        try:
            with open(tmp_path, "wb") as out:
                for idx, fp in enumerate(hourly_files):
                    rp = os.path.realpath(fp)
                    if idx > 0:
                        sep = f"========== [整点日志衔接] {os.path.basename(fp)} ==========\n".encode("utf-8")
                        out.write(sep)
                        cur_lines += 1
                    offsets[rp] = cur_lines
                    cnt = 0
                    first_b = b""
                    last_ended_nl = True
                    with open(fp, "rb") as src:
                        for raw_line in src:
                            if cnt == 0:
                                first_b = raw_line.strip()
                            out.write(raw_line)
                            cnt += 1
                            last_ended_nl = raw_line.endswith(b"\n")
                    if cnt > 0 and not last_ended_nl:
                        out.write(b"\n")
                    line_counts[rp] = cnt
                    first_lines[rp] = first_b.decode("utf-8", errors="ignore")[:160]
                    cur_lines += cnt
            os.replace(tmp_path, timeline_path)
            meta = {
                "sig": sig,
                "order": [os.path.realpath(fp) for fp in hourly_files],
                "offsets": offsets,
                "line_counts": line_counts,
                "first_lines": first_lines,
                "total_lines": cur_lines,
            }
            with open(meta_path, "w", encoding="utf-8") as mf:
                json.dump(meta, mf, ensure_ascii=False)
        except Exception:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            return real_path, max(1, int(line_num or 1))

    target_line = max(1, int(line_num or 1))
    rp_req = os.path.realpath(real_path)
    offsets = meta["offsets"]
    line_counts = meta["line_counts"]
    order = meta["order"]

    # 1) 直接命中某个整点原始文件 -> 精确偏移
    if rp_req in offsets:
        return timeline_path, offsets[rp_req] + target_line

    # 2) 若任务绑定的是跨小时 merged_*.log -> 根据首行匹配其起始整点文件并逐段换算
    try:
        req_first = ""
        req_target_text = ""
        with open(real_path, "rb") as f:
            for i, raw in enumerate(f, start=1):
                if i == 1:
                    req_first = raw.strip().decode("utf-8", errors="ignore")[:160]
                if i == target_line:
                    req_target_text = raw.strip().decode("utf-8", errors="ignore")
                    break
        start_idx = -1
        if req_first:
            for i, rp in enumerate(order):
                if meta.get("first_lines", {}).get(rp) == req_first:
                    start_idx = i
                    break
        if start_idx >= 0:
            rem = target_line
            for rp in order[start_idx:]:
                cnt = int(line_counts.get(rp, 0))
                if rem <= cnt:
                    return timeline_path, int(offsets[rp]) + rem
                rem -= cnt
        if req_target_text:
            target_b = req_target_text.encode("utf-8", errors="ignore")
            with open(timeline_path, "rb") as tf:
                for i, raw in enumerate(tf, start=1):
                    if raw.strip() == target_b:
                        return timeline_path, i
    except Exception:
        pass

    return timeline_path, min(target_line, max(1, int(meta.get("total_lines", target_line))))


_RE_REQ_LINE = re.compile(r"\[reqId,[^\]]*curr_date\]:\s*\[([^\]]+)\]")
_RE_DISABLE_FLAG = re.compile(r"\[disable_flag[^\]]*\]:\s*\[\s*([+-]?\d+(?:\.\d+)?)")
_RE_POSE_LINE = re.compile(r"\[x,\s*y,\s*z,\s*yaw,\s*pitch,\s*roll\]:\s*\[([^\]]+)\]")


def _parse_log_date(date_str: str) -> Optional[datetime]:
    if not date_str:
        return None
    for fmt in ("%Y-%m-%d-%H:%M:%S:%f", "%Y-%m-%d-%H:%M:%S"):
        try:
            return datetime.strptime(date_str.strip(), fmt)
        except ValueError:
            continue
    return None


def _extract_first_disable_compensation(
    log_dir: str,
    log_path: str,
    task_line_num: int = 1,
    next_task_line_num: int = 0,
    task_end_time: str = "",
) -> Dict[str, Any]:
    """
    在当前精停任务对应的日志行区间内，查找 disable_flag 第一次变为 1 的时刻，
    并提取该日志块中的 x(m) 和 yaw(deg)。
    """
    real_path = _resolve_log_file(log_dir, log_path)
    if not real_path:
        return {"found": False, "reason": "未找到对应的整点原文日志文件"}

    start_line = max(1, int(task_line_num or 1))
    end_line = int(next_task_line_num) if (next_task_line_num and int(next_task_line_num) > start_line) else None
    task_end_dt = _parse_log_date(task_end_time)

    last_req_id = ""
    last_curr_date = ""
    waiting_pose = False
    found_disable_line = 0
    found_curr_date = ""
    found_req_id = ""

    with open(real_path, "r", encoding="utf-8", errors="ignore") as f:
        for line_no, line in enumerate(f, start=1):
            if line_no < start_line:
                continue
            if end_line is not None and line_no >= end_line:
                break

            if "[reqId," in line and "curr_date]:" in line:
                m_req = _RE_REQ_LINE.search(line)
                if m_req:
                    parts = [p.strip() for p in m_req.group(1).split(",")]
                    if parts:
                        last_req_id = parts[0]
                        last_curr_date = parts[-1]
                        if end_line is None and task_end_dt is not None:
                            cur_dt = _parse_log_date(last_curr_date)
                            if cur_dt is not None and cur_dt > task_end_dt + timedelta(seconds=15):
                                break

            if waiting_pose:
                if "[x," in line and "yaw," in line:
                    m_pose = _RE_POSE_LINE.search(line)
                    if m_pose:
                        try:
                            vals = [float(v.strip()) for v in m_pose.group(1).split(",")]
                            if len(vals) >= 4:
                                return {
                                    "found": True,
                                    "x": vals[0],
                                    "y": vals[1],
                                    "z": vals[2],
                                    "yaw": vals[3],
                                    "pitch": vals[4] if len(vals) > 4 else 0.0,
                                    "roll": vals[5] if len(vals) > 5 else 0.0,
                                    "curr_date": found_curr_date,
                                    "req_id": found_req_id,
                                    "disable_line": found_disable_line,
                                    "pose_line": line_no,
                                    "log_path": real_path,
                                }
                        except ValueError:
                            pass
                if line_no - found_disable_line > 25:
                    waiting_pose = False
            else:
                if "[disable_flag" in line:
                    m_dis = _RE_DISABLE_FLAG.search(line)
                    if m_dis:
                        try:
                            if int(round(float(m_dis.group(1)))) == 1:
                                waiting_pose = True
                                found_disable_line = line_no
                                found_curr_date = last_curr_date
                                found_req_id = last_req_id
                        except ValueError:
                            pass

    return {"found": False, "reason": "当前精停任务日志中未检测到 disable_flag=1"}


_RE_POS_X_LINE = re.compile(r"\[position_x,[^\]]*\]:\s*\[\s*([+-]?\d+(?:\.\d+)?)")
_RE_GENERIC_TS = re.compile(r"(\d{4}-\d{2}-\d{2}[-\s]\d{2}:\d{2}:\d{2}(?:[:.]\d{1,3})?)")
_RE_PCD_PROTOTXT_META = re.compile(r"uto_precise_parking_pcd_([A-Za-z][A-Za-z0-9]*)_(\d+)_compensation")
_RE_PCD_PLATE = re.compile(r"uto_precise_parking_pcd_(\d+)_")
_RE_PCD_SEQ = re.compile(r"(?i)(?:template_used|first_frame|after_disable)_(\d+)_")

_RE_RAW_KV = {
    "software_version": re.compile(r"(?i)(?:software_version|sw_version|version)\s*[\]:=\s]+\[?\s*([tv]?\d+\.\d+(?:\.\d+)+[\w.\-]*)"),
    "project_name": re.compile(r"(?i)(?:project_name|project)\s*[\]:=\s]+\[?\s*([A-Za-z0-9_\-]{2,24})"),
    "license_plate": re.compile(r"(?i)(?<![A-Za-z0-9_])license_plate\s*[\]:=\s]+\[?[\"']?\s*([A-Za-z0-9_\-]+)"),
    "work_status": re.compile(r"(?i)work_status\s*[\]:=\s]+\[?\s*(LOADING|UNLOADING)"),
    "target_device_id": re.compile(r"(?i)(?:target_device_id|device_id|crane_id)\s*[\]:=\s]+\[?\s*([A-Za-z0-9_\-]+)"),
    "lane_id": re.compile(r"(?i)lane_id\s*[\]:=\s]+\[?\s*([+-]?\d+)"),
    "container_type": re.compile(r"(?i)container_type\s*[\]:=\s]+\[?\s*([+-]?\d+)"),
    "is_reverse": re.compile(r"(?i)is_reverse\s*[\]:=\s]+\[?\s*([01])"),
    "driving_direction": re.compile(r"(?i)driving_direction\s*[\]:=\s]+\[?\s*([+-]?\d+)"),
    "reset_reason": re.compile(r"(?i)reset_reason\s*[\]:=\s]+\[?\s*([A-Z_]{3,})"),
}


def _norm_ts_str(raw_ts: str) -> str:
    """将日志时间戳统一为 YYYY-MM-DD-HH:MM:SS:fff"""
    s = raw_ts.strip().replace(" ", "-")
    if "." in s:
        s = s.replace(".", ":")
    return s


def _infer_pkg_hints(abs_log_dir: str) -> Dict[str, Any]:
    """从日志包内的 .prototxt / .pcd 文件名中推断项目名及已存在的 PCD 次数（车号严格仅取自 license_plate）"""
    hints: Dict[str, Any] = {"project_name": None, "license_plate": None, "pcd_seqs": [], "pcd_count": 0}
    seq_set = set()
    for _, _, files in os.walk(abs_log_dir):
        for fname in files:
            m_pt = _RE_PCD_PROTOTXT_META.search(fname)
            if m_pt and not hints["project_name"]:
                hints["project_name"] = m_pt.group(1)
            if fname.lower().endswith(".pcd") and "sync" not in fname.lower():
                hints["pcd_count"] += 1
                m_sq = _RE_PCD_SEQ.search(fname)
                if m_sq:
                    seq_set.add(int(m_sq.group(1)))
    hints["pcd_seqs"] = sorted(seq_set)
    return hints


def _extract_tasks_from_raw_logs(abs_log_dir: str) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """
    当统计 CSV 不存在时，直接扫描原文日志与 PCD 文件构造任务列表，提取可展示的核对信息。
    """
    hints = _infer_pkg_hints(abs_log_dir)
    pp_logs: List[str] = []
    other_logs: List[str] = []

    for cur_root, _, files in os.walk(abs_log_dir):
        for fname in sorted(files):
            if not fname.lower().endswith(".log"):
                continue
            fpath = os.path.join(cur_root, fname)
            try:
                if os.path.getsize(fpath) == 0:
                    continue
            except OSError:
                continue
            if "uto_precise_parking" in fname.lower():
                pp_logs.append(fpath)
            else:
                other_logs.append(fpath)

    # 优先用带时间戳的整点精停日志；若只有汇总 uto_precise_parking.log 则也保留
    timed_pp = [p for p in pp_logs if re.search(r"\d{8}_\d{2}:\d{2}", os.path.basename(p))]
    target_logs = sorted(timed_pp) if timed_pp else (sorted(pp_logs) if pp_logs else sorted(other_logs))

    tasks: List[Dict[str, Any]] = []
    seq_counter = 0

    for log_file in target_logs:
        file_meta: Dict[str, Any] = {
            "project_name": hints["project_name"],
            "license_plate": hints["license_plate"],
            "software_version": None,
        }
        segments: List[Dict[str, Any]] = []
        cur_seg: Optional[Dict[str, Any]] = None
        first_ts: Optional[str] = None
        last_ts: Optional[str] = None
        waiting_pose_in_seg = False
        disable_line_in_seg = 0

        def make_seg(req_id: Optional[str], start_line: int, start_ts: Optional[str], direction: Optional[str]) -> Dict[str, Any]:
            return {
                "log_path": log_file,
                "task_line_num": start_line,
                "software_version": file_meta["software_version"],
                "project_name": file_meta["project_name"],
                "license_plate": file_meta["license_plate"],
                "work_status": None,
                "task_begin_time": start_ts,
                "task_end_time": start_ts,
                "lane_id": None,
                "request_id": req_id,
                "container_type": None,
                "is_reverse": None,
                "driving_direction": direction,
                "target_device_id": None,
                "reset_reason": None,
                "guide_dist_afterDisable": None,
                "match_x_afterDisable": None,
                "Precise_Parking_Results": "无CSV(原文日志)",
                "plot_cmd": "",
            }

        with open(log_file, "r", encoding="utf-8", errors="ignore") as f:
            for line_no, line in enumerate(f, start=1):
                # 通用键值对提取
                for field, pat in _RE_RAW_KV.items():
                    if field in ("project_name", "license_plate", "software_version") and file_meta.get(field):
                        continue
                    m_kv = pat.search(line)
                    if m_kv:
                        val = m_kv.group(1)
                        if field in ("project_name", "license_plate", "software_version"):
                            file_meta[field] = val
                        if cur_seg is not None:
                            cur_seg[field] = val

                # 兜底提取设备名（如 RMG011 / QC105）
                if cur_seg is not None and not cur_seg.get("target_device_id"):
                    m_dev = re.search(r"\b((?:RMG|RTG|QC)\d+[A-Z]?)\b", line)
                    if m_dev:
                        cur_seg["target_device_id"] = m_dev.group(1)

                # 提取 reqId 块并按非零 reqId 变化切分任务
                if "[reqId," in line and "curr_date]:" in line:
                    m_req = _RE_REQ_LINE.search(line)
                    if m_req:
                        parts = [p.strip() for p in m_req.group(1).split(",")]
                        req_id = parts[0] if len(parts) > 0 else ""
                        direction = parts[2] if len(parts) > 2 else None
                        curr_date = _norm_ts_str(parts[-1]) if parts else None
                        if curr_date:
                            if not first_ts:
                                first_ts = curr_date
                            last_ts = curr_date
                        if req_id and req_id != "0":
                            if cur_seg is None or cur_seg.get("request_id") != req_id:
                                cur_seg = make_seg(req_id, line_no, curr_date, direction)
                                segments.append(cur_seg)
                                waiting_pose_in_seg = False
                                disable_line_in_seg = 0
                            else:
                                if curr_date:
                                    cur_seg["task_end_time"] = curr_date
                                if direction is not None and cur_seg.get("driving_direction") is None:
                                    cur_seg["driving_direction"] = direction
                        continue

                # 兜底记录普通行的时间戳
                if not first_ts or (cur_seg is not None and not cur_seg.get("task_begin_time")):
                    m_ts = _RE_GENERIC_TS.search(line)
                    if m_ts:
                        ts_s = _norm_ts_str(m_ts.group(1))
                        if not first_ts:
                            first_ts = ts_s
                        last_ts = ts_s
                        if cur_seg is not None:
                            if not cur_seg["task_begin_time"]:
                                cur_seg["task_begin_time"] = ts_s
                            cur_seg["task_end_time"] = ts_s

                # 记录当前段首次 disable_flag=1 后的 position_x / x
                if cur_seg is not None:
                    if not waiting_pose_in_seg and cur_seg["match_x_afterDisable"] is None and "[disable_flag" in line:
                        m_dis = _RE_DISABLE_FLAG.search(line)
                        if m_dis:
                            try:
                                if int(round(float(m_dis.group(1)))) == 1:
                                    waiting_pose_in_seg = True
                                    disable_line_in_seg = line_no
                            except ValueError:
                                pass
                    elif waiting_pose_in_seg:
                        if "[position_x," in line and cur_seg["guide_dist_afterDisable"] is None:
                            m_px = _RE_POS_X_LINE.search(line)
                            if m_px:
                                try:
                                    cur_seg["guide_dist_afterDisable"] = round(float(m_px.group(1)), 4)
                                except ValueError:
                                    pass
                        if "[x," in line and "yaw," in line:
                            m_pose = _RE_POSE_LINE.search(line)
                            if m_pose:
                                try:
                                    vals = [float(v.strip()) for v in m_pose.group(1).split(",")]
                                    if vals:
                                        cur_seg["match_x_afterDisable"] = round(vals[0], 4)
                                except ValueError:
                                    pass
                            waiting_pose_in_seg = False
                        elif line_no - disable_line_in_seg > 25:
                            waiting_pose_in_seg = False

        # 若该日志文件没有有效 reqId 块，依然按整份日志文件保留 1 条记录供查看原文与点云
        if not segments:
            seg = make_seg(None, 1, first_ts, None)
            seg["task_end_time"] = last_ts or first_ts
            seg["Precise_Parking_Results"] = f"无CSV({os.path.basename(log_file)})"
            segments.append(seg)

        for seg in segments:
            seq_counter += 1
            for fk in ("project_name", "license_plate", "software_version"):
                if not seg.get(fk) and file_meta.get(fk):
                    seg[fk] = file_meta[fk]
            seg["task_seq"] = seq_counter
            seg["_row_idx"] = len(tasks)
            tasks.append(seg)

    # 极端兜底：目录里没有 .log 文件，但存在 .pcd 点云文件
    if not tasks and hints["pcd_count"] > 0:
        seqs = hints["pcd_seqs"] or [1]
        for idx, sq in enumerate(seqs):
            tasks.append({
                "log_path": "",
                "task_line_num": 1,
                "software_version": None,
                "project_name": hints["project_name"],
                "license_plate": hints["license_plate"],
                "work_status": None,
                "task_seq": sq,
                "task_begin_time": None,
                "task_end_time": None,
                "lane_id": None,
                "request_id": None,
                "container_type": None,
                "is_reverse": None,
                "driving_direction": None,
                "target_device_id": None,
                "reset_reason": None,
                "guide_dist_afterDisable": None,
                "match_x_afterDisable": None,
                "Precise_Parking_Results": "仅PCD(无日志/无CSV)",
                "plot_cmd": "",
                "_row_idx": idx,
            })

    return tasks, hints


@app.get("/")
def index():
    return FileResponse(os.path.join(BASE_DIR, "static", "index.html"))


class CheckDirsRequest(BaseModel):
    paths: List[str] = []


@app.post("/api/check_dirs")
def check_dirs_exist(req: CheckDirsRequest):
    """批量校验历史目录在磁盘上是否仍然存在"""
    status = {}
    for p in req.paths:
        if not p:
            continue
        abs_p = os.path.abspath(os.path.expanduser(p))
        exists = os.path.isdir(abs_p)
        has_csv = exists and os.path.isfile(os.path.join(abs_p, "uto_precise_parking_all_logs_statistics.csv"))
        status[p] = {"exists": exists, "has_csv": has_csv}
    return {"status": status}


DEFAULT_TOOL_DIR = "/home/uto/autoanalysis_tools/ers/read_log_tool"
SERVER_CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".viewer_config.json")


def _load_server_config() -> Dict[str, Any]:
    if not os.path.isfile(SERVER_CONFIG_PATH):
        return {}
    try:
        with open(SERVER_CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_server_config(updates: Dict[str, Any]) -> Dict[str, Any]:
    cfg = _load_server_config()
    cfg.update(updates)
    with open(SERVER_CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    return cfg


def _resolve_server_tool_dir(saved_tool: str = "") -> Dict[str, Any]:
    """
    以部署机服务端配置为唯一权威，按优先级解析工具目录：
    1. 环境变量 PP_TOOL_DIR（若有效）
    2. 部署机持久化的 .viewer_config.json（所有远程访问者自动同步此值）
    3. 代码默认路径 DEFAULT_TOOL_DIR（若在部署机存在）
    4. 客户端缓存 saved_tool（仅当以上均无效且该路径在部署机存在时兜底并自动写盘）
    """
    env_tool = (os.environ.get("PP_TOOL_DIR") or "").strip()
    if env_tool:
        env_abs = os.path.abspath(os.path.expanduser(env_tool))
        if os.path.isdir(env_abs):
            return {"tool_dir": env_abs, "exists": True, "source": "env"}

    srv_cfg = _load_server_config()
    srv_tool = str(srv_cfg.get("tool_dir") or "").strip()
    if srv_tool:
        srv_abs = os.path.abspath(os.path.expanduser(srv_tool))
        if os.path.isdir(srv_abs):
            return {"tool_dir": srv_abs, "exists": True, "source": "server_saved"}

    default_abs = os.path.abspath(os.path.expanduser(DEFAULT_TOOL_DIR))
    if os.path.isdir(default_abs):
        return {"tool_dir": default_abs, "exists": True, "source": "default"}

    saved_clean = (saved_tool or "").strip()
    if saved_clean:
        saved_abs = os.path.abspath(os.path.expanduser(saved_clean))
        if os.path.isdir(saved_abs):
            try:
                _save_server_config({"tool_dir": saved_abs})
            except Exception:
                pass
            return {"tool_dir": saved_abs, "exists": True, "source": "saved_synced"}

    return {"tool_dir": srv_tool or default_abs, "exists": False, "source": "missing"}


def _resolve_effective_tool_dir(req_tool_dir: str = "") -> str:
    """供 /api/load、曲线配置读取使用：客户端传的路径在部署机失效时自动回退到服务端有效路径"""
    raw = (req_tool_dir or "").strip()
    if raw:
        abs_p = os.path.abspath(os.path.expanduser(raw))
        if os.path.isdir(abs_p):
            return abs_p
    return _resolve_server_tool_dir("")["tool_dir"]


class ToolConfigRequest(BaseModel):
    tool_dir: str = ""


@app.get("/api/config")
def get_default_config(saved_tool: str = Query("")):
    """下发部署机权威的工具目录配置（其他电脑打开页面即自动同步）"""
    info = _resolve_server_tool_dir(saved_tool)
    return {
        "tool_dir": info["tool_dir"],
        "exists": info["exists"],
        "source": info["source"],
        "workspace_dir": os.path.abspath(WORKSPACE_DIR),
    }


@app.post("/api/config")
def update_server_config(req: ToolConfigRequest):
    """修改工具目录时校验并写入部署机 .viewer_config.json，所有远程电脑同步生效"""
    raw = (req.tool_dir or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="工具目录不能为空")
    abs_p = os.path.abspath(os.path.expanduser(raw))
    if not os.path.isdir(abs_p):
        return {
            "tool_dir": raw,
            "exists": False,
            "saved": False,
            "detail": f"部署机上不存在该工具目录: {abs_p}",
            "workspace_dir": os.path.abspath(WORKSPACE_DIR),
        }
    _save_server_config({"tool_dir": abs_p})
    return {
        "tool_dir": abs_p,
        "exists": True,
        "saved": True,
        "source": "server_saved",
        "workspace_dir": os.path.abspath(WORKSPACE_DIR),
    }


@app.get("/api/browse_dirs")
def browse_dirs(path: str = Query("")):
    """浏览本地文件夹，并自动列出 workspace 下已解析过的日志目录"""
    target = path.strip()
    if not target:
        target = WORKSPACE_DIR
    elif target == "~":
        target = os.path.expanduser("~")

    abs_path = os.path.abspath(os.path.expanduser(target))
    if not os.path.isdir(abs_path):
        raise HTTPException(status_code=400, detail=f"目录不存在: {abs_path}")

    parent = os.path.dirname(abs_path)
    if parent == abs_path:
        parent = None

    subdirs = []
    try:
        for name in os.listdir(abs_path):
            if name.startswith(".") or name == "-db3":
                continue
            full = os.path.join(abs_path, name)
            if not os.path.isdir(full):
                continue
            has_csv = os.path.isfile(os.path.join(full, "uto_precise_parking_all_logs_statistics.csv"))
            try:
                mtime_ts = os.path.getmtime(full)
                mtime_str = datetime.fromtimestamp(mtime_ts).strftime("%Y-%m-%d %H:%M")
            except OSError:
                mtime_ts = 0
                mtime_str = ""
            subdirs.append({
                "name": name,
                "path": full,
                "has_csv": has_csv,
                "mtime": mtime_str,
                "_mtime_ts": mtime_ts,
            })
    except PermissionError:
        raise HTTPException(status_code=403, detail=f"无权限访问目录: {abs_path}")

    # 已解析目录置顶，其次按修改时间倒序排列
    subdirs.sort(key=lambda x: (0 if x["has_csv"] else 1, -x["_mtime_ts"], x["name"]))
    for d in subdirs:
        d.pop("_mtime_ts", None)

    # 递归收集 workspace 下所有已解析目录（兼容三级目录 ./workspace/项目/车号/日期_上传时间 与旧 upload_* 目录）
    workspace_parsed = []
    abs_ws = os.path.abspath(WORKSPACE_DIR)
    if os.path.isdir(abs_ws):
        for cur_root, dirs, files in os.walk(abs_ws):
            # 跳过临时目录、隐藏目录、点云目录和解析结果子目录
            dirs[:] = [
                d for d in dirs
                if not d.startswith(".")
                and d != "-db3"
                and d != "_tmp"
                and not d.startswith("_incoming_")
                and not d.startswith("uto_precise_parking_pcd_")
                and not d.startswith("result")
            ]
            if os.path.abspath(cur_root) == abs_ws:
                continue
            has_csv = "uto_precise_parking_all_logs_statistics.csv" in files
            has_no_csv = ".pp_parsed_no_csv" in files
            if has_csv or has_no_csv:
                rel_name = os.path.relpath(cur_root, abs_ws).replace(os.sep, " / ")
                try:
                    mtime_ts = os.path.getmtime(cur_root)
                    mtime_str = datetime.fromtimestamp(mtime_ts).strftime("%Y-%m-%d %H:%M")
                except OSError:
                    mtime_ts = 0
                    mtime_str = ""
                workspace_parsed.append({
                    "name": rel_name,
                    "path": os.path.abspath(cur_root),
                    "has_csv": has_csv,
                    "mtime": mtime_str,
                    "_mtime_ts": mtime_ts,
                })
                # 已命中一个日志任务根目录，不再继续向下钻取
                dirs[:] = []

        workspace_parsed.sort(key=lambda x: -x["_mtime_ts"])
        for d in workspace_parsed:
            d.pop("_mtime_ts", None)

    return {
        "current_path": abs_path,
        "parent_path": parent,
        "current_has_csv": os.path.isfile(
            os.path.join(abs_path, "uto_precise_parking_all_logs_statistics.csv")
        ),
        "workspace_dir": os.path.abspath(WORKSPACE_DIR),
        "home_dir": os.path.expanduser("~"),
        "subdirs": subdirs,
        "workspace_parsed": workspace_parsed,
    }


@app.post("/api/delete_log_dirs")
def delete_log_dirs(payload: Dict[str, Any]):
    """同步删除 workspace 内的指定日志目录（含 -db3 与解析产物），并自动清理向上变空的父目录。"""
    raw_paths = payload.get("paths")
    if not isinstance(raw_paths, list) or not raw_paths:
        raise HTTPException(status_code=400, detail="缺少待删除的目录列表 paths")

    abs_ws = os.path.realpath(WORKSPACE_DIR)
    deleted: List[str] = []
    already_missing: List[str] = []
    skipped_outside: List[str] = []
    failed: List[Dict[str, str]] = []

    seen = set()
    for raw in raw_paths:
        s = str(raw or "").strip()
        if not s:
            continue
        abs_p = os.path.abspath(os.path.expanduser(s))
        if abs_p in seen:
            continue
        seen.add(abs_p)

        if not os.path.exists(abs_p) and not os.path.islink(abs_p):
            already_missing.append(abs_p)
            continue

        real_p = os.path.realpath(abs_p)
        try:
            in_ws = os.path.commonpath([abs_ws, real_p]) == abs_ws
        except ValueError:
            in_ws = False

        # 安全边界：仅允许删除 workspace 内部子目录，禁止删除 workspace 根目录或越界路径
        if not in_ws or real_p == abs_ws or os.path.islink(abs_p):
            skipped_outside.append(abs_p)
            continue

        if os.path.basename(real_p) == "_tmp":
            skipped_outside.append(abs_p)
            continue

        try:
            if os.path.isdir(real_p):
                shutil.rmtree(real_p)
            else:
                os.remove(real_p)
            deleted.append(abs_p)

            # 向上清理变空的日期/车号/项目目录（止于 workspace 根目录）
            cur_parent = os.path.dirname(real_p)
            while cur_parent and cur_parent != abs_ws:
                try:
                    if os.path.commonpath([abs_ws, cur_parent]) != abs_ws:
                        break
                    if os.path.isdir(cur_parent) and not os.listdir(cur_parent):
                        os.rmdir(cur_parent)
                        cur_parent = os.path.dirname(cur_parent)
                    else:
                        break
                except OSError:
                    break
        except Exception as e:
            failed.append({"path": abs_p, "error": str(e)})

    return {
        "deleted": deleted,
        "already_missing": already_missing,
        "skipped_outside": skipped_outside,
        "failed": failed,
    }


@app.post("/api/upload")
async def upload_logs(
    files: List[UploadFile] = File(...),
    jira_id: str = Form(default=""),
):
    staging_dir = str(create_staging_dir(prefix="upload"))
    saved = []

    try:
        for uf in files:
            fname = os.path.basename(uf.filename or "upload.bin")
            dst = os.path.join(staging_dir, fname)
            with open(dst, "wb") as out:
                while True:
                    chunk = await uf.read(1024 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
            saved.append(fname)

        # 上传完成后先解压，再自动从日志/PCD/文件名提取项目名称、车号、日志日期与单号
        unzipped = _unzip_all(staging_dir)
        meta = _extract_upload_metadata(staging_dir)
        effective_jira = jira_id.strip() or (meta.get("jira_id") or "")

        final_dir, clean_meta = _build_organized_workspace_dir(
            meta["project_name"],
            meta["license_plate"],
            meta["log_date"],
            effective_jira,
        )

        os.makedirs(os.path.dirname(final_dir), exist_ok=True)
        shutil.move(staging_dir, final_dir)

        return {
            "log_dir": final_dir,
            "saved_files": saved,
            "unzipped": unzipped,
            "meta": clean_meta,
        }
    except Exception as e:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise HTTPException(status_code=500, detail=f"上传归档失败 ({type(e).__name__}): {e}")

@app.post("/api/load")
def load_and_parse(req: LoadRequest):
    try:
        abs_log_dir = os.path.abspath(req.log_dir.strip())
        abs_tool_dir = _resolve_effective_tool_dir(req.tool_dir)
        if not os.path.isdir(abs_log_dir):
            raise HTTPException(status_code=400, detail=f"日志目录不存在: {abs_log_dir}")

        csv_path = os.path.join(abs_log_dir, "uto_precise_parking_all_logs_statistics.csv")
        no_csv_marker = os.path.join(abs_log_dir, ".pp_parsed_no_csv")
        parse_stdout = ""
        parse_warning = ""
        unzipped = []

        need_run = req.force_reparse or (not os.path.exists(csv_path) and not os.path.exists(no_csv_marker))
        if need_run:
            if req.force_reparse:
             _clean_old_parse_outputs(abs_log_dir)
            unzipped = _unzip_all(abs_log_dir)
            run_sh = os.path.join(abs_tool_dir, "run.sh")
            if os.path.exists(run_sh):
                cmd = ["bash", run_sh, abs_log_dir]
                if req.project_name.strip():
                    cmd.append(req.project_name.strip())
                proc = subprocess.run(cmd, cwd=abs_tool_dir, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                parse_stdout = (proc.stdout or "")[-2000:]
                if proc.returncode != 0:
                    parse_warning = f"run.sh 返回非零 (code={proc.returncode}): {(proc.stderr or proc.stdout)[-400:]}"
            else:
                parse_warning = f"未找到 run.sh ({run_sh})，已跳过解析直接读取原文日志与点云"

        if req.jira_id is not None:
            raw_jid = req.jira_id.strip()
            meta_path = os.path.join(abs_log_dir, ".jira_meta.json")
            old_meta = _read_jira_meta_for_dir(abs_log_dir)
            if raw_jid:
                m_std = re.match(r"^([A-Za-z]{2,10}-\d{2,10})$", raw_jid)
                norm_jid = m_std.group(1).upper() if m_std else raw_jid
                if str(old_meta.get("jira_id") or "").strip().upper() != norm_jid.upper():
                    new_meta = {"jira_id": norm_jid, "title": "", "occur_time": ""}
                else:
                    new_meta = dict(old_meta)
                    new_meta["jira_id"] = norm_jid
            else:
                new_meta = {"jira_id": "未说明", "title": "", "occur_time": ""}
            try:
                with open(meta_path, "w", encoding="utf-8") as mf:
                    json.dump(new_meta, mf, ensure_ascii=False, indent=2)
            except OSError:
                pass

        # 正常分支：存在统计 CSV
        if os.path.exists(csv_path):
            csv_meta = _extract_upload_metadata(abs_log_dir)
            new_abs = _maybe_relocate_unknown_ws_dir(
                abs_log_dir,
                csv_meta["project_name"],
                csv_meta["license_plate"],
                csv_meta["log_date"],
            )
            if new_abs != abs_log_dir:
                abs_log_dir = new_abs
                csv_path = os.path.join(abs_log_dir, "uto_precise_parking_all_logs_statistics.csv")
                no_csv_marker = os.path.join(abs_log_dir, ".pp_parsed_no_csv")
            df = pd.read_csv(csv_path)
            df = _deduplicate_tasks_df(df)
            df = _fill_missing_pkg_meta(df, abs_log_dir)
            columns = [str(c) for c in df.columns]
            records = []
            for idx, row in df.iterrows():
                item = {str(k): _clean_val(v) for k, v in row.items()}
                item["_row_idx"] = int(idx)
                records.append(item)

            jira_meta = _read_jira_meta_for_dir(abs_log_dir)  # ← 补上这一行（与下面 return 对齐）
            return {
                "has_csv": True,
                "log_dir": abs_log_dir,
                "jira_id": _resolve_jira_id_for_dir(abs_log_dir),
                "jira_title": (jira_meta.get("title") or "").strip(),
                "jira_occur_time": re.sub(r"\s+", " ", str(jira_meta.get("occur_time") or "").strip()),
                "csv_path": csv_path,
                "csv_path": csv_path,
                "columns": columns,
                "total": len(records),
                "unzipped": unzipped,
                "parse_log_tail": parse_stdout,
                "parse_warning": parse_warning,
                "tasks": records,
            }

        # 降级分支：无统计 CSV -> 从原文日志与 PCD 中提取信息
        raw_tasks, hints = _extract_tasks_from_raw_logs(abs_log_dir)
        if not raw_tasks:
            detail_msg = "解析后未生成统计 CSV，且目录中未发现可用的 .log 原文日志或 .pcd 点云文件"
            if parse_warning:
                detail_msg += f" | {parse_warning}"
            raise HTTPException(status_code=404, detail=detail_msg)

        # 无 CSV 分支同样根据原文日志 / PCD 提取到的项目名、车号与日期自动修正 unknown_* 目录
        raw_proj = hints.get("project_name") or next((t.get("project_name") for t in raw_tasks if t.get("project_name")), None)
        raw_plate = hints.get("license_plate") or next((t.get("license_plate") for t in raw_tasks if t.get("license_plate")), None)
        raw_date = next(
            (_norm_date_ymd(str(t.get("task_begin_time") or t.get("task_end_time") or "")) for t in raw_tasks if t.get("task_begin_time") or t.get("task_end_time")),
            None,
        )
        new_abs = _maybe_relocate_unknown_ws_dir(abs_log_dir, raw_proj, raw_plate, raw_date)
        if new_abs != abs_log_dir:
            old_abs = abs_log_dir
            abs_log_dir = new_abs
            no_csv_marker = os.path.join(abs_log_dir, ".pp_parsed_no_csv")
            for t in raw_tasks:
                lp = t.get("log_path")
                if isinstance(lp, str) and lp.startswith(old_abs):
                    t["log_path"] = abs_log_dir + lp[len(old_abs):]

        try:
            with open(no_csv_marker, "w", encoding="utf-8") as mf:
                mf.write(datetime.now().isoformat())
        except OSError:
            pass

        jira_meta = _read_jira_meta_for_dir(abs_log_dir)  # ← 补上这一行（与下面 return 对齐）
        return {
            "has_csv": False,
            "log_dir": abs_log_dir,
            "jira_id": _resolve_jira_id_for_dir(abs_log_dir),
            "jira_title": (jira_meta.get("title") or "").strip(),
            "jira_occur_time": re.sub(r"\s+", " ", str(jira_meta.get("occur_time") or "").strip()),
            "csv_path": "",
            "columns": [],
            "total": len(raw_tasks),
            "pcd_count": hints["pcd_count"],
            "unzipped": unzipped,
            "parse_log_tail": parse_stdout,
            "parse_warning": parse_warning,
            "tasks": raw_tasks,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"加载失败 ({type(e).__name__}): {e}")


@app.get("/api/curve")
def get_task_curve(
    log_dir: str = Query(...),
    tool_dir: str = Query(...),
    log_path: str = Query(""),
    task_seq: int = Query(...),
    plot_cmd: str = Query(""),
):
    try:
        task_dir = _resolve_task_dir(log_dir, log_path, task_seq, plot_cmd)
        if not task_dir:
            raise HTTPException(status_code=404, detail=f"未找到第 {task_seq} 次任务的解析曲线目录")

        cfg = _read_pp_plot_config(tool_dir)
        plot_options: Dict[str, Any] = cfg["plot_options"]
        fig_option: Dict[str, Any] = cfg["fig_option"]

        csv_files = sorted(glob.glob(os.path.join(task_dir, "*.csv")))
        if not csv_files:
            raise HTTPException(status_code=404, detail=f"任务目录下无曲线 CSV 文件: {task_dir}")

        scatter_mode = "lines+markers" if fig_option.get("vis_marker", False) else "lines"
        traces: List[Dict[str, Any]] = []
        fallback_traces: List[Dict[str, Any]] = []
        trace_stats: List[Dict[str, Any]] = []
        timestamp_keyword = "time_stamp(s)"

        for csv_file in csv_files:
            try:
                data_raw = pd.read_csv(csv_file, header=0)
            except Exception:
                continue
            if data_raw.empty or timestamp_keyword not in data_raw.columns:
                continue

            ts_num = pd.to_numeric(data_raw[timestamp_keyword], errors="coerce")
            valid_mask = ts_num.notna() & np.isfinite(ts_num)
            if not valid_mask.any():
                continue

            ts_valid = ts_num[valid_mask]
            ts_ms = ((ts_valid + 28800.0) * 1000.0).round().astype("int64")
            x_vals = pd.to_datetime(ts_ms, unit="ms").dt.strftime("%Y-%m-%d %H:%M:%S.%f").str.slice(0, 23).tolist()
            df_valid = data_raw.loc[valid_mask]

            for col in df_valid.columns:
                if col == timestamp_keyword:
                    continue
                y_raw = pd.to_numeric(df_valid[col], errors="coerce")
                if not y_raw.notna().any():
                    continue

                if col in plot_options:
                    opt = plot_options[col] or {}
                    factor = float(opt.get("factor", 1) if opt.get("factor") is not None else 1)
                    y_scaled = y_raw * factor
                    y_list = [None if (pd.isna(v) or not np.isfinite(v)) else round(float(v), 6) for v in y_scaled]
                    trace: Dict[str, Any] = {
                        "type": "scatter",
                        "x": x_vals,
                        "y": y_list,
                        "mode": scatter_mode,
                        "name": opt.get("ch_name") or str(col),
                        "line": {
                            "color": opt.get("line_color") or "#2563eb",
                            "width": float(opt.get("line_width") or 1.5),
                            "dash": opt.get("line_type") or "solid",
                        },
                        "marker": {"size": float(opt.get("marker_size") or 3)},
                    }
                    if opt.get("yaxis"):
                        trace["yaxis"] = opt["yaxis"]
                    traces.append(trace)
                    trace_stats.append({
                        "field": str(col),
                        "name": trace["name"],
                        "min": _clean_val(y_scaled.min()),
                        "max": _clean_val(y_scaled.max()),
                    })
                elif not plot_options:
                    # 若未找到 pp_parser.json，兜底绘制全部数值列
                    y_list = [None if (pd.isna(v) or not np.isfinite(v)) else round(float(v), 6) for v in y_raw]
                    fallback_traces.append({
                        "type": "scatter",
                        "x": x_vals,
                        "y": y_list,
                        "mode": "lines",
                        "name": str(col),
                    })

        if not traces and fallback_traces:
            traces = fallback_traces

        if not traces:
            raise HTTPException(
                status_code=404,
                detail=f"目录 {task_dir} 下共有 {len(csv_files)} 个 CSV，但未匹配到可绘制的时间序列字段（请检查 {cfg['config_path']}）",
            )

        title = f"{os.path.basename(task_dir)} (第 {task_seq} 次精停)"
        y1_range = fig_option.get("y1_max_range")
        y2_range = fig_option.get("y2_max_range")

        layout: Dict[str, Any] = {
            "autosize": True,
            "title": {"text": title, "font": {"size": 15, "color": "#0f172a"}},
            "font": {"family": "Arial, sans-serif", "size": 12, "color": "#1f2937"},
            "hovermode": "x unified",
            "paper_bgcolor": "#ffffff",
            "plot_bgcolor": "#f8fafc",
            "margin": {"l": 65, "r": 65, "t": 45, "b": 48},
            "legend": {
                "x": 1.02,
                "y": 1.0,
                "xanchor": "left",
                "yanchor": "top",
                "font": {"size": 11},
                "borderwidth": 1,
                "bordercolor": "#cbd5e1",
            },
            "xaxis": {
                "title": {"text": "时间 (时:分:秒.毫秒)", "font": {"size": 12}},
                "tickformat": "%H:%M:%S.%L",
                "showline": True,
                "linewidth": 1.5,
                "linecolor": "#334155",
                "mirror": True,
                "ticks": "inside",
                "zeroline": False,
            },
            "yaxis": {
                "title": {"text": "距离 (cm)", "font": {"size": 12}},
                "showline": True,
                "linewidth": 1.5,
                "linecolor": "#334155",
                "mirror": True,
                "ticks": "inside",
                "zeroline": True,
                "zerolinecolor": "#94a3b8",
                "zerolinewidth": 1,
            },
            "yaxis2": {
                "title": {"text": "速度 (m/s)", "font": {"size": 12}},
                "overlaying": "y",
                "side": "right",
                "ticks": "inside",
                "zeroline": False,
            },
            # 直接叠加 ±3cm 精停合格带
            "shapes": [
                {
                    "type": "rect",
                    "xref": "paper",
                    "x0": 0,
                    "x1": 1,
                    "yref": "y",
                    "y0": -3,
                    "y1": 3,
                    "fillcolor": "rgba(34, 197, 94, 0.14)",
                    "line": {"color": "#16a34a", "width": 1, "dash": "dot"},
                }
            ],
            "annotations": [
                {
                    "xref": "paper",
                    "yref": "y",
                    "x": 0.01,
                    "y": 3,
                    "text": "±3cm 达标区",
                    "showarrow": False,
                    "xanchor": "left",
                    "yanchor": "bottom",
                    "font": {"size": 11, "color": "#15803d"},
                }
            ],
        }

        if isinstance(y1_range, list) and len(y1_range) == 2:
            layout["yaxis"]["range"] = y1_range
        if isinstance(y2_range, list) and len(y2_range) == 2:
            layout["yaxis2"]["range"] = y2_range

        return {
            "task_dir": task_dir,
            "config_found": cfg["config_found"],
            "figure": {"data": traces, "layout": layout},
            "trace_stats": trace_stats,
        }
    except HTTPException:
        raise
    except Exception as e:
        tb = traceback.format_exc().splitlines()[-3:]
        raise HTTPException(status_code=500, detail=f"曲线解析异常 ({type(e).__name__}): {e} | {' '.join(tb)}")


_RE_DB3_EXPORT_PCD = re.compile(
    r"^(.+)_(\d{8})_(\d{6})_(\d{3})\.pcd$",
    re.IGNORECASE,
)


def _parse_flexible_task_dt(ts_str: str, is_end: bool = False) -> Optional[datetime]:
    s = (ts_str or "").strip()
    if not s:
        return None
    m = re.search(
        r"(\d{4})-(\d{2})-(\d{2})[-\sT](\d{1,2}):(\d{2}):(\d{2})(?:[.:](\d{1,6}))?",
        s,
    )
    if not m:
        return None
    y, mo, d, hh, mi, ss = (int(m.group(i)) for i in range(1, 7))
    frac = m.group(7)
    if frac is not None:
        us = int(frac.ljust(6, "0")[:6])
    else:
        us = 999999 if is_end else 0
    try:
        return datetime(y, mo, d, hh, mi, ss, us)
    except ValueError:
        return None


def _find_db3_exported_pcds_for_task(
    abs_log_dir: str,
    task_begin_time: str,
    task_end_time: str,
) -> List[Dict[str, Any]]:
    """扫描当前单号 -db3 目录内导出的雷达帧 PCD，按任务起止时间范围筛选（仅返回元数据，不预加载点云）。"""
    db3_dir = ""
    for name in ("-db3", ".db3"):
        cand = os.path.join(abs_log_dir, name)
        if os.path.isdir(cand):
            db3_dir = cand
            break
    if not db3_dir:
        return []

    begin_dt = _parse_flexible_task_dt(task_begin_time, is_end=False)
    end_dt = _parse_flexible_task_dt(task_end_time, is_end=True)
    if begin_dt is not None and end_dt is None:
        end_dt = begin_dt + timedelta(seconds=120)

    matched: List[Tuple[datetime, str, Dict[str, Any]]] = []
    for fn in os.listdir(db3_dir):
        if not fn.lower().endswith(".pcd"):
            continue
        m = _RE_DB3_EXPORT_PCD.match(fn)
        if not m:
            continue
        radar_name, ymd, hms, ms_s = m.groups()
        try:
            frame_dt = datetime(
                int(ymd[0:4]), int(ymd[4:6]), int(ymd[6:8]),
                int(hms[0:2]), int(hms[2:4]), int(hms[4:6]),
                int(ms_s) * 1000,
            )
        except ValueError:
            continue

        if begin_dt is not None and frame_dt < begin_dt:
            continue
        if end_dt is not None and frame_dt > end_dt:
            continue

        fpath = os.path.abspath(os.path.join(db3_dir, fn))
        if not os.path.isfile(fpath):
            continue

        matched.append((
            frame_dt,
            radar_name,
            {
                "radar_name": radar_name,
                "time_str": f"{hms[0:2]}:{hms[2:4]}:{hms[4:6]}.{ms_s}",
                "filename": fn,
                "path": fpath,
            },
        ))

    matched.sort(key=lambda x: (x[0], x[1]))
    return [item for _, _, item in matched]


@app.get("/api/pcds")
def get_task_pcds(
    log_dir: str = Query(...),
    task_seq: int = Query(...),
    task_begin_time: str = Query(""),
    task_end_time: str = Query(""),
    log_path: str = Query(""),
    task_line_num: int = Query(1),
    next_task_line_num: int = Query(0),
    no_csv: bool = Query(False),
    radar_mode: str = Query("auto"),
    radar_field: str = Query(""),
    front_values: str = Query(""),
    rear_values: str = Query(""),
    split_axis: str = Query("x"),
    split_val: float = Query(0.0),
    swap_radar: bool = Query(False),
):
    try:
        abs_log_dir = os.path.abspath(log_dir)
        roots = [abs_log_dir]
        # 若当前目录位于 workspace 归档内，严格限定只扫本包内部，避免串扫同车号其他历史包
        if not _is_subpath(abs_log_dir, WORKSPACE_DIR):
            parent = os.path.dirname(abs_log_dir)
            if parent and os.path.isdir(parent):
                roots.append(parent)
            if log_path:
                lp_parent = os.path.dirname(os.path.dirname(log_path))
                if lp_parent and os.path.isdir(lp_parent):
                    roots.append(lp_parent)

        real_log_path = _resolve_log_file(abs_log_dir, log_path) or log_path
        pcd_dirs, matched, all_pcds = find_pcd_files_for_task(
            roots,
            task_seq,
            task_begin_time,
            log_path=real_log_path,
            fallback_when_unmatched=no_csv,
        )

        loaded_layers = []
        for item in matched:
            try:
                parsed = load_pcd_xyz(
                    item["path"],
                    role=item["role"],
                    radar_mode=radar_mode,
                    radar_field=radar_field,
                    front_values=front_values,
                    rear_values=rear_values,
                    split_axis=split_axis,
                    split_val=split_val,
                    swap_radar=swap_radar,
                )
                parsed["role"] = item["role"]
                parsed["dir"] = item["dir"]
                parsed["source"] = item.get("source", "")
                loaded_layers.append(parsed)
            except Exception as e:
                loaded_layers.append({
                    "role": item["role"],
                    "filename": item["filename"],
                    "path": item["path"],
                    "error": str(e),
                })        

        compensation = _extract_first_disable_compensation(
            log_dir=abs_log_dir,
            log_path=log_path,
            task_line_num=task_line_num,
            next_task_line_num=next_task_line_num,
            task_end_time=task_end_time,
        )

        db3_pcds = _find_db3_exported_pcds_for_task(
            abs_log_dir,
            task_begin_time,
            task_end_time,
        )

        return {
            "pcd_dirs": pcd_dirs,
            "layers": loaded_layers,
            "all_pcd_files": all_pcds,
            "db3_pcds": db3_pcds,
            "compensation": compensation,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"PCD 加载异常 ({type(e).__name__}): {e}")


@app.get("/api/pcd_single")
def get_single_pcd(
    path: str = Query(...),
    radar_mode: str = Query("auto"),
    radar_field: str = Query(""),
    front_values: str = Query(""),
    rear_values: str = Query(""),
    split_axis: str = Query("x"),
    split_val: float = Query(0.0),
    swap_radar: bool = Query(False),
):
    if not os.path.isfile(path) or not path.lower().endswith(".pcd"):
        raise HTTPException(status_code=404, detail=f"PCD 文件不存在: {path}")
    try:
        low = os.path.basename(path).lower()
        if "template" in low:
            role = "template"
        elif "after_disable" in low:
            role = "after_disable"
        elif "first_frame" in low:
            role = "first_frame"
        else:
            role = "custom"
        data = load_pcd_xyz(
            path,
            role=role,
            radar_mode=radar_mode,
            radar_field=radar_field,
            front_values=front_values,
            rear_values=rear_values,
            split_axis=split_axis,
            split_val=split_val,
            swap_radar=swap_radar,
        )
        data["role"] = role
        return data
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"读取 PCD 失败: {e}")    


_LOG_INDEX_CACHE: Dict[str, Dict[str, Any]] = {}
_LOG_SEARCH_CACHE: Dict[Tuple[str, float, int, str], array] = {}
_LOG_INDEX_STRIDE = 500


def _get_log_index(real_path: str) -> Dict[str, Any]:
    """按每 500 行记录一次字节偏移，支持数百万行日志毫秒级随机跳转"""
    st = os.stat(real_path)
    sig = (st.st_mtime, st.st_size)
    cached = _LOG_INDEX_CACHE.get(real_path)
    if cached and cached["sig"] == sig:
        return cached

    checkpoints = [0]
    total_lines = 0
    offset = 0
    chunk_size = 4 * 1024 * 1024
    last_byte_was_nl = True

    with open(real_path, "rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            last_byte_was_nl = chunk.endswith(b"\n")
            pos = 0
            while True:
                idx = chunk.find(b"\n", pos)
                if idx == -1:
                    break
                total_lines += 1
                next_off = offset + idx + 1
                if total_lines % _LOG_INDEX_STRIDE == 0:
                    checkpoints.append(next_off)
                pos = idx + 1
            offset += len(chunk)

    if offset > 0 and not last_byte_was_nl:
        total_lines += 1

    if len(_LOG_INDEX_CACHE) >= 8:
        _LOG_INDEX_CACHE.pop(next(iter(_LOG_INDEX_CACHE)))

    info = {
        "sig": sig,
        "total_lines": total_lines,
        "checkpoints": checkpoints,
        "stride": _LOG_INDEX_STRIDE,
    }
    _LOG_INDEX_CACHE[real_path] = info
    return info


def _read_log_range(real_path: str, start_line: int, count: int) -> Tuple[int, int, List[Dict[str, Any]]]:
    idx_info = _get_log_index(real_path)
    total = idx_info["total_lines"]
    if total == 0:
        return 1, 0, []

    start_line = max(1, min(int(start_line), total))
    count = max(1, min(int(count), 2000))

    stride = idx_info["stride"]
    cp_idx = min((start_line - 1) // stride, len(idx_info["checkpoints"]) - 1)
    cp_line = cp_idx * stride + 1
    cp_offset = idx_info["checkpoints"][cp_idx]

    lines: List[Dict[str, Any]] = []
    with open(real_path, "rb") as f:
        f.seek(cp_offset)
        cur_line = cp_line
        while cur_line < start_line:
            if not f.readline():
                break
            cur_line += 1
        while len(lines) < count:
            raw = f.readline()
            if not raw:
                break
            text = raw.decode("utf-8", errors="ignore").rstrip("\r\n")
            lines.append({"line": cur_line, "text": text})
            cur_line += 1

    return start_line, total, lines


@app.get("/api/raw_log")
def get_raw_log(
    log_dir: str = Query(...),
    log_path: str = Query(""),
    line_num: int = Query(1),
    count: int = Query(400),
):
    """初始化整份原文日志索引，并返回以任务起始行为中心的初始窗口"""
    real_path = _resolve_log_file(log_dir, log_path)
    if not real_path:
        raise HTTPException(status_code=404, detail=f"未找到原文日志: {log_path}")

    real_path, mapped_line = _resolve_continuous_raw_log(log_dir, real_path, line_num)

    idx_info = _get_log_index(real_path)
    total = idx_info["total_lines"]
    anchor = max(1, min(int(mapped_line or 1), max(1, total)))
    half = max(50, count // 2)
    start_line = max(1, anchor - half)
    actual_start, total, lines = _read_log_range(real_path, start_line, count)

    return {
        "log_path": real_path,
        "total_lines": total,
        "anchor_line": anchor,
        "start_line": actual_start,
        "end_line": actual_start + len(lines) - 1 if lines else actual_start,
        "lines": lines,
    }


@app.get("/api/raw_log_slice")
def get_raw_log_slice(
    log_path: str = Query(...),
    start_line: int = Query(1),
    count: int = Query(400),
):
    """虚拟滚动按需读取指定行号区间"""
    if not os.path.isfile(log_path):
        raise HTTPException(status_code=404, detail=f"日志文件不存在: {log_path}")
    actual_start, total, lines = _read_log_range(log_path, start_line, count)
    return {
        "log_path": log_path,
        "total_lines": total,
        "start_line": actual_start,
        "end_line": actual_start + len(lines) - 1 if lines else actual_start,
        "lines": lines,
    }


@app.get("/api/raw_log_search")
def search_raw_log(
    log_path: str = Query(...),
    keyword: str = Query(...),
    from_line: int = Query(1),
    mode: str = Query("nearest"),
):
    """全文关键词定位（不删行），缓存命中行号以实现毫秒级上一个/下一个跳转"""
    if not os.path.isfile(log_path):
        raise HTTPException(status_code=404, detail=f"日志文件不存在: {log_path}")

    kw = keyword.strip()
    if not kw:
        return {"total": 0, "match_index": 0, "line": 0}

    st = os.stat(log_path)
    kw_low = kw.lower()
    cache_key = (log_path, st.st_mtime, st.st_size, kw_low)
    matches = _LOG_SEARCH_CACHE.get(cache_key)

    if matches is None:
        matches = array("I")
        kw_bytes = kw_low.encode("utf-8", errors="ignore")
        is_ascii = all(b < 128 for b in kw_bytes)
        with open(log_path, "rb") as f:
            if is_ascii:
                for line_no, raw in enumerate(f, start=1):
                    if kw_bytes in raw.lower():
                        matches.append(line_no)
            else:
                for line_no, raw in enumerate(f, start=1):
                    if kw_low in raw.decode("utf-8", errors="ignore").lower():
                        matches.append(line_no)
        if len(_LOG_SEARCH_CACHE) >= 12:
            _LOG_SEARCH_CACHE.pop(next(iter(_LOG_SEARCH_CACHE)))
        _LOG_SEARCH_CACHE[cache_key] = matches

    total = len(matches)
    if total == 0:
        return {"total": 0, "match_index": 0, "line": 0}

    if mode == "next":
        pos = bisect.bisect_right(matches, from_line)
        if pos >= total:
            pos = 0
    elif mode == "prev":
        pos = bisect.bisect_left(matches, from_line) - 1
        if pos < 0:
            pos = total - 1
    else:
        pos = bisect.bisect_left(matches, from_line)
        if pos >= total:
            pos = 0

    return {
        "total": total,
        "match_index": pos + 1,
        "line": int(matches[pos]),
    }