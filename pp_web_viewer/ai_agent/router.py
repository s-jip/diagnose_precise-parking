import asyncio
import json
import traceback
from typing import Any, Dict

from fastapi import APIRouter, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from .config import DEFAULT_MODEL, discover_models, resolve_opencode_bin
from .runner import stream_agent_chat

router = APIRouter(prefix="/api/agent", tags=["ai_agent"])


class AgentChatRequest(BaseModel):
    question: str = Field(..., min_length=1, description="用户提问")
    model: str = Field(default=DEFAULT_MODEL, description="选用的模型 ID")
    session_id: str = Field(default="", description="OpenCode 会话 ID，用于多轮续聊")
    auto_fallback: bool = Field(default=True, description="主模型失败时自动切换备用模型")
    context: Dict[str, Any] = Field(default_factory=dict, description="当前网页现场上下文")


@router.get("/models")
def get_agent_models(refresh: bool = Query(default=False, description="是否忽略缓存重新读取 opencode models")):
    bin_path = resolve_opencode_bin()
    info = discover_models(force_refresh=refresh)
    return {
        "available": bool(bin_path),
        "opencode_bin": bin_path,
        "default_model": info["default_model"],
        "source": info["source"],
        "cached_at": info["cached_at"],
        "models": info["models"],
    }


@router.post("/chat")
async def agent_chat(req: AgentChatRequest):
    async def event_stream():
        queue: asyncio.Queue = asyncio.Queue()
        sentinel = object()

        async def _producer():
            try:
                async for evt in stream_agent_chat(
                    question=req.question,
                    context=req.context,
                    model=req.model,
                    session_id=req.session_id,
                    auto_fallback=req.auto_fallback,
                ):
                    await queue.put(evt)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                traceback.print_exc()
                await queue.put({
                    "type": "error",
                    "message": f"后端执行异常: {type(exc).__name__}: {exc}",
                })
                await queue.put({"type": "done"})
            finally:
                await queue.put(sentinel)

        task = asyncio.create_task(_producer())
        try:
            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=10.0)
                except asyncio.TimeoutError:
                    # 每 10 秒发送 SSE 注释心跳，防止代理或浏览器超时断开
                    yield ": keepalive\n\n"
                    continue

                if item is sentinel:
                    break
                payload = json.dumps(item, ensure_ascii=False)
                yield f"data: {payload}\n\n"
        finally:
            if not task.done():
                task.cancel()
                try:
                    await task
                except BaseException:
                    pass

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )