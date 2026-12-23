#!/usr/bin/env python3
"""项目控制台 (Project Console) 底层核心库。

整合了 side-leader 长期实战沉淀的能力：
- Orchestrator 双模型保真与 M537 掉档自愈、planner fallback 提取；
- 精细上下文健康评估（增速、剩余调用估算、动态编辑频次基线、瞬态 429/503 免疫、否定短语去噪）；
- 外部活状态工具探测（ego-browser / playwright / chrome-devtools / ssh / docker）；
- 精准脏区隔离 Git 审计（拆分员工触碰改动 / 工作区其他已有改动 / Untracked）；
- 本地历史校准（project-console-profile.json，兜底读取 side-leader-profile.json）；
- 只读增量自迭代体检（project-console-evolve-state.json）；
- 原子持久化账本、单项目写锁互斥与 git worktree 并行隔离。
"""

import contextlib
import copy
import ctypes
import hashlib
import json
import os
import re
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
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


DEFAULT_COMPACTION_THRESHOLD = 500_000
UNAWAKENED_GRACE_SECONDS = 60
DEFAULT_WORKER_MODEL = "gemini-helium-high"
DEFAULT_WORKER_MODEL_ENUM = "MODEL_PLACEHOLDER_M556"
DEFAULT_WORKER_MODEL_LABEL = "Gemini Helium (High)"
STATE_FILENAME = "state.json"
STATE_LOCK_FILENAME = ".state.lock"
CONSTRAINTS_FILENAME = "constraints.md"
DAEMON_PID_FILENAME = "daemon.pid"
DAEMON_LOG_FILENAME = "daemon.log"
PROFILE_FILENAME = "project-console-profile.json"
FALLBACK_PROFILE_FILENAME = "side-leader-profile.json"
EVOLVE_STATE_FILENAME = "project-console-evolve-state.json"


class CompanyNotFoundError(ValueError):
    """显式指定的项目 ID 在账本中不存在时抛出。"""


_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: Dict[str, threading.Lock] = {}

TRANSIENT_API_ERROR_MARKERS: Tuple[str, ...] = (
    "api error (attempt",
    "http 503",
    "code 503",
    "http 429",
    "code 429",
    "no capacity available",
    "resource_exhausted",
    "transport error",
    "service unavailable",
    "temporarily unavailable",
    "overloaded",
    "rate limit exceeded",
)

BLOCKING_SIGNAL_PATTERNS: Tuple[Tuple[str, str], ...] = (
    ("captcha", r"(?:验证码|滑块|人机验证|captcha|recaptcha|hcaptcha|geetest)"),
    ("login_qr", r"(?:扫码登录|请扫码|扫描二维码|qr\s*code|请先登录|需要登录|login\s*required|sign\s*in\s*required)"),
    ("approval", r"(?:等待人工审批|需要人工审批|等待用户确认|等待批准|waiting\s+for\s+(?:user|approval|confirmation))"),
    ("manual_action", r"(?:人工介入|手动操作|手动处理|blocked\s*[:=]\s*true|\"blocked\"\s*:\s*true|\"status\"\s*:\s*\"blocked\")"),
)

# 面向 PLANNER_RESPONSE 自然语言正文的严格阻塞模式，避免架构评审/代码审查报告讨论枚举词被误判
PLANNER_BLOCKING_PATTERNS: Tuple[Tuple[str, str], ...] = (
    (
        "captcha",
        r"(?:(?:请|需要|需)(?:人工|用户|您|老板|协助|手动)?(?:先)?(?:完成|处理|通过|输入|解除)?(?:验证码|滑块|人机验证|captcha|recaptcha|hcaptcha|geetest)|(?:遇到|触发|弹出|卡在|出现)(?:了)?(?:验证码|滑块|人机验证|captcha|recaptcha|hcaptcha|geetest))",
    ),
    (
        "login_qr",
        r"(?:(?:请|需要|需)(?:人工|用户|您|老板)?(?:先)?(?:扫码登录|扫码|扫描二维码|手动登录|重新登录|完成登录|登录)|(?:卡在|等待)(?:人工)?(?:扫码|登录)|login\s+required|sign\s+in\s+required)",
    ),
    (
        "approval",
        r"(?:等待人工审批|需要人工审批|等待用户确认|等待批准|请(?:您|老板|用户)(?:确认|审批|批准)|waiting\s+for\s+(?:user|approval|confirmation))",
    ),
    (
        "manual_action",
        r"(?:(?:需要|需|等待|请)人工(?:介入|处理|操作)|请手动(?:操作|处理)|blocked\s*[:=]\s*true|\"blocked\"\s*:\s*true|\"status\"\s*:\s*\"blocked\")",
    ),
)

# 常用模型静态兜底映射表（当 GetCascadeModelConfigData 不可用或未命中时使用）
STATIC_MODEL_SPECS: Tuple[Dict[str, Any], ...] = (
    {
        "enum": "MODEL_PLACEHOLDER_M556",
        "model_id": "gemini-helium-high",
        "label": "Gemini Helium (High)",
        "aliases": ("helium-high", "gemini-helium-high", "gemini-4-helium-high"),
    },
    {
        "enum": "MODEL_PLACEHOLDER_M559",
        "model_id": "gemini-helium-xhigh",
        "label": "Gemini Helium (XHigh)",
        "aliases": ("helium-xhigh", "gemini-helium-xhigh", "gemini-4-helium-xhigh"),
    },
    {
        "enum": "MODEL_PLACEHOLDER_M557",
        "model_id": "gemini-helium-medium",
        "label": "Gemini Helium (Medium)",
        "aliases": ("helium-medium", "gemini-helium-medium", "gemini-4-helium-medium"),
    },
    {
        "enum": "MODEL_PLACEHOLDER_M558",
        "model_id": "gemini-helium-low",
        "label": "Gemini Helium (Low)",
        "aliases": ("helium-low", "gemini-helium-low", "gemini-4-helium-low"),
    },
    {
        "enum": "MODEL_PLACEHOLDER_M532",
        "model_id": "gemini-4-neon-high",
        "label": "Gemini Neon (High)",
        "aliases": ("neon-high", "gemini-neon-high", "gemini-4-neon-high"),
    },
    {
        "enum": "MODEL_PLACEHOLDER_M535",
        "model_id": "gemini-4-neon-xhigh",
        "label": "Gemini Neon (XHigh)",
        "aliases": ("neon-xhigh", "gemini-neon-xhigh", "gemini-4-neon-xhigh"),
    },
    {
        "enum": "MODEL_PLACEHOLDER_M533",
        "model_id": "gemini-4-neon-medium",
        "label": "Gemini Neon (Medium)",
        "aliases": ("neon-medium", "gemini-neon-medium", "gemini-4-neon-medium"),
    },
    {
        "enum": "MODEL_PLACEHOLDER_M534",
        "model_id": "gemini-4-neon-low",
        "label": "Gemini Neon (Low)",
        "aliases": ("neon-low", "gemini-neon-low", "gemini-4-neon-low"),
    },
    {
        "enum": "MODEL_PLACEHOLDER_M427",
        "model_id": "gemini-4-carbon-high",
        "label": "Gemini Carbon (High)",
        "aliases": ("carbon-high", "gemini-carbon-high", "gemini-4-carbon-high"),
    },
    {
        "enum": "MODEL_PLACEHOLDER_M437",
        "model_id": "gemini-4-carbon-medium",
        "label": "Gemini Carbon (Medium)",
        "aliases": ("carbon-medium", "gemini-carbon-medium", "gemini-4-carbon-medium"),
    },
    {
        "enum": "MODEL_PLACEHOLDER_M438",
        "model_id": "gemini-4-carbon-low",
        "label": "Gemini Carbon (Low)",
        "aliases": ("carbon-low", "gemini-carbon-low", "gemini-4-carbon-low"),
    },
    {
        "enum": "MODEL_PLACEHOLDER_M525",
        "model_id": "gemini-4-hydrogen-high",
        "label": "Gemini Hydrogen (High)",
        "aliases": ("hydrogen-high", "gemini-hydrogen-high", "gemini-4-hydrogen-high"),
    },
    {
        "enum": "MODEL_PLACEHOLDER_M528",
        "model_id": "gemini-4-hydrogen-xhigh",
        "label": "Gemini Hydrogen (XHigh)",
        "aliases": ("hydrogen-xhigh", "gemini-hydrogen-xhigh", "gemini-4-hydrogen-xhigh"),
    },
    {
        "enum": "MODEL_PLACEHOLDER_M526",
        "model_id": "gemini-4-hydrogen-medium",
        "label": "Gemini Hydrogen (Medium)",
        "aliases": ("hydrogen-medium", "gemini-hydrogen-medium", "gemini-4-hydrogen-medium"),
    },
    {
        "enum": "MODEL_PLACEHOLDER_M527",
        "model_id": "gemini-4-hydrogen-low",
        "label": "Gemini Hydrogen (Low)",
        "aliases": ("hydrogen-low", "gemini-hydrogen-low", "gemini-4-hydrogen-low"),
    },
    {
        "enum": "MODEL_PLACEHOLDER_M537",
        "model_id": "gemini-pro-orchestrator-neon",
        "label": "Orchestrator (Neon)",
        "aliases": ("orchestrator-neon", "gemini-pro-orchestrator-neon"),
    },
    {
        "enum": "MODEL_PLACEHOLDER_M667",
        "model_id": "gemini-pro-orchestrator",
        "label": "Orchestrator (Carbon)",
        "aliases": ("orchestrator-carbon", "gemini-pro-orchestrator-carbon", "gemini-pro-orchestrator"),
    },
)

BUILTIN_STATEFUL_TOOLS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("ego-browser", ("ego-browser",)),
    ("playwright", ("playwright",)),
    ("chrome-devtools", ("chrome-devtools", "puppeteer")),
    ("ssh", ("ssh ", "paramiko")),
    ("docker", ("docker ", "docker-compose")),
)

WORKER_TICKET_MARKERS: Tuple[str, ...] = (
    "【项目控制台工单",
    "【总控台工单",
    "【一人公司员工工单",
)

CONSOLE_SESSION_MARKERS: Tuple[str, ...] = (
    "【项目控制台交班",
    "【项目控制台战报",
    "【总控台交班",
    "【总控台战报",
    "【一人公司 CEO 接班",
    "【一人公司系统战报",
)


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


def get_app_data_dir() -> str:
    default_dir = os.path.expanduser("~/.gemini/antigravity")
    raw = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip() or default_dir
    return os.path.normpath(raw)


def get_brain_root() -> str:
    return os.path.join(get_app_data_dir(), "brain")


def get_state_dir(override: Optional[str] = None) -> str:
    if override and override.strip():
        return os.path.normpath(override.strip())
    for env_key in ("PROJECT_CONSOLE_STATE_DIR", "SOLO_COMPANY_STATE_DIR"):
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


def path_to_file_uri(path: str) -> str:
    abs_p = os.path.abspath(path).replace("\\", "/")
    m = re.match(r"^([A-Za-z]):(/.*)$", abs_p)
    if m:
        drive = m.group(1).lower()
        encoded_rest = urllib.parse.quote(m.group(2), safe="/-._~")
        return f"file:///{drive}%3A{encoded_rest}"
    encoded = urllib.parse.quote(abs_p, safe="/-._~")
    if abs_p.startswith("/"):
        return f"file://{encoded}"
    return f"file:///{encoded}"


