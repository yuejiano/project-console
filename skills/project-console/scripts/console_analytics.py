#!/usr/bin/env python3
"""项目控制台 (Project Console) Transcript 解析、上下文健康评估、看门狗诊断、本地校准与自迭代体检模块。"""

import json
import os
import re
import statistics
import sys
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import console_rpc as _rpc
from console_state import (
    FALLBACK_PROFILE_FILENAME,
    PROFILE_FILENAME,
    _atomic_write_json,
    get_app_data_dir,
    get_brain_root,
    get_company_dir,
    get_evolve_state_path,
    get_profile_path,
    get_state_path,
    get_workers_archive_path,
    load_state,
    now_epoch,
    now_iso,
    parse_iso_datetime,
    parse_tool_args,
    truncate_text,
)


DEFAULT_COMPACTION_THRESHOLD = 500_000
UNAWAKENED_GRACE_SECONDS = 60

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
    (
        "login_qr",
        r"(?:扫码登录|请扫码|扫描二维码|\b(?:scan|login|log\s+in|sign\s+in|auth(?:enticat\w*)?)\b[^\n]{0,30}\bqr\s*code\b|\bqr\s*code\b[^\n]{0,30}\b(?:login|log\s+in|sign\s+in|auth(?:enticat\w*)?|required|expired)\b|请先登录|需要登录|login\s*required|sign\s*in\s*required)",
    ),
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

EVOLVE_CORRECTION_PATTERN = re.compile(
    r"(?:不对|搞错了|弄错了|做错了|说错了|改错了|漏改了|回错了|发错了|回错|发错|误报了|误报|没改对"
    r"|不是让你|我没让你|别(?:自己|乱)(?:改|动|写|删|做|跑|派|发|报)|不要(?:自己|乱)(?:改|动|写|删|做|跑|派|发|报)|按我说的(?:做|改|来|办)"
    r"|在等什么|东西呢"
    r"|没(?:有)?看到.{0,8}(?:在工作|干活|员工(?!\s*(?:报错|异常|错误|日志|记录|权限|字段|信息|数据|账号|配置|列表|状态)))"
    r"|怎么还没(?:有)?(?:动(?!画|效|作|态)|开始|干活|出(?:来|结果|方案|报告|(?=$|[？?！!，,。；;\s]|啊|呢|呀|吧))|给(?:我|出来|个|答复|结果)|完(?:工|成)?(?=$|[？?！!，,。；;\s]|啊|呢|呀|吧)))"
)
EVOLVE_ALERT_HEADERS: Tuple[str, ...] = ("[未唤醒告警]", "[阻塞/需人工]", "[启动报错]")
EVOLVE_STATE_FAULT_DIAGNOSES: Tuple[str, ...] = ("IDLE_NOT_AWAKENED", "STARTUP_ERROR", "STALLED_OR_BLOCKED")

MODEL_ADVICE_INSUFFICIENT = "INSUFFICIENT_DATA"
MODEL_ADVICE_KEEP = "KEEP_CURRENT"
MODEL_ADVICE_DOWNGRADE_HELIUM = "RECOMMEND_DOWNGRADE_HELIUM"
MODEL_ADVICE_DOWNGRADE_NEON = "RECOMMEND_DOWNGRADE_NEON"
MODEL_ADVICE_UPGRADE_NEON = "RECOMMEND_UPGRADE_NEON"
MODEL_ADVICE_MIN_TURNS = 6
MODEL_ADVICE_MIN_HUMAN_TURNS = 1
MODEL_ADVICE_WINDOW_TURNS = 6
MODEL_ADVICE_COOLDOWN_TURNS = 6
AUTO_SWITCH_UPGRADE_COOLDOWN_TURNS = 8
AUTO_SWITCH_UPGRADE_COOLDOWN_MINUTES = 30
AUTO_SWITCH_DOWNGRADE_MIN_CONTEXT_PCT = 35.0
AUTO_SWITCH_DOWNGRADE_LONG_STABLE_TURNS = 10
AUTO_SWITCH_DOWNGRADE_LONG_STABLE_ROUTINE_RATIO = 0.80
RECENT_REWORK_WINDOW_SECONDS = 7200

PROD_STATEFUL_TOOL_TAGS: Tuple[str, ...] = (
    "ssh",
    "docker",
    "ego-browser",
    "playwright",
    "chrome-devtools",
)

ROUTINE_CTL_SUBCOMMANDS: Tuple[str, ...] = (
    "board",
    "check",
    "audit",
    "watch-status",
    "watch-stop",
    "watch-start",
    "archive-worker",
    "cleanup-worktree",
    "model-advice",
    "report-done",
)

COMPLEX_TURN_KEYWORDS_PATTERN = re.compile(
    r"(?:架构|重构|排查|根因|设计|方案|评审|迁移|回滚|并发|安全|故障|权衡|歧义|冲突|升级|降级|拆分|优化|治理|修复|报错|死锁|性能|隔离|bug|rca|refactor|migration)",
    flags=re.IGNORECASE,
)

