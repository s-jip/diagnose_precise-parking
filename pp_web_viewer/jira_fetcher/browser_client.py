import argparse
import json
import os
import re
import tarfile
import threading
import time
import urllib.parse
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import requests
import urllib3
from playwright.sync_api import BrowserContext, Page, sync_playwright

from workspace_layout import create_staging_dir, finalize_workspace_dir

from .config import (
    ALL_FILE_EXTENSIONS,
    ARCHIVE_EXTENSIONS,
    DEBUG_SCREENSHOT_PATH,
    DETAIL_URL_TEMPLATE,
    JIRA_DOWNLOAD_ROOT,
    STORAGE_STATE_PATH,
    load_auth_config,
    normalize_jira_id,
)

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

_BROWSER_LOCK = threading.Lock()
_OCR_INSTANCE = None
MAX_AUTO_LOGIN_ATTEMPTS = 5


def _get_ocr():
    """惰性加载 ddddocr，并兼容 Pillow >= 10 移除 Image.ANTIALIAS 的问题。"""
    global _OCR_INSTANCE
    if _OCR_INSTANCE is not None:
        return _OCR_INSTANCE
    try:
        from PIL import Image
        if not hasattr(Image, "ANTIALIAS") and hasattr(Image, "Resampling"):
            Image.ANTIALIAS = Image.Resampling.LANCZOS
    except Exception:
        pass
    try:
        import ddddocr
    except ImportError as exc:
        raise RuntimeError("未安装 ddddocr，请先执行: pip install ddddocr") from exc
    try:
        _OCR_INSTANCE = ddddocr.DdddOcr(show_ad=False)
    except TypeError:
        _OCR_INSTANCE = ddddocr.DdddOcr()
    return _OCR_INSTANCE


def _is_detail_page_loaded(page: Page, jira_id: str = "") -> bool:
    """确认已经真正进入问题单详情页且渲染出正文。"""
    url_low = (page.url or "").lower()
    if "dhomejira/detail" not in url_low:
        return False
    try:
        txt = page.evaluate("() => (document.body && document.body.innerText) ? document.body.innerText : ''")
        if jira_id and jira_id in txt:
            return True
        if ("活动日志" in txt or "发生时间" in txt) and ("请输入验证码" not in txt and "请输入LDAP密码" not in txt):
            return True
    except Exception:
        pass
    return False


def _is_login_page(page: Page, jira_id: str = "") -> bool:
    if _is_detail_page_loaded(page, jira_id):
        return False
    url_low = (page.url or "").lower()
    if any(k in url_low for k in ("login", "signin", "sso", "oauth", "/auth")):
        return True
    try:
        return bool(
            page.evaluate(
                """() => {
                    const txt = (document.body && document.body.innerText) ? document.body.innerText : '';
                    if (txt.includes('员工登录') && (txt.includes('登录') || txt.includes('LDAP'))) return true;
                    const selectors = [
                        'input[placeholder*="LDAP" i]',
                        'input[placeholder*="密码"]',
                        'input[placeholder*="验证码"]',
                        'input[type="password"]'
                    ];
                    for (const sel of selectors) {
                        for (const el of document.querySelectorAll(sel)) {
                            const r = el.getBoundingClientRect();
                            if (r.width > 30 && r.height > 15) return true;
                        }
                    }
                    return false;
                }"""
            )
        )
    except Exception:
        return False


def _fill_first_visible(page: Page, selectors: List[str], value: str) -> bool:
    for sel in selectors:
        if not sel:
            continue
        try:
            loc = page.locator(sel)
            cnt = loc.count()
            for i in range(min(cnt, 5)):
                el = loc.nth(i)
                if el.is_visible() and el.is_enabled():
                    el.click()
                    el.fill("")
                    el.fill(value)
                    return True
        except Exception:
            continue
    return False


def _fill_visible_input_by_index(page: Page, index: int, value: str) -> bool:
    """兜底：按登录页可见文本框的从上到下顺序（0=账号, 1=密码, 2=验证码）填写。"""
    try:
        loc = page.locator(
            'input:not([type="hidden"]):not([type="checkbox"]):not([type="radio"]):not([type="submit"]):not([type="button"])'
        )
        visible_els = []
        for i in range(min(loc.count(), 12)):
            el = loc.nth(i)
            if el.is_visible() and el.is_enabled():
                visible_els.append(el)
        if 0 <= index < len(visible_els):
            el = visible_els[index]
            el.click()
            el.fill("")
            el.fill(value)
            return True
    except Exception:
        pass
    return False


def _click_first_visible(page: Page, selectors: List[str]) -> bool:
    for sel in selectors:
        if not sel:
            continue
        try:
            loc = page.locator(sel)
            cnt = loc.count()
            for i in range(min(cnt, 5)):
                el = loc.nth(i)
                if el.is_visible() and el.is_enabled():
                    el.click()
                    return True
        except Exception:
            continue
    return False


def _find_captcha_box(page: Page) -> Optional[Dict[str, float]]:
    """根据验证码输入框的坐标，定位紧邻其右侧的验证码图片/画布区域。"""
    try:
        return page.evaluate(
            """() => {
                const inputs = Array.from(document.querySelectorAll('input')).filter(el => {
                    const t = (el.type || 'text').toLowerCase();
                    if (['hidden', 'checkbox', 'radio', 'submit', 'button'].includes(t)) return false;
                    const r = el.getBoundingClientRect();
                    return r.width > 30 && r.height > 15;
                });
                let capInput = inputs.find(el => (el.placeholder || '').includes('验证码'));
                if (!capInput && inputs.length >= 3) capInput = inputs[2];
                if (!capInput) return null;

                const ir = capInput.getBoundingClientRect();
                const iyMid = ir.top + ir.height / 2;

                const candidates = Array.from(document.querySelectorAll('img, canvas, svg')).map(el => {
                    const r = el.getBoundingClientRect();
                    return {
                        x: r.left,
                        y: r.top,
                        width: r.width,
                        height: r.height,
                        yMid: r.top + r.height / 2,
                    };
                }).filter(r =>
                    r.width >= 40 && r.width <= 260 &&
                    r.height >= 18 && r.height <= 90 &&
                    r.x >= ir.right - 20 &&
                    Math.abs(r.yMid - iyMid) <= 45
                );

                if (!candidates.length) return null;
                candidates.sort((a, b) => Math.abs(a.x - ir.right) - Math.abs(b.x - ir.right));
                const best = candidates[0];
                return { x: best.x, y: best.y, width: best.width, height: best.height };
            }"""
        )
    except Exception:
        return None


def _recognize_captcha(page: Page, box: Dict[str, float]) -> str:
    ocr = _get_ocr()
    clip = {
        "x": max(0.0, float(box["x"])),
        "y": max(0.0, float(box["y"])),
        "width": float(box["width"]),
        "height": float(box["height"]),
    }
    img_bytes = page.screenshot(clip=clip)
    raw_text = ocr.classification(img_bytes) or ""
    return re.sub(r"[^A-Za-z0-9]", "", str(raw_text)).strip()


def _perform_auto_login(page: Page, context: BrowserContext, cfg: Dict[str, Any], target_url: str, jira_id: str) -> None:
    username = (cfg.get("username") or "").strip()
    password = cfg.get("password") or ""
    if not username or not password:
        raise RuntimeError("jira_fetcher/jira_auth.local.json 中未填写 username / password。")

    try:
        page.wait_for_selector("input", timeout=10000)
    except Exception:
        pass
    time.sleep(0.8)

    user_selectors = [
        cfg.get("username_selector", ""),
        'input[placeholder*="账号"]',
        'input[placeholder*="用户名"]',
        'input[placeholder*="工号"]',
        'input[placeholder*="邮箱"]',
        'input[name*="user" i]',
        'input[name*="account" i]',
    ]
    pwd_selectors = [
        cfg.get("password_selector", ""),
        'input[placeholder*="LDAP密码" i]',
        'input[placeholder*="密码"]',
        'input[type="password"]',
        'input[name*="pass" i]',
    ]
    captcha_selectors = [
        cfg.get("captcha_selector", ""),
        'input[placeholder*="验证码"]',
        'input[name*="captcha" i]',
        'input[name*="code" i]',
    ]
    submit_selectors = [
        cfg.get("submit_selector", ""),
        'button:has-text("登录")',
        'button:has-text("登 录")',
        'button[type="submit"]',
        'input[type="submit"]',
        ".login-btn",
    ]

    last_code = ""
    for attempt in range(1, MAX_AUTO_LOGIN_ATTEMPTS + 1):
        # 每次重试前先确认是否已经完成跳转
        if not _is_login_page(page, jira_id):
            break

        ok_user = _fill_first_visible(page, user_selectors, username) or _fill_visible_input_by_index(page, 0, username)
        ok_pwd = _fill_first_visible(page, pwd_selectors, password) or _fill_visible_input_by_index(page, 1, password)
        if not ok_user or not ok_pwd:
            # 找不到输入框时先缓冲 2 秒再确认，避免刚好处于跳转瞬间误报错
            time.sleep(2.0)
            if not _is_login_page(page, jira_id):
                break
            try:
                page.screenshot(path=str(DEBUG_SCREENSHOT_PATH), full_page=True)
            except Exception:
                pass
            raise RuntimeError(
                f"自动填写账号密码失败(user={ok_user}, pwd={ok_pwd})，已保存调试截图至 {DEBUG_SCREENSHOT_PATH}"
            )

        cap_box = _find_captcha_box(page)
        if cap_box:
            # 第 2 次及以后先点击验证码图刷新换一张新的
            if attempt > 1:
                page.mouse.click(cap_box["x"] + cap_box["width"] / 2, cap_box["y"] + cap_box["height"] / 2)
                time.sleep(1.0)
                cap_box = _find_captcha_box(page) or cap_box

            code = _recognize_captcha(page, cap_box)
            last_code = code
            if len(code) < 3:
                continue

            ok_cap = _fill_first_visible(page, captcha_selectors, code) or _fill_visible_input_by_index(page, 2, code)
            if not ok_cap:
                if not _is_login_page(page, jira_id):
                    break
                raise RuntimeError("已识别验证码，但未能定位验证码输入框。")

        clicked = _click_first_visible(page, submit_selectors)
        if not clicked:
            page.keyboard.press("Enter")

        # 放宽至最多等待 12 秒（覆盖 SSO 重定向与详情页 SPA 首屏渲染）
        step_deadline = time.time() + 12.0
        while time.time() < step_deadline:
            time.sleep(0.5)
            if not _is_login_page(page, jira_id):
                break

        if not _is_login_page(page, jira_id):
            break

    if _is_login_page(page, jira_id):
        try:
            page.screenshot(path=str(DEBUG_SCREENSHOT_PATH), full_page=True)
        except Exception:
            pass
        raise RuntimeError(
            f"连续自动登录 {MAX_AUTO_LOGIN_ATTEMPTS} 次均未通过（末次识别验证码='{last_code}'），"
            f"请检查 jira_auth.local.json 中账号密码是否正确，调试截图已保存至 {DEBUG_SCREENSHOT_PATH}"
        )

    if "dhomejira/detail" not in (page.url or "").lower():
        page.goto(target_url, wait_until="domcontentloaded", timeout=30000)

    context.storage_state(path=str(STORAGE_STATE_PATH))


