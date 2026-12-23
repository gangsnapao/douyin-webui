"""任务队列与执行编排。

核心规则（对应用户需求）：
    - 普通任务保留任务记录；媒体默认按作品作者归档到同名目录；
- 「作品/点赞」与「收藏」分成独立阶段跑（引擎限制：collect 不能与其它模式混跑）；
- 收藏跟随链接账号（其公开收藏夹），完全不贴链接时才下载登录账号自己的收藏；
- 收藏夹链接（/collection/…）单独成阶段，只下载指定收藏夹。
"""
from __future__ import annotations

import asyncio
import copy
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import engine
from .progress import TaskProgressReporter
from .settings import SettingsStore
from .task_store import TaskStore, append_log, now_iso
from .subscription_store import SubscriptionStore
from .notifications import MailAlerts

MODE_LABELS = {
    "post": "作品",
    "like": "点赞",
    "collect": "收藏",
    "mix": "合集",
    "music": "音乐",
    "collectmix": "收藏夹",
}

REGULAR_MODES = ("post", "like", "mix", "music")
COLLECT_MODES = ("collect", "collectmix")
SELF_URL = "https://www.douyin.com/user/self"

_NAME_BAD_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_COLLECTION_URL_RE = re.compile(r"/(?:collection|mix)/(\d+)")
_SINGLE_WORK_RE = re.compile(r"/(?:video|note|gallery|slides)/(\d{15,})")
_KOULING_TOKEN_RE = re.compile(r"##\s*([0-9A-Za-z]{5,})\s*##")
_KOULING_TITLE_RE = re.compile(r"【([^】]{1,80})】")
_KOULING_MARKERS = ("长按复制此条消息", "[抖音口令]", "抖音口令", "打开抖音查看精彩内容")

def is_collection_url(url: str) -> bool:
    """收藏夹/合集页链接（https://www.douyin.com/collection/123…）。"""
    return bool(_COLLECTION_URL_RE.search(str(url or "")))

def is_single_work_url(url: str) -> bool:
    """单作品链接（/video/…、/note/…）。"""
    text = str(url or "")
    return bool(_SINGLE_WORK_RE.search(text)) or "modal_id=" in text

def extract_share_tokens(text: str) -> List[Dict[str, str]]:
    """识别分享口令，返回 [{"token":…, "title":…}]。

    新式口令形如【标题】…##TOKEN##[抖音口令]；旧式没有 ## 包裹时取正文
    里最长的字母数字段作为 token（仅在口令标记存在时才猜测）。"""
    text = str(text or "")
    title_m = _KOULING_TITLE_RE.search(text)
    title = title_m.group(1).strip() if title_m else ""
    tokens = list(dict.fromkeys(_KOULING_TOKEN_RE.findall(text)))
    if not tokens and any(marker in text for marker in _KOULING_MARKERS):
        runs = [r for r in re.findall(r"[0-9A-Za-z]{8,20}", text) if not r.isdigit()]
        if runs:
            tokens = [max(runs, key=len)]
    return [{"token": t, "title": title} for t in tokens]


def sanitize_name(name: str) -> str:
    cleaned = _NAME_BAD_CHARS.sub("", str(name or "")).strip().strip(".")
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned[:40] or "下载任务"


def extract_urls(text: str) -> List[str]:
    """从粘贴的分享口令/文本中提取 http(s) 链接。"""
    if not text:
        return []
    found = re.findall(r"https?://[^\s\"'<>\\]+", text)
    cleaned: List[str] = []
    for url in found:
        url = url.rstrip(".,;:!?)]}。，；：！？）】》")
        if url and url not in cleaned:
            cleaned.append(url)
    return cleaned


