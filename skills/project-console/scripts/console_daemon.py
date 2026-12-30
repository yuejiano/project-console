#!/usr/bin/env python3
"""项目控制台 (Project Console) 零轮询后台守护进程。

纯本地 Python 静默监测活跃员工状态、人工阻塞、外部活状态与上下文水位，0 LLM Token 消耗；
仅当员工完工、卡住、高水位或控制台满载时，等待控制台空闲后合并投递一条精简战报。
"""

import argparse
from datetime import datetime, timezone
import os
import signal
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import console_core as core  # noqa: E402


MAX_CONSECUTIVE_RPC_FAILURES = 5
DEFAULT_DEBOUNCE_SECONDS = 45
IDLE_REPORT_FRESH_SECONDS = core.IDLE_REPORT_FRESH_SECONDS
IDLE_REPORT_FUTURE_SKEW_SECONDS = core.IDLE_REPORT_FUTURE_SKEW_SECONDS
AUTO_ARCHIVE_SWEEP_INTERVAL_SECONDS = 900
IDLE_EXIT_ALIGN_TOLERANCE_SECONDS = 60.0
MODEL_ADVICE_EVENT_TYPE = "MODEL_ADVICE_READY"
MODEL_ADVICE_EVAL_MIN_INTERVAL_SECONDS = 90
MODEL_ADVICE_EVAL_MIN_CYCLES = 6
MODEL_ADVICE_NOTIFY_COOLDOWN_SECONDS = 900
MODEL_ADVICE_RENOTIFY_MIN_NEW_TURNS = 3
BLOCKING_DIAGNOSES = ("STALLED_OR_BLOCKED", "STARTUP_ERROR", "IDLE_NOT_AWAKENED")
FATAL_RPC_ERROR_MARKERS = (
    "http 401",
    "http 403",
    "connectionrefusederror",
    "connection refused",
    "winerror 10061",
    "actively refused",
    "missing antigravity_ls_address",
)


def _is_fatal_rpc_error(err: str) -> bool:
    low = str(err or "").strip().lower()
    if not low:
        return False
    return any(m in low for m in FATAL_RPC_ERROR_MARKERS)


def _append_log(log_path: str, message: str) -> None:
    try:
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(f"[{core.now_iso()}] {message}\n")
    except Exception:
        pass


def _is_report_stale(last_report: Dict[str, Any], w_raw: Dict[str, Any]) -> bool:
    """判断未通知的回报是否属于历史旧轮派单残留。"""
    rep_ts_raw = str(last_report.get("reported_at") or "").strip()
    snap_dispatched_at = str(w_raw.get("dispatched_at") or "")
    rep_recorded_step = last_report.get("reported_at_step")
    last_notified_step_raw = w_raw.get("last_notified_step")
    last_notified_step_int = last_notified_step_raw if isinstance(last_notified_step_raw, int) else None
    rep_dt = core.parse_iso_datetime(rep_ts_raw) if rep_ts_raw else None
    disp_dt = core.parse_iso_datetime(snap_dispatched_at) if snap_dispatched_at else None
    step_advanced = (
        isinstance(rep_recorded_step, int)
        and last_notified_step_int is not None
        and rep_recorded_step > last_notified_step_int
    )
    return bool(
        rep_dt is not None
        and disp_dt is not None
        and rep_dt < disp_dt
        and not step_advanced
    )


def is_fresh_unnotified_idle_report(
    w_raw: Dict[str, Any],
    now_ts: Optional[float] = None,
    fresh_window_seconds: Optional[float] = None,
) -> bool:
    """复用核心判据：判定 idle 员工是否存在需要兜底拉回并推送的新鲜未推回报（纯函数）。"""
    window = (
        IDLE_REPORT_FRESH_SECONDS if fresh_window_seconds is None else fresh_window_seconds
    )
    return core.is_fresh_unnotified_idle_report(
        w_raw,
        now_ts=now_ts,
        fresh_window_seconds=window,
        future_skew_seconds=IDLE_REPORT_FUTURE_SKEW_SECONDS,
    )


def _compute_idle_exit_archive_hours(idle_exit_sec: float) -> float:
    """计算守护空闲退出前收尾清扫的闲置阈值。

    仅当退出等待时长不短于默认归档阈值（容许 60s 边界误差）时，启用 60 秒时钟对齐容差，
    避免最后一名员工验收时间比 idle_since 晚几秒导致差几秒漏清；若调用方显式把
    --idle-exit-minutes 设为短值（如 5 分钟），仍严格尊重默认阈值不提前误清。
    """
    base_hours = float(core.DEFAULT_IDLE_ARCHIVE_HOURS)
    if float(idle_exit_sec) >= base_hours * 3600.0 - IDLE_EXIT_ALIGN_TOLERANCE_SECONDS:
        return max(0.0, base_hours - IDLE_EXIT_ALIGN_TOLERANCE_SECONDS / 3600.0)
    return base_hours


def _run_auto_archive_sweep_safe(
    state_dir: str,
    company_id: str,
    log_path: str,
    reason: str = "periodic",
    idle_hours: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """守护进程安全低频自动归档清扫（异常隔离，不发打扰战报，绝不重置 idle_since）。"""
    try:
        eff_idle_hours = core.DEFAULT_IDLE_ARCHIVE_HOURS if idle_hours is None else float(idle_hours)
        res = core.auto_archive_company_workers(
            state_dir=state_dir,
            company_id=company_id,
            idle_hours=eff_idle_hours,
            high_water_pct=core.DEFAULT_HIGH_WATER_ARCHIVE_PCT,
            max_idle_keep=core.DEFAULT_MAX_IDLE_KEEP,
            dry_run=False,
        )
        if isinstance(res, dict):
            arch_cnt = int(res.get("archived_count") or 0)
            err_cnt = int(res.get("error_count") or 0)
            if arch_cnt > 0 or err_cnt > 0:
                arch_ids = ",".join(str(x.get("worker_id") or "") for x in (res.get("archived") or [])[:10])
                _append_log(
                    log_path,
                    f"自动归档清扫[{reason}]：归档={arch_cnt}"
                    + (f" ({arch_ids})" if arch_ids else "")
                    + f" 跳过={res.get('skipped_count', 0)} 失败={err_cnt}",
                )
        return res
    except Exception as exc:
        _append_log(log_path, f"自动归档清扫[{reason}]异常（已忽略不影响主巡检）: {type(exc).__name__}: {exc}")
        return None


def _epoch_to_iso(epoch_ts: float) -> str:
    return datetime.fromtimestamp(float(epoch_ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _should_notify_model_advice(
    last_notified: Any,
    ceo_conv_id: str,
    direction: str,
    total_turns: int,
    now_ts: float,
    cooldown_seconds: int = MODEL_ADVICE_NOTIFY_COOLDOWN_SECONDS,
    min_new_turns: int = MODEL_ADVICE_RENOTIFY_MIN_NEW_TURNS,
    has_active_work: bool = False,
) -> bool:
    """判定守护是否应推送切模就绪提醒（防刷屏 + 全员空闲无新活/无新轮次绝不重复轰炸）。"""
    if not ceo_conv_id or direction not in ("upgrade", "downgrade"):
        return False
    if not isinstance(last_notified, dict):
        return True
    prev_conv = str(last_notified.get("ceo_conversation_id") or "").strip()
    prev_dir = str(last_notified.get("direction") or "").strip()
    if prev_conv != ceo_conv_id or prev_dir != direction:
        return True
    try:
        prev_turns = int(last_notified.get("total_turns") or 0)
    except (TypeError, ValueError):
        prev_turns = 0
    new_turns = total_turns - prev_turns
    if new_turns >= max(1, int(min_new_turns)):
        return True
    # 全员空闲且无新活时，若轮次没有任何新增，即使超出 900s 冷却也严禁重推（避免破坏 30 分钟优雅退出）
    if not has_active_work and new_turns <= 0:
        return False
    notified_dt = core.parse_iso_datetime(str(last_notified.get("notified_at") or "").strip())
    if notified_dt is None:
        return True
    elapsed = float(now_ts) - notified_dt.timestamp()
    # 仅在有效非负冷却期内抑制，防异常未来脏时间戳永久锁死提醒
    if 0.0 <= elapsed < float(cooldown_seconds):
        return False
    return True


def _build_company_snapshot_for_model_advice(
    company: Dict[str, Any],
    company_id: str,
    worker_updates: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    """合并本轮尚未落盘的员工状态补丁，生成纯内存评估快照。"""
    snap = dict(company)
    snap["company_id"] = company_id
    src_workers = company.get("workers") if isinstance(company.get("workers"), dict) else {}
    cloned_workers: Dict[str, Any] = {}
    for wid, w_raw in src_workers.items():
        if not isinstance(w_raw, dict):
            continue
        w_copy = dict(w_raw)
        upd = worker_updates.get(wid)
        if isinstance(upd, dict) and isinstance(upd.get("patch"), dict):
            for pk, pv in upd["patch"].items():
                if pv is None and pk == "blocked_at_step":
                    w_copy.pop("blocked_at_step", None)
                else:
                    w_copy[pk] = pv
        cloned_workers[wid] = w_copy
    snap["workers"] = cloned_workers
    return snap


_NON_WORK_TOOLS = frozenset({"update_steps", "update_focus"})


def _is_report_done_tool_call(tc: Dict[str, Any]) -> bool:
    """判定工具调用是否为 console_ctl.py report-done 回报命令本身（防止同批调用落盘错位导致重复触发）。"""
    if str(tc.get("name") or "").strip().lower() != "run_command":
        return False
    args = core.parse_tool_args(tc.get("args"))
    cmd = str(args.get("CommandLine") or args.get("command") or "").strip().lower()
    return ("console_ctl.py" in cmd) and ("report-done" in cmd)


def _has_post_report_activity(events: List[Dict[str, Any]], after_step: int) -> bool:
    """检测员工调用 report-done 之后是否真正开始了新工作（排除收尾回显、纯进度提示工具、回报命令自身与纯文本回复）。"""
    for obj in events:
        step_idx = obj.get("step_index")
        if not isinstance(step_idx, int) or step_idx <= after_step:
            continue
        ev_type = obj.get("type")
        if ev_type == "USER_INPUT":
            return True
        if ev_type == "PLANNER_RESPONSE":
            tool_calls = obj.get("tool_calls")
            if not isinstance(tool_calls, list) or not tool_calls:
                continue
            for tc in tool_calls:
                if not isinstance(tc, dict):
                    return True
                tname = str(tc.get("name") or "").strip().lower()
                if tname in _NON_WORK_TOOLS:
                    continue
                if _is_report_done_tool_call(tc):
                    continue
                return True
    return False


def _event_dedup_key(ev: Dict[str, Any]) -> str:
    return f"{ev.get('type', '')}:{ev.get('worker_id', '')}:{ev.get('step', '')}:{ev.get('conversation_id', '')}"


def _event_fingerprint(ev: Dict[str, Any]) -> str:
    return f"{_event_dedup_key(ev)}|{ev.get('created_at', '')}"


def format_digest_message(company_name: str, company_id: str, events: List[Dict[str, Any]]) -> str:
    """将待汇报事件合并成一条结构简洁、低噪声的项目控制台战报消息。"""
    lines: List[str] = [
        f"【项目控制台战报】项目：{company_name}（`{company_id}`）",
        f"时间：{core.now_iso()} | 本次合并事件数：{len(events)}",
        "",
    ]
    for idx, ev in enumerate(events, 1):
        ev_type = ev.get("type", "")
        wid = ev.get("worker_id", "")
        role = ev.get("display_role") or wid
        summary = str(ev.get("summary") or "").strip()
        if ev_type == "WORKER_DONE":
            lines.append(f"{idx}. [完工待验] 员工 `{wid}`（{role}）已完成本轮工作：{summary}")
        elif ev_type == "WORKER_STARTUP_ERROR":
            lines.append(f"{idx}. [启动报错] 员工 `{wid}`（{role}）启动失败：{summary}")
        elif ev_type == "WORKER_NOT_AWAKENED":
            lines.append(f"{idx}. [未唤醒告警] 员工 `{wid}`（{role}）派单后处于空闲未启动：{summary}")
        elif ev_type == "WORKER_BLOCKED":
            lines.append(f"{idx}. [阻塞/需人工] 员工 `{wid}`（{role}）疑似卡住或等待人工处理：{summary}")
        elif ev_type == "WORKER_HIGH_WATERMARK":
            lines.append(f"{idx}. [员工水位预警] 员工 `{wid}`（{role}）建议准备轮岗：{summary}")
        elif ev_type == "CEO_HIGH_WATERMARK":
            lines.append(f"{idx}. [控制台水位预警] 当前项目控制台上下文已偏高，建议择机自动置顶交班：{summary}")
        elif ev_type == MODEL_ADVICE_EVENT_TYPE:
            lines.append(f"{idx}. [自动切模就绪] {summary}")
        else:
            lines.append(f"{idx}. [{ev_type}] {wid}: {summary}")

    lines.append("")
    footer_parts = [
        "请项目控制台按 `project-console` SOP 处理：完工项先运行 `audit`/`check` 验收（不合格直接打回，上限 3 轮），"
        "启动报错项请核查报错原因并修复重派，阻塞项用通俗大白话提醒老板点对应对话处理，高水位项按需轮岗或向老板申请置顶交班"
    ]
    if any(str(ev.get("type") or "") == MODEL_ADVICE_EVENT_TYPE for ev in events):
        footer_parts.append("，切模就绪项请立即运行 `auto-switch` 完成自动置顶切模")
    lines.append("".join(footer_parts) + "。")
    return "\n".join(lines)


def run_poll_cycle(
    state_dir: str,
    company_id: str,
    check_ceo_health: bool = False,
    stall_minutes: int = 5,
    debounce_seconds: int = DEFAULT_DEBOUNCE_SECONDS,
    brain_root: Optional[str] = None,
    app_data_dir: Optional[str] = None,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """执行单轮守护巡检，返回本轮统计与动作结果（纯函数化，便于单测）。"""
    eff_brain = brain_root or core.get_brain_root()
    eff_app_data = app_data_dir or core.get_app_data_dir()
    now_epoch_val = float(now_ts) if now_ts is not None else core.now_epoch()

    state = core.load_state(state_dir, include_archived=False)
    try:
        cid, company = core.resolve_company(state, company_id)
    except core.CompanyNotFoundError as exc:
        return {"ok": False, "error": str(exc)}
    if not company:
        return {"ok": False, "error": f"project not found: {company_id}"}

    log_path = core.get_daemon_log_path(state_dir, cid)
    workers_snapshot = dict(company.get("workers") or {})
    ceo_conv_snapshot = str(company.get("ceo_conversation_id") or "").strip()
    ceo_warned_snapshot = str(company.get("ceo_watermark_warned_conv_id") or "")

    worker_updates: Dict[str, Dict[str, Any]] = {}
    new_events_to_add: List[Dict[str, Any]] = []
    working_count = 0
    rpc_calls_made = 0
    rpc_fatal_errors: List[str] = []
    marked_read_count = 0
    idle_unread_candidates: List[Tuple[str, Dict[str, Any]]] = []

    for wid, w_raw in workers_snapshot.items():
        if not isinstance(w_raw, dict):
            continue
        orig_status = str(w_raw.get("status") or "")
        is_fresh_idle_report = (
            orig_status == "idle"
            and is_fresh_unnotified_idle_report(w_raw, now_ts=now_epoch_val)
        )
        if orig_status == "archived":
            continue
        if orig_status == "idle" and not is_fresh_idle_report:
            conv_id_idle = str(w_raw.get("conversation_id") or "").strip()
            last_diag = str(w_raw.get("last_diagnosis") or "").strip()
            last_rep = w_raw.get("last_report")
            rep_is_blocked = isinstance(last_rep, dict) and str(last_rep.get("status") or "") == "blocked"
            if (
                conv_id_idle
                and w_raw.get("blocked_at_step") is None
                and last_diag not in BLOCKING_DIAGNOSES
                and not rep_is_blocked
            ):
                idle_unread_candidates.append((wid, w_raw))
            continue
        if orig_status not in ("working", "blocked", "review") and not is_fresh_idle_report:
            continue
        conv_id = str(w_raw.get("conversation_id") or "").strip()
        if not conv_id:
            if orig_status == "working":
                working_count += 1
            continue

        snap_dispatched_at = str(w_raw.get("dispatched_at") or "")
        w_patch: Dict[str, Any] = {}
        report_mark_notified = False
        report_ts_check = ""

        last_report = w_raw.get("last_report")
        last_notified_step_raw = w_raw.get("last_notified_step")
        last_notified_step_int = last_notified_step_raw if isinstance(last_notified_step_raw, int) else None
        if isinstance(last_report, dict) and last_report.get("notified") is False:
            rep_status = str(last_report.get("status") or "done")
            rep_summary = str(last_report.get("summary") or "员工已主动回报").strip()
            rep_ts_raw = str(last_report.get("reported_at") or "").strip()
            rep_ts = rep_ts_raw or core.now_iso()
            rep_recorded_step = last_report.get("reported_at_step")

            # 归属本轮派单校验：防止历史过期回报污染；满足 reported_at >= dispatched_at 或 reported_at_step > last_notified_step 即有效
            if not _is_report_stale(last_report, w_raw):
                t_path_rep = core.find_transcript_path(eff_brain, conv_id)
                _, rep_transcript_step = core.load_transcript(t_path_rep)
                if isinstance(rep_recorded_step, int) and rep_recorded_step > rep_transcript_step:
                    eff_rep_step = rep_recorded_step
                elif rep_transcript_step >= 0:
                    eff_rep_step = rep_transcript_step
                elif isinstance(w_raw.get("last_seen_step"), int):
                    eff_rep_step = int(w_raw["last_seen_step"])
                else:
                    eff_rep_step = int(w_raw.get("baseline_step", -1))

                if rep_status == "blocked":
                    w_patch["status"] = "blocked"
                    w_patch["blocked_at_step"] = eff_rep_step
                    w_patch["last_seen_step"] = eff_rep_step
                    ev_type = "WORKER_BLOCKED"
                else:
                    w_patch["status"] = "review"
                    w_patch["blocked_at_step"] = None
                    w_patch["last_seen_step"] = eff_rep_step
                    ev_type = "WORKER_DONE"
                report_mark_notified = True
                report_ts_check = rep_ts_raw or rep_ts
                w_patch["last_notified_state"] = ev_type
                w_patch["last_notified_step"] = eff_rep_step
                new_events_to_add.append({
                    "type": ev_type,
                    "worker_id": wid,
                    "display_role": w_raw.get("display_role") or w_raw.get("role") or wid,
                    "conversation_id": conv_id,
                    "step": f"report:{rep_ts}",
                    "summary": rep_summary,
                    "created_at": rep_ts,
                })
                worker_updates[wid] = {
                    "conv_id": conv_id,
                    "dispatched_at": snap_dispatched_at,
                    "patch": w_patch,
                    "report_mark_notified": report_mark_notified,
                    "report_ts_check": report_ts_check,
                }
                continue
            if is_fresh_idle_report:
                # 极端异常（如时钟回拨或 dispatched_at 晚于 reported_at）时绝不误落入 idle 看门狗 RPC
                continue
        elif is_fresh_idle_report:
            continue

        rpc_data = core.fetch_conversation_state(conv_id)
        rpc_calls_made += 1
        rpc_err = str(rpc_data.get("error") or "") if isinstance(rpc_data, dict) else ""
        if _is_fatal_rpc_error(rpc_err):
            rpc_fatal_errors.append(rpc_err)

        run_state = core.extract_run_state(rpc_data)

        # P1-2：外部手动归档自愈收敛（严禁对在途 working / RUN_STATE_RUNNING / 等待人工确认员工自动归档或释放写锁）
        conv_obj_rpc = core.extract_conversation_obj(rpc_data) if isinstance(rpc_data, dict) else None
        ann_rpc = conv_obj_rpc.get("annotations") if isinstance(conv_obj_rpc, dict) and isinstance(conv_obj_rpc.get("annotations"), dict) else {}
        if ann_rpc.get("archived") is True:
            is_in_flight_ext = (
                orig_status == "working"
                or run_state in ("RUN_STATE_RUNNING", "RUN_STATE_WAITING_FOR_USER")
            )
            if is_in_flight_ext:
                _append_log(
                    log_path,
                    f"外部归档告警（已跳过自愈保护在途与写锁）：员工 `{wid}`（{conv_id}，账本={orig_status}，运行态={run_state}）。",
                )
            elif run_state == "RUN_STATE_IDLE" and orig_status in ("review", "blocked", "idle"):
                wt_path_ext = str(w_raw.get("worktree_path") or "").strip()
                has_wt_ext = bool(wt_path_ext and os.path.exists(wt_path_ext))
                has_fresh_rep_ext = core.is_fresh_unnotified_idle_report(w_raw, now_ts=now_epoch_val)
                if not has_wt_ext and not has_fresh_rep_ext:
                    arch_ts_ext = _epoch_to_iso(now_epoch_val) if now_ts is not None else core.now_iso()
                    worker_updates[wid] = {
                        "conv_id": conv_id,
                        "dispatched_at": snap_dispatched_at,
                        "patch": {
                            "status": "archived",
                            "archived_at": arch_ts_ext,
                            "archive_reason": "external_archived",
                            "updated_at": arch_ts_ext,
                        },
                        "report_mark_notified": False,
                        "report_ts_check": "",
                        "release_locks": True,
                    }
                    _append_log(
                        log_path,
                        f"外部已归档自愈收敛：员工 `{wid}`（{conv_id}，原状态={orig_status}）已同步归档并释放遗留写锁。",
                    )
                    continue
        t_path = core.find_transcript_path(eff_brain, conv_id)
        events, max_step = core.load_transcript(t_path)
        conv_dir = os.path.join(eff_brain, conv_id)

        baseline_step = int(w_raw.get("baseline_step", -1))
        wd = core.analyze_watchdog(
            events=events,
            run_state=run_state,
            baseline_step=baseline_step,
            stall_minutes=stall_minutes,
            conv_dir=conv_dir,
            now_ts=now_epoch_val,
            dispatched_at=snap_dispatched_at,
            conv_id=conv_id,
        )
        health = core.analyze_context_health(
            events=events,
            conv_dir=conv_dir,
            app_data_dir=eff_app_data,
        )

        w_patch["last_run_state"] = run_state
        w_patch["last_seen_step"] = max_step
        w_patch["last_diagnosis"] = wd["diagnosis"]
        w_patch["last_health_level"] = health["health_level"]
        w_patch["last_context_usage_pct"] = health["context_usage_pct"]
        if wd.get("startup_error"):
            w_patch["last_startup_error"] = wd["startup_error"]
        if health.get("recent_stateful_tools"):
            w_patch["last_stateful_tools"] = health["recent_stateful_tools"]

        last_notified_step = w_raw.get("last_notified_step")
        last_notified_state = str(w_raw.get("last_notified_state") or "")
        diag = wd["diagnosis"]
        eff_status = orig_status
        stateful_note = ""
        if health.get("recent_stateful_tools"):
            stateful_note = f"（涉及活状态：{', '.join(health['recent_stateful_tools'])}）"

        # blocked 员工只有真实推进了新步骤（max_step > blocked_at_step）且无未解除阻塞信号时，才允许转 review 或自愈回 working
        raw_blocked_step = w_raw.get("blocked_at_step")
        if isinstance(raw_blocked_step, int):
            blocked_at_step = raw_blocked_step
        elif last_notified_state in ("WORKER_NOT_AWAKENED", "WORKER_STARTUP_ERROR"):
            blocked_at_step = baseline_step
        elif isinstance(w_raw.get("last_seen_step"), int):
            blocked_at_step = int(w_raw["last_seen_step"])
        else:
            blocked_at_step = baseline_step
        can_heal_from_blocked = (orig_status != "blocked") or (
            max_step > blocked_at_step and not wd.get("blocking_signals")
        )

        # review 态员工：仅在真实重新开工或推进新步骤时自愈/补推，绝不对静默待验刷屏
        has_notified_done_report = (
            isinstance(last_report, dict)
            and last_report.get("notified") is True
            and str(last_report.get("status") or "") == "done"
        )
        rep_notified_step = (
            int(last_report["reported_at_step"])
            if has_notified_done_report and isinstance(last_report.get("reported_at_step"), int)
            else None
        )
        review_ref_candidates = [
            x for x in (
                last_notified_step_int,
                rep_notified_step,
                int(w_raw["last_seen_step"]) if isinstance(w_raw.get("last_seen_step"), int) else None,
            )
            if x is not None
        ]
        review_ref_step = max(review_ref_candidates) if review_ref_candidates else baseline_step
        review_has_new_step = max_step > review_ref_step
        if has_notified_done_report and rep_notified_step is not None and review_has_new_step:
            # 正式 report-done 后的工具回显与最终纯文本总结不视为新开工，避免重复推 WORKER_DONE
            review_has_new_step = _has_post_report_activity(events, after_step=rep_notified_step)

        if orig_status == "review":
            can_reenter_working = (
                review_has_new_step
                if (has_notified_done_report and rep_notified_step is not None)
                else (
                    run_state == "RUN_STATE_RUNNING"
                    or diag in ("ACTIVE_BACKGROUND_TASK", "WAITING_SUBAGENT")
                )
            )
            if can_reenter_working and (
                run_state == "RUN_STATE_RUNNING"
                or diag in ("ACTIVE_RUNNING", "ACTIVE_BACKGROUND_TASK", "WAITING_SUBAGENT")
            ):
                eff_status = "working"
                w_patch["status"] = "working"
                w_patch["last_notified_state"] = ""
                w_patch["last_notified_step"] = None
            elif diag == "IDLE_DONE" and review_has_new_step:
                if not (last_notified_state == "WORKER_DONE" and last_notified_step == max_step):
                    eff_status = "review"
                    w_patch["status"] = "review"
                    w_patch["blocked_at_step"] = None
                    w_patch["last_notified_state"] = "WORKER_DONE"
                    w_patch["last_notified_step"] = max_step
                    preview = core.truncate_text(wd["latest_reply_preview"].replace("\n", " "), 180, compact=True)
                    summary = (preview or f"步数已推进至 {max_step}，请执行 audit/check 验收。") + stateful_note
                    new_events_to_add.append({
                        "type": "WORKER_DONE",
                        "worker_id": wid,
                        "display_role": w_raw.get("display_role") or w_raw.get("role") or wid,
                        "conversation_id": conv_id,
                        "step": max_step,
                        "summary": summary,
                        "created_at": core.now_iso(),
                    })
            elif diag == "STALLED_OR_BLOCKED" and (
                review_has_new_step or (not has_notified_done_report and wd.get("blocking_signals"))
            ):
                if not (last_notified_state == "WORKER_BLOCKED" and last_notified_step == max_step):
                    eff_status = "blocked"
                    w_patch["status"] = "blocked"
                    w_patch["blocked_at_step"] = max_step
                    w_patch["last_notified_state"] = "WORKER_BLOCKED"
                    w_patch["last_notified_step"] = max_step
                    sigs = "、".join(wd.get("blocking_signals") or []) or f"停滞超过 {stall_minutes} 分钟无新日志"
                    new_events_to_add.append({
                        "type": "WORKER_BLOCKED",
                        "worker_id": wid,
                        "display_role": w_raw.get("display_role") or w_raw.get("role") or wid,
                        "conversation_id": conv_id,
                        "step": max_step,
                        "summary": f"标题：{w_raw.get('title') or wid}；原因：{sigs}。{stateful_note}",
                        "created_at": core.now_iso(),
                    })
        elif diag == "IDLE_DONE":
            if can_heal_from_blocked and not (last_notified_state == "WORKER_DONE" and last_notified_step == max_step):
                eff_status = "review"
                w_patch["status"] = "review"
                w_patch["blocked_at_step"] = None
                w_patch["last_notified_state"] = "WORKER_DONE"
                w_patch["last_notified_step"] = max_step
                preview = core.truncate_text(wd["latest_reply_preview"].replace("\n", " "), 180, compact=True)
                summary = (preview or f"步数已推进至 {max_step}，请执行 audit/check 验收。") + stateful_note
                new_events_to_add.append({
                    "type": "WORKER_DONE",
                    "worker_id": wid,
                    "display_role": w_raw.get("display_role") or w_raw.get("role") or wid,
                    "conversation_id": conv_id,
                    "step": max_step,
                    "summary": summary,
                    "created_at": core.now_iso(),
                })

        elif diag == "STARTUP_ERROR":
            if not (last_notified_state == "WORKER_STARTUP_ERROR" and last_notified_step == baseline_step):
                eff_status = "blocked"
                w_patch["status"] = "blocked"
                w_patch["blocked_at_step"] = baseline_step
                w_patch["last_notified_state"] = "WORKER_STARTUP_ERROR"
                w_patch["last_notified_step"] = baseline_step
                err_txt = str(wd.get("startup_error") or "未知启动错误")
                new_events_to_add.append({
                    "type": "WORKER_STARTUP_ERROR",
                    "worker_id": wid,
                    "display_role": w_raw.get("display_role") or w_raw.get("role") or wid,
                    "conversation_id": conv_id,
                    "step": baseline_step,
                    "summary": f"标题：{w_raw.get('title') or wid}；首步报错：{err_txt}",
                    "created_at": core.now_iso(),
                })

        elif diag == "IDLE_NOT_AWAKENED":
            if not (last_notified_state == "WORKER_NOT_AWAKENED" and last_notified_step == baseline_step):
                eff_status = "blocked"
                w_patch["status"] = "blocked"
                w_patch["blocked_at_step"] = baseline_step
                w_patch["last_notified_state"] = "WORKER_NOT_AWAKENED"
                w_patch["last_notified_step"] = baseline_step
                new_events_to_add.append({
                    "type": "WORKER_NOT_AWAKENED",
                    "worker_id": wid,
                    "display_role": w_raw.get("display_role") or w_raw.get("role") or wid,
                    "conversation_id": conv_id,
                    "step": baseline_step,
                    "summary": (
                        f"标题：{w_raw.get('title') or wid}；"
                        f"派单后超过 {core.UNAWAKENED_GRACE_SECONDS}s 仍无新步骤（未发现启动报错），请人工在对应对话轻推唤醒。"
                    ),
                    "created_at": core.now_iso(),
                })

        elif diag == "STALLED_OR_BLOCKED":
            if not (last_notified_state == "WORKER_BLOCKED" and last_notified_step == max_step):
                eff_status = "blocked"
                w_patch["status"] = "blocked"
                w_patch["blocked_at_step"] = max_step
                w_patch["last_notified_state"] = "WORKER_BLOCKED"
                w_patch["last_notified_step"] = max_step
                sigs = "、".join(wd.get("blocking_signals") or []) or f"停滞超过 {stall_minutes} 分钟无新日志"
                new_events_to_add.append({
                    "type": "WORKER_BLOCKED",
                    "worker_id": wid,
                    "display_role": w_raw.get("display_role") or w_raw.get("role") or wid,
                    "conversation_id": conv_id,
                    "step": max_step,
                    "summary": f"标题：{w_raw.get('title') or wid}；原因：{sigs}。{stateful_note}",
                    "created_at": core.now_iso(),
                })

        elif orig_status == "blocked" and diag in ("ACTIVE_RUNNING", "ACTIVE_BACKGROUND_TASK", "WAITING_SUBAGENT"):
            if can_heal_from_blocked:
                eff_status = "working"
                w_patch["status"] = "working"
                w_patch["blocked_at_step"] = None
                w_patch["last_notified_state"] = ""
                w_patch["last_notified_step"] = None

        if health.get("should_rotate") and w_raw.get("watermark_warned_conv_id") != conv_id:
            w_patch["watermark_warned_conv_id"] = conv_id
            new_events_to_add.append({
                "type": "WORKER_HIGH_WATERMARK",
                "worker_id": wid,
                "display_role": w_raw.get("display_role") or w_raw.get("role") or wid,
                "conversation_id": conv_id,
                "step": max_step,
                "summary": (
                    f"占用 {health['context_usage_pct']}% | 健康={health['health_level']} | "
                    f"污染={health['pollution_level']}（压缩 {health['compaction_count']} 次）。{stateful_note}"
                ),
                "created_at": core.now_iso(),
            })

        if eff_status == "working":
            working_count += 1

        worker_updates[wid] = {
            "conv_id": conv_id,
            "dispatched_at": snap_dispatched_at,
            "patch": w_patch,
            "report_mark_notified": False,
            "report_ts_check": "",
        }

    # 已验收/已归档员工尾句自动补消未读小蓝点（严格幂等防刷 RPC，绝不触碰 working/review/blocked）
    if idle_unread_candidates:
        traj_res = core.fetch_all_trajectory_summaries()
        if traj_res.get("ok"):
            summaries = traj_res.get("summaries") or {}
            for wid, w_raw in idle_unread_candidates:
                conv_id_idle = str(w_raw.get("conversation_id") or "").strip()
                snap_disp_idle = str(w_raw.get("dispatched_at") or "")
                summary = summaries.get(conv_id_idle)
                if not isinstance(summary, dict):
                    continue
                info = core.extract_trajectory_unread_info(summary)
                if not info["is_idle"] or not info["needs_mark_read"]:
                    continue
                last_mod = info["last_modified_time"]
                prev_marked_mod = str(w_raw.get("last_marked_read_modified_time") or "")
                if last_mod and last_mod == prev_marked_mod:
                    continue
                if not last_mod and info["marked_as_unread"] and prev_marked_mod == "__marked_unread_cleared__":
                    continue
                mr = core.mark_conversation_read(conv_id_idle, last_modified_time=last_mod)
                if mr.get("ok"):
                    marked_read_count += 1
                    idle_patch: Dict[str, Any] = {
                        "last_marked_read_at": core.now_iso(),
                        "last_marked_read_modified_time": last_mod or "__marked_unread_cleared__",
                    }
                    worker_updates[wid] = {
                        "conv_id": conv_id_idle,
                        "dispatched_at": snap_disp_idle,
                        "patch": idle_patch,
                        "report_mark_notified": False,
                        "report_ts_check": "",
                    }

    ceo_patch: Dict[str, Any] = {}
    ceo_events_cached: Optional[List[Dict[str, Any]]] = None
    ceo_t_path_cached: Optional[str] = core.find_transcript_path(eff_brain, ceo_conv_snapshot) if ceo_conv_snapshot else None
    if check_ceo_health and ceo_conv_snapshot:
        ceo_events, ceo_max_step = core.load_transcript(ceo_t_path_cached)
        ceo_events_cached = ceo_events
        ceo_health = core.analyze_context_health(
            events=ceo_events,
            conv_dir=os.path.join(eff_brain, ceo_conv_snapshot),
            app_data_dir=eff_app_data,
        )
        ceo_patch["ceo_last_health_level"] = ceo_health["health_level"]
        ceo_patch["ceo_last_context_usage_pct"] = ceo_health["context_usage_pct"]
        if (
            (ceo_health["context_usage_pct"] >= 75.0 or ceo_health["health_level"] == "CRITICAL")
            and ceo_warned_snapshot != ceo_conv_snapshot
        ):
            ceo_patch["ceo_watermark_warned_conv_id"] = ceo_conv_snapshot
            new_events_to_add.append({
                "type": "CEO_HIGH_WATERMARK",
                "worker_id": "控制台",
                "display_role": "项目控制台",
                "conversation_id": ceo_conv_snapshot,
                "step": ceo_max_step,
                "summary": (
                    f"占用 {ceo_health['context_usage_pct']}% | 健康={ceo_health['health_level']} | "
                    f"污染={ceo_health['pollution_level']}（压缩 {ceo_health['compaction_count']} 次）。"
                ),
                "created_at": core.now_iso(),
            })

    # 0-Token 本地切模评估：克制触发 + 严格去重防刷屏；仅在真实送达成功后落盘冷却，严禁守护擅自切模
    model_advice_evaluated = False
    model_advice_action = "none"
    model_advice_has_active_work = False
    is_company_archived = bool(company.get("archived")) or str(company.get("status") or "").strip().lower() == "archived"
    if ceo_conv_snapshot and not is_company_archived:
        try:
            prev_working_count = int(company.get("daemon_last_working_count") or 0)
        except (TypeError, ValueError):
            prev_working_count = 0
        try:
            cycles_since_eval = int(company.get("daemon_cycles_since_model_eval") or 0) + 1
        except (TypeError, ValueError):
            cycles_since_eval = 1
        last_eval_dt = core.parse_iso_datetime(str(company.get("daemon_last_model_eval_at") or "").strip())
        eval_elapsed: Optional[float] = (now_epoch_val - last_eval_dt.timestamp()) if last_eval_dt is not None else None
        has_worker_events = any(
            str(ev.get("type") or "").startswith("WORKER_")
            for ev in new_events_to_add
        )
        last_eval_ceo_id = str(company.get("daemon_last_model_eval_ceo_id") or "").strip()
        ceo_switched = bool(last_eval_ceo_id and last_eval_ceo_id != ceo_conv_snapshot)
        concurrency_trigger = working_count >= 3 or (working_count > prev_working_count and working_count > 0)
        just_became_idle = prev_working_count > 0 and working_count == 0
        first_eval = last_eval_dt is None
        model_advice_has_active_work = bool(working_count > 0 or has_worker_events or concurrency_trigger)
        # 仅当存在干活中的活跃员工时允许纯周期性评估；全员空闲时绝不因历史 transcript 持续周期重评唤醒
        periodic_trigger = bool(
            working_count > 0
            and (
                cycles_since_eval >= MODEL_ADVICE_EVAL_MIN_CYCLES
                or eval_elapsed is None
                or eval_elapsed < 0.0
                or eval_elapsed >= MODEL_ADVICE_EVAL_MIN_INTERVAL_SECONDS
            )
        )
        if working_count != prev_working_count:
            ceo_patch["daemon_last_working_count"] = working_count
        if first_eval or ceo_switched or has_worker_events or concurrency_trigger or just_became_idle or periodic_trigger:
            ceo_patch["daemon_cycles_since_model_eval"] = 0
            ceo_patch["daemon_last_model_eval_at"] = _epoch_to_iso(now_epoch_val) if now_ts is not None else core.now_iso()
            ceo_patch["daemon_last_model_eval_ceo_id"] = ceo_conv_snapshot
            try:
                comp_for_advice = _build_company_snapshot_for_model_advice(company, cid, worker_updates)
                if ceo_events_cached is None and ceo_t_path_cached:
                    ceo_events_cached, _ = core.load_transcript(ceo_t_path_cached)
                advice = core.recommend_console_model(
                    comp_for_advice,
                    events=ceo_events_cached,
                    brain_root=eff_brain,
                    app_data_dir=eff_app_data,
                    now_ts=now_epoch_val,
                )
                model_advice_evaluated = True
                if isinstance(advice, dict):
                    action = str(advice.get("auto_action") or "none").strip()
                    model_advice_action = action
                    if advice.get("auto_eligible") is True and action in ("upgrade", "downgrade"):
                        metrics = advice.get("metrics") if isinstance(advice.get("metrics"), dict) else {}
                        try:
                            total_turns_val = int(metrics.get("total_turns") or 0)
                        except (TypeError, ValueError):
                            total_turns_val = 0
                        if _should_notify_model_advice(
                            company.get("last_model_advice_notified"),
                            ceo_conv_snapshot,
                            action,
                            total_turns_val,
                            now_epoch_val,
                            has_active_work=model_advice_has_active_work,
                        ):
                            target_label = str(
                                advice.get("recommended_model_label")
                                or advice.get("recommended_model")
                                or ("Gemini Neon (High)" if action == "upgrade" else "Gemini Helium (High)")
                            ).strip()
                            reason_txt = str(advice.get("auto_reason") or "").strip()
                            if not reason_txt:
                                reason_list = advice.get("reasons") or []
                                reason_txt = "、".join(str(x) for x in reason_list[:2] if x) or "命中自动切模条件"
                            ev_ts = _epoch_to_iso(now_epoch_val) if now_ts is not None else core.now_iso()
                            summary_txt = (
                                f"自动切模就绪={action} | 目标模型={target_label} | 原因：{reason_txt}。"
                                "请立即运行 `auto-switch` 完成自动置顶切模。"
                            )
                            new_events_to_add.append({
                                "type": MODEL_ADVICE_EVENT_TYPE,
                                "worker_id": "控制台",
                                "display_role": "项目控制台",
                                "conversation_id": ceo_conv_snapshot,
                                "step": f"model_advice:{action}:{total_turns_val}",
                                "direction": action,
                                "target_model": str(advice.get("recommended_model") or ""),
                                "total_turns": total_turns_val,
                                "summary": summary_txt,
                                "created_at": ev_ts,
                            })
            except Exception as exc:
                _append_log(log_path, f"守护切模评估异常（已忽略不影响主巡检）: {type(exc).__name__}: {exc}")
        elif working_count > 0:
            ceo_patch["daemon_cycles_since_model_eval"] = cycles_since_eval

    # 独立轻量心跳文件（不抢全局锁，彻底避免空闲轮询刷盘主账本）
    hb_ts = _epoch_to_iso(now_epoch_val) if now_ts is not None else core.now_iso()
    try:
        core.write_daemon_heartbeat(state_dir, cid, heartbeat_at=hb_ts, pid=os.getpid())
    except Exception as exc:
        _append_log(log_path, f"写入守护心跳文件失败（已忽略不影响主巡检）: {type(exc).__name__}: {exc}")

    # 仅在确实存在状态/事件变更时才获取全局锁并写 state.json；空闲轮询 0 次写主账本
    has_state_mutation = bool(worker_updates or new_events_to_add or ceo_patch)
    if has_state_mutation:
        def _merge_poll(st: Dict[str, Any]) -> Dict[str, Any]:
            companies = st.setdefault("companies", {})
            comp = companies.get(cid)
            if not isinstance(comp, dict):
                return {"missing": True}
            comp_workers = comp.setdefault("workers", {})
            for w_id, upd in worker_updates.items():
                cur_w = comp_workers.get(w_id)
                if not isinstance(cur_w, dict):
                    continue
                if str(cur_w.get("conversation_id") or "").strip() != upd["conv_id"]:
                    continue
                if str(cur_w.get("dispatched_at") or "") != upd["dispatched_at"]:
                    continue
                if upd.get("release_locks"):
                    core.release_worker_locks(comp, w_id)
                for pk, pv in upd["patch"].items():
                    if pv is None and pk == "blocked_at_step":
                        cur_w.pop("blocked_at_step", None)
                    else:
                        cur_w[pk] = pv
                if upd["report_mark_notified"]:
                    cur_rep = cur_w.get("last_report")
                    if isinstance(cur_rep, dict) and str(cur_rep.get("reported_at") or "") == upd["report_ts_check"]:
                        cur_rep["notified"] = True

            for ck, cv in ceo_patch.items():
                comp[ck] = cv

            cur_pending: List[Dict[str, Any]] = list(comp.get("pending_events") or [])
            cur_keys = {_event_dedup_key(e) for e in cur_pending}
            pending_advice_dirs = {
                (str(e.get("conversation_id") or "").strip(), str(e.get("direction") or "").strip())
                for e in cur_pending
                if str(e.get("type") or "") == MODEL_ADVICE_EVENT_TYPE
            }
            added = 0
            enqueue_ts = core.now_iso()
            for ev in new_events_to_add:
                if str(ev.get("type") or "") == MODEL_ADVICE_EVENT_TYPE:
                    adv_key = (str(ev.get("conversation_id") or "").strip(), str(ev.get("direction") or "").strip())
                    if adv_key in pending_advice_dirs:
                        continue
                    if not _should_notify_model_advice(
                        comp.get("last_model_advice_notified"),
                        adv_key[0],
                        adv_key[1],
                        int(ev.get("total_turns") or 0),
                        now_epoch_val,
                        has_active_work=model_advice_has_active_work,
                    ):
                        continue
                    pending_advice_dirs.add(adv_key)
                key = _event_dedup_key(ev)
                if key in cur_keys:
                    continue
                cur_keys.add(key)
                ev.setdefault("enqueued_at", enqueue_ts)
                cur_pending.append(ev)
                added += 1
            comp["pending_events"] = cur_pending
            unnotified_review_count = 0
            for _w in comp_workers.values():
                if not isinstance(_w, dict):
                    continue
                if str(_w.get("status") or "") != "review":
                    continue
                _rep = _w.get("last_report")
                if isinstance(_rep, dict) and _rep.get("notified") is False and not _is_report_stale(_rep, _w):
                    unnotified_review_count += 1
            return {
                "missing": False,
                "new_events": added,
                "events_to_send": list(cur_pending),
                "ceo_conv_id": str(comp.get("ceo_conversation_id") or "").strip(),
                "company_name": str(comp.get("name") or cid),
                "unnotified_review_count": unnotified_review_count,
                "activity_counts": core.count_console_activity_workers(comp),
            }

        _, merge_res = core.update_state(state_dir, _merge_poll)
        if merge_res.get("missing"):
            return {"ok": False, "error": f"project not found: {cid}"}
    else:
        cur_pending_snap = list(company.get("pending_events") or [])
        unnotified_review_snap = 0
        for _w in workers_snapshot.values():
            if not isinstance(_w, dict):
                continue
            if str(_w.get("status") or "") != "review":
                continue
            _rep = _w.get("last_report")
            if isinstance(_rep, dict) and _rep.get("notified") is False and not _is_report_stale(_rep, _w):
                unnotified_review_snap += 1
        merge_res = {
            "missing": False,
            "new_events": 0,
            "events_to_send": cur_pending_snap,
            "ceo_conv_id": ceo_conv_snapshot,
            "company_name": str(company.get("name") or cid),
            "unnotified_review_count": unnotified_review_snap,
            "activity_counts": core.count_console_activity_workers(company),
        }

    new_events_count = int(merge_res["new_events"])
    events_to_send: List[Dict[str, Any]] = merge_res["events_to_send"]
    ceo_conv_id = str(merge_res["ceo_conv_id"] or "")
    company_name = str(merge_res["company_name"] or cid)
    badge_working_count, badge_blocked_count = merge_res["activity_counts"]
    badge_res = core.sync_console_activity_badge(state_dir, cid)
    title_badge_changed = bool(isinstance(badge_res, dict) and badge_res.get("changed"))

    # 锁外投递战报（透传双模型配置，失败/缺失则降级纯文本并记告警日志）
    delivered = False
    model_advice_delivered = False
    delivery_deferred = False
    debounce_deferred = False
    delivery_error = ""
    pending_count_after = len(events_to_send)

    if events_to_send and ceo_conv_id:
        # 完工合并冷却窗口：仅当全部为普通 WORKER_DONE、仍有其他 working 员工、且未超冷却窗口时暂缓一次
        all_routine_done = all(str(ev.get("type") or "") == "WORKER_DONE" for ev in events_to_send)
        eff_debounce = max(0, int(debounce_seconds))
        if eff_debounce > 0 and all_routine_done and working_count > 0:
            oldest_ts: Optional[float] = None
            for ev in events_to_send:
                ts_str = str(ev.get("enqueued_at") or ev.get("created_at") or "").strip()
                dt = core.parse_iso_datetime(ts_str)
                if dt is not None:
                    ev_ts = dt.timestamp()
                    if oldest_ts is None or ev_ts < oldest_ts:
                        oldest_ts = ev_ts
            if oldest_ts is not None and (now_epoch_val - oldest_ts) < eff_debounce:
                delivery_deferred = True
                debounce_deferred = True

        if not debounce_deferred:
            ceo_rpc = core.fetch_conversation_state(ceo_conv_id)
            rpc_calls_made += 1
            ceo_rpc_err = str(ceo_rpc.get("error") or "") if isinstance(ceo_rpc, dict) else ""
            if _is_fatal_rpc_error(ceo_rpc_err):
                rpc_fatal_errors.append(ceo_rpc_err)
            ceo_run_state = core.extract_run_state(ceo_rpc)
            if ceo_run_state == "RUN_STATE_IDLE":
                custom_agent_spec = None
                cascade_config = None
                try:
                    ceo_t_path = core.find_transcript_path(eff_brain, ceo_conv_id)
                    ceo_evs, _ = core.load_transcript(ceo_t_path)
                    src_cfg = core.extract_source_execution_config(ceo_conv_id, ceo_evs)
                    custom_agent_spec, cascade_config = core.build_cascade_message_config(src_cfg)
                    if custom_agent_spec is None and cascade_config is None:
                        _append_log(log_path, f"战报投递告警：未能从控制台 {ceo_conv_id} 提取到有效模型配置，将降级纯文本发送。")
                except Exception as exc:
                    _append_log(log_path, f"战报投递告警：提取控制台模型配置异常 ({type(exc).__name__}: {exc})，将降级纯文本发送。")
                    custom_agent_spec = None
                    cascade_config = None

                msg_text = format_digest_message(company_name, cid, events_to_send)
                send_res = core.send_message_to_conversation(
                    ceo_conv_id,
                    msg_text,
                    custom_agent_spec=custom_agent_spec,
                    cascade_config=cascade_config,
                )
                if send_res.get("ok"):
                    delivered = True
                    sent_fps = {_event_fingerprint(e) for e in events_to_send}
                    sent_count = len(events_to_send)
                    sent_advice_events = [
                        e for e in events_to_send
                        if str(e.get("type") or "") == MODEL_ADVICE_EVENT_TYPE
                    ]
                    sent_advice_ts = _epoch_to_iso(now_epoch_val) if now_ts is not None else core.now_iso()
                    model_advice_delivered = bool(sent_advice_events)

                    # 锁内事务 2：按事件指纹精准移除已发条目，保留投递期间并发新增的事件；仅在此刻落盘切模冷却
                    def _prune_sent(st: Dict[str, Any]) -> int:
                        comp = (st.get("companies") or {}).get(cid)
                        if not isinstance(comp, dict):
                            return 0
                        cur_pending = list(comp.get("pending_events") or [])
                        remaining = [e for e in cur_pending if _event_fingerprint(e) not in sent_fps]
                        comp["pending_events"] = remaining
                        if sent_advice_events:
                            latest_adv = sent_advice_events[-1]
                            try:
                                adv_turns = int(latest_adv.get("total_turns") or 0)
                            except (TypeError, ValueError):
                                adv_turns = 0
                            comp["last_model_advice_notified"] = {
                                "ceo_conversation_id": str(latest_adv.get("conversation_id") or "").strip(),
                                "direction": str(latest_adv.get("direction") or "").strip(),
                                "total_turns": adv_turns,
                                "notified_at": sent_advice_ts,
                            }
                        comp["last_digest_sent_at"] = core.now_iso()
                        comp["last_digest_count"] = sent_count
                        return len(remaining)

                    _, pending_count_after = core.update_state(state_dir, _prune_sent)
                else:
                    delivery_error = str(send_res.get("error") or "send failed")
                    if _is_fatal_rpc_error(delivery_error):
                        rpc_fatal_errors.append(delivery_error)
                    _append_log(log_path, f"战报投递失败：{delivery_error}")
            else:
                delivery_deferred = True

    rpc_fatal_error = ""
    if rpc_fatal_errors and (rpc_calls_made == 0 or len(rpc_fatal_errors) >= rpc_calls_made):
        rpc_fatal_error = rpc_fatal_errors[0]
    elif delivery_error and _is_fatal_rpc_error(delivery_error):
        rpc_fatal_error = delivery_error

    return {
        "ok": True,
        "company_id": cid,
        "ceo_conversation_id": ceo_conv_id,
        "working_count": working_count,
        "blocked_count": badge_blocked_count,
        "badge_working_count": badge_working_count,
        "title_badge_changed": title_badge_changed,
        "new_events": new_events_count,
        "pending_count": pending_count_after,
        "delivered": delivered,
        "delivery_deferred": delivery_deferred,
        "debounce_deferred": debounce_deferred,
        "delivery_error": delivery_error,
        "rpc_fatal_error": rpc_fatal_error,
        "marked_read_count": marked_read_count,
        "unnotified_review_count": int(merge_res.get("unnotified_review_count", 0)),
        "model_advice_evaluated": model_advice_evaluated,
        "model_advice_action": model_advice_action,
        "model_advice_notified": model_advice_delivered,
    }


def _is_daemon_pid_running(pid: int) -> bool:
    """确认 PID 存活且确实为 console_daemon.py 进程（防崩溃后 PID 被无关进程复用误判存活）。

    当无法获取命令行（返回 None，如偶发超时或权限受限）时保守判定为存活，避免放行双守护并跑。
    """
    if not isinstance(pid, int) or pid <= 0:
        return False
    if not core.is_pid_alive(pid):
        return False
    cmdline = core.get_process_command_line(pid)
    if cmdline is None:
        return True
    return "console_daemon.py" in cmdline.lower()


def _reconcile_requested_ceo_archives_safe(
    state_dir: str,
    company_id: str,
    log_path: str,
) -> int:
    """低频静默核实并补齐自交班时已标记 archive_requested 且宿主已归档的历史控制台记录。"""
    try:
        st = core.load_state(state_dir, include_archived=False)
        comp = (st.get("companies") or {}).get(company_id)
        if not isinstance(comp, dict):
            return 0
        active_ceo = str(comp.get("ceo_conversation_id") or "").strip()
        targets: List[Tuple[str, Any]] = []
        for h in (comp.get("ceo_history") or []):
            if not isinstance(h, dict):
                continue
            if h.get("archived") is not False:
                continue
            if h.get("archive_requested") is not True:
                continue
            h_cid = str(h.get("conversation_id") or "").strip()
            if not h_cid or h_cid == active_ceo:
                continue
            targets.append((h_cid, h.get("generation")))
        if not targets:
            return 0
        backfilled: Dict[str, str] = {}
        now_ts = core.now_iso()
        for h_cid, _ in targets:
            rpc_data = core.fetch_conversation_state(h_cid)
            if not isinstance(rpc_data, dict) or "error" in rpc_data:
                continue
            conv_obj = core.extract_conversation_obj(rpc_data)
            if not isinstance(conv_obj, dict):
                continue
            ann = conv_obj.get("annotations") if isinstance(conv_obj.get("annotations"), dict) else {}
            if ann.get("archived") is True:
                backfilled[h_cid] = now_ts
        if not backfilled:
            return 0

        def _commit_backfill(cur_st: Dict[str, Any]) -> int:
            c_obj = (cur_st.get("companies") or {}).get(company_id)
            if not isinstance(c_obj, dict):
                return 0
            count = 0
            for h in (c_obj.get("ceo_history") or []):
                if not isinstance(h, dict):
                    continue
                h_cid = str(h.get("conversation_id") or "").strip()
                if h_cid in backfilled and h.get("archived") is False:
                    h["archived"] = True
                    h["archived_at"] = backfilled[h_cid]
                    h["archive_backfilled"] = True
                    count += 1
            if count:
                c_obj["updated_at"] = now_ts
            return count

        _, filled_cnt = core.update_state(state_dir, _commit_backfill)
        if filled_cnt:
            _append_log(log_path, f"自交班归档状态自动对账补标：{filled_cnt} 条历史班次已确认归档。")
        return int(filled_cnt or 0)
    except Exception as exc:
        _append_log(log_path, f"自交班归档状态对账异常（已忽略）: {type(exc).__name__}: {exc}")
        return 0


def _write_pid_file(pid_path: str) -> None:
    """原子写入 PID 文件（mkstemp + flush + fsync + os.replace，带 Windows 短暂重试）。"""
    pid_dir = os.path.dirname(os.path.abspath(pid_path))
    os.makedirs(pid_dir, exist_ok=True)
    payload = str(os.getpid())
    last_exc: Optional[Exception] = None
    for attempt in range(6):
        fd = -1
        tmp_path = ""
        try:
            fd, tmp_path = tempfile.mkstemp(dir=pid_dir, prefix=".daemon_pid_", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fd = -1
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, pid_path)
            return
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
    raise RuntimeError(f"原子写入 PID 文件失败 ({pid_path}): {last_exc}")


def _try_acquire_and_write_pid(pid_path: str, log_path: str) -> bool:
    """在公司目录进程锁内执行单实例检查（含命令行校验）并原子写入 PID 文件。"""
    lock_dir = os.path.dirname(os.path.abspath(pid_path))
    os.makedirs(lock_dir, exist_ok=True)
    with core.state_file_lock(lock_dir, timeout=10.0):
        if os.path.isfile(pid_path):
            try:
                with open(pid_path, "r", encoding="utf-8") as fh:
                    existing_pid = int((fh.read() or "0").strip() or 0)
                if existing_pid > 0 and existing_pid != os.getpid():
                    if _is_daemon_pid_running(existing_pid):
                        _append_log(log_path, f"已有守护进程存活 (pid={existing_pid})，当前实例退出。")
                        return False
                    _append_log(log_path, f"接管上次非优雅退出守护（stale pid={existing_pid}）")
            except (OSError, ValueError):
                pass
        _write_pid_file(pid_path)
        return True


def _cleanup_pid_file(pid_path: str) -> None:
    try:
        if os.path.isfile(pid_path):
            with open(pid_path, "r", encoding="utf-8") as fh:
                recorded = int((fh.read() or "0").strip() or 0)
            if recorded == os.getpid():
                os.remove(pid_path)
    except Exception:
        pass


def main() -> int:
    core.configure_utf8_stdio()
    parser = argparse.ArgumentParser(description="项目控制台零轮询后台守护进程")
    parser.add_argument("--company-id", required=True, help="项目 ID")
    parser.add_argument("--state-dir", default="", help="状态目录覆盖")
    parser.add_argument("--interval", type=int, default=15, help="轮询间隔秒数（默认 15）")
    parser.add_argument("--idle-exit-minutes", type=int, default=30, help="全员空闲后自动退出分钟数（默认 30）")
    parser.add_argument("--stall-minutes", type=int, default=5, help="停滞阻塞阈值分钟数（默认 5）")
    parser.add_argument("--debounce-seconds", type=int, default=DEFAULT_DEBOUNCE_SECONDS, help="多路完工合并冷却窗口秒数（默认 45，设为 0 关闭）")
    parser.add_argument("--once", action="store_true", help="仅执行一轮巡检后退出")
    args = parser.parse_args()

    state_dir = core.get_state_dir(args.state_dir or None)
    company_id = args.company_id.strip()
    pid_path = core.get_daemon_pid_path(state_dir, company_id)
    log_path = core.get_daemon_log_path(state_dir, company_id)

    if args.once:
        res = run_poll_cycle(
            state_dir=state_dir,
            company_id=company_id,
            check_ceo_health=True,
            stall_minutes=args.stall_minutes,
            debounce_seconds=args.debounce_seconds,
        )
        print(res)
        return 0 if res.get("ok") else 1

    if not _try_acquire_and_write_pid(pid_path, log_path):
        return 0
    _append_log(log_path, f"守护进程启动 pid={os.getpid()} project={company_id} interval={args.interval}s")

    stop_event = threading.Event()
    received_signal: List[str] = []

    def _handle_stop_signal(signum: int, _frame: Any) -> None:
        try:
            sig_name = signal.Signals(signum).name
        except Exception:
            sig_name = str(signum)
        if not received_signal:
            received_signal.append(sig_name)
        stop_event.set()

    for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig_obj = getattr(signal, sig_name, None)
        if sig_obj is not None:
            try:
                signal.signal(sig_obj, _handle_stop_signal)
            except (OSError, ValueError, RuntimeError):
                pass

    idle_since: Optional[float] = None
    last_auto_archive_at: float = time.monotonic()
    cycle = 0
    consecutive_rpc_failures = 0
    interval = max(5, int(args.interval))
    idle_exit_sec = max(1, int(args.idle_exit_minutes)) * 60

    try:
        while not stop_event.is_set():
            cycle += 1
            if cycle == 1:
                _reconcile_requested_ceo_archives_safe(state_dir, company_id, log_path)
            try:
                res = run_poll_cycle(
                    state_dir=state_dir,
                    company_id=company_id,
                    check_ceo_health=(cycle == 1 or cycle % 5 == 0),
                    stall_minutes=args.stall_minutes,
                    debounce_seconds=args.debounce_seconds,
                )
                if not res.get("ok"):
                    _append_log(log_path, f"巡检返回异常: {res.get('error')}")
                    break
                rpc_fatal = str(res.get("rpc_fatal_error") or "").strip()
                if rpc_fatal:
                    consecutive_rpc_failures += 1
                    _append_log(
                        log_path,
                        f"cycle={cycle} RPC 连接/鉴权失败 ({consecutive_rpc_failures}/{MAX_CONSECUTIVE_RPC_FAILURES}): {rpc_fatal}",
                    )
                    if consecutive_rpc_failures >= MAX_CONSECUTIVE_RPC_FAILURES:
                        _append_log(
                            log_path,
                            f"连续 {consecutive_rpc_failures} 次 RPC 连接拒绝或鉴权失败（宿主可能已重启导致端口/Token 变更），守护进程自动优雅退出并清理 PID 文件。",
                        )
                        break
                else:
                    consecutive_rpc_failures = 0
                if (
                    res.get("new_events")
                    or res.get("delivered")
                    or res.get("delivery_error")
                    or res.get("marked_read_count")
                    or res.get("title_badge_changed")
                ):
                    _append_log(
                        log_path,
                        f"cycle={cycle} working={res.get('working_count')} "
                        f"blocked={res.get('blocked_count', 0)} "
                        f"new={res.get('new_events')} pending={res.get('pending_count')} "
                        f"delivered={res.get('delivered')} deferred={res.get('delivery_deferred')} "
                        f"marked_read={res.get('marked_read_count', 0)} "
                        f"badge_changed={res.get('title_badge_changed', False)} "
                        f"err={res.get('delivery_error')}",
                    )
                # 低频自动归档兜底清扫（每 AUTO_ARCHIVE_SWEEP_INTERVAL_SECONDS 秒执行一次，绝不重置 idle_since）
                now_mono = time.monotonic()
                all_idle_now = (
                    res.get("working_count", 0) == 0
                    and res.get("blocked_count", 0) == 0
                    and res.get("pending_count", 0) == 0
                    and res.get("unnotified_review_count", 0) == 0
                )
                will_idle_exit = bool(all_idle_now and idle_since is not None and now_mono - idle_since >= idle_exit_sec)
                if not will_idle_exit and now_mono - last_auto_archive_at >= AUTO_ARCHIVE_SWEEP_INTERVAL_SECONDS:
                    last_auto_archive_at = now_mono
                    _run_auto_archive_sweep_safe(state_dir, company_id, log_path, reason="periodic")
                    _reconcile_requested_ceo_archives_safe(state_dir, company_id, log_path)

                if all_idle_now:
                    if idle_since is None:
                        idle_since = now_mono
                    elif will_idle_exit:
                        exit_idle_hours = _compute_idle_exit_archive_hours(idle_exit_sec)
                        _run_auto_archive_sweep_safe(
                            state_dir,
                            company_id,
                            log_path,
                            reason="idle_exit",
                            idle_hours=exit_idle_hours,
                        )
                        core.sync_console_activity_badge(state_dir, company_id)
                        _append_log(log_path, f"连续空闲超过 {args.idle_exit_minutes} 分钟，自动优雅退出。")
                        break
                else:
                    idle_since = None
            except Exception as exc:
                _append_log(log_path, f"cycle={cycle} 未捕获异常: {type(exc).__name__}: {exc}")

            stop_event.wait(interval)
        if received_signal:
            _append_log(log_path, f"收到退场信号 ({received_signal[0]})，优雅退出。")
    finally:
        try:
            st_exit = core.load_state(state_dir, include_archived=False)
            _, comp_exit = core.resolve_company(st_exit, company_id)
            if isinstance(comp_exit, dict):
                w_exit, b_exit = core.count_console_activity_workers(comp_exit)
                if w_exit == 0 and b_exit == 0:
                    core.sync_console_activity_badge(state_dir, company_id)
        except Exception:
            pass
        _cleanup_pid_file(pid_path)
        _append_log(log_path, f"守护进程已退出 pid={os.getpid()}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