def _wait_detail_rendered(page: Page, jira_id: str, timeout_ms: int) -> None:
    try:
        page.wait_for_load_state("networkidle", timeout=min(timeout_ms, 10000))
    except Exception:
        pass

    try:
        page.wait_for_function(
            """(jid) => {
                const txt = document.body ? (document.body.innerText || '') : '';
                const links = Array.from(document.querySelectorAll('a[href]'));
                const hasFileLink = links.some(a => /\\.(tar\\.gz|tgz|zip|tar|db3|gz)(\\?|$)/i.test(a.href || a.innerText || ''));
                return hasFileLink || (txt.includes(jid) && txt.includes('评论'));
            }""",
            arg=jira_id,
            timeout=timeout_ms,
        )
    except Exception:
        pass

    # 向下滚动一次，确保异步评论区的日志链接全部挂载
    try:
        page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
    except Exception:
        pass
    time.sleep(1.5)


def _extract_issue_and_links(page: Page, jira_id: str) -> Dict[str, Any]:
    raw = page.evaluate(
        """() => {
            const bodyText = document.body ? (document.body.innerText || '') : '';
            let title = '';
            const hCandidates = document.querySelectorAll('h1, h2, .issue-title, .jira-title, [class*="title"]');
            for (const el of hCandidates) {
                const t = (el.innerText || '').trim();
                if (t.length >= 6 && t.length <= 200 && !t.includes('数据中台') && !t.includes('首页')) {
                    if (t.includes('[') || t.includes('误差') || t.includes('精停') || t.length > title.length) {
                        title = t;
                        if (t.includes('[')) break;
                    }
                }
            }

            const links = [];
            const seen = new Set();
            document.querySelectorAll('a[href]').forEach(a => {
                const href = (a.href || '').trim();
                const text = (a.innerText || a.textContent || '').trim();
                if (!href || href.startsWith('javascript:') || href.startsWith('#')) return;
                const key = href + '||' + text;
                if (seen.has(key)) return;
                seen.add(key);

                let ctx = '';
                const parent = a.closest('div, li, p, td');
                if (parent && parent.innerText) {
                    ctx = parent.innerText.replace(/\\s+/g, ' ').trim().slice(0, 140);
                }
                links.push({ text, href, context: ctx });
            });
            return { title, bodyText: bodyText.slice(0, 4000), links };
        }"""
    )

    body_text = raw.get("bodyText") or ""
    issue_title = raw.get("title") or ""
    if not issue_title:
        for line in body_text.splitlines():
            s = line.strip()
            if s.startswith("[") and len(s) >= 8:
                issue_title = s
                break

    if issue_title and "\n" in issue_title:
        issue_title = issue_title.splitlines()[-1].strip()

    project_name = ""
    m_proj = re.search(r"项目号[：:\s]*([^\n\r]+)", body_text)
    if m_proj:
     project_name = m_proj.group(1).strip()        

    occur_time = ""
    for pat_t in (
        r"发生时间[：:\s]*(\d{4}[-/]\d{2}[-/]\d{2}\s+\d{1,2}:\d{2}(?::\d{2})?)",
        r"问题开始时间[：:\s]*(\d{4}[-/]\d{2}[-/]\d{2}\s+\d{1,2}:\d{2}(?::\d{2})?)",
    ):
        m_time = re.search(pat_t, body_text)
        if m_time:
            occur_time = re.sub(r"\s+", " ", m_time.group(1).strip()).replace("/", "-")
            break

    vehicle = ""
    m_veh = re.search(r"车号[：:\s]*([^\n\r]+)", body_text)
    if m_veh:
        vehicle = m_veh.group(1).strip()

    all_files: List[Dict[str, Any]] = []
    seen_urls = set()

    for item in raw.get("links") or []:
        href = item.get("href") or ""
        text = item.get("text") or ""
        ctx = item.get("context") or ""
        parsed = urllib.parse.urlparse(href)
        url_basename = urllib.parse.unquote(Path(parsed.path).name)
        low_text = text.lower()
        low_base = url_basename.lower()
        low_path = parsed.path.lower()
        low_href = href.lower()

        if any(low_text.endswith(ext) for ext in ALL_FILE_EXTENSIONS):
            filename = text
        elif any(low_base.endswith(ext) for ext in ALL_FILE_EXTENSIONS):
            filename = url_basename
        elif text and re.fullmatch(r"[A-Za-z0-9._\-]{4,180}", text):
            filename = text
        else:
            filename = url_basename or text
        low_name = filename.lower()

        is_archive = any(low_name.endswith(ext) or low_path.endswith(ext) for ext in ARCHIVE_EXTENSIONS)
        is_file = is_archive or any(low_name.endswith(ext) or low_path.endswith(ext) for ext in ALL_FILE_EXTENSIONS)
        has_log = ("log" in low_name) or ("log" in low_text) or ("log" in low_path)

        # 兼容末尾不带扩展名的日志包链接（如 75_2026_12_11-17_06_15_disengagem_log），排除普通网页/登录链接
        is_non_file_page = (
            any(k in low_href for k in ("/login", "/signin", "/logout", "dhomejira/detail"))
            or low_path.endswith((".html", ".htm", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".css", ".js"))
        )
        is_extensionless_log = (
            not is_file
            and not is_non_file_page
            and has_log
            and not re.search(r"\.[a-z0-9]{1,8}$", low_name)
            and (
                "download" in low_href
                or "日志数据下载" in ctx
                or "下载地址" in ctx
                or bool(re.search(r"(?:^|[_\-/])log(?:$|[_\-/]|\d)", low_name))
            )
        )

        if not is_file and not is_extensionless_log:
            continue
        if href in seen_urls:
            continue
        seen_urls.add(href)

        all_files.append({
            "filename": filename or href,
            "url": href,
            "context": ctx,
            "is_archive": is_archive,
            "has_log": has_log,
            "is_log_archive": bool((is_archive or is_extensionless_log) and has_log),
        })

    all_files.sort(key=lambda x: (not x["is_log_archive"], not x["has_log"], not x["is_archive"], x["filename"]))

    return {
        "jira_id": jira_id,
        "detail_url": DETAIL_URL_TEMPLATE.format(jira_id=jira_id),
        "title": issue_title,
        "vehicle": vehicle,
        "occur_time": occur_time,
        "files": all_files,
        "log_archive_count": sum(1 for f in all_files if f["is_log_archive"]),
        "project_name": project_name,
    }


