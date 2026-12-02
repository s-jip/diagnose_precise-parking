#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
OpenCode 专用日志解析与摘要入口：
1. 自动解压目录下的 .zip 文件（.tar.gz 交由 run.sh 自动处理）
2. 转为绝对路径并调用 run.sh 执行解析与统计
3. 按目标时间窗口和设备号筛选候选任务，输出精简摘要供大模型读取
"""
import argparse
import json
import os
import subprocess
import sys
import zipfile
from datetime import datetime, timedelta
import pandas as pd

# 需要保留给大模型看的核心字段（剔除全空列和冗余坐标）
KEY_COLUMNS = [
    "task_seq", "license_plate", "project_name", "software_version",
    "task_begin_time", "task_end_time", "target_device_id", "block_num", "lane_id",
    "work_status", "container_type", "is_reverse", "driving_direction",
    "precise_parking_mode", "qc_rmg_init_status", "reset_reason",
    "process_time[ms]", "spreader_guide_dist",
    "remain_dist_afterDisable", "guide_dist_afterDisable",
    "match_x_afterDisable", "match_x_afterReadyToLeave",
    "Precise_Parking_Results", "log_path", "task_line_num", "plot_cmd"
]


def unzip_all_in_dir(target_dir: str) -> None:
    """递归解压目录下所有 .zip 文件到同名子目录（已解压则跳过）"""
    for root, _, files in os.walk(target_dir):
        for fname in files:
            if fname.lower().endswith(".zip"):
                zip_path = os.path.join(root, fname)
                extract_dir = os.path.join(root, os.path.splitext(fname)[0])
                if os.path.exists(extract_dir) and os.listdir(extract_dir):
                    continue
                os.makedirs(extract_dir, exist_ok=True)
                with zipfile.ZipFile(zip_path, "r") as zf:
                    zf.extractall(extract_dir)


def parse_csv_time(val: str):
    if pd.isna(val):
        return None
    for fmt in ("%Y-%m-%d-%H:%M:%S:%f", "%Y-%m-%d-%H:%M:%S"):
        try:
            return datetime.strptime(str(val).strip(), fmt)
        except ValueError:
            continue
    return None


def main():
    parser = argparse.ArgumentParser(description="精停日志解析与候选任务摘要工具")
    parser.add_argument("log_dir", help="日志存放目录（支持相对路径，内部自动转绝对路径）")
    parser.add_argument("--run-sh", default="./run.sh", help="run.sh 脚本路径")
    parser.add_argument("--project", default="", help="可选：项目名，如 XYB")
    parser.add_argument("--time", default="", help="问题发生时间，格式 'YYYY-MM-DD HH:MM:SS' 或 'HH:MM'")
    parser.add_argument("--window-min", type=int, default=10, help="时间匹配窗口（前后分钟数，默认10）")
    parser.add_argument("--device", default="", help="可选：目标设备号过滤，如 710L")
    parser.add_argument("--skip-parse", action="store_true", help="若已有统计CSV，跳过 run.sh 直接筛选")
    args = parser.parse_args()

    abs_log_dir = os.path.abspath(args.log_dir)
    abs_run_sh = os.path.abspath(args.run_sh)
    csv_path = os.path.join(abs_log_dir, "uto_precise_parking_all_logs_statistics.csv")

    if not args.skip_parse or not os.path.exists(csv_path):
        unzip_all_in_dir(abs_log_dir)
        cmd = ["bash", abs_run_sh, abs_log_dir]
        if args.project:
            cmd.append(args.project)
        # 屏蔽冗长终端输出，失败时才打印错误，避免撑爆 Agent 上下文
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if proc.returncode != 0:
            print(json.dumps({"error": "run.sh 执行失败", "stderr": proc.stderr[-1500:]}, ensure_ascii=False))
            sys.exit(1)

    if not os.path.exists(csv_path):
        print(json.dumps({"error": f"未找到统计结果文件: {csv_path}"}, ensure_ascii=False))
        sys.exit(1)

    df = pd.read_csv(csv_path)
    total_tasks = len(df)
    result_counts = df["Precise_Parking_Results"].fillna("NULL").value_counts().to_dict()

    filtered = df.copy()
    if args.device:
        filtered = filtered[filtered["target_device_id"].astype(str).str.contains(args.device, case=False, na=False)]

    if args.time:
        t_str = args.time.strip()
        target_dt = None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d-%H:%M:%S"):
            try:
                target_dt = datetime.strptime(t_str, fmt)
                break
            except ValueError:
                continue

        def match_time(row):
            tb = parse_csv_time(row.get("task_begin_time"))
            te = parse_csv_time(row.get("task_end_time"))
            if target_dt:
                delta = timedelta(minutes=args.window_min)
                return (tb and abs(tb - target_dt) <= delta) or (te and abs(te - target_dt) <= delta)
            # 若只传了 "HH:MM"，按字符串子串兜底匹配
            return (t_str in str(row.get("task_begin_time", ""))) or (t_str in str(row.get("task_end_time", "")))

        filtered = filtered[filtered.apply(match_time, axis=1)]

    # 仅保留关键字段，清理 NaN
    cols = [c for c in KEY_COLUMNS if c in filtered.columns]
    candidates = []
    for _, row in filtered[cols].head(10).iterrows():
        item = {k: (None if pd.isna(v) else v) for k, v in row.items()}
        candidates.append(item)

    summary = {
        "csv_path": csv_path,
        "total_tasks": total_tasks,
        "result_distribution": result_counts,
        "matched_count": len(filtered),
        "candidates": candidates,
    }
    out_json = os.path.join(abs_log_dir, "agent_summary.json")
    with open(out_json, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)

    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()