#!/usr/bin/env python3
"""项目控制台 (Project Console) 状态账本、跨进程文件锁、写锁与进程探测模块。"""

import contextlib
import ctypes
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    import msvcrt  # type: ignore
except ImportError:
    msvcrt = None  # type: ignore

try:
    import fcntl  # type: ignore
except ImportError:
    fcntl = None  # type: ignore


STATE_FILENAME = "state.json"
STATE_LOCK_FILENAME = ".state.lock"
CONSTRAINTS_FILENAME = "constraints.md"
DAEMON_PID_FILENAME = "daemon.pid"
DAEMON_LOG_FILENAME = "daemon.log"
PROFILE_FILENAME = "project-console-profile.json"
FALLBACK_PROFILE_FILENAME = "side-leader-profile.json"  # legacy alias
EVOLVE_STATE_FILENAME = "project-console-evolve-state.json"


class CompanyNotFoundError(ValueError):
    """显式指定的项目 ID 在账本中不存在时抛出。"""


_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: Dict[str, threading.Lock] = {}


def configure_utf8_stdio() -> None:
    """在 Windows 下强制以 UTF-8 输出，避免中文乱码。"""
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def now_epoch() -> float:
    return datetime.now(timezone.utc).timestamp()


def truncate_text(text: str, limit: int, compact: bool = False) -> str:
    if len(text) <= limit:
        return text
    if compact:
        return text[: max(0, limit - 3)] + "..."
    return text[:limit] + f"... [truncated {len(text) - limit} chars]"


def parse_tool_args(raw_args: Any) -> Dict[str, Any]:
    if isinstance(raw_args, dict):
        return raw_args
    if isinstance(raw_args, str):
        try:
            parsed = json.loads(raw_args)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    return {}


def parse_iso_datetime(ts: str) -> Optional[datetime]:
    raw = (ts or "").strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def get_app_data_dir() -> str:
    default_dir = os.path.expanduser("~/.gemini/antigravity")
    raw = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip() or default_dir
    return os.path.normpath(raw)


def get_brain_root() -> str:
    return os.path.join(get_app_data_dir(), "brain")


def get_state_dir(override: Optional[str] = None) -> str:
    if override and override.strip():
        return os.path.normpath(override.strip())
    for env_key in ("PROJECT_CONSOLE_STATE_DIR", "SOLO_COMPANY_STATE_DIR"):  # legacy alias: SOLO_COMPANY_STATE_DIR
        env_dir = os.environ.get(env_key, "").strip()
        if env_dir:
            return os.path.normpath(env_dir)
    return os.path.join(get_app_data_dir(), "project-console")


def get_state_path(state_dir: str) -> str:
    return os.path.join(state_dir, STATE_FILENAME)


def get_company_dir(state_dir: str, company_id: str) -> str:
    return os.path.join(state_dir, "companies", company_id)


def get_constraints_path(state_dir: str, company_id: str) -> str:
    return os.path.join(get_company_dir(state_dir, company_id), CONSTRAINTS_FILENAME)


def get_daemon_pid_path(state_dir: str, company_id: str) -> str:
    return os.path.join(get_company_dir(state_dir, company_id), DAEMON_PID_FILENAME)


def get_daemon_log_path(state_dir: str, company_id: str) -> str:
    return os.path.join(get_company_dir(state_dir, company_id), DAEMON_LOG_FILENAME)


def get_profile_path(app_data_dir: str) -> str:
    return os.path.join(os.path.normpath(app_data_dir), PROFILE_FILENAME)


def get_evolve_state_path(app_data_dir: str) -> str:
    return os.path.join(os.path.normpath(app_data_dir), EVOLVE_STATE_FILENAME)


def get_current_conversation_id() -> str:
    return os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()


def get_current_project_id() -> str:
    return os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()


def is_pid_alive(pid: int) -> bool:
    """跨平台进程存活检测。"""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        try:
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong(0)
                ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
                if not ok:
                    return False
                return exit_code.value == STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def get_process_command_line(pid: int) -> Optional[str]:
    """跨平台获取指定 PID 的命令行；无法查询时返回 None。"""
    if not isinstance(pid, int) or pid <= 0:
        return None
    if os.name == "nt":
        ps_cmd = (
            f"$p = Get-CimInstance Win32_Process -Filter 'ProcessId={pid}' -ErrorAction SilentlyContinue; "
            "if ($p -and $p.CommandLine) { [Console]::Write($p.CommandLine) }"
        )
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8,
            )
            if proc.returncode == 0:
                out = (proc.stdout or "").strip()
                return out if out else None
        except Exception:
            pass
        return None
    proc_cmdline = f"/proc/{pid}/cmdline"
    if os.path.isfile(proc_cmdline):
        try:
            with open(proc_cmdline, "rb") as fh:
                raw = fh.read()
            text = raw.replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
            return text if text else None
        except OSError:
            pass
    try:
        proc = subprocess.run(
            ["ps", "-p", str(pid), "-o", "args="],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=6,
        )
        if proc.returncode == 0:
            out = (proc.stdout or "").strip()
            return out if out else None
    except Exception:
        pass
    return None


def normalize_repo_path(path: str) -> str:
    cleaned = os.path.abspath(os.path.normpath((path or "").strip().strip('"')))
    return os.path.normcase(cleaned)


def stable_short_hash(text: str, length: int = 6) -> str:
    digest = hashlib.sha256((text or "").encode("utf-8")).hexdigest()
    return digest[: max(4, length)]


def slugify_id(raw: str, fallback: str = "project", hash_source: str = "") -> str:
    s = re.sub(r"[^a-zA-Z0-9_-]+", "-", (raw or "").strip()).strip("-").lower()
    if s:
        return s[:40]
    seed = normalize_repo_path(hash_source) if hash_source else (raw or "").strip()
    if seed:
        prefix = "proj" if fallback == "project" else fallback
        return f"{prefix}-{stable_short_hash(seed, 6)}"
    return fallback


# ==============================================================================
# 持久化账本（原子写入）、跨进程文件锁与写锁
# ==============================================================================


def empty_state() -> Dict[str, Any]:
    return {
        "schema_version": 1,
        "active_company_id": "",
        "companies": {},
    }


def _get_thread_lock(state_dir: str) -> threading.Lock:
    key = os.path.normcase(os.path.abspath(state_dir))
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[key] = lock
        return lock


@contextlib.contextmanager
def state_file_lock(
    state_dir: str,
    timeout: float = 15.0,
    stale_seconds: float = 60.0,
):
    """跨进程 + 跨线程账本文件锁（Windows: msvcrt.locking，POSIX: fcntl.flock，兜底 O_EXCL）。

    注意：使用非重入线程锁以避免与 Windows msvcrt 字节锁句柄重入冲突；
    加锁前仅在确实需要初始化空锁文件时安全补写占位字节。
    """
    os.makedirs(state_dir, exist_ok=True)
    lock_path = os.path.join(state_dir, STATE_LOCK_FILENAME)
    thread_lock = _get_thread_lock(state_dir)
    deadline = time.monotonic() + max(0.5, float(timeout))

    if not thread_lock.acquire(timeout=max(0.5, float(timeout))):
        raise TimeoutError(f"获取账本线程锁超时: {lock_path}")

    fh = None
    locked_os = False
    excl_fd: Optional[int] = None
    try:
        if msvcrt is not None or fcntl is not None:
            fh = open(lock_path, "a+b")
            fd = fh.fileno()
            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    if msvcrt is not None:
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    else:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked_os = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"获取账本文件锁超时: {lock_path}")
                    time.sleep(0.025)
            try:
                fh.seek(0, os.SEEK_END)
                if fh.tell() == 0:
                    fh.write(b"0")
                    fh.flush()
            except OSError:
                pass
        else:
            # 兜底独占锁文件（支持 stale 锁回收）
            while True:
                try:
                    excl_fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_RDWR)
                    os.write(excl_fd, f"{os.getpid()}:{now_iso()}".encode("utf-8"))
                    locked_os = True
                    break
                except FileExistsError:
                    try:
                        age = time.time() - os.path.getmtime(lock_path)
                        if age >= stale_seconds:
                            os.remove(lock_path)
                            continue
                    except OSError:
                        pass
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"获取账本独占锁超时: {lock_path}")
                    time.sleep(0.03)
        yield lock_path
    finally:
        if excl_fd is not None:
            try:
                os.close(excl_fd)
            except OSError:
                pass
            if locked_os:
                try:
                    os.remove(lock_path)
                except OSError:
                    pass
        elif fh is not None:
            if locked_os:
                try:
                    fd = fh.fileno()
                    os.lseek(fd, 0, os.SEEK_SET)
                    if msvcrt is not None:
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    elif fcntl is not None:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                fh.close()
            except OSError:
                pass
        thread_lock.release()


def _atomic_write_json(target_path: str, data: Any, prefix: str = ".json_") -> str:
    """跨平台原子写 JSON 文件（mkstemp + flush + fsync + os.replace）。"""
    target_dir = os.path.dirname(os.path.abspath(target_path))
    os.makedirs(target_dir, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    last_exc: Optional[Exception] = None
    for attempt in range(6):
        fd = -1
        tmp_path = ""
        try:
            fd, tmp_path = tempfile.mkstemp(dir=target_dir, prefix=prefix, suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fd = -1
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, target_path)
            return target_path
        except Exception as exc:
            last_exc = exc
            if fd != -1:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            if attempt < 5:
                time.sleep(0.03 * (attempt + 1))
    raise RuntimeError(f"原子写入 JSON 失败 ({target_path}): {last_exc}")


def load_state(state_dir: str) -> Dict[str, Any]:
    fp = get_state_path(state_dir)
    if not os.path.isfile(fp):
        return empty_state()
    for attempt in range(5):
        try:
            with open(fp, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                data.setdefault("schema_version", 1)
                data.setdefault("active_company_id", "")
                data.setdefault("companies", {})
                return data
            return empty_state()
        except Exception:
            if attempt < 4:
                time.sleep(0.04 * (attempt + 1))
    return empty_state()


def _save_state_unlocked(state_dir: str, state: Dict[str, Any]) -> str:
    os.makedirs(state_dir, exist_ok=True)
    target = get_state_path(state_dir)
    payload = json.dumps(state, ensure_ascii=False, indent=2)

    last_exc: Optional[Exception] = None
    for attempt in range(8):
        fd = -1
        tmp_path = ""
        try:
            fd, tmp_path = tempfile.mkstemp(dir=state_dir, prefix=".state_", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fd = -1
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, target)
            return target
        except Exception as exc:
            last_exc = exc
            if fd != -1:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            if attempt < 7:
                time.sleep(0.04 * (attempt + 1))
    raise RuntimeError(f"原子写入账本失败: {last_exc}")


def save_state(state_dir: str, state: Dict[str, Any], timeout: float = 15.0) -> str:
    with state_file_lock(state_dir, timeout=timeout):
        return _save_state_unlocked(state_dir, state)


def update_state(
    state_dir: str,
    mutator: Callable[[Dict[str, Any]], Any],
    timeout: float = 15.0,
) -> Tuple[Dict[str, Any], Any]:
    """事务式更新账本：加锁 -> 重读磁盘最新状态 -> 执行 mutator 增量修改 -> 原子替换落盘 -> 解锁。"""
    with state_file_lock(state_dir, timeout=timeout):
        state = load_state(state_dir)
        result = mutator(state)
        _save_state_unlocked(state_dir, state)
        return state, result


def resolve_company(state: Dict[str, Any], company_id: Optional[str] = None) -> Tuple[str, Optional[Dict[str, Any]]]:
    companies = state.get("companies") or {}
    if not isinstance(companies, dict):
        companies = {}
    explicit_id = (company_id or "").strip()
    if explicit_id:
        if explicit_id in companies:
            return explicit_id, companies[explicit_id]
        raise CompanyNotFoundError(f"项目不存在: {explicit_id}")
    curr_conv = get_current_conversation_id()
    if curr_conv:
        for cid, comp in companies.items():
            if isinstance(comp, dict) and comp.get("ceo_conversation_id") == curr_conv:
                return cid, comp
    active_id = str(state.get("active_company_id") or "")
    if active_id and active_id in companies:
        return active_id, companies[active_id]
    if len(companies) == 1:
        only_id = next(iter(companies.keys()))
        return only_id, companies[only_id]
    return "", None


def _find_cross_company_lock_conflict(
    state: Dict[str, Any],
    current_company: Dict[str, Any],
    current_company_id: str,
    norm_repo: str,
) -> Optional[Tuple[str, str, str, str]]:
    """跨项目扫描 write_locks，返回 (other_cid, other_name, other_holder, acquired_at) 或 None。"""
    companies = state.get("companies")
    if not isinstance(companies, dict):
        return None
    self_cid = (current_company_id or str(current_company.get("company_id") or "")).strip()
    for other_cid, other_comp in companies.items():
        if not isinstance(other_comp, dict):
            continue
        if other_comp is current_company:
            continue
        if self_cid and str(other_cid) == self_cid:
            continue
        other_locks = other_comp.get("write_locks")
        if not isinstance(other_locks, dict) or not other_locks:
            continue
        other_workers = other_comp.get("workers") if isinstance(other_comp.get("workers"), dict) else {}
        for lock_key, lock_info in other_locks.items():
            if not isinstance(lock_info, dict):
                continue
            cand_norm = normalize_repo_path(str(lock_info.get("repo_path") or lock_key))
            if cand_norm != norm_repo:
                continue
            holder = str(lock_info.get("worker_id") or "").strip()
            if not holder:
                continue
            holder_obj = other_workers.get(holder)
            if isinstance(holder_obj, dict) and str(holder_obj.get("status") or "") == "archived":
                continue
            other_name = str(other_comp.get("name") or other_cid).strip()
            acquired_at = str(lock_info.get("acquired_at") or "")
            return str(other_cid), other_name, holder, acquired_at
    return None


def acquire_write_lock(
    company: Dict[str, Any],
    repo_path: str,
    worker_id: str,
    state: Optional[Dict[str, Any]] = None,
    current_company_id: str = "",
) -> Tuple[bool, str]:
    """申请主仓写锁（同项目同员工幂等；提供 state 时同时拦截跨项目同仓双写）。"""
    norm = normalize_repo_path(repo_path)
    locks = company.setdefault("write_locks", {})
    existing = locks.get(norm)
    if isinstance(existing, dict):
        holder = str(existing.get("worker_id") or "")
        if holder and holder != worker_id:
            return (
                False,
                f"主仓写锁已被员工 `{holder}` 占用（自 {existing.get('acquired_at', '')}），请排队等待或改用 --mode worktree 并行隔离",
            )
    if isinstance(state, dict):
        conflict = _find_cross_company_lock_conflict(state, company, current_company_id, norm)
        if conflict is not None:
            other_cid, other_name, other_holder, acquired_at = conflict
            return (
                False,
                f"主仓写锁已被另一项目 `{other_name}`（`{other_cid}`）的员工 `{other_holder}` 占用"
                f"（自 {acquired_at}），请等待对方释放或改用 --mode worktree 并行隔离",
            )
    locks[norm] = {
        "repo_path": os.path.abspath(repo_path),
        "worker_id": worker_id,
        "acquired_at": now_iso(),
    }
    return True, "ok"


def release_write_lock(company: Dict[str, Any], repo_path: str, worker_id: Optional[str] = None) -> Tuple[bool, str]:
    norm = normalize_repo_path(repo_path)
    locks = company.setdefault("write_locks", {})
    existing = locks.get(norm)
    if not isinstance(existing, dict):
        return True, "no_lock"
    holder = str(existing.get("worker_id") or "")
    if worker_id and holder and holder != worker_id:
        return False, f"写锁由 `{holder}` 持有，员工 `{worker_id}` 无权释放"
    locks.pop(norm, None)
    return True, "released"


def release_worker_locks(company: Dict[str, Any], worker_id: str) -> List[str]:
    """释放指定员工在当前项目下持有的全部写锁，返回已释放的锁键列表。"""
    locks = company.setdefault("write_locks", {})
    if not isinstance(locks, dict) or not worker_id:
        return []
    released: List[str] = []
    for lock_key in list(locks.keys()):
        entry = locks.get(lock_key)
        if isinstance(entry, dict) and str(entry.get("worker_id") or "") == worker_id:
            locks.pop(lock_key, None)
            released.append(lock_key)
    return released


# ==============================================================================
# 项目控制台标题格式与尾部极简动态活动微标
# ==============================================================================

CONSOLE_ACTIVITY_BADGE_RE = re.compile(
    r"(?:\s*·\s*(?:(?:👥|⏳)\d+(?:\s+(?:🔴|⚠)\d+)?|(?:🔴|⚠)\d+))+\s*$"
)


def strip_console_activity_badge(title: str) -> str:
    """幂等剥离标题末尾由本功能生成的动态活动微标（兼容新旧图标，防止重复挂载叠罗汉）。"""
    raw = str(title or "")
    if not raw:
        return ""
    cleaned = CONSOLE_ACTIVITY_BADGE_RE.sub("", raw)
    return cleaned.rstrip() if cleaned != raw else raw


def format_console_title(comp_name: str, gen: int) -> str:
    """生成活跃项目控制台统一标准纯净标题（绝不携带动态尾标）。"""
    clean_name = strip_console_activity_badge(str(comp_name or "").strip())
    return f"[项目控制台] {clean_name} #{gen}"


def format_handed_off_title(comp_name: str, gen: int) -> str:
    """生成已交班旧项目控制台统一标准纯净标题（绝不携带动态尾标）。"""
    clean_name = strip_console_activity_badge(str(comp_name or "").strip())
    return f"[已交班] {clean_name} #{gen}"


def format_console_activity_title(
    base_title: str,
    working_count: int,
    blocked_count: int = 0,
) -> str:
    """在纯净基础标题最末尾挂载极简状态微标，全员空闲时还原纯净标题。"""
    clean_base = strip_console_activity_badge(str(base_title or "")).strip()
    if not clean_base:
        return ""
    working = max(0, int(working_count or 0))
    blocked = max(0, int(blocked_count or 0))
    if working <= 0 and blocked <= 0:
        return clean_base
    if working > 0 and blocked <= 0:
        return f"{clean_base} · 👥{working}"
    if working <= 0 and blocked > 0:
        return f"{clean_base} · 🔴{blocked}"
    return f"{clean_base} · 👥{working} 🔴{blocked}"


def count_console_activity_workers(company: Optional[Dict[str, Any]]) -> Tuple[int, int]:
    """统计项目下非归档员工中的 (working_count, blocked_count)。"""
    if not isinstance(company, dict):
        return 0, 0
    workers = company.get("workers")
    if not isinstance(workers, dict):
        return 0, 0
    working_count = 0
    blocked_count = 0
    for w in workers.values():
        if not isinstance(w, dict):
            continue
        status = str(w.get("status") or "").strip()
        if status == "archived":
            continue
        if status == "working":
            working_count += 1
        elif status == "blocked":
            blocked_count += 1
    return working_count, blocked_count