class TaskManager:
    def __init__(
        self,
        store: TaskStore,
        settings: SettingsStore,
        subscriptions: Optional[SubscriptionStore] = None,
    ):
        self.store = store
        self.settings = settings
        self.subscriptions = subscriptions
        self._active: Dict[str, asyncio.Task] = {}
        self._sem: Optional[asyncio.Semaphore] = None
        self._subscription_loop_task: Optional[asyncio.Task] = None
        self.alerts = MailAlerts()

    # ---------- 生命周期 ----------
    async def start(self) -> None:
        await self.alerts.start()
        self.store.mark_interrupted()
        concurrency = int(self.settings.get("concurrent_tasks", 1) or 1)
        self._sem = asyncio.Semaphore(max(1, min(4, concurrency)))
        if self.subscriptions is not None:
            self._subscription_loop_task = asyncio.create_task(self._subscription_loop())

    async def shutdown(self) -> None:
        if self._subscription_loop_task is not None:
            self._subscription_loop_task.cancel()
            await asyncio.gather(self._subscription_loop_task, return_exceptions=True)
            self._subscription_loop_task = None
        tasks = list(self._active.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.alerts.close()

    def subscription_summary(self) -> Dict[str, int]:
        if self.subscriptions is None:
            return {"total": 0, "enabled": 0}
        items = self.subscriptions.all()
        return {"total": len(items), "enabled": sum(1 for item in items if item.get("enabled", True))}

    @staticmethod
    def _parse_iso(value: Any) -> Optional[datetime]:
        if not value:
            return None
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            return None

    def _subscription_due(self, item: Dict[str, Any]) -> bool:
        if not item.get("enabled", True):
            return False
        next_run = self._parse_iso(item.get("next_run_at"))
        return next_run is None or next_run <= datetime.now(timezone.utc)

    async def _subscription_loop(self) -> None:
        """定期扫描订阅；作品 ID 的本地索引负责跳过已经下载的条目。"""
        while True:
            try:
                if self.subscriptions is not None:
                    for item in self.subscriptions.all():
                        if self._subscription_due(item):
                            try:
                                self._enqueue_subscription(item)
                            except Exception as exc:  # noqa: BLE001
                                interval = max(5, int(item.get("interval_minutes", 60) or 60))
                                retry_at = datetime.now(timezone.utc) + timedelta(minutes=min(interval, 30))
                                self.subscriptions.update(
                                    item["id"],
                                    {
                                        "last_error": str(exc),
                                        "next_run_at": retry_at.isoformat().replace("+00:00", "Z"),
                                    },
                                )
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                raise
            except Exception:
                await asyncio.sleep(30)

    def _subscription_folder(self, item: Dict[str, Any]) -> Path:
        """固定订阅作者的目录名；同名作者按首次订阅顺序分配目录。"""
        base = sanitize_name(item.get("nickname") or item.get("sec_uid") or "未知博主")
        stored_name = str(item.get("folder_name") or "").strip()
        if stored_name:
            folder_name = sanitize_name(stored_name)
        else:
            same_name = [
                other
                for other in (self.subscriptions.all() if self.subscriptions else [])
                if other.get("id") != item.get("id")
                and sanitize_name(other.get("nickname") or other.get("sec_uid") or "未知博主") == base
            ]
            base_is_taken = any(
                sanitize_name(other.get("folder_name") or "") == base
                for other in same_name
                if other.get("folder_name")
            )
            legacy_owners = [other for other in same_name if not other.get("folder_name")]
            created_key = (str(item.get("created_at") or ""), str(item.get("id") or ""))
            is_first_legacy_owner = not legacy_owners or created_key <= min(
                (str(other.get("created_at") or ""), str(other.get("id") or ""))
                for other in legacy_owners
            )
            if same_name and (base_is_taken or not is_first_legacy_owner):
                sec_uid = str(item.get("sec_uid") or "")
                suffix = sec_uid[-8:] or "author"
                folder_name = sanitize_name(f"{base[: 39 - len(suffix)]}_{suffix}")
            else:
                folder_name = base
            if self.subscriptions is not None and item.get("id"):
                item = self.subscriptions.update(item["id"], {"folder_name": folder_name}) or item
        root = self.settings.download_root() / folder_name
        root.mkdir(parents=True, exist_ok=True)
        return root

    async def _resolve_creator(self, url: str) -> Dict[str, str]:
        """从主页或作品链接解析 sec_uid、昵称和规范主页 URL。"""
        engine.bootstrap()
        from core import DouyinAPIClient, URLParser  # type: ignore
        from auth import CookieManager  # type: ignore
        from utils.validators import is_short_url, normalize_short_url  # type: ignore

        target_url = url
        if is_short_url(target_url):
            cookie_manager = CookieManager(cookie_file=str(self.settings.cookie_file()))
            async with DouyinAPIClient(cookie_manager.get_cookies()) as api_client:
                target_url = await api_client.resolve_short_url(normalize_short_url(target_url)) or ""
            if not target_url:
                raise ValueError("短链解析失败，无法识别博主")
        parsed = URLParser.parse(target_url)
        if not parsed:
            raise ValueError("无法识别抖音链接")
        sec_uid = str(parsed.get("sec_uid") or "").strip()
        nickname = ""
        if parsed.get("type") in ("video", "gallery"):
            from .browser_items import collect_video_item_via_browser

            items, _ = await collect_video_item_via_browser(
                url=target_url,
                cookie_payload=self._cookie_payload(),
                headless=True,
            )
            if not items:
                raise ValueError("无法从作品页解析博主信息，作品可能已删除或设为私密")
            author = items[0].get("author") if isinstance(items[0].get("author"), dict) else {}
            sec_uid = str(author.get("sec_uid") or "").strip()
            nickname = str(author.get("nickname") or "").strip()
        elif parsed.get("type") != "user" or not sec_uid:
            raise ValueError("订阅链接必须是博主主页链接或作品链接")

        if sec_uid and not nickname:
            cookie_manager = CookieManager(cookie_file=str(self.settings.cookie_file()))
            async with DouyinAPIClient(cookie_manager.get_cookies()) as api_client:
                try:
                    info = await api_client.get_user_info(sec_uid) or {}
                    nickname = str(info.get("nickname") or "").strip()
                except Exception:
                    nickname = ""
        if not sec_uid:
            raise ValueError("未能解析博主 sec_uid")
        nickname = sanitize_name(nickname or sec_uid)
        return {
            "sec_uid": sec_uid,
            "nickname": nickname,
            "profile_url": f"https://www.douyin.com/user/{sec_uid}",
        }

    async def create_subscription(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if self.subscriptions is None:
            raise RuntimeError("订阅存储未初始化")
        urls = extract_urls(str(payload.get("url") or ""))
        url = urls[0] if urls else str(payload.get("url") or "").strip()
        if not url:
            raise ValueError("请提供抖音博主主页或作品链接")
        creator = await self._resolve_creator(url)
        for item in self.subscriptions.all():
            if item.get("sec_uid") == creator["sec_uid"]:
                raise ValueError(f"已经订阅博主「{item.get('nickname') or creator['nickname']}」")
        try:
            interval = int(payload.get("interval_minutes", 60) or 60)
        except (TypeError, ValueError):
            raise ValueError("抓取间隔必须是整数分钟")
        interval = max(5, min(10080, interval))
        now = now_iso()
        subscription = {
            "id": "S" + uuid.uuid4().hex[:12],
            "url": creator["profile_url"],
            "profile_url": creator["profile_url"],
            "sec_uid": creator["sec_uid"],
            "nickname": creator["nickname"],
            "interval_minutes": interval,
            "enabled": bool(payload.get("enabled", True)),
            "next_run_at": now,
            "last_run_at": None,
            "last_task_id": None,
            "last_error": None,
            "created_at": now,
            "updated_at": now,
        }
        self.subscriptions.add(subscription)
        if subscription["enabled"]:
            self._enqueue_subscription(subscription)
        return self.subscriptions.get(subscription["id"]) or subscription

    def update_subscription(self, subscription_id: str, patch: Dict[str, Any]) -> Dict[str, Any]:
        if self.subscriptions is None:
            raise KeyError(subscription_id)
        item = self.subscriptions.get(subscription_id)
        if item is None:
            raise KeyError(subscription_id)
        cleaned: Dict[str, Any] = {}
        if "interval_minutes" in patch and patch["interval_minutes"] is not None:
            try:
                interval = int(patch["interval_minutes"])
            except (TypeError, ValueError):
                raise ValueError("抓取间隔必须是整数分钟")
            cleaned["interval_minutes"] = max(5, min(10080, interval))
        if "enabled" in patch and patch["enabled"] is not None:
            cleaned["enabled"] = bool(patch["enabled"])
            if cleaned["enabled"] and not self._parse_iso(item.get("next_run_at")):
                cleaned["next_run_at"] = now_iso()
        return self.subscriptions.update(subscription_id, cleaned) or item

    def delete_subscription(self, subscription_id: str) -> Dict[str, Any]:
        if self.subscriptions is None or not self.subscriptions.remove(subscription_id):
            raise KeyError(subscription_id)
        for task_id, task in list(self.store.tasks.items()):
            if task.get("subscription_id") == subscription_id and task.get("status") in ("queued", "running"):
                running = self._active.get(task_id)
                if running is not None:
                    running.cancel()
        return {"deleted": True}

    def run_subscription_now(self, subscription_id: str) -> Dict[str, Any]:
        if self.subscriptions is None:
            raise KeyError(subscription_id)
        item = self.subscriptions.get(subscription_id)
        if item is None:
            raise KeyError(subscription_id)
        return self._enqueue_subscription(item)

    def _enqueue_subscription(self, item: Dict[str, Any]) -> Dict[str, Any]:
        if self.subscriptions is None:
            raise RuntimeError("订阅存储未初始化")
        active = [
            task for task in self.store.all()
            if task.get("subscription_id") == item["id"] and task.get("status") in ("queued", "running")
        ]
        if active:
            interval = max(5, int(item.get("interval_minutes", 60) or 60))
            next_run = datetime.now(timezone.utc) + timedelta(minutes=interval)
            self.subscriptions.update(
                item["id"],
                {"next_run_at": next_run.isoformat().replace("+00:00", "Z")},
            )
            return active[0]
        profile_url = str(item.get("profile_url") or item.get("url") or "").strip()
        if not profile_url:
            raise RuntimeError("订阅缺少博主主页链接")
        interval = max(5, int(item.get("interval_minutes", 60) or 60))
        next_run = datetime.now(timezone.utc) + timedelta(minutes=interval)
        task = self.submit(
            {
                "urls": [profile_url],
                "modes": ["post"],
                "number": 0,
                "name": f"订阅·{item.get('nickname') or item.get('sec_uid')}",
                "_folder": str(self._subscription_folder(item)),
                "_subscription_id": item["id"],
                "_stable_author_folder": True,
                "author": {"nickname": item.get("nickname", ""), "sec_uid": item.get("sec_uid", "")},
            }
        )
        self.subscriptions.update(
            item["id"],
            {
                "last_task_id": task["id"],
                "next_run_at": next_run.isoformat().replace("+00:00", "Z"),
                "last_error": None,
            },
        )
        return task

    # ---------- 口令解析 ----------
    def _cookie_payload(self) -> List[Dict[str, str]]:
        from .browser_items import sanitize_cookie_payload  # noqa: WPS433

        import json as _json

        try:
            raw = _json.loads(Path(self.settings.cookie_file()).read_text())
        except Exception:  # noqa: BLE001
            return []
        if isinstance(raw, dict) and "cookies" in raw:
            raw = raw["cookies"]
        payload: List[Dict[str, str]] = []
        if isinstance(raw, dict):
            for key, value in raw.items():
                payload.append({"name": str(key), "value": str(value or ""), "domain": ".douyin.com", "path": "/"})
        elif isinstance(raw, list):
            for item in raw:
                if isinstance(item, dict) and item.get("name"):
                    payload.append({"name": str(item["name"]), "value": str(item.get("value") or ""), "domain": ".douyin.com", "path": "/"})
        return sanitize_cookie_payload(payload)

    async def resolve_share_text(self, text: str) -> tuple[str, List[str]]:
        """把分享口令解析为真实链接后拼回文本。返回 (新文本, 解析说明)。

        有链接时直接返回原样；无链接但识别到口令时用浏览器按【标题】匹配
        解析（官方仅在 App 内解析 token，网页端无解析入口）。全部失败时抛
        ValueError（给用户可操作的提示）。"""
        text = str(text or "")
        if extract_urls(text):
            return text, []
        entries = extract_share_tokens(text)
        if not entries:
            return text, []
        from .browser_items import resolve_share_token_via_browser  # noqa: WPS433

        cookie_payload = self._cookie_payload()
        resolved: List[str] = []
        notes: List[str] = []
        for entry in entries:
            info = await resolve_share_token_via_browser(
                token=entry["token"],
                title=entry.get("title") or "",
                cookie_payload=cookie_payload,
                headless=True,
            )
            urls = info.get("urls") or []
            for url in urls:
                if url not in resolved:
                    resolved.append(url)
            if urls:
                notes.append(
                    f"口令解析成功（{info.get('method') or '标题匹配'}）："
                    f"{info.get('label') or entry.get('title') or ''} → {urls[0]}"
                )
            else:
                notes.append(
                    f"口令解析失败：{entry.get('title') or entry['token']}"
                )
        if not resolved:
            raise ValueError(
                "无法解析该分享口令（抖音只在 App 内解析部分口令）。"
                "请在 App 里点「分享 → 复制链接」，把带链接的文字粘贴进来"
            )
        return (text + "\n" + "\n".join(resolved)), notes

    # ---------- 提交 ----------
    def _new_task_id(self) -> str:
        """生成不会覆盖历史记录的任务 ID。"""
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        for _ in range(32):
            task_id = f"T{stamp}-{uuid.uuid4().hex[:12]}"
            if self.store.get(task_id) is None:
                return task_id
        raise RuntimeError("无法生成唯一任务 ID，请稍后重试")

    def submit(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        self._check_disk()
        # 在规范化 URL、模式和数量之前保留调用方原始请求，供失败任务重试。
        original_payload = copy.deepcopy(payload)
        urls = payload.get("urls") or []
        if not isinstance(urls, list):
            urls = [str(urls)]
        text = str(payload.get("text") or "")
        for item in extract_urls(text):
            if item not in urls:
                urls.append(item)
        urls = [str(u).strip() for u in urls if str(u).strip()]
        # 去重且保序
        urls = list(dict.fromkeys(urls))

        modes = payload.get("modes") or []
        modes = [str(m).strip().lower() for m in modes if str(m).strip()]
        modes = [m for m in modes if m in MODE_LABELS]
        modes = list(dict.fromkeys(modes))
        if not modes:
            raise ValueError("请至少选择一种下载范围（作品/点赞/收藏）")
        has_regular = any(m in REGULAR_MODES for m in modes)
        if has_regular and not urls:
            raise ValueError("请粘贴要下载的抖音主页链接、收藏夹链接或分享口令")
        if not has_regular and not any(m in COLLECT_MODES for m in modes):
            raise ValueError("请至少选择一种下载范围")

        try:
            number = int(payload.get("number", 0) or 0)
        except (TypeError, ValueError):
            raise ValueError("数量上限必须是整数（0 表示全部）")
        if number < 0:
            raise ValueError("数量上限不能为负数（0 表示全部）")

        if self._sem is None:
            raise RuntimeError("任务管理器尚未启动")

        name = sanitize_name(str(payload.get("name") or "").strip() or "主页批量下载")
        root = self.settings.download_root().resolve()
        # Internal folder hints are accepted only below the configured root.
        # Validate every supported spelling, including an unused legacy hint,
        # so a caller cannot smuggle an arbitrary path through submit().
        for folder_key in ("_folder", "internal_folder", "_internal_folder"):
            raw_hint = payload.get(folder_key)
            if not raw_hint:
                continue
            try:
                Path(str(raw_hint)).expanduser().resolve().relative_to(root)
            except (OSError, RuntimeError, ValueError):
                raise ValueError("任务文件夹必须位于下载根目录内")
        folder_hint = payload.get("_folder") or payload.get("internal_folder") or payload.get("_internal_folder")
        folder = Path(str(folder_hint)).expanduser() if folder_hint else None
        if folder is None:
            folder = self._create_folder(name)
        else:
            folder.mkdir(parents=True, exist_ok=True)

        task_id = self._new_task_id()
        task: Dict[str, Any] = {
            "id": task_id,
            "name": name,
            "urls": urls,
            "modes": modes,
            "number": number,
            "folder": str(folder),
            "status": "queued",
            "steps": [],
            "counts": {"total": 0, "success": 0, "failed": 0, "skipped": 0},
            "progress": {
                "step": "排队中",
                "detail": "",
                "item_total": 0,
                "item_done": 0,
                "success": 0,
                "failed": 0,
                "skipped": 0,
            },
            "author": {"nickname": "", "sec_uid": ""},
            "subscription_id": str(payload.get("_subscription_id") or ""),
            "stable_author_folder": bool(payload.get("_stable_author_folder")),
            "retry_of": str(payload.get("_retry_of") or "") or None,
            "payload": original_payload,
            # 保留显式别名，便于旧客户端/外部脚本按 original_payload 读取。
            "original_payload": copy.deepcopy(original_payload),
            "output_dirs": [],
            "error": None,
            "incomplete_reason": None,
            "created_at": now_iso(),
            "started_at": None,
            "finished_at": None,
            "log": [],
        }
        append_log(task, f"任务已创建，文件夹：{folder}")
        for note in payload.get("resolve_notes") or []:
            append_log(task, str(note))
        self.store.add(task)
        self._active[task_id] = asyncio.create_task(self._run_wrapper(task_id))
        return task

    def _create_folder(self, name: str) -> Path:
        root = self.settings.download_root()
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        base = root / f"{stamp}_{name}"
        folder = base
        suffix = 2
        while folder.exists():
            folder = root / f"{base.name}-{suffix}"
            suffix += 1
        folder.mkdir(parents=True, exist_ok=False)
        return folder

    # ---------- 控制 ----------
    def cancel(self, task_id: str) -> Dict[str, Any]:
        task = self.store.get(task_id)
        if task is None:
            raise KeyError("任务不存在")
        running = self._active.get(task_id)
        if task["status"] in ("queued", "running") and running is not None:
            running.cancel()
            append_log(task, "收到取消请求")
            self.store.touch()
        return task

    def retry(self, task_id: str, *, reuse_folder: bool = True) -> Dict[str, Any]:
        """基于历史原始 payload 新建一次失败任务。

        默认复用原任务目录，让引擎已有的作品 ID 去重和已完成文件继续生效；
        目录不在当前下载根目录内时自动改为新目录，避免借重试写入任意路径。
        """
        task = self.store.get(task_id)
        if task is None:
            raise KeyError("任务不存在")
        if task.get("status") in ("queued", "running"):
            raise RuntimeError("任务仍在运行，不能重新提交")
        source = task.get("payload") or task.get("original_payload")
        if not isinstance(source, dict):
            source = {
                "urls": list(task.get("urls") or []),
                "modes": list(task.get("modes") or []),
                "number": task.get("number", 0),
                "name": task.get("name") or "主页批量下载",
            }
        payload = copy.deepcopy(source)
        payload.pop("id", None)
        # A retry with a fresh directory must never inherit the source task's
        # private folder hint.  The same removal also protects the fallback
        # path when reuse_folder=True but the old folder is outside the root.
        payload.pop("_folder", None)
        payload["_retry_of"] = task_id
        if reuse_folder:
            folder = Path(str(task.get("folder") or "")).expanduser()
            root = self.settings.download_root().resolve()
            try:
                folder.resolve().relative_to(root)
            except (OSError, ValueError):
                pass
            else:
                payload["_folder"] = str(folder)
        return self.submit(payload)

    def resubmit(self, task_id: str, *, reuse_folder: bool = True) -> Dict[str, Any]:
        """retry 的兼容别名，供路由或外部调用方按 resubmit 命名。"""
        return self.retry(task_id, reuse_folder=reuse_folder)

    def delete(self, task_id: str, delete_files: bool = False) -> Dict[str, Any]:
        task = self.store.get(task_id)
        if task is None:
            raise KeyError("任务不存在")
        running = self._active.get(task_id)
        deferred = False
        files_deleted = False
        if running is not None and task["status"] in ("queued", "running"):
            running.cancel()
            if delete_files:
                # 取消是异步的；在 _run_wrapper 的 finally 完成后再清理，避免
                # 下载器仍持有文件句柄时递归删除输出目录。
                deferred = True

                def _cleanup_when_stopped(_future: asyncio.Future) -> None:
                    try:
                        self._delete_task_files(task)
                    except Exception:  # noqa: BLE001 - 删除失败不能污染事件循环
                        pass

                running.add_done_callback(_cleanup_when_stopped)
            append_log(task, "收到取消请求")
            self.store.touch()
        elif delete_files:
            files_deleted = self._delete_task_files(task)
        self.store.remove(task_id)
        return {
            "deleted": True,
            "files_deleted": files_deleted,
            "files_delete_deferred": deferred,
        }

    def _delete_task_files(self, task: Dict[str, Any]) -> bool:
        """只删除任务自己创建的目录；共享作者 output_dirs 默认保留。"""
        raw_folder = str(task.get("folder") or "").strip()
        if not raw_folder or task.get("stable_author_folder"):
            # 订阅任务的 folder 是作者共享目录，不能因删除一条任务而递归清空。
            return False
        folder = Path(raw_folder).expanduser()
        if not folder.is_dir():
            return False
        if self._folder_referenced_by_other_task(folder, str(task.get("id") or "")):
            # A retry can intentionally share an output directory.  Refuse
            # deletion whenever any other task path is equal, an ancestor, or
            # a descendant of this folder; this is safer than guessing which
            # task owns files below a shared path.
            return False
        self._safe_rmtree(folder)
        return True

    @staticmethod
    def _resolved_path(raw: Any) -> Optional[Path]:
        text = str(raw or "").strip()
        if not text:
            return None
        try:
            return Path(text).expanduser().resolve()
        except (OSError, RuntimeError, ValueError):
            return None

    def _folder_referenced_by_other_task(self, folder: Path, task_id: str) -> bool:
        """Return whether another task references an overlapping output path."""
        try:
            candidate = folder.expanduser().resolve()
        except (OSError, RuntimeError, ValueError):
            return True
        for other in self.store.all():
            if str(other.get("id") or "") == task_id:
                continue
            paths = [other.get("folder")]
            paths.extend(other.get("output_dirs") or [])
            for raw in paths:
                other_path = self._resolved_path(raw)
                if other_path is None:
                    continue
                if (
                    other_path == candidate
                    or candidate in other_path.parents
                    or other_path in candidate.parents
                ):
                    return True
        return False

    def _safe_rmtree(self, folder: Path) -> None:
        """只允许删除下载根目录内的任务文件夹。"""
        import shutil

        resolved = folder.resolve()
        root = self.settings.download_root().resolve()
        try:
            resolved.relative_to(root)
        except ValueError:
            raise RuntimeError("任务文件夹不在下载根目录内，已拒绝删除")
        if resolved == root:
            raise RuntimeError("拒绝删除下载根目录本身")
        shutil.rmtree(resolved, ignore_errors=True)

    # ---------- 执行 ----------
    async def _run_wrapper(self, task_id: str) -> None:
        task = self.store.get(task_id)
        if task is None:
            return
        assert self._sem is not None
        try:
            async with self._sem:
                if task.get("status") == "cancelled":
                    return
                await self._execute(task)
        except asyncio.CancelledError:
            task["status"] = "cancelled"
            task["finished_at"] = now_iso()
            task["error"] = "任务已取消"
            append_log(task, "任务已取消")
            self.store.touch()
        except Exception as exc:  # noqa: BLE001 - 兜底保护服务进程
            task["status"] = "failed"
            task["error"] = f"{type(exc).__name__}: {exc}"
            task["finished_at"] = now_iso()
            append_log(task, f"任务异常终止：{task['error']}")
            self.store.touch()
        finally:
            self._sync_subscription_result(task)
            self._active.pop(task_id, None)
            if task.get("status") in ("failed", "partial", "interrupted"):
                self.alerts.emit("task_failure", "有任务失败或部分完成，请打开下载任务页查看详情。")

    def _sync_subscription_result(self, task: Dict[str, Any]) -> None:
        """把订阅任务的实际完成状态回写到订阅卡片。"""
        subscription_id = str(task.get("subscription_id") or "").strip()
        if not subscription_id or self.subscriptions is None:
            return
        item = self.subscriptions.get(subscription_id)
        if item is None:
            return
        status = str(task.get("status") or "")
        error = str(task.get("error") or "").strip() or None
        streak = int(item.get("failure_streak", 0) or 0)
        failed = status in ("failed", "partial", "cancelled", "interrupted")
        streak = streak + 1 if failed else 0
        patch: Dict[str, Any] = {
            "last_run_at": now_iso(),
            "last_error": error,
            "last_status": status,
            "last_counts": copy.deepcopy(task.get("counts") or {}),
            "failure_streak": streak,
            "alert": f"连续失败 {streak} 次" if streak >= 3 else None,
        }
        if status in ("failed", "partial", "cancelled", "interrupted"):
            interval = max(5, int(item.get("interval_minutes", 60) or 60))
            retry_at = datetime.now(timezone.utc) + timedelta(minutes=min(interval, 30))
            patch["next_run_at"] = retry_at.isoformat().replace("+00:00", "Z")
        self.subscriptions.update(subscription_id, patch)

    def subscription_history(self, subscription_id: str, limit: int = 20) -> List[Dict[str, Any]]:
        rows = [
            task for task in self.store.all()
            if str(task.get("subscription_id") or "") == subscription_id
        ]
        rows.sort(key=lambda task: str(task.get("created_at") or ""), reverse=True)
        rows = rows[: max(1, min(100, int(limit or 20)))]
        return [
            {
                "id": task.get("id"), "status": task.get("status"),
                "created_at": task.get("created_at"), "finished_at": task.get("finished_at"),
                "counts": task.get("counts") or {}, "error": task.get("error"),
                "checkpoint": task.get("checkpoint"),
            }
            for task in rows
        ]

    def _build_phases(self, task: Dict[str, Any]) -> List[Dict[str, Any]]:
        """拆阶段：
        - 作品/点赞/收藏均被 Argus 门禁 → 走浏览器采集；合集/音乐走引擎 API
        - 收藏：粘贴了谁的链接就下谁的公开收藏夹；完全不贴链接才下登录账号自己的收藏
        - 收藏夹链接（/collection/…）：单独一阶段，下载指定收藏夹"""
        phases: List[Dict[str, Any]] = []
        urls = list(task["urls"])
        folder_urls = [u for u in urls if is_collection_url(u)]
        single_urls = [u for u in urls if is_single_work_url(u)]
        user_urls = [u for u in urls if not is_collection_url(u) and not is_single_work_url(u)]

        engine_modes = [m for m in task["modes"] if m in ("mix", "music")]
        post_modes = [m for m in task["modes"] if m == "post"]
        like_modes = [m for m in task["modes"] if m == "like"]
        collect = [m for m in task["modes"] if m in COLLECT_MODES]
        if engine_modes and user_urls:
            label = "、".join(MODE_LABELS.get(m, m) for m in engine_modes)
            phases.append(
                {"label": label, "modes": engine_modes, "urls": user_urls, "via_browser": False}
            )
        if post_modes and user_urls:
            phases.append(
                {"label": "作品", "modes": post_modes, "urls": user_urls, "via_browser": True}
            )
        if like_modes and user_urls:
            phases.append(
                {"label": "点赞", "modes": like_modes, "urls": user_urls, "via_browser": True}
            )
        if collect:
            if user_urls:
                collect_urls = user_urls
            elif not folder_urls:
                # 完全没贴链接：按引擎限制下载登录账号自己的收藏
                collect_urls = [SELF_URL]
            else:
                # 只贴了收藏夹链接：不再自作主张下载登录账号自己的收藏
                collect_urls = []
            if collect_urls:
                label = "、".join(MODE_LABELS.get(m, m) for m in collect)
                phases.append(
                    {"label": label, "modes": collect, "urls": collect_urls, "via_browser": True}
                )
        if folder_urls:
            phases.append(
                {"label": "收藏夹", "modes": ["collectmix"], "urls": folder_urls, "via_browser": True}
            )
        if single_urls:
            # 单作品链接（口令解析/分享得到的视频链接）：单独一阶段下载
            phases.append(
                {"label": "单作品", "modes": ["post"], "urls": single_urls, "via_browser": True}
            )
        return phases

    async def _execute(self, task: Dict[str, Any]) -> None:
        import yaml

        self._check_disk()
        folder = Path(task["folder"])
        folder.mkdir(parents=True, exist_ok=True)
        task["status"] = "running"
        task["started_at"] = now_iso()
        task["progress"] = {
            "step": "准备中",
            "detail": "",
            "item_total": 0,
            "item_done": 0,
            "success": 0,
            "failed": 0,
            "skipped": 0,
        }
        append_log(task, "任务开始执行")
        self.store.touch()

        settings = self.settings.get_all()
        phases = self._build_phases(task)
        all_errors: List[str] = []
        incomplete: List[str] = []
        counts = {"total": 0, "success": 0, "failed": 0, "skipped": 0}

        for index, phase in enumerate(phases, start=1):
            self._check_disk()
            if task.get("status") == "cancelled":
                break
            step: Dict[str, Any] = {
                "name": phase["label"],
                "modes": phase["modes"],
                "status": "running",
                "counts": {"total": 0, "success": 0, "failed": 0, "skipped": 0},
                "error": None,
            }
            task["steps"].append(step)
            task["checkpoint"] = {
                "phase": index,
                "label": phase["label"],
                "status": "running",
                "updated_at": now_iso(),
            }
            append_log(task, f"阶段 {index}（{phase['label']}）开始")
            self.store.touch()

            phase_settings = (
                dict(settings, subfolders_by_author=False, organize_by_author=False)
                if task.get("stable_author_folder")
                else dict(settings, author_output_root=str(self.settings.download_root()))
            )
            config = engine.build_config(
                phase_settings,
                folder=folder,
                urls=phase["urls"],
                modes=phase["modes"],
                number=int(task.get("number") or 0),
            )
            self._dump_run_config(folder, f"run-{index}-{'+'.join(phase['modes'])}.yml", config.config)

            reporter = TaskProgressReporter(task, self.store, f"阶段{index}·{phase['label']}")
            try:
                result = await engine.run_phase(
                    urls=phase["urls"],
                    modes=phase["modes"],
                    number=int(task.get("number") or 0),
                    settings=phase_settings,
                    folder=folder,
                    cookie_file=self.settings.cookie_file(),
                    reporter=reporter,
                    task_id=task["id"],
                    via_browser=bool(phase.get("via_browser")),
                )
                step["counts"] = result["counts"]
                errors = result.get("errors") or []
                if errors:
                    step["error"] = "；".join(errors[:5])
                    all_errors.extend(errors)
                if result.get("incomplete_reason"):
                    incomplete.append(str(result["incomplete_reason"]))
                for key in counts:
                    counts[key] += int(result["counts"].get(key, 0))
                failed = int(result["counts"].get("failed", 0)) + len(errors)
                if failed and int(result["counts"].get("success", 0)):
                    step["status"] = "partial"
                elif failed:
                    step["status"] = "failed"
                else:
                    step["status"] = "success"
                append_log(task, f"阶段 {index}（{phase['label']}）结束：{step['counts']}")
            except asyncio.CancelledError:
                step["status"] = "cancelled"
                raise
            except Exception as exc:  # noqa: BLE001
                step["status"] = "failed"
                step["error"] = f"{type(exc).__name__}: {exc}"
                all_errors.append(step["error"])
                append_log(task, f"阶段 {index}（{phase['label']}）失败：{step['error']}")
            finally:
                task["checkpoint"] = {
                    "phase": index,
                    "label": phase["label"],
                    "status": step.get("status") or "unknown",
                    "updated_at": now_iso(),
                }
                task["counts"] = counts
                # 阶段计数已汇入 task.counts，重置实时计数避免前端重复累加
                progress = task.get("progress") or {}
                for key in ("item_done", "success", "failed", "skipped", "item_total"):
                    progress[key] = 0
                self.store.touch()

        if task.get("status") == "cancelled":
            return

        task["counts"] = counts
        task["incomplete_reason"] = "；".join(dict.fromkeys(incomplete)) or None
        if all_errors:
            task["error"] = "；".join(all_errors[:8])
        task["finished_at"] = now_iso()
        task["status"] = self._final_status(task)
        task["checkpoint"] = {
            "phase": len(phases),
            "status": task["status"],
            "updated_at": now_iso(),
        }
        append_log(
            task,
            "任务结束：{0} 成功 / {1} 失败 / {2} 跳过（共 {3}）".format(
                counts["success"], counts["failed"], counts["skipped"], counts["total"]
            ),
        )
        self.store.touch()

    @staticmethod
    def _final_status(task: Dict[str, Any]) -> str:
        counts = task.get("counts") or {}
        failed = int(counts.get("failed", 0) or 0)
        success = int(counts.get("success", 0) or 0)
        step_failed = any(s.get("status") in ("failed",) for s in task.get("steps") or [])
        if task.get("error"):
            return "partial" if success else "failed"
        if failed and success:
            return "partial"
        if failed or step_failed:
            return "failed"
        return "success"

    @staticmethod
    def _dump_run_config(folder: Path, filename: str, config: Dict[str, Any]) -> None:
        try:
            import yaml

            path = folder / filename
            with open(path, "w", encoding="utf-8") as f:
                yaml.safe_dump(config, f, allow_unicode=True, sort_keys=False)
        except Exception:  # noqa: BLE001 - 审计文件写失败不影响下载
            pass

    # ---------- 查询 ----------
    def _check_disk(self) -> None:
        import shutil
        minimum = float(self.settings.get("min_free_gb", 1.0)) * 1024 ** 3
        if minimum <= 0:
            return
        try:
            free = shutil.disk_usage(self.settings.download_root()).free
        except OSError:
            raise RuntimeError("无法读取下载卷空间，已阻止新任务")
        if free < minimum:
            self.alerts.emit("low_disk", "下载卷可用空间低于配置阈值，已阻止新任务或阶段。请检查 NAS 存储。")
            raise RuntimeError("下载卷可用空间低于保护阈值，请清理空间或调整最低可用空间设置")

    def summary(self) -> Dict[str, int]:
        tasks = self.store.all()
        running = sum(1 for t in tasks if t.get("status") == "running")
        queued = sum(1 for t in tasks if t.get("status") == "queued")
        return {"total": len(tasks), "running": running, "queued": queued,
                "history": len(tasks) - running - queued}

    def diagnostics(self) -> Dict[str, Any]:
        """Expose actionable local diagnostics without secrets or task payloads."""
        import shutil

        root = self.settings.download_root().resolve()
        usage = shutil.disk_usage(root)
        return {
            "engine": engine.engine_info(),
            "tasks": self.summary(),
            "active_task_ids": sorted(self._active),
            "disk": {"path": str(root), "total": usage.total, "used": usage.used, "free": usage.free},
            "concurrency": int(self.settings.get("concurrent_tasks", 1) or 1),
            "subscription": self.subscription_summary(),
            "disk_guard": {"min_free_gb": self.settings.get("min_free_gb", 1.0),
                           "blocked": usage.free < float(self.settings.get("min_free_gb", 1.0)) * 1024 ** 3},
            "notifications": {"configured": bool(self.alerts.configured()), "last_error": self.alerts.last_error},
        }