def fetch_jira_issue_sync(raw_jira_id: str, force_relogin: bool = False) -> Dict[str, Any]:
    jira_id = normalize_jira_id(raw_jira_id)
    if not jira_id:
        raise ValueError("请输入有效的问题单号，例如 HH-257699")

    cfg = load_auth_config()
    target_url = DETAIL_URL_TEMPLATE.format(jira_id=jira_id)

    with _BROWSER_LOCK:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=bool(cfg.get("headless", True)))
            try:
                ctx_kwargs: Dict[str, Any] = {"ignore_https_errors": not bool(cfg.get("verify_ssl", False))}
                if not force_relogin and STORAGE_STATE_PATH.is_file():
                    ctx_kwargs["storage_state"] = str(STORAGE_STATE_PATH)

                context = browser.new_context(**ctx_kwargs)
                page = context.new_page()
                page.goto(target_url, wait_until="domcontentloaded", timeout=30000)

                # 等待 SPA 完成登录跳转或直接渲染详情页（最多 8 秒）
                wait_deadline = time.time() + 8.0
                while time.time() < wait_deadline:
                    if _is_login_page(page, jira_id) or _is_detail_page_loaded(page, jira_id):
                        break
                    time.sleep(0.5)

                if _is_login_page(page, jira_id):
                    _perform_auto_login(page, context, cfg, target_url, jira_id)

                _wait_detail_rendered(page, jira_id, int(cfg.get("page_wait_ms", 15000)))
                result = _extract_issue_and_links(page, jira_id)
                result["final_url"] = page.url

                if result["files"] or result["title"]:
                    try:
                        context.storage_state(path=str(STORAGE_STATE_PATH))
                    except Exception:
                        pass
                else:
                    try:
                        page.screenshot(path=str(DEBUG_SCREENSHOT_PATH), full_page=True)
                    except Exception:
                        pass
                return result
            finally:
                browser.close()


def _extract_json_error(raw_bytes: bytes) -> str:
    """若服务端返回 JSON 格式报错（如 code=500 服务器内部错误），解码出可读中文信息。"""
    try:
        text = raw_bytes.decode("utf-8", errors="replace").strip()
        if not text.startswith("{"):
            return ""
        obj = json.loads(text)
        if not isinstance(obj, dict):
            return ""
        code = str(obj.get("code") or "")
        err = str(obj.get("error") or obj.get("message") or "")
        msg = str(obj.get("msg") or "")
        if code in ("500", "400", "401", "403", "404") or msg.lower() == "fail" or err:
            parts = [p for p in (f"code={code}" if code else "", err, msg) if p]
            return " / ".join(parts)
    except Exception:
        pass
    return ""


def _build_requests_session_from_storage(verify_ssl: bool, referer: str = "") -> requests.Session:
    sess = requests.Session()
    sess.verify = verify_ssl
    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36",
    }
    if referer:
        headers["Referer"] = referer
    sess.headers.update(headers)
    if STORAGE_STATE_PATH.is_file():
        try:
            state = json.loads(STORAGE_STATE_PATH.read_text(encoding="utf-8"))
            for c in state.get("cookies", []):
                sess.cookies.set(
                    c["name"],
                    c["value"],
                    domain=c.get("domain"),
                    path=c.get("path", "/"),
                )
        except Exception:
            pass
    return sess

def _extract_single_archive(archive_path: Path, dest_dir: Path) -> bool:
    """解压单个压缩包；若源文件位于目标目录内，先临时改名避免与包内同名文件夹冲突。"""
    name_low = archive_path.name.lower()
    dest_real = os.path.realpath(str(dest_dir))

    kind = ""
    tar_mode = "r:*"
    if name_low.endswith((".tar.gz", ".tgz")):
        kind, tar_mode = "tar", "r:gz"
    elif name_low.endswith(".tar"):
        kind, tar_mode = "tar", "r:"
    elif name_low.endswith(".zip"):
        kind = "zip"
    elif zipfile.is_zipfile(str(archive_path)):
        kind = "zip"
    elif tarfile.is_tarfile(str(archive_path)):
        kind, tar_mode = "tar", "r:*"
    else:
        return False

    src_real = os.path.realpath(str(archive_path))
    in_dest = src_real.startswith(dest_real + os.sep)
    work_path = archive_path
    if in_dest:
        work_path = archive_path.with_name(f".__extract_src_{os.getpid()}_{archive_path.name}.tmp")
        archive_path.rename(work_path)

    try:
        if kind == "tar":
            with tarfile.open(str(work_path), tar_mode) as tf:
                for member in tf.getmembers():
                    target = os.path.realpath(os.path.join(dest_real, member.name))
                    if not target.startswith(dest_real + os.sep) and target != dest_real:
                        raise RuntimeError(f"检测到不安全的压缩包路径: {member.name}")
                tf.extractall(path=dest_real)
        else:
            with zipfile.ZipFile(str(work_path), "r") as zf:
                for info in zf.infolist():
                    target = os.path.realpath(os.path.join(dest_real, info.filename))
                    if not target.startswith(dest_real + os.sep) and target != dest_real:
                        raise RuntimeError(f"检测到不安全的 ZIP 路径: {info.filename}")
                zf.extractall(path=dest_real)
    except Exception:
        if in_dest and work_path.exists() and not archive_path.exists():
            try:
                work_path.rename(archive_path)
            except OSError:
                pass
        raise

    if in_dest and work_path.is_file():
        try:
            work_path.unlink()
        except OSError:
            pass
    return True


