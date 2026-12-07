import json
import os
import re
from pathlib import Path
from typing import Any, Dict

JIRA_DIR = Path(__file__).resolve().parent
APP_ROOT = JIRA_DIR.parent
WORKSPACE_DIR = APP_ROOT / "workspace"
JIRA_DOWNLOAD_ROOT = WORKSPACE_DIR / "jira_downloads"

AUTH_CONFIG_PATH = JIRA_DIR / "jira_auth.local.json"
STORAGE_STATE_PATH = JIRA_DIR / "storage_state.json"
DEBUG_SCREENSHOT_PATH = JIRA_DIR / "last_login_debug.png"

DETAIL_URL_TEMPLATE = "https://ad.saicmaxus.com/dhomeJira/detail/?jiraId={jira_id}"
ARCHIVE_EXTENSIONS = (".tar.gz", ".tgz", ".zip", ".tar", ".7z", ".rar", ".gz")
ALL_FILE_EXTENSIONS = ARCHIVE_EXTENSIONS + (".db3", ".pcap", ".compressed", ".log", ".csv", ".pcd")

DEFAULT_AUTH_CONFIG: Dict[str, Any] = {
    "username": "",
    "password": "",
    "headless": True,
    "verify_ssl": False,
    "login_timeout_ms": 25000,
    "page_wait_ms": 15000,
    # 以下选择器留空时会自动识别常见登录表单；若贵司登录页结构特殊可手动指定 CSS 选择器
    "username_selector": "",
    "password_selector": "",
    "submit_selector": "",
}


def load_auth_config() -> Dict[str, Any]:
    cfg = dict(DEFAULT_AUTH_CONFIG)
    if AUTH_CONFIG_PATH.is_file():
        try:
            data = json.loads(AUTH_CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                cfg.update(data)
        except Exception:
            pass
    # 环境变量优先级高于配置文件
    if os.environ.get("JIRA_USERNAME"):
        cfg["username"] = os.environ["JIRA_USERNAME"].strip()
    if os.environ.get("JIRA_PASSWORD"):
        cfg["password"] = os.environ["JIRA_PASSWORD"]
    return cfg


def normalize_jira_id(raw: str) -> str:
    """支持输入 HH-257699、257699 或完整详情页 URL，统一提取标准单号。"""
    s = (raw or "").strip()
    if not s:
        return ""
    m_url = re.search(r"jiraId=([A-Za-z]+-\d+)", s, re.IGNORECASE)
    if m_url:
        return m_url.group(1).upper()
    m_id = re.search(r"([A-Za-z]+-\d+)", s)
    if m_id:
        return m_id.group(1).upper()
    if s.isdigit():
        return f"HH-{s}"
    return s