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
    resolve_opencode_bin,
)
from .context_builder import build_prompt

_CONCURRENCY_SEM = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)


def _pick_cwd(context: Dict[str, Any]) -> str:
    """将工作目录限定在当前日志目录内，降低误触源码目录的风险。"""
    log_dir = (context.get("log_dir") or "").strip()
    if log_dir and Path(log_dir).is_dir():
        return log_dir
    raw_log_path = ((context.get("raw_log") or {}).get("log_path") or "").strip()
    if raw_log_path and Path(raw_log_path).is_file():
        return str(Path(raw_log_path).parent)
    return str(Path(__file__).resolve().parent)


def _build_model_chain(requested_model: str, auto_fallback: bool) -> List[str]:
    primary = (requested_model or DEFAULT_MODEL).strip() or DEFAULT_MODEL
    if not auto_fallback:
        return [primary]
    chain = [primary]
    for m in FALLBACK_MODEL_ORDER:
        if m not in chain:
            chain.append(m)
    return chain


def _format_tool_summary(part: Dict[str, Any]) -> str:
    tool_name = part.get("tool") or part.get("name") or "tool"
    state = part.get("state") if isinstance(part.get("state"), dict) else {}
    title = state.get("title") or ""
    inp = state.get("input") if isinstance(state.get("input"), dict) else {}
    if title:
        return f"{tool_name}: {title}"
    brief_keys = ["filePath", "path", "pattern", "query", "include", "command"]
    kv = [f"{k}={inp[k]}" for k in brief_keys if k in inp and inp[k] not in (None, "")]
    if kv:
        return f"{tool_name}({', '.join(kv[:2])})"
    return str(tool_name)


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
        limit=10 * 1024 * 1024,  # 10MB，防止单行大工具输出触发 LimitOverrunError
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
    has_text_output = False
    last_session_id = session_id
    last_error_msg = ""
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
                yield {
                    "type": "tool",
                    "summary": _format_tool_summary(part),
                    "status": state.get("status") or "running",
                }

            elif etype == "step_finish":
                tokens = part.get("tokens") if isinstance(part.get("tokens"), dict) else {}
                if tokens:
                    yield {"type": "meta", "model": model_id, "tokens": tokens, "reason": part.get("reason", "")}

            elif etype == "error":
                err_obj = evt.get("error") or part.get("error") or evt
                if isinstance(err_obj, dict):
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
            }
            return

        if not has_text_output:
            yield {
                "type": "attempt_failed",
                "has_output": False,
                "error": f"模型 {model_id} 未返回有效文本内容",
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

    if _CONCURRENCY_SEM.locked():
        yield {"type": "status", "text": f"当前多人并发分析中（上限 {MAX_CONCURRENT_REQUESTS} 路），正在排队等待..."}

    async with _CONCURRENCY_SEM:
        cwd = _pick_cwd(context)
        models_to_try = _build_model_chain(model, auto_fallback)
        last_err = ""

        for idx, model_id in enumerate(models_to_try):
            # 只有首次尝试且前端有有效 session_id 时才续聊；触发模型回退时开启新会话并注入完整规则
            use_sid = session_id if idx == 0 else ""
            prompt = build_prompt(question=question, context=context, include_rules=(not bool(use_sid)))

            if idx == 0:
                yield {"type": "status", "text": f"正在使用 {model_id} 查阅日志并分析..."}
            else:
                yield {"type": "status", "text": f"主模型不可用，已自动切换至备用模型 {model_id} 重试..."}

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
                    break
                yield evt

            if succeeded or failed_with_partial:
                return

        yield {"type": "error", "message": last_err or "所有候选免费模型均调用失败，请稍后重试。"}
        yield {"type": "done"}