#!/usr/bin/env python3
"""项目控制台 (Project Console) 零轮询后台守护进程。

纯本地 Python 静默监测活跃员工状态、人工阻塞、外部活状态与上下文水位，0 LLM Token 消耗；
仅当员工完工、卡住、高水位或控制台满载时，等待控制台空闲后合并投递一条精简战报。
"""

import argparse
import os
import sys
import time
from typing import Any, Dict, List, Optional

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import console_core as core  # noqa: E402


def _append_log(log_path: str, message: str) -> None:
    try:
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(f"[{core.now_iso()}] {message}\n")
    except Exception:
        pass


def _event_dedup_key(ev: Dict[str, Any]) -> str:
    return f"{ev.get('type', '')}:{ev.get('worker_id', '')}:{ev.get('step', '')}:{ev.get('conversation_id', '')}"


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
        elif ev_type == "WORKER_NOT_AWAKENED":
            lines.append(f"{idx}. [未唤醒告警] 员工 `{wid}`（{role}）派单后处于空闲未启动：{summary}")
        elif ev_type == "WORKER_BLOCKED":
            lines.append(f"{idx}. [阻塞/需人工] 员工 `{wid}`（{role}）疑似卡住或等待人工处理：{summary}")
        elif ev_type == "WORKER_HIGH_WATERMARK":
            lines.append(f"{idx}. [员工水位预警] 员工 `{wid}`（{role}）建议准备轮岗：{summary}")
        elif ev_type == "CEO_HIGH_WATERMARK":
            lines.append(f"{idx}. [控制台水位预警] 当前项目控制台上下文已偏高，建议择机自动置顶交班：{summary}")
        else:
            lines.append(f"{idx}. [{ev_type}] {wid}: {summary}")

    lines.append("")
    lines.append(
        "请项目控制台按 `project-console` SOP 处理：完工项先运行 `audit`/`check` 验收（不合格直接打回，上限 3 轮），"
        "阻塞项用通俗大白话提醒老板点对应对话处理，高水位项按需轮岗或向老板申请置顶交班。"
    )
    return "\n".join(lines)


