#!/usr/bin/env python3
"""项目控制台 (Project Console) 底层核心统一门面（Facade）。

本模块保留 100% 向后兼容的全部常量、异常类与函数导出；具体实现已按职责拆分为：
- console_state.py：账本路径、原子 JSON 读写、跨进程文件锁、写锁（含跨项目同仓互斥）与进程探测；
- console_rpc.py：本地 LS RPC 通信、会话读写、模型配置解析与双模型/单模型配置构造；
- console_git.py：路径 URI 编码、Git Worktree 创建/清理、脏区隔离审计与只读 Shell 写命令扫描；
- console_analytics.py：Transcript 解析、上下文健康度评估、看门狗诊断、本地校准与自迭代体检。
"""

import os
import sys
from typing import Any, Dict, List, Optional, Tuple

from console_state import (  # noqa: F401
    ARCHIVE_ACTIVE_STATUSES,
    CONSTRAINTS_FILENAME,
    CONSOLE_ACTIVITY_BADGE_RE,
    DAEMON_LOG_FILENAME,
    DAEMON_PID_FILENAME,
    DAEMON_HEARTBEAT_FILENAME,
    WORKERS_ARCHIVE_FILENAME,
    DEFAULT_HIGH_WATER_ARCHIVE_PCT,
    DEFAULT_IDLE_ARCHIVE_HOURS,
    DEFAULT_MAX_IDLE_KEEP,
    EVOLVE_STATE_FILENAME,
    FALLBACK_PROFILE_FILENAME,
    IDLE_REPORT_FRESH_SECONDS,
    IDLE_REPORT_FUTURE_SKEW_SECONDS,
    PROFILE_FILENAME,
    STATE_FILENAME,
    STATE_LOCK_FILENAME,
    CompanyNotFoundError,
    _THREAD_LOCKS,
    _THREAD_LOCKS_GUARD,
    _atomic_write_json,
    _get_thread_lock,
    _save_state_unlocked,
    acquire_write_lock,
    compute_worker_idle_hours,
    configure_utf8_stdio,
    count_console_activity_workers,
    empty_state,
    fcntl,
    format_console_activity_title,
    format_console_title,
    format_handed_off_title,
    format_idle_duration,
    get_app_data_dir,
    get_brain_root,
    get_company_dir,
    get_constraints_path,
    get_current_conversation_id,
    get_current_project_id,
    get_daemon_log_path,
    get_daemon_pid_path,
    get_daemon_heartbeat_path,
    get_daemon_last_heartbeat_at,
    get_workers_archive_path,
    get_company_workers_merged,
    write_daemon_heartbeat,
    read_daemon_heartbeat,
    load_workers_archive,
    save_workers_archive,
    offload_archived_workers,
    get_evolve_state_path,
    get_process_command_line,
    get_profile_path,
    get_state_dir,
    get_state_path,
    get_worker_archive_blockers,
    get_worker_held_lock_paths,
    is_fresh_unnotified_idle_report,
    is_pid_alive,
    load_state,
    msvcrt,
    normalize_repo_path,
    now_epoch,
    now_iso,
    parse_iso_datetime,
    parse_tool_args,
    plan_auto_archive_workers,
    release_worker_locks,
    release_write_lock,
    resolve_company,
    save_state,
    slugify_id,
    stable_short_hash,
    state_file_lock,
    strip_console_activity_badge,
    truncate_text,
    update_state,
)

from console_rpc import (  # noqa: F401
    CARBON_CAP_MODEL,
    CARBON_CAP_MODEL_ENUM,
    CARBON_CAP_MODEL_LABEL,
    DEFAULT_WORKER_MODEL,
    DEFAULT_WORKER_MODEL_ENUM,
    DEFAULT_WORKER_MODEL_LABEL,
    HIGH_TIER_WORKER_MODEL,
    HIGH_TIER_WORKER_MODEL_ENUM,
    HIGH_TIER_WORKER_MODEL_LABEL,
    HIGH_TIER_WORKER_ROLES,
    MODEL_TIER_RANK,
    STATIC_MODEL_SPECS,
    _extract_workspace_uris,
    _has_effective_execution_config,
    _model_short_alias_keys,
    _normalize_model_key,
    _post_rpc_json,
    build_cascade_message_config,
    build_single_model_cascade_config,
    call_conversation_service,
    call_language_server_service,
    compute_last_user_view_time,
    create_conversation_and_send,
    extract_conv_title,
    extract_conversation_obj,
    extract_planner_fallback_model,
    extract_run_state,
    extract_source_execution_config,
    extract_trajectory_unread_info,
    fetch_all_trajectory_summaries,
    fetch_conversation_state,
    get_latest_planner_model,
    get_model_tier_rank,
    is_carbon_execution_config,
    is_carbon_model,
    is_over_cap_execution_config,
    is_xhigh_model,
    downgrade_xhigh_to_high,
    mark_conversation_read,
    normalize_plan_execute_model_enum,
    resolve_allow_carbon,
    resolve_allow_xhigh,
    resolve_worker_model_spec,
    send_message_to_conversation,
    sync_console_activity_badge,
    update_conversation_annotations,
)

