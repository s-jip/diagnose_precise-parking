import os
import shutil
from pathlib import Path

AI_AGENT_DIR = Path(__file__).resolve().parent
RULES_DIR = AI_AGENT_DIR / "rules"
READONLY_CONFIG_PATH = AI_AGENT_DIR / "opencode.json"

# 启用只读权限配置（多人使用时强烈建议保持 True）
USE_READONLY_CONFIG = True

# 多人使用时的最大并发分析数（超出后自动排队，避免打爆免费模型限流）
MAX_CONCURRENT_REQUESTS = 2

# 单次模型调用超时时间（秒）
SINGLE_RUN_TIMEOUT_SEC = 180

# 可选指定 OpenCode 内置只读 agent 名（留空则走默认 agent + opencode.json 权限控制）
OPENCODE_AGENT_NAME = os.environ.get("PP_OPENCODE_AGENT", "").strip()

# 可选模型清单（保持 FREE_MODELS 变量名以兼容 router.py）
FREE_MODELS = [
    {"id": "deepseek/deepseek-flash", "label": "DeepSeek Flash (自有API · 推荐主力)", "vl": False},
    {"id": "deepseek/deepseek-v4-pro", "label": "DeepSeek V4 Pro (自有API · 深度排查)", "vl": False},
    {"id": "opencode/deepseek-v4.1-flash-free", "label": "DeepSeek V4.1 Flash (OpenCode 免费池)", "vl": False},
    {"id": "opencode/big-pickle", "label": "Big Pickle (OpenCode 免费池)", "vl": False},
    {"id": "opencode/mimo-v2.6-flash-free", "label": "MiMo-V2.6-Flash (OpenCode 免费池)", "vl": False},
    {"id": "opencode/nemotron-3.5-super-vl-free", "label": "Nemotron 3.5 Super VL (免费多模态)", "vl": True},
]

# 当前免费池在冷却期，先默认走自有 DeepSeek Flash 立即跑通；
# 明天免费池恢复后，如果想优先白嫖免费额度，可把默认改成 "opencode/deepseek-v4.1-flash-free"
DEFAULT_MODEL = "deepseek/deepseek-flash"

# 免费池共用额度，只需留 1 个免费模型尝试，失败后直接切自有 API 兜底
FALLBACK_MODEL_ORDER = [
    "opencode/deepseek-v4.1-flash-free",
    "deepseek/deepseek-flash",
]


def resolve_opencode_bin() -> str:
    """查找 opencode 可执行文件，兼容非登录 Shell 下 PATH 不含 ~/.opencode/bin 的情况。"""
    candidates = [
        os.environ.get("OPENCODE_BIN", "").strip(),
        shutil.which("opencode") or "",
        str(Path.home() / ".opencode" / "bin" / "opencode"),
        "/home/uto/.opencode/bin/opencode",
    ]
    for path in candidates:
        if path and Path(path).is_file() and os.access(path, os.X_OK):
            return path
    return ""