import asyncio
import json
import os
from pathlib import Path
from typing import Any, AsyncGenerator, Dict, List, Optional

from .config import (
    DEFAULT_MODEL,
    FALLBACK_MODEL_ORDER,
    MAX_CONCURRENT_REQUESTS,
    OPENCODE_AGENT_NAME,
    READONLY_CONFIG_PATH,
    SINGLE_RUN_TIMEOUT_SEC,
    USE_READONLY_CONFIG,
    discover_models,
    is_opencode_free_pool,
    resolve_opencode_bin,
)
from .context_builder import build_prompt


MAX_TOOL_CALLS_PER_RUN = 20

_CONCURRENCY_SEM: Optional[asyncio.Semaphore] = None


def _get_concurrency_sem() -> asyncio.Semaphore:
    global _CONCURRENCY_SEM
    if _CONCURRENCY_SEM is None:
        _CONCURRENCY_SEM = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)
    return _CONCURRENCY_SEM


def _pick_cwd(context: Dict[str, Any]) -> str:
    """将工作目录限定在当前日志目录内，降低误触源码目录的风险。"""
    log_dir = (context.get("log_dir") or "").strip()
    if log_dir and Path(log_dir).is_dir():
        return log_dir
    raw_log_path = ((context.get("raw_log") or {}).get("log_path") or "").strip()
    if raw_log_path and Path(raw_log_path).is_file():
        return str(Path(raw_log_path).parent)
    return str(Path(__file__).resolve().parent)


def _build_model_chain(requested_model: str, auto_fallback: bool, available_ids: List[str]) -> List[str]:
    primary = (requested_model or DEFAULT_MODEL).strip() or DEFAULT_MODEL
    if not auto_fallback:
        return [primary]

    avail_set = set(available_ids)
    chain = [primary]
    for m in FALLBACK_MODEL_ORDER:
        if m in chain:
            continue
        # 若动态探测到了本机可用列表，仅纳入当前确实存在的回退模型
        if avail_set and m not in avail_set:
            continue
        chain.append(m)
    return chain


def _is_free_pool_rate_limit(model_id: str, error_type: str, status: Optional[int], error_msg: str) -> bool:
    if not is_opencode_free_pool(model_id):
        return False
    et = (error_type or "").lower()
    msg = (error_msg or "").lower()
    if "free-limit" in et or "freeusagelimit" in msg or "free usage limit" in msg:
        return True
    if status == 429:
        return True
    return False


