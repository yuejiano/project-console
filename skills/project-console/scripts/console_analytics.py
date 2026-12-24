#!/usr/bin/env python3
"""项目控制台 (Project Console) Transcript 解析、上下文健康评估、看门狗诊断、本地校准与自迭代体检模块。"""

import json
import os
import re
import statistics
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import console_rpc as _rpc
from console_state import (
    FALLBACK_PROFILE_FILENAME,
    PROFILE_FILENAME,
    _atomic_write_json,
    get_app_data_dir,
    get_evolve_state_path,
    get_profile_path,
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
    r"(?:不对|搞错了|弄错了|做错了|说错了|改错了|别这样|不要这样|漏改了|漏了|重新做|回错了|发错了|回错|发错|误报了|误报|没改对)"
)
EVOLVE_ALERT_HEADERS: Tuple[str, ...] = ("[未唤醒告警]", "[阻塞/需人工]", "[启动报错]")
EVOLVE_STATE_FAULT_DIAGNOSES: Tuple[str, ...] = ("IDLE_NOT_AWAKENED", "STARTUP_ERROR", "STALLED_OR_BLOCKED")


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