def _safe_extract_archive(archive_path: Path, dest_dir: Path) -> bool:
    if not _extract_single_archive(archive_path, dest_dir):
        return False

    # 自动展开内层嵌套压缩包（如 75_..._log/a1_75_...tar.gz），最多 2 层
    nested_exts = (".tar.gz", ".tgz", ".tar", ".zip")
    for _ in range(2):
        inner_archives = [
            p for p in sorted(dest_dir.rglob("*"))
            if p.is_file()
            and not p.name.startswith(".__extract_src_")
            and p.name.lower().endswith(nested_exts)
        ]
        if not inner_archives:
            break
        progressed = False
        for inner in inner_archives:
            try:
                if _extract_single_archive(inner, inner.parent):
                    progressed = True
            except Exception:
                continue
        if not progressed:
            break

    return True


def _download_via_playwright_fallback(
    detail_url: str,
    jira_id: str,
    file_url: str,
    filename: str,
    dest_path: Path,
    cfg: Dict[str, Any],
) -> int:
    """打开原问题单详情页模拟点击链接下载（保留完整 Referer、Cookie 与页面上下文）。"""
    with _BROWSER_LOCK:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=bool(cfg.get("headless", True)))
            try:
                ctx_kwargs: Dict[str, Any] = {
                    "accept_downloads": True,
                    "ignore_https_errors": not bool(cfg.get("verify_ssl", False)),
                }
                if STORAGE_STATE_PATH.is_file():
                    ctx_kwargs["storage_state"] = str(STORAGE_STATE_PATH)
                context = browser.new_context(**ctx_kwargs)
                page = context.new_page()
                page.goto(detail_url, wait_until="domcontentloaded", timeout=30000)
                _wait_detail_rendered(page, jira_id, int(cfg.get("page_wait_ms", 15000)))

                # 在详情页里优先按文件名定位链接点击
                target = page.locator(f'a:has-text("{filename}")').first
                if target.count() == 0:
                    target = page.locator(f'a[href="{file_url}"]').first

                try:
                    with page.expect_download(timeout=25000) as dl_info:
                        if target.count() > 0:
                            target.click()
                        else:
                            page.goto(file_url, wait_until="commit", timeout=25000)
                    download = dl_info.value
                    download.save_as(str(dest_path))
                    return dest_path.stat().st_size if dest_path.is_file() else 0
                except Exception:
                    # 点击后若未触发下载，检查新开标签页或当前页是否返回了 JSON 报错
                    for pg in reversed(context.pages):
                        try:
                            body = pg.evaluate(
                                "() => (document.body && document.body.innerText) ? document.body.innerText : ''"
                            )
                            j_err = _extract_json_error(body.encode("utf-8", errors="ignore"))
                            if j_err:
                                raise RuntimeError(f"远端数据中台返回错误: {j_err}")
                        except RuntimeError:
                            raise
                        except Exception:
                            continue
                    raise RuntimeError("在问题单页面点击下载未触发文件保存（远端接口可能已失效或返回错误）。")
            finally:
                browser.close()


JIRA_META_FILENAME = ".jira_meta.json"


def _clean_issue_title(title: str) -> str:
    s = (title or "").strip()
    if "\n" in s:
        lines = [line.strip() for line in s.splitlines() if line.strip()]
        if lines:
            s = lines[-1]
    return s


