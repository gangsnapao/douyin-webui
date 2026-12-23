"""Playwright 浏览器采集：在真实网页上下文里收集作品列表。

背景：抖音 2026-09 起给 ``aweme/favorite``、``aweme/post``、``listcollection``、
``mix/aweme``、``series/aweme`` 等接口上了 Argus 安全门禁（403 ``Blocked by
ArgusSecurityPlugin``），签名只能由网页内的安全 SDK 产生，纯 HTTP 请求过不去。

做法与引擎的 ``collect_user_post_ids_via_browser`` 同款：加载真实页面（带
Cookie），滚动触发页面自己的签名请求，拦截响应拿完整作品数据；滚动停更后用
页内 ``fetch`` 复放列表请求参数、按游标继续翻页拿全（2026-11-27 实测可签）。

归属过滤（2026-11-27）：页面加载时会顺带请求「当前登录账号」自己的喜欢列表
（侧边栏预取），必须按请求里的 ``sec_user_id`` 过滤，否则登录账号自己的作品
会混进别人的任务。

分段续采（2026-11-27）：点赞/作品列表深滚会被平台按会话掐断（WAF 响应后
分页不再恢复；实验证实改请求参数 403 Sign Invalid、同页冷却 10 分钟也不
恢复）。掐断后换新会话，用旧响应模板伪装一份「has_more=1 + 断点游标」的
引导响应，让页面 SDK 在新会话里从断点原生签名继续翻页，多段拼接拿全。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlencode, urlparse

BASE_URL = "https://www.douyin.com"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/139.0.0.0 Safari/537.36"
)

# 每种模式对应的页面 Tab 与要拦截的接口
TABS = {
    "like": {
        "query": "showTab=like",
        "api_paths": ("/aweme/v1/web/aweme/favorite/",),
        "empty_hints": ("喜欢列表为空", "暂不可见", "仅自己可见", "私密"),
    },
    "collect": {
        "query": "showTab=favorite_collection",
        "api_paths": (
            "/aweme/v1/web/aweme/listcollection/",
            "/aweme/v1/web/collects/video/list/",
        ),
        "empty_hints": ("收藏列表为空", "暂不可见", "仅自己可见"),
    },
    "post": {
        "query": "showSubTab=video&showTab=post",
        "api_paths": ("/aweme/v1/web/aweme/post/",),
        "empty_hints": ("作品列表为空", "暂不可见", "仅自己可见"),
    },
}

# 收藏夹/合集页面的作品列表接口（/collection/{id} 页面自己发签名请求）。
# 2026-11-27 实测：收藏夹页走 series/aweme（series_id + cursor 游标翻页），
# mix/aweme、collects/video/list 兼容其它收藏夹形态。
COLLECTION_API_PATHS = (
    "/aweme/v1/web/series/aweme/",
    "/aweme/v1/web/mix/aweme/",
    "/aweme/v1/web/collects/video/list/",
)

# 枚举用户公开收藏夹时要拦截的列表接口
FOLDER_LIST_API_PATHS = (
    "/aweme/v1/web/collects/list/",
    "/aweme/v1/web/collects/folder/list/",
    "/aweme/v1/web/mix/list/",
)

CAPTCHA_MARKERS = (
    "安全验证",
    "滑动验证",
    "拖动滑块",
    "请完成安全验证",
    "captcha",
    "verify",
    "登录后即可查看",
    "扫码登录",
)

# 从其它设备复制来的「设备验证」Cookie 会触发抖音异地登录人机验证（页面停在
# “验证码中间页”）；剥离后登录态保留、页面可正常访问（2026-11-26 实测）。
DEVICE_VERIFY_COOKIES = {"__ac_nonce", "__ac_signature", "s_v_web_id"}

def sanitize_cookie_payload(cookie_payload: List[Dict[str, str]]) -> List[Dict[str, str]]:
    return [
        c
        for c in (cookie_payload or [])
        if str(c.get("name") or "") not in DEVICE_VERIFY_COOKIES
    ]

class BrowserCollectError(RuntimeError):
    pass

def _resolve_chromium() -> Optional[str]:
    """优先用系统 Chromium（国内网络无法下载 Playwright 自带浏览器）。"""
    env = str(os.getenv("CHROMIUM_PATH") or "").strip()
    if env and os.path.exists(env):
        return env
    for path in (
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/usr/bin/google-chrome",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    ):
        if os.path.exists(path):
            return path
    return None

def _response_owner_sec_uid(url: str) -> str:
    """从列表接口 URL 提取 sec_user_id（归属过滤用）。"""
    try:
        qs = parse_qs(urlparse(url).query)
        vals = qs.get("sec_user_id") or qs.get("sec_uid") or []
        return unquote(vals[0]).strip() if vals else ""
    except Exception:  # noqa: BLE001
        return ""

def _request_cursor(url: str) -> str:
    """从列表接口 URL 提取分页游标（max_cursor/cursor），空串表示起点。"""
    try:
        qs = parse_qs(urlparse(url).query)
        for key in ("max_cursor", "cursor"):
            vals = qs.get(key)
            if vals:
                return vals[0]
    except Exception:  # noqa: BLE001
        pass
    return ""

def _build_redirect_body(template: Dict[str, Any], cursor: str) -> Optional[str]:
    """用真实响应模板构造「从断点游标继续」的引导响应体。

    只改响应（has_more=1 + 断点游标），不碰请求；下一次翻页请求由页面
    安全 SDK 原生签名发出（2026-11-27 实验：改请求参数会 403 Sign Invalid）。
    """
    body = template.get("body")
    key = str(template.get("cursor_key") or "max_cursor")
    if not body:
        return None
    try:
        payload = json.loads(body)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(payload, dict):
        return None
    payload["has_more"] = 1
    payload[key] = cursor
    other = "cursor" if key == "max_cursor" else "max_cursor"
    if other in payload:
        payload[other] = cursor
    return json.dumps(payload, ensure_ascii=False)

def _merge_items(store: Dict[str, Dict[str, Any]], payload: Any) -> int:
    """从接口响应里合并 aweme_list，返回新增条数。"""
    if not isinstance(payload, dict):
        return 0
    added = 0
    for key in ("aweme_list", "items"):
        value = payload.get(key)
        if not isinstance(value, list):
            continue
        for item in value:
            if not isinstance(item, dict):
                continue
            aweme_id = str(item.get("aweme_id") or "").strip()
            if aweme_id and aweme_id not in store:
                store[aweme_id] = item
                added += 1
        break
    return added

_FETCH_SCRIPT = """
async ([url, query]) => {
  try {
    const resp = await fetch(url + '?' + query, {
      credentials: 'include',
      headers: { 'Accept': 'application/json' },
    });
    return await resp.json();
  } catch (e) {
    return { __error: String(e) };
  }
}
"""

async def _fetch_replay_paginate(
    page,
    items: Dict[str, Dict[str, Any]],
    capture: Dict[str, Any],
    stats: Dict[str, Any],
    log,
    *,
    max_pages: int = 500,
) -> None:
    """滚动停更后，用页内 fetch 复放最后一次列表请求并按游标继续翻页。

    页内 fetch 由页面安全 SDK 补签（2026-11-27 实测 series/aweme 可返回
    数据），是「滚动采不全」的兜底保障。"""
    req_urls: List[str] = capture.get("req_urls") or []
    if not req_urls:
        return
    parsed = urlparse(req_urls[-1])
    host = parsed.netloc or "www-hj.douyin.com"
    path = parsed.path
    qs = {k: v[0] for k, v in parse_qs(parsed.query).items()}
    cursor_key = "max_cursor" if "max_cursor" in qs else ("cursor" if "cursor" in qs else None)
    if cursor_key:
        # 起点用拦截到的「响应下一游标」，否则会重拉已拿到的页导致误停
        start = capture.get("next_cursor")
        if start not in (None, ""):
            qs[cursor_key] = str(start)
    zero_pages = 0
    for _ in range(max_pages):
        try:
            payload = await asyncio.wait_for(
                page.evaluate(_FETCH_SCRIPT, [f"https://{host}{path}", urlencode(qs)]),
                timeout=25,
            )
        except Exception:  # noqa: BLE001
            break
        if not isinstance(payload, dict) or payload.get("__error"):
            break
        added = _merge_items(items, payload)
        stats["fetch_pages"] = int(stats.get("fetch_pages") or 0) + 1
        has_more = payload.get("has_more")
        if not has_more:
            break
        # 允许最多 2 个重叠/空页（分页窗口可能回退），连续空页才认定到底
        zero_pages = 0 if added else zero_pages + 1
        if zero_pages >= 2:
            break
        if not cursor_key:
            break
        next_cursor = payload.get("max_cursor")
        if next_cursor in (None, ""):
            next_cursor = payload.get("cursor")
        if next_cursor in (None, "") or str(next_cursor) == str(qs.get(cursor_key)):
            break
        qs[cursor_key] = str(next_cursor)
    if log and stats.get("fetch_pages"):
        log(f"页内 fetch 补页完成：累计 {len(items)} 项")

async def _collect_on_page(
    *,
    page_url: str,
    api_paths: Tuple[str, ...],
    cookie_payload: List[Dict[str, str]],
    owner_sec_uid: Optional[str] = None,
    expected_count: int = 0,
    max_scrolls: int = 3000,
    idle_rounds: int = 45,
    timeout_s: int = 3600,
    headless: bool = True,
    reporter: Any = None,
    max_resume_segments: int = 20,
    fetch_replay: bool = True,
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Any]]:
    """打开页面滚动采集作品列表，返回 (items 按 aweme_id 索引, 统计)。

    ``owner_sec_uid`` 非空时只接受该 sec_user_id 的列表响应（排除页面顺带
    请求的「登录账号自己」的列表）。

    分段续采（2026-11-27 实验结论驱动）：点赞/作品列表深滚会被平台按会话
    掐断（某次响应变 WAF/非 JSON 后分页不再恢复）。实验证实：① 在途改写
    请求 count 参数会 403 Sign Invalid（签名覆盖 URL，请求不可篡改）；
    ② 掐断后同页面冷却 10 分钟分页也不恢复。可行做法是「多轮分段按游标
    续采」：掐断后换新页面/新会话，把新页第一份列表请求的响应用旧响应
    模板伪装成「has_more=1 + 断点游标」，页面安全 SDK 会在新会话里从断点
    原生签名继续翻页（响应可伪装、请求不篡改），多段拼接直到真实到底。
    """
    try:
        from playwright.async_api import async_playwright
    except Exception as exc:  # noqa: BLE001
        raise BrowserCollectError(f"未安装浏览器组件（pip install playwright）：{exc}")

    def _log(message: str) -> None:
        if reporter is not None:
            try:
                reporter.update_step("浏览器采集", message)
            except Exception:  # noqa: BLE001
                pass

    items: Dict[str, Dict[str, Any]] = {}
    capture: Dict[str, Any] = {"req_urls": [], "next_cursor": None, "waf_hits": 0}
    template: Dict[str, Any] = {}
    seen_api_urls: List[str] = []
    api_has_more: List[int] = []
    stats: Dict[str, Any] = {"url": page_url, "segments": []}

    async with async_playwright() as playwright:
        executable = _resolve_chromium()
        launch_kwargs: Dict[str, Any] = {
            "headless": headless,
            "args": [
                "--disable-blink-features=AutomationControlled",
                "--disable-dev-shm-usage",
                "--no-sandbox",
            ],
        }
        if executable:
            launch_kwargs["executable_path"] = executable
        browser = await playwright.chromium.launch(**launch_kwargs)
        safe_cookies = sanitize_cookie_payload(cookie_payload)
        started = time.monotonic()
        deadline = started + max(60, int(timeout_s or 3600))
        resume: Optional[Dict[str, Any]] = None
        stop_reason = "max_segments"
        no_progress = 0
        max_segments = max(1, int(max_resume_segments or 20))
        try:
            for seg_no in range(1, max_segments + 1):
                seg = await _run_scroll_segment(
                    browser=browser,
                    page_url=page_url,
                    api_paths=api_paths,
                    cookies=safe_cookies,
                    owner_sec_uid=owner_sec_uid,
                    expected_count=expected_count,
                    max_scrolls=max_scrolls,
                    idle_rounds=idle_rounds,
                    deadline=deadline,
                    resume=resume,
                    items=items,
                    capture=capture,
                    template=template,
                    api_has_more=api_has_more,
                    seen_api_urls=seen_api_urls,
                    fetch_replay=fetch_replay,
                    reporter=reporter,
                    seg_no=seg_no,
                )
                seg["collected_total"] = len(items)
                stats["segments"].append(seg)
                stop_reason = str(seg.get("stop_reason") or "unknown")
                if stop_reason in ("has_more_0", "expected", "timeout", "scroll_error", "open_failed"):
                    break
                if seg.get("last_has_more") != 1:
                    break
                frontier = capture.get("next_cursor")
                if frontier in (None, ""):
                    break
                if resume and str(frontier) == str(resume.get("cursor")):
                    break
                if seg.get("new_items"):
                    no_progress = 0
                else:
                    no_progress += 1
                    if no_progress >= 2:
                        _log("续采连续 2 段无新增，停止分段")
                        break
                resume = {"cursor": str(frontier)}
                _log(
                    f"第 {seg_no} 段新增 {seg.get('new_items', 0)} 项"
                    f"（累计 {len(items)}），换新会话从游标续采"
                )
            else:
                stop_reason = "max_segments"
        finally:
            try:
                await browser.close()
            except Exception:  # noqa: BLE001
                pass

    stats["stop_reason"] = stop_reason
    stats["last_has_more"] = api_has_more[-1] if api_has_more else None
    stats["waf_hits"] = int(capture.get("waf_hits") or 0)
    for key in ("skipped_foreign", "skipped_no_owner"):
        if capture.get(key):
            stats[key] = int(capture[key])
    if stats["segments"]:
        last = stats["segments"][-1]
        for key in ("page_title", "body_preview"):
            if last.get(key) is not None:
                stats[key] = last[key]
    stats.update(
        {
            "collected": len(items),
            "api_urls_seen": len(seen_api_urls),
            "elapsed_s": round(time.monotonic() - started, 1),
        }
    )
    stats["resume_segments"] = max(0, len(stats["segments"]) - 1)
    return items, stats

async def _run_scroll_segment(
    *,
    browser: Any,
    page_url: str,
    api_paths: Tuple[str, ...],
    cookies: List[Dict[str, str]],
    owner_sec_uid: Optional[str],
    expected_count: int,
    max_scrolls: int,
    idle_rounds: int,
    deadline: float,
    resume: Optional[Dict[str, Any]],
    items: Dict[str, Dict[str, Any]],
    capture: Dict[str, Any],
    template: Dict[str, Any],
    api_has_more: List[int],
    seen_api_urls: List[str],
    fetch_replay: bool = True,
    reporter: Any = None,
    seg_no: int = 1,
) -> Dict[str, Any]:
    """跑一段滚动采集（一个新页面 = 一个新会话）。

    ``resume`` 非空时把新页第一份列表请求的响应替换成「从断点游标继续」
    的引导响应（route.fulfill 伪装响应，不篡改请求，签名照旧由页面 SDK 生成）。
    """
    def _log(message: str) -> None:
        if reporter is not None:
            try:
                reporter.update_step("浏览器采集", message)
            except Exception:  # noqa: BLE001
                pass

    context = await browser.new_context(
        user_agent=USER_AGENT, locale="zh-CN", viewport={"width": 1600, "height": 900}
    )
    if cookies:
        try:
            await context.add_cookies(cookies)
        except Exception:  # noqa: BLE001
            pass
    page = await context.new_page()
    pending: List[asyncio.Task] = []
    seg: Dict[str, Any] = {"seg": seg_no}
    start_count = len(items)
    resume_cursor = str((resume or {}).get("cursor") or "")

    async def _handle_response(response) -> None:
        url = response.url or ""
        if "/aweme/" in url or "/collects/" in url:
            seen_api_urls.append(url.split("?")[0])
        if not any(path in url for path in api_paths):
            return
        if owner_sec_uid:
            owner = _response_owner_sec_uid(url)
            if owner != owner_sec_uid:
                # 页面顺带请求的登录账号自己的列表（或无归属的响应）
                key = "skipped_foreign" if owner else "skipped_no_owner"
                capture[key] = int(capture.get(key) or 0) + 1
                return
        try:
            capture["req_urls"].append(response.request.url or url)
        except Exception:  # noqa: BLE001
            capture["req_urls"].append(url)
        try:
            body_text = await response.text()
        except Exception:  # noqa: BLE001
            return
        try:
            payload = json.loads(body_text)
        except Exception:  # noqa: BLE001
            # 非 JSON = WAF 拦截页（2026-11-27 实测掐断即返回 HTML 正文）
            capture["waf_hits"] = int(capture.get("waf_hits") or 0) + 1
            return
        if isinstance(payload, dict):
            if template.get("body") is None and (
                "aweme_list" in payload or "items" in payload
            ):
                try:
                    req_path = urlparse(response.request.url or url).path
                except Exception:  # noqa: BLE001
                    req_path = urlparse(url).path
                template["body"] = body_text
                template["path"] = req_path
                template["cursor_key"] = (
                    "max_cursor"
                    if "max_cursor" in payload
                    else ("cursor" if "cursor" in payload else "max_cursor")
                )
            if "has_more" in payload:
                api_has_more.append(1 if payload.get("has_more") else 0)
            nxt = payload.get("max_cursor")
            if nxt in (None, ""):
                nxt = payload.get("cursor")
            if nxt not in (None, ""):
                capture["next_cursor"] = nxt
            _merge_items(items, payload)

    def _on_response(response) -> None:
        pending.append(asyncio.create_task(_handle_response(response)))

    page.on("response", _on_response)

    if resume_cursor:
        async def _handle_route(route) -> None:
            try:
                req = route.request
                url = req.url or ""
                if not any(path in url for path in api_paths):
                    await route.continue_()
                    return
                if template.get("path") and urlparse(url).path != template.get("path"):
                    await route.continue_()
                    return
                if owner_sec_uid and _response_owner_sec_uid(url) != owner_sec_uid:
                    await route.continue_()
                    return
                if _request_cursor(url) not in ("", "0"):
                    await route.continue_()
                    return
                body = _build_redirect_body(template, resume_cursor)
                if not body:
                    await route.continue_()
                    return
                await route.fulfill(
                    status=200,
                    content_type="application/json; charset=utf-8",
                    body=body,
                )
            except Exception:  # noqa: BLE001
                try:
                    await route.continue_()
                except Exception:  # noqa: BLE001
                    pass

        try:
            await page.route("**/*", _handle_route)
        except Exception:  # noqa: BLE001
            pass

    try:
        await page.goto(page_url, wait_until="domcontentloaded", timeout=60_000)
    except Exception as exc:  # noqa: BLE001
        try:
            await context.close()
        except Exception:  # noqa: BLE001
            pass
        if seg_no == 1:
            raise BrowserCollectError(f"打开抖音页面失败：{exc}")
        seg["stop_reason"] = "open_failed"
        seg["new_items"] = 0
        return seg
    await page.wait_for_timeout(3000)

    body_text = ""
    try:
        body_text = (await page.inner_text("body"))[:4000]
    except Exception:  # noqa: BLE001
        pass
    page_title = ""
    try:
        page_title = await page.title()
    except Exception:  # noqa: BLE001
        pass
    if "验证码" in page_title or (
        any(marker.lower() in body_text.lower() for marker in CAPTCHA_MARKERS) and not items
    ):
        try:
            await context.close()
        except Exception:  # noqa: BLE001
            pass
        raise BrowserCollectError(
            "抖音弹出了人机验证（验证码中间页），无法自动完成。"
            "请稍后重试、降低提交频率；若持续出现，请重新复制浏览器 Cookie"
        )

    _log(
        f"开始滚动加载（第 {seg_no} 段，目标："
        f"{'全部' if not expected_count else str(expected_count) + ' 条'}）"
    )
    idle = 0
    rounds_left = int(max_scrolls or 3000)
    stall_waves = 0
    stop_reason = "max_rounds"
    while True:
        if expected_count and len(items) >= expected_count:
            stop_reason = "expected"
            break
        if time.monotonic() > deadline:
            capture["timeout"] = True
            stop_reason = "timeout"
            break
        if rounds_left <= 0:
            break
        rounds_left -= 1
        before = len(items)
        try:
            # 三种滚动方式组合，确保命中真正的滚动容器（单用滚轮容易错过）
            await page.evaluate("window.scrollBy(0, 2500)")
            await page.mouse.wheel(0, 2500)
            await page.evaluate(
                """() => {
                    const els = document.querySelectorAll('a[href*="/video/"], a[href*="/note/"]');
                    if (els.length) els[els.length - 1].scrollIntoView({ block: 'end' });
                }"""
            )
        except Exception:  # noqa: BLE001
            stop_reason = "scroll_error"
            break
        await page.wait_for_timeout(1200)
        if len(items) > before:
            idle = 0
            if reporter is not None:
                try:
                    reporter.update_step("浏览器采集", f"已收集 {len(items)} 项")
                except Exception:  # noqa: BLE001
                    pass
        else:
            idle += 1
            # 接口明确说「没有更多」且几轮无新增，即认定到底（真实到底时
            # 通常只回一个 has_more=0，不要求连续多页）
            if api_has_more and api_has_more[-1] == 0 and idle >= 8:
                stop_reason = "has_more_0"
                break
            # 出现过 WAF 掐断响应时页面分页不会自行恢复（2026-11-27 实验：
            # 冷却 10 分钟也不恢复），早点换段续采，不空等
            waf_seen = int(capture.get("waf_hits") or 0) > 0
            limit = 8 if waf_seen else int(idle_rounds or 45)
            if idle >= limit:
                if not waf_seen and stall_waves < 3:
                    stall_waves += 1
                    _log(f"连续 {idle} 轮无新增（疑似限流），暂停 10 秒继续（{stall_waves}/3）")
                    await page.wait_for_timeout(10_000)
                    idle = 0
                    continue
                stop_reason = "idle"
                break

    seg["stop_reason"] = stop_reason
    seg["stall_waves"] = stall_waves
    seg["last_has_more"] = api_has_more[-1] if api_has_more else None
    _log(
        f"第 {seg_no} 段停止：{stop_reason}，累计 {len(items)} 项"
        f"（最后接口 has_more={seg['last_has_more']}）"
    )

    # 接口没有明确到底、也没到数量上限时，用页内 fetch 从断点继续翻页
    # （series/aweme 可补页；favorite/aweme/post 复放返回 WAF，仅对收藏夹生效）
    if fetch_replay and stop_reason not in ("has_more_0", "expected"):
        try:
            await _fetch_replay_paginate(page, items, capture, seg, _log)
        except Exception:  # noqa: BLE001
            pass

    # 收尾前捕获最新页面状态，失败时供诊断
    try:
        seg["page_title"] = await page.title()
    except Exception:  # noqa: BLE001
        seg["page_title"] = page_title
    try:
        body_text = await page.inner_text("body")
    except Exception:  # noqa: BLE001
        pass
    seg["body_preview"] = " ".join((body_text or "").split())[:200]

    if pending:
        try:
            await asyncio.wait_for(
                asyncio.gather(*pending, return_exceptions=True), timeout=10
            )
        except Exception:  # noqa: BLE001
            pass
    try:
        await context.close()
    except Exception:  # noqa: BLE001
        pass

    seg["new_items"] = len(items) - start_count
    seg["next_cursor"] = capture.get("next_cursor")
    seg["waf_hits"] = int(capture.get("waf_hits") or 0)
    return seg

def _raise_empty(mode_hints: Tuple[str, ...], stats: Dict[str, Any], seen_api_urls_note: str = "") -> None:
    body_text = str(stats.get("body_preview") or "")
    lowered = body_text.lower()
    if any(hint in body_text or hint in lowered for hint in mode_hints):
        return  # 页面明确说了列表为空/不可见，交由调用方按空列表处理
    raise BrowserCollectError(
        "浏览器采集未拿到任何作品。页面状态："
        f"title={stats.get('page_title') or '-'}, 正文预览={body_text or '-'}, "
        f"捕获的接口请求={stats.get('api_urls_seen', 0)} 个{seen_api_urls_note}。"
        "常见原因：列表非公开、触发抖音风控，或列表接口未被页面触发"
    )

async def collect_user_items_via_browser(
    *,
    sec_uid: str,
    mode: str,
    cookie_payload: List[Dict[str, str]],
    expected_count: int = 0,
    max_scrolls: int = 3000,
    idle_rounds: int = 45,
    timeout_s: int = 3600,
    headless: bool = True,
    reporter: Any = None,
    max_resume_segments: int = 20,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """滚动采集指定用户某个 Tab 的作品，返回 (完整作品列表, 统计信息)。

    like/post 模式按 sec_user_id 过滤归属，排除页面顺带返回的登录账号
    自己的列表（2026-11-27 实测每个页面都会混入）。
    """
    tab = TABS.get(mode)
    if tab is None:
        raise BrowserCollectError(f"浏览器采集暂不支持模式：{mode}")

    target_url = f"{BASE_URL}/user/{sec_uid}?{tab['query']}"
    owner = sec_uid if mode in ("like", "post") and sec_uid and sec_uid != "self" else None

    items, stats = await _collect_on_page(
        page_url=target_url,
        api_paths=tab["api_paths"],
        cookie_payload=cookie_payload,
        owner_sec_uid=owner,
        expected_count=expected_count,
        max_scrolls=max_scrolls,
        idle_rounds=idle_rounds,
        timeout_s=timeout_s,
        headless=headless,
        reporter=reporter,
        max_resume_segments=max_resume_segments,
        # favorite/aweme/post 的页内 fetch 复放只返回 WAF 页（2026-11-27
        # 实测），点赞/作品的完整性靠分段续采，不浪费请求额度
        fetch_replay=mode not in ("like", "post"),
    )
    stats["mode"] = mode

    if not items:
        # 页面一个请求都没触发时，退化为页内 fetch 直接调接口（显式参数）
        if mode in ("like", "post"):
            await _user_explicit_fetch(sec_uid, tab, items, stats, reporter, cookie_payload)
        if not items:
            body_text = str(stats.get("body_preview") or "")
            lowered = body_text.lower()
            if any(hint in body_text or hint in lowered for hint in tab["empty_hints"]):
                return [], stats
            _raise_empty(tab["empty_hints"], stats)
    return list(items.values()), stats

async def _user_explicit_fetch(
    sec_uid: str,
    tab: Dict[str, Any],
    items: Dict[str, Dict[str, Any]],
    stats: Dict[str, Any],
    reporter: Any,
    cookie_payload: Optional[List[Dict[str, str]]] = None,
) -> None:
    """页面完全没触发列表请求时的兜底：页内 fetch 显式调列表接口。"""
    try:
        from playwright.async_api import async_playwright
    except Exception:  # noqa: BLE001
        return

    def _log(message: str) -> None:
        if reporter is not None:
            try:
                reporter.update_step("浏览器采集", message)
            except Exception:  # noqa: BLE001
                pass

    async with async_playwright() as playwright:
        executable = _resolve_chromium()
        launch_kwargs: Dict[str, Any] = {
            "headless": True,
            "args": ["--disable-blink-features=AutomationControlled", "--disable-dev-shm-usage", "--no-sandbox"],
        }
        if executable:
            launch_kwargs["executable_path"] = executable
        browser = await playwright.chromium.launch(**launch_kwargs)
        context = await browser.new_context(
            user_agent=USER_AGENT, locale="zh-CN", viewport={"width": 1600, "height": 900}
        )
        safe_cookies = sanitize_cookie_payload(cookie_payload or [])
        if safe_cookies:
            await context.add_cookies(safe_cookies)
        page = await context.new_page()
        try:
            await page.goto(
                f"{BASE_URL}/user/{sec_uid}?{tab['query']}",
                wait_until="domcontentloaded",
                timeout=60_000,
            )
            await page.wait_for_timeout(3000)
            _log("页面未触发列表请求，尝试页内 fetch")
            api_path = tab["api_paths"][0]
            cursor = 0
            for _ in range(500):
                params = {
                    "device_platform": "webapp",
                    "aid": "6383",
                    "channel": "channel_pc_web",
                    "sec_user_id": sec_uid,
                    "max_cursor": str(cursor),
                    "count": "20",
                    "version_code": "290100",
                    "cookie_enabled": "true",
                }
                try:
                    payload = await asyncio.wait_for(
                        page.evaluate(
                            _FETCH_SCRIPT,
                            [f"https://www-hj.douyin.com{api_path}", urlencode(params)],
                        ),
                        timeout=25,
                    )
                except Exception:  # noqa: BLE001
                    break
                if not isinstance(payload, dict) or payload.get("__error"):
                    break
                added = _merge_items(items, payload)
                stats["fetch_pages"] = int(stats.get("fetch_pages") or 0) + 1
                has_more = payload.get("has_more")
                if not has_more or added == 0:
                    break
                next_cursor = payload.get("max_cursor")
                if next_cursor in (None, "") or str(next_cursor) == str(cursor):
                    break
                cursor = next_cursor
        except Exception:  # noqa: BLE001
            pass
        try:
            await browser.close()
        except Exception:  # noqa: BLE001
            pass
    stats["collected"] = len(items)

async def collect_collection_items_via_browser(
    *,
    mix_id: str,
    cookie_payload: List[Dict[str, str]],
    expected_count: int = 0,
    max_scrolls: int = 3000,
    idle_rounds: int = 45,
    timeout_s: int = 3600,
    headless: bool = True,
    reporter: Any = None,
    max_resume_segments: int = 20,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """采集指定收藏夹（/collection/{id}）的作品，返回 (作品列表, 统计)。

    统计里 ``folder_name`` 尽力取收藏夹名（页面/响应里拿不到时为空）。
    """
    target_url = f"{BASE_URL}/collection/{mix_id}"
    items, stats = await _collect_on_page(
        page_url=target_url,
        api_paths=COLLECTION_API_PATHS,
        cookie_payload=cookie_payload,
        owner_sec_uid=None,
        expected_count=expected_count,
        max_scrolls=max_scrolls,
        idle_rounds=idle_rounds,
        timeout_s=timeout_s,
        headless=headless,
        reporter=reporter,
        max_resume_segments=max_resume_segments,
    )
    stats["mode"] = "collection"
    stats["mix_id"] = mix_id

    folder_name = ""
    for item in items.values():
        for key in ("mix_info", "series_info"):
            info = item.get(key)
            if isinstance(info, dict):
                folder_name = str(
                    info.get("mix_name") or info.get("name") or info.get("title") or ""
                ).strip()
                if folder_name:
                    break
        if folder_name:
            break
    if not folder_name:
        title = str(stats.get("page_title") or "")
        folder_name = title.removesuffix(" - 抖音").strip()[:40] if title else ""
    stats["folder_name"] = folder_name
    return list(items.values()), stats

async def collect_user_public_folders_via_browser(
    *,
    sec_uid: str,
    cookie_payload: List[Dict[str, str]],
    headless: bool = True,
    reporter: Any = None,
) -> List[Dict[str, str]]:
    """枚举指定用户的公开收藏夹，返回 [{"id": 收藏夹ID, "name": 名称}]。

    收藏夹列表接口与 DOM 链接双通道收集；只接受归属该用户的响应。拿不到
    时返回空列表（调用方提示用户直接粘贴收藏夹链接）。
    """
    try:
        from playwright.async_api import async_playwright
    except Exception as exc:  # noqa: BLE001
        raise BrowserCollectError(f"未安装浏览器组件（pip install playwright）：{exc}")

    def _log(message: str) -> None:
        if reporter is not None:
            try:
                reporter.update_step("浏览器采集", message)
            except Exception:  # noqa: BLE001
                pass

    folders: Dict[str, Dict[str, str]] = {}
    target_url = f"{BASE_URL}/user/{sec_uid}?showTab=favorite_collection"

    async with async_playwright() as playwright:
        executable = _resolve_chromium()
        launch_kwargs: Dict[str, Any] = {
            "headless": headless,
            "args": ["--disable-blink-features=AutomationControlled", "--disable-dev-shm-usage", "--no-sandbox"],
        }
        if executable:
            launch_kwargs["executable_path"] = executable
        browser = await playwright.chromium.launch(**launch_kwargs)
        context = await browser.new_context(
            user_agent=USER_AGENT, locale="zh-CN", viewport={"width": 1600, "height": 900}
        )
        safe_cookies = sanitize_cookie_payload(cookie_payload)
        if safe_cookies:
            await context.add_cookies(safe_cookies)
        page = await context.new_page()
        pending: List[asyncio.Task] = []

        def _remember(folder_id: str, name: str = "") -> None:
            folder_id = str(folder_id or "").strip()
            if not folder_id or not folder_id.isdigit():
                return
            entry = folders.setdefault(folder_id, {"id": folder_id, "name": ""})
            if name and not entry["name"]:
                entry["name"] = name[:60]

        async def _handle_response(response) -> None:
            url = response.url or ""
            if not any(path in url for path in FOLDER_LIST_API_PATHS):
                return
            owner = _response_owner_sec_uid(url)
            if owner and owner != sec_uid:
                return
            try:
                payload = await response.json()
            except Exception:  # noqa: BLE001
                return
            if not isinstance(payload, dict):
                return
            for key in ("collects_list", "collects", "mix_infos", "mix_list"):
                value = payload.get(key)
                if not isinstance(value, list):
                    continue
                for entry in value:
                    if not isinstance(entry, dict):
                        continue
                    info = entry.get("mix_info") if isinstance(entry.get("mix_info"), dict) else entry
                    folder_id = (
                        info.get("collects_id")
                        or info.get("mix_id")
                        or info.get("id")
                        or entry.get("collects_id")
                        or entry.get("mix_id")
                    )
                    name = str(
                        info.get("collects_name")
                        or info.get("mix_name")
                        or info.get("name")
                        or ""
                    ).strip()
                    _remember(str(folder_id or ""), name)
                break

        def _on_response(response) -> None:
            pending.append(asyncio.create_task(_handle_response(response)))

        page.on("response", _on_response)
        _log("打开用户主页收藏夹页签")
        try:
            await page.goto(target_url, wait_until="domcontentloaded", timeout=60_000)
        except Exception as exc:  # noqa: BLE001
            await browser.close()
            raise BrowserCollectError(f"打开抖音页面失败：{exc}")
        await page.wait_for_timeout(4000)
        for _ in range(3):
            try:
                await page.evaluate("window.scrollBy(0, 1500)")
                await page.wait_for_timeout(1000)
            except Exception:  # noqa: BLE001
                break
        # DOM 链接通道：收藏夹卡片指向 /collection/{id}
        try:
            hrefs = await page.eval_on_selector_all(
                "a[href*='/collection/']",
                "els => els.map(e => e.getAttribute('href'))",
            )
            import re as _re

            for href in hrefs or []:
                match = _re.search(r"/collection/(\d+)", href or "")
                if match:
                    _remember(match.group(1))
        except Exception:  # noqa: BLE001
            pass
        if pending:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*pending, return_exceptions=True), timeout=10
                )
            except Exception:  # noqa: BLE001
                pass
        try:
            await browser.close()
        except Exception:  # noqa: BLE001
            pass

    return list(folders.values())


async def resolve_share_token_via_browser(
    *,
    token: str,
    title: str = "",
    cookie_payload: Optional[List[Dict[str, str]]] = None,
    headless: bool = True,
) -> Dict[str, Any]:
    """解析抖音分享口令（##token##）指向的目标链接。

    官方只在 App 内解析口令 token（2026-12 实测：网页搜索、搜索框粘贴、
    剪贴板检测、/share/user/{token} 分享页都不识别 token）。网页端可用的
    确定性通道是按口令【标题】在抖音搜索里匹配：

    1) 用户口令（标题=用户昵称）→ 用户搜索昵称精确匹配 → 主页链接；
    2) 作品口令（标题=作品标题）→ 视频搜索按标题匹配 → 作品链接。

    返回 {"urls": [...], "label": ..., "method": ...}；解析不到返回 {"urls": []}。
    """
    try:
        from playwright.async_api import async_playwright
    except Exception:  # noqa: BLE001
        return {"urls": [], "label": "", "method": "无浏览器组件"}

    title = str(title or "").strip()
    token = str(token or "").strip()
    if not title:
        return {"urls": [], "label": token, "method": "口令缺少可识别标题"}

    result: Dict[str, Any] = {"urls": [], "label": "", "method": ""}
    async with async_playwright() as playwright:
        executable = _resolve_chromium()
        launch_kwargs: Dict[str, Any] = {
            "headless": headless,
            "args": ["--disable-blink-features=AutomationControlled", "--disable-dev-shm-usage", "--no-sandbox"],
        }
        if executable:
            launch_kwargs["executable_path"] = executable
        browser = await playwright.chromium.launch(**launch_kwargs)
        context = await browser.new_context(
            user_agent=USER_AGENT, locale="zh-CN", viewport={"width": 1600, "height": 900}
        )
        safe_cookies = sanitize_cookie_payload(cookie_payload or [])
        if safe_cookies:
            await context.add_cookies(safe_cookies)

        # 1) 用户口令：用户搜索昵称精确匹配
        page = await context.new_page()
        try:
            from urllib.parse import quote

            await page.goto(
                f"{BASE_URL}/search/{quote(title)}?type=user",
                wait_until="domcontentloaded",
                timeout=60_000,
            )
            await page.wait_for_timeout(5000)
            cards = await page.eval_on_selector_all(
                "a[href*='/user/']",
                """els => els.map(e => ({h: e.getAttribute('href') || '', t: (e.innerText||'').trim()}))""",
            )
            exact: List[Dict[str, str]] = []
            for card in cards or []:
                match = re.search(r"/user/([^/?#]+)", card.get("h") or "")
                if not match:
                    continue
                nick = (card.get("t") or "").split("\n")[0].strip()
                if nick == title:
                    exact.append({"h": card["h"], "nick": nick})
            if exact:
                sec = re.search(r"/user/([^/?#]+)", exact[0]["h"])
                result = {
                    "urls": [f"{BASE_URL}/user/{sec.group(1)}"],
                    "label": f"@{title}",
                    "method": "口令标题匹配用户",
                }
        except Exception:  # noqa: BLE001
            pass
        await page.close()

        # 2) 作品口令：视频搜索按标题匹配
        if not result["urls"]:
            page = await context.new_page()
            try:
                from urllib.parse import quote

                await page.goto(
                    f"{BASE_URL}/search/{quote(title)}?type=video",
                    wait_until="domcontentloaded",
                    timeout=60_000,
                )
                await page.wait_for_timeout(5000)
                links = await page.eval_on_selector_all(
                    "a[href]",
                    """els => els.map(e => e.getAttribute('href') || '')
                              .filter(h => /\\/(video|note)\\/\\d{15,}/.test(h))""",
                )
                for href in links or []:
                    match = re.search(r"/(?:video|note)/(\d{15,})", href)
                    if match:
                        result = {
                            "urls": [f"{BASE_URL}/video/{match.group(1)}"],
                            "label": title[:30],
                            "method": "口令标题匹配作品（搜索第一条）",
                        }
                        break
            except Exception:  # noqa: BLE001
                pass
            await page.close()

        try:
            await browser.close()
        except Exception:  # noqa: BLE001
            pass
    return result

async def collect_video_item_via_browser(
    *,
    url: str,
    cookie_payload: List[Dict[str, str]],
    headless: bool = True,
    reporter: Any = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """打开单个作品页，拦截 aweme/detail 响应拿完整作品数据（detail 接口被门禁）。"""
    items, stats = await _collect_on_page(
        page_url=url,
        api_paths=("/aweme/v1/web/aweme/detail/",),
        cookie_payload=cookie_payload,
        owner_sec_uid=None,
        expected_count=1,
        max_scrolls=2,
        idle_rounds=6,
        timeout_s=60,
        headless=headless,
        reporter=reporter,
    )
    stats["mode"] = "video"
    return list(items.values()), stats