def run_poll_cycle(
    state_dir: str,
    company_id: str,
    check_ceo_health: bool = False,
    stall_minutes: int = 5,
    brain_root: Optional[str] = None,
    app_data_dir: Optional[str] = None,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """执行单轮守护巡检，返回本轮统计与动作结果（纯函数化，便于单测）。"""
    eff_brain = brain_root or core.get_brain_root()
    eff_app_data = app_data_dir or core.get_app_data_dir()
    now_epoch_val = float(now_ts) if now_ts is not None else core.now_epoch()

    state = core.load_state(state_dir)
    cid, company = core.resolve_company(state, company_id)
    if not company:
        return {"ok": False, "error": f"project not found: {company_id}"}

    workers = company.get("workers") or {}
    pending_events: List[Dict[str, Any]] = list(company.get("pending_events") or [])
    existing_keys = {_event_dedup_key(e) for e in pending_events}

    def _enqueue(ev: Dict[str, Any]) -> bool:
        key = _event_dedup_key(ev)
        if key in existing_keys:
            return False
        existing_keys.add(key)
        pending_events.append(ev)
        return True

    new_events_count = 0
    working_count = 0
    state_dirty = False

    for wid, w in workers.items():
        if not isinstance(w, dict) or w.get("status") != "working":
            continue
        working_count += 1
        conv_id = str(w.get("conversation_id") or "").strip()
        if not conv_id:
            continue

        last_report = w.get("last_report")
        if isinstance(last_report, dict) and last_report.get("notified") is False:
            rep_status = str(last_report.get("status") or "done")
            rep_summary = str(last_report.get("summary") or "员工已主动回报").strip()
            rep_ts = str(last_report.get("reported_at") or core.now_iso())
            if rep_status == "blocked":
                w["status"] = "blocked"
                ev_type = "WORKER_BLOCKED"
            else:
                w["status"] = "review"
                ev_type = "WORKER_DONE"
            last_report["notified"] = True
            w["last_notified_state"] = ev_type
            w["last_notified_step"] = int(w.get("last_seen_step", -1))
            if _enqueue({
                "type": ev_type,
                "worker_id": wid,
                "display_role": w.get("display_role") or w.get("role") or wid,
                "conversation_id": conv_id,
                "step": f"report:{rep_ts}",
                "summary": rep_summary,
                "created_at": rep_ts,
            }):
                new_events_count += 1
            state_dirty = True
            continue

        rpc_data = core.fetch_conversation_state(conv_id)
        run_state = core.extract_run_state(rpc_data)
        t_path = core.find_transcript_path(eff_brain, conv_id)
        events, max_step = core.load_transcript(t_path)
        conv_dir = os.path.join(eff_brain, conv_id)

        baseline_step = int(w.get("baseline_step", -1))
        dispatched_at = str(w.get("dispatched_at") or "")
        wd = core.analyze_watchdog(
            events=events,
            run_state=run_state,
            baseline_step=baseline_step,
            stall_minutes=stall_minutes,
            conv_dir=conv_dir,
            now_ts=now_epoch_val,
            dispatched_at=dispatched_at,
        )
        health = core.analyze_context_health(
            events=events,
            conv_dir=conv_dir,
            app_data_dir=eff_app_data,
        )

        w["last_run_state"] = run_state
        w["last_seen_step"] = max_step
        w["last_diagnosis"] = wd["diagnosis"]
        w["last_health_level"] = health["health_level"]
        w["last_context_usage_pct"] = health["context_usage_pct"]
        if health.get("recent_stateful_tools"):
            w["last_stateful_tools"] = health["recent_stateful_tools"]
        state_dirty = True

        last_notified_step = w.get("last_notified_step")
        last_notified_state = str(w.get("last_notified_state") or "")
        diag = wd["diagnosis"]
        stateful_note = ""
        if health.get("recent_stateful_tools"):
            stateful_note = f"（涉及活状态：{', '.join(health['recent_stateful_tools'])}）"

        if diag == "IDLE_DONE":
            if not (last_notified_state == "WORKER_DONE" and last_notified_step == max_step):
                w["status"] = "review"
                w["last_notified_state"] = "WORKER_DONE"
                w["last_notified_step"] = max_step
                preview = core.truncate_text(wd["latest_reply_preview"].replace("\n", " "), 180, compact=True)
                summary = (preview or f"步数已推进至 {max_step}，请执行 audit/check 验收。") + stateful_note
                if _enqueue({
                    "type": "WORKER_DONE",
                    "worker_id": wid,
                    "display_role": w.get("display_role") or w.get("role") or wid,
                    "conversation_id": conv_id,
                    "step": max_step,
                    "summary": summary,
                    "created_at": core.now_iso(),
                }):
                    new_events_count += 1

        elif diag == "IDLE_NOT_AWAKENED":
            if not (last_notified_state == "WORKER_NOT_AWAKENED" and last_notified_step == baseline_step):
                w["status"] = "blocked"
                w["last_notified_state"] = "WORKER_NOT_AWAKENED"
                w["last_notified_step"] = baseline_step
                if _enqueue({
                    "type": "WORKER_NOT_AWAKENED",
                    "worker_id": wid,
                    "display_role": w.get("display_role") or w.get("role") or wid,
                    "conversation_id": conv_id,
                    "step": baseline_step,
                    "summary": f"标题：{w.get('title') or wid}；派单后超过 25s 仍无新步骤，请人工在对应对话轻推唤醒。",
                    "created_at": core.now_iso(),
                }):
                    new_events_count += 1

        elif diag == "STALLED_OR_BLOCKED":
            if not (last_notified_state == "WORKER_BLOCKED" and last_notified_step == max_step):
                w["status"] = "blocked"
                w["last_notified_state"] = "WORKER_BLOCKED"
                w["last_notified_step"] = max_step
                sigs = "、".join(wd.get("blocking_signals") or []) or f"停滞超过 {stall_minutes} 分钟无新日志"
                if _enqueue({
                    "type": "WORKER_BLOCKED",
                    "worker_id": wid,
                    "display_role": w.get("display_role") or w.get("role") or wid,
                    "conversation_id": conv_id,
                    "step": max_step,
                    "summary": f"标题：{w.get('title') or wid}；原因：{sigs}。{stateful_note}",
                    "created_at": core.now_iso(),
                }):
                    new_events_count += 1

        if health.get("should_rotate") and w.get("watermark_warned_conv_id") != conv_id:
            w["watermark_warned_conv_id"] = conv_id
            if _enqueue({
                "type": "WORKER_HIGH_WATERMARK",
                "worker_id": wid,
                "display_role": w.get("display_role") or w.get("role") or wid,
                "conversation_id": conv_id,
                "step": max_step,
                "summary": (
                    f"占用 {health['context_usage_pct']}% | 健康={health['health_level']} | "
                    f"污染={health['pollution_level']}（压缩 {health['compaction_count']} 次）。{stateful_note}"
                ),
                "created_at": core.now_iso(),
            }):
                new_events_count += 1

    ceo_conv_id = str(company.get("ceo_conversation_id") or "").strip()
    if check_ceo_health and ceo_conv_id:
        ceo_t_path = core.find_transcript_path(eff_brain, ceo_conv_id)
        ceo_events, ceo_max_step = core.load_transcript(ceo_t_path)
        ceo_health = core.analyze_context_health(
            events=ceo_events,
            conv_dir=os.path.join(eff_brain, ceo_conv_id),
            app_data_dir=eff_app_data,
        )
        company["ceo_last_health_level"] = ceo_health["health_level"]
        company["ceo_last_context_usage_pct"] = ceo_health["context_usage_pct"]
        state_dirty = True
        if (
            (ceo_health["context_usage_pct"] >= 75.0 or ceo_health["health_level"] == "CRITICAL")
            and company.get("ceo_watermark_warned_conv_id") != ceo_conv_id
        ):
            company["ceo_watermark_warned_conv_id"] = ceo_conv_id
            if _enqueue({
                "type": "CEO_HIGH_WATERMARK",
                "worker_id": "控制台",
                "display_role": "项目控制台",
                "conversation_id": ceo_conv_id,
                "step": ceo_max_step,
                "summary": (
                    f"占用 {ceo_health['context_usage_pct']}% | 健康={ceo_health['health_level']} | "
                    f"污染={ceo_health['pollution_level']}（压缩 {ceo_health['compaction_count']} 次）。"
                ),
                "created_at": core.now_iso(),
            }):
                new_events_count += 1

    delivered = False
    delivery_deferred = False
    delivery_error = ""
    if pending_events and ceo_conv_id:
        ceo_rpc = core.fetch_conversation_state(ceo_conv_id)
        ceo_run_state = core.extract_run_state(ceo_rpc)
        if ceo_run_state == "RUN_STATE_IDLE":
            msg_text = format_digest_message(
                str(company.get("name") or cid),
                cid,
                pending_events,
            )
            send_res = core.send_message_to_conversation(ceo_conv_id, msg_text)
            if send_res.get("ok"):
                delivered = True
                company["last_digest_sent_at"] = core.now_iso()
                company["last_digest_count"] = len(pending_events)
                pending_events = []
                state_dirty = True
            else:
                delivery_error = str(send_res.get("error") or "send failed")
                state_dirty = True
        else:
            delivery_deferred = True

    if pending_events != (company.get("pending_events") or []):
        company["pending_events"] = pending_events
        state_dirty = True

    company["daemon_last_heartbeat_at"] = core.now_iso()
    state_dirty = True

    if state_dirty:
        state["companies"][cid] = company
        core.save_state(state_dir, state)

    return {
        "ok": True,
        "company_id": cid,
        "ceo_conversation_id": ceo_conv_id,
        "working_count": working_count,
        "new_events": new_events_count,
        "pending_count": len(pending_events),
        "delivered": delivered,
        "delivery_deferred": delivery_deferred,
        "delivery_error": delivery_error,
    }


def _write_pid_file(pid_path: str) -> None:
    os.makedirs(os.path.dirname(pid_path), exist_ok=True)
    with open(pid_path, "w", encoding="utf-8") as fh:
        fh.write(str(os.getpid()))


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
        )
        print(res)
        return 0 if res.get("ok") else 1

    if os.path.isfile(pid_path):
        try:
            with open(pid_path, "r", encoding="utf-8") as fh:
                existing_pid = int((fh.read() or "0").strip() or 0)
            if existing_pid > 0 and existing_pid != os.getpid() and core.is_pid_alive(existing_pid):
                _append_log(log_path, f"已有守护进程存活 (pid={existing_pid})，当前实例退出。")
                return 0
        except Exception:
            pass

    _write_pid_file(pid_path)
    _append_log(log_path, f"守护进程启动 pid={os.getpid()} project={company_id} interval={args.interval}s")

    idle_since: Optional[float] = None
    cycle = 0
    interval = max(5, int(args.interval))
    idle_exit_sec = max(1, int(args.idle_exit_minutes)) * 60

    try:
        while True:
            cycle += 1
            try:
                res = run_poll_cycle(
                    state_dir=state_dir,
                    company_id=company_id,
                    check_ceo_health=(cycle == 1 or cycle % 5 == 0),
                    stall_minutes=args.stall_minutes,
                )
                if not res.get("ok"):
                    _append_log(log_path, f"巡检返回异常: {res.get('error')}")
                    break
                if res.get("new_events") or res.get("delivered") or res.get("delivery_error"):
                    _append_log(
                        log_path,
                        f"cycle={cycle} working={res.get('working_count')} "
                        f"new={res.get('new_events')} pending={res.get('pending_count')} "
                        f"delivered={res.get('delivered')} deferred={res.get('delivery_deferred')} "
                        f"err={res.get('delivery_error')}",
                    )
                if res.get("working_count", 0) == 0 and res.get("pending_count", 0) == 0:
                    if idle_since is None:
                        idle_since = time.monotonic()
                    elif time.monotonic() - idle_since >= idle_exit_sec:
                        _append_log(log_path, f"连续空闲超过 {args.idle_exit_minutes} 分钟，自动优雅退出。")
                        break
                else:
                    idle_since = None
            except Exception as exc:
                _append_log(log_path, f"cycle={cycle} 未捕获异常: {type(exc).__name__}: {exc}")

            time.sleep(interval)
    finally:
        _cleanup_pid_file(pid_path)
        _append_log(log_path, f"守护进程已退出 pid={os.getpid()}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