def slugify_id(raw: str, fallback: str = "project", hash_source: str = "") -> str:
    s = re.sub(r"[^a-zA-Z0-9_-]+", "-", (raw or "").strip()).strip("-").lower()
    if s:
        return s[:40]
    seed = normalize_repo_path(hash_source) if hash_source else (raw or "").strip()
    if seed:
        prefix = "proj" if fallback == "project" else fallback
        return f"{prefix}-{stable_short_hash(seed, 6)}"
    return fallback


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


# ==============================================================================
# 本地 RPC 封装（Connect HTTP+JSON）
# ==============================================================================


def _post_rpc_json(
    service_name: str,
    method: str,
    body: Dict[str, Any],
    timeout: int = 10,
) -> Dict[str, Any]:
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not addr or not token:
        return {"error": "missing ANTIGRAVITY_LS_ADDRESS or ANTIGRAVITY_CSRF_TOKEN"}

    url = f"http://{addr}/{service_name}/{method}"
    headers = {
        "Content-Type": "application/json",
        "Connect-Protocol-Version": "1",
        "x-antigravity-csrf-token": token,
    }
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
            return data if isinstance(data, dict) else {"error": "unexpected RPC response"}
    except urllib.error.HTTPError as exc:
        body_text = ""
        try:
            body_text = exc.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            pass
        return {"error": f"HTTP {exc.code}: {exc.reason}", "detail": body_text}
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}


def call_conversation_service(method: str, body: Dict[str, Any], timeout: int = 10) -> Dict[str, Any]:
    return _post_rpc_json("product.v1.ConversationService", method, body, timeout=timeout)


def call_language_server_service(method: str, body: Dict[str, Any], timeout: int = 10) -> Dict[str, Any]:
    return _post_rpc_json("exa.language_server_pb.LanguageServerService", method, body, timeout=timeout)


def fetch_conversation_state(conv_id: str) -> Dict[str, Any]:
    if not conv_id:
        return {"error": "empty conversation_id"}
    return call_conversation_service("GetConversation", {"conversationId": conv_id}, timeout=8)


