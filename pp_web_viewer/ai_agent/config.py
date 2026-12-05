import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, List

AI_AGENT_DIR = Path(__file__).resolve().parent
RULES_DIR = AI_AGENT_DIR / "rules"
READONLY_CONFIG_PATH = AI_AGENT_DIR / "opencode.json"

# 启用只读权限配置（多人使用时强烈建议保持 True）
USE_READONLY_CONFIG = True

# 多人使用时的最大并发分析数（超出后自动排队）
MAX_CONCURRENT_REQUESTS = 2

# 单次模型调用超时时间（秒）
SINGLE_RUN_TIMEOUT_SEC = 180

# 动态拉取 opencode models 的缓存有效期（秒）
MODELS_CACHE_TTL_SEC = 300

# 可选指定 OpenCode 内置 agent 名（留空走默认 agent + opencode.json 权限控制）
OPENCODE_AGENT_NAME = os.environ.get("PP_OPENCODE_AGENT", "").strip()

# 首选默认模型（若不在当前可用列表内，则自动选列表第一个）
PREFERRED_DEFAULT_MODELS = [
    "deepseek/deepseek-flash",
    "opencode/deepseek-v4.1-flash-free",
]

# 自动回退优先顺序（默认不把高价 Pro 模型放进自动回退，防止误刷高费用）
# 当某 opencode/* 免费模型遇到单模型报错时会尝试下一个免费模型；
# 一旦遇到 provider.free-limit (429)，runner 会直接跳过所有剩余 opencode/* 免费池，直切下一个渠道
FALLBACK_MODEL_ORDER = [
    "opencode/deepseek-v4.1-flash-free",
    "opencode/big-pickle",
    "opencode/mimo-v2.6-flash-free",
    "deepseek/deepseek-flash",
]

# 可选的展示标签与排序加权（未在此登记的模型也会自动读入并按原 ID 展示）
MODEL_META_OVERRIDES: Dict[str, Dict[str, Any]] = {
    "deepseek/deepseek-flash": {"label": "DeepSeek Flash (自有API · 推荐主力)", "priority": 10},
    "deepseek/deepseek-v4-pro": {"label": "DeepSeek V4 Pro (自有API · 深度排查)", "priority": 20},
    "opencode/deepseek-v4.1-flash-free": {"label": "DeepSeek V4.1 Flash (OpenCode 免费池)", "priority": 30},
    "opencode/big-pickle": {"label": "Big Pickle (OpenCode 免费池)", "priority": 40},
    "opencode/mimo-v2.6-flash-free": {"label": "MiMo-V2.6-Flash (OpenCode 免费池)", "priority": 50},
    "opencode/flint-40b-free": {"label": "Flint 40B (OpenCode 免费池)", "priority": 60},
    "opencode/nemotron-3.5-lightning-free": {"label": "Nemotron 3.5 Lightning (OpenCode 免费池)", "priority": 70},
    "opencode/nemotron-3.5-super-vl-free": {"label": "Nemotron 3.5 Super VL (免费多模态)", "priority": 80, "vl": True},
}

# 当 opencode models 临时执行失败时的保底列表
STATIC_FALLBACK_MODEL_IDS = [
    "deepseek/deepseek-flash",
    "opencode/deepseek-v4.1-flash-free",
    "opencode/big-pickle",
]

_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._:@#-]+$")
_MODELS_CACHE_LOCK = threading.Lock()
_MODELS_CACHE: Dict[str, Any] = {"ts": 0.0, "models": [], "source": "init"}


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


def get_model_provider(model_id: str) -> str:
    return model_id.split("/", 1)[0].strip().lower() if "/" in model_id else ""


def is_opencode_free_pool(model_id: str) -> bool:
    """判断是否属于 OpenCode 共享免费额度池。"""
    return get_model_provider(model_id) == "opencode"


def _build_model_entry(model_id: str) -> Dict[str, Any]:
    provider = get_model_provider(model_id)
    meta = MODEL_META_OVERRIDES.get(model_id, {})
    free_pool = is_opencode_free_pool(model_id)
    vl = meta.get("vl")
    if vl is None:
        name_part = model_id.split("/", 1)[-1].lower()
        vl = ("-vl" in name_part) or ("_vl" in name_part) or name_part.endswith("vl")

    default_tag = "OpenCode 免费池" if free_pool else f"{provider} API"
    label = meta.get("label") or f"{model_id} ({default_tag})"
    priority = meta.get("priority", 200 if not free_pool else 300)

    return {
        "id": model_id,
        "label": label,
        "provider": provider,
        "free_pool": free_pool,
        "vl": bool(vl),
        "_priority": priority,
    }


def _fetch_models_from_cli(bin_path: str) -> List[str]:
    proc = subprocess.run(
        [bin_path, "models"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if proc.returncode != 0:
        return []
    ids: List[str] = []
    seen = set()
    for raw in proc.stdout.splitlines():
        line = raw.strip()
        if not line or line in seen:
            continue
        if _MODEL_ID_RE.match(line):
            ids.append(line)
            seen.add(line)
    return ids


def discover_models(force_refresh: bool = False) -> Dict[str, Any]:
    """动态读取 opencode models（免费模型 + 已绑定的自有 API 全部自动收录）。"""
    now = time.time()
    with _MODELS_CACHE_LOCK:
        if (
            not force_refresh
            and _MODELS_CACHE["models"]
            and (now - _MODELS_CACHE["ts"] < MODELS_CACHE_TTL_SEC)
        ):
            models = _MODELS_CACHE["models"]
            source = _MODELS_CACHE["source"]
            cached_at = _MODELS_CACHE["ts"]
        else:
            bin_path = resolve_opencode_bin()
            cli_ids = _fetch_models_from_cli(bin_path) if bin_path else []
            if cli_ids:
                raw_ids = cli_ids
                source = "opencode_cli"
            else:
                raw_ids = list(STATIC_FALLBACK_MODEL_IDS)
                source = "static_fallback"

            entries = [_build_model_entry(mid) for mid in raw_ids]
            entries.sort(key=lambda x: (x["_priority"], x["id"]))
            models = [{k: v for k, v in item.items() if not k.startswith("_")} for item in entries]

            _MODELS_CACHE["ts"] = now
            _MODELS_CACHE["models"] = models
            _MODELS_CACHE["source"] = source
            cached_at = now

    available_ids = [m["id"] for m in models]
    default_model = next((m for m in PREFERRED_DEFAULT_MODELS if m in available_ids), "")
    if not default_model:
        default_model = available_ids[0] if available_ids else "deepseek/deepseek-flash"

    return {
        "models": models,
        "default_model": default_model,
        "source": source,
        "cached_at": int(cached_at),
    }


DEFAULT_MODEL = PREFERRED_DEFAULT_MODELS[0]