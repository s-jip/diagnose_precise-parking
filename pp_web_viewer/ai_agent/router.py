import json
from typing import Any, Dict

from fastapi import APIRouter
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from .config import DEFAULT_MODEL, FREE_MODELS, resolve_opencode_bin
from .runner import stream_agent_chat

router = APIRouter(prefix="/api/agent", tags=["ai_agent"])


class AgentChatRequest(BaseModel):
    question: str = Field(..., min_length=1, description="用户提问")
    model: str = Field(default=DEFAULT_MODEL, description="选用的模型 ID")
    session_id: str = Field(default="", description="OpenCode 会话 ID，用于多轮续聊")
    auto_fallback: bool = Field(default=True, description="主模型失败时自动切换备用免费模型")
    context: Dict[str, Any] = Field(default_factory=dict, description="当前网页现场上下文")


@router.get("/models")
def get_agent_models():
    bin_path = resolve_opencode_bin()
    return {
        "available": bool(bin_path),
        "opencode_bin": bin_path,
        "default_model": DEFAULT_MODEL,
        "models": FREE_MODELS,
    }


@router.post("/chat")
async def agent_chat(req: AgentChatRequest):
    async def event_stream():
        async for evt in stream_agent_chat(
            question=req.question,
            context=req.context,
            model=req.model,
            session_id=req.session_id,
            auto_fallback=req.auto_fallback,
        ):
            payload = json.dumps(evt, ensure_ascii=False)
            yield f"data: {payload}\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )