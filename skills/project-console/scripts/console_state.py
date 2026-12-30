#!/usr/bin/env python3
"""项目控制台 (Project Console) 状态账本、跨进程文件锁、写锁与进程探测模块。"""

import contextlib
import ctypes
import hashlib
import json
import math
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
DAEMON_HEARTBEAT_FILENAME = "daemon.heartbeat"
WORKERS_ARCHIVE_FILENAME = "workers_archive.json"
PROFILE_FILENAME = "project-console-profile.json"
FALLBACK_PROFILE_FILENAME = "side-leader-profile.json"  # legacy alias
EVOLVE_STATE_FILENAME = "project-console-evolve-state.json"

IDLE_REPORT_FRESH_SECONDS = 1800
IDLE_REPORT_FUTURE_SKEW_SECONDS = 300
DEFAULT_IDLE_ARCHIVE_HOURS = 0.5
DEFAULT_HIGH_WATER_ARCHIVE_PCT = 40.0
DEFAULT_MAX_IDLE_KEEP = 15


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


def get_daemon_heartbeat_path(state_dir: str, company_id: str) -> str:
    return os.path.join(get_company_dir(state_dir, company_id), DAEMON_HEARTBEAT_FILENAME)


def get_workers_archive_path(state_dir: str, company_id: str) -> str:
    return os.path.join(get_company_dir(state_dir, company_id), WORKERS_ARCHIVE_FILENAME)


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
    raw = (path or "").strip().strip('"')
    cleaned = os.path.realpath(os.path.abspath(os.path.normpath(raw)))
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
    max_wait = max(0.5, float(timeout))
    deadline: Optional[float] = None

    if not thread_lock.acquire(timeout=max_wait):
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
                    if deadline is None:
                        deadline = time.monotonic() + max_wait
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
                    if deadline is None:
                        deadline = time.monotonic() + max_wait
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


def write_daemon_heartbeat(
    state_dir: str,
    company_id: str,
    heartbeat_at: Optional[str] = None,
    pid: Optional[int] = None,
    status: str = "ok",
) -> str:
    """原子写入轻量守护心跳文件（不抢全局 state_file_lock，避免空闲轮询刷盘主账本）。"""
    hb_path = get_daemon_heartbeat_path(state_dir, company_id)
    payload: Dict[str, Any] = {
        "company_id": str(company_id or "").strip(),
        "heartbeat_at": str(heartbeat_at or now_iso()),
        "pid": int(os.getpid() if pid is None else pid),
        "status": str(status or "ok"),
    }
    return _atomic_write_json(hb_path, payload, prefix=".hb_")


def read_daemon_heartbeat(state_dir: str, company_id: str) -> Dict[str, Any]:
    """读取轻量守护心跳文件；不存在返回空字典，损坏时打印告警并返回空字典。"""
    hb_path = get_daemon_heartbeat_path(state_dir, company_id)
    if not os.path.isfile(hb_path):
        return {}
    try:
        with open(hb_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError) as exc:
        print(
            f"[project-console] 警告：读取守护心跳失败 ({hb_path}): {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return {}


def get_daemon_last_heartbeat_at(
    state_dir: str,
    company_id: str,
    company: Optional[Dict[str, Any]] = None,
) -> str:
    """优先从 daemon.heartbeat 读取最新心跳时间，向下兼容回退 state.json 的 daemon_last_heartbeat_at。"""
    hb = read_daemon_heartbeat(state_dir, company_id)
    hb_ts = str(hb.get("heartbeat_at") or "").strip()
    if hb_ts:
        return hb_ts
    if isinstance(company, dict):
        return str(company.get("daemon_last_heartbeat_at") or "").strip()
    return ""


def load_workers_archive(state_dir: str, company_id: str, strict: bool = False) -> Dict[str, Any]:
    """读取公司冷档案 workers_archive.json 中的已归档员工映射。

    带 Windows 短暂退避读重试；strict=True 时文件存在但读取/解析失败或结构非预期直接抛异常，
    严禁静默回退为空字典，防止写路径覆盖清空历史冷档案。
    """
    arch_path = get_workers_archive_path(state_dir, company_id)
    if not os.path.isfile(arch_path):
        return {}
    last_exc: Optional[Exception] = None
    for attempt in range(5):
        try:
            with open(arch_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict) and isinstance(data.get("workers"), dict):
                return dict(data["workers"])
            bad_msg = f"冷档案结构异常（根节点或 workers 字段必须为 JSON 对象）({arch_path})"
            if strict:
                raise ValueError(bad_msg)
            print(f"[project-console] 警告：{bad_msg}（忽略并回退为空）", file=sys.stderr)
            return {}
        except (json.JSONDecodeError, OSError) as exc:
            last_exc = exc
            if attempt < 4:
                time.sleep(0.04 * (attempt + 1))
        except Exception as exc:
            if strict:
                raise
            last_exc = exc
            if attempt < 4:
                time.sleep(0.04 * (attempt + 1))
    if strict:
        if last_exc is not None:
            raise last_exc
        raise RuntimeError(f"读取冷档案失败（已拒绝用空冷档案覆盖）: {arch_path}")
    print(
        f"[project-console] 警告：读取冷档案失败（忽略并回退为空）({arch_path}): {type(last_exc).__name__}: {last_exc}"
        if last_exc is not None
        else f"[project-console] 警告：读取冷档案失败（忽略并回退为空）({arch_path})",
        file=sys.stderr,
    )
    return {}


def save_workers_archive(
    state_dir: str,
    company_id: str,
    archived_workers: Dict[str, Any],
) -> str:
    """原子写入公司冷档案 workers_archive.json。"""
    arch_path = get_workers_archive_path(state_dir, company_id)
    payload: Dict[str, Any] = {
        "schema_version": 1,
        "company_id": str(company_id or "").strip(),
        "updated_at": now_iso(),
        "workers": archived_workers,
    }
    return _atomic_write_json(arch_path, payload, prefix=".warch_")


def get_company_workers_merged(
    state_dir: str,
    company_id: str,
    company: Optional[Dict[str, Any]] = None,
    include_archived: bool = True,
) -> Dict[str, Any]:
    """联合读取公司冷热员工字典（活跃热数据优先覆盖冷档案同 ID）。"""
    merged: Dict[str, Any] = {}
    if include_archived:
        merged.update(load_workers_archive(state_dir, company_id))
    hot_workers = company.get("workers") if isinstance(company, dict) else None
    if isinstance(hot_workers, dict):
        merged.update(hot_workers)
    return merged


def offload_archived_workers(state_dir: str, state: Dict[str, Any]) -> int:
    """将各公司 workers 中已归档条目迁出至 workers_archive.json，返回迁出条数。

    返回包含已归档条目的热状态分离视图时，请先构造浅拷贝再调用；若冷档案内容未发生实质变化则不重写冷档案。
    """
    companies = state.get("companies")
    if not isinstance(companies, dict):
        return 0
    total_offloaded = 0
    for cid, comp in companies.items():
        if not isinstance(comp, dict):
            continue
        workers = comp.get("workers")
        if not isinstance(workers, dict):
            continue
        archived_in_hot: Dict[str, Any] = {}
        for wid, w_obj in list(workers.items()):
            if isinstance(w_obj, dict) and str(w_obj.get("status") or "").strip() == "archived":
                archived_in_hot[wid] = w_obj
        if not archived_in_hot:
            continue

        existing_archive = load_workers_archive(state_dir, cid, strict=True)
        changed = False
        for wid, w_obj in archived_in_hot.items():
            if existing_archive.get(wid) != w_obj:
                existing_archive[wid] = w_obj
                changed = True
            workers.pop(wid, None)
            total_offloaded += 1
        if changed:
            save_workers_archive(state_dir, cid, existing_archive)
        comp["archived_worker_count"] = len(existing_archive)
    return total_offloaded


def load_state(state_dir: str, strict: bool = False, include_archived: bool = True) -> Dict[str, Any]:
    fp = get_state_path(state_dir)
    if not os.path.isfile(fp):
        return empty_state()
    last_exc: Optional[Exception] = None
    for attempt in range(5):
        try:
            with open(fp, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                data.setdefault("schema_version", 1)
                data.setdefault("active_company_id", "")
                data.setdefault("companies", {})
                if include_archived and isinstance(data["companies"], dict):
                    for cid, comp in data["companies"].items():
                        if not isinstance(comp, dict):
                            continue
                        arch_workers = load_workers_archive(state_dir, cid)
                        if arch_workers:
                            merged_workers = dict(arch_workers)
                            hot_workers = comp.get("workers")
                            if isinstance(hot_workers, dict):
                                merged_workers.update(hot_workers)
                            comp["workers"] = merged_workers
                            comp.setdefault("archived_worker_count", len(arch_workers))
                return data
            if strict:
                raise ValueError(f"账本根节点必须为 JSON 对象（dict），实际类型: {type(data).__name__} ({fp})")
            print(
                f"[project-console] 警告：账本根节点不是 JSON 对象（实际类型 {type(data).__name__}），已降级返回空账本 ({fp})",
                file=sys.stderr,
            )
            return empty_state()
        except (json.JSONDecodeError, OSError) as exc:
            last_exc = exc
            if attempt < 4:
                time.sleep(0.04 * (attempt + 1))
        except Exception as exc:
            if strict:
                raise
            last_exc = exc
            if attempt < 4:
                time.sleep(0.04 * (attempt + 1))
    if strict:
        if last_exc is not None:
            raise last_exc
        raise RuntimeError(f"读取账本失败（已拒绝用空账本覆盖）: {fp}")
    print(
        f"[project-console] 警告：读取账本失败，已降级返回空账本 ({fp}): {type(last_exc).__name__}: {last_exc}"
        if last_exc is not None
        else f"[project-console] 警告：读取账本失败，已降级返回空账本 ({fp})",
        file=sys.stderr,
    )
    return empty_state()


def _save_state_unlocked(state_dir: str, state: Dict[str, Any]) -> str:
    os.makedirs(state_dir, exist_ok=True)
    target = get_state_path(state_dir)

    # 构造热状态落盘视图：将已归档员工自动迁出至 workers_archive.json，不篡改调用方手头 dict
    hot_state = dict(state)
    raw_companies = state.get("companies")
    if isinstance(raw_companies, dict):
        hot_companies: Dict[str, Any] = {}
        for cid, comp in raw_companies.items():
            if not isinstance(comp, dict):
                hot_companies[cid] = comp
                continue
            hot_comp = dict(comp)
            if isinstance(comp.get("workers"), dict):
                hot_comp["workers"] = dict(comp["workers"])
            hot_companies[cid] = hot_comp
        hot_state["companies"] = hot_companies
        offload_archived_workers(state_dir, hot_state)
        for cid, hot_comp in hot_companies.items():
            orig_comp = raw_companies.get(cid)
            if isinstance(orig_comp, dict) and isinstance(hot_comp, dict) and "archived_worker_count" in hot_comp:
                orig_comp["archived_worker_count"] = hot_comp["archived_worker_count"]

    payload = json.dumps(hot_state, ensure_ascii=False, indent=2)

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
    """事务式更新账本：加锁 -> 严格重读磁盘热状态 -> 执行 mutator 增量修改 -> 原子替换落盘 -> 解锁。"""
    with state_file_lock(state_dir, timeout=timeout):
        state = load_state(state_dir, strict=True, include_archived=False)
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


# ==============================================================================
# 员工自动归档安全门禁、闲置时长计算与候选规划（纯函数，单一真相源）
# ==============================================================================

ARCHIVE_ACTIVE_STATUSES = frozenset({"working", "review", "blocked"})


def is_fresh_unnotified_idle_report(
    w_raw: Dict[str, Any],
    now_ts: Optional[float] = None,
    fresh_window_seconds: Optional[float] = None,
    future_skew_seconds: Optional[float] = None,
) -> bool:
    """判定 idle 员工是否存在需要兜底拉回并推送的新鲜未推回报（纯函数）。

    判据：
    1. last_report 为字典且 notified is False；
    2. reported_at 可解析为有效时间戳；
    3. 若存在有效 accepted_at，reported_at 须严格晚于 accepted_at（无 accepted_at 则视为晚于）；
    4. reported_at 距离当前时间须在新鲜时间窗内（默认 1800s），防历史遗留记录误弹战报。
    """
    if not isinstance(w_raw, dict):
        return False
    last_report = w_raw.get("last_report")
    if not isinstance(last_report, dict) or last_report.get("notified") is not False:
        return False
    rep_ts_raw = str(last_report.get("reported_at") or "").strip()
    rep_dt = parse_iso_datetime(rep_ts_raw) if rep_ts_raw else None
    if rep_dt is None:
        return False

    acc_ts_raw = str(w_raw.get("accepted_at") or "").strip()
    if acc_ts_raw:
        acc_dt = parse_iso_datetime(acc_ts_raw)
        if acc_dt is not None and rep_dt <= acc_dt:
            return False

    window = float(
        IDLE_REPORT_FRESH_SECONDS if fresh_window_seconds is None else fresh_window_seconds
    )
    skew = float(
        IDLE_REPORT_FUTURE_SKEW_SECONDS if future_skew_seconds is None else future_skew_seconds
    )
    eff_now = float(now_ts) if now_ts is not None else now_epoch()
    age = eff_now - rep_dt.timestamp()
    return -skew <= age <= window


def compute_worker_idle_hours(
    w_raw: Dict[str, Any],
    now_ts: Optional[float] = None,
) -> Optional[float]:
    """计算员工已闲置时长（小时）。

    时间戳优先级：accepted_at -> last_report.reported_at -> dispatched_at -> created_at。
    防御异常格式或未来时间戳（负值夹紧为 0.0）。
    """
    if not isinstance(w_raw, dict):
        return None
    last_report = w_raw.get("last_report")
    rep_ts = str(last_report.get("reported_at") or "").strip() if isinstance(last_report, dict) else ""
    candidates = (
        str(w_raw.get("accepted_at") or "").strip(),
        rep_ts,
        str(w_raw.get("dispatched_at") or "").strip(),
        str(w_raw.get("created_at") or "").strip(),
    )
    ref_dt = None
    for raw_ts in candidates:
        if not raw_ts:
            continue
        parsed = parse_iso_datetime(raw_ts)
        if parsed is not None:
            ref_dt = parsed
            break
    if ref_dt is None:
        return None
    eff_now = float(now_ts) if now_ts is not None else now_epoch()
    elapsed_sec = eff_now - ref_dt.timestamp()
    if elapsed_sec < 0.0:
        return 0.0
    return elapsed_sec / 3600.0


def format_idle_duration(idle_hours: Optional[float]) -> str:
    """将闲置小时数格式化为紧凑人类可读标签（如 18m / 2.3h / 1.1d）。"""
    if idle_hours is None:
        return ""
    try:
        hours = float(idle_hours)
    except (TypeError, ValueError):
        return ""
    if hours < 0.0:
        hours = 0.0
    if hours < 1.0:
        mins = int(round(hours * 60.0))
        if mins >= 60:
            return "1.0h"
        return f"{max(0, mins)}m"
    if hours < 24.0:
        return f"{hours:.1f}h"
    return f"{hours / 24.0:.1f}d"


def get_worker_held_lock_paths(company: Optional[Dict[str, Any]], worker_id: str) -> List[str]:
    """返回员工当前在项目账本中持有的全部写锁路径。"""
    if not isinstance(company, dict) or not worker_id:
        return []
    locks = company.get("write_locks")
    if not isinstance(locks, dict):
        return []
    held: List[str] = []
    for lock_key, entry in locks.items():
        if isinstance(entry, dict) and str(entry.get("worker_id") or "") == worker_id:
            held.append(str(entry.get("repo_path") or lock_key))
    return held


def get_worker_archive_blockers(
    company: Optional[Dict[str, Any]],
    worker_id: str,
    w_raw: Dict[str, Any],
    *,
    now_ts: Optional[float] = None,
    fresh_window_seconds: Optional[float] = None,
    future_skew_seconds: Optional[float] = None,
) -> List[Dict[str, str]]:
    """检查单名员工归档的 4 道安全门禁，返回阻断项列表（空列表表示可安全归档）。

    4 道门禁：
    1. 状态拦截：working / review / blocked 在途态拒绝归档；
    2. Worktree 残留拦截：worktree_path 仍在磁盘真实存在时拒绝归档；
    3. 写锁拦截：仍持有 write_locks 写锁时拒绝归档；
    4. 新鲜未推回报拦截：存在尚未推送给控制台的新鲜回报时拒绝归档。
    """
    blockers: List[Dict[str, str]] = []
    if not isinstance(w_raw, dict):
        return blockers

    status = str(w_raw.get("status") or "").strip()
    if status in ARCHIVE_ACTIVE_STATUSES:
        blockers.append({
            "code": "status_active",
            "reason": f"员工当前处于 `{status}` 在途/待验/阻塞态，不可归档",
        })

    wt_path = str(w_raw.get("worktree_path") or "").strip()
    if wt_path and os.path.exists(wt_path):
        blockers.append({
            "code": "worktree_exists",
            "reason": f"员工关联的 worktree 目录仍存在（{wt_path}），请先运行 cleanup-worktree",
        })

    held_locks = get_worker_held_lock_paths(company, worker_id)
    if held_locks:
        blockers.append({
            "code": "write_lock_held",
            "reason": f"员工当前仍持有写锁（{', '.join(held_locks)}），请先释放写锁",
        })

    if is_fresh_unnotified_idle_report(
        w_raw,
        now_ts=now_ts,
        fresh_window_seconds=fresh_window_seconds,
        future_skew_seconds=future_skew_seconds,
    ):
        blockers.append({
            "code": "fresh_unnotified_report",
            "reason": "员工存在尚未推送给控制台的新鲜回报，为防吞战报拒绝归档",
        })

    return blockers


def _parse_optional_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        parsed = float(val)
        return parsed if math.isfinite(parsed) else None
    raw = str(val).strip()
    if not raw:
        return None
    try:
        parsed = float(raw)
        return parsed if math.isfinite(parsed) else None
    except ValueError:
        return None


def plan_auto_archive_workers(
    company: Optional[Dict[str, Any]],
    *,
    idle_hours: Optional[float] = DEFAULT_IDLE_ARCHIVE_HOURS,
    high_water_pct: Optional[float] = DEFAULT_HIGH_WATER_ARCHIVE_PCT,
    max_idle_keep: Optional[int] = DEFAULT_MAX_IDLE_KEEP,
    context_usage_pct_by_wid: Optional[Dict[str, float]] = None,
    now_ts: Optional[float] = None,
    fresh_window_seconds: Optional[float] = None,
    future_skew_seconds: Optional[float] = None,
) -> Dict[str, Any]:
    """筛选单项目中可安全自动归档的 idle 员工清单（纯函数，无副作用）。"""
    candidates: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    if not isinstance(company, dict):
        return {"candidates": candidates, "skipped": skipped, "kept_idle_count": 0}

    workers = company.get("workers")
    if not isinstance(workers, dict):
        return {"candidates": candidates, "skipped": skipped, "kept_idle_count": 0}

    eff_now = float(now_ts) if now_ts is not None else now_epoch()
    pct_override = context_usage_pct_by_wid if isinstance(context_usage_pct_by_wid, dict) else {}
    survivors: List[Dict[str, Any]] = []

    for wid, w_raw in workers.items():
        if not isinstance(w_raw, dict):
            continue
        status = str(w_raw.get("status") or "").strip()
        if status != "idle":
            continue

        blockers = get_worker_archive_blockers(
            company,
            wid,
            w_raw,
            now_ts=eff_now,
            fresh_window_seconds=fresh_window_seconds,
            future_skew_seconds=future_skew_seconds,
        )
        if blockers:
            skipped.append({
                "worker_id": wid,
                "reason": "; ".join(b["reason"] for b in blockers),
                "blockers": blockers,
            })
            continue

        idle_h = compute_worker_idle_hours(w_raw, now_ts=eff_now)
        pct_val = _parse_optional_float(
            pct_override[wid] if wid in pct_override else w_raw.get("last_context_usage_pct")
        )
        item: Dict[str, Any] = {
            "worker_id": wid,
            "conversation_id": str(w_raw.get("conversation_id") or "").strip(),
            "title": str(w_raw.get("title") or wid),
            "display_role": str(w_raw.get("display_role") or w_raw.get("role") or wid),
            "idle_hours": round(idle_h, 3) if idle_h is not None else None,
            "idle_duration": format_idle_duration(idle_h),
            "context_usage_pct": pct_val,
        }

        reasons: List[str] = []
        if high_water_pct is not None and pct_val is not None and pct_val >= float(high_water_pct):
            reasons.append(f"high_water({pct_val:.1f}%)")
        if idle_hours is not None and idle_h is not None and idle_h >= float(idle_hours):
            reasons.append(f"idle_timeout({idle_h:.1f}h)")

        if reasons:
            item["reason"] = ",".join(reasons)
            candidates.append(item)
        else:
            survivors.append(item)

    kept_survivors = survivors
    if max_idle_keep is not None and int(max_idle_keep) >= 0 and len(survivors) > int(max_idle_keep):
        limit = int(max_idle_keep)
        survivors_sorted = sorted(
            survivors,
            key=lambda it: (-(it["idle_hours"] if it["idle_hours"] is not None else -1.0), it["worker_id"]),
        )
        overflow = survivors_sorted[:-limit] if limit > 0 else survivors_sorted
        kept_survivors = survivors_sorted[-limit:] if limit > 0 else []
        for it in overflow:
            it["reason"] = "cap_overflow"
            candidates.append(it)

    return {
        "candidates": candidates,
        "skipped": skipped,
        "kept_idle_count": len(kept_survivors),
    }