from console_git import (  # noqa: F401
    READONLY_SHELL_WRITE_PATTERNS,
    _run_git,
    _to_repo_rel_norm,
    create_git_worktree,
    detect_readonly_shell_write_warnings,
    is_readonly_safe_report_path,
    path_to_file_uri,
    remove_git_worktree,
    run_git_audit,
)

from console_analytics import (  # noqa: F401
    AUTO_SWITCH_DOWNGRADE_LONG_STABLE_ROUTINE_RATIO,
    AUTO_SWITCH_DOWNGRADE_LONG_STABLE_TURNS,
    AUTO_SWITCH_DOWNGRADE_MIN_CONTEXT_PCT,
    AUTO_SWITCH_UPGRADE_COOLDOWN_MINUTES,
    AUTO_SWITCH_UPGRADE_COOLDOWN_TURNS,
    BLOCKING_SIGNAL_PATTERNS,
    BUILTIN_STATEFUL_TOOLS,
    CONSOLE_SESSION_MARKERS,
    DEFAULT_COMPACTION_THRESHOLD,
    EVOLVE_ALERT_HEADERS,
    EVOLVE_CORRECTION_PATTERN,
    EVOLVE_STATE_FAULT_DIAGNOSES,
    MODEL_ADVICE_COOLDOWN_TURNS,
    MODEL_ADVICE_DOWNGRADE_HELIUM,
    MODEL_ADVICE_DOWNGRADE_NEON,
    MODEL_ADVICE_INSUFFICIENT,
    MODEL_ADVICE_KEEP,
    MODEL_ADVICE_MIN_HUMAN_TURNS,
    MODEL_ADVICE_MIN_TURNS,
    MODEL_ADVICE_UPGRADE_NEON,
    MODEL_ADVICE_WINDOW_TURNS,
    PLANNER_BLOCKING_PATTERNS,
    PROD_STATEFUL_TOOL_TAGS,
    RECENT_REWORK_WINDOW_SECONDS,
    TRANSIENT_API_ERROR_MARKERS,
    UNAWAKENED_GRACE_SECONDS,
    WORKER_TICKET_MARKERS,
    _extract_error_text_from_step,
    _load_evolve_state,
    _save_evolve_state,
    _strip_analysis_code_and_quotes,
    analyze_console_evolve,
    analyze_context_health,
    analyze_watchdog,
    calibrate_from_local_history,
    classify_model_family,
    clean_false_positive_text,
    detect_blocking_signals,
    detect_pending_user_interaction,
    detect_real_stateful_tools_in_calls,
    detect_stateful_tools_in_calls,
    extract_reply_text,
    extract_touched_files,
    find_transcript_path,
    get_event_context_tokens,
    get_latest_assistant_reply,
    inspect_trajectory_startup_error,
    is_generic_error_signal,
    is_transient_api_error,
    load_profile,
    load_transcript,
    read_file_tail,
    recommend_console_model,
    resolve_auto_model_switch_enabled,
    resolve_model_threshold,
    strip_generic_header,
)

