"""FastAPI 入口：Web 控制台 API + 静态前端。"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field, StrictInt
from starlette.staticfiles import StaticFiles

from . import engine
from . import cookie_vault
from .auth import configured_api_token, token_is_valid
from .manager import TaskManager, extract_urls
from .settings import SettingsStore
from .task_store import TaskStore
from .subscription_store import SubscriptionStore
from .capabilities import probe as probe_capabilities

PROJECT_ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = PROJECT_ROOT / "web"
DATA_DIR = Path(os.getenv("WEBUI_DATA") or (PROJECT_ROOT / "data"))

settings_store = SettingsStore(DATA_DIR)
cookie_warning = cookie_vault.recover(settings_store.cookie_file())
task_store = TaskStore(DATA_DIR)
subscription_store = SubscriptionStore(DATA_DIR)
manager = TaskManager(task_store, settings_store, subscription_store)

APP_VERSION = "1.12.0"
MAX_FILE_LIST_FILES = 5000
MAX_FILE_LIST_ENTRIES = 20000
_REQUIRED_COOKIE_KEYS = ("ttwid", "odin_tt", "passport_csrf_token")
_MEDIA_EXT = {
    ".mp4", ".mov", ".mkv", ".webm", ".m4v", ".flv", ".ts",
    ".mp3", ".m4a", ".wav", ".aac", ".ogg",
    ".jpg", ".jpeg", ".png", ".webp", ".gif",
}


@asynccontextmanager
async def lifespan(app: FastAPI):
    await manager.start()
    yield
    await manager.shutdown()


app = FastAPI(
    title="抖音下载台",
    version=APP_VERSION,
    description="douyin-downloader 的 Web 控制台：主页作品 / 点赞 / 收藏批量下载。",
    lifespan=lifespan,
)


@app.middleware("http")
async def authenticate_api(request: Request, call_next):
    if request.url.path == "/api" or request.url.path.startswith("/api/"):
        expected = configured_api_token()
        if expected and request.url.path != "/api/health":
            authorization = request.headers.get("authorization", "")
            scheme, _, candidate = authorization.partition(" ")
            if scheme.lower() != "bearer" or not token_is_valid(candidate.strip(), expected):
                return JSONResponse(
                    {"detail": "需要有效的 Bearer token"},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
    return await call_next(request)


# ---------------- Cookie ----------------
def _cookie_status() -> Dict[str, Any]:
    try:
        engine.bootstrap()
        from auth import CookieManager  # type: ignore

        cm = CookieManager(cookie_file=str(settings_store.cookie_file()))
        cookies = cm.get_cookies() or {}
        missing = [k for k in _REQUIRED_COOKIE_KEYS if not cookies.get(k)]
        return {
            "set": bool(cookies),
            "valid": bool(cookies) and not missing,
            "missing": missing,
            "count": len(cookies),
        }
    except Exception as exc:  # noqa: BLE001
        return {"set": False, "valid": False, "missing": [], "count": 0, "error": str(exc)}


class CookiePayload(BaseModel):
    cookie: str = Field(default="", max_length=65536, description="浏览器复制的 Cookie 字符串")


@app.get("/api/health")
async def health(request: Request) -> Dict[str, Any]:
    expected = configured_api_token()
    authorization = request.headers.get("authorization", "")
    scheme, _, candidate = authorization.partition(" ")
    authenticated = bool(
        expected and scheme.lower() == "bearer" and token_is_valid(candidate.strip(), expected)
    )
    if expected and not authenticated:
        return {
            "status": "ok",
            "app": "douyin-webui",
            "version": APP_VERSION,
            "insecure": False,
        }
    result = {
        "status": "ok",
        "app": "douyin-webui",
        "version": APP_VERSION,
        "engine": engine.engine_info(),
        "cookie": _cookie_status(),
        "tasks": manager.summary(),
        "subscriptions": manager.subscription_summary(),
        "download_root": str(settings_store.download_root()),
        "insecure": not bool(expected),
    }
    warnings = [
        warning
        for warning in (task_store.load_warning, subscription_store.load_warning, cookie_warning)
        if warning
    ]
    if warnings:
        result["data_warnings"] = warnings
    return result


@app.get("/api/cookie")
async def get_cookie() -> Dict[str, Any]:
    return _cookie_status()


@app.put("/api/cookie")
async def put_cookie(payload: CookiePayload) -> Dict[str, Any]:
    global cookie_warning
    text = (payload.cookie or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Cookie 内容为空")
    try:
        engine.bootstrap()
        from utils.cookie_utils import parse_cookie_header  # type: ignore

        cookies = parse_cookie_header(text)
        if not cookies:
            raise HTTPException(status_code=400, detail="未能解析出 Cookie，请复制完整的 Cookie 字符串")
        cookie_vault.save(settings_store.cookie_file(), cookies)
        cookie_warning = ""
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"保存 Cookie 失败：{exc}")
    return _cookie_status()


@app.delete("/api/cookie")
async def delete_cookie() -> Dict[str, Any]:
    global cookie_warning
    try:
        cookie_vault.clear(settings_store.cookie_file())
        cookie_warning = ""
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"清除 Cookie 失败：{exc}")
    return _cookie_status()


# ---------------- 设置 ----------------
@app.get("/api/settings")
async def get_settings() -> Dict[str, Any]:
    data = settings_store.get_all()
    data["resolved_download_root"] = str(settings_store.download_root())
    return data


@app.put("/api/settings")
async def put_settings(patch: Dict[str, Any]) -> Dict[str, Any]:
    try:
        data = settings_store.update(patch)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    data["resolved_download_root"] = str(settings_store.download_root())
    return data


# ---------------- 任务 ----------------
class TaskCreate(BaseModel):
    text: str = Field(default="", max_length=20000)
    urls: List[str] = Field(default_factory=list, max_length=100)
    modes: List[str] = Field(default_factory=list, max_length=16)
    number: StrictInt = Field(default=0, ge=0, le=10000)
    name: str = Field(default="", max_length=200)


class SubscriptionCreate(BaseModel):
    url: str = Field(..., max_length=4096, description="抖音博主主页链接，或包含作者的作品链接")
    interval_minutes: int = Field(default=60, ge=5, le=10080)
    enabled: bool = True


class SubscriptionPatch(BaseModel):
    interval_minutes: Optional[int] = Field(default=None, ge=5, le=10080)
    enabled: Optional[bool] = None


class TaskRetryPayload(BaseModel):
    reuse_folder: bool = True


class TaskBatchPayload(BaseModel):
    ids: List[str] = Field(default_factory=list, max_length=100)
    action: str = Field(..., pattern="^(cancel|retry|delete)$")
    reuse_folder: bool = True


@app.post("/api/tasks")
async def create_task(payload: TaskCreate) -> Dict[str, Any]:
    data = payload.model_dump()
    if any(len(url) > 4096 for url in data["urls"]):
        raise HTTPException(status_code=422, detail="单个 URL 长度不能超过 4096")
    if len(set(data["urls"]) | set(extract_urls(data["text"]))) > 100:
        raise HTTPException(status_code=422, detail="任务最多包含 100 个 URL")
    try:
        # 分享口令（无链接）→ 解析为真实链接后再提交
        text, notes = await manager.resolve_share_text(data.get("text") or "")
        data["text"] = text
        data["resolve_notes"] = notes
        task = manager.submit(data)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    return task


@app.get("/api/tasks")
async def list_tasks(
    page: int = Query(default=1, ge=1, le=100000),
    page_size: int = Query(default=50, ge=1, le=200),
    status: Optional[str] = Query(default=None),
    q: str = Query(default="", max_length=200),
) -> Dict[str, Any]:
    try:
        result = task_store.page(page=page, page_size=page_size, status=status, query=q)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    result["summary"] = manager.summary()
    return result


@app.post("/api/tasks/batch")
async def batch_tasks(payload: TaskBatchPayload) -> Dict[str, Any]:
    results: List[Dict[str, Any]] = []
    errors: List[Dict[str, str]] = []
    for task_id in dict.fromkeys(payload.ids):
        try:
            if payload.action == "cancel":
                result = manager.cancel(task_id)
            elif payload.action == "retry":
                result = manager.retry(task_id, reuse_folder=payload.reuse_folder)
            else:
                result = manager.delete(task_id, delete_files=False)
            results.append(result)
        except (KeyError, ValueError, RuntimeError) as exc:
            errors.append({"id": task_id, "error": str(exc)})
    return {"action": payload.action, "results": results, "errors": errors}


@app.get("/api/diagnostics")
async def diagnostics() -> Dict[str, Any]:
    result = manager.diagnostics()
    result["authentication"] = {"enabled": bool(configured_api_token())}
    warnings = [w for w in (task_store.load_warning, subscription_store.load_warning, cookie_warning) if w]
    if warnings:
        result["data_warnings"] = warnings
    return result


@app.get("/api/capabilities")
async def capabilities() -> Dict[str, Any]:
    return probe_capabilities()


@app.get("/api/subscriptions")
async def list_subscriptions() -> Dict[str, Any]:
    return {"subscriptions": subscription_store.all(), "summary": manager.subscription_summary()}


@app.post("/api/subscriptions")
async def create_subscription(payload: SubscriptionCreate) -> Dict[str, Any]:
    try:
        return await manager.create_subscription(payload.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.patch("/api/subscriptions/{subscription_id}")
async def patch_subscription(subscription_id: str, payload: SubscriptionPatch) -> Dict[str, Any]:
    try:
        return manager.update_subscription(subscription_id, payload.model_dump(exclude_unset=True))
    except KeyError:
        raise HTTPException(status_code=404, detail="订阅不存在")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.delete("/api/subscriptions/{subscription_id}")
async def delete_subscription(subscription_id: str) -> Dict[str, Any]:
    try:
        return manager.delete_subscription(subscription_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="订阅不存在")


@app.post("/api/subscriptions/{subscription_id}/run")
async def run_subscription(subscription_id: str) -> Dict[str, Any]:
    try:
        return manager.run_subscription_now(subscription_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="订阅不存在")


@app.get("/api/subscriptions/{subscription_id}/tasks")
async def subscription_tasks(subscription_id: str, limit: int = Query(default=20, ge=1, le=100)) -> Dict[str, Any]:
    if subscription_store.get(subscription_id) is None:
        raise HTTPException(status_code=404, detail="订阅不存在")
    return {"tasks": manager.subscription_history(subscription_id, limit)}


@app.get("/api/tasks/{task_id}")
async def get_task(task_id: str) -> Dict[str, Any]:
    task = task_store.get(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return task


@app.post("/api/tasks/{task_id}/cancel")
async def cancel_task(task_id: str) -> Dict[str, Any]:
    try:
        return manager.cancel(task_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="任务不存在")


@app.post("/api/tasks/{task_id}/retry")
async def retry_task(task_id: str, payload: TaskRetryPayload = TaskRetryPayload()) -> Dict[str, Any]:
    try:
        return manager.retry(task_id, reuse_folder=payload.reuse_folder)
    except KeyError:
        raise HTTPException(status_code=404, detail="任务不存在")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.delete("/api/tasks/{task_id}")
async def delete_task(
    task_id: str,
    delete_files: bool = Query(default=False, description="同时删除任务文件夹中的文件"),
) -> Dict[str, Any]:
    try:
        return manager.delete(task_id, delete_files=delete_files)
    except KeyError:
        raise HTTPException(status_code=404, detail="任务不存在")
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# ---------------- 文件 ----------------
def _task_folder(task: Dict[str, Any]) -> Path:
    folder = Path(task.get("folder") or "")
    if not folder.is_dir():
        raise HTTPException(status_code=404, detail="任务文件夹不存在")
    return folder.resolve()


def _task_file_roots(task: Dict[str, Any]) -> tuple[Path, List[Path]]:
    """Return the download root and directories owned by a task.

    Ordinary downloads keep run metadata in a timestamped task directory while
    media is written to ``output_dirs/<author>``. Both locations must remain
    visible to the task file browser, but every path is constrained to the
    configured download root.
    """
    download_root = settings_store.download_root().resolve()
    candidates = [task.get("folder") or ""]
    candidates.extend(task.get("output_dirs") or [])
    roots: List[Path] = []
    for raw in candidates:
        folder = Path(str(raw)).expanduser()
        if not folder.is_dir():
            continue
        resolved = folder.resolve()
        try:
            resolved.relative_to(download_root)
        except ValueError:
            continue
        if resolved not in roots:
            roots.append(resolved)
    if not roots:
        raise HTTPException(status_code=404, detail="任务文件夹不存在")
    return download_root, roots


def _safe_join(folder: Path, rel: str) -> Path:
    candidate = (folder / rel).resolve()
    try:
        candidate.relative_to(folder)
    except ValueError:
        raise HTTPException(status_code=403, detail="非法路径")
    return candidate


@app.get("/api/tasks/{task_id}/files")
async def list_files(task_id: str) -> Dict[str, Any]:
    task = task_store.get(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    download_root, roots = _task_file_roots(task)
    entries: List[Dict[str, Any]] = []
    seen: set[Path] = set()
    scanned = 0
    truncated = False
    truncated_reason: Optional[str] = None
    for root in roots:
        for current_root, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
            dirnames.sort()
            filenames.sort()
            safe_dirnames = []
            for dirname in dirnames:
                scanned += 1
                if scanned >= MAX_FILE_LIST_ENTRIES:
                    truncated = True
                    truncated_reason = "scan_limit"
                    break
                directory = Path(current_root) / dirname
                if not directory.is_symlink():
                    safe_dirnames.append(dirname)
            dirnames[:] = safe_dirnames
            if truncated:
                break
            for filename in filenames:
                scanned += 1
                if scanned >= MAX_FILE_LIST_ENTRIES:
                    truncated = True
                    truncated_reason = "scan_limit"
                    break
                if len(entries) >= MAX_FILE_LIST_FILES:
                    truncated = True
                    truncated_reason = "file_limit"
                    break
                path = Path(current_root) / filename
                try:
                    if not path.is_file():
                        continue
                    resolved = path.resolve()
                    if resolved in seen or not any(
                        resolved == allowed or allowed in resolved.parents for allowed in roots
                    ):
                        continue
                    stat = path.stat()
                except OSError:
                    continue
                seen.add(resolved)
                suffix = path.suffix.lower()
                entries.append(
                    {
                        "path": path.relative_to(download_root).as_posix(),
                        "name": path.name,
                        "size": stat.st_size,
                        "mtime": int(stat.st_mtime),
                        "is_media": suffix in _MEDIA_EXT,
                        "is_video": suffix in {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".flv", ".ts"},
                    }
                )
            if truncated:
                break
        if truncated:
            break
    entries.sort(key=lambda e: e["path"])
    return {
        "folder": str(download_root),
        "files": entries,
        "truncated": truncated,
        "truncated_reason": truncated_reason,
        "scanned": scanned,
    }


@app.get("/api/tasks/{task_id}/file")
async def get_file(
    task_id: str,
    path: str = Query(..., description="相对任务文件夹的文件路径"),
    download: bool = Query(default=False),
):
    task = task_store.get(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    download_root, roots = _task_file_roots(task)
    target = _safe_join(download_root, path)
    if not any(target == root or root in target.parents for root in roots):
        raise HTTPException(status_code=403, detail="文件不属于该任务")
    if not target.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    import mimetypes

    media_type, _ = mimetypes.guess_type(target.name)
    headers: Dict[str, str] = {}
    if download:
        from urllib.parse import quote

        headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(target.name)}"
    return FileResponse(target, media_type=media_type or "application/octet-stream", headers=headers)


# ---------------- 静态前端 ----------------
app.mount("/", StaticFiles(directory=str(WEB_DIR), html=True), name="web")