def _format_retry_after(ms: Optional[int]) -> str:
    if not isinstance(ms, (int, float)) or ms <= 0:
        return ""
    secs = int(ms // 1000)
    if secs >= 3600:
        return f"约 {secs / 3600:.1f} 小时"
    if secs >= 60:
        return f"约 {secs // 60} 分钟"
    return f"约 {secs} 秒"


def _format_tool_summary(part: Dict[str, Any]) -> str:
    tool_name = str(part.get("tool") or part.get("name") or "tool")
    state = part.get("state") if isinstance(part.get("state"), dict) else {}
    status = str(state.get("status") or "")
    title = str(state.get("title") or "").strip()
    inp = state.get("input") if isinstance(state.get("input"), dict) else {}
    err = state.get("error")

    detail = ""
    if title and title.lower() != tool_name.lower():
        detail = title
    else:
        brief_keys = ["name", "filePath", "path", "pattern", "query", "command", "cmd", "include"]
        kv = []
        for k in brief_keys:
            if k in inp and inp[k] not in (None, ""):
                val = str(inp[k]).replace("\n", " ")
                if len(val) > 60:
                    val = val[:60] + "..."
                kv.append(f"{k}={val}")
        if kv:
            detail = ", ".join(kv[:2])
        elif inp:
            raw_inp = json.dumps(inp, ensure_ascii=False)
            detail = raw_inp[:80] + ("..." if len(raw_inp) > 80 else "")

    base = f"{tool_name}({detail})" if detail else tool_name
    if err:
        err_s = str(err).replace("\n", " ")[:80]
        return f"{base} [失败: {err_s}]"
    if status and status not in ("completed", "running"):
        return f"{base} [{status}]"
    return base


async def _terminate_proc(proc: Optional[asyncio.subprocess.Process]) -> None:
    if not proc or proc.returncode is not None:
        return
    try:
        proc.terminate()
        await asyncio.wait_for(proc.wait(), timeout=2.0)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


async def _run_single_attempt(
    bin_path: str,
    model_id: str,
    prompt: str,
    session_id: str,
    cwd: str,
) -> AsyncGenerator[Dict[str, Any], None]:
    cmd = [
        bin_path,
        "run",
        "--format",
        "json",
        "--archived",
        "--auto",
        "-m",
        model_id,
    ]
    if OPENCODE_AGENT_NAME:
        cmd.extend(["--agent", OPENCODE_AGENT_NAME])
    if session_id:
        cmd.extend(["-s", session_id])
    cmd.append(prompt)

    env = os.environ.copy()
    if USE_READONLY_CONFIG and READONLY_CONFIG_PATH.is_file():
        env["OPENCODE_CONFIG"] = str(READONLY_CONFIG_PATH)

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=cwd,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        limit=10 * 1024 * 1024,
    )

    stderr_chunks: List[str] = []

    async def _drain_stderr() -> None:
        assert proc.stderr is not None
        while True:
            raw = await proc.stderr.readline()
            if not raw:
                break
            stderr_chunks.append(raw.decode("utf-8", errors="replace"))

    stderr_task = asyncio.create_task(_drain_stderr())
    seen_text_parts: Dict[str, str] = {}
    seen_tool_ids = set()      # ← 新增
    tool_call_count = 0        # ← 新增
    has_text_output = False
    last_session_id = session_id
    last_error_msg = ""
    last_error_type = ""
    last_error_status: Optional[int] = None
    last_retry_after_ms: Optional[int] = None
    loop = asyncio.get_running_loop()
    deadline = loop.time() + SINGLE_RUN_TIMEOUT_SEC

    try:
        assert proc.stdout is not None
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                await _terminate_proc(proc)
                yield {
                    "type": "attempt_failed",
                    "has_output": has_text_output,
                    "error": f"模型 {model_id} 响应超时（>{SINGLE_RUN_TIMEOUT_SEC}s）",
                    "error_type": "timeout",
                    "status": None,
                    "retry_after_ms": None,
                }
                return

            try:
                raw_line = await asyncio.wait_for(proc.stdout.readline(), timeout=remaining)
            except asyncio.TimeoutError:
                await _terminate_proc(proc)
                yield {
                    "type": "attempt_failed",
                    "has_output": has_text_output,
                    "error": f"模型 {model_id} 响应超时（>{SINGLE_RUN_TIMEOUT_SEC}s）",
                    "error_type": "timeout",
                    "status": None,
                    "retry_after_ms": None,
                }
                return

            if not raw_line:
                break

            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue

            try:
                evt = json.loads(line)
            except json.JSONDecodeError:
                continue

            sid = evt.get("sessionID") or (evt.get("part") or {}).get("sessionID")
            if sid and sid != last_session_id:
                last_session_id = sid
                yield {"type": "session", "session_id": sid, "model": model_id}

            etype = evt.get("type", "")
            part = evt.get("part") if isinstance(evt.get("part"), dict) else {}

            if etype == "text":
                text = part.get("text") or ""
                if not text:
                    continue
                part_id = part.get("id") or "_default"
                prev = seen_text_parts.get(part_id, "")
                if prev and text.startswith(prev):
                    delta = text[len(prev):]
                else:
                    prefix = "\n\n" if (has_text_output and part_id not in seen_text_parts) else ""
                    delta = prefix + text
                seen_text_parts[part_id] = text
                if delta:
                    has_text_output = True
                    yield {"type": "delta", "text": delta}

            elif etype in ("tool_use", "tool-use", "tool"):
                state = part.get("state") if isinstance(part.get("state"), dict) else {}
                part_id = part.get("id")
                if part_id:
                    if part_id not in seen_tool_ids:
                        seen_tool_ids.add(part_id)
                        tool_call_count += 1
                else:
                    tool_call_count += 1

                yield {
                    "type": "tool",
                    "summary": _format_tool_summary(part),
                    "status": state.get("status") or "running",
                }

                if tool_call_count >= MAX_TOOL_CALLS_PER_RUN:
                    await _terminate_proc(proc)
                    yield {
                        "type": "attempt_failed",
                        "has_output": True,
                        "error": f"工具调用达到上限（{MAX_TOOL_CALLS_PER_RUN} 步）已自动熔断。请先在左侧选中具体任务再提问，或展开上方步骤查看卡在哪一步。",
                        "error_type": "tool_loop_limit",
                        "status": None,
                        "retry_after_ms": None,
                    }
                    return

            elif etype == "step_finish":
                tokens = part.get("tokens") if isinstance(part.get("tokens"), dict) else {}
                if tokens:
                    yield {"type": "meta", "model": model_id, "tokens": tokens, "reason": part.get("reason", "")}

            elif etype == "error":
                err_obj = evt.get("error") or part.get("error") or evt
                if isinstance(err_obj, dict):
                    last_error_type = str(err_obj.get("type") or "")
                    last_error_status = err_obj.get("status")
                    last_retry_after_ms = err_obj.get("retryAfterMs")
                    last_error_msg = err_obj.get("message") or json.dumps(err_obj, ensure_ascii=False)
                else:
                    last_error_msg = str(err_obj)

        await proc.wait()
        await stderr_task

        stderr_text = "".join(stderr_chunks).strip()
        if proc.returncode != 0 or (not has_text_output and (last_error_msg or stderr_text)):
            err_detail = last_error_msg or stderr_text[-500:] or f"退出码 {proc.returncode}"
            yield {
                "type": "attempt_failed",
                "has_output": has_text_output,
                "error": f"模型 {model_id} 调用失败: {err_detail}",
                "error_type": last_error_type,
                "status": last_error_status,
                "retry_after_ms": last_retry_after_ms,
            }
            return

        if not has_text_output:
            yield {
                "type": "attempt_failed",
                "has_output": False,
                "error": f"模型 {model_id} 未返回有效文本内容",
                "error_type": "empty_output",
                "status": None,
                "retry_after_ms": None,
            }
            return

        yield {"type": "attempt_ok", "model": model_id, "session_id": last_session_id}
    finally:
        await _terminate_proc(proc)
        if not stderr_task.done():
            stderr_task.cancel()


async def stream_agent_chat(
    question: str,
    context: Dict[str, Any],
    model: str = DEFAULT_MODEL,
    session_id: str = "",
    auto_fallback: bool = True,
) -> AsyncGenerator[Dict[str, Any], None]:
    bin_path = resolve_opencode_bin()
    if not bin_path:
        yield {"type": "error", "message": "未在服务端检测到 opencode 可执行文件，请检查安装路径。"}
        yield {"type": "done"}
        return

    sem = _get_concurrency_sem()
    if sem.locked():
        yield {"type": "status", "text": f"当前多人并发分析中（上限 {MAX_CONCURRENT_REQUESTS} 路），正在排队等待..."}

    async with sem:
        cwd = _pick_cwd(context)
        loop = asyncio.get_running_loop()
        discovered = await loop.run_in_executor(None, discover_models, False)
        available_ids = [m["id"] for m in discovered.get("models", [])]
        models_to_try = _build_model_chain(model, auto_fallback, available_ids)

        last_err = ""
        skip_opencode_free_pool = False
        attempt_num = 0

        for model_id in models_to_try:
            # 已经确认 OpenCode 免费池 429 耗尽，跳过同池中其余免费模型，直接尝试下一渠道
            if skip_opencode_free_pool and is_opencode_free_pool(model_id):
                continue

            attempt_num += 1
            use_sid = session_id if attempt_num == 1 else ""
            prompt = build_prompt(question=question, context=context, include_rules=(not bool(use_sid)))

            if attempt_num == 1:
                yield {"type": "status", "text": f"正在使用 {model_id} 查阅日志并分析..."}
            else:
                yield {"type": "status", "text": f"已自动切换至备用模型 {model_id} 重试..."}

            succeeded = False
            failed_with_partial = False

            async for evt in _run_single_attempt(bin_path, model_id, prompt, use_sid, cwd):
                et = evt.get("type")
                if et == "attempt_ok":
                    succeeded = True
                    yield {"type": "done", "model": evt.get("model"), "session_id": evt.get("session_id", "")}
                    return
                if et == "attempt_failed":
                    last_err = evt.get("error", "未知错误")
                    if evt.get("has_output"):
                        failed_with_partial = True
                        yield {"type": "error", "message": last_err}
                        yield {"type": "done", "model": model_id}
                        return

                    if _is_free_pool_rate_limit(
                        model_id,
                        evt.get("error_type", ""),
                        evt.get("status"),
                        last_err,
                    ):
                        skip_opencode_free_pool = True
                        cd = _format_retry_after(evt.get("retry_after_ms"))
                        cd_tip = f"（冷却{cd}）" if cd else ""
                        yield {
                            "type": "status",
                            "text": f"OpenCode 免费池触发 429 限流{cd_tip}，跳过同池其余免费模型，切换其他渠道...",
                        }
                    break
                yield evt

            if succeeded or failed_with_partial:
                return

        yield {"type": "error", "message": last_err or "所有候选模型均调用失败，请稍后重试。"}
        yield {"type": "done"}