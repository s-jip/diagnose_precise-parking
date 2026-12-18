import json
import re
from pathlib import Path
from typing import Any, Dict, List

from .config import RULES_DIR
from .curve_analyzer import build_curve_summary_text
from .log_analyzer import build_log_summary_text

SKILLS_DIR = RULES_DIR.parent / "skills"

_CURVE_HINTS = (
    "曲线", "引导距离", "精停完成", "驾驶模式", "接管", "动贝", "速度",
    "吊具", "装卸", "装箱", "卸箱", "loading", "unloading", "箱面补偿", "状态发布",
)
_LOG_HINTS = (
    "日志", "原文", "times begin", "enable", "arrival", "cloud_size",
    "crelidcloqueimp", "init value", "predict", "remain distance",
    "icp_score", "inlier", "std_dev", "response_status", "error", "报错",
    "行号", "触发", "未触发", "没触发", "qcid", "reqid", "lane",
)
_NO_TASK_HINTS = (
    "无次数", "没有次数", "没次数", "没有精停", "未触发", "没触发",
    "不在范围", "不在起止", "没有csv", "无csv", "没有曲线", "无曲线",
)


def _strip_frontmatter(md_text: str) -> str:
    text = md_text.strip()
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) == 3:
            return parts[2].strip()
    return text


def load_rules_text() -> str:
    """只加载总控 SOP 与轻量故障字典，不加载已移出的点云规则。"""
    if not RULES_DIR.is_dir():
        return ""
    chunks: List[str] = []
    for name in ("sop.md", "fault_dict.md"):
        p = RULES_DIR / name
        if not p.is_file():
            continue
        try:
            text = p.read_text(encoding="utf-8").strip()
            if text:
                chunks.append(text)
        except Exception:
            continue
    return "\n\n---\n\n".join(chunks)


def select_skills(question: str, context: Dict[str, Any]) -> List[str]:
    """按全局 3 条路由规则决定本次需要注入的技能列表（有序）。"""
    q = (question or "").lower()
    has_csv = bool(context.get("has_csv", True))
    has_task = isinstance(context.get("current_task"), dict) and bool(context.get("current_task"))

    want_curve = any(k in q for k in _CURVE_HINTS)
    want_log = any(k in q for k in _LOG_HINTS)
    no_task_scenario = (not has_csv) or (not has_task) or any(k in q for k in _NO_TASK_HINTS)

    # 规则 3：定向提问只加载对应范围的技能
    if want_curve and not want_log:
        return ["pp_curve"] if (has_csv and has_task) else ["pp_log"]
    if want_log and not want_curve:
        return ["pp_log"]

    # 规则 2：无曲线 / 无 CSV / 无对应次数 / 不在任务起止范围内 -> 直接看日志
    if no_task_scenario:
        return ["pp_log"]

    # 规则 1：常规排查 -> 先曲线、后日志
    return ["pp_curve", "pp_log"]


def load_skills_text(skill_names: List[str]) -> str:
    if not SKILLS_DIR.is_dir() or not skill_names:
        return ""
    chunks: List[str] = []
    for name in skill_names:
        p = SKILLS_DIR / name / "SKILL.md"
        if not p.is_file():
            continue
        try:
            text = _strip_frontmatter(p.read_text(encoding="utf-8"))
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
        meta_candidate = Path(log_dir) / ".jira_meta.json"
        if meta_candidate.is_file():
            try:
                jmeta = json.loads(meta_candidate.read_text(encoding="utf-8"))
                if isinstance(jmeta, dict):
                    jid = str(jmeta.get("jira_id") or "").strip()
                    jtitle = str(jmeta.get("title") or "").strip()
                    joccur = str(jmeta.get("occur_time") or "").strip()
                    if jid or jtitle:
                        lines.append(f"- 当前问题单: {jid} {jtitle}".strip())
                    if joccur:
                        lines.append(
                            f"- 问题单发生时间(权威时间基准): {joccur}"
                            f"（若标题/描述中的标注时间与发生时间不一致，一律优先相信发生时间 {joccur}）"
                        )
            except Exception:
                pass

    has_csv = context.get("has_csv", True)
    lines.append(
        f"- 当前模式: {'有统计CSV' if has_csv else '无CSV降级模式'} | "
        f"当前页签: {context.get('current_tab', '-')}"
    )

    summary = context.get("dataset_summary")
    if isinstance(summary, dict) and summary.get("total_tasks") is not None:
        lines.append(
            f"- 本包任务总览: 共 {summary.get('total_tasks')} 次 | "
            f"结果分布: {json.dumps(summary.get('result_counts', {}), ensure_ascii=False)}"
        )
        abnormal = summary.get("abnormal_samples") or []
        if abnormal:
            lines.append(f"- 异常任务索引(最多前10条): {json.dumps(abnormal[:10], ensure_ascii=False)}")

    task = context.get("current_task")
    if isinstance(task, dict) and task:
        compact_task = {
            k: v for k, v in task.items()
            if v not in (None, "", "null") and not str(k).startswith("_")
        }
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

    # 点云暂不自动排查，仅保留精简摘要用于给用户生成查看提示
    pcd_layers = context.get("pcd_layers")
    comp = context.get("compensation")
    pcd_cnt = len(pcd_layers) if isinstance(pcd_layers, list) else 0
    if pcd_cnt or isinstance(comp, dict):
        comp_brief = ""
        if isinstance(comp, dict) and comp.get("found"):
            comp_brief = f"，已提取补偿(x={comp.get('x')}cm, yaw={comp.get('yaw')}°)"
        lines.append(f"- 点云状态(仅供提示人工查看，禁止读PCD): 已匹配 {pcd_cnt} 个图层{comp_brief}")

    return "\n".join(lines)


def build_prompt(question: str, context: Dict[str, Any], include_rules: bool = True) -> str:
    """组装发给 OpenCode 的最终消息（确保不以 '-' 开头）。"""
    parts: List[str] = []
    selected_skills = select_skills(question, context)

    if include_rules:
        rules_text = load_rules_text()
        if rules_text:
            parts.append("【系统规则与总控SOP】\n" + rules_text)
        skills_text = load_skills_text(selected_skills)
        if skills_text:
            parts.append(f"【本次启用专项技能: {', '.join(selected_skills)}】\n" + skills_text)
    else:
        # 多轮追问时，若用户定向切换到某一专项问题，按需补充对应技能
        q = (question or "").lower()
        if any(k in q for k in _CURVE_HINTS) or any(k in q for k in _LOG_HINTS):
            skills_text = load_skills_text(selected_skills)
            if skills_text:
                parts.append(f"【补充专项技能: {', '.join(selected_skills)}】\n" + skills_text)

    parts.append(format_context_snapshot(context))

    if "pp_curve" in selected_skills:
        curve_summary = build_curve_summary_text(context)
        if curve_summary:
            parts.append(curve_summary)

    if "pp_log" in selected_skills:
        log_summary = build_log_summary_text(question, context)
        if log_summary:
            parts.append(log_summary)

    parts.append("【用户问题】\n" + question.strip())
    return "\n\n".join(parts)