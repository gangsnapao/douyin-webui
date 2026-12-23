"""Private atomic Cookie snapshots; never include credentials in recovery messages."""
import json
import os
import uuid
from pathlib import Path


def atomic_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with open(tmp, "x", encoding="utf-8") as stream:
            os.chmod(tmp, 0o600)
            json.dump(value, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def _read(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or any(
        not isinstance(k, str) or not isinstance(v, str) for k, v in value.items()
    ):
        raise ValueError("invalid Cookie format")
    return value


def recover(path: Path) -> str:
    backup = path.with_name(path.name + ".bak")
    if not path.exists() and not backup.exists():
        return ""
    try:
        _read(path)
        os.chmod(path, 0o600)
        return ""
    except (OSError, ValueError):
        try:
            saved = _read(backup)
            if path.exists():
                corrupt = path.with_name(path.name + ".corrupt-" + uuid.uuid4().hex)
                os.replace(path, corrupt)
                os.chmod(corrupt, 0o600)
            atomic_json(path, saved)
            return "Cookie 文件损坏或缺失，已从私有备份恢复；请检查登录状态"
        except (OSError, ValueError):
            return "Cookie 文件不可用且没有有效备份，请重新设置 Cookie"


def save(path: Path, cookies: dict) -> None:
    if path.exists():
        try:
            previous = _read(path)
        except (OSError, ValueError):
            previous = None
        if previous is not None:
            atomic_json(path.with_name(path.name + ".bak"), previous)
    atomic_json(path, cookies)


def clear(path: Path) -> None:
    # Explicit logout also removes backups/corrupt copies, so startup cannot resurrect a login.
    for candidate in [path, path.with_name(path.name + ".bak"), *path.parent.glob(path.name + ".corrupt-*")]:
        if candidate.is_file():
            candidate.unlink()
