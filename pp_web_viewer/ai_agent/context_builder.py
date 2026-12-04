import json
from pathlib import Path
from typing import Any, Dict, List

from .config import RULES_DIR


def load_rules_text() -> str:
    """按固定顺序读取 ai_agent/rules/ 下的全部 Markdown 规则。"""
    if not RULES_DIR.is_dir():
        return ""
    preferred = ["sop.md", "fault_dict.md", "pcd_rules.md"]
    files: List[Path] = []
    seen = set()
    for name in preferred:
        p = RULES_DIR / name
        if p.is_file():
            files.append(p)
            seen.add(p.name)
    for p in sorted(RULES_DIR.glob("*.md")):
        if p.name not in seen:
            files.append(p)

    chunks = []
    for p in files:
        try:
            text = p.read_text(encoding="utf-8").strip()
            if text:
                chunks.append(text)
        except Exception:
            continue
    return "\n\n---\n\n".join(chunks)


def format_context_snapshot(context: Dict[str, Any]) -> str:
    """将网页当前现场打包为紧凑的结构化文本。"""
    lines: List[str] = ["【当前分析台现场信息】"]
    log_dir = context.get("log_dir") or ""
    if log_dir:
        lines.append(f"- 当前日志目录: {log_dir}")
        csv_candidate = Path(log_dir) / "uto_precise_parking_all_logs_statistics.csv"
        if csv_candidate.is_file():
            lines.append(f"- 统计 CSV 路径: {csv_candidate}")

    lines.append(f"- 当前模式: {'有统计CSV' if context.get('has_csv', True) else '无CSV降级模式'} | 当前页签: {context.get('current_tab', '-')}")

    summary = context.get("dataset_summary")
    if isinstance(summary, dict) and summary.get("total_tasks") is not None:
        lines.append(
            f"- 本包任务总览: 共 {summary.get('total_tasks')} 次 | "
            f"结果分布: {json.dumps(summary.get('result_counts', {}), ensure_ascii=False)}"
        )
        abnormal = summary.get("abnormal_samples") or []
        if abnormal:
            lines.append(f"- 异常任务索引(最多前20条): {json.dumps(abnormal[:20], ensure_ascii=False)}")

    task = context.get("current_task")
    if isinstance(task, dict) and task:
        compact_task = {k: v for k, v in task.items() if v not in (None, "", "null") and not str(k).startswith("_")}
        lines.append(f"- 当前选中任务: {json.dumps(compact_task, ensure_ascii=False)}")
        if context.get("next_task_line_num"):
            lines.append(f"- 下一任务起始行(本任务日志上界参考): {context.get('next_task_line_num')}")
    else:
        lines.append("- 当前选中任务: 尚未选中具体任务")

    raw_log = context.get("raw_log")
    if isinstance(raw_log, dict) and raw_log.get("log_path"):
        lines.append(
            f"- 当前原文日志: {raw_log.get('log_path')} "
            f"(总行数={raw_log.get('total_lines', '-')}, 任务起始行={raw_log.get('anchor', '-')})"
        )

    comp = context.get("compensation")
    if isinstance(comp, dict):
        lines.append(f"- 点云补偿状态: {json.dumps(comp, ensure_ascii=False)}")

    pcd_layers = context.get("pcd_layers")
    if isinstance(pcd_layers, list) and pcd_layers:
        lines.append(f"- 已加载 PCD 图层({len(pcd_layers)}个): {json.dumps(pcd_layers, ensure_ascii=False)}")

    return "\n".join(lines)


def build_prompt(question: str, context: Dict[str, Any], include_rules: bool = True) -> str:
    """组装发给 OpenCode 的最终消息（确保不以 '-' 开头）。"""
    parts: List[str] = []
    if include_rules:
        rules_text = load_rules_text()
        if rules_text:
            parts.append("【系统规则与排查SOP】\n" + rules_text)

    parts.append(format_context_snapshot(context))
    parts.append("【用户问题】\n" + question.strip())
    return "\n\n".join(parts)