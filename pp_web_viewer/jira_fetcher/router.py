import asyncio
import threading
import uuid
from typing import Any, Dict

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from .browser_client import download_jira_file_sync, fetch_jira_issue_sync
from .config import STORAGE_STATE_PATH, load_auth_config

from .browser_client import (
    download_jira_file_sync,
    fetch_jira_issue_sync,
    get_or_fetch_jira_meta_sync,
)

router = APIRouter(prefix="/api/jira", tags=["jira_fetcher"])

_DOWNLOAD_JOBS: Dict[str, Dict[str, Any]] = {}
_JOBS_LOCK = threading.Lock()


class JiraFetchRequest(BaseModel):
    jira_id: str = Field(..., min_length=1, description="问题单号，例如 HH-257699")
    force_relogin: bool = Field(default=False, description="是否忽略缓存登录态强制重新登录")


class JiraDownloadRequest(BaseModel):
    jira_id: str = Field(..., min_length=1)
    file_url: str = Field(default="", description="日志压缩包 URL，可为空表示不下载日志包")
    filename: str = Field(default="", description="日志压缩包文件名")
    db3_url: str = Field(default="", description=".db3 数据包 URL，可为空表示不下载 .db3")
    db3_filename: str = Field(default="", description=".db3 数据包文件名")
    target_log_dir: str = Field(default="", description="当前已加载日志目录，仅补下 .db3 时用于定位落盘目录")
    auto_extract: bool = Field(default=True, description="下载后自动解压压缩包")
    project_name: str = Field(default="", description="项目名称/项目号")
    vehicle: str = Field(default="", description="车号")
    occur_time: str = Field(default="", description="发生时间")
    title: str = Field(default="", description="问题单标题")


@router.get("/status")
def jira_auth_status():
    cfg = load_auth_config()
    return {
        "has_credentials": bool((cfg.get("username") or "").strip() and cfg.get("password")),
        "has_cached_session": STORAGE_STATE_PATH.is_file(),
    }


@router.post("/reset_session")
def reset_jira_session():
    if STORAGE_STATE_PATH.is_file():
        STORAGE_STATE_PATH.unlink()
    return {"ok": True, "message": "已清除本地缓存登录态，下次查询将自动重新登录"}


@router.post("/fetch")
async def fetch_jira_issue(req: JiraFetchRequest):
    loop = asyncio.get_running_loop()
    try:
        return await loop.run_in_executor(None, fetch_jira_issue_sync, req.jira_id, req.force_relogin)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/download")
def start_jira_download(req: JiraDownloadRequest):
    if not (req.file_url or "").strip() and not (req.db3_url or "").strip():
        raise HTTPException(status_code=400, detail="请至少选择一个日志压缩包或 .db3 文件")

    job_id = uuid.uuid4().hex[:12]
    with _JOBS_LOCK:
        _DOWNLOAD_JOBS[job_id] = {
            "job_id": job_id,
            "status": "queued",
            "downloaded_bytes": 0,
            "total_bytes": 0,
            "percent": 0,
            "message": "任务已创建，准备下载...",
            "result": None,
            "error": "",
        }

    def _progress_cb(update: Dict[str, Any]) -> None:
        with _JOBS_LOCK:
            if job_id in _DOWNLOAD_JOBS:
                _DOWNLOAD_JOBS[job_id].update(update)

    def _worker() -> None:
        try:
            res = download_jira_file_sync(
                jira_id=req.jira_id,
                file_url=req.file_url,
                filename=req.filename,
                db3_url=req.db3_url,
                db3_filename=req.db3_filename,
                target_log_dir=req.target_log_dir,
                auto_extract=req.auto_extract,
                project_name=req.project_name,
                vehicle=req.vehicle,
                occur_time=req.occur_time,
                title=req.title,
                progress_cb=_progress_cb,
            )
            with _JOBS_LOCK:
                _DOWNLOAD_JOBS[job_id].update({
                    "status": "done",
                    "percent": 100,
                    "message": "下载与处理完成",
                    "result": res,
                })
        except Exception as exc:
            with _JOBS_LOCK:
                _DOWNLOAD_JOBS[job_id].update({
                    "status": "error",
                    "error": str(exc),
                    "message": f"下载失败: {exc}",
                })

    threading.Thread(target=_worker, daemon=True).start()
    return {"job_id": job_id}


@router.get("/download_status/{job_id}")
def get_jira_download_status(job_id: str):
    with _JOBS_LOCK:
        job = _DOWNLOAD_JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="未找到对应的下载任务")
    return job


class JiraSyncMetaRequest(BaseModel):
    log_dir: str = Field(default="", description="当前日志目录路径")
    jira_id: str = Field(..., min_length=1, description="问题单号，如 HH-257699")


@router.post("/sync_meta")
async def sync_jira_meta(req: JiraSyncMetaRequest):
    loop = asyncio.get_running_loop()
    try:
        return await loop.run_in_executor(None, get_or_fetch_jira_meta_sync, req.log_dir, req.jira_id)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))