def extract_conversation_obj(rpc_data: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(rpc_data, dict):
        return {}
    conv = rpc_data.get("conversation")
    if isinstance(conv, dict):
        return conv
    if "id" in rpc_data:
        return rpc_data
    return {}


def extract_conv_title(conv: Dict[str, Any], max_len: int = 80) -> str:
    if not isinstance(conv, dict):
        return ""
    ann = conv.get("annotations")
    if isinstance(ann, dict):
        title = str(ann.get("title") or "").strip()
        if title:
            return title
    state = conv.get("state")
    if isinstance(state, dict):
        summary = re.sub(r"\s+", " ", str(state.get("summary") or "")).strip()
        if summary:
            return truncate_text(summary, max_len, compact=True)
    return ""


def extract_run_state(rpc_data: Dict[str, Any]) -> str:
    conv = extract_conversation_obj(rpc_data)
    state = conv.get("state") if isinstance(conv, dict) else None
    if isinstance(state, dict):
        rs = str(state.get("runState") or "").strip()
        if rs:
            return rs
    return "UNKNOWN"


def update_conversation_annotations(
    conv_id: str,
    title: Optional[str] = None,
    pinned: Optional[bool] = None,
    archived: Optional[bool] = None,
    tags: Optional[List[str]] = None,
) -> Dict[str, Any]:
    if not conv_id:
        return {"error": "empty conversation_id"}
    annotations: Dict[str, Any] = {}
    if title is not None:
        annotations["title"] = title
    if pinned is not None:
        annotations["pinned"] = bool(pinned)
    if archived is not None:
        annotations["archived"] = bool(archived)
    if tags is not None:
        annotations["tags"] = list(tags)
    if not annotations:
        return {"ok": True}
    return call_conversation_service(
        "UpdateConversation",
        {"conversationId": conv_id, "annotations": annotations},
        timeout=10,
    )


def _extract_workspace_uris(meta_resp: Dict[str, Any]) -> List[str]:
    if not isinstance(meta_resp, dict):
        return []
    meta = meta_resp.get("metadata")
    if isinstance(meta, dict) and isinstance(meta.get("workspaceUris"), list):
        return [str(u).strip() for u in meta["workspaceUris"] if str(u).strip()]
    return []


def get_latest_planner_model(events: List[Dict[str, Any]]) -> str:
    for obj in reversed(events):
        if obj.get("type") == "PLANNER_RESPONSE":
            m = str(obj.get("model") or "").strip()
            if m:
                return m
    return ""


def extract_planner_fallback_model(
    events: List[Dict[str, Any]],
    plan_execute: bool = False,
) -> str:
    """在 planExecute 双模型模式下优先提取每轮规划阶段模型，避免误取执行阶段模型。"""
    if not events:
        return ""
    if plan_execute:
        last_round_planner = ""
        expecting_planner = False
        first_planner_any = ""
        for obj in events:
            ev_type = obj.get("type")
            if ev_type == "USER_INPUT":
                expecting_planner = True
            elif ev_type == "PLANNER_RESPONSE":
                m = str(obj.get("model") or "").strip()
                if not m:
                    continue
                if not first_planner_any:
                    first_planner_any = m
                if expecting_planner:
                    last_round_planner = m
                    expecting_planner = False
        if last_round_planner:
            return last_round_planner
        if first_planner_any:
            return first_planner_any
    return get_latest_planner_model(events)


def _has_effective_execution_config(cfg: Optional[Dict[str, Any]]) -> bool:
    if not isinstance(cfg, dict):
        return False
    if cfg.get("plan_execute"):
        return True
    if isinstance(cfg.get("user_agent_spec"), dict) and cfg["user_agent_spec"]:
        return True
    user_cfg = cfg.get("user_config")
    planner_cfg = user_cfg.get("plannerConfig") if isinstance(user_cfg, dict) else None
    if isinstance(planner_cfg, dict) and any(
        k in planner_cfg for k in ("planModel", "planExecuteConfig", "requestedModel")
    ):
        return True
    return False


def extract_source_execution_config(
    conv_id: str,
    events: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """提取源对话的双模型 Orchestrator / workspace / project 配置，失败时静默降级。"""
    user_agent_spec: Optional[Dict[str, Any]] = None
    user_config: Optional[Dict[str, Any]] = None
    plan_execute = False
    plan_model = ""
    execution_model = ""
    requested_model: Any = None
    workspace_uris: List[str] = []
    project_id = ""
    environment_id = ""

    if conv_id:
        steps_resp = call_language_server_service(
            "GetCascadeTrajectorySteps",
            {"cascadeId": conv_id},
            timeout=8,
        )
        if isinstance(steps_resp, dict) and "error" not in steps_resp:
            steps = steps_resp.get("steps")
            if isinstance(steps, list):
                fallback_spec: Optional[Dict[str, Any]] = None
                fallback_cfg: Optional[Dict[str, Any]] = None
                for step in reversed(steps):
                    if not isinstance(step, dict):
                        continue
                    if step.get("type") != "CORTEX_STEP_TYPE_USER_INPUT":
                        continue
                    ui = step.get("userInput")
                    if not isinstance(ui, dict):
                        continue
                    raw_spec = ui.get("userAgentSpec")
                    spec_dict = raw_spec if isinstance(raw_spec, dict) and raw_spec else None
                    raw_cfg = ui.get("userConfig")
                    cfg_dict = raw_cfg if isinstance(raw_cfg, dict) and raw_cfg else None
                    if spec_dict is None and cfg_dict is None:
                        continue
                    planner_sub = cfg_dict.get("plannerConfig") if isinstance(cfg_dict, dict) else None
                    has_model_cfg = bool(
                        spec_dict
                        or (
                            isinstance(planner_sub, dict)
                            and any(
                                planner_sub.get(k) is not None
                                for k in ("planModel", "planExecuteConfig", "requestedModel")
                            )
                        )
                        or (isinstance(cfg_dict, dict) and isinstance(cfg_dict.get("executorConfig"), dict) and cfg_dict["executorConfig"])
                    )
                    if has_model_cfg:
                        user_agent_spec = spec_dict
                        user_config = cfg_dict
                        break
                    if fallback_cfg is None and cfg_dict is not None:
                        fallback_cfg = cfg_dict
                        fallback_spec = spec_dict
                if user_agent_spec is None and user_config is None and (fallback_spec or fallback_cfg):
                    user_agent_spec = fallback_spec
                    user_config = fallback_cfg

        if isinstance(user_agent_spec, dict):
            builtin = user_agent_spec.get("builtinAgent")
            default_agent = builtin.get("defaultAgent") if isinstance(builtin, dict) else None
            if isinstance(default_agent, dict) and default_agent.get("planExecute") is True:
                plan_execute = True

        planner_cfg = user_config.get("plannerConfig") if isinstance(user_config, dict) else None
        if isinstance(planner_cfg, dict):
            plan_model = str(planner_cfg.get("planModel") or "").strip()
            pe_cfg = planner_cfg.get("planExecuteConfig")
            if isinstance(pe_cfg, dict):
                execution_model = str(pe_cfg.get("executionModel") or "").strip()
            requested_model = planner_cfg.get("requestedModel")

        meta_resp = call_language_server_service(
            "GetConversationMetadata",
            {"conversationId": conv_id},
            timeout=8,
        )
        if isinstance(meta_resp, dict) and "error" not in meta_resp:
            workspace_uris = _extract_workspace_uris(meta_resp)
            meta = meta_resp.get("metadata")
            if isinstance(meta, dict):
                project_id = str(meta.get("projectId") or "").strip()
                environment_id = str(meta.get("environmentId") or "").strip()

        if not project_id:
            conv_resp = fetch_conversation_state(conv_id)
            conv_obj = extract_conversation_obj(conv_resp)
            c_meta = conv_obj.get("metadata") if isinstance(conv_obj, dict) else None
            if isinstance(c_meta, dict):
                project_id = str(c_meta.get("projectId") or "").strip()
                environment_id = str(c_meta.get("environmentId") or environment_id).strip()

    fallback_model_name = extract_planner_fallback_model(events or [], plan_execute=plan_execute)
    return {
        "user_agent_spec": user_agent_spec,
        "user_config": user_config,
        "plan_execute": plan_execute,
        "plan_model": plan_model,
        "execution_model": execution_model,
        "requested_model": requested_model,
        "workspace_uris": workspace_uris,
        "project_id": project_id or get_current_project_id(),
        "environment_id": environment_id,
        "fallback_model_name": fallback_model_name,
    }


def normalize_plan_execute_model_enum(
    plan_model_enum: str,
    fallback_plan_model: str = "",
) -> str:
    """将 planExecute 模式下误设为 Orchestrator 枚举的 planModel 自愈回基础规划模型枚举。"""
    base_enum = str(plan_model_enum or "").strip()
    if not base_enum:
        return ""
    fallback_enum = str(fallback_plan_model or "").strip()

    resp = call_language_server_service("GetCascadeModelConfigData", {}, timeout=8)
    if not isinstance(resp, dict) or "error" in resp:
        return base_enum
    configs = resp.get("clientModelConfigs")
    if not isinstance(configs, list) or not configs:
        return base_enum

    def _entry_enum(entry: Dict[str, Any]) -> str:
        moa = entry.get("modelOrAlias")
        return str(moa.get("model") or "").strip() if isinstance(moa, dict) else ""

    def _is_orch_entry(entry: Dict[str, Any]) -> bool:
        lbl = str(entry.get("label") or "").lower()
        mid = str(entry.get("modelId") or "").lower()
        return ("orchestrator" in lbl) or ("orchestrator" in mid)

    entries_by_enum: Dict[str, Dict[str, Any]] = {}
    for entry in configs:
        if isinstance(entry, dict):
            ev = _entry_enum(entry)
            if ev:
                entries_by_enum[ev] = entry

    src_entry = entries_by_enum.get(base_enum)
    if src_entry is None or not _is_orch_entry(src_entry):
        return base_enum

    if fallback_enum and fallback_enum != base_enum:
        fb_entry = entries_by_enum.get(fallback_enum)
        if fb_entry is None or not _is_orch_entry(fb_entry):
            return fallback_enum

    src_lbl = str(src_entry.get("label") or "").lower()
    src_mid = str(src_entry.get("modelId") or "").lower()
    family = ""
    m_paren = re.search(r"\(([a-z0-9]+)\)", src_lbl)
    if m_paren:
        family = m_paren.group(1)
    else:
        m_mid = re.search(r"orchestrator-([a-z0-9]+)", src_mid)
        if m_mid:
            family = m_mid.group(1)
    if not family:
        return base_enum

    fam_pat = rf"(?<![a-z0-9]){re.escape(family)}(?![a-z0-9])"
    candidates = [
        entry
        for entry in configs
        if isinstance(entry, dict)
        and not entry.get("disabled")
        and not _is_orch_entry(entry)
        and _entry_enum(entry)
        and (
            re.search(fam_pat, str(entry.get("label") or "").lower())
            or re.search(fam_pat, str(entry.get("modelId") or "").lower())
        )
    ]
    if not candidates:
        return base_enum

    for entry in candidates:
        lbl = str(entry.get("label") or "").lower()
        mid = str(entry.get("modelId") or "").lower()
        if "(high)" in lbl or mid.endswith("-high"):
            return _entry_enum(entry) or base_enum
    return _entry_enum(candidates[0]) or base_enum


def build_cascade_message_config(
    source_cfg: Optional[Dict[str, Any]],
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """从源会话配置构造精简的 (customAgentSpec, cascadeConfig)，并自愈 planModel。"""
    if not _has_effective_execution_config(source_cfg):
        return None, None
    assert isinstance(source_cfg, dict)

    raw_spec = source_cfg.get("user_agent_spec")
    custom_agent_spec: Optional[Dict[str, Any]] = (
        dict(raw_spec) if isinstance(raw_spec, dict) and raw_spec else None
    )

    is_plan_execute = bool(source_cfg.get("plan_execute"))
    if not is_plan_execute and isinstance(custom_agent_spec, dict):
        builtin = custom_agent_spec.get("builtinAgent")
        default_agent = builtin.get("defaultAgent") if isinstance(builtin, dict) else None
        if isinstance(default_agent, dict) and default_agent.get("planExecute") is True:
            is_plan_execute = True

    fallback_model_name = str(source_cfg.get("fallback_model_name") or "").strip()

    user_config = source_cfg.get("user_config")
    cascade_config: Optional[Dict[str, Any]] = None
    if isinstance(user_config, dict):
        compact_cc: Dict[str, Any] = {}
        raw_pc = user_config.get("plannerConfig")
        compact_pc: Dict[str, Any] = {}
        if isinstance(raw_pc, dict):
            for key in (
                "planModel",
                "planExecuteConfig",
                "requestedModel",
                "toolConfig",
                "useAiCredits",
                "supportsLatexRendering",
            ):
                if key in raw_pc and raw_pc[key] is not None:
                    compact_pc[key] = raw_pc[key]
        if is_plan_execute:
            raw_pm = str(compact_pc.get("planModel") or "").strip()
            if not raw_pm:
                raw_pm = fallback_model_name or "pro"
            compact_pc["planModel"] = normalize_plan_execute_model_enum(
                raw_pm,
                fallback_plan_model=fallback_model_name,
            )
        if compact_pc:
            compact_cc["plannerConfig"] = compact_pc
        if isinstance(user_config.get("executorConfig"), dict):
            compact_cc["executorConfig"] = user_config["executorConfig"]
        if compact_cc:
            raw_chc = user_config.get("conversationHistoryConfig")
            compact_cc["conversationHistoryConfig"] = dict(raw_chc) if isinstance(raw_chc, dict) else {}
            cascade_config = compact_cc
    elif is_plan_execute:
        raw_pm = str(source_cfg.get("plan_model") or "").strip() or fallback_model_name or "pro"
        resolved_pm = normalize_plan_execute_model_enum(
            raw_pm,
            fallback_plan_model=fallback_model_name,
        )
        cascade_config = {
            "plannerConfig": {"planModel": resolved_pm},
            "conversationHistoryConfig": {},
        }

    return custom_agent_spec, cascade_config


def _normalize_model_key(raw: str) -> str:
    """忽略大小写、空格、括号与分隔符，生成用于模型匹配的规范键。"""
    return re.sub(r"[^a-z0-9]+", "", str(raw or "").strip().lower())


def _model_short_alias_keys(model_id: str, label: str) -> List[str]:
    """为动态模型项派生短别名（如 Gemini Neon (High) -> neonhigh）。"""
    keys: List[str] = []
    for raw in (model_id, label):
        nk = _normalize_model_key(raw)
        if not nk:
            continue
        keys.append(nk)
        for prefix in ("gemini4", "geminipro", "gemini"):
            if nk.startswith(prefix) and len(nk) > len(prefix):
                keys.append(nk[len(prefix):])
    return keys


def resolve_worker_model_spec(
    raw_model: Optional[str] = None,
    profile: Optional[Dict[str, Any]] = None,
    model_configs: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """解析员工模型配置：inherit 或精确单模型枚举/ID/标签，无法识别时抛 ValueError 拒绝盲发。"""
    candidate = str(raw_model or "").strip()
    if not candidate and isinstance(profile, dict):
        candidate = str(profile.get("default_worker_model") or "").strip()
    if not candidate:
        candidate = DEFAULT_WORKER_MODEL

    if candidate.lower() == "inherit":
        return {"mode": "inherit"}

    norm_target = _normalize_model_key(candidate)
    if not norm_target:
        raise ValueError(f"无法识别的员工模型: {candidate!r}")

    configs: Optional[List[Dict[str, Any]]] = model_configs
    if configs is None:
        resp = call_language_server_service("GetCascadeModelConfigData", {}, timeout=8)
        if isinstance(resp, dict) and "error" not in resp and isinstance(resp.get("clientModelConfigs"), list):
            configs = resp["clientModelConfigs"]
        else:
            configs = []

    # 1) 优先动态匹配 GetCascadeModelConfigData
    if configs:
        # 第一轮：精确匹配 modelOrAlias.model / modelId / label
        for entry in configs:
            if not isinstance(entry, dict):
                continue
            moa = entry.get("modelOrAlias")
            enum_val = str(moa.get("model") or "").strip() if isinstance(moa, dict) else ""
            if not enum_val:
                continue
            mid = str(entry.get("modelId") or "").strip()
            lbl = str(entry.get("label") or "").strip()
            exact_keys = {_normalize_model_key(v) for v in (enum_val, mid, lbl) if v}
            if norm_target in exact_keys:
                return {
                    "mode": "single",
                    "enum": enum_val,
                    "model_id": mid or candidate,
                    "label": lbl or mid or enum_val,
                }
        # 第二轮：匹配派生短别名（如 helium-high / neon-high）
        for entry in configs:
            if not isinstance(entry, dict):
                continue
            moa = entry.get("modelOrAlias")
            enum_val = str(moa.get("model") or "").strip() if isinstance(moa, dict) else ""
            if not enum_val:
                continue
            mid = str(entry.get("modelId") or "").strip()
            lbl = str(entry.get("label") or "").strip()
            alias_keys = set(_model_short_alias_keys(mid, lbl))
            if norm_target in alias_keys:
                return {
                    "mode": "single",
                    "enum": enum_val,
                    "model_id": mid or candidate,
                    "label": lbl or mid or enum_val,
                }

    # 2) 动态不可用或未命中时回退静态兜底表
    for spec in STATIC_MODEL_SPECS:
        keys = {
            _normalize_model_key(spec["enum"]),
            _normalize_model_key(spec["model_id"]),
            _normalize_model_key(spec["label"]),
            *(_normalize_model_key(a) for a in spec.get("aliases") or ()),
        }
        if norm_target in keys:
            return {
                "mode": "single",
                "enum": spec["enum"],
                "model_id": spec["model_id"],
                "label": spec["label"],
            }

    raise ValueError(f"无法识别的员工模型: {candidate}（请检查模型名、modelId、枚举，或使用 inherit 继承控制台）")


def build_single_model_cascade_config(
    model_enum: str,
    base_source_cfg: Optional[Dict[str, Any]] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """构造纯单模型直跑的 (customAgentSpec, cascadeConfig)，强制剥离双模型字段并安全复用非模型选项。"""
    enum_val = str(model_enum or "").strip()
    if not enum_val:
        raise ValueError("model_enum 不能为空")

    custom_agent_spec: Dict[str, Any] = {"surface": "AGENT_SURFACE_HUB"}
    raw_spec = base_source_cfg.get("user_agent_spec") if isinstance(base_source_cfg, dict) else None
    if isinstance(raw_spec, dict) and raw_spec:
        spec_copy = copy.deepcopy(raw_spec)
        builtin = spec_copy.get("builtinAgent")
        if isinstance(builtin, dict):
            default_agent = builtin.get("defaultAgent")
            if isinstance(default_agent, dict):
                default_agent.pop("planExecute", None)
                if not default_agent:
                    builtin.pop("defaultAgent", None)
            if not builtin:
                spec_copy.pop("builtinAgent", None)
        spec_copy.setdefault("surface", "AGENT_SURFACE_HUB")
        custom_agent_spec = spec_copy

    planner_cfg: Dict[str, Any] = {}
    executor_cfg: Dict[str, Any] = {"useCoreDirect": True}
    history_cfg: Dict[str, Any] = {}

    raw_user_cfg = base_source_cfg.get("user_config") if isinstance(base_source_cfg, dict) else None
    if isinstance(raw_user_cfg, dict):
        raw_pc = raw_user_cfg.get("plannerConfig")
        if isinstance(raw_pc, dict):
            for key in ("toolConfig", "useAiCredits", "supportsLatexRendering"):
                if key in raw_pc and raw_pc[key] is not None:
                    planner_cfg[key] = copy.deepcopy(raw_pc[key])
        if isinstance(raw_user_cfg.get("executorConfig"), dict) and raw_user_cfg["executorConfig"]:
            executor_cfg = copy.deepcopy(raw_user_cfg["executorConfig"])
        if isinstance(raw_user_cfg.get("conversationHistoryConfig"), dict):
            history_cfg = copy.deepcopy(raw_user_cfg["conversationHistoryConfig"])

    # 强制移除双模型及请求模型字段，只设置实际生效的 planModel
    planner_cfg.pop("planExecuteConfig", None)
    planner_cfg.pop("requestedModel", None)
    planner_cfg["planModel"] = enum_val

    cascade_config: Dict[str, Any] = {
        "plannerConfig": planner_cfg,
        "executorConfig": executor_cfg,
        "conversationHistoryConfig": history_cfg,
    }
    return custom_agent_spec, cascade_config


def send_message_to_conversation(
    conv_id: str,
    text: str,
    custom_agent_spec: Optional[Dict[str, Any]] = None,
    cascade_config: Optional[Dict[str, Any]] = None,
    timeout: int = 15,
) -> Dict[str, Any]:
    if not conv_id:
        return {"ok": False, "error": "empty conversation_id"}
    msg_body: Dict[str, Any] = {
        "cascadeId": conv_id,
        "items": [{"text": text}],
    }
    if custom_agent_spec:
        msg_body["customAgentSpec"] = custom_agent_spec
    if cascade_config:
        msg_body["cascadeConfig"] = cascade_config
    resp = call_language_server_service("SendUserCascadeMessage", msg_body, timeout=timeout)
    if "error" in resp:
        return {"ok": False, "error": resp["error"], "detail": resp.get("detail", "")}
    return {"ok": True, "response": resp}


def create_conversation_and_send(
    workspace_uris: List[str],
    project_id: str,
    environment_id: str,
    title: str,
    tags: List[str],
    prompt_text: str,
    plan_execute: bool = False,
    custom_agent_spec: Optional[Dict[str, Any]] = None,
    cascade_config: Optional[Dict[str, Any]] = None,
    pinned: bool = False,
    fallback_model: str = "pro",
) -> Dict[str, Any]:
    """优先走 StartCascade 保留完整双模型配置，失败时回退 CreateConversation。"""
    warnings: List[str] = []
    start_body: Dict[str, Any] = {
        "source": "CORTEX_TRAJECTORY_SOURCE_INTERACTIVE_CASCADE",
        "trajectoryType": "CORTEX_TRAJECTORY_TYPE_CASCADE",
    }
    if workspace_uris:
        start_body["workspaceUris"] = workspace_uris
    if project_id:
        proj_env: Dict[str, Any] = {"projectId": project_id}
        if environment_id:
            proj_env["environmentId"] = environment_id
        start_body["projectEnvConfig"] = proj_env
    if tags:
        start_body["tags"] = tags

    start_resp = call_language_server_service("StartCascade", start_body, timeout=15)
    new_id = str(start_resp.get("cascadeId") or "").strip() if isinstance(start_resp, dict) else ""

    if "error" not in start_resp and new_id:
        ann_body: Dict[str, Any] = {}
        if title:
            ann_body["title"] = title
        if tags:
            ann_body["tags"] = tags
        if plan_execute:
            ann_body["planExecute"] = True
        if pinned:
            ann_body["pinned"] = True
        if ann_body:
            ann_resp = call_language_server_service(
                "UpdateConversationAnnotations",
                {"cascadeId": new_id, "mergeAnnotations": True, "annotations": ann_body},
                timeout=10,
            )
            if "error" in ann_resp:
                warnings.append(f"UpdateConversationAnnotations 失败: {ann_resp['error']}")

        if pinned:
            pin_resp = update_conversation_annotations(new_id, pinned=True, title=title or None, tags=tags or None)
            if "error" in pin_resp:
                warnings.append(f"UpdateConversation(pinned) 失败: {pin_resp['error']}")

        prompt_sent = False
        if prompt_text:
            send_res = send_message_to_conversation(
                new_id,
                prompt_text,
                custom_agent_spec=custom_agent_spec,
                cascade_config=cascade_config,
            )
            if not send_res.get("ok"):
                return {
                    "ok": False,
                    "new_conversation_id": new_id,
                    "step": "SendUserCascadeMessage",
                    "error": send_res.get("error", ""),
                    "detail": send_res.get("detail", ""),
                    "warnings": warnings,
                }
            prompt_sent = True

        out: Dict[str, Any] = {
            "ok": True,
            "new_conversation_id": new_id,
            "title": title,
            "prompt_sent": prompt_sent,
            "via": "StartCascade",
            "pinned": pinned,
        }
        if warnings:
            out["warnings"] = warnings
        return out

    if isinstance(start_resp, dict) and "error" in start_resp:
        warnings.append(f"StartCascade 失败已回退 CreateConversation: {start_resp['error']}")

    fb_payload: Dict[str, Any] = {"model": fallback_model or "pro"}
    if title:
        fb_payload["title"] = title
    if project_id:
        fb_payload["projectId"] = project_id
        if environment_id:
            fb_payload["environmentId"] = environment_id
    if tags:
        fb_payload["tags"] = tags
    if prompt_text:
        fb_payload["prompt"] = [{"text": prompt_text}]

    fb_resp = call_conversation_service("CreateConversation", fb_payload, timeout=15)
    if "error" in fb_resp:
        return {
            "ok": False,
            "step": "CreateConversation",
            "error": fb_resp["error"],
            "detail": fb_resp.get("detail", ""),
            "warnings": warnings,
        }
    conv_obj = extract_conversation_obj(fb_resp)
    fb_id = str(conv_obj.get("id") or "").strip()
    if not fb_id:
        return {
            "ok": False,
            "step": "CreateConversation",
            "error": "missing conversation id",
            "warnings": warnings,
        }
    if pinned:
        pin_resp = update_conversation_annotations(fb_id, pinned=True)
        if "error" in pin_resp:
            warnings.append(f"UpdateConversation(pinned) 失败: {pin_resp['error']}")

    out_fb: Dict[str, Any] = {
        "ok": True,
        "new_conversation_id": fb_id,
        "title": title,
        "prompt_sent": bool(prompt_text),
        "via": "CreateConversation",
        "pinned": pinned,
    }
    if warnings:
        out_fb["warnings"] = warnings
    return out_fb


# ==============================================================================
# Transcript 解析、Profile 加载、活状态探测、上下文健康度 & Watchdog 诊断
# ==============================================================================


def find_transcript_path(brain_root: str, conv_id: str) -> Optional[str]:
    if not conv_id:
        return None
    logs_dir = os.path.join(brain_root, conv_id, ".system_generated", "logs")
    for fn in ("transcript_full.jsonl", "transcript.jsonl"):
        candidate = os.path.join(logs_dir, fn)
        if os.path.isfile(candidate):
            return candidate
    return None


def load_transcript(transcript_path: Optional[str]) -> Tuple[List[Dict[str, Any]], int]:
    if not transcript_path or not os.path.isfile(transcript_path):
        return [], -1
    events: List[Dict[str, Any]] = []
    max_step = -1
    try:
        with open(transcript_path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if not isinstance(obj, dict):
                    continue
                step_idx = obj.get("step_index")
                if isinstance(step_idx, int) and step_idx > max_step:
                    max_step = step_idx
                events.append(obj)
    except OSError:
        return events, max_step
    return events, max_step


def load_profile(app_data_dir: str) -> Optional[Dict[str, Any]]:
    """优先读取 project-console-profile.json，缺失时静默兜底 side-leader-profile.json。"""
    base = os.path.normpath(app_data_dir)
    for fn in (PROFILE_FILENAME, FALLBACK_PROFILE_FILENAME):
        fp = os.path.join(base, fn)
        if not os.path.isfile(fp):
            continue
        try:
            with open(fp, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                return data
        except Exception:
            continue
    return None


def resolve_model_threshold(
    profile: Optional[Dict[str, Any]],
    model_name: str = "",
    explicit_threshold: Optional[int] = None,
) -> int:
    if isinstance(explicit_threshold, int) and explicit_threshold > 0:
        return explicit_threshold
    if isinstance(profile, dict):
        model_map = profile.get("model_compaction_thresholds")
        if isinstance(model_map, dict) and model_name:
            entry = model_map.get(model_name)
            if isinstance(entry, dict) and isinstance(entry.get("threshold"), int) and entry["threshold"] > 0:
                return entry["threshold"]
            if isinstance(entry, int) and entry > 0:
                return entry
        default_t = profile.get("default_compaction_threshold")
        if isinstance(default_t, int) and default_t > 0:
            return default_t
    return DEFAULT_COMPACTION_THRESHOLD


def extract_reply_text(obj: Dict[str, Any]) -> str:
    for key in ("content", "text", "response"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def get_latest_assistant_reply(events: List[Dict[str, Any]], limit: int = 800) -> str:
    for obj in reversed(events):
        if obj.get("type") == "PLANNER_RESPONSE":
            txt = extract_reply_text(obj)
            if txt:
                return truncate_text(txt, limit)
    return ""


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


def get_event_context_tokens(obj: Dict[str, Any]) -> int:
    total = 0
    for key in ("input_tokens", "cache_read_tokens"):
        val = obj.get(key)
        if val is None or isinstance(val, bool):
            continue
        try:
            total += int(val)
        except (TypeError, ValueError):
            continue
    return max(0, total)


def strip_generic_header(content: str) -> str:
    lines = content.splitlines()
    return "\n".join(ln for ln in lines if not ln.startswith(("Created At:", "Completed At:"))).strip()


def clean_false_positive_text(text: str) -> str:
    if not text:
        return ""
    cleaned = re.sub(r'"[A-Za-z0-9_]*blocked[A-Za-z0-9_]*"\s*:\s*false\b', "", text, flags=re.IGNORECASE)
    cleaned = re.sub(r'\b[A-Za-z0-9_]*blocked[A-Za-z0-9_]*\s*[:=]\s*false\b', "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r'"[A-Za-z0-9_]*captcha[A-Za-z0-9_]*"\s*:\s*false\b', "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r'\b[A-Za-z0-9_]*captcha[A-Za-z0-9_]*\s*[:=]\s*false\b', "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(
        r"(?:未|无|没有|无需|免|非|不|零)(?:触发|检测到|出现|遇到|存在|需要|命中)?(?:任何)?(?:风控|验证码|滑块|扫码|登录|阻塞|拦截|审批|人工介入)",
        "",
        cleaned,
    )
    return cleaned


def is_transient_api_error(obj: Dict[str, Any]) -> bool:
    if not isinstance(obj, dict):
        return False
    combined = f"{obj.get('error') or ''} {obj.get('content') or ''}".lower()
    if not combined.strip():
        return False
    return any(marker in combined for marker in TRANSIENT_API_ERROR_MARKERS)


def is_generic_error_signal(obj: Dict[str, Any]) -> bool:
    if obj.get("error"):
        return True
    content = str(obj.get("content") or "").strip()
    if not content:
        return False
    body = strip_generic_header(content)
    if not body:
        return False
    if body.startswith(("Showing lines ", "Applied ", "Made ", "Successfully wrote")):
        return False
    raw_low = body.lower()
    if "command exited with code" in raw_low and "command exited with code 0" not in raw_low:
        return True
    if "command exited with code 0" in raw_low:
        strong_errors = (
            "traceback (most recent call last)",
            "syntaxerror:",
            "typeerror:",
            "valueerror:",
            "filenotfounderror:",
            "modulenotfounderror:",
            "timeoutexpired",
            "connection refused",
            '"blocked": true',
            '"status": "blocked"',
        )
        return any(k in raw_low for k in strong_errors)
    low = clean_false_positive_text(body).lower()
    direct_markers = (
        "traceback (most recent call last)",
        "error:",
        "exception:",
        "failed to ",
        "tool call failed",
        "blocked",
        "风控",
        "超时",
        "被拒绝",
    )
    return any(k in low for k in direct_markers)


def detect_stateful_tools_in_calls(
    tool_calls: List[Dict[str, Any]],
    extra_tools: Optional[List[str]] = None,
) -> List[str]:
    """检测工具调用序列中是否涉及独占浏览器、SSH、Docker 或后台常驻进程等外部活状态。"""
    found: List[str] = []
    seen = set()

    def _add(tag: str) -> None:
        if tag and tag not in seen:
            seen.add(tag)
            found.append(tag)

    custom_terms = [str(x).strip().lower() for x in (extra_tools or []) if str(x).strip()]
    for tc in tool_calls:
        if not isinstance(tc, dict):
            continue
        name = str(tc.get("name") or "").strip()
        args = parse_tool_args(tc.get("args"))
        if name == "run_command" and args.get("IsDaemon") is True:
            _add("daemon-process")
        combined = f"{name} {json.dumps(args, ensure_ascii=False)}".lower()
        for tag, keywords in BUILTIN_STATEFUL_TOOLS:
            if any(kw in combined for kw in keywords):
                _add(tag)
        for term in custom_terms:
            if term in combined:
                _add(term)
    return found


def analyze_context_health(
    events: List[Dict[str, Any]],
    conv_dir: str = "",
    app_data_dir: Optional[str] = None,
    threshold: Optional[int] = None,
    profile: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """精细评估上下文健康度、增速/剩余调用次数、污染度、压缩适宜性与外部活状态。"""
    eff_app_data = app_data_dir or get_app_data_dir()
    eff_profile = profile if isinstance(profile, dict) else load_profile(eff_app_data)

    checkpoint_indices: List[int] = []
    valid_planner_indices: List[Tuple[int, Dict[str, Any], int]] = []
    max_step = -1
    user_turns_total = 0

    for idx, obj in enumerate(events):
        step_idx = obj.get("step_index")
        if isinstance(step_idx, int) and step_idx > max_step:
            max_step = step_idx
        ev_type = obj.get("type")
        if ev_type == "USER_INPUT":
            user_turns_total += 1
        elif ev_type == "CHECKPOINT":
            checkpoint_indices.append(idx)
        elif ev_type == "PLANNER_RESPONSE":
            tok = get_event_context_tokens(obj)
            if tok > 0:
                valid_planner_indices.append((idx, obj, tok))

    compaction_count = len(checkpoint_indices)
    if checkpoint_indices:
        last_cp_idx = checkpoint_indices[-1]
        cycle_start_idx = last_cp_idx + 1
        cp_step = events[last_cp_idx].get("step_index")
        cycle_start_step = cp_step if isinstance(cp_step, int) else 0
    else:
        cycle_start_idx = 0
        cycle_start_step = 0

    cycle_events = events[cycle_start_idx:]
    cycle_calls = [(i, o, t) for i, o, t in valid_planner_indices if i >= cycle_start_idx]

    if cycle_calls:
        _, latest_obj, current_context_tokens = cycle_calls[-1]
        latest_model = str(latest_obj.get("model") or "")
        peak_context_tokens = max(t for _, _, t in cycle_calls)
    elif compaction_count >= 1:
        cp_obj = events[checkpoint_indices[-1]]
        try:
            current_context_tokens = int(cp_obj.get("output_tokens") or 0)
        except (TypeError, ValueError):
            current_context_tokens = 0
        peak_context_tokens = current_context_tokens
        latest_model = str(valid_planner_indices[-1][1].get("model") or "") if valid_planner_indices else ""
    else:
        latest_model = ""
        current_context_tokens = 0
        peak_context_tokens = 0

    eff_threshold = resolve_model_threshold(eff_profile, latest_model, threshold)
    context_usage_pct = round(current_context_tokens / eff_threshold * 100.0, 1)
    tokens_to_compaction = max(0, eff_threshold - current_context_tokens)

    # 增速与剩余调用估算（严格仅在当前周期内计算，绝不跨 CHECKPOINT）
    recent_calls = cycle_calls[-10:]
    avg_tokens_per_call_recent: Optional[int] = None
    est_calls_to_compaction: Optional[int] = None
    if len(recent_calls) >= 2:
        delta = recent_calls[-1][2] - recent_calls[0][2]
        if delta > 0:
            avg_tokens_per_call_recent = round(delta / (len(recent_calls) - 1))
            if avg_tokens_per_call_recent > 0:
                est_calls_to_compaction = max(0, round(tokens_to_compaction / avg_tokens_per_call_recent))

    recent_window = cycle_events[-60:]
    error_message_count = 0
    transient_api_error_count = 0
    nonzero_exit_count = 0
    generic_error_count = 0

    for obj in recent_window:
        ev_type = obj.get("type")
        if ev_type == "ERROR_MESSAGE":
            if is_transient_api_error(obj):
                transient_api_error_count += 1
            else:
                error_message_count += 1
        elif ev_type == "GENERIC":
            low = str(obj.get("content") or "").lower()
            if "command exited with code" in low and "command exited with code 0" not in low:
                nonzero_exit_count += 1
            elif is_generic_error_signal(obj):
                generic_error_count += 1

    edit_counts: Dict[str, int] = {}
    cycle_tools: List[Dict[str, Any]] = []
    for obj in cycle_events:
        if obj.get("type") == "PLANNER_RESPONSE":
            for tc in (obj.get("tool_calls") or []):
                if isinstance(tc, dict):
                    cycle_tools.append(tc)

    for tc in cycle_tools[-40:]:
        if str(tc.get("name") or "") not in ("edit_file", "write_file"):
            continue
        args = parse_tool_args(tc.get("args"))
        for k in ("Path", "path", "TargetFile"):
            raw_p = args.get(k)
            if isinstance(raw_p, str) and raw_p.strip():
                norm_k = os.path.normcase(raw_p.strip().strip('"'))
                edit_counts[norm_k] = edit_counts.get(norm_k, 0) + 1
                break
    max_file_churn = max(edit_counts.values()) if edit_counts else 0

    profile_churn_raw = eff_profile.get("normal_edit_churn_p90") if isinstance(eff_profile, dict) else None
    profile_churn_baseline = (
        int(profile_churn_raw) if isinstance(profile_churn_raw, int) and profile_churn_raw > 0 else 5
    )
    churn_high_threshold = max(5, profile_churn_baseline)

    extra_stateful = eff_profile.get("stateful_tools") if isinstance(eff_profile, dict) else None
    recent_stateful_tools = detect_stateful_tools_in_calls(
        cycle_tools,
        extra_tools=extra_stateful if isinstance(extra_stateful, list) else None,
    )

    pollution_score = min(
        100,
        error_message_count * 25
        + nonzero_exit_count * 10
        + generic_error_count * 5
        + max(0, max_file_churn - 2) * 8,
    )
    if (
        error_message_count >= 2
        or nonzero_exit_count >= 5
        or pollution_score >= 50
        or (generic_error_count >= 8 and max_file_churn >= 4)
    ):
        pollution_level = "HIGH"
    elif (
        error_message_count >= 1
        or nonzero_exit_count >= 3
        or generic_error_count >= 5
        or max_file_churn >= churn_high_threshold
        or pollution_score >= 25
    ):
        pollution_level = "MEDIUM"
    else:
        pollution_level = "LOW"

    reasons: List[str] = []
    if compaction_count >= 2:
        reasons.append(f"已自动压缩 {compaction_count} 次，早期约束易失真")
    elif compaction_count == 1:
        reasons.append("已自动压缩过 1 次")

    if context_usage_pct >= 80.0:
        reasons.append(f"上下文占用 {context_usage_pct}%，逼近压缩上限")
    elif context_usage_pct >= 70.0:
        reasons.append(f"上下文占用 {context_usage_pct}%，进入预警区间")

    if pollution_level == "HIGH":
        reasons.append(f"近期污染高（错误={error_message_count}，非0退出={nonzero_exit_count}，重复改文件最高{max_file_churn}次）")
    elif pollution_level == "MEDIUM":
        reasons.append(f"近期存在一定试错噪声（错误={error_message_count}，非0退出={nonzero_exit_count}）")

    if (
        compaction_count >= 2
        or (compaction_count >= 1 and context_usage_pct >= 75.0)
        or (compaction_count >= 1 and pollution_level == "HIGH")
        or context_usage_pct >= 85.0
    ):
        health_level = "CRITICAL"
        compaction_suitability = "UNSUITABLE"
    elif context_usage_pct >= 70.0 or (context_usage_pct >= 60.0 and pollution_level == "HIGH"):
        health_level = "WARN"
        compaction_suitability = "CAUTION"
    elif compaction_count == 1 or pollution_level in ("MEDIUM", "HIGH") or context_usage_pct >= 55.0:
        health_level = "WATCH"
        compaction_suitability = "CAUTION"
    else:
        health_level = "HEALTHY"
        compaction_suitability = "SUITABLE"

    should_rotate = (
        context_usage_pct >= 70.0
        or health_level == "CRITICAL"
        or (compaction_count >= 1 and pollution_level == "HIGH")
    )

    if not reasons:
        reasons.append(f"上下文占用 {context_usage_pct}%，状态清爽")

    return {
        "health_level": health_level,
        "compaction_suitability": compaction_suitability,
        "should_rotate": should_rotate,
        "latest_model": latest_model,
        "current_context_tokens": current_context_tokens,
        "peak_context_tokens": peak_context_tokens,
        "est_compaction_threshold": eff_threshold,
        "context_usage_pct": context_usage_pct,
        "tokens_to_compaction": tokens_to_compaction,
        "avg_tokens_per_call_recent": avg_tokens_per_call_recent,
        "est_calls_to_compaction": est_calls_to_compaction,
        "compaction_count": compaction_count,
        "max_step": max_step,
        "cycle_start_step": cycle_start_step,
        "user_turns_total": user_turns_total,
        "pollution_score": pollution_score,
        "pollution_level": pollution_level,
        "error_message_count_recent": error_message_count,
        "transient_api_error_count_recent": transient_api_error_count,
        "nonzero_exit_count_recent": nonzero_exit_count,
        "max_file_churn": max_file_churn,
        "recent_stateful_tools": recent_stateful_tools,
        "reasons": reasons,
    }


def _strip_analysis_code_and_quotes(text: str) -> str:
    """剥离代码块、行内代码、<plan> 块及引号内字面示例，降低评审报告误报。"""
    if not text:
        return ""
    cleaned = re.sub(r"<plan\b[^>]*>.*?</plan>", " ", text, flags=re.IGNORECASE | re.DOTALL)
    cleaned = re.sub(r"```[\s\S]*?```", " ", cleaned)
    cleaned = re.sub(r"`[^`\n]+`", " ", cleaned)
    cleaned = re.sub(r"[“\"'「『][^”\"'」』\n]{1,40}[”\"'」』]", " ", cleaned)
    return cleaned


def detect_blocking_signals(text: str, strict_planner: bool = False) -> List[str]:
    if not text:
        return []
    prepared = _strip_analysis_code_and_quotes(text) if strict_planner else text
    cleaned = clean_false_positive_text(prepared)
    if not cleaned:
        return []
    patterns = PLANNER_BLOCKING_PATTERNS if strict_planner else BLOCKING_SIGNAL_PATTERNS
    hits: List[str] = []
    for label, pattern in patterns:
        if re.search(pattern, cleaned, flags=re.IGNORECASE):
            hits.append(label)
    return hits


def detect_pending_user_interaction(events: List[Dict[str, Any]]) -> List[str]:
    signals: List[str] = []
    for obj in reversed(events[-15:]):
        ev_type = obj.get("type")
        if ev_type == "USER_INPUT":
            break
        if ev_type == "PLANNER_RESPONSE":
            for tc in (obj.get("tool_calls") or []):
                if isinstance(tc, dict) and str(tc.get("name") or "") == "ask_question":
                    signals.append("ask_question")
            reply = extract_reply_text(obj)
            for sig in detect_blocking_signals(reply, strict_planner=True):
                if sig not in signals:
                    signals.append(sig)
            break
    return signals


READONLY_SHELL_WRITE_PATTERNS: Tuple[Tuple[str, str], ...] = (
    (
        "shell_redirect_write",
        r"(?:^|[^0-9&])>>?\s*(?!/dev/null\b|\$null\b|NUL\b|&\d)[^\s;|&]+",
    ),
    (
        "powershell_file_write",
        r"\b(?:Set-Content|Add-Content|Out-File|New-Item|Remove-Item|Move-Item|Copy-Item|Rename-Item|Clear-Content)\b",
    ),
    (
        "posix_file_write",
        r"(?:^|[;&|]\s*)(?:rm|mv|cp|mkdir|rmdir|touch|chmod|chown|truncate|tee)\b|\b(?:sed|perl)\s+-i\b",
    ),
    (
        "git_write_command",
        r"\bgit\b(?:\s+-C\s+(?:\"[^\"]+\"|\S+))*\s+(?:add|commit|push|merge|rebase|reset|checkout|switch|restore|clean|rm|mv|cherry-pick|revert|stash(?:\s+(?:push|pop|apply|drop|clear))?|tag\s+-[adfs]|branch\s+-[dDmM]|worktree\s+(?:add|remove)|config\s+(?!--get|--list|-l\b))\b",
    ),
)


def detect_readonly_shell_write_warnings(
    events: List[Dict[str, Any]],
    after_step: int = -1,
) -> List[Dict[str, Any]]:
    """启发式扫描只读员工本轮 run_command 中的明显写文件/删文件/Git写操作，提醒控制台复核。"""
    warnings: List[Dict[str, Any]] = []
    for obj in events:
        step = obj.get("step_index")
        if isinstance(step, int) and step <= after_step:
            continue
        if obj.get("type") != "PLANNER_RESPONSE":
            continue
        for tc in (obj.get("tool_calls") or []):
            if not isinstance(tc, dict) or str(tc.get("name") or "") != "run_command":
                continue
            args = parse_tool_args(tc.get("args"))
            cmd = str(args.get("CommandLine") or args.get("command") or "").strip()
            if not cmd:
                continue
            matched_reasons: List[str] = []
            for label, pat in READONLY_SHELL_WRITE_PATTERNS:
                if re.search(pat, cmd, flags=re.IGNORECASE):
                    matched_reasons.append(label)
            if matched_reasons:
                warnings.append({
                    "step_index": step if isinstance(step, int) else -1,
                    "reasons": matched_reasons,
                    "command_preview": truncate_text(re.sub(r"\s+", " ", cmd), 160, compact=True),
                })
    return warnings


def extract_touched_files(events: List[Dict[str, Any]], after_step: int = -1) -> List[str]:
    seen = set()
    files: List[str] = []
    for obj in events:
        step = obj.get("step_index")
        if isinstance(step, int) and step <= after_step:
            continue
        if obj.get("type") != "PLANNER_RESPONSE":
            continue
        for tc in (obj.get("tool_calls") or []):
            if not isinstance(tc, dict):
                continue
            name = str(tc.get("name") or "")
            if name not in ("write_file", "edit_file"):
                continue
            args = parse_tool_args(tc.get("args"))
            for key in ("Path", "path", "TargetFile"):
                p = args.get(key)
                if isinstance(p, str) and p.strip():
                    clean = p.strip().strip('"')
                    norm = os.path.normcase(clean)
                    if norm not in seen:
                        seen.add(norm)
                        files.append(clean)
                    break
    return files


def read_file_tail(path: str, max_bytes: int = 8192, max_lines: int = 20) -> str:
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            if size > max_bytes:
                fh.seek(-max_bytes, os.SEEK_END)
            data = fh.read().decode("utf-8", errors="replace")
        lines = data.splitlines()[-max_lines:]
        return "\n".join(lines).strip()
    except OSError:
        return ""


def _extract_error_text_from_step(step: Dict[str, Any]) -> str:
    candidates: List[Any] = []
    err_msg = step.get("errorMessage")
    if isinstance(err_msg, dict):
        nested = err_msg.get("error")
        if isinstance(nested, dict):
            candidates.extend(
                nested.get(k) for k in ("shortError", "userErrorMessage", "message", "fullError")
            )
        elif isinstance(nested, str):
            candidates.append(nested)
        candidates.extend(
            err_msg.get(k) for k in ("shortError", "userErrorMessage", "message", "fullError")
        )
    elif isinstance(err_msg, str):
        candidates.append(err_msg)

    raw_err = step.get("error")
    if isinstance(raw_err, dict):
        candidates.extend(
            raw_err.get(k) for k in ("shortError", "userErrorMessage", "message", "fullError")
        )
    elif isinstance(raw_err, str):
        candidates.append(raw_err)

    candidates.extend(step.get(k) for k in ("shortError", "userErrorMessage", "message", "fullError"))
    for val in candidates:
        if isinstance(val, str) and val.strip():
            return truncate_text(re.sub(r"\s+", " ", val.strip()), 300, compact=True)
    return ""


def inspect_trajectory_startup_error(conv_id: str, baseline_step: int = -1) -> str:
    """当会话停在空闲且无新 transcript 步骤时，检查轨迹是否存在首步/启动报错。"""
    if not conv_id:
        return ""
    resp = call_language_server_service(
        "GetCascadeTrajectorySteps",
        {"cascadeId": conv_id},
        timeout=8,
    )
    if not isinstance(resp, dict) or "error" in resp:
        return ""
    steps = resp.get("steps")
    if not isinstance(steps, list) or not steps:
        return ""
    for idx in range(len(steps) - 1, -1, -1):
        step = steps[idx]
        if not isinstance(step, dict):
            continue
        if step.get("type") != "CORTEX_STEP_TYPE_ERROR_MESSAGE":
            continue
        step_idx_raw = step.get("stepIndex")
        if not isinstance(step_idx_raw, int):
            step_idx_raw = step.get("step_index")
        eff_idx = step_idx_raw if isinstance(step_idx_raw, int) else idx
        if baseline_step >= 0 and eff_idx <= baseline_step:
            continue
        msg = _extract_error_text_from_step(step)
        if msg:
            return msg
    return ""


def analyze_watchdog(
    events: List[Dict[str, Any]],
    run_state: str,
    baseline_step: int = -1,
    stall_minutes: int = 5,
    conv_dir: str = "",
    now_ts: Optional[float] = None,
    dispatched_at: str = "",
    conv_id: str = "",
) -> Dict[str, Any]:
    now_epoch_val = float(now_ts) if now_ts is not None else now_epoch()
    max_step = -1
    last_event_at = ""
    last_dt: Optional[datetime] = None

    for obj in events:
        s = obj.get("step_index")
        if isinstance(s, int) and s > max_step:
            max_step = s
    for obj in reversed(events):
        ts = str(obj.get("created_at") or "").strip()
        if ts:
            parsed = parse_iso_datetime(ts)
            if parsed is not None:
                last_event_at = ts
                last_dt = parsed
                break

    idle_seconds: Optional[int] = max(0, int(now_epoch_val - last_dt.timestamp())) if last_dt else None

    active_task_idle: Optional[int] = None
    blocking_signals: List[str] = []
    finished_tasks = set()
    for obj in events:
        if obj.get("type") in ("SYSTEM_MESSAGE", "GENERIC"):
            txt = str(obj.get("content") or "")
            for m in re.finditer(r'Task id "[^"]*/([^/"]+)" finished', txt):
                finished_tasks.add(m.group(1))
            for m in re.finditer(r"(task-\d+)[^\n]*finished with result", txt):
                finished_tasks.add(m.group(1))

    tasks_dir = os.path.join(conv_dir, ".system_generated", "tasks") if conv_dir else ""
    if tasks_dir and os.path.isdir(tasks_dir):
        try:
            for fn in os.listdir(tasks_dir):
                fp = os.path.join(tasks_dir, fn)
                if not os.path.isfile(fp):
                    continue
                if os.path.splitext(fn)[0] in finished_tasks:
                    continue
                st = os.stat(fp)
                if st.st_size <= 0:
                    continue
                log_idle = max(0, int(now_epoch_val - st.st_mtime))
                if active_task_idle is None or log_idle < active_task_idle:
                    active_task_idle = log_idle
                tail_txt = read_file_tail(fp)
                for sig in detect_blocking_signals(tail_txt):
                    if sig not in blocking_signals:
                        blocking_signals.append(sig)
        except OSError:
            pass

    for sig in detect_pending_user_interaction(events):
        if sig not in blocking_signals:
            blocking_signals.append(sig)

    active_subagents = 0
    for obj in events:
        if obj.get("type") == "PLANNER_RESPONSE":
            for tc in (obj.get("tool_calls") or []):
                if isinstance(tc, dict) and str(tc.get("name") or "") == "invoke_subagent":
                    active_subagents += 1
        elif obj.get("type") == "SYSTEM_MESSAGE" and active_subagents > 0:
            if "[Message]" in str(obj.get("content") or ""):
                active_subagents = max(0, active_subagents - 1)
    waiting_subagent = active_subagents > 0 and run_state == "RUN_STATE_RUNNING"

    stall_sec = max(1, stall_minutes) * 60
    dispatch_dt = parse_iso_datetime(dispatched_at)
    since_dispatch_sec = max(0, int(now_epoch_val - dispatch_dt.timestamp())) if dispatch_dt else None
    startup_error = ""

    if run_state == "RUN_STATE_IDLE":
        if max_step > baseline_step:
            diagnosis = "IDLE_DONE"
        elif since_dispatch_sec is not None and since_dispatch_sec < UNAWAKENED_GRACE_SECONDS:
            diagnosis = "ACTIVE_RUNNING"
        else:
            if conv_id:
                startup_error = inspect_trajectory_startup_error(conv_id, baseline_step=baseline_step)
            if startup_error:
                diagnosis = "STARTUP_ERROR"
            else:
                diagnosis = "IDLE_NOT_AWAKENED"
    elif run_state == "RUN_STATE_RUNNING":
        if blocking_signals:
            diagnosis = "STALLED_OR_BLOCKED"
        elif active_task_idle is not None and active_task_idle < stall_sec and idle_seconds is not None and idle_seconds >= stall_sec:
            diagnosis = "ACTIVE_BACKGROUND_TASK"
        elif waiting_subagent and idle_seconds is not None and idle_seconds >= stall_sec:
            diagnosis = "WAITING_SUBAGENT"
        elif idle_seconds is not None and idle_seconds >= stall_sec and (active_task_idle is None or active_task_idle >= stall_sec):
            diagnosis = "STALLED_OR_BLOCKED"
        else:
            diagnosis = "ACTIVE_RUNNING"
    elif run_state == "RUN_STATE_CANCELLING":
        diagnosis = "CANCELLING"
    else:
        diagnosis = "UNKNOWN"

    return {
        "diagnosis": diagnosis,
        "startup_error": startup_error,
        "max_step": max_step,
        "last_event_at": last_event_at,
        "idle_seconds": idle_seconds,
        "active_task_log_idle_seconds": active_task_idle,
        "blocking_signals": blocking_signals,
        "latest_reply_preview": get_latest_assistant_reply(events, limit=500),
        "touched_files_recent": extract_touched_files(events, after_step=baseline_step),
    }


# ==============================================================================
# 持久化账本（原子写入）与写锁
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


def acquire_write_lock(company: Dict[str, Any], repo_path: str, worker_id: str) -> Tuple[bool, str]:
    norm = normalize_repo_path(repo_path)
    locks = company.setdefault("write_locks", {})
    existing = locks.get(norm)
    if isinstance(existing, dict):
        holder = str(existing.get("worker_id") or "")
        if holder and holder != worker_id:
            return False, f"主仓写锁已被员工 `{holder}` 占用（自 {existing.get('acquired_at', '')}），请排队等待或改用 --mode worktree 并行隔离"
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


# ==============================================================================
# Git Worktree 与脏区隔离审计
# ==============================================================================


def _run_git(cwd: str, args: List[str], timeout: int = 20) -> Tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except FileNotFoundError:
        return 127, "", "git command not found"
    except subprocess.TimeoutExpired:
        return 124, "", "git command timed out"
    except Exception as exc:
        return 1, "", str(exc)


def create_git_worktree(repo_path: str, worktree_dir: str, branch_name: str) -> Dict[str, Any]:
    repo_abs = os.path.abspath(repo_path)
    wt_abs = os.path.abspath(worktree_dir)
    rc, top_out, top_err = _run_git(repo_abs, ["rev-parse", "--show-toplevel"])
    if rc != 0:
        return {"ok": False, "error": f"目标目录不是有效 Git 仓库: {top_err.strip() or top_out.strip()}"}
    os.makedirs(os.path.dirname(wt_abs), exist_ok=True)
    if os.path.exists(wt_abs):
        return {"ok": False, "error": f"worktree 目标目录已存在: {wt_abs}"}
    rc, out, err = _run_git(repo_abs, ["worktree", "add", "-b", branch_name, wt_abs, "HEAD"], timeout=30)
    if rc != 0:
        return {"ok": False, "error": f"创建 git worktree 失败: {err.strip() or out.strip()}"}
    return {
        "ok": True,
        "repo_path": repo_abs,
        "worktree_path": wt_abs,
        "branch": branch_name,
    }


def remove_git_worktree(repo_path: str, worktree_dir: str, force: bool = False) -> Dict[str, Any]:
    repo_abs = os.path.abspath(repo_path)
    wt_abs = os.path.abspath(worktree_dir)
    args = ["worktree", "remove"]
    if force:
        args.append("--force")
    args.append(wt_abs)
    rc, out, err = _run_git(repo_abs, args, timeout=30)
    if rc != 0:
        return {"ok": False, "error": f"移除 git worktree 失败: {err.strip() or out.strip()}"}
    _run_git(repo_abs, ["worktree", "prune"], timeout=15)
    return {"ok": True, "worktree_path": wt_abs}


def _to_repo_rel_norm(file_path: str, repo_root: str) -> str:
    abs_p = os.path.abspath(os.path.normpath(file_path))
    abs_root = os.path.abspath(os.path.normpath(repo_root))
    try:
        rel = os.path.relpath(abs_p, abs_root)
    except ValueError:
        return os.path.normcase(abs_p.replace("\\", "/"))
    return os.path.normcase(rel.replace("\\", "/"))


def run_git_audit(
    target_dir: str,
    touched_files: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """只读审计目标目录，精准拆分员工触碰改动 / 工作区其他已有改动 / Untracked 新建文件。"""
    if not target_dir or not os.path.isdir(target_dir):
        return {
            "is_git_repo": False,
            "error": f"目录不存在: {target_dir}",
            "dirty": False,
            "changed_count": 0,
            "changed_files": [],
            "worker_touched_changes": [],
            "other_workspace_changes": [],
            "untracked_files": [],
            "diff_stat": "",
        }
    rc_top, top_out, _ = _run_git(target_dir, ["rev-parse", "--show-toplevel"])
    if rc_top != 0:
        return {
            "is_git_repo": False,
            "dir": target_dir,
            "dirty": False,
            "changed_count": 0,
            "changed_files": [],
            "worker_touched_changes": [],
            "other_workspace_changes": [],
            "untracked_files": [],
            "diff_stat": "",
        }
    repo_root = top_out.strip()
    _, branch_out, _ = _run_git(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"])
    _, status_out, _ = _run_git(repo_root, ["-c", "core.quotepath=false", "status", "--porcelain=v1", "-uall"])
    _, stat_out, _ = _run_git(repo_root, ["diff", "--stat"])
    _, staged_stat_out, _ = _run_git(repo_root, ["diff", "--cached", "--stat"])

    touched_norms = {_to_repo_rel_norm(p, repo_root) for p in (touched_files or []) if p}
    changed_files: List[Dict[str, str]] = []
    worker_touched_changes: List[Dict[str, str]] = []
    other_workspace_changes: List[Dict[str, str]] = []
    untracked_files: List[str] = []

    for line in status_out.splitlines():
        if len(line) < 4:
            continue
        raw_code = line[:2]
        code = raw_code.strip() or "?"
        fpath = line[3:].strip()
        if " -> " in fpath:
            fpath = fpath.split(" -> ", 1)[1].strip()
        if len(fpath) >= 2 and fpath[0] == '"' and fpath[-1] == '"':
            fpath = fpath[1:-1]
        entry = {"status": code, "path": fpath}
        changed_files.append(entry)
        if raw_code == "??":
            untracked_files.append(fpath)
        rel_norm = _to_repo_rel_norm(os.path.join(repo_root, fpath), repo_root)
        if touched_files is not None:
            if rel_norm in touched_norms:
                worker_touched_changes.append(entry)
            else:
                other_workspace_changes.append(entry)
        else:
            worker_touched_changes.append(entry)

    combined_stat = "\n".join(s.strip() for s in (stat_out, staged_stat_out) if s.strip())
    return {
        "is_git_repo": True,
        "repo_root": repo_root,
        "branch": branch_out.strip(),
        "dirty": len(changed_files) > 0,
        "changed_count": len(changed_files),
        "changed_files": changed_files,
        "worker_touched_changes": worker_touched_changes,
        "other_workspace_changes": other_workspace_changes,
        "untracked_files": untracked_files,
        "diff_stat": combined_stat,
    }


# ==============================================================================
# 本地历史校准 & 只读增量自迭代体检（继承自 side-leader）
# ==============================================================================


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


def calibrate_from_local_history(
    brain_root: str,
    app_data_dir: str,
    max_conversations: int = 100,
) -> Dict[str, Any]:
    """纯本地只读扫描历史日志，生成匿名校准文件 project-console-profile.json。"""
    model_samples: Dict[str, List[int]] = {}
    all_samples: List[int] = []
    churn_samples: List[int] = []
    stateful_counts: Dict[str, int] = {}
    scanned = 0

    candidates: List[Tuple[float, str, str]] = []
    if os.path.isdir(brain_root):
        try:
            for name in os.listdir(brain_root):
                conv_dir = os.path.join(brain_root, name)
                if not os.path.isdir(conv_dir):
                    continue
                t_path = find_transcript_path(brain_root, name)
                if not t_path:
                    continue
                try:
                    mtime = os.path.getmtime(t_path)
                except OSError:
                    continue
                candidates.append((mtime, name, t_path))
        except OSError:
            pass

    candidates.sort(key=lambda x: x[0], reverse=True)
    if max_conversations and max_conversations > 0:
        candidates = candidates[:max_conversations]

    for _, _, t_path in candidates:
        events, _ = load_transcript(t_path)
        if not events:
            continue
        scanned += 1
        last_tok = 0
        last_model = ""
        edit_counts: Dict[str, int] = {}
        tools_seen: List[Dict[str, Any]] = []

        for obj in events:
            ev_type = obj.get("type")
            if ev_type == "PLANNER_RESPONSE":
                tok = get_event_context_tokens(obj)
                if tok > 0:
                    last_tok = tok
                m = str(obj.get("model") or "").strip()
                if m:
                    last_model = m
                for tc in (obj.get("tool_calls") or []):
                    if not isinstance(tc, dict):
                        continue
                    tools_seen.append(tc)
                    if str(tc.get("name") or "") in ("edit_file", "write_file"):
                        args = parse_tool_args(tc.get("args"))
                        for k in ("Path", "path", "TargetFile"):
                            p = args.get(k)
                            if isinstance(p, str) and p.strip():
                                nk = os.path.normcase(p.strip().strip('"'))
                                edit_counts[nk] = edit_counts.get(nk, 0) + 1
                                break
            elif ev_type == "CHECKPOINT" and last_tok >= 50_000:
                all_samples.append(last_tok)
                if last_model:
                    model_samples.setdefault(last_model, []).append(last_tok)
                last_tok = 0

        if edit_counts:
            churn_samples.append(max(edit_counts.values()))
        for tag in detect_stateful_tools_in_calls(tools_seen):
            stateful_counts[tag] = stateful_counts.get(tag, 0) + 1

    model_thresholds: Dict[str, Dict[str, Any]] = {}
    for m_name, vals in sorted(model_samples.items()):
        med = int(round(statistics.median(vals)))
        model_thresholds[m_name] = {"threshold": med, "samples": len(vals)}

    default_threshold = int(round(statistics.median(all_samples))) if all_samples else DEFAULT_COMPACTION_THRESHOLD
    normal_churn_p90 = 5
    if churn_samples:
        churn_sorted = sorted(churn_samples)
        idx = min(len(churn_sorted) - 1, int(len(churn_sorted) * 0.9))
        normal_churn_p90 = max(5, churn_sorted[idx])

    profile_path = get_profile_path(app_data_dir)
    existing_default_worker_model = ""
    existing_stateful_tools: List[str] = []
    if os.path.isfile(profile_path):
        try:
            with open(profile_path, "r", encoding="utf-8") as fh:
                old_prof = json.load(fh)
            if isinstance(old_prof, dict):
                raw_dwm = old_prof.get("default_worker_model")
                if isinstance(raw_dwm, str) and raw_dwm.strip():
                    existing_default_worker_model = raw_dwm.strip()
                raw_st = old_prof.get("stateful_tools")
                if isinstance(raw_st, list):
                    existing_stateful_tools = [str(x).strip() for x in raw_st if str(x).strip()]
        except Exception:
            pass

    profile: Dict[str, Any] = {
        "schema_version": 1,
        "calibrated_at": now_iso(),
        "scanned_conversations": scanned,
        "default_compaction_threshold": default_threshold,
        "model_compaction_thresholds": model_thresholds,
        "normal_edit_churn_p90": normal_churn_p90,
        "stateful_tool_counts": stateful_counts,
        "stateful_tools": existing_stateful_tools,
    }
    if existing_default_worker_model:
        profile["default_worker_model"] = existing_default_worker_model
    _atomic_write_json(profile_path, profile, prefix=".profile_")
    return {"ok": True, "profile_path": profile_path, "profile": profile}


def _load_evolve_state(app_data_dir: str) -> Dict[str, Any]:
    fp = get_evolve_state_path(app_data_dir)
    if not os.path.isfile(fp):
        return {"schema_version": 1, "last_reviewed_at": "", "reviewed_conversation_ids": []}
    try:
        with open(fp, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            data.setdefault("reviewed_conversation_ids", [])
            return data
    except Exception:
        pass
    return {"schema_version": 1, "last_reviewed_at": "", "reviewed_conversation_ids": []}


def _save_evolve_state(app_data_dir: str, state: Dict[str, Any]) -> str:
    fp = get_evolve_state_path(app_data_dir)
    return _atomic_write_json(fp, state, prefix=".evolve_")


EVOLVE_CORRECTION_PATTERN = re.compile(
    r"(?:不对|搞错了|弄错了|做错了|说错了|改错了|别这样|不要这样|漏改了|漏了|重新做|回错了|发错了|回错|发错|误报了|误报|没改对)"
)
EVOLVE_ALERT_HEADERS: Tuple[str, ...] = ("[未唤醒告警]", "[阻塞/需人工]", "[启动报错]")
EVOLVE_STATE_FAULT_DIAGNOSES: Tuple[str, ...] = ("IDLE_NOT_AWAKENED", "STARTUP_ERROR", "STALLED_OR_BLOCKED")


def analyze_console_evolve(
    brain_root: str,
    app_data_dir: str,
    state_dir: str,
    max_conversations: int = 30,
    include_all: bool = False,
    mark_reviewed: bool = False,
) -> Dict[str, Any]:
    """纯只读增量体检项目控制台与员工历史对话，提取 5 类改进信号。"""
    evo_state = _load_evolve_state(app_data_dir)
    reviewed_ids = set(str(x) for x in evo_state.get("reviewed_conversation_ids") or [])

    # 收集账本内登记的全部控制台/员工对话 ID 与真实故障员工记录
    registered_roles: Dict[str, str] = {}
    state_fault_workers: List[Dict[str, str]] = []
    st = load_state(state_dir)
    for comp_id, comp in (st.get("companies") or {}).items():
        if not isinstance(comp, dict):
            continue
        ceo_id = str(comp.get("ceo_conversation_id") or "")
        if ceo_id:
            registered_roles[ceo_id] = "console"
        for h in (comp.get("ceo_history") or []):
            if isinstance(h, dict) and h.get("conversation_id"):
                registered_roles[str(h["conversation_id"])] = "console"
        for wid, w in (comp.get("workers") or {}).items():
            if not isinstance(w, dict):
                continue
            wcid = str(w.get("conversation_id") or "")
            if wcid:
                registered_roles[wcid] = "worker"
            for wh in (w.get("history") or []):
                if isinstance(wh, dict) and wh.get("conversation_id"):
                    registered_roles[str(wh["conversation_id"])] = "worker"
            w_status = str(w.get("status") or "")
            w_diag = str(w.get("last_diagnosis") or "")
            if w_status == "blocked" or w_diag in EVOLVE_STATE_FAULT_DIAGNOSES:
                fault_id = wcid or f"state:{comp_id}:{wid}"
                detail_parts = [f"项目={comp_id}", f"员工={wid}", f"状态={w_status or 'unknown'}"]
                if w_diag:
                    detail_parts.append(f"诊断={w_diag}")
                if w.get("last_startup_error"):
                    detail_parts.append(f"启动报错={truncate_text(str(w['last_startup_error']), 80, compact=True)}")
                state_fault_workers.append({
                    "conversation_id": fault_id,
                    "role": "worker",
                    "detail": " | ".join(detail_parts),
                })

    candidates: List[Tuple[float, str, str, str]] = []
    if os.path.isdir(brain_root):
        try:
            for cid in os.listdir(brain_root):
                t_path = find_transcript_path(brain_root, cid)
                if not t_path:
                    continue
                role = registered_roles.get(cid, "")
                if not role:
                    evs_head, _ = load_transcript(t_path)
                    for obj in evs_head[:5]:
                        txt = str(obj.get("content") or "")
                        if any(m in txt for m in WORKER_TICKET_MARKERS):
                            role = "worker"
                            break
                        if any(m in txt for m in CONSOLE_SESSION_MARKERS):
                            role = "console"
                            break
                if not role:
                    continue
                try:
                    mtime = os.path.getmtime(t_path)
                except OSError:
                    continue
                candidates.append((mtime, cid, t_path, role))
        except OSError:
            pass

    candidates.sort(key=lambda x: x[0], reverse=True)
    skipped_reviewed = 0
    selected: List[Tuple[float, str, str, str]] = []
    for item in candidates:
        if not include_all and item[1] in reviewed_ids:
            skipped_reviewed += 1
            continue
        selected.append(item)
        if max_conversations > 0 and len(selected) >= max_conversations:
            break

    signals: Dict[str, List[Dict[str, str]]] = {
        "user_corrections": [],
        "jargon_or_boundary": [],
        "blocking_or_unawakened": [],
        "high_watermark_bloat": [],
        "tool_friction": [],
    }
    jargon_words = ("RUN_STATE_IDLE", "RUN_STATE_RUNNING", "StartCascade", "SendUserCascadeMessage", "IDLE_NOT_AWAKENED")

    scanned_ids: List[str] = []
    blocking_recorded_cids = set()
    profile = load_profile(app_data_dir)
    for _, cid, t_path, role in selected:
        events, _ = load_transcript(t_path)
        scanned_ids.append(cid)
        health = analyze_context_health(events, os.path.join(brain_root, cid), app_data_dir, profile=profile)
        if health["should_rotate"]:
            signals["high_watermark_bloat"].append({
                "conversation_id": cid,
                "role": role,
                "detail": f"占用 {health['context_usage_pct']}% / 污染 {health['pollution_level']} / 压缩 {health['compaction_count']} 次",
            })
        if health["nonzero_exit_count_recent"] >= 3 or health["error_message_count_recent"] >= 1:
            signals["tool_friction"].append({
                "conversation_id": cid,
                "role": role,
                "detail": f"非0退出={health['nonzero_exit_count_recent']}, 错误消息={health['error_message_count_recent']}",
            })

        seen_first_user_input = False
        for obj in events:
            ev_type = obj.get("type")
            content = str(obj.get("content") or "")
            if ev_type == "USER_INPUT":
                is_first_ui = not seen_first_user_input
                seen_first_user_input = True
                is_ticket_or_system = (
                    (is_first_ui and any(m in content for m in WORKER_TICKET_MARKERS))
                    or any(m in content for m in WORKER_TICKET_MARKERS)
                    or any(m in content for m in CONSOLE_SESSION_MARKERS)
                )
                # 战报通过 SendUserCascadeMessage 投递给控制台时也可能是 USER_INPUT
                stripped_content = re.sub(r"<plan\b[^>]*>.*?</plan>", "", content, flags=re.IGNORECASE | re.DOTALL)
                if any(h in stripped_content for h in EVOLVE_ALERT_HEADERS):
                    signals["blocking_or_unawakened"].append({
                        "conversation_id": cid,
                        "role": role,
                        "detail": truncate_text(stripped_content.replace("\n", " "), 120, compact=True),
                    })
                    blocking_recorded_cids.add(cid)
                if not is_ticket_or_system and EVOLVE_CORRECTION_PATTERN.search(content):
                    signals["user_corrections"].append({
                        "conversation_id": cid,
                        "role": role,
                        "detail": truncate_text(content.replace("\n", " "), 100, compact=True),
                    })
            elif ev_type == "PLANNER_RESPONSE" and role == "console":
                hit_jargon = [jw for jw in jargon_words if jw in content]
                if hit_jargon:
                    signals["jargon_or_boundary"].append({
                        "conversation_id": cid,
                        "role": role,
                        "detail": f"对外回复疑似出现内部术语: {', '.join(hit_jargon)}",
                    })
            elif ev_type == "SYSTEM_MESSAGE":
                stripped_content = re.sub(r"<plan\b[^>]*>.*?</plan>", "", content, flags=re.IGNORECASE | re.DOTALL)
                if any(h in stripped_content for h in EVOLVE_ALERT_HEADERS):
                    signals["blocking_or_unawakened"].append({
                        "conversation_id": cid,
                        "role": role,
                        "detail": truncate_text(stripped_content.replace("\n", " "), 120, compact=True),
                    })
                    blocking_recorded_cids.add(cid)

    # 补采 state.json 中真实处于 blocked / 未唤醒 / 启动报错的员工（即使尚无 transcript 文件）
    for fault in state_fault_workers:
        fcid = fault["conversation_id"]
        if not include_all and fcid in reviewed_ids:
            continue
        if fcid in blocking_recorded_cids:
            continue
        signals["blocking_or_unawakened"].append(fault)
        blocking_recorded_cids.add(fcid)
        if fcid not in scanned_ids:
            scanned_ids.append(fcid)

    if mark_reviewed and scanned_ids:
        merged = sorted(reviewed_ids.union(scanned_ids))
        evo_state["reviewed_conversation_ids"] = merged
        evo_state["last_reviewed_at"] = now_iso()
        _save_evolve_state(app_data_dir, evo_state)

    return {
        "ok": True,
        "read_only": not mark_reviewed,
        "marked_reviewed": bool(mark_reviewed and scanned_ids),
        "scanned_count": len(scanned_ids),
        "console_count": sum(1 for _, _, _, r in selected if r == "console"),
        "worker_count": sum(1 for _, _, _, r in selected if r == "worker")
        + sum(1 for f in state_fault_workers if f["conversation_id"] in scanned_ids and all(s[1] != f["conversation_id"] for s in selected)),
        "skipped_reviewed_count": skipped_reviewed,
        "signal_counts": {k: len(v) for k, v in signals.items()},
        "signals": {k: v[:10] for k, v in signals.items()},
        "evolve_state_path": get_evolve_state_path(app_data_dir),
    }
