import json
import os
import shutil
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

OWNER_FILE = ".tanjiro-owner.json"
PROTECTED_NAMES = {"cache", "evidence", "shared"}


def _temp_root() -> Path:
    return Path(tempfile.gettempdir()).resolve()


def _is_within_temp_root(path: Path) -> bool:
    resolved = path.resolve()
    root = _temp_root()
    try:
        resolved.relative_to(root)
    except ValueError:
        return False
    if resolved.name.startswith("tanjiro-"):
        return True
    # Allow owned workspaces with a custom prefix if an owner file exists.
    return (resolved / OWNER_FILE).exists()


def _pid_alive(pid) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _write_owner(path: Path) -> dict:
    meta = {
        "id": uuid.uuid4().hex,
        "prefix": path.name.split("-", 1)[0] + "-" if "-" in path.name else "tanjiro-",
        "pid": os.getpid(),
        "created_at": time.time(),
        "path": str(path.resolve()),
    }
    (path / OWNER_FILE).write_text(json.dumps(meta), encoding="utf-8")
    return meta


def _read_owner(path: Path):
    owner_path = path / OWNER_FILE
    if not owner_path.exists():
        return None
    try:
        return json.loads(owner_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _remove_protected_aware(path: Path) -> None:
    """Remove owned workspace contents, preserving protected subdirs."""
    if not _is_within_temp_root(path):
        raise ValueError(f"refusing to delete path outside owned boundary: {path}")
    if _read_owner(path) is None:
        raise ValueError(f"refusing to delete unowned workspace: {path}")
    protected_present = False
    for child in list(path.iterdir()):
        if child.is_dir() and child.name in PROTECTED_NAMES:
            protected_present = True
            continue
        if child.name == OWNER_FILE:
            continue
        if child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink(missing_ok=True)
    if not protected_present:
        shutil.rmtree(path)


@contextmanager
def workspace(prefix="tanjiro-"):
    if not prefix.endswith("-"):
        prefix = prefix + "-"
    d = Path(tempfile.mkdtemp(prefix=prefix))
    try:
        _write_owner(d)
        yield d
    except BaseException as exc:
        try:
            if d.exists():
                _remove_protected_aware(d)
        except Exception as cleanup_exc:
            exc.add_note(f"workspace cleanup failed: {cleanup_exc}")
            exc.__cause__ = cleanup_exc
        raise
    else:
        if d.exists():
            _remove_protected_aware(d)


def cleanup_workspace(path) -> bool:
    """Explicitly clean an owned workspace. Returns True if removed."""
    p = Path(path)
    if not p.exists():
        return False
    _remove_protected_aware(p)
    return True


def recover_stale_workspaces(max_age_seconds=3600) -> list:
    """Remove owned workspaces older than max_age_seconds. Returns removed paths."""
    removed = []
    root = _temp_root()
    now = time.time()
    for child in root.iterdir():
        if not child.is_dir():
            continue
        meta = _read_owner(child)
        if meta is None:
            continue
        if now - meta.get("created_at", now) < max_age_seconds:
            continue
        if _pid_alive(meta.get("pid")):
            continue
        try:
            _remove_protected_aware(child)
            removed.append(str(child))
        except (OSError, ValueError):
            raise
    return removed