__all__ = [
    # console_state
    "STATE_FILENAME",
    "STATE_LOCK_FILENAME",
    "CONSTRAINTS_FILENAME",
    "DAEMON_PID_FILENAME",
    "DAEMON_LOG_FILENAME",
    "DAEMON_HEARTBEAT_FILENAME",
    "WORKERS_ARCHIVE_FILENAME",
    "CONSOLE_ACTIVITY_BADGE_RE",
    "PROFILE_FILENAME",
    "FALLBACK_PROFILE_FILENAME",
    "EVOLVE_STATE_FILENAME",
    "IDLE_REPORT_FRESH_SECONDS",
    "IDLE_REPORT_FUTURE_SKEW_SECONDS",
    "DEFAULT_IDLE_ARCHIVE_HOURS",
    "DEFAULT_HIGH_WATER_ARCHIVE_PCT",
    "DEFAULT_MAX_IDLE_KEEP",
    "ARCHIVE_ACTIVE_STATUSES",
    "CompanyNotFoundError",
    "configure_utf8_stdio",
    "strip_console_activity_badge",
    "format_console_title",
    "format_handed_off_title",
    "format_console_activity_title",
    "count_console_activity_workers",
    "is_fresh_unnotified_idle_report",
    "compute_worker_idle_hours",
    "format_idle_duration",
    "get_worker_held_lock_paths",
    "get_worker_archive_blockers",
    "plan_auto_archive_workers",
    "execute_auto_archive_candidates",
    "auto_archive_company_workers",
    "now_iso",
    "now_epoch",
    "truncate_text",
    "parse_tool_args",
    "parse_iso_datetime",
    "get_app_data_dir",
    "get_brain_root",
    "get_state_dir",
    "get_state_path",
    "get_company_dir",
    "get_constraints_path",
    "get_daemon_pid_path",
    "get_daemon_log_path",
    "get_daemon_heartbeat_path",
    "get_daemon_last_heartbeat_at",
    "get_workers_archive_path",
    "get_company_workers_merged",
    "write_daemon_heartbeat",
    "read_daemon_heartbeat",
    "load_workers_archive",
    "save_workers_archive",
    "offload_archived_workers",
    "get_profile_path",
    "get_evolve_state_path",
    "get_current_conversation_id",
    "get_current_project_id",
    "is_pid_alive",
    "get_process_command_line",
    "normalize_repo_path",
    "stable_short_hash",
    "slugify_id",
    "empty_state",
    "state_file_lock",
    "load_state",
    "save_state",
    "update_state",
    "resolve_company",
    "acquire_write_lock",
    "release_write_lock",
    "release_worker_locks",
    # console_rpc
    "CARBON_CAP_MODEL",
    "CARBON_CAP_MODEL_ENUM",
    "CARBON_CAP_MODEL_LABEL",
    "DEFAULT_WORKER_MODEL",
    "DEFAULT_WORKER_MODEL_ENUM",
    "DEFAULT_WORKER_MODEL_LABEL",
    "HIGH_TIER_WORKER_ROLES",
    "HIGH_TIER_WORKER_MODEL",
    "HIGH_TIER_WORKER_MODEL_ENUM",
    "HIGH_TIER_WORKER_MODEL_LABEL",
    "MODEL_TIER_RANK",
    "STATIC_MODEL_SPECS",
    "call_conversation_service",
    "call_language_server_service",
    "fetch_conversation_state",
    "extract_conversation_obj",
    "extract_conv_title",
    "extract_run_state",
    "update_conversation_annotations",
    "compute_last_user_view_time",
    "fetch_all_trajectory_summaries",
    "extract_trajectory_unread_info",
    "mark_conversation_read",
    "get_latest_planner_model",
    "get_model_tier_rank",
    "resolve_allow_carbon",
    "resolve_allow_xhigh",
    "is_carbon_model",
    "is_xhigh_model",
    "downgrade_xhigh_to_high",
    "is_carbon_execution_config",
    "is_over_cap_execution_config",
    "extract_planner_fallback_model",
    "extract_source_execution_config",
    "normalize_plan_execute_model_enum",
    "build_cascade_message_config",
    "resolve_worker_model_spec",
    "build_single_model_cascade_config",
    "send_message_to_conversation",
    "sync_console_activity_badge",
    "create_conversation_and_send",
    # console_git
    "READONLY_SHELL_WRITE_PATTERNS",
    "path_to_file_uri",
    "create_git_worktree",
    "remove_git_worktree",
    "run_git_audit",
    "is_readonly_safe_report_path",
    "detect_readonly_shell_write_warnings",
    # console_analytics
    "DEFAULT_COMPACTION_THRESHOLD",
    "UNAWAKENED_GRACE_SECONDS",
    "TRANSIENT_API_ERROR_MARKERS",
    "BLOCKING_SIGNAL_PATTERNS",
    "PLANNER_BLOCKING_PATTERNS",
    "BUILTIN_STATEFUL_TOOLS",
    "WORKER_TICKET_MARKERS",
    "CONSOLE_SESSION_MARKERS",
    "EVOLVE_CORRECTION_PATTERN",
    "EVOLVE_ALERT_HEADERS",
    "EVOLVE_STATE_FAULT_DIAGNOSES",
    "MODEL_ADVICE_INSUFFICIENT",
    "MODEL_ADVICE_KEEP",
    "MODEL_ADVICE_DOWNGRADE_HELIUM",
    "MODEL_ADVICE_DOWNGRADE_NEON",
    "MODEL_ADVICE_UPGRADE_NEON",
    "MODEL_ADVICE_MIN_TURNS",
    "MODEL_ADVICE_MIN_HUMAN_TURNS",
    "MODEL_ADVICE_WINDOW_TURNS",
    "MODEL_ADVICE_COOLDOWN_TURNS",
    "AUTO_SWITCH_UPGRADE_COOLDOWN_TURNS",
    "AUTO_SWITCH_UPGRADE_COOLDOWN_MINUTES",
    "AUTO_SWITCH_DOWNGRADE_MIN_CONTEXT_PCT",
    "AUTO_SWITCH_DOWNGRADE_LONG_STABLE_TURNS",
    "AUTO_SWITCH_DOWNGRADE_LONG_STABLE_ROUTINE_RATIO",
    "PROD_STATEFUL_TOOL_TAGS",
    "RECENT_REWORK_WINDOW_SECONDS",
    "find_transcript_path",
    "load_transcript",
    "load_profile",
    "resolve_model_threshold",
    "extract_reply_text",
    "get_latest_assistant_reply",
    "get_event_context_tokens",
    "strip_generic_header",
    "clean_false_positive_text",
    "is_transient_api_error",
    "is_generic_error_signal",
    "detect_stateful_tools_in_calls",
    "detect_real_stateful_tools_in_calls",
    "classify_model_family",
    "resolve_auto_model_switch_enabled",
    "recommend_console_model",
    "analyze_context_health",
    "detect_blocking_signals",
    "detect_pending_user_interaction",
    "extract_touched_files",
    "read_file_tail",
    "inspect_trajectory_startup_error",
    "analyze_watchdog",
    "calibrate_from_local_history",
    "analyze_console_evolve",
]


