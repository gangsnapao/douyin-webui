"""下载引擎适配层：把 douyin-downloader 仓库当库调用。

引擎仓库通过环境变量 DOUYIN_ENGINE 指定（Docker 镜像里为 /app/douyin-downloader）。
本模块不与本包同名，且引擎仓库内的顶层包（core/config/auth 等）与本项目无冲突。
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
_ENGINE_ENV = "DOUYIN_ENGINE"
_engine_path: Optional[Path] = None
_engine_error: Optional[str] = None


class EngineError(RuntimeError):
    pass


def find_engine_path() -> Path:
    global _engine_error
    candidates: List[Path] = []
    env = str(os.getenv(_ENGINE_ENV) or "").strip()
    if env:
        candidates.append(Path(env))
    candidates.extend(
        [
            Path("/app/douyin-downloader"),
            PROJECT_ROOT / "engine",
            PROJECT_ROOT.parent / "repo-douyin-downloader",
            PROJECT_ROOT / "douyin-downloader",
        ]
    )
    for candidate in candidates:
        try:
            if (candidate / "core" / "__init__.py").exists():
                return candidate.resolve()
        except OSError:
            continue
    _engine_error = (
        "未找到 douyin-downloader 引擎目录，请设置环境变量 "
        f"{_ENGINE_ENV} 指向仓库路径"
    )
    raise EngineError(_engine_error)


def bootstrap() -> Path:
    """把引擎仓库加入 sys.path（幂等）。"""
    global _engine_path, _engine_error
    if _engine_path is not None:
        return _engine_path
    path = find_engine_path()
    path_str = str(path)
    if path_str not in sys.path:
        sys.path.insert(0, path_str)
    _engine_path = path
    _engine_error = None
    return path


def engine_info() -> Dict[str, Any]:
    global _engine_error
    try:
        path = bootstrap()
    except EngineError as exc:
        return {"ok": False, "path": "", "error": str(exc)}
    version = ""
    try:
        sys.path.insert(0, str(path))
        from agent_mode.version import get_version  # type: ignore

        version = str(get_version())
    except Exception:  # noqa: BLE001 - 版本探测失败不影响使用
        version = ""
    return {"ok": True, "path": str(path), "version": version, "error": _engine_error}


def _make_file_manager(folder: Path, settings: Dict[str, Any]) -> Any:
    """按作者归档；普通任务也直接写入下载根目录下的作者文件夹。

    ``folder`` 仍保留给任务日志和运行配置。媒体文件的根目录由
    ``author_output_root`` 指定时改为下载根目录，这样普通下载和订阅扫描
    都会复用 ``<download_root>/<nickname>``，不会被时间戳任务目录分隔。
    """
    from storage import FileManager  # type: ignore

    # 新版设置由 organize_by_author 统一控制；缺少该键时才回读旧键。
    organize = settings.get("organize_by_author")
    if organize is None:
        organize = settings.get("subfolders_by_author", False)
    if bool(organize):
        author_output_root = str(settings.get("author_output_root") or "").strip()
        if author_output_root:
            root = Path(author_output_root).expanduser()

            class _AuthorRootFileManager(FileManager):
                def get_author_dir(
                    self,
                    author_name,
                    *,
                    author_sec_uid=None,
                    author_dir_style="nickname",
                ):
                    safe_author = FileManager._compose_author_dir(
                        author_name,
                        author_sec_uid,
                        author_dir_style,
                    )
                    author_dir = root / safe_author
                    author_dir.mkdir(parents=True, exist_ok=True)
                    return author_dir

            return _AuthorRootFileManager(str(folder))
        return FileManager(str(folder))

    class _FlatFileManager(FileManager):
        def get_author_dir(self, author_name, *, author_sec_uid=None, author_dir_style="nickname"):
            self.base_path.mkdir(parents=True, exist_ok=True)
            return self.base_path

    return _FlatFileManager(str(folder))


def build_config(settings: Dict[str, Any], *, folder: Path, urls: List[str], modes: List[str], number: int):
    """构造一次运行的 ConfigLoader，全部覆盖项在内存中完成，不落敏感信息。"""
    bootstrap()
    from config import ConfigLoader  # type: ignore

    config = ConfigLoader(None)
    number_map = {
        "post": int(number),
        "like": int(number),
        "allmix": int(number),
        "mix": int(number),
        "music": int(number),
        "collect": int(number),
        "collectmix": int(number),
    }
    config.config.update(
        {
            "link": list(urls),
            "path": str(folder),
            "video": bool(settings.get("video", True)),
            "music": bool(settings.get("music", False)),
            "cover": bool(settings.get("cover", False)),
            "avatar": bool(settings.get("avatar", False)),
            "json": bool(settings.get("json", False)),
            # 平铺：不给每条作品建子文件夹，也不按模式分层
            "folderstyle": False,
            "group_by_mode": False,
            "filename_template": "{date}_{title}_{id}",
            "folder_template": "{date}_{title}_{id}",
            "author_dir": str(settings.get("author_dir") or "nickname"),
            "download_pinned": bool(settings.get("download_pinned", True)),
            "mode": list(modes),
            "number": number_map,
            "increase": {
                "post": True,
                "like": True,
                "allmix": True,
                "mix": True,
                "music": True,
            },
            "redownload_missing_files": True,
            "thread": int(settings.get("thread", 5) or 5),
            "retry_times": int(settings.get("retry_times", 3) or 3),
            "rate_limit": float(settings.get("rate_limit", 2) or 2),
            "proxy": str(settings.get("proxy") or ""),
            "database": False,
            "video_quality": str(settings.get("video_quality") or "highest"),
            "progress": {"quiet_logs": True},
            "transcript": {"enabled": False},
            "comments": {"enabled": False},
            # 引擎自带的浏览器兜底不启用：作品/点赞/收藏已由本服务的
            # browser_items 统一采集（系统 Chromium），避免重复拉起浏览器
            "browser_fallback": {
                "enabled": False,
                "headless": True,
                "max_scrolls": int(settings.get("browser_max_scrolls", 240) or 240),
                "idle_rounds": 8,
                "wait_timeout_seconds": 600,
            },
        }
    )
    return config


async def run_phase(
    *,
    urls: List[str],
    modes: List[str],
    number: int,
    settings: Dict[str, Any],
    folder: Path,
    cookie_file: Path,
    reporter: Any,
    task_id: str,
    via_browser: bool = False,
) -> Dict[str, Any]:
    """执行一个下载阶段（同一种模式分组），返回计数与错误列表。

    ``via_browser=True`` 时（点赞/收藏）：这些列表接口被 Argus 安全门禁拒绝
    纯 HTTP 请求，改为用 Playwright 加载真实页面拦截签名请求采集条目，再
    交给同一个下载器落盘。
    """
    bootstrap()
    from auth import CookieManager  # type: ignore
    from control import QueueManager, RateLimiter, RetryHandler  # type: ignore
    from core import (  # type: ignore
        UNSUPPORTED_URL_TYPE_DETAIL,
        DouyinAPIClient,
        DownloaderFactory,
        URLParser,
    )
    from storage import FileManager  # type: ignore
    from utils.validators import is_short_url, normalize_short_url  # type: ignore

    config = build_config(settings, folder=folder, urls=urls, modes=modes, number=number)
    cookie_manager = CookieManager(cookie_file=str(cookie_file))
    file_manager = _make_file_manager(folder, settings)
    rate_limiter = RateLimiter(max_per_second=float(settings.get("rate_limit", 2) or 2))
    retry_handler = RetryHandler(max_retries=int(settings.get("retry_times", 3) or 3))
    queue_manager = QueueManager(max_workers=int(settings.get("thread", 5) or 5))

    counts = {"total": 0, "success": 0, "failed": 0, "skipped": 0}
    errors: List[str] = []
    incomplete_reasons: List[str] = []

    async with DouyinAPIClient(
        cookie_manager.get_cookies(),
        proxy=str(settings.get("proxy") or "") or None,
    ) as api_client:
        for url in urls:
            try:
                target = url
                if is_short_url(target):
                    resolved = await api_client.resolve_short_url(normalize_short_url(target))
                    if not resolved:
                        raise RuntimeError(f"短链解析失败：{target}")
                    target = resolved

                parsed = URLParser.parse(target)
                if not parsed:
                    raise RuntimeError(f"不支持的链接：{target}")
                gated = UNSUPPORTED_URL_TYPE_DETAIL.get(str(parsed.get("type") or ""))
                if gated:
                    raise RuntimeError(gated)

                factory_type = parsed["type"]
                if via_browser and factory_type in ("collection", "video", "gallery"):
                    # 收藏夹/单作品条目由浏览器采集后走统一批量落盘（UserDownloader）
                    factory_type = "user"
                downloader = DownloaderFactory.create(
                    factory_type,
                    config,
                    api_client,
                    file_manager,
                    cookie_manager,
                    None,  # 不启用数据库：每个任务都是全新目录，磁盘检查即可去重
                    rate_limiter,
                    retry_handler,
                    queue_manager,
                    progress_reporter=reporter,
                    job_id=task_id,
                )
                if downloader is None:
                    raise RuntimeError(f"该链接类型暂不支持下载：{parsed['type']}")

                if via_browser and parsed.get("type") == "collection":
                    result = await _download_collection_via_browser(
                        parsed=parsed,
                        downloader=downloader,
                        cookies=cookie_manager.get_cookies(),
                        number=number,
                        settings=settings,
                        reporter=reporter,
                    )
                elif via_browser and parsed.get("type") in ("video", "gallery"):
                    result = await _download_single_via_browser(
                        parsed=parsed,
                        downloader=downloader,
                        cookies=cookie_manager.get_cookies(),
                        settings=settings,
                        reporter=reporter,
                    )
                elif via_browser:
                    result = await _download_via_browser(
                        parsed=parsed,
                        downloader=downloader,
                        api_client=api_client,
                        cookies=cookie_manager.get_cookies(),
                        modes=modes,
                        number=number,
                        settings=settings,
                        reporter=reporter,
                    )
                else:
                    result = await downloader.download(parsed)
                counts["total"] += int(result.total)
                counts["success"] += int(result.success)
                counts["failed"] += int(result.failed)
                counts["skipped"] += int(result.skipped)
                reason = getattr(result, "incomplete_reason", None)
                if reason:
                    incomplete_reasons.append(str(reason))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 单链接失败不中断整批
                message = f"{type(exc).__name__}: {exc}"
                errors.append(f"{url} -> {message}")

    return {
        "counts": counts,
        "errors": errors,
        "incomplete_reason": "；".join(dict.fromkeys(incomplete_reasons)) or None,
    }


def _browser_cookie_payload(cookies: Dict[str, str]) -> List[Dict[str, str]]:
    # Cookie 必须挂在 .douyin.com 域：列表接口走 www-hj.douyin.com 等子域，
    # 引擎的 _browser_cookie_payload 用 url=www.douyin.com 会变成 host-only，
    # 请求子域时不带登录态，列表返回空（2026-11-26 实测）。
    return [
        {"name": str(k), "value": str(v or ""), "domain": ".douyin.com", "path": "/"}
        for k, v in (cookies or {}).items()
        if k
    ]

def _apply_item_filters(downloader: Any, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """与引擎策略同口径的过滤：时间窗、媒体类型。"""
    for filter_name in ("_filter_by_time", "_filter_by_media_type"):
        filter_fn = getattr(downloader, filter_name, None)
        if callable(filter_fn):
            try:
                items = filter_fn(items) or []
            except Exception:  # noqa: BLE001
                pass
    return items

def _limit_items(downloader: Any, items: List[Dict[str, Any]], mode: str) -> List[Dict[str, Any]]:
    """与引擎同口径的数量上限（number=0 表示全部）。"""
    limit_fn = getattr(downloader, "_limit_count", None)
    if callable(limit_fn):
        try:
            items = limit_fn(items, mode) or items
        except Exception:  # noqa: BLE001
            pass
    return items

async def _download_collection_via_browser(
    *,
    parsed: Dict[str, Any],
    downloader: Any,
    cookies: Dict[str, str],
    number: int,
    settings: Dict[str, Any],
    reporter: Any,
):
    """收藏夹（/collection/{id}）浏览器采集 + 引擎下载器落盘。"""
    from .browser_items import collect_collection_items_via_browser  # noqa: WPS433

    mix_id = str(parsed.get("mix_id") or "").strip()
    if not mix_id:
        raise RuntimeError(f"无法从链接识别收藏夹 ID：{parsed.get('original_url')}")

    items, stats = await collect_collection_items_via_browser(
        mix_id=mix_id,
        cookie_payload=_browser_cookie_payload(cookies),
        expected_count=int(number or 0),
        max_scrolls=int(settings.get("browser_max_scrolls", 3000) or 3000),
        idle_rounds=45,
        timeout_s=int(settings.get("browser_timeout_s", 3600) or 3600),
        headless=True,
        reporter=reporter,
        max_resume_segments=int(settings.get("browser_max_resume_segments", 20) or 20),
    )
    folder_name = str(stats.get("folder_name") or "").strip() or f"收藏夹{mix_id}"
    if reporter is not None:
        reporter.update_step(
            "浏览器采集", f"收藏夹「{folder_name}」采集完成：{len(items)} 项，开始下载"
        )

    items = _apply_item_filters(downloader, items)
    items = _limit_items(downloader, items, "collect")
    result = await downloader._download_mode_items(  # type: ignore[attr-defined]
        mode="collect",
        items=items,
        author_name=folder_name,
        author_sec_uid="",
        seen_aweme_ids=set(),
    )
    return result

async def _download_single_via_browser(
    *,
    parsed: Dict[str, Any],
    downloader: Any,
    cookies: Dict[str, str],
    settings: Dict[str, Any],
    reporter: Any,
):
    """单作品（/video/、/note/）：浏览器拦截 detail 响应后落盘。

    detail 接口被 Argus 门禁，只能借作品页自己的签名请求拿数据。
    """
    from .browser_items import collect_video_item_via_browser  # noqa: WPS433

    aweme_id = str(parsed.get("aweme_id") or "").strip()
    if not aweme_id:
        raise RuntimeError(f"无法从链接识别作品：{parsed.get('original_url')}")
    kind = "note" if parsed.get("type") == "gallery" else "video"
    page_url = f"https://www.douyin.com/{kind}/{aweme_id}"
    if reporter is not None:
        reporter.update_step("浏览器采集", f"获取作品数据（{aweme_id}）")
    items, stats = await collect_video_item_via_browser(
        url=page_url,
        cookie_payload=_browser_cookie_payload(cookies),
        headless=True,
        reporter=reporter,
    )
    if not items:
        raise RuntimeError("未能从作品页获取数据（作品可能已删除或设为私密）")
    item = items[0]
    author = item.get("author") if isinstance(item.get("author"), dict) else {}
    author_name = str(author.get("nickname") or "单作品")
    items = _apply_item_filters(downloader, items)
    result = await downloader._download_mode_items(  # type: ignore[attr-defined]
        mode="post",
        items=items,
        author_name=author_name,
        author_sec_uid=str(author.get("sec_uid") or ""),
        seen_aweme_ids=set(),
    )
    return result

async def _download_via_browser(
    *,
    parsed: Dict[str, Any],
    downloader: Any,
    api_client: Any,
    cookies: Dict[str, str],
    modes: List[str],
    number: int,
    settings: Dict[str, Any],
    reporter: Any,
):
    """浏览器采集条目 + 引擎下载器落盘。

    - 作品/点赞：采集链接账号自己的列表（按 sec_user_id 过滤归属）；
    - 收藏 + 链接账号：采集该账号的公开收藏夹（不再误下登录账号自己的收藏）；
    - 收藏 + 未贴链接（sec_uid=self）：登录账号自己的收藏（引擎限制）。
    """
    from .browser_items import (  # noqa: WPS433
        BrowserCollectError,
        collect_collection_items_via_browser,
        collect_user_items_via_browser,
        collect_user_public_folders_via_browser,
    )

    sec_uid = str(parsed.get("sec_uid") or "").strip()
    if not sec_uid:
        raise RuntimeError(f"无法从链接识别用户：{parsed.get('original_url')}")

    # 作者昵称用真实资料（接口未被门禁）；self 收藏与收藏夹按各自语义命名
    author_name = "self" if sec_uid == "self" else sec_uid
    if sec_uid != "self":
        try:
            user_info = await api_client.get_user_info(sec_uid) or {}
            author_name = str(user_info.get("nickname") or sec_uid)
        except Exception:  # noqa: BLE001 - 昵称拿不到就用 sec_uid 命名
            pass
        if reporter is not None:
            try:
                reporter.on_author(nickname=author_name, sec_uid=sec_uid)
            except Exception:  # noqa: BLE001
                pass

    cookie_payload = _browser_cookie_payload(cookies)
    collect_kwargs: Dict[str, Any] = {
        "expected_count": int(number or 0),
        "max_scrolls": int(settings.get("browser_max_scrolls", 3000) or 3000),
        "idle_rounds": 45,
        "timeout_s": int(settings.get("browser_timeout_s", 3600) or 3600),
        "headless": True,
        "reporter": reporter,
        "max_resume_segments": int(settings.get("browser_max_resume_segments", 20) or 20),
    }

    totals = {"total": 0, "success": 0, "failed": 0, "skipped": 0}
    incomplete: List[str] = []
    # 平铺布局下同一作品只落一份，跨模式/收藏夹共享去重集合
    seen_aweme_ids: set = set()

    async def _download(items: List[Dict[str, Any]], mode_key: str, name: str, name_sec_uid: str):
        items = _apply_item_filters(downloader, items)
        items = _limit_items(downloader, items, mode_key)
        result = await downloader._download_mode_items(  # type: ignore[attr-defined]
            mode=mode_key,
            items=items,
            author_name=name,
            author_sec_uid=name_sec_uid,
            seen_aweme_ids=seen_aweme_ids,
        )
        totals["total"] += int(result.total)
        totals["success"] += int(result.success)
        totals["failed"] += int(result.failed)
        totals["skipped"] += int(result.skipped)
        reason = getattr(result, "incomplete_reason", None)
        if reason:
            incomplete.append(str(reason))

    for mode in modes:
        label = {"like": "点赞", "collect": "收藏", "post": "作品", "collectmix": "收藏夹"}.get(mode, mode)

        if mode in ("collect", "collectmix") and sec_uid != "self":
            # 链接账号的公开收藏夹：逐个收藏夹采集下载
            if reporter is not None:
                reporter.update_step("浏览器采集", f"采集{label}列表（链接账号的公开收藏夹）")
            folders = await collect_user_public_folders_via_browser(
                sec_uid=sec_uid, cookie_payload=cookie_payload, headless=True, reporter=reporter
            )
            if not folders:
                raise BrowserCollectError(
                    "该用户没有公开的收藏夹（可能未公开或已隐藏）。"
                    "要下载指定收藏夹，请直接粘贴收藏夹链接（https://www.douyin.com/collection/…）"
                )
            for folder in folders:
                folder_name = (folder.get("name") or "").strip() or f"收藏夹{folder['id']}"
                items, stats = await collect_collection_items_via_browser(
                    mix_id=folder["id"], cookie_payload=cookie_payload, **collect_kwargs
                )
                if reporter is not None:
                    reporter.update_step(
                        "浏览器采集", f"收藏夹「{folder_name}」采集完成：{len(items)} 项，开始下载"
                    )
                await _download(items, "collect", folder_name, sec_uid)
            continue

        if reporter is not None:
            reporter.update_step("浏览器采集", f"采集{label}列表（真实网页上下文）")
        items, stats = await collect_user_items_via_browser(
            sec_uid="self" if mode in ("collect", "collectmix") else sec_uid,
            mode="collect" if mode in ("collect", "collectmix") else mode,
            cookie_payload=cookie_payload,
            **collect_kwargs,
        )
        if reporter is not None:
            reporter.update_step(
                "浏览器采集", f"{label}采集完成：{stats.get('collected', len(items))} 项，开始下载"
            )
        mode_key = "collect" if mode in ("collect", "collectmix") else mode
        name = "self" if mode_key == "collect" else author_name
        name_sec = "self" if mode_key == "collect" else sec_uid
        await _download(items, mode_key, name, name_sec)

    class _BrowserResult:
        pass

    out = _BrowserResult()
    out.total = totals["total"]
    out.success = totals["success"]
    out.failed = totals["failed"]
    out.skipped = totals["skipped"]
    out.incomplete_reason = "；".join(dict.fromkeys(incomplete)) or None
    return out