def save_jira_meta(target_dir: Path, meta: Dict[str, Any]) -> None:
    """将问题单标题与元信息持久保存在日志目录中，供后续加载直接秒读。"""
    try:
        clean_meta = dict(meta)
        clean_meta["title"] = _clean_issue_title(clean_meta.get("title", ""))
        if clean_meta.get("occur_time"):
            clean_meta["occur_time"] = re.sub(r"\s+", " ", str(clean_meta["occur_time"]).strip()).replace("/", "-")
        meta_path = Path(target_dir) / JIRA_META_FILENAME
        meta_path.write_text(json.dumps(clean_meta, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def get_or_fetch_jira_meta_sync(log_dir: str, jira_id: str) -> Dict[str, Any]:
    """优先读取本地缓存的 .jira_meta.json；若无则自动登录抓取问题单页面并写盘缓存。"""
    norm_jid = normalize_jira_id(jira_id)
    if not norm_jid:
        return {"jira_id": "", "title": "", "occur_time": "", "detail_url": ""}

    dir_path = Path(log_dir) if log_dir else None
    if dir_path and dir_path.is_dir():
        meta_path = dir_path / JIRA_META_FILENAME
        if meta_path.is_file():
            try:
                cached = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(cached, dict) and (cached.get("title") or "").strip():
                    cached["title"] = _clean_issue_title(cached.get("title", ""))
                    return cached
            except Exception:
                pass

    issue = fetch_jira_issue_sync(norm_jid, force_relogin=False)
    meta = {
        "jira_id": issue.get("jira_id") or norm_jid,
        "title": _clean_issue_title(issue.get("title", "")),
        "project_name": issue.get("project_name", ""),
        "vehicle": issue.get("vehicle", ""),
        "occur_time": issue.get("occur_time", ""),
        "detail_url": issue.get("detail_url") or DETAIL_URL_TEMPLATE.format(jira_id=norm_jid),
    }
    if dir_path and dir_path.is_dir() and meta["title"]:
        save_jira_meta(dir_path, meta)
    return meta


def _verify_db3_integrity(path: Path) -> None:
    """快速校验 .db3 SQLite 结构与尾部记录是否完整，防止弱网断流残包落盘。"""
    import sqlite3
    conn = None
    try:
        conn = sqlite3.connect(str(path))
        cur = conn.cursor()
        tables = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if not tables:
            raise sqlite3.DatabaseError("empty database")
        if "topics" in tables:
            cur.execute("SELECT COUNT(*) FROM topics").fetchone()
        if "messages" in tables:
            # 读取末尾记录，毫秒级即可暴露大文件尾部截断损坏
            cur.execute("SELECT id FROM messages ORDER BY id DESC LIMIT 1").fetchone()
    except sqlite3.DatabaseError as exc:
        raise RuntimeError(f".db3 文件未下载完整或已损坏（SQLite 校验失败: {exc}），已自动丢弃")
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _download_url_to_path(
    detail_url: str,
    norm_jid: str,
    file_url: str,
    orig_filename: str,
    dest_path: Path,
    cfg: Dict[str, Any],
    emit: Callable[[Dict[str, Any]], None],
    label_prefix: str = "",
) -> int:
    """复用登录态流式下载单个文件（支持 Range 断点续传、断流自动重连、大小与 .db3 完整性校验）。"""
    disp_name = dest_path.name.removesuffix(".part") if hasattr(str, "removesuffix") else re.sub(r"\.part$", "", dest_path.name)
    emit({
        "status": "downloading",
        "downloaded_bytes": 0,
        "total_bytes": 0,
        "percent": 0,
        "message": f"{label_prefix}开始下载 {disp_name}...",
    })

    # 清理可能残留的旧临时文件
    if dest_path.is_file():
        try:
            dest_path.unlink()
        except OSError:
            pass

    need_pw_fallback = False
    server_err_msg = ""
    verify_ssl = bool(cfg.get("verify_ssl", False))
    sess = _build_requests_session_from_storage(verify_ssl=verify_ssl, referer=detail_url)

    max_retries = 12
    full_restart_count = 0
    total = 0
    downloaded = 0
    download_ok = False

    for attempt in range(max_retries):
        req_headers: Dict[str, str] = {}
        if downloaded > 0:
            req_headers["Range"] = f"bytes={downloaded}-"

        try:
            # 读超时设为 120s：避免弱网断流时僵死 20 分钟，及时触发断点续传
            with sess.get(file_url, headers=req_headers, stream=True, timeout=(20, 120), allow_redirects=True) as resp:
                ctype = (resp.headers.get("Content-Type") or "").lower()

                if resp.status_code == 416:
                    if total > 0 and downloaded >= total:
                        download_ok = True
                        break
                    downloaded = 0
                    if dest_path.is_file():
                        try:
                            dest_path.unlink()
                        except OSError:
                            pass
                    continue

                if resp.status_code >= 400 or any(t in ctype for t in ("text/html", "application/json", "text/plain")):
                    preview = b""
                    for chunk in resp.iter_content(chunk_size=4096):
                        preview = chunk
                        break
                    j_err = _extract_json_error(preview)
                    if downloaded == 0:
                        server_err_msg = j_err or f"HTTP {resp.status_code}"
                        need_pw_fallback = True
                        break
                    raise IOError(j_err or f"断点续传返回 HTTP {resp.status_code}")

                if resp.status_code == 206 and downloaded > 0:
                    cr = resp.headers.get("Content-Range") or ""
                    m_cr = re.search(r"bytes\s+\d+-\d+/(\d+)", cr, re.IGNORECASE)
                    if m_cr:
                        total = int(m_cr.group(1))
                    elif total == 0 and resp.headers.get("Content-Length"):
                        total = downloaded + int(resp.headers["Content-Length"])
                    file_mode = "ab"
                else:
                    if downloaded > 0:
                        # 服务端不支持 Range，忽略偏移从头下；限制重下次数防止死循环
                        full_restart_count += 1
                        if full_restart_count > 2:
                            raise RuntimeError(
                                f"远端服务器不支持断点续传且连接多次中断（已重下 {full_restart_count} 次）"
                            )
                        downloaded = 0
                    cl = int(resp.headers.get("Content-Length") or 0)
                    if cl > 0:
                        total = cl
                    file_mode = "wb"

                last_report = 0.0
                resume_tag = f"（续传第{attempt}次）" if attempt > 0 and file_mode == "ab" else ""
                with open(str(dest_path), file_mode) as f:
                    for chunk in resp.iter_content(chunk_size=1024 * 512):
                        if not chunk:
                            continue
                        f.write(chunk)
                        downloaded += len(chunk)
                        now = time.time()
                        if now - last_report >= 0.3:
                            last_report = now
                            pct = round(downloaded * 100.0 / total, 1) if total > 0 else 0
                            emit({
                                "status": "downloading",
                                "downloaded_bytes": downloaded,
                                "total_bytes": total,
                                "percent": pct,
                                "message": f"{label_prefix}正在下载 {disp_name}{resume_tag}...",
                            })

                if dest_path.is_file() and dest_path.stat().st_size < 4096:
                    j_err = _extract_json_error(dest_path.read_bytes())
                    if j_err:
                        server_err_msg = j_err
                        try:
                            dest_path.unlink()
                        except OSError:
                            pass
                        need_pw_fallback = True
                        break

                if total > 0 and downloaded < total:
                    raise IOError(f"连接提前中断（已收 {downloaded}/{total} 字节）")

                download_ok = True
                break
        except RuntimeError:
            raise
        except Exception as exc:
            last_err = str(exc)
            if downloaded == 0 and attempt == 0:
                server_err_msg = server_err_msg or last_err
                need_pw_fallback = True
                break
            if attempt + 1 < max_retries:
                wait_s = min(15, 3 + attempt * 2)
                pct = round(downloaded * 100.0 / total, 1) if total > 0 else 0
                mb = downloaded / (1024.0 * 1024.0)
                emit({
                    "status": "downloading",
                    "downloaded_bytes": downloaded,
                    "total_bytes": total,
                    "percent": pct,
                    "message": f"{label_prefix}网络抖动中断（已下 {mb:.1f} MB），{wait_s}s 后自动续传 ({attempt + 1}/{max_retries - 1})...",
                })
                time.sleep(wait_s)
                sess = _build_requests_session_from_storage(verify_ssl=verify_ssl, referer=detail_url)
                continue
            raise RuntimeError(
                f"文件 {disp_name} 多次断点续传仍中断（已下 {downloaded}/{total or '未知'} 字节）：{last_err}"
            )

    if need_pw_fallback:
        emit({
            "status": "downloading",
            "percent": 0,
            "message": f"{label_prefix}直链下载受限，正在通过原问题单页面模拟点击下载 {disp_name}...",
        })
        try:
            size = _download_via_playwright_fallback(detail_url, norm_jid, file_url, orig_filename, dest_path, cfg)
            emit({"status": "downloading", "downloaded_bytes": size, "total_bytes": size, "percent": 100})
            download_ok = True
        except Exception as pw_exc:
            detail = server_err_msg or str(pw_exc)
            raise RuntimeError(
                f"下载失败（{detail}）。请先在原问题单页面确认 {disp_name} 是否还能正常下载。"
            )

    if not download_ok or not dest_path.is_file() or dest_path.stat().st_size == 0:
        raise RuntimeError(f"文件 {disp_name} 下载失败或下载到的文件为空。")

    actual_size = dest_path.stat().st_size
    if actual_size < 4096:
        j_err = _extract_json_error(dest_path.read_bytes())
        if j_err:
            try:
                dest_path.unlink()
            except OSError:
                pass
            raise RuntimeError(f"下载失败（{j_err}）。请先在原问题单页面确认 {disp_name} 是否还能正常下载。")

    if total > 0 and not need_pw_fallback and actual_size < total:
        raise RuntimeError(f"文件 {disp_name} 下载不完整（实际 {actual_size} / 预期 {total} 字节），已放弃保存。")

    if disp_name.lower().endswith(".db3") or (orig_filename or "").lower().endswith(".db3"):
        emit({
            "status": "downloading",
            "downloaded_bytes": actual_size,
            "total_bytes": total or actual_size,
            "percent": 99.9,
            "message": f"{label_prefix}正在校验 {disp_name} 完整性...",
        })
        _verify_db3_integrity(dest_path)

    return actual_size


def download_jira_file_sync(
    jira_id: str,
    file_url: str = "",
    filename: str = "",
    db3_url: str = "",
    db3_filename: str = "",
    target_log_dir: str = "",
    auto_extract: bool = True,
    project_name: str = "",
    vehicle: str = "",
    occur_time: str = "",
    title: str = "",
    progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    file_url = (file_url or "").strip()
    db3_url = (db3_url or "").strip()
    if not file_url and not db3_url:
        raise ValueError("请至少选择一个日志压缩包或 .db3 文件")

    cfg = load_auth_config()
    norm_jid = normalize_jira_id(jira_id) or "jira"
    detail_url = DETAIL_URL_TEMPLATE.format(jira_id=norm_jid)
    both = bool(file_url and db3_url)

    def _emit(payload: Dict[str, Any]) -> None:
        if progress_cb:
            progress_cb(payload)

    result: Dict[str, Any] = {
        "log_dir": "",
        "project_name": "",
        "vehicle": "",
        "date": "",
        "jira_id": norm_jid,
        "archive_path": "",
        "filename": "",
        "size_bytes": 0,
        "extracted": False,
        "db3_path": "",
        "db3_filename": "",
        "db3_size_bytes": 0,
    }

    # 1. 下载并归档日志压缩包（若选中）
    if file_url:
        safe_fname = re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(filename or "log_archive.tar.gz"))
        if not safe_fname:
            safe_fname = "log_archive.tar.gz"
        staging_dir = create_staging_dir(prefix="jira")
        archive_path = staging_dir / safe_fname
        prefix = "[1/2 日志] " if both else ""

        try:
            size_bytes = _download_url_to_path(
                detail_url=detail_url,
                norm_jid=norm_jid,
                file_url=file_url,
                orig_filename=filename,
                dest_path=archive_path,
                cfg=cfg,
                emit=_emit,
                label_prefix=prefix,
            )

            extracted = False
            if auto_extract:
                _emit({"status": "extracting", "percent": 100, "message": f"{prefix}正在解压并归档 {safe_fname}..."})
                extracted = _safe_extract_archive(archive_path, staging_dir)
                if extracted and archive_path.is_file():
                    try:
                        archive_path.unlink()
                    except OSError:
                        pass

            hints = "\n".join([file_url, filename, title, vehicle])
            archived = finalize_workspace_dir(
                staging_dir=staging_dir,
                project_name=project_name,
                vehicle=vehicle,
                date_str=occur_time,
                jira_id=norm_jid,
                extra_hints=hints,
            )

            save_jira_meta(
                Path(archived["log_dir"]),
                {
                    "jira_id": norm_jid,
                    "title": _clean_issue_title(title),
                    "project_name": project_name or archived.get("project_name", ""),
                    "vehicle": vehicle or archived.get("vehicle", ""),
                    "occur_time": occur_time,
                    "detail_url": detail_url,
                },
            )

            result.update({
                "log_dir": archived["log_dir"],
                "project_name": archived["project_name"],
                "vehicle": archived["vehicle"],
                "date": archived["date"],
                "jira_id": archived["jira_id"],
                "archive_path": "" if extracted else str(Path(archived["log_dir"]) / safe_fname),
                "filename": safe_fname,
                "size_bytes": size_bytes,
                "extracted": extracted,
            })
        except Exception:
            import shutil as _shutil
            _shutil.rmtree(str(staging_dir), ignore_errors=True)
            raise

    # 2. 下载 .db3 数据包存入当前日志单号目录: workspace/项目名称/车号/日期/单号/.db3
    if db3_url:
        workspace_root = (Path(__file__).resolve().parent.parent / "workspace").resolve()
        tmp_root = (workspace_root / "_tmp").resolve()

        def _is_valid_ws_dir(raw_p: str) -> Optional[Path]:
            if not raw_p or not os.path.isdir(raw_p):
                return None
            rp = Path(raw_p).resolve()
            try:
                in_ws = os.path.commonpath([str(rp), str(workspace_root)]) == str(workspace_root)
                in_tmp = os.path.commonpath([str(rp), str(tmp_root)]) == str(tmp_root)
            except ValueError:
                return None
            if not in_ws or in_tmp or rp == workspace_root:
                return None
            return rp

        def _dir_matches_jira(dir_name: str, jid: str) -> bool:
            dn = (dir_name or "").strip().lower()
            jn = (jid or "").strip().lower()
            if not dn or not jn:
                return False
            # 精确匹配单号边界（支持 HH-259947 及 HH-259947_153012，避免 HH-123 误中 HH-1234）
            return bool(re.search(rf"(?<![a-z0-9]){re.escape(jn)}(?![0-9])", dn))

        has_real_jid = bool(normalize_jira_id(jira_id))
        issue_dir: Optional[Path] = _is_valid_ws_dir(result.get("log_dir", ""))

        # 1) 若当前打开的日志目录本身就是本次拉取的单号，优先复用该目录
        if issue_dir is None and has_real_jid:
            cur_dir = _is_valid_ws_dir(target_log_dir)
            if cur_dir is not None and _dir_matches_jira(cur_dir.name, norm_jid):
                issue_dir = cur_dir

        # 2) 在 workspace 标准四级目录中查找本地已存在的该单号目录
        if issue_dir is None and has_real_jid:
            matched = [
                p for p in workspace_root.glob("*/*/*/*")
                if p.is_dir() and "_tmp" not in p.parts and _dir_matches_jira(p.name, norm_jid)
            ]
            if matched:
                issue_dir = max(matched, key=lambda p: p.stat().st_mtime)

        # 3) 本地不存在该单号目录时，直接存放到 workspace/<JIRA单号>/-db3（不再串入当前查看的其他单号）
        if issue_dir is not None:
            db3_root = issue_dir / "-db3"
        elif has_real_jid:
            safe_jid_dir = re.sub(r'[\\/:*?"<>|\s]+', "_", norm_jid).strip("._") or "jira"
            db3_root = workspace_root / safe_jid_dir / "-db3"
        else:
            db3_root = workspace_root / "-db3"

        db3_root.mkdir(parents=True, exist_ok=True)
        safe_db3 = re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(db3_filename or f"{norm_jid}.db3"))
        if not safe_db3.lower().endswith(".db3"):
            safe_db3 += ".db3"

        tmp_part = db3_root / f".{safe_db3}.{os.getpid()}.part"
        final_db3 = db3_root / safe_db3
        prefix = "[2/2 DB3] " if both else ""
        try:
            db3_size = _download_url_to_path(
                detail_url=detail_url,
                norm_jid=norm_jid,
                file_url=db3_url,
                orig_filename=db3_filename,
                dest_path=tmp_part,
                cfg=cfg,
                emit=_emit,
                label_prefix=prefix,
            )
            os.replace(str(tmp_part), str(final_db3))
            result.update({
                "db3_path": os.path.abspath(str(final_db3)),
                "db3_rel_path": os.path.relpath(str(final_db3), str(workspace_root)),
                "db3_filename": safe_db3,
                "db3_size_bytes": db3_size,
            })
        except Exception:
            if tmp_part.is_file():
                try:
                    tmp_part.unlink()
                except OSError:
                    pass
            raise

    return result


def interactive_login_cli() -> None:
    """备用手动有头登录辅助。"""
    cfg = load_auth_config()
    test_url = DETAIL_URL_TEMPLATE.format(jira_id="HH-257699")
    print(f"正在打开浏览器，登录进入详情页后会自动保存登录态至: {STORAGE_STATE_PATH}")
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context(ignore_https_errors=not bool(cfg.get("verify_ssl", False)))
        page = context.new_page()
        page.goto(test_url, wait_until="domcontentloaded", timeout=60000)
        deadline = time.time() + 180
        while time.time() < deadline:
            time.sleep(1.0)
            if _is_detail_page_loaded(page, "HH-257699"):
                time.sleep(1.5)
                context.storage_state(path=str(STORAGE_STATE_PATH))
                print(f"登录成功！会话已保存到 {STORAGE_STATE_PATH}")
                browser.close()
                return
        browser.close()
        print("等待超时，未检测到登录成功。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Jira Playwright 全自动登录与抓取调试工具")
    parser.add_argument("--login", action="store_true", help="打开可见浏览器手动登录并保存登录态")
    parser.add_argument("--test", type=str, default="", help="测试全自动登录并抓取指定问题单，如 HH-257699")
    parser.add_argument("--relogin", action="store_true", help="忽略缓存强制重新走自动登录")
    args = parser.parse_args()
    if args.login:
        interactive_login_cli()
    elif args.test:
        res = fetch_jira_issue_sync(args.test, force_relogin=args.relogin)
        print(json.dumps(res, ensure_ascii=False, indent=2))