def _try_mark_idle_worker_read_for_archive(
    conv_id: str,
    w_raw: Dict[str, Any],
    summaries: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """安全消除已归档空闲员工的未读小蓝点；阻塞/非空闲/失败一律温和跳过。"""
    cid = str(conv_id or "").strip()
    if not cid:
        return {"ok": False, "skipped": True, "reason": "empty_conversation_id"}
    if isinstance(w_raw, dict):
        if str(w_raw.get("status") or "").strip() == "blocked" or w_raw.get("blocked_at_step") is not None:
            return {"ok": False, "skipped": True, "reason": "worker_blocked"}
        last_rep = w_raw.get("last_report")
        if isinstance(last_rep, dict) and str(last_rep.get("status") or "") == "blocked":
            return {"ok": False, "skipped": True, "reason": "last_report_blocked"}
        if str(w_raw.get("last_diagnosis") or "").strip() in ("STALLED_OR_BLOCKED", "STARTUP_ERROR", "IDLE_NOT_AWAKENED"):
            return {"ok": False, "skipped": True, "reason": "blocking_diagnosis"}

    eff_summary = summaries.get(cid) if isinstance(summaries, dict) else None
    last_mod = ""
    if isinstance(eff_summary, dict):
        info = extract_trajectory_unread_info(eff_summary)
        if not info["is_idle"]:
            return {"ok": False, "skipped": True, "reason": f"not_idle:{info['status'] or 'UNKNOWN'}"}
        if not info["needs_mark_read"]:
            return {"ok": True, "skipped": True, "already_read": True, "last_modified_time": info["last_modified_time"]}
        last_mod = info["last_modified_time"]
    else:
        rpc_data = fetch_conversation_state(cid)
        run_state = extract_run_state(rpc_data)
        if run_state != "RUN_STATE_IDLE":
            return {"ok": False, "skipped": True, "reason": f"not_idle:{run_state}"}

    mark_res = mark_conversation_read(cid, last_modified_time=last_mod)
    if isinstance(mark_res, dict) and mark_res.get("ok"):
        return {"ok": True, "skipped": False, "last_modified_time": last_mod}
    err = str(mark_res.get("error") or "rpc_failed") if isinstance(mark_res, dict) else "unexpected_response"
    return {"ok": False, "skipped": False, "reason": err, "last_modified_time": last_mod}


def execute_auto_archive_candidates(
    state_dir: str,
    company_id: str,
    candidates: List[Dict[str, Any]],
    *,
    dry_run: bool = False,
    summaries: Optional[Dict[str, Any]] = None,
    mark_read: bool = True,
    now_ts: Optional[float] = None,
    fresh_window_seconds: Optional[float] = None,
    future_skew_seconds: Optional[float] = None,
) -> Dict[str, Any]:
    """安全执行一批候选员工归档（单一真相源，供 CLI/交班/验收/守护共享）。

    铁律：RPC 归档失败的员工绝不在账本误标为 archived，并继续容错处理其余员工。
    """
    planned = []
    archived = []
    skipped = []
    errors = []

    if dry_run:
        for cand in candidates:
            if not isinstance(cand, dict):
                continue
            planned.append({
                "company_id": company_id,
                **cand,
            })
        return {
            "ok": True,
            "company_id": company_id,
            "dry_run": True,
            "planned_count": len(planned),
            "archived_count": 0,
            "skipped_count": 0,
            "error_count": 0,
            "planned": planned,
            "archived": archived,
            "skipped": skipped,
            "errors": errors,
        }

    eff_summaries = summaries
    if eff_summaries is None and mark_read and any(str(c.get("conversation_id") or "").strip() for c in candidates if isinstance(c, dict)):
        try:
            traj_res = fetch_all_trajectory_summaries()
            if isinstance(traj_res, dict) and traj_res.get("ok"):
                eff_summaries = traj_res.get("summaries") or {}
        except Exception:
            eff_summaries = None

    for cand in candidates:
        if not isinstance(cand, dict):
            continue
        wid = str(cand.get("worker_id") or "").strip()
        if not wid:
            continue
        conv_id = str(cand.get("conversation_id") or "").strip()
        orig_title = str(cand.get("title") or wid)
        reason = str(cand.get("reason") or "auto_archive")

        # 事务前预检查最新账本，避免对刚被续派/加锁/产生新鲜回报的员工发归档 RPC
        cur_state = load_state(state_dir)
        cur_comp = (cur_state.get("companies") or {}).get(company_id)
        if not isinstance(cur_comp, dict):
            skipped.append({"company_id": company_id, "worker_id": wid, "reason": "company_missing"})
            continue
        cur_w = (cur_comp.get("workers") or {}).get(wid)
        if not isinstance(cur_w, dict):
            skipped.append({"company_id": company_id, "worker_id": wid, "reason": "worker_missing"})
            continue
        if str(cur_w.get("conversation_id") or "").strip() != conv_id:
            skipped.append({"company_id": company_id, "worker_id": wid, "reason": "conversation_changed"})
            continue
        if str(cur_w.get("status") or "").strip() != "idle":
            skipped.append({"company_id": company_id, "worker_id": wid, "reason": f"status_changed:{cur_w.get('status')}"})
            continue
        pre_blockers = get_worker_archive_blockers(
            cur_comp,
            wid,
            cur_w,
            now_ts=now_ts,
            fresh_window_seconds=fresh_window_seconds,
            future_skew_seconds=future_skew_seconds,
        )
        if pre_blockers:
            skipped.append({
                "company_id": company_id,
                "worker_id": wid,
                "reason": "; ".join(b["reason"] for b in pre_blockers),
                "blockers": pre_blockers,
            })
            continue

        archived_conv = False
        orig_conv_title = orig_title
        orig_tags = ["project-console", "worker", f"project:{company_id}", f"role:{cur_w.get('role') or 'worker'}"]
        if conv_id:
            try:
                pre_rpc = fetch_conversation_state(conv_id)
                pre_conv = extract_conversation_obj(pre_rpc)
                if isinstance(pre_conv, dict):
                    pre_ann = pre_conv.get("annotations")
                    if isinstance(pre_ann, dict):
                        if str(pre_ann.get("title") or "").strip():
                            orig_conv_title = str(pre_ann["title"])
                        if isinstance(pre_ann.get("tags"), list):
                            orig_tags = [str(t) for t in pre_ann["tags"]]
            except (OSError, ValueError, KeyError, RuntimeError):
                pass
            arch_title = orig_title if orig_title.startswith("[已归档]") else f"[已归档] {orig_title}"
            try:
                arch_res = update_conversation_annotations(
                    conv_id,
                    title=arch_title,
                    archived=True,
                    tags=["project-console", "worker-retired", f"project:{company_id}"],
                )
            except Exception as exc:
                errors.append({
                    "company_id": company_id,
                    "worker_id": wid,
                    "conversation_id": conv_id,
                    "reason": reason,
                    "error": f"rpc_exception:{type(exc).__name__}: {exc}",
                })
                continue
            if not isinstance(arch_res, dict) or "error" in arch_res:
                err_txt = str(arch_res.get("error") or "rpc_failed") if isinstance(arch_res, dict) else "unexpected_response"
                errors.append({
                    "company_id": company_id,
                    "worker_id": wid,
                    "conversation_id": conv_id,
                    "reason": reason,
                    "error": err_txt,
                })
                continue
            archived_conv = True

        marked_read = False
        mark_ts = ""
        mark_mod = ""
        if conv_id and mark_read:
            try:
                mr = _try_mark_idle_worker_read_for_archive(conv_id, cur_w, summaries=eff_summaries)
                if mr.get("ok") and not mr.get("skipped"):
                    marked_read = True
                    mark_ts = now_iso()
                    mark_mod = str(mr.get("last_modified_time") or "")
            except Exception:
                marked_read = False

        now_str = now_iso()

        def _commit_one(st: Dict[str, Any], _wid: str = wid, _cid: str = conv_id, _reason: str = reason, _mr: bool = marked_read, _mt: str = mark_ts, _mm: str = mark_mod, _ts: str = now_str) -> Tuple[bool, str]:
            c_obj = (st.get("companies") or {}).get(company_id)
            if not isinstance(c_obj, dict):
                return False, "company_missing"
            w_obj = (c_obj.get("workers") or {}).get(_wid)
            if not isinstance(w_obj, dict):
                return False, "worker_missing"
            if str(w_obj.get("conversation_id") or "").strip() != _cid:
                return False, "conversation_changed"
            if str(w_obj.get("status") or "").strip() != "idle":
                return False, f"status_changed:{w_obj.get('status')}"
            post_blockers = get_worker_archive_blockers(
                c_obj,
                _wid,
                w_obj,
                now_ts=now_ts,
                fresh_window_seconds=fresh_window_seconds,
                future_skew_seconds=future_skew_seconds,
            )
            if post_blockers:
                return False, "; ".join(b["reason"] for b in post_blockers)
            w_obj["status"] = "archived"
            w_obj["archived_at"] = _ts
            w_obj["archive_reason"] = _reason
            if _mr:
                w_obj["last_marked_read_at"] = _mt
                if _mm:
                    w_obj["last_marked_read_modified_time"] = _mm
            w_obj["updated_at"] = _ts
            c_obj["updated_at"] = _ts
            return True, "ok"

        _, (committed, commit_reason) = update_state(state_dir, _commit_one)
        if not committed:
            skip_entry: Dict[str, Any] = {"company_id": company_id, "worker_id": wid, "reason": commit_reason}
            if archived_conv and conv_id:
                rollback_ok = False
                rollback_err = ""
                try:
                    rb_res = update_conversation_annotations(
                        conv_id,
                        title=orig_conv_title,
                        archived=False,
                        tags=orig_tags,
                    )
                    if isinstance(rb_res, dict) and "error" not in rb_res:
                        rollback_ok = True
                    else:
                        rollback_err = str(rb_res.get("error") or "rpc_failed") if isinstance(rb_res, dict) else "unexpected_response"
                except Exception as exc:
                    rollback_err = f"{type(exc).__name__}: {exc}"
                skip_entry["conflict"] = True
                skip_entry["rollback_attempted"] = True
                skip_entry["rollback_ok"] = rollback_ok
                if rollback_err:
                    skip_entry["rollback_error"] = rollback_err
                print(
                    f"[project-console] 归档竞态冲突：员工 `{wid}`（{conv_id}）拒写落盘（{commit_reason}），"
                    + ("已反向恢复原对话状态。" if rollback_ok else f"反向恢复失败: {rollback_err}"),
                    file=sys.stderr,
                )
            skipped.append(skip_entry)
            continue

        archived.append({
            "company_id": company_id,
            "worker_id": wid,
            "conversation_id": conv_id,
            "reason": reason,
            "idle_hours": cand.get("idle_hours"),
            "idle_duration": cand.get("idle_duration"),
            "context_usage_pct": cand.get("context_usage_pct"),
            "archived_conversation": archived_conv,
            "marked_read": marked_read,
        })

    if archived:
        try:
            sync_console_activity_badge(state_dir, company_id)
        except Exception:
            pass

    return {
        "ok": True,
        "company_id": company_id,
        "dry_run": False,
        "planned_count": 0,
        "archived_count": len(archived),
        "skipped_count": len(skipped),
        "error_count": len(errors),
        "planned": planned,
        "archived": archived,
        "skipped": skipped,
        "errors": errors,
    }


def auto_archive_company_workers(
    state_dir: str,
    company_id: str,
    *,
    idle_hours: Optional[float] = DEFAULT_IDLE_ARCHIVE_HOURS,
    high_water_pct: Optional[float] = DEFAULT_HIGH_WATER_ARCHIVE_PCT,
    max_idle_keep: Optional[int] = DEFAULT_MAX_IDLE_KEEP,
    dry_run: bool = False,
    now_ts: Optional[float] = None,
    fresh_window_seconds: Optional[float] = None,
    future_skew_seconds: Optional[float] = None,
    summaries: Optional[Dict[str, Any]] = None,
    read_missing_context_pct: bool = True,
    brain_root: Optional[str] = None,
    app_data_dir: Optional[str] = None,
    mark_read: bool = True,
) -> Dict[str, Any]:
    """扫描单项目并安全自动归档符合条件且通过 4 道门禁的 idle 员工。"""
    state = load_state(state_dir, include_archived=False)
    comp = (state.get("companies") or {}).get(company_id)
    if not isinstance(comp, dict):
        return {
            "ok": False,
            "company_id": company_id,
            "error": f"project not found: {company_id}",
            "planned_count": 0,
            "archived_count": 0,
            "skipped_count": 0,
            "error_count": 0,
            "planned": [],
            "archived": [],
            "skipped": [],
            "errors": [],
        }

    pct_map: dict = {}
    if read_missing_context_pct:
        eff_brain = brain_root or get_brain_root()
        eff_app = app_data_dir or get_app_data_dir()
        profile = None
        for wid, w_raw in (comp.get("workers") or {}).items():
            if not isinstance(w_raw, dict) or str(w_raw.get("status") or "").strip() != "idle":
                continue
            if w_raw.get("last_context_usage_pct") is not None:
                continue
            conv_id = str(w_raw.get("conversation_id") or "").strip()
            if not conv_id:
                continue
            t_path = find_transcript_path(eff_brain, conv_id)
            if not t_path:
                continue
            try:
                if profile is None:
                    profile = load_profile(eff_app)
                evs, _ = load_transcript(t_path)
                health = analyze_context_health(evs, os.path.join(eff_brain, conv_id), eff_app, profile=profile)
                pct_val = health.get("context_usage_pct")
                if pct_val is not None:
                    pct_map[wid] = float(pct_val)
            except (OSError, ValueError, KeyError, RuntimeError) as exc:
                print(
                    f"[project-console] 警告：计算员工 `{wid}` 缺失水位失败（{type(exc).__name__}: {exc}）",
                    file=sys.stderr,
                )
                continue

    plan = plan_auto_archive_workers(
        comp,
        idle_hours=idle_hours,
        high_water_pct=high_water_pct,
        max_idle_keep=max_idle_keep,
        context_usage_pct_by_wid=pct_map or None,
        now_ts=now_ts,
        fresh_window_seconds=fresh_window_seconds,
        future_skew_seconds=future_skew_seconds,
    )
    res = execute_auto_archive_candidates(
        state_dir,
        company_id,
        plan["candidates"],
        dry_run=dry_run,
        summaries=summaries,
        mark_read=mark_read,
        now_ts=now_ts,
        fresh_window_seconds=fresh_window_seconds,
        future_skew_seconds=future_skew_seconds,
    )
    combined_skipped = [*plan["skipped"], *res["skipped"]]
    res["skipped"] = combined_skipped
    res["skipped_count"] = len(combined_skipped)
    res["kept_idle_count"] = plan["kept_idle_count"]
    return res