# 仅在真实命令段开头或明确远程执行中匹配外部活状态，排除 grep/echo/源码编辑等文本误报
_READONLY_TEXT_SEARCH_CMD_RE = re.compile(
    r"^\s*(?:grep|egrep|fgrep|rg|ripgrep|findstr|select-string|sls|echo|write-output|write-host|printf|cat|type|get-content|head|tail|git\s+(?:diff|log|show|status|grep))\b",
    flags=re.IGNORECASE,
)
_REAL_CMD_STATEFUL_PATTERNS: Tuple[Tuple[str, str], ...] = (
    ("ego-browser", r"^\s*(?:&\s*)?(?:[\"'][^\"']*[/\\])?ego-browser(?:\.exe|\.cmd|\.bat)?\b"),
    ("playwright", r"^\s*(?:&\s*)?(?:npx\s+)?(?:[\"'][^\"']*[/\\])?playwright(?:\.exe|\.cmd)?\b"),
    ("chrome-devtools", r"^\s*(?:&\s*)?(?:npx\s+)?(?:chrome-devtools|puppeteer)\b"),
    ("ssh", r"^\s*(?:&\s*)?(?:[\"'][^\"']*[/\\])?(?:ssh|scp|sftp)(?:\.exe)?\s+\S+"),
    ("docker", r"^\s*(?:&\s*)?(?:[\"'][^\"']*[/\\])?(?:docker|docker-compose)(?:\.exe)?\s+\S+"),
)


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
    """优先读取 project-console-profile.json，缺失时静默兜底读取历史兼容配置（legacy alias）。"""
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
            print(
                f"[project-console] 警告：配置文件根节点不是 JSON 对象 ({fp})，已忽略。",
                file=sys.stderr,
            )
        except Exception as exc:
            print(
                f"[project-console] 警告：读取配置文件失败 ({fp}): {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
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


def _split_shell_segments(cmd: str) -> List[str]:
    """引号感知地按 shell 分隔符切分命令段，避免把引号内的正则 `a|b` 误切为独立命令。"""
    if not cmd:
        return []
    segments: List[str] = []
    buf: List[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if ch == "\\" and in_double and i + 1 < n:
            buf.append(ch)
            buf.append(cmd[i + 1])
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
            i += 1
            continue
        if not in_single and not in_double:
            if ch in (";", "\r", "\n", "|"):
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf = []
                if ch == "|" and i + 1 < n and cmd[i + 1] == "|":
                    i += 2
                else:
                    i += 1
                continue
            if ch == "&" and i + 1 < n and cmd[i + 1] == "&":
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf = []
                i += 2
                continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def detect_real_stateful_tools_in_calls(
    tool_calls: List[Dict[str, Any]],
    extra_tools: Optional[List[str]] = None,
) -> List[str]:
    """去噪检测真实外部活状态：仅检查工具调用名与 run_command 真实命令，排除源码/报告文本误报。"""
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
        name_low = name.lower()

        # 1) 工具名本身命中（如 MCP 工具 ego-browser / playwright 等），绝不扫描 write_file/edit_file/read_file 参数正文
        for tag, keywords in BUILTIN_STATEFUL_TOOLS:
            if any(kw.strip() in name_low for kw in keywords):
                _add(tag)
        for term in custom_terms:
            if term in name_low:
                _add(term)

        if name != "run_command":
            continue

        args = parse_tool_args(tc.get("args"))
        if args.get("IsDaemon") is True:
            _add("daemon-process")

        cmd = str(args.get("CommandLine") or args.get("command") or "").strip()
        if not cmd:
            continue

        for seg in _split_shell_segments(cmd):
            if _READONLY_TEXT_SEARCH_CMD_RE.match(seg):
                continue
            for tag, pat in _REAL_CMD_STATEFUL_PATTERNS:
                if re.search(pat, seg, flags=re.IGNORECASE):
                    _add(tag)
            # 远端 SSH 引号内直接调用 docker/docker-compose 也应视作真实 docker 活状态
            if re.search(r"^\s*(?:&\s*)?ssh(?:\.exe)?\s+", seg, flags=re.IGNORECASE):
                if re.search(r"\b(?:docker|docker-compose)\s+(?:ps|logs|exec|restart|up|down|start|stop|compose|inspect)\b", seg, flags=re.IGNORECASE):
                    _add("docker")
            # 仅在非内联脚本纯打印语句里匹配自定义工具名作为命令头
            for term in custom_terms:
                if re.search(rf"^\s*(?:&\s*)?{re.escape(term)}\b", seg, flags=re.IGNORECASE):
                    _add(term)
    return found


def classify_model_family(raw_model: str) -> Tuple[str, str]:
    """将模型枚举/ID/名称归类为 (family, human_label)。"""
    text = str(raw_model or "").strip().lower()
    if not text:
        return "unknown", "当前模型"
    norm = re.sub(r"[^a-z0-9]+", "", text)
    if any(tok in norm for tok in ("neon", "m532", "m533", "m534", "m535", "m537")):
        return "neon", "Gemini Neon"
    if any(tok in norm for tok in ("helium", "m556", "m557", "m558", "m559")):
        return "helium", "Gemini Helium"
    if any(tok in norm for tok in ("carbon", "m427", "m437", "m438", "m667")) or norm == "geminiproorchestrator":
        return "carbon", "Gemini Carbon"
    if any(tok in norm for tok in ("hydrogen", "m525", "m526", "m527", "m528")):
        return "hydrogen", "Gemini Hydrogen"
    return "other", str(raw_model).strip()


def _estimate_peak_concurrency(workers: Dict[str, Any]) -> int:
    """估算排除未唤醒/启动报错废单后的真实并行员工峰值。"""
    intervals: List[Tuple[float, float]] = []
    current_working = 0
    latest_ts = 0.0

    parsed_workers: List[Tuple[Dict[str, Any], Optional[float], Optional[float]]] = []
    for _, w in (workers or {}).items():
        if not isinstance(w, dict):
            continue
        diag = str(w.get("last_diagnosis") or "")
        if diag in ("IDLE_NOT_AWAKENED", "STARTUP_ERROR"):
            continue
        status = str(w.get("status") or "")
        if status == "working":
            current_working += 1

        start_str = str(w.get("dispatched_at") or w.get("created_at") or "").strip()
        start_dt = parse_iso_datetime(start_str)
        start_ts = start_dt.timestamp() if start_dt else None

        end_candidates = [
            str(w.get("accepted_at") or "").strip(),
            str((w.get("last_report") or {}).get("reported_at") or "").strip()
            if isinstance(w.get("last_report"), dict)
            else "",
            str(w.get("updated_at") or "").strip(),
        ]
        end_ts: Optional[float] = None
        for c_str in end_candidates:
            c_dt = parse_iso_datetime(c_str)
            if c_dt is not None:
                end_ts = c_dt.timestamp()
                break

        if start_ts is not None:
            latest_ts = max(latest_ts, start_ts)
        if end_ts is not None:
            latest_ts = max(latest_ts, end_ts)
        parsed_workers.append((w, start_ts, end_ts))

    ref_end = latest_ts if latest_ts > 0 else now_epoch()
    for w, start_ts, end_ts in parsed_workers:
        if start_ts is None:
            continue
        status = str(w.get("status") or "")
        if end_ts is None or (status in ("working", "review", "blocked") and end_ts <= start_ts):
            eff_end = max(start_ts + 1.0, ref_end)
        else:
            eff_end = max(start_ts + 1.0, end_ts)
        intervals.append((start_ts, eff_end))

    if not intervals:
        return current_working

    points: List[Tuple[float, int]] = []
    for s, e in intervals:
        points.append((s, 1))
        points.append((e, -1))
    # 同一时刻先结束再开始，避免串行接力误计为并发 2
    points.sort(key=lambda item: (item[0], item[1]))
    cur = 0
    peak = current_working
    for _, delta in points:
        cur += delta
        if cur > peak:
            peak = cur
    return peak


_CONSOLE_TICKET_PATH_PATTERN = re.compile(
    r"(?:^|/)project-console/companies/[^/]+/(?:(?:tasks|tickets)/[^/]+|(?:handoffs/[^/]+|handoff[^/]*)\.(?:md|txt))$",
    flags=re.IGNORECASE,
)


def _is_console_ticket_write_path(raw_path: Any) -> bool:
    """仅豁免明确位于项目控制台 tasks/、tickets/ 目录或 handoffs/*.{md,txt}、根级 handoff*.{md,txt} 交班摘要的 write_file，严禁放宽任何业务路径。"""
    p = str(raw_path or "").strip().replace("\\", "/")
    if not p:
        return False
    p = re.sub(r"/+", "/", p)
    parts = [seg for seg in p.split("/") if seg]
    if ".." in parts:
        return False
    return bool(_CONSOLE_TICKET_PATH_PATTERN.search(p))


def _is_routine_console_turn(user_text: str, tool_calls: List[Dict[str, Any]]) -> bool:
    """判定单轮控制台交互是否属于常规转发/例行验收。"""
    is_digest = any(m in user_text for m in ("【项目控制台战报】", "【总控台战报】", "【一人公司系统战报】"))
    if not is_digest and COMPLEX_TURN_KEYWORDS_PATTERN.search(user_text):
        return False

    for tc in tool_calls:
        if not isinstance(tc, dict):
            continue
        tname = str(tc.get("name") or "").strip()
        if tname in ("edit_file", "invoke_subagent", "swarm", "ask_question", "send_message"):
            return False
        if tname == "write_file":
            args = parse_tool_args(tc.get("args"))
            target_path = (
                args.get("Path")
                or args.get("path")
                or args.get("TargetFile")
                or args.get("file_path")
                or ""
            )
            if not _is_console_ticket_write_path(target_path):
                return False
            continue
        if tname == "run_command":
            args = parse_tool_args(tc.get("args"))
            cmd = str(args.get("CommandLine") or args.get("command") or "").strip()
            if "console_ctl.py" in cmd:
                m_sub = re.search(
                    r"console_ctl\.py[\"']?(?:\s+--[a-z-]+(?:\s+\S+)?)*\s+([a-z-]+)\b",
                    cmd,
                    flags=re.IGNORECASE,
                )
                if m_sub:
                    subcmd = m_sub.group(1).lower()
                    if subcmd not in ROUTINE_CTL_SUBCOMMANDS:
                        return False
                else:
                    return False
            else:
                # 常规检查外跑其他 shell 命令时保守判为非纯常规轮
                if re.search(r"\b(?:hire|dispatch|rotate-worker|handoff-ceo|git\s+(?:merge|rebase|push|commit|reset))\b", cmd, flags=re.IGNORECASE):
                    return False
    return True


def resolve_auto_model_switch_enabled(
    company: Optional[Dict[str, Any]] = None,
    profile: Optional[Dict[str, Any]] = None,
) -> bool:
    """解析全自动智能切模开关（默认 True 全自动开启）。

    优先级：公司级 auto_model_switch > 本地 profile 的 auto_model_switch > True。
    """
    if isinstance(company, dict) and isinstance(company.get("auto_model_switch"), bool):
        return bool(company["auto_model_switch"])
    if isinstance(profile, dict) and isinstance(profile.get("auto_model_switch"), bool):
        return bool(profile["auto_model_switch"])
    return True


def recommend_console_model(
    company: Dict[str, Any],
    events: Optional[List[Dict[str, Any]]] = None,
    brain_root: Optional[str] = None,
    app_data_dir: Optional[str] = None,
    profile: Optional[Dict[str, Any]] = None,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """纯本地 0 Token 评估控制台大脑模型升降级建议与全自动 ROI 防横跳切模判定。"""
    comp = company if isinstance(company, dict) else {}
    eff_now = float(now_ts) if now_ts is not None else now_epoch()
    eff_app_data = app_data_dir or get_app_data_dir()
    eff_profile = profile if isinstance(profile, dict) else load_profile(eff_app_data)
    eff_brain = brain_root or get_brain_root()

    ceo_id = str(comp.get("ceo_conversation_id") or "").strip()
    if events is None:
        ceo_t_path = find_transcript_path(eff_brain, ceo_id) if ceo_id else None
        ceo_events, _ = load_transcript(ceo_t_path)
    else:
        ceo_events = list(events)

    health = analyze_context_health(
        ceo_events,
        os.path.join(eff_brain, ceo_id) if ceo_id else "",
        app_data_dir=eff_app_data,
        profile=eff_profile,
    )

    # 识别当前控制台模型（优先最近一次 PLANNER_RESPONSE，其次账本字段）
    seen_models = set()
    latest_model = str(health.get("latest_model") or "").strip()
    if not latest_model:
        latest_model = str(comp.get("ceo_model") or comp.get("ceo_model_enum") or "").strip()
    mixed_orchestrator = False
    for ev in ceo_events:
        if ev.get("type") == "PLANNER_RESPONSE":
            m_raw = str(ev.get("model") or "").strip()
            if m_raw:
                seen_models.add(m_raw)
                if "flash-worker" in m_raw.lower():
                    mixed_orchestrator = True
    if len(seen_models) > 1 and any("orchestrator" in m.lower() or "helium" in m.lower() for m in seen_models):
        mixed_orchestrator = True

    model_family, model_label = classify_model_family(latest_model)

    # 按 USER_INPUT 切分轮次（保留每轮起始时间戳用于近 6 轮滑动窗口过滤）
    turns: List[Dict[str, Any]] = []
    cur_turn: Optional[Dict[str, Any]] = None
    for ev in ceo_events:
        ev_type = ev.get("type")
        if ev_type == "USER_INPUT":
            txt = str(ev.get("content") or "")
            if any(m in txt for m in ("【项目控制台交班】", "【总控台交班】", "【一人公司 CEO 接班】")):
                continue
            if cur_turn is not None:
                turns.append(cur_turn)
            is_digest = any(m in txt for m in ("【项目控制台战报】", "【总控台战报】", "【一人公司系统战报】"))
            ev_dt = parse_iso_datetime(str(ev.get("created_at") or "").strip())
            cur_turn = {
                "text": txt,
                "is_human": not is_digest,
                "calls": 0,
                "tool_calls": [],
                "ts": ev_dt.timestamp() if ev_dt is not None else None,
            }
        elif ev_type == "PLANNER_RESPONSE" and cur_turn is not None:
            cur_turn["calls"] += 1
            for tc in (ev.get("tool_calls") or []):
                if isinstance(tc, dict):
                    cur_turn["tool_calls"].append(tc)
    if cur_turn is not None:
        turns.append(cur_turn)

    total_turns = len(turns)
    human_turns = sum(1 for t in turns if t["is_human"])

    # 取最近 6 轮滑动窗口（不足 6 轮取全量）
    window_turns = turns[-MODEL_ADVICE_WINDOW_TURNS:] if total_turns > MODEL_ADVICE_WINDOW_TURNS else turns
    window_size = len(window_turns)
    window_start_ts: Optional[float] = None
    for wt in window_turns:
        if wt.get("ts") is not None:
            window_start_ts = float(wt["ts"])
            break

    routine_turns = 0
    complex_turns = 0
    total_calls = 0
    complex_calls = 0
    user_corrections = 0

    for t in window_turns:
        if t["is_human"] and EVOLVE_CORRECTION_PATTERN.search(t["text"]):
            user_corrections += 1
        t_calls = max(1, int(t["calls"]))
        total_calls += t_calls
        if _is_routine_console_turn(t["text"], t["tool_calls"]):
            routine_turns += 1
        else:
            complex_turns += 1
            complex_calls += t_calls

    routine_ratio = round(routine_turns / window_size, 3) if window_size > 0 else 0.0
    complex_ratio = round(complex_turns / window_size, 3) if window_size > 0 else 0.0
    complex_call_ratio = round(complex_calls / total_calls, 3) if total_calls > 0 else 0.0

    # 按近 6 轮窗口过滤活跃/当前班次员工（跳过已 archived 的前序旧班历史员工），并区分只读例行运维 vs 高危写运维变更
    workers = comp.get("workers") if isinstance(comp.get("workers"), dict) else {}
    relevant_workers: Dict[str, Any] = {}
    all_workers_idle = True
    has_active_workers = False
    for wid, w in workers.items():
        if not isinstance(w, dict):
            continue
        w_status = str(w.get("status") or "")
        if w_status == "archived":
            continue
        if w_status in ("working", "review", "blocked"):
            has_active_workers = True
        if w_status != "idle":
            all_workers_idle = False
        if window_start_ts is not None:
            end_ts: Optional[float] = None
            for c_str in (
                str(w.get("accepted_at") or "").strip(),
                str((w.get("last_report") or {}).get("reported_at") or "").strip()
                if isinstance(w.get("last_report"), dict)
                else "",
                str(w.get("updated_at") or "").strip(),
            ):
                c_dt = parse_iso_datetime(c_str)
                if c_dt is not None:
                    end_ts = c_dt.timestamp()
                    break
            if end_ts is not None and end_ts < window_start_ts and w_status not in ("working", "review", "blocked"):
                continue
        relevant_workers[wid] = w

    extra_stateful = eff_profile.get("stateful_tools") if isinstance(eff_profile, dict) else None
    extra_list = extra_stateful if isinstance(extra_stateful, list) else None
    real_stateful_tags: List[str] = []
    real_stateful_seen = set()
    real_stateful_worker_count = 0
    readonly_stateful_worker_count = 0
    prod_write_worker_count = 0
    rework_total = 0
    rework_max = 0

    def _recent_accepted_rework(w_obj: Dict[str, Any]) -> int:
        try:
            rec_round = int(w_obj.get("last_accepted_rework_round") or 0)
        except (TypeError, ValueError):
            return 0
        if rec_round <= 0:
            return 0
        rec_at_dt = parse_iso_datetime(str(w_obj.get("last_accepted_rework_at") or "").strip())
        if rec_at_dt is None:
            return 0
        age = eff_now - rec_at_dt.timestamp()
        if 0.0 <= age <= float(RECENT_REWORK_WINDOW_SECONDS):
            return rec_round
        return 0

    for wid, w in relevant_workers.items():
        w_rework = int(w.get("rework_round") or 0)
        rec_rework = _recent_accepted_rework(w)
        eff_rework = max(w_rework, rec_rework)
        rework_total += eff_rework
        if eff_rework > rework_max:
            rework_max = eff_rework

        wcid = str(w.get("conversation_id") or "").strip()
        w_tags: List[str] = []
        w_tpath = find_transcript_path(eff_brain, wcid) if wcid else None
        if w_tpath:
            w_evs, _ = load_transcript(w_tpath)
            w_tools: List[Dict[str, Any]] = []
            for wev in w_evs:
                if wev.get("type") == "PLANNER_RESPONSE":
                    for tc in (wev.get("tool_calls") or []):
                        if isinstance(tc, dict):
                            w_tools.append(tc)
            w_tags = detect_real_stateful_tools_in_calls(w_tools, extra_tools=extra_list)
        elif isinstance(w.get("real_stateful_tools"), list):
            w_tags = [str(x).strip() for x in w["real_stateful_tools"] if str(x).strip()]

        prod_hits = [t for t in w_tags if t in PROD_STATEFUL_TOOL_TAGS]
        if prod_hits:
            real_stateful_worker_count += 1
            w_mode = str(w.get("mode") or "readonly")
            if w_mode in ("write-shared", "worktree"):
                prod_write_worker_count += 1
            else:
                readonly_stateful_worker_count += 1
        for t in w_tags:
            if t not in real_stateful_seen:
                real_stateful_seen.add(t)
                real_stateful_tags.append(t)

    for wid, w in workers.items():
        if not isinstance(w, dict):
            continue
        if wid in relevant_workers:
            continue
        if str(w.get("status") or "") == "archived":
            continue
        rec_rework = _recent_accepted_rework(w)
        if rec_rework > 0:
            rework_total += rec_rework
            if rec_rework > rework_max:
                rework_max = rec_rework

    has_real_prod_stateful = any(t in PROD_STATEFUL_TOOL_TAGS for t in real_stateful_tags)
    peak_concurrency = _estimate_peak_concurrency(relevant_workers)
    pollution_level = str(health.get("pollution_level") or "LOW")
    context_usage_pct = float(health.get("context_usage_pct") or 0.0)

    # 高危多线线上运维变更：存在写权限员工操作真实线上环境，且伴随高并发/返工/纠偏/报错波动
    high_risk_prod_ops = bool(
        prod_write_worker_count >= 1
        and (
            peak_concurrency >= 3
            or rework_max >= 2
            or user_corrections >= 1
            or pollution_level != "LOW"
        )
    )
    write_locks = comp.get("write_locks") if isinstance(comp.get("write_locks"), dict) else {}
    has_write_locks = bool(write_locks)
    safe_natural_breakpoint = bool(all_workers_idle and not has_active_workers and not has_write_locks)
    natural_breakpoint = bool(all_workers_idle or context_usage_pct >= AUTO_SWITCH_DOWNGRADE_MIN_CONTEXT_PCT)

    # 切模历史与非对称防横跳冷却（升快降慢）
    last_switch_at = str(comp.get("last_model_switch_at") or "").strip()
    last_switch_from = str(comp.get("last_model_switch_from") or "").strip()
    last_switch_to = str(comp.get("last_model_switch_to") or "").strip()
    last_switch_gen_raw = comp.get("last_model_switch_generation")
    last_switch_gen = int(last_switch_gen_raw) if isinstance(last_switch_gen_raw, int) else None
    model_switch_count = int(comp.get("model_switch_count") or 0)
    current_gen = int(comp.get("ceo_generation") or 1)
    switch_to_family, _ = classify_model_family(last_switch_to)
    switch_elapsed_minutes: Optional[float] = None
    last_switch_dt = parse_iso_datetime(last_switch_at)
    if last_switch_dt is not None:
        switch_elapsed_minutes = round(max(0.0, (eff_now - last_switch_dt.timestamp()) / 60.0), 1)

    in_same_or_recent_switch_gen = last_switch_gen is None or last_switch_gen == current_gen
    allow_carbon = _rpc.resolve_allow_carbon(eff_profile)
    allow_xhigh = _rpc.resolve_allow_xhigh(eff_profile)
    upgrade_cooldown_active = False
    upgrade_cooldown_reason = ""
    if model_family == "neon" and switch_to_family == "neon" and in_same_or_recent_switch_gen:
        turns_too_few = total_turns < AUTO_SWITCH_UPGRADE_COOLDOWN_TURNS
        too_recent_and_light = (
            switch_elapsed_minutes is not None
            and switch_elapsed_minutes < AUTO_SWITCH_UPGRADE_COOLDOWN_MINUTES
            and context_usage_pct < AUTO_SWITCH_DOWNGRADE_MIN_CONTEXT_PCT
        )
        if turns_too_few or too_recent_and_light:
            upgrade_cooldown_active = True
            if turns_too_few:
                upgrade_cooldown_reason = (
                    f"刚升级到高阶仅 {total_turns} 轮（保护期需满 {AUTO_SWITCH_UPGRADE_COOLDOWN_TURNS} 轮），严禁降级横跳"
                )
            else:
                upgrade_cooldown_reason = (
                    f"距上次升模仅 {switch_elapsed_minutes} 分钟（不足 {AUTO_SWITCH_UPGRADE_COOLDOWN_MINUTES} 分钟）"
                    f"且当前水位 {context_usage_pct}% < {AUTO_SWITCH_DOWNGRADE_MIN_CONTEXT_PCT:.0f}%，处于防横跳保护期"
                )

    hard_upgrade_signals: List[str] = []
    if rework_max >= 2:
        hard_upgrade_signals.append(f"存在单任务返工 {rework_max} 轮")
    if high_risk_prod_ops:
        hard_upgrade_signals.append(
            f"高危多线写运维伴随波动（{', '.join(t for t in real_stateful_tags if t in PROD_STATEFUL_TOOL_TAGS)}）"
        )
    if user_corrections >= 2:
        hard_upgrade_signals.append(f"近 {window_size} 轮出现 {user_corrections} 次纠偏")

    metrics: Dict[str, Any] = {
        "total_turns": total_turns,
        "human_turns": human_turns,
        "window_size": window_size,
        "window_turns_limit": MODEL_ADVICE_WINDOW_TURNS,
        "routine_turns": routine_turns,
        "complex_turns": complex_turns,
        "routine_ratio": routine_ratio,
        "complex_ratio": complex_ratio,
        "complex_call_ratio": complex_call_ratio,
        "peak_concurrency": peak_concurrency,
        "real_stateful_tools": real_stateful_tags,
        "real_stateful_worker_count": real_stateful_worker_count,
        "readonly_stateful_worker_count": readonly_stateful_worker_count,
        "prod_write_worker_count": prod_write_worker_count,
        "has_real_prod_stateful": has_real_prod_stateful,
        "high_risk_prod_ops": high_risk_prod_ops,
        "user_corrections": user_corrections,
        "rework_total": rework_total,
        "rework_max": rework_max,
        "pollution_level": pollution_level,
        "health_level": str(health.get("health_level") or "HEALTHY"),
        "context_usage_pct": context_usage_pct,
        "all_workers_idle": all_workers_idle,
        "has_active_workers": has_active_workers,
        "has_write_locks": has_write_locks,
        "safe_natural_breakpoint": safe_natural_breakpoint,
        "natural_breakpoint": natural_breakpoint,
        "switch_elapsed_minutes": switch_elapsed_minutes,
        "upgrade_cooldown_active": upgrade_cooldown_active,
        "avg_tokens_per_call_recent": health.get("avg_tokens_per_call_recent"),
        "mixed_orchestrator": mixed_orchestrator,
        "user_turns_total": int(health.get("user_turns_total") or total_turns),
        "current_model_tier": _rpc.get_model_tier_rank(latest_model),
        "allow_carbon": allow_carbon,
        "allow_xhigh": allow_xhigh,
    }

    verdict = MODEL_ADVICE_KEEP
    recommended_model = ""
    recommended_model_label = ""
    short_label = ""
    reasons: List[str] = []
    advice_text = "目前近 6 轮任务强度与当前控制台模型基本匹配，暂时维持现状即可。"

    if model_family == "carbon" and not allow_carbon:
        # 成本硬封顶止血：默认禁用 Carbon，无论轮次多少立刻预警并建议降回最高满配 Gemini Neon (High)
        verdict = MODEL_ADVICE_DOWNGRADE_NEON
        recommended_model = "neon-high"
        recommended_model_label = "Gemini Neon (High)"
        short_label = "超限降Neon"
        reasons.append("当前控制台运行在默认禁用的 Gemini Carbon（超出最高满配 Neon 成本上限），需立即切回 Gemini Neon (High) 止血")
        advice_text = (
            "当前控制台运行在 Gemini Carbon，已超出最高满配 Neon 成本上限（默认禁用 Carbon 防烧额），"
            "建议立即切回 Gemini Neon (High) 止血。"
        )
    elif _rpc.is_xhigh_model(latest_model) and not allow_xhigh:
        # 成本硬封顶止血：默认禁用 XHigh，建议收敛降回同家族 High
        target_high_id = _rpc.downgrade_xhigh_to_high(latest_model)
        if target_high_id == _rpc.DEFAULT_WORKER_MODEL:
            verdict = MODEL_ADVICE_DOWNGRADE_HELIUM
            recommended_model = "helium-high"
            recommended_model_label = _rpc.DEFAULT_WORKER_MODEL_LABEL
            short_label = "超限降Helium"
        else:
            verdict = MODEL_ADVICE_DOWNGRADE_NEON
            recommended_model = "neon-high" if "neon" in target_high_id else target_high_id
            recommended_model_label = _rpc.HIGH_TIER_WORKER_MODEL_LABEL if "neon" in target_high_id else target_high_id
            short_label = "超限降Neon" if "neon" in target_high_id else "超限降High"
        reasons.append(f"当前控制台运行在默认禁用的 XHigh 档位（{latest_model}），建议立即收敛回 {recommended_model_label} 止血")
        advice_text = (
            f"当前控制台运行在默认禁用的 XHigh 档位（{latest_model}），"
            f"建议立即切回 {recommended_model_label} 止血。"
        )
    elif model_family == "helium" and hard_upgrade_signals and total_turns < MODEL_ADVICE_MIN_TURNS:
        # 升快降慢：刚降级到低阶后只要命中硬升级止损信号，即使不满 6 轮样本也允许打破冷却期立即升级
        verdict = MODEL_ADVICE_UPGRADE_NEON
        recommended_model = "neon-high"
        recommended_model_label = "Gemini Neon (High)"
        short_label = "建议升Neon"
        reasons.extend(hard_upgrade_signals)
        advice_text = (
            "低阶模型出现硬升级止损信号（"
            + "、".join(hard_upgrade_signals[:2])
            + "），已打破冷却期准备立刻自动切回 Neon 止损。"
        )
    elif total_turns < MODEL_ADVICE_MIN_TURNS or human_turns < MODEL_ADVICE_MIN_HUMAN_TURNS:
        verdict = MODEL_ADVICE_INSUFFICIENT
        reasons.append(f"有效轮次仅 {total_turns} 轮（不满 {MODEL_ADVICE_MIN_TURNS} 轮），样本暂不足")
        advice_text = "当前对话轮次还不多，样本不足以给出升降级建议，先维持当前模型即可。"
    elif model_family == "carbon":
        # 仅当 allow_carbon=True 显式开启逃生舱时走到此处：识别为高于 Neon 的顶配规划模型，绝不误报升级到 Neon
        verdict = MODEL_ADVICE_KEEP
        if (
            peak_concurrency >= 3
            or high_risk_prod_ops
            or user_corrections > 0
            or rework_max >= 2
            or pollution_level == "HIGH"
            or routine_ratio < 0.65
        ):
            reasons.append("已显式开启 allow_carbon，当前为 Gemini Carbon（高于 Neon），继续保持")
            advice_text = "已显式开启 allow_carbon，当前控制台运行在 Gemini Carbon（高于 Neon），继续保持即可。"
        else:
            reasons.append("已显式开启 allow_carbon，当前为 Gemini Carbon（高于 Neon），暂维持现状")
            advice_text = "已显式开启 allow_carbon，当前控制台运行在 Gemini Carbon（高于 Neon），暂维持现状即可（如需省额可手动切回 Neon/Helium）。"
    elif model_family == "neon":
        if upgrade_cooldown_active:
            verdict = MODEL_ADVICE_KEEP
            reasons.append(upgrade_cooldown_reason)
            advice_text = "刚升级到高阶不久，处于防横跳保护期内，继续留在 Neon 稳住节奏。"
        elif (
            routine_ratio >= 0.65
            and peak_concurrency <= 2
            and user_corrections == 0
            and rework_max < 2
            and not high_risk_prod_ops
            and pollution_level != "HIGH"
        ):
            verdict = MODEL_ADVICE_DOWNGRADE_HELIUM
            recommended_model = "helium-high"
            recommended_model_label = "Gemini Helium (High)"
            short_label = "试降Helium"
            reasons.append(f"近 {window_size} 轮常规调度/验收占 {round(routine_ratio * 100)}%")
            reasons.append(f"近期并发峰值 {peak_concurrency} 路，无纠偏/多轮返工或高危写运维冲突")
            if readonly_stateful_worker_count > 0:
                reasons.append("仅涉及只读例行排查，不锁死降级")
            advice_text = (
                f"近 {window_size} 轮主要在平稳派单和例行验收（并发最多 {peak_concurrency} 路，无纠偏和高危变更冲突），"
                "切到 Helium 更省额度；后续负载变重或出现纠偏会自动切回 Neon。"
            )
        else:
            verdict = MODEL_ADVICE_KEEP
            if peak_concurrency >= 3:
                reasons.append(f"近期并行员工峰值达 {peak_concurrency} 路")
            if high_risk_prod_ops:
                reasons.append(f"存在高危多线写运维（{', '.join(t for t in real_stateful_tags if t in PROD_STATEFUL_TOOL_TAGS)}）")
            if routine_ratio < 0.65:
                reasons.append(f"近 {window_size} 轮常规占比仅 {round(routine_ratio * 100)}%")
            if user_corrections > 0 or rework_max >= 2 or pollution_level == "HIGH":
                reasons.append(f"近期有纠偏/返工波动（纠偏 {user_corrections} 次、单任务最高返工 {rework_max} 轮）")
            if not reasons:
                reasons.append("当前负荷适中，建议维持 Neon")
            advice_text = "近 6 轮存在多路并行、复杂决策或高危线上变更风险，建议继续留在 Neon 稳住质量。"
    elif model_family == "helium":
        upgrade_reasons: List[str] = []
        if complex_ratio >= 0.45:
            upgrade_reasons.append(f"近 {window_size} 轮复杂决策占 {round(complex_ratio * 100)}%")
        if peak_concurrency >= 3:
            upgrade_reasons.append(f"近期并行员工峰值达 {peak_concurrency} 路")
        if user_corrections >= 2:
            upgrade_reasons.append(f"近 {window_size} 轮出现 {user_corrections} 次纠偏")
        if rework_max >= 2:
            upgrade_reasons.append(f"存在单任务返工 {rework_max} 轮")
        if high_risk_prod_ops:
            upgrade_reasons.append(f"高危多线写运维伴随波动（{', '.join(t for t in real_stateful_tags if t in PROD_STATEFUL_TOOL_TAGS)}）")
        if pollution_level == "HIGH":
            upgrade_reasons.append("近期上下文报错污染偏高")

        if upgrade_reasons:
            verdict = MODEL_ADVICE_UPGRADE_NEON
            recommended_model = "neon-high"
            recommended_model_label = "Gemini Neon (High)"
            short_label = "建议升Neon"
            reasons.extend(upgrade_reasons)
            advice_text = (
                "最近几轮任务复杂度、并行路数或质量风险明显上升（"
                + "、".join(upgrade_reasons[:2])
                + "），将自动新开置顶控制台切回 Neon 稳住拆单与验收质量。"
            )
        else:
            verdict = MODEL_ADVICE_KEEP
            reasons.append(f"近 {window_size} 轮常规调度为主，当前 Helium 表现平稳")
            advice_text = "近 6 轮以例行调度与验收为主、风险可控，继续用 Helium 既省额度又够用。"
    else:
        verdict = MODEL_ADVICE_KEEP
        reasons.append(f"当前模型为 {model_label}，暂维持现状")
        advice_text = f"当前控制台使用 {model_label}，暂未发现需要切换的明确信号。"

    # 拒绝后冷却 6 轮防唠叨（升级告警永远不被降级冷却屏蔽）
    suppressed_by_cooldown = False
    cooldown_remaining_turns = 0
    dismissed_turn_raw = comp.get("model_advice_dismissed_turn")
    current_turn_cursor = int(health.get("user_turns_total") or total_turns)
    if (
        isinstance(dismissed_turn_raw, int)
        and verdict == MODEL_ADVICE_DOWNGRADE_HELIUM
    ):
        elapsed = current_turn_cursor - dismissed_turn_raw
        if 0 <= elapsed < MODEL_ADVICE_COOLDOWN_TURNS:
            suppressed_by_cooldown = True
            cooldown_remaining_turns = MODEL_ADVICE_COOLDOWN_TURNS - elapsed

    # ROI 稳赚门控 + 自动切模决策（默认全自动开启，升快降慢，绝不打断干活）
    auto_switch_enabled = resolve_auto_model_switch_enabled(comp, eff_profile)
    golden_baggage_drop = bool(
        verdict == MODEL_ADVICE_DOWNGRADE_HELIUM
        and context_usage_pct >= AUTO_SWITCH_DOWNGRADE_MIN_CONTEXT_PCT
    )
    long_stable_light = bool(
        verdict == MODEL_ADVICE_DOWNGRADE_HELIUM
        and total_turns >= AUTO_SWITCH_DOWNGRADE_LONG_STABLE_TURNS
        and routine_ratio >= AUTO_SWITCH_DOWNGRADE_LONG_STABLE_ROUTINE_RATIO
        and peak_concurrency <= 1
        and rework_max == 0
        and user_corrections == 0
        and not high_risk_prod_ops
        and pollution_level != "HIGH"
    )
    cooldown_active = bool(upgrade_cooldown_active or suppressed_by_cooldown)
    auto_eligible = False
    auto_action = "none"
    roi_gate_reason = ""

    if not auto_switch_enabled:
        roi_gate_reason = "已关闭自动切模开关（当前为手动模式）"
    elif verdict == MODEL_ADVICE_DOWNGRADE_NEON:
        auto_eligible = True
        auto_action = "downgrade"
        roi_gate_reason = "触发成本封顶止血保护（默认禁用 Carbon），立即切回最高满配 Gemini Neon (High)"
    elif verdict == MODEL_ADVICE_UPGRADE_NEON:
        auto_eligible = True
        auto_action = "upgrade"
        if hard_upgrade_signals:
            roi_gate_reason = f"命中硬升级止损信号（{'、'.join(hard_upgrade_signals[:2])}），打破冷却期立刻升配"
        else:
            roi_gate_reason = f"任务复杂度或并发显著上升（{'、'.join(reasons[:2])}），立即升配止损"
    elif upgrade_cooldown_active:
        roi_gate_reason = upgrade_cooldown_reason
    elif verdict == MODEL_ADVICE_DOWNGRADE_HELIUM:
        if suppressed_by_cooldown:
            roi_gate_reason = f"处于手动暂缓冷却期（剩 {cooldown_remaining_turns} 轮），暂不自动降级"
        elif not safe_natural_breakpoint:
            if has_active_workers:
                roi_gate_reason = "仍有在途员工未收口，不在干活中途自动降级"
            elif has_write_locks:
                roi_gate_reason = "仍有写锁未释放，暂不自动降级"
            else:
                roi_gate_reason = "尚未到达全员空闲自然断点，暂不自动降级"
        elif golden_baggage_drop:
            auto_eligible = True
            auto_action = "downgrade"
            roi_gate_reason = (
                f"命中黄金清包袱点（水位 {context_usage_pct}% ≥ {AUTO_SWITCH_DOWNGRADE_MIN_CONTEXT_PCT:.0f}%，"
                f"全员空闲无写锁，近 {window_size} 轮常规占 {round(routine_ratio * 100)}%）"
            )
        elif long_stable_light:
            auto_eligible = True
            auto_action = "downgrade"
            roi_gate_reason = (
                f"命中长期平稳低负载点（有效 {total_turns} 轮 ≥ {AUTO_SWITCH_DOWNGRADE_LONG_STABLE_TURNS}，"
                f"近 {window_size} 轮常规占 {round(routine_ratio * 100)}% ≥ {round(AUTO_SWITCH_DOWNGRADE_LONG_STABLE_ROUTINE_RATIO * 100)}%，"
                f"并发峰值 {peak_concurrency}，无返工纠偏）"
            )
        else:
            roi_gate_reason = (
                f"未达 ROI 稳赚门控（水位 {context_usage_pct}% < {AUTO_SWITCH_DOWNGRADE_MIN_CONTEXT_PCT:.0f}%，"
                f"且未满足有效 ≥ {AUTO_SWITCH_DOWNGRADE_LONG_STABLE_TURNS} 轮/常规 ≥ {round(AUTO_SWITCH_DOWNGRADE_LONG_STABLE_ROUTINE_RATIO * 100)}%/并发 ≤ 1 的长期平稳条件）"
            )
    else:
        roi_gate_reason = reasons[0] if reasons else "当前模型与任务负荷匹配，维持现状"

    return {
        "company_id": str(comp.get("company_id") or ""),
        "name": str(comp.get("name") or comp.get("company_id") or ""),
        "verdict": verdict,
        "current_model": latest_model,
        "current_model_family": model_family,
        "current_model_label": model_label,
        "recommended_model": recommended_model,
        "recommended_model_label": recommended_model_label,
        "short_label": short_label,
        "natural_breakpoint": natural_breakpoint,
        "safe_natural_breakpoint": safe_natural_breakpoint,
        "suppressed_by_cooldown": suppressed_by_cooldown,
        "cooldown_remaining_turns": cooldown_remaining_turns,
        "cooldown_active": cooldown_active,
        "upgrade_cooldown_active": upgrade_cooldown_active,
        "auto_switch_enabled": auto_switch_enabled,
        "auto_eligible": auto_eligible,
        "auto_action": auto_action,
        "auto_reason": roi_gate_reason,
        "roi_gate_reason": roi_gate_reason,
        "model_switch_count": model_switch_count,
        "last_model_switch_at": last_switch_at,
        "last_model_switch_from": last_switch_from,
        "last_model_switch_to": last_switch_to,
        "reasons": reasons,
        "advice_text": advice_text,
        "metrics": metrics,
    }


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
    recent_stateful_tools = detect_real_stateful_tools_in_calls(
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
    ls_fn = _rpc._resolve_hook("call_language_server_service", _rpc.call_language_server_service)
    resp = ls_fn(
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


_BG_TASK_START_RE = re.compile(
    r"^Tool is running as a background task with task id:[ \t]*(?:[A-Za-z0-9][A-Za-z0-9_.-]*/)?([A-Za-z0-9][A-Za-z0-9_-]*)[ \t\r]*$",
    flags=re.IGNORECASE | re.MULTILINE,
)
_BG_CAPABLE_TOOLS = frozenset(("run_command", "invoke_subagent", "run_workflow", "schedule"))
_BG_TASK_DONE_RE_LIST: Tuple[re.Pattern[str], ...] = (
    re.compile(
        r'Task id "(?:[A-Za-z0-9][A-Za-z0-9_.-]*/)?([A-Za-z0-9][A-Za-z0-9_-]*)"\s+(?:finished|was\s+killed|killed|cancelled|canceled|stopped|terminated)\b',
        flags=re.IGNORECASE,
    ),
    re.compile(
        r"\b(task-\d+)\b[^\n]*(?:finished with result|was\s+killed|cancelled|canceled|terminated)",
        flags=re.IGNORECASE,
    ),
    re.compile(
        r"(?:killed|cancelled|canceled)\s+task[:\s]+\"?(?:[A-Za-z0-9][A-Za-z0-9_.-]*/)?(task-\d+)\"?",
        flags=re.IGNORECASE,
    ),
)
DEFAULT_BG_WAIT_TIMEOUT_SECONDS = 600


def _is_daemon_tool_call(tc: Optional[Dict[str, Any]]) -> bool:
    if not isinstance(tc, dict):
        return False
    if str(tc.get("name") or "") != "run_command":
        return False
    args = parse_tool_args(tc.get("args"))
    return args.get("IsDaemon") is True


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
    started_tasks: Dict[str, Optional[float]] = {}
    old_started_tasks = set()
    daemon_tasks = set()
    pending_tool_calls: List[Dict[str, Any]] = []

    for obj in events:
        ev_type = obj.get("type")
        step_idx = obj.get("step_index")
        is_current_round = not (isinstance(step_idx, int) and baseline_step >= 0 and step_idx <= baseline_step)

        if ev_type == "USER_INPUT":
            pending_tool_calls = []
        elif ev_type == "PLANNER_RESPONSE":
            tcs = obj.get("tool_calls") or []
            pending_tool_calls = [tc for tc in tcs if isinstance(tc, dict)]
        elif ev_type in ("SYSTEM_MESSAGE", "GENERIC"):
            matched_tc: Optional[Dict[str, Any]] = None
            if ev_type == "GENERIC" and pending_tool_calls:
                matched_tc = pending_tool_calls.pop(0)
            txt = str(obj.get("content") or "")
            if txt:
                for pat in _BG_TASK_DONE_RE_LIST:
                    for m in pat.finditer(txt):
                        finished_tasks.add(m.group(1))
                if ev_type == "GENERIC":
                    tc_name = str(matched_tc.get("name") or "") if matched_tc else ""
                    if (not tc_name or tc_name in _BG_CAPABLE_TOOLS) and "command exited with code" not in txt.lower():
                        body_head = strip_generic_header(txt)
                        m_start = _BG_TASK_START_RE.match(body_head)
                        if m_start:
                            tid = m_start.group(1).strip()
                            if tid:
                                if _is_daemon_tool_call(matched_tc):
                                    daemon_tasks.add(tid)
                                if is_current_round:
                                    ev_dt = parse_iso_datetime(str(obj.get("created_at") or "").strip())
                                    started_tasks[tid] = ev_dt.timestamp() if ev_dt is not None else None
                                else:
                                    old_started_tasks.add(tid)

    tasks_dir = os.path.join(conv_dir, ".system_generated", "tasks") if conv_dir else ""
    task_log_idle_map: Dict[str, int] = {}
    if tasks_dir and os.path.isdir(tasks_dir):
        try:
            for fn in os.listdir(tasks_dir):
                fp = os.path.join(tasks_dir, fn)
                if not os.path.isfile(fp):
                    continue
                tid = os.path.splitext(fn)[0]
                if tid in finished_tasks or tid in daemon_tasks:
                    continue
                if tid in old_started_tasks and tid not in started_tasks:
                    continue
                st = os.stat(fp)
                log_idle = max(0, int(now_epoch_val - st.st_mtime))
                task_log_idle_map[tid] = log_idle
                if st.st_size <= 0:
                    continue
                if active_task_idle is None or log_idle < active_task_idle:
                    active_task_idle = log_idle
                tail_txt = read_file_tail(fp)
                for sig in detect_blocking_signals(tail_txt):
                    if sig not in blocking_signals:
                        blocking_signals.append(sig)
        except OSError:
            pass

    active_background_tasks: List[str] = []
    unresolved_task_idle: Optional[int] = None
    has_unknown_age_bg_task = False
    for tid, start_ts in started_tasks.items():
        if tid in finished_tasks or tid in daemon_tasks:
            continue
        active_background_tasks.append(tid)
        cand_idle: Optional[int] = task_log_idle_map.get(tid)
        if start_ts is not None:
            start_idle = max(0, int(now_epoch_val - start_ts))
            cand_idle = min(cand_idle, start_idle) if cand_idle is not None else start_idle
        if cand_idle is None:
            has_unknown_age_bg_task = True
        elif unresolved_task_idle is None or cand_idle < unresolved_task_idle:
            unresolved_task_idle = cand_idle

    for sig in detect_pending_user_interaction(events):
        if sig not in blocking_signals:
            blocking_signals.append(sig)

    active_subagents = 0
    for obj in events:
        step_idx = obj.get("step_index")
        if isinstance(step_idx, int) and baseline_step >= 0 and step_idx <= baseline_step:
            continue
        if obj.get("type") == "PLANNER_RESPONSE":
            for tc in (obj.get("tool_calls") or []):
                if isinstance(tc, dict) and str(tc.get("name") or "") == "invoke_subagent":
                    active_subagents += 1
        elif obj.get("type") == "SYSTEM_MESSAGE" and active_subagents > 0:
            if "[Message]" in str(obj.get("content") or ""):
                active_subagents = max(0, active_subagents - 1)

    stall_sec = max(1, stall_minutes) * 60
    bg_wait_timeout_sec = max(stall_sec * 2, DEFAULT_BG_WAIT_TIMEOUT_SECONDS)
    has_live_bg_task = bool(active_background_tasks) and (
        has_unknown_age_bg_task
        or unresolved_task_idle is None
        or unresolved_task_idle < bg_wait_timeout_sec
    )
    has_stale_bg_task = bool(active_background_tasks) and not has_live_bg_task
    has_live_subagent = active_subagents > 0 and (idle_seconds is None or idle_seconds < bg_wait_timeout_sec)
    waiting_subagent = active_subagents > 0 and run_state == "RUN_STATE_RUNNING"

    dispatch_dt = parse_iso_datetime(dispatched_at)
    since_dispatch_sec = max(0, int(now_epoch_val - dispatch_dt.timestamp())) if dispatch_dt else None
    startup_error = ""

    if run_state == "RUN_STATE_IDLE":
        if blocking_signals and (active_background_tasks or active_subagents > 0):
            diagnosis = "STALLED_OR_BLOCKED"
        elif has_live_bg_task:
            diagnosis = "ACTIVE_BACKGROUND_TASK"
        elif has_stale_bg_task:
            diagnosis = "STALLED_OR_BLOCKED"
        elif has_live_subagent:
            diagnosis = "WAITING_SUBAGENT"
        elif max_step > baseline_step:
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
        elif has_live_bg_task and idle_seconds is not None and idle_seconds >= stall_sec:
            diagnosis = "ACTIVE_BACKGROUND_TASK"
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
        "active_task_log_idle_seconds": active_task_idle if active_task_idle is not None else unresolved_task_idle,
        "active_background_tasks": active_background_tasks,
        "daemon_tasks": sorted(daemon_tasks),
        "blocking_signals": blocking_signals,
        "latest_reply_preview": get_latest_assistant_reply(events, limit=500),
        "touched_files_recent": extract_touched_files(events, after_step=baseline_step),
    }


# ==============================================================================
# 本地历史校准 & 只读增量自迭代体检
# ==============================================================================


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
        for tag in detect_real_stateful_tools_in_calls(tools_seen):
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
    existing_role_worker_models: Dict[str, str] = {}
    existing_stateful_tools: List[str] = []
    existing_auto_model_switch: Optional[bool] = None
    existing_allow_carbon: bool = False
    existing_allow_xhigh: bool = False
    if os.path.isfile(profile_path):
        try:
            with open(profile_path, "r", encoding="utf-8") as fh:
                old_prof = json.load(fh)
            if not isinstance(old_prof, dict):
                raise ValueError(f"根节点必须为 JSON 对象（实际类型 {type(old_prof).__name__}）")
            if isinstance(old_prof.get("allow_carbon"), bool):
                existing_allow_carbon = bool(old_prof["allow_carbon"])
            if isinstance(old_prof.get("allow_xhigh"), bool):
                existing_allow_xhigh = bool(old_prof["allow_xhigh"])
            raw_dwm = old_prof.get("default_worker_model")
            if isinstance(raw_dwm, str) and raw_dwm.strip():
                existing_default_worker_model = raw_dwm.strip()
            raw_rwm = old_prof.get("role_worker_models")
            if isinstance(raw_rwm, dict):
                for rk, rv in raw_rwm.items():
                    rk_clean = str(rk or "").strip().lower()
                    if rk_clean and isinstance(rv, str) and rv.strip():
                        existing_role_worker_models[rk_clean] = rv.strip()
            raw_st = old_prof.get("stateful_tools")
            if isinstance(raw_st, list):
                existing_stateful_tools = [str(x).strip() for x in raw_st if str(x).strip()]
            if isinstance(old_prof.get("auto_model_switch"), bool):
                existing_auto_model_switch = bool(old_prof["auto_model_switch"])
        except (json.JSONDecodeError, OSError, ValueError) as exc:
            err_msg = (
                f"检测到已有配置文件损坏或无法解析，已拒绝覆盖以保护现有红线配置 "
                f"({profile_path}): {type(exc).__name__}: {exc}"
            )
            print(f"[project-console] 错误：{err_msg}", file=sys.stderr)
            return {"ok": False, "error": err_msg, "profile_path": profile_path}

    if not existing_allow_carbon and existing_default_worker_model and _rpc.is_carbon_model(existing_default_worker_model):
        existing_default_worker_model = _rpc.DEFAULT_WORKER_MODEL_LABEL
    elif not existing_allow_xhigh and existing_default_worker_model and _rpc.is_xhigh_model(existing_default_worker_model):
        existing_default_worker_model = _rpc.downgrade_xhigh_to_high(existing_default_worker_model)

    if existing_role_worker_models:
        sanitized_roles: Dict[str, str] = {}
        for rk, rv in existing_role_worker_models.items():
            if not existing_allow_carbon and _rpc.is_carbon_model(rv):
                sanitized_roles[rk] = _rpc.CARBON_CAP_MODEL_LABEL
            elif not existing_allow_xhigh and _rpc.is_xhigh_model(rv):
                sanitized_roles[rk] = _rpc.downgrade_xhigh_to_high(rv)
            else:
                sanitized_roles[rk] = rv
        existing_role_worker_models = sanitized_roles

    profile: Dict[str, Any] = {
        "schema_version": 1,
        "calibrated_at": now_iso(),
        "scanned_conversations": scanned,
        "default_compaction_threshold": default_threshold,
        "model_compaction_thresholds": model_thresholds,
        "normal_edit_churn_p90": normal_churn_p90,
        "stateful_tool_counts": stateful_counts,
        "stateful_tools": existing_stateful_tools,
        "allow_carbon": existing_allow_carbon,
        "allow_xhigh": existing_allow_xhigh,
    }
    if existing_default_worker_model:
        profile["default_worker_model"] = existing_default_worker_model
    if existing_role_worker_models:
        profile["role_worker_models"] = existing_role_worker_models
    if existing_auto_model_switch is not None:
        profile["auto_model_switch"] = existing_auto_model_switch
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
        print(
            f"[project-console] 警告：进化游标文件根节点不是 JSON 对象 ({fp})，将使用空游标。",
            file=sys.stderr,
        )
    except (json.JSONDecodeError, OSError) as exc:
        print(
            f"[project-console] 警告：读取进化游标失败，将使用空游标 ({fp}): {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
    return {"schema_version": 1, "last_reviewed_at": "", "reviewed_conversation_ids": []}


_PLUGIN_CMD_MARKERS = ("console_ctl.py", "console_daemon.py")
_BG_TASK_ECHO_MARKERS = (
    "running as a background task",
    "background command started",
    "background task with task id",
    "tool is running as a background task",
)


def _match_role_markers(text: str) -> str:
    if not text:
        return ""
    if any(m in text for m in WORKER_TICKET_MARKERS):
        return "worker"
    if any(m in text for m in CONSOLE_SESSION_MARKERS):
        return "console"
    return ""


def _probe_transcript_role(
    t_path: str,
    max_bytes: int = 16384,
    max_lines: int = 5,
) -> str:
    """二进制按行流式仅读取 transcript 头部探测会话角色。

    解决文本模式字节/字符混用、超长首行（>16KB）截断跳过与多字节中文前置行耗尽总预算漏判问题：
    - 短行完整 json.loads 精准匹配 content；
    - 超长行仅保留前 max_bytes 字节，做原始文本及 JSON unicode_escape 双重 marker 兜底匹配，
      并跳至行尾继续检查后续行（最多检查 max_lines 条有效非空行）。
    """
    if not t_path or not os.path.isfile(t_path):
        return ""
    line_limit = max(256, int(max_bytes))
    valid_lines = 0
    try:
        with open(t_path, "rb") as fh:
            while valid_lines < max_lines:
                raw_bytes = fh.readline(line_limit + 1)
                if not raw_bytes:
                    break
                truncated = len(raw_bytes) > line_limit and not raw_bytes.endswith(b"\n")
                if truncated:
                    # 丢弃当前超长行的剩余字节，避免后续迭代把同一行碎片当成新行
                    while True:
                        tail_chunk = fh.readline(65536)
                        if not tail_chunk or tail_chunk.endswith(b"\n"):
                            break
                if not raw_bytes.strip():
                    continue
                valid_lines += 1
                if not truncated:
                    try:
                        obj = json.loads(raw_bytes.decode("utf-8", errors="replace"))
                    except Exception:
                        obj = None
                    if isinstance(obj, dict):
                        hit = _match_role_markers(str(obj.get("content") or ""))
                        if hit:
                            return hit
                        continue
                # 超长截断行或半损坏行：对已读头部文本及 Unicode 转义形式做 marker 兜底
                head_txt = raw_bytes[:line_limit].decode("utf-8", errors="ignore")
                hit = _match_role_markers(head_txt)
                if hit:
                    return hit
                if "\\u" in head_txt:
                    try:
                        unescaped = head_txt.encode("latin-1", errors="ignore").decode("unicode_escape", errors="ignore")
                    except Exception:
                        unescaped = ""
                    hit = _match_role_markers(unescaped)
                    if hit:
                        return hit
    except OSError:
        return ""
    return ""


def _analyze_tool_friction(
    events: List[Dict[str, Any]],
    error_message_count_recent: int = 0,
    tail_limit: int = 60,
) -> Dict[str, Any]:
    """精准分流工具摩擦：区分插件自身命令报错、高频重复同错与普通业务命令非 0 退出。

    防错位规则：
    1. 窗口边界向前最多回溯至最近 1 条 PLANNER_RESPONSE（不越过 USER_INPUT），避免切断配对；
    2. 跳过 IsDaemon=True 的常驻后台守护命令不压入退出码匹配队列；
    3. 遇后台任务启动回显同步弹出队首；
    4. 遇新一轮 USER_INPUT 清空残留 pending_cmds，杜绝跨轮永久漂移。
    """
    if events:
        start_idx = max(0, len(events) - max(1, int(tail_limit)))
        if start_idx > 0 and isinstance(events[start_idx], dict) and events[start_idx].get("type") == "GENERIC":
            probe = start_idx - 1
            while probe >= 0:
                p_ev = events[probe]
                p_type = p_ev.get("type") if isinstance(p_ev, dict) else ""
                if p_type == "USER_INPUT":
                    break
                if p_type == "PLANNER_RESPONSE":
                    start_idx = probe
                    break
                probe -= 1
        tail_events = events[start_idx:]
    else:
        tail_events = []

    pending_cmds: List[str] = []
    plugin_error_count = 0
    routine_nonzero_count = 0
    failed_cmd_counts: Dict[str, int] = {}
    sample_cmds: List[str] = []

    for obj in tail_events:
        if not isinstance(obj, dict):
            continue
        ev_type = obj.get("type")
        if ev_type == "USER_INPUT":
            pending_cmds.clear()
        elif ev_type == "PLANNER_RESPONSE":
            for tc in (obj.get("tool_calls") or []):
                if not isinstance(tc, dict):
                    continue
                if str(tc.get("name") or "") != "run_command":
                    continue
                tc_args = parse_tool_args(tc.get("args"))
                if tc_args.get("IsDaemon") is True:
                    continue
                cmd_line = str(tc_args.get("CommandLine") or tc_args.get("command") or "").strip()
                if cmd_line:
                    pending_cmds.append(cmd_line)
        elif ev_type == "GENERIC":
            raw_content = str(obj.get("content") or "")
            low = raw_content.lower()
            if "command exited with code" not in low:
                if any(m in low for m in _BG_TASK_ECHO_MARKERS) and pending_cmds:
                    pending_cmds.pop(0)
                continue
            cmd_used = pending_cmds.pop(0) if pending_cmds else ""
            if "command exited with code 0" in low:
                continue
            compact_cmd = truncate_text(re.sub(r"\s+", " ", cmd_used).strip(), 80, compact=True) if cmd_used else ""
            cmd_low = cmd_used.lower()
            is_plugin_cmd = any(m in cmd_low for m in _PLUGIN_CMD_MARKERS)
            if is_plugin_cmd:
                plugin_error_count += 1
                if compact_cmd and compact_cmd not in sample_cmds and len(sample_cmds) < 2:
                    sample_cmds.append(compact_cmd)
            else:
                routine_nonzero_count += 1
            if compact_cmd:
                failed_cmd_counts[compact_cmd] = failed_cmd_counts.get(compact_cmd, 0) + 1

    repeated_same_error_count = sum(1 for c in failed_cmd_counts.values() if c >= 2)
    for cmd_k, cnt in sorted(failed_cmd_counts.items(), key=lambda x: x[1], reverse=True):
        if cnt >= 2 and cmd_k not in sample_cmds and len(sample_cmds) < 2:
            sample_cmds.append(cmd_k)

    is_friction = bool(
        plugin_error_count >= 1
        or repeated_same_error_count >= 1
        or error_message_count_recent >= 1
    )
    return {
        "is_friction": is_friction,
        "plugin_error_count": plugin_error_count,
        "repeated_same_error_count": repeated_same_error_count,
        "routine_nonzero_count": routine_nonzero_count,
        "error_message_count": int(error_message_count_recent or 0),
        "sample_cmds": sample_cmds,
    }


def _collect_infra_health(
    state_dir: str,
    state: Dict[str, Any],
    evo_state: Dict[str, Any],
) -> Dict[str, Any]:
    """统计项目控制台本地基础设施健康指标（零 LLM Token、纯只读）。"""
    state_path = get_state_path(state_dir)
    state_size_kb = 0.0
    if os.path.isfile(state_path):
        try:
            state_size_kb = round(os.path.getsize(state_path) / 1024.0, 2)
        except OSError:
            pass

    archive_size_bytes = 0
    total_workers = 0
    archived_workers = 0
    unarchived_ceo_history = 0
    archive_requested_pending = 0
    orphan_worktrees: List[str] = []

    companies = state.get("companies") if isinstance(state.get("companies"), dict) else {}
    for comp_id, comp in companies.items():
        if not isinstance(comp, dict):
            continue
        arch_path = get_workers_archive_path(state_dir, comp_id)
        if os.path.isfile(arch_path):
            try:
                archive_size_bytes += os.path.getsize(arch_path)
            except OSError:
                pass
        active_wt_dirs = set()
        for _, w in (comp.get("workers") or {}).items():
            if not isinstance(w, dict):
                continue
            total_workers += 1
            w_status = str(w.get("status") or "").strip().lower()
            wt_p = str(w.get("worktree_path") or "").strip()
            if w_status == "archived":
                archived_workers += 1
                if wt_p and os.path.exists(wt_p):
                    orphan_worktrees.append(wt_p)
            elif wt_p:
                active_wt_dirs.add(os.path.normcase(os.path.abspath(wt_p)))

        # 扫描公司 worktrees 目录下未登记或已归档的孤儿目录
        wt_root = os.path.join(get_company_dir(state_dir, comp_id), "worktrees")
        if os.path.isdir(wt_root):
            try:
                for entry in os.listdir(wt_root):
                    full_p = os.path.join(wt_root, entry)
                    if not os.path.isdir(full_p):
                        continue
                    norm_full = os.path.normcase(os.path.abspath(full_p))
                    if norm_full not in active_wt_dirs and full_p not in orphan_worktrees:
                        orphan_worktrees.append(full_p)
            except OSError:
                pass

        for h in (comp.get("ceo_history") or []):
            if not isinstance(h, dict):
                continue
            if h.get("archived") is False:
                unarchived_ceo_history += 1
                if h.get("archive_requested") is True:
                    archive_requested_pending += 1

    archived_ratio = round(archived_workers / total_workers, 4) if total_workers > 0 else 0.0
    cursor_age_days: Optional[float] = None
    last_rev = str(evo_state.get("last_reviewed_at") or "").strip() if isinstance(evo_state, dict) else ""
    if last_rev:
        rev_dt = parse_iso_datetime(last_rev)
        if rev_dt is not None:
            cursor_age_days = round(max(0.0, (now_epoch() - rev_dt.timestamp()) / 86400.0), 2)

    return {
        "state_size_kb": state_size_kb,
        "archive_size_kb": round(archive_size_bytes / 1024.0, 2),
        "total_workers": total_workers,
        "archived_workers": archived_workers,
        "archived_ratio": archived_ratio,
        "orphan_worktree_count": len(orphan_worktrees),
        "orphan_worktrees": orphan_worktrees[:20],
        "unarchived_ceo_history": unarchived_ceo_history,
        "archive_requested_pending": archive_requested_pending,
        "cursor_age_days": cursor_age_days,
    }


def _save_evolve_state(app_data_dir: str, state: Dict[str, Any]) -> str:
    fp = get_evolve_state_path(app_data_dir)
    return _atomic_write_json(fp, state, prefix=".evolve_")


def _clean_evolve_alert_detail(raw_content: str) -> str:
    """剥离战报标签与冗余前缀，优先保留含告警头的核心阻塞原因。"""
    text = re.sub(r"<plan\b[^>]*>.*?</plan>", "", str(raw_content or ""), flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<ADDITIONAL_METADATA\b[^>]*>.*?</ADDITIONAL_METADATA>", "", text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"</?USER_REQUEST>", "", text, flags=re.IGNORECASE)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    filtered: List[str] = []
    for ln in lines:
        ln_clean = re.sub(
            r"^(?:【(?:项目控制台战报|总控台战报|一人公司系统战报)[^】]*】\s*)+",
            "",
            ln,
        ).strip()
        if not ln_clean:
            continue
        if re.match(r"^(?:所属)?项目[：:]", ln_clean) and not any(h in ln_clean for h in EVOLVE_ALERT_HEADERS):
            continue
        filtered.append(ln_clean)
    alert_lines = [ln for ln in filtered if any(h in ln for h in EVOLVE_ALERT_HEADERS)]
    picked = " | ".join(alert_lines) if alert_lines else " ".join(filtered)
    return truncate_text(re.sub(r"\s+", " ", picked).strip(), 140, compact=True)


def _match_alert_worker_state(
    alert_text: str,
    alert_conv_id: str,
    ceo_to_comp: Dict[str, str],
    worker_state_by_key: Dict[Tuple[str, str], Dict[str, str]],
    worker_state_by_id: Dict[str, List[Dict[str, str]]],
) -> Optional[Dict[str, str]]:
    """根据告警正文与控制台所属项目，关联员工最新账本状态。"""
    preferred_cid = ceo_to_comp.get(alert_conv_id, "")
    candidate_wids: List[str] = []

    for m in re.finditer(r"员工\s*[`\'\"“]?([A-Za-z0-9][A-Za-z0-9_.-]*)[`\'\"”]?", alert_text):
        candidate_wids.append(m.group(1))
    for m in re.finditer(r"([A-Za-z0-9][A-Za-z0-9_-]*)/([A-Za-z0-9][A-Za-z0-9_.-]*)", alert_text):
        cid_hit, wid_hit = m.group(1), m.group(2)
        if (cid_hit, wid_hit) in worker_state_by_key:
            return worker_state_by_key[(cid_hit, wid_hit)]
    for m in re.finditer(r"`([A-Za-z0-9][A-Za-z0-9_.-]*)`", alert_text):
        candidate_wids.append(m.group(1))

    for wid in candidate_wids:
        if preferred_cid and (preferred_cid, wid) in worker_state_by_key:
            return worker_state_by_key[(preferred_cid, wid)]
        hits = worker_state_by_id.get(wid) or []
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            for item in hits:
                if item.get("company_id") and item["company_id"] in alert_text:
                    return item

    # 兜底：按所属项目员工 ID 长度降序匹配独立词
    pool: List[Tuple[str, Dict[str, str]]] = []
    if preferred_cid:
        pool.extend((wid, info) for (cid_k, wid), info in worker_state_by_key.items() if cid_k == preferred_cid)
    if not pool:
        pool.extend((wid, hits[0]) for wid, hits in worker_state_by_id.items() if len(hits) == 1)
    pool.sort(key=lambda x: len(x[0]), reverse=True)
    for wid, info in pool:
        if re.search(rf"(?<![A-Za-z0-9_.-]){re.escape(wid)}(?![A-Za-z0-9_.-])", alert_text):
            return info
    return None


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

    registered_roles: Dict[str, str] = {}
    ceo_to_comp: Dict[str, str] = {}
    worker_state_by_key: Dict[Tuple[str, str], Dict[str, str]] = {}
    worker_state_by_id: Dict[str, List[Dict[str, str]]] = {}
    active_conv_ids = set()
    retired_high_watermark_ids = set()
    state_fault_workers: List[Dict[str, str]] = []
    st = load_state(state_dir, include_archived=True)
    for comp_id, comp in (st.get("companies") or {}).items():
        if not isinstance(comp, dict):
            continue
        ceo_id = str(comp.get("ceo_conversation_id") or "")
        if ceo_id:
            registered_roles[ceo_id] = "console"
            ceo_to_comp[ceo_id] = comp_id
            active_conv_ids.add(ceo_id)
        for h in (comp.get("ceo_history") or []):
            if isinstance(h, dict) and h.get("conversation_id"):
                hcid = str(h["conversation_id"])
                registered_roles[hcid] = "console"
                ceo_to_comp[hcid] = comp_id
                retired_high_watermark_ids.add(hcid)
        for wid, w in (comp.get("workers") or {}).items():
            if not isinstance(w, dict):
                continue
            w_status = str(w.get("status") or "").strip().lower()
            w_diag = str(w.get("last_diagnosis") or "").strip()
            last_rep = w.get("last_report") if isinstance(w.get("last_report"), dict) else {}
            last_rep_status = str(last_rep.get("status") or "").strip().lower()
            if w_status == "archived":
                resolved_state = "resolved_done" if last_rep_status == "done" else "archived"
            elif w_status == "blocked" or w_diag in EVOLVE_STATE_FAULT_DIAGNOSES:
                resolved_state = "still_blocked"
            elif last_rep_status == "done" or w_status in ("idle", "done", "accepted"):
                resolved_state = "resolved_done"
            else:
                resolved_state = w_status or "unknown"
            w_info = {
                "company_id": comp_id,
                "worker_id": wid,
                "raw_status": w_status,
                "last_report_status": last_rep_status,
                "worker_status": resolved_state,
            }
            worker_state_by_key[(comp_id, wid)] = w_info
            worker_state_by_id.setdefault(wid, []).append(w_info)

            wcid = str(w.get("conversation_id") or "")
            if wcid:
                registered_roles[wcid] = "worker"
                if w_status == "archived":
                    retired_high_watermark_ids.add(wcid)
                else:
                    active_conv_ids.add(wcid)
            for wh in (w.get("history") or []):
                if isinstance(wh, dict) and wh.get("conversation_id"):
                    whcid = str(wh["conversation_id"])
                    registered_roles[whcid] = "worker"
                    retired_high_watermark_ids.add(whcid)
            if w_status == "archived":
                continue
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
                    "company_id": comp_id,
                    "worker_id": wid,
                    "worker_status": "still_blocked",
                    "detail": " | ".join(detail_parts),
                })
    retired_high_watermark_ids -= active_conv_ids

    candidates: List[Tuple[float, str, str, str]] = []
    if os.path.isdir(brain_root):
        try:
            for cid in os.listdir(brain_root):
                t_path = find_transcript_path(brain_root, cid)
                if not t_path:
                    continue
                role = registered_roles.get(cid, "")
                if not role:
                    role = _probe_transcript_role(t_path)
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
    unreviewed_total = 0
    selected: List[Tuple[float, str, str, str]] = []
    for item in candidates:
        if not include_all and item[1] in reviewed_ids:
            skipped_reviewed += 1
            continue
        unreviewed_total += 1
        if max_conversations <= 0 or len(selected) < max_conversations:
            selected.append(item)
    unscanned_backlog_count = max(0, unreviewed_total - len(selected))

    signals: Dict[str, List[Dict[str, str]]] = {
        "user_corrections": [],
        "jargon_or_boundary": [],
        "blocking_or_unawakened": [],
        "high_watermark_bloat": [],
        "tool_friction": [],
    }
    jargon_words = ("RUN_STATE_IDLE", "RUN_STATE_RUNNING", "StartCascade", "SendUserCascadeMessage", "IDLE_NOT_AWAKENED")

    def _build_blocking_entry(alert_cid: str, alert_role: str, raw_text: str) -> Dict[str, str]:
        cleaned_detail = _clean_evolve_alert_detail(raw_text)
        entry: Dict[str, str] = {
            "conversation_id": alert_cid,
            "role": alert_role,
            "detail": cleaned_detail,
        }
        matched = _match_alert_worker_state(
            cleaned_detail,
            alert_cid,
            ceo_to_comp,
            worker_state_by_key,
            worker_state_by_id,
        )
        if matched:
            w_st = matched["worker_status"]
            entry["worker_id"] = matched["worker_id"]
            entry["company_id"] = matched["company_id"]
            entry["worker_status"] = w_st
            entry["detail"] = f"[{w_st}] {cleaned_detail}"
        return entry

    scanned_ids: List[str] = []
    blocking_recorded_cids = set()
    profile = load_profile(app_data_dir)
    for _, cid, t_path, role in selected:
        events, _ = load_transcript(t_path)
        scanned_ids.append(cid)
        health = analyze_context_health(events, os.path.join(brain_root, cid), app_data_dir, profile=profile)
        if health["should_rotate"] and cid not in retired_high_watermark_ids:
            signals["high_watermark_bloat"].append({
                "conversation_id": cid,
                "role": role,
                "detail": f"占用 {health['context_usage_pct']}% / 污染 {health['pollution_level']} / 压缩 {health['compaction_count']} 次",
            })
        friction = _analyze_tool_friction(
            events,
            error_message_count_recent=health["error_message_count_recent"],
        )
        if friction["is_friction"]:
            detail_parts = [
                f"插件报错={friction['plugin_error_count']}",
                f"重复同错={friction['repeated_same_error_count']}",
                f"错误消息={friction['error_message_count']}",
                f"普通非0={friction['routine_nonzero_count']}",
            ]
            detail_txt = ", ".join(detail_parts)
            if friction["sample_cmds"]:
                detail_txt += f" | 示例={'; '.join(friction['sample_cmds'])}"
            signals["tool_friction"].append({
                "conversation_id": cid,
                "role": role,
                "detail": detail_txt,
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
                stripped_content = re.sub(r"<plan\b[^>]*>.*?</plan>", "", content, flags=re.IGNORECASE | re.DOTALL)
                if any(h in stripped_content for h in EVOLVE_ALERT_HEADERS):
                    signals["blocking_or_unawakened"].append(_build_blocking_entry(cid, role, content))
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
                    signals["blocking_or_unawakened"].append(_build_blocking_entry(cid, role, content))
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

    model_advices: List[Dict[str, Any]] = []
    for comp_id, comp in (st.get("companies") or {}).items():
        if not isinstance(comp, dict):
            continue
        comp_copy = dict(comp)
        comp_copy.setdefault("company_id", comp_id)
        model_advices.append(
            recommend_console_model(
                comp_copy,
                brain_root=brain_root,
                app_data_dir=app_data_dir,
                profile=profile,
            )
        )

    infra_health = _collect_infra_health(state_dir, st, evo_state)

    return {
        "ok": True,
        "read_only": not mark_reviewed,
        "marked_reviewed": bool(mark_reviewed and scanned_ids),
        "scanned_count": len(scanned_ids),
        "console_count": sum(1 for _, _, _, r in selected if r == "console"),
        "worker_count": sum(1 for _, _, _, r in selected if r == "worker")
        + sum(1 for f in state_fault_workers if f["conversation_id"] in scanned_ids and all(s[1] != f["conversation_id"] for s in selected)),
        "skipped_reviewed_count": skipped_reviewed,
        "unscanned_backlog_count": unscanned_backlog_count,
        "signal_counts": {k: len(v) for k, v in signals.items()},
        "signals": {k: v[:10] for k, v in signals.items()},
        "infra_health": infra_health,
        "model_advices": model_advices,
        "evolve_state_path": get_evolve_state_path(app_data_dir),
    }
