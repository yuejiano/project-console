#!/usr/bin/env python3
"""项目控制台 (Project Console) 主控 CLI。

供项目控制台对话（以及员工 report-done 回报）调用，统一支持 --json 输出。
支持统一控制台标题规范、精准脏区隔离 audit、外部活状态衔接预警、calibrate 本地校准、
evolve 只读增量自迭代体检与零轮询守护协同。
"""

import argparse
from datetime import timedelta, timezone
import json
import os
import signal
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import console_core as core  # noqa: E402


def _read_text_arg(text: Optional[str], file_path: Optional[str], label: str) -> str:
    if text is not None:
        return text
    if file_path:
        if not os.path.isfile(file_path):
            raise FileNotFoundError(f"{label}文件不存在: {file_path}")
        with open(file_path, "r", encoding="utf-8-sig") as fh:
            return fh.read()
    return ""


_DEFAULT_CONSTRAINTS_PLACEHOLDERS = (
    "记录所有角色必须遵守的硬性业务约束、接口契约与禁止事项。",
    "调整策略时不得擅自丢弃已确定的目标与范围。",
    "员工轮岗或控制台交班时自动继承本账本。",
)


def _has_substantive_constraints(constraints_path: str) -> bool:
    """判定全局红线账本是否存在超越初始空模板的实质内容条目。"""
    if not constraints_path or not os.path.isfile(constraints_path):
        return False
    try:
        with open(constraints_path, "r", encoding="utf-8-sig", errors="replace") as fh:
            raw = fh.read()
    except OSError:
        return False
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            continue
        if stripped.startswith("<!--") and stripped.endswith("-->"):
            continue
        item = stripped.lstrip("-*> \t").strip()
        if not item:
            continue
        if item in _DEFAULT_CONSTRAINTS_PLACEHOLDERS:
            continue
        return True
    return False


def _tail_reply_text(text: str, limit: int) -> str:
    """优先保留最新回复末尾核心结论，避免长回复刷屏。"""
    body = str(text or "").strip()
    if not body or limit <= 0 or len(body) <= limit:
        return body
    marker = "...（前文已省略，可查 transcript 或加 --max-chars 展开）\n"
    keep = max(1, limit - len(marker))
    return marker + body[-keep:]


_CPU_THROTTLE_GUARD_RULE = (
    "- **前台防卡顿礼让**：优先跑定向验证；跑全量测试、编译构建、OCR/视觉/AI推理或重度批处理前，"
    "Windows PowerShell 须先执行 `[System.Diagnostics.Process]::GetCurrentProcess().PriorityClass='BelowNormal'` "
    "并设 `$env:OMP_NUM_THREADS='4'; $env:OPENBLAS_NUM_THREADS='4'; $env:MKL_NUM_THREADS='4'; "
    "$env:NUMEXPR_NUM_THREADS='4'; $env:OPENCV_FOR_THREADS_NUM='4'; $env:ORT_NUM_THREADS='4'`"
    "（Unix 用 `nice -n 10` 及同类环境变量），防打满 CPU 卡死前台。"
)
_CPU_THROTTLE_FOLLOWUP_RULE = (
    "- **前台防卡顿礼让**：重度任务仍须优先定向验证，并先设 `BelowNormal`（Unix `nice -n 10`）"
    "与 `OMP_NUM_THREADS`/`OPENBLAS_NUM_THREADS`/`MKL_NUM_THREADS`/`NUMEXPR_NUM_THREADS`/`OPENCV_FOR_THREADS_NUM`/`ORT_NUM_THREADS` 均为 `4`。"
)


def _has_cpu_throttle_guard(text: str) -> bool:
    """判定工单正文是否已自带 CPU 礼让约束，避免重复注入造成臃肿。"""
    body = str(text or "")
    return ("BelowNormal" in body) and ("OMP_NUM_THREADS" in body)


def _build_worker_ticket(
    company_id: str,
    company_name: str,
    worker_id: str,
    display_role: str,
    mode: str,
    work_dir: str,
    task_title: str,
    body: str,
    constraints_path: str,
    is_followup: bool = False,
) -> str:
    ctl_script = os.path.join(SCRIPT_DIR, "console_ctl.py").replace("\\", "/")
    mode_rules = {
        "readonly": "【权限模式：readonly（只读）】严禁创建、修改或删除任何业务文件与 Git 状态，只做阅读、调研、分析与评审。",
        "write-shared": f"【权限模式：write-shared（主仓独占写）】仅允许在 `{work_dir}` 范围内按任务需求修改文件。",
        "worktree": f"【权限模式：worktree（独立分支隔离）】你拥有独立工作区 `{work_dir}`，所有代码与命令请务必在该目录下执行，严禁修改主仓其他目录。",
    }
    header_tag = "【项目控制台工单·续派/返工】" if is_followup else "【项目控制台工单】"
    lines = [
        f"{header_tag}",
        f"所属项目：{company_name}（`{company_id}`）",
        f"你的员工编号：`{worker_id}` | 角色：{display_role}",
        f"本次任务：{task_title}",
        mode_rules.get(mode, f"【权限模式：{mode}】工作目录：`{work_dir}`"),
    ]
    if _has_substantive_constraints(constraints_path):
        lines.append(f"全局红线账本：`{constraints_path}`（开工前请先读取确认）")
    trimmed_body = body.strip()
    protocol_lines = [
        "## 纪律与回报协议",
        "- 你是执行员工，严禁扮演项目控制台/CEO、严禁初始化项目账本或招聘新员工。",
        "- 遇到需要人工介入的真实阻塞（扫码、验证码、权限审批、关键歧义决策）时，立即停下并回报 `blocked`。",
    ]
    if not _has_cpu_throttle_guard(trimmed_body):
        protocol_lines.append(_CPU_THROTTLE_FOLLOWUP_RULE if is_followup else _CPU_THROTTLE_GUARD_RULE)
    protocol_lines.extend([
        "- 完工或遇阻后，推荐先把精简摘要（不超过200字）写入临时 UTF-8 文本文件，再用 `--summary-file` 回报（避免 PowerShell 下中英文引号裂解报错；若环境受限无法运行，直接在最终回复中输出结构化交付摘要即可）：",
        f'  `python -B "{ctl_script}" report-done --company-id "{company_id}" --worker-id "{worker_id}" --status done --summary-file "<摘要文件路径>"`',
        '  （纯无引号短句仍兼容 `--summary "..."`，但请勿在双引号内嵌套中英文引号。）',
    ])
    lines.extend([
        "",
        "## 任务要求",
        trimmed_body,
        "",
        *protocol_lines,
    ])
    return "\n".join(lines)


def _get_daemon_status(state_dir: str, company_id: str) -> Dict[str, Any]:
    pid_path = core.get_daemon_pid_path(state_dir, company_id)
    log_path = core.get_daemon_log_path(state_dir, company_id)
    if not os.path.isfile(pid_path):
        return {"running": False, "pid": None, "pid_path": pid_path, "log_path": log_path}
    try:
        with open(pid_path, "r", encoding="utf-8") as fh:
            pid = int((fh.read() or "0").strip() or 0)
    except (OSError, ValueError):
        pid = 0
    alive = pid > 0 and core.is_pid_alive(pid)
    pid_reused = False
    if alive:
        cmdline = core.get_process_command_line(pid)
        if cmdline is not None and "console_daemon.py" not in cmdline.lower():
            alive = False
            pid_reused = True
    res: Dict[str, Any] = {"running": alive, "pid": pid if pid > 0 else None, "pid_path": pid_path, "log_path": log_path}
    if pid_reused:
        res["pid_reused"] = True
    return res


def _print_output(data: Dict[str, Any], as_json: bool, text_lines: Optional[List[str]] = None) -> None:
    if as_json or text_lines is None:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print("\n".join(text_lines))


_BLOCKING_DIAGNOSES = ("STALLED_OR_BLOCKED", "STARTUP_ERROR", "IDLE_NOT_AWAKENED")


def _is_worker_blocked_or_waiting(w: Dict[str, Any], events: Optional[List[Dict[str, Any]]] = None) -> Tuple[bool, str]:
    """判定员工是否处于阻塞、启动报错、未唤醒或等待人工交互态（命中时严禁自动消蓝点）。"""
    status = str(w.get("status") or "").strip()
    if status == "blocked":
        return True, "worker_blocked"
    if w.get("blocked_at_step") is not None:
        return True, "unresolved_blocked_step"
    diag = str(w.get("last_diagnosis") or "").strip()
    if diag in _BLOCKING_DIAGNOSES:
        return True, f"blocking_diagnosis:{diag}"
    last_report = w.get("last_report")
    if isinstance(last_report, dict) and str(last_report.get("status") or "") == "blocked":
        return True, "last_report_blocked"
    if events:
        pending = core.detect_pending_user_interaction(events)
        if pending:
            return True, f"pending_user_interaction:{','.join(pending)}"
    return False, ""


def _try_mark_conversation_read(
    conv_id: str,
    *,
    w: Optional[Dict[str, Any]] = None,
    events: Optional[List[Dict[str, Any]]] = None,
    summary: Optional[Dict[str, Any]] = None,
    check_blocking: bool = True,
    allow_already_read_skip: bool = False,
) -> Dict[str, Any]:
    """安全温和地尝试消除已完工空闲员工未读小蓝点；失败或遇非空闲/阻塞态绝不抛错。"""
    cid = str(conv_id or "").strip()
    if not cid:
        return {"ok": False, "skipped": True, "reason": "empty_conversation_id"}

    if check_blocking and isinstance(w, dict):
        is_blk, blk_reason = _is_worker_blocked_or_waiting(w, events=events)
        if is_blk:
            return {"ok": False, "skipped": True, "reason": blk_reason}

    eff_summary = summary
    if eff_summary is None:
        traj_res = core.fetch_all_trajectory_summaries()
        if traj_res.get("ok"):
            summaries = traj_res.get("summaries") or {}
            cand = summaries.get(cid)
            if isinstance(cand, dict):
                eff_summary = cand

    last_mod = ""
    if isinstance(eff_summary, dict):
        info = core.extract_trajectory_unread_info(eff_summary)
        if not info["is_idle"]:
            return {"ok": False, "skipped": True, "reason": f"not_idle:{info['status'] or 'UNKNOWN'}"}
        if allow_already_read_skip and not info["needs_mark_read"]:
            return {"ok": True, "skipped": True, "already_read": True, "last_modified_time": info["last_modified_time"]}
        last_mod = info["last_modified_time"]
    else:
        rpc_data = core.fetch_conversation_state(cid)
        run_state = core.extract_run_state(rpc_data)
        if run_state != "RUN_STATE_IDLE":
            return {"ok": False, "skipped": True, "reason": f"not_idle:{run_state}"}

    mark_res = core.mark_conversation_read(cid, last_modified_time=last_mod)
    if mark_res.get("ok"):
        return {
            "ok": True,
            "skipped": False,
            "last_modified_time": last_mod,
            "last_user_view_time": mark_res.get("last_user_view_time", ""),
        }
    return {
        "ok": False,
        "skipped": False,
        "reason": str(mark_res.get("error") or "rpc_failed"),
        "last_modified_time": last_mod,
    }


def _ensure_company(state_dir: str, company_id: Optional[str], include_archived: bool = False):
    state = core.load_state(state_dir, include_archived=include_archived)
    cid, comp = core.resolve_company(state, company_id)
    if not comp:
        return state, "", None
    return state, cid, comp


def _reconcile_requested_ceo_archives(
    state_dir: str,
    company_id: str,
    company: Optional[Dict[str, Any]] = None,
) -> int:
    """静默核实并补齐标记 archive_requested=True 且宿主已归档的历史控制台记录（0 异常阻断）。"""
    try:
        comp = company
        if not isinstance(comp, dict):
            st = core.load_state(state_dir, include_archived=False)
            comp = (st.get("companies") or {}).get(company_id)
        if not isinstance(comp, dict):
            return 0
        active_ceo = str(comp.get("ceo_conversation_id") or "").strip()
        targets: List[str] = []
        for h in (comp.get("ceo_history") or []):
            if not isinstance(h, dict):
                continue
            if h.get("archived") is not False or h.get("archive_requested") is not True:
                continue
            h_cid = str(h.get("conversation_id") or "").strip()
            if not h_cid or h_cid == active_ceo:
                continue
            targets.append(h_cid)
        if not targets:
            return 0
        now_ts = core.now_iso()
        backfilled: List[str] = []
        for h_cid in targets:
            rpc_data = core.fetch_conversation_state(h_cid)
            if not isinstance(rpc_data, dict) or "error" in rpc_data:
                continue
            conv_obj = core.extract_conversation_obj(rpc_data)
            if not isinstance(conv_obj, dict):
                continue
            ann = conv_obj.get("annotations") if isinstance(conv_obj.get("annotations"), dict) else {}
            if ann.get("archived") is True:
                backfilled.append(h_cid)
        if not backfilled:
            return 0
        bf_set = set(backfilled)

        def _commit_bf(cur_st: Dict[str, Any]) -> int:
            c_obj = (cur_st.get("companies") or {}).get(company_id)
            if not isinstance(c_obj, dict):
                return 0
            cnt = 0
            for h in (c_obj.get("ceo_history") or []):
                if isinstance(h, dict) and str(h.get("conversation_id") or "").strip() in bf_set and h.get("archived") is False:
                    h["archived"] = True
                    h["archived_at"] = now_ts
                    h["archive_backfilled"] = True
                    cnt += 1
            if cnt:
                c_obj["updated_at"] = now_ts
            return cnt

        _, count = core.update_state(state_dir, _commit_bf)
        return int(count or 0)
    except Exception:
        return 0


def _detect_carbon_in_source(
    src_cfg: Optional[Dict[str, Any]],
    *extra_models: Any,
) -> Tuple[bool, str]:
    """检测源会话配置或账本模型字段是否挂在 Carbon 家族。"""
    hit, hit_model = core.is_carbon_execution_config(src_cfg)
    if hit:
        return True, hit_model
    for m in extra_models:
        if m and core.is_carbon_model(m):
            return True, str(m).strip()
    return False, ""


def _detect_over_cap_in_source(
    src_cfg: Optional[Dict[str, Any]],
    *extra_models: Any,
    allow_carbon: bool = False,
    allow_xhigh: bool = False,
) -> Tuple[bool, str, str]:
    """检测源会话配置或账本模型字段是否命中被封顶模型（Carbon / XHigh），返回 (hit, cap_kind, hit_model)。"""
    hit, cap_kind, hit_model = core.is_over_cap_execution_config(
        src_cfg,
        allow_carbon=allow_carbon,
        allow_xhigh=allow_xhigh,
    )
    if hit:
        return True, cap_kind, hit_model
    if not allow_carbon:
        for m in extra_models:
            if m and core.is_carbon_model(m):
                return True, "carbon", str(m).strip()
    if not allow_xhigh:
        for m in extra_models:
            if m and core.is_xhigh_model(m):
                return True, "xhigh", str(m).strip()
    return False, "", ""


def _cap_carbon_to_neon_single(
    profile: Optional[Dict[str, Any]],
    base_source_cfg: Optional[Dict[str, Any]],
    hit_model: str,
    source_desc: str,
) -> Tuple[str, str, Dict[str, Any], Dict[str, Any], str]:
    """当 allow_carbon=False 且继承/源会话命中 Carbon 时，强制降档封顶为 Gemini Neon (High) 纯单模型。"""
    cap_spec = core.resolve_worker_model_spec(raw_model=core.CARBON_CAP_MODEL, profile=profile)
    if cap_spec.get("mode") == "single" and cap_spec.get("enum"):
        cap_model_id = str(cap_spec["model_id"])
        cap_enum = str(cap_spec["enum"])
        cap_label = str(cap_spec.get("label") or core.CARBON_CAP_MODEL_LABEL)
    else:
        cap_model_id = core.CARBON_CAP_MODEL
        cap_enum = core.CARBON_CAP_MODEL_ENUM
        cap_label = core.CARBON_CAP_MODEL_LABEL
    custom_spec, cascade_cfg = core.build_single_model_cascade_config(
        cap_enum,
        base_source_cfg=base_source_cfg,
    )
    reason = (
        f"已启用成本封顶保护（默认禁用 Carbon，检测到{source_desc}运行在 `{hit_model}`），"
        f"自动降档为 {cap_label}"
    )
    print(f"[project-console] {reason}", file=sys.stderr)
    return cap_model_id, cap_enum, custom_spec, cascade_cfg, reason


def _cap_over_cap_to_single(
    profile: Optional[Dict[str, Any]],
    base_source_cfg: Optional[Dict[str, Any]],
    cap_kind: str,
    hit_model: str,
    source_desc: str,
) -> Tuple[str, str, Dict[str, Any], Dict[str, Any], str]:
    """当继承/源会话命中 Carbon 或 XHigh 时，统一收敛为合规单模型配置。"""
    if cap_kind == "carbon":
        return _cap_carbon_to_neon_single(profile, base_source_cfg, hit_model, source_desc)
    target_high_id = core.downgrade_xhigh_to_high(hit_model)
    cap_spec = core.resolve_worker_model_spec(raw_model=target_high_id, profile=profile)
    if cap_spec.get("mode") == "single" and cap_spec.get("enum"):
        cap_model_id = str(cap_spec["model_id"])
        cap_enum = str(cap_spec["enum"])
        cap_label = str(cap_spec.get("label") or cap_model_id)
    else:
        cap_model_id = core.CARBON_CAP_MODEL
        cap_enum = core.CARBON_CAP_MODEL_ENUM
        cap_label = core.CARBON_CAP_MODEL_LABEL
    custom_spec, cascade_cfg = core.build_single_model_cascade_config(
        cap_enum,
        base_source_cfg=base_source_cfg,
    )
    reason = (
        f"已启用成本封顶保护（默认禁用 XHigh，检测到{source_desc}运行在 `{hit_model}`），"
        f"自动收敛为 {cap_label}"
    )
    print(f"[project-console] {reason}", file=sys.stderr)
    return cap_model_id, cap_enum, custom_spec, cascade_cfg, reason


# ==============================================================================
# 子命令实现
# ==============================================================================


def _format_console_title(comp_name: str, gen: int) -> str:
    """生成活跃项目控制台统一标准标题。"""
    return core.format_console_title(comp_name, gen)


def _format_handed_off_title(comp_name: str, gen: int) -> str:
    """生成已交班旧项目控制台统一标准标题。"""
    return core.format_handed_off_title(comp_name, gen)


def _resolve_console_handoff_title(
    comp_name: str,
    new_gen: int,
    raw_title: Optional[str],
    allow_custom_title: bool,
) -> Tuple[str, str]:
    """解析交班目标标题，默认硬锁为统一标准格式，返回 (new_title, ignored_custom_title)。"""
    standard_title = _format_console_title(comp_name, new_gen)
    requested_title = core.strip_console_activity_badge(str(raw_title or "")).strip()
    if allow_custom_title and requested_title:
        return requested_title, ""
    if requested_title and requested_title != standard_title:
        return standard_title, requested_title
    return standard_title, ""


def cmd_init(args: argparse.Namespace) -> int:
    state_dir = core.get_state_dir(args.state_dir or None)
    ceo_conv_id = (args.ceo_id or core.get_current_conversation_id()).strip()
    workspace_dir = os.path.abspath(args.workspace or os.getcwd())
    ws_norm = core.normalize_repo_path(workspace_dir)
    company_name = (args.name or os.path.basename(workspace_dir) or "project").strip()
    explicit_cid = (args.company_id or "").strip()
    base_id = core.slugify_id(explicit_cid or company_name, fallback="project", hash_source=workspace_dir)

    src_cfg = core.extract_source_execution_config(ceo_conv_id) if ceo_conv_id else {}
    ws_uris = src_cfg.get("workspace_uris") or [core.path_to_file_uri(workspace_dir)]
    project_id = str(args.project_id or src_cfg.get("project_id") or core.get_current_project_id())
    environment_id = str(src_cfg.get("environment_id") or "")

    def _apply_init(st: Dict[str, Any]) -> Dict[str, Any]:
        companies = st.setdefault("companies", {})
        resolved_id = base_id
        existing = companies.get(resolved_id)
        # 未显式指定 --company-id 且派生 ID 未命中时，按标准化工作区路径反查既有老项目，防止中文老项目分裂出第二份账本
        if not explicit_cid and not isinstance(existing, dict):
            for cid_key, c_val in companies.items():
                if not isinstance(c_val, dict):
                    continue
                c_ws = core.normalize_repo_path(str(c_val.get("workspace_dir") or ""))
                if c_ws and c_ws == ws_norm:
                    resolved_id = cid_key
                    existing = c_val
                    break
        if isinstance(existing, dict):
            existing_ws = core.normalize_repo_path(str(existing.get("workspace_dir") or ""))
            if existing_ws and existing_ws != ws_norm:
                if explicit_cid:
                    return {
                        "conflict": True,
                        "error": (
                            f"项目 ID `{resolved_id}` 已被其他工作区占用（{existing.get('workspace_dir')}），"
                            f"拒绝覆盖为 {workspace_dir}。请更换 --company-id。"
                        ),
                    }
                short_h = core.stable_short_hash(ws_norm, 6)
                candidate = f"{resolved_id[:33]}-{short_h}"
                suffix = 2
                while isinstance(companies.get(candidate), dict):
                    cand_ws = core.normalize_repo_path(str(companies[candidate].get("workspace_dir") or ""))
                    if cand_ws == ws_norm:
                        break
                    candidate = f"{resolved_id[:30]}-{short_h}-{suffix}"
                    suffix += 1
                resolved_id = candidate
                existing = companies.get(resolved_id)

        comp_dir = core.get_company_dir(state_dir, resolved_id)
        os.makedirs(comp_dir, exist_ok=True)
        constraints_path = core.get_constraints_path(state_dir, resolved_id)
        if not os.path.isfile(constraints_path):
            with open(constraints_path, "w", encoding="utf-8") as fh:
                fh.write(
                    f"# {company_name} 全局红线账本\n\n"
                    "## 1. 硬性红线（绝不可违背）\n"
                    "- 记录所有角色必须遵守的硬性业务约束、接口契约与禁止事项。\n\n"
                    "## 2. 保留约束与已定结论（严禁矫枉过正）\n"
                    "- 调整策略时不得擅自丢弃已确定的目标与范围。\n\n"
                    "## 3. 已踩坑与证伪路径（严禁重蹈覆辙）\n"
                    "- 员工轮岗或控制台交班时自动继承本账本。\n"
                )

        if isinstance(existing, dict):
            ceo_gen = int(existing.get("ceo_generation", 1))
            existing["name"] = company_name
            existing["workspace_dir"] = workspace_dir
            existing["workspace_uris"] = ws_uris
            existing["project_id"] = project_id
            existing["environment_id"] = environment_id
            if ceo_conv_id:
                existing["ceo_conversation_id"] = ceo_conv_id
            existing["constraints_path"] = constraints_path
            existing["updated_at"] = core.now_iso()
        else:
            ceo_gen = 1
            companies[resolved_id] = {
                "company_id": resolved_id,
                "name": company_name,
                "workspace_dir": workspace_dir,
                "workspace_uris": ws_uris,
                "project_id": project_id,
                "environment_id": environment_id,
                "ceo_conversation_id": ceo_conv_id,
                "ceo_generation": ceo_gen,
                "ceo_history": [],
                "model_switch_count": 0,
                "last_model_switch_at": "",
                "last_model_switch_from": "",
                "last_model_switch_to": "",
                "last_model_switch_generation": None,
                "constraints_path": constraints_path,
                "write_locks": {},
                "workers": {},
                "pending_events": [],
                "created_at": core.now_iso(),
                "updated_at": core.now_iso(),
            }
        st["active_company_id"] = resolved_id
        return {
            "conflict": False,
            "company_id": resolved_id,
            "ceo_gen": ceo_gen,
            "constraints_path": constraints_path,
        }

    _, init_res = core.update_state(state_dir, _apply_init)
    if init_res.get("conflict"):
        _print_output({"ok": False, "error": init_res["error"]}, args.json)
        return 1

    company_id = str(init_res["company_id"])
    ceo_gen = int(init_res["ceo_gen"])
    constraints_path = str(init_res["constraints_path"])
    state_path = core.get_state_path(state_dir)

    pin_res: Optional[Dict[str, Any]] = None
    if args.pin and ceo_conv_id:
        title = _format_console_title(company_name, ceo_gen)
        pin_res = core.update_conversation_annotations(
            ceo_conv_id,
            title=title,
            pinned=True,
            tags=["project-console", "console"],
        )

    out = {
        "ok": True,
        "company_id": company_id,
        "name": company_name,
        "workspace_dir": workspace_dir,
        "ceo_conversation_id": ceo_conv_id,
        "ceo_generation": ceo_gen,
        "state_path": state_path,
        "constraints_path": constraints_path,
        "pinned": bool(args.pin and pin_res and "error" not in pin_res),
    }
    if pin_res and "error" in pin_res:
        out["pin_warning"] = pin_res["error"]

    lines = [
        f"项目控制台已就绪：{company_name}（id={company_id}）",
        f"- 控制台对话：{ceo_conv_id or '(未检测到环境变量)'}（第 {ceo_gen} 班）",
        f"- 主项目目录：{workspace_dir}",
        f"- 全局红线账本：{constraints_path}",
        f"- 持久化账本：{state_path}",
    ]
    _print_output(out, args.json, lines)
    return 0


_ABNORMAL_NON_IDLE_DIAGNOSES = frozenset({
    "ACTIVE_RUNNING",
    "ACTIVE_BACKGROUND_TASK",
    "WAITING_SUBAGENT",
    "STALLED_OR_BLOCKED",
    "STARTUP_ERROR",
    "IDLE_NOT_AWAKENED",
    "CANCELLING",
})


def _is_accepted_normal_idle(
    status: Any,
    accepted_at: Any,
    blocking_signals: Any,
    startup_error: Any,
    diagnosis: Any = "",
) -> bool:
    """判定员工是否为“已验收正常空闲”状态（status==idle 且已验收且无阻塞/无启动报错/无异常诊断）。"""
    diag_str = str(diagnosis or "").strip().upper()
    if diag_str and diag_str in _ABNORMAL_NON_IDLE_DIAGNOSES:
        return False
    return (
        str(status or "") == "idle"
        and bool(str(accepted_at or "").strip())
        and not bool(blocking_signals)
        and not bool(str(startup_error or "").strip())
    )


def _format_idle_duration(idle_hours: Optional[float]) -> str:
    """格式化员工真实闲置时长（复用核心纯函数，如 18m / 2.3h / 1.1d）。"""
    return core.format_idle_duration(idle_hours)


def cmd_board(args: argparse.Namespace) -> int:
    state_dir = core.get_state_dir(args.state_dir or None)
    _, cid, comp = _ensure_company(state_dir, args.company_id, include_archived=bool(args.include_archived))
    if not comp:
        _print_output({"ok": False, "error": "未找到活跃项目，请先运行 init"}, args.json)
        return 1

    if _reconcile_requested_ceo_archives(state_dir, cid, comp):
        _, cid, comp = _ensure_company(state_dir, cid, include_archived=bool(args.include_archived))
        if not comp:
            _print_output({"ok": False, "error": "未找到活跃项目，请先运行 init"}, args.json)
            return 1

    brain_root = core.get_brain_root()
    app_data = core.get_app_data_dir()
    profile = core.load_profile(app_data)
    now_ts = core.now_epoch()
    ceo_id = str(comp.get("ceo_conversation_id") or "")
    ceo_rpc = core.fetch_conversation_state(ceo_id) if ceo_id else {}
    ceo_run_state = core.extract_run_state(ceo_rpc) if ceo_id else "UNKNOWN"
    ceo_t_path = core.find_transcript_path(brain_root, ceo_id)
    ceo_events, ceo_max_step = core.load_transcript(ceo_t_path)
    ceo_health = core.analyze_context_health(ceo_events, os.path.join(brain_root, ceo_id), app_data, profile=profile)

    daemon = _get_daemon_status(state_dir, cid)
    locks = comp.get("write_locks") or {}
    include_idle = bool(getattr(args, "include_idle", False))

    worker_summaries: List[Dict[str, Any]] = []
    accepted_at_by_wid: Dict[str, str] = {}
    for wid, w in (comp.get("workers") or {}).items():
        if not isinstance(w, dict):
            continue
        if w.get("status") == "archived" and not args.include_archived:
            continue
        accepted_at_by_wid[wid] = str(w.get("accepted_at") or "").strip()
        w_idle_hours = core.compute_worker_idle_hours(w, now_ts=now_ts)
        w_idle_duration = _format_idle_duration(w_idle_hours)
        w_cid = str(w.get("conversation_id") or "")
        w_rpc = core.fetch_conversation_state(w_cid) if w_cid else {}
        w_run_state = core.extract_run_state(w_rpc) if w_cid else "UNKNOWN"
        w_t_path = core.find_transcript_path(brain_root, w_cid)
        w_events, _ = core.load_transcript(w_t_path)
        w_dir = os.path.join(brain_root, w_cid)
        wd = core.analyze_watchdog(
            events=w_events,
            run_state=w_run_state,
            baseline_step=int(w.get("baseline_step", -1)),
            conv_dir=w_dir,
            dispatched_at=str(w.get("dispatched_at") or ""),
            conv_id=w_cid,
        )
        wh = core.analyze_context_health(w_events, w_dir, app_data, profile=profile)
        worker_summaries.append({
            "worker_id": wid,
            "display_role": w.get("display_role") or w.get("role") or wid,
            "mode": w.get("mode"),
            "status": w.get("status"),
            "generation": w.get("generation", 1),
            "conversation_id": w_cid,
            "task_title": w.get("task_title") or "",
            "work_dir": w.get("work_dir") or comp.get("workspace_dir"),
            "branch": w.get("branch") or "",
            "run_state": w_run_state,
            "diagnosis": wd["diagnosis"],
            "startup_error": wd.get("startup_error", ""),
            "blocking_signals": wd["blocking_signals"],
            "max_step": wd["max_step"],
            "context_usage_pct": wh["context_usage_pct"],
            "est_calls_to_compaction": wh["est_calls_to_compaction"],
            "compaction_suitability": wh["compaction_suitability"],
            "health_level": wh["health_level"],
            "pollution_level": wh["pollution_level"],
            "recent_stateful_tools": wh["recent_stateful_tools"],
            "should_rotate": wh["should_rotate"],
            "idle_hours": round(w_idle_hours, 3) if w_idle_hours is not None else None,
            "idle_duration": w_idle_duration,
            "latest_reply_preview": core.truncate_text(wd["latest_reply_preview"].replace("\n", " "), 160, compact=True),
        })

    comp_for_advice = dict(comp)
    comp_for_advice.setdefault("company_id", cid)
    model_advice = core.recommend_console_model(
        comp_for_advice,
        events=ceo_events,
        brain_root=brain_root,
        app_data_dir=app_data,
        profile=profile,
    )
    all_workers_idle = all(str(ws.get("status") or "") == "idle" for ws in worker_summaries)
    milestone_handoff_hint = ""
    if all_workers_idle and ceo_health["context_usage_pct"] >= 45.0:
        milestone_handoff_hint = (
            f"当前阶段已收口（控制台占用 {ceo_health['context_usage_pct']}%），可考虑清爽置顶交班。"
        )

    out = {
        "ok": True,
        "company_id": cid,
        "name": comp.get("name"),
        "workspace_dir": comp.get("workspace_dir"),
        "constraints_path": comp.get("constraints_path"),
        "profile_loaded": profile is not None,
        "daemon": daemon,
        "pending_events_count": len(comp.get("pending_events") or []),
        "write_locks": locks,
        "ceo": {
            "conversation_id": ceo_id,
            "generation": comp.get("ceo_generation", 1),
            "run_state": ceo_run_state,
            "max_step": ceo_max_step,
            **ceo_health,
            "model_advice": model_advice,
            "milestone_handoff_hint": milestone_handoff_hint,
        },
        "workers": worker_summaries,
    }

    show_advice_banner = bool(
        model_advice.get("auto_eligible")
        and model_advice.get("auto_action") in ("upgrade", "downgrade")
    )
    if show_advice_banner:
        short_lbl = str(model_advice.get("short_label") or "").strip()
        advice_suffix = f" | 自动切模就绪={model_advice['auto_action']}"
        if short_lbl:
            advice_suffix += f" | 模型建议={short_lbl}"
    else:
        advice_suffix = ""
    lines = [
        f"=== 看板：{comp.get('name')} (`{cid}`) ===",
        f"守护：{'运行中 pid=' + str(daemon['pid']) if daemon['running'] else '未运行'} | 待发战报：{len(comp.get('pending_events') or [])} | 校准：{'已加载' if profile else '未校准(500k)'}",
        f"控制台：第 {comp.get('ceo_generation', 1)} 班 | 水位 {ceo_health['context_usage_pct']}% | {ceo_health['health_level']}/污染{ceo_health['pollution_level']} | 建议交班={ceo_health['should_rotate']}{advice_suffix}",
        f"写锁：{len(locks)} 个",
    ]
    if milestone_handoff_hint:
        lines.append(f"里程碑提醒：{milestone_handoff_hint}")
    for _, lk in locks.items():
        lines.append(f"  - {lk.get('repo_path')} <= 员工 `{lk.get('worker_id')}`")
    lines.append("")
    if not worker_summaries:
        lines.append("员工列表：（暂无活跃员工）")
    else:
        lines.append("员工列表：")
        for ws in worker_summaries:
            rot_flag = " [建议轮岗]" if ws["should_rotate"] else ""
            blk_flag = f" [阻塞:{','.join(ws['blocking_signals'])}]" if ws["blocking_signals"] else ""
            sf_flag = f" [活状态:{','.join(ws['recent_stateful_tools'])}]" if ws["recent_stateful_tools"] else ""
            acc_at = accepted_at_by_wid.get(ws["worker_id"], "")
            is_accepted_idle = _is_accepted_normal_idle(
                ws["status"],
                acc_at,
                ws["blocking_signals"],
                ws.get("startup_error", ""),
                diagnosis=ws.get("diagnosis", ""),
            )
            idle_label = f"idle {ws['idle_duration']}" if ws.get("idle_duration") else "idle"
            if is_accepted_idle and not include_idle:
                lines.append(
                    f"  - `{ws['worker_id']}` ({ws['display_role']}, {ws['mode']}, #{ws['generation']}) | "
                    f"{idle_label} | 水位={ws['context_usage_pct']}%/{ws['health_level']}{rot_flag}{sf_flag}"
                )
                continue
            status_disp = f"{ws['status']} ({ws['idle_duration']})" if (ws["status"] == "idle" and ws.get("idle_duration")) else ws["status"]
            lines.append(
                f"  - `{ws['worker_id']}` ({ws['display_role']}, {ws['mode']}, #{ws['generation']}) | "
                f"状态={status_disp} | 诊断={ws['diagnosis']} | 水位={ws['context_usage_pct']}%/{ws['health_level']}{rot_flag}{blk_flag}{sf_flag}"
            )
            if ws.get("startup_error"):
                lines.append(f"    启动报错：{ws['startup_error']}")
            if ws["task_title"]:
                lines.append(f"    任务：{ws['task_title']}")
            if ws["latest_reply_preview"]:
                lines.append(f"    最新：{ws['latest_reply_preview']}")

    _print_output(out, args.json, lines)
    return 0


def cmd_hire(args: argparse.Namespace) -> int:
    state_dir = core.get_state_dir(args.state_dir or None)
    _, cid, comp = _ensure_company(state_dir, args.company_id)
    if not comp:
        _print_output({"ok": False, "error": "未找到活跃项目，请先运行 init"}, args.json)
        return 1

    worker_id = core.slugify_id(args.worker_id, fallback="worker")
    existing = (comp.get("workers") or {}).get(worker_id)
    if isinstance(existing, dict) and existing.get("status") != "archived" and not args.replace:
        _print_output({"ok": False, "error": f"员工 `{worker_id}` 已存在且未归档；如需续派请用 dispatch，如需换人请用 rotate-worker"}, args.json)
        return 1
    replaced_old_worker: Optional[Dict[str, Any]] = (
        dict(existing) if (isinstance(existing, dict) and existing.get("status") != "archived" and args.replace) else None
    )
    if isinstance(replaced_old_worker, dict):
        old_status = str(replaced_old_worker.get("status") or "").strip()
        if old_status == "working":
            _print_output(
                {"ok": False, "error": f"拒绝替换员工 `{worker_id}`：旧员工仍处于 `working` 在途态，请等待完工/阻塞处置或先归档后再替换"},
                args.json,
            )
            return 1
        old_wt_path = str(replaced_old_worker.get("worktree_path") or "").strip()
        if old_wt_path and os.path.exists(old_wt_path):
            _print_output(
                {"ok": False, "error": f"拒绝替换员工 `{worker_id}`：旧员工关联的 worktree 目录仍存在（{old_wt_path}），请先运行 cleanup-worktree"},
                args.json,
            )
            return 1

    mode = args.mode
    repo_dir = os.path.abspath(args.workspace or comp.get("workspace_dir") or os.getcwd())
    work_dir = repo_dir
    worktree_path = ""
    branch_name = ""

    prompt_body = _read_text_arg(args.prompt, args.prompt_file, "工单内容")
    if not prompt_body.strip():
        _print_output({"ok": False, "error": "必须提供 --prompt 或 --prompt-file"}, args.json)
        return 1

    # 提前解析员工模型（遇到无法识别模型立即拒绝，不占用写锁或创建 worktree）
    profile = core.load_profile(core.get_app_data_dir())
    cli_model = getattr(args, "model", None)
    explicit_from_ceo = bool(getattr(args, "model_from_ceo", False))
    raw_model_arg = cli_model if (cli_model is not None and str(cli_model).strip()) else ("inherit" if explicit_from_ceo else None)
    try:
        model_spec = core.resolve_worker_model_spec(raw_model=raw_model_arg, profile=profile, role=args.role)
    except ValueError as exc:
        _print_output({"ok": False, "error": str(exc)}, args.json)
        return 1

    lock_acquired = False
    created_branch = False

    def _rollback_hire_resources() -> None:
        if lock_acquired:
            try:
                def _rollback_lock(st: Dict[str, Any]) -> None:
                    c_obj = (st.get("companies") or {}).get(cid)
                    if isinstance(c_obj, dict):
                        core.release_write_lock(c_obj, repo_dir, worker_id)
                core.update_state(state_dir, _rollback_lock)
            except Exception as rb_exc:
                print(
                    f"[project-console] 警告：回滚员工 `{worker_id}` 写锁失败（{type(rb_exc).__name__}: {rb_exc}）",
                    file=sys.stderr,
                )
        if worktree_path:
            try:
                core.remove_git_worktree(repo_dir, worktree_path, force=True)
            except Exception as rb_exc:
                print(
                    f"[project-console] 警告：回滚员工 `{worker_id}` worktree 失败（{type(rb_exc).__name__}: {rb_exc}）",
                    file=sys.stderr,
                )
            if created_branch and branch_name:
                try:
                    core._run_git(repo_dir, ["branch", "-D", branch_name], timeout=15)
                except Exception as rb_exc:
                    print(
                        f"[project-console] 警告：回滚员工 `{worker_id}` 分支 `{branch_name}` 失败（{type(rb_exc).__name__}: {rb_exc}）",
                        file=sys.stderr,
                    )

    if mode == "write-shared":
        def _reserve_lock(st: Dict[str, Any]) -> Tuple[bool, str, bool]:
            c_obj = (st.get("companies") or {}).get(cid)
            if not isinstance(c_obj, dict):
                return False, f"项目不存在: {cid}", False
            ex = (c_obj.get("workers") or {}).get(worker_id)
            if isinstance(ex, dict) and ex.get("status") != "archived":
                if not args.replace:
                    return False, f"员工 `{worker_id}` 已存在且未归档；如需续派请用 dispatch，如需换人请用 rotate-worker", False
                if str(ex.get("status") or "").strip() == "working":
                    return False, f"拒绝替换员工 `{worker_id}`：旧员工仍处于 `working` 在途态", False
                ex_wt = str(ex.get("worktree_path") or "").strip()
                if ex_wt and os.path.exists(ex_wt):
                    return False, f"拒绝替换员工 `{worker_id}`：旧员工关联的 worktree 目录仍存在（{ex_wt}）", False
            norm_repo = core.normalize_repo_path(repo_dir)
            prev_lock = (c_obj.get("write_locks") or {}).get(norm_repo)
            already_held_by_self = isinstance(prev_lock, dict) and str(prev_lock.get("worker_id") or "") == worker_id
            ok_l, msg_l = core.acquire_write_lock(c_obj, repo_dir, worker_id, state=st, current_company_id=cid)
            return ok_l, msg_l, bool(ok_l and not already_held_by_self)

        _, (ok_lock, lock_msg, lock_acquired) = core.update_state(state_dir, _reserve_lock)
        if not ok_lock:
            _print_output({"ok": False, "error": lock_msg}, args.json)
            return 1
    elif mode == "worktree":
        branch_name = args.branch or f"pc/{cid}/{worker_id}"
        wt_base = os.path.join(core.get_company_dir(state_dir, cid), "worktrees", worker_id)
        wt_res = core.create_git_worktree(repo_dir, wt_base, branch_name)
        if not wt_res.get("ok"):
            _print_output({"ok": False, "error": wt_res.get("error", "create worktree failed")}, args.json)
            return 1
        worktree_path = wt_res["worktree_path"]
        work_dir = worktree_path
        created_branch = True

    hire_committed = False
    created_conv_id = ""
    title = ""
    try:
        display_role = (args.display_role or args.role or worker_id).strip()
        task_title = (args.task_title or f"{display_role} 任务").strip()
        generation = 1
        title = f"[员工·{display_role} #{generation}] {task_title}"

        ticket = _build_worker_ticket(
            company_id=cid,
            company_name=str(comp.get("name") or cid),
            worker_id=worker_id,
            display_role=display_role,
            mode=mode,
            work_dir=work_dir,
            task_title=task_title,
            body=prompt_body,
            constraints_path=str(comp.get("constraints_path") or ""),
            is_followup=False,
        )

        ceo_id = str(comp.get("ceo_conversation_id") or "")
        allow_carbon = core.resolve_allow_carbon(profile)
        allow_xhigh = core.resolve_allow_xhigh(profile)
        carbon_cap_reason = str(model_spec.get("carbon_cap_reason") or "").strip()
        xhigh_cap_reason = str(model_spec.get("xhigh_cap_reason") or "").strip()
        custom_agent_spec = None
        cascade_config = None
        plan_execute = False
        fallback_model = core.DEFAULT_WORKER_MODEL
        worker_model_id = ""
        worker_model_enum = ""

        if model_spec.get("mode") == "inherit":
            worker_model_id = "inherit"
            fallback_model = "pro"
            src_cfg: Dict[str, Any] = {}
            if ceo_id:
                ceo_events, _ = core.load_transcript(core.find_transcript_path(core.get_brain_root(), ceo_id))
                src_cfg = core.extract_source_execution_config(ceo_id, ceo_events)
            hit_cap, cap_kind, hit_model = _detect_over_cap_in_source(
                src_cfg,
                comp.get("ceo_model"),
                comp.get("ceo_model_enum"),
                allow_carbon=allow_carbon,
                allow_xhigh=allow_xhigh,
            )
            if hit_cap:
                (
                    worker_model_id,
                    worker_model_enum,
                    custom_agent_spec,
                    cascade_config,
                    cap_reason_str,
                ) = _cap_over_cap_to_single(profile, src_cfg, cap_kind, hit_model, "控制台")
                if cap_kind == "carbon":
                    carbon_cap_reason = cap_reason_str
                else:
                    xhigh_cap_reason = cap_reason_str
                fallback_model = worker_model_id
                plan_execute = False
            elif ceo_id:
                plan_execute = bool(src_cfg.get("plan_execute"))
                fallback_model = str(src_cfg.get("fallback_model_name") or "").strip() or "pro"
                custom_agent_spec, cascade_config = core.build_cascade_message_config(src_cfg)
                worker_model_enum = str(src_cfg.get("plan_model") or "").strip()
                if plan_execute and not cascade_config:
                    cascade_config = {
                        "plannerConfig": {"planModel": fallback_model},
                        "conversationHistoryConfig": {},
                    }
        else:
            worker_model_id = str(model_spec["model_id"])
            worker_model_enum = str(model_spec["enum"])
            fallback_model = worker_model_id
            plan_execute = False
            base_source_cfg = None
            if ceo_id:
                ceo_events, _ = core.load_transcript(core.find_transcript_path(core.get_brain_root(), ceo_id))
                base_source_cfg = core.extract_source_execution_config(ceo_id, ceo_events)
            custom_agent_spec, cascade_config = core.build_single_model_cascade_config(
                worker_model_enum,
                base_source_cfg=base_source_cfg,
            )

        ws_uris = [core.path_to_file_uri(work_dir)] if mode == "worktree" else (comp.get("workspace_uris") or [core.path_to_file_uri(work_dir)])
        create_res = core.create_conversation_and_send(
            workspace_uris=ws_uris,
            project_id=str(comp.get("project_id") or ""),
            environment_id=str(comp.get("environment_id") or ""),
            title=title,
            tags=["project-console", "worker", f"project:{cid}", f"role:{args.role}"],
            prompt_text=ticket,
            plan_execute=plan_execute,
            custom_agent_spec=custom_agent_spec,
            cascade_config=cascade_config,
            pinned=False,
            fallback_model=fallback_model,
        )
        if not create_res.get("ok"):
            orphan_id = str(create_res.get("new_conversation_id") or "").strip()
            if orphan_id:
                try:
                    core.update_conversation_annotations(
                        orphan_id,
                        title=f"[派单失败] {title}",
                        archived=True,
                    )
                except Exception:
                    pass
            _rollback_hire_resources()
            _print_output({"ok": False, "error": create_res.get("error", "创建员工对话失败"), "detail": create_res.get("detail", "")}, args.json)
            return 1

        new_conv_id = create_res["new_conversation_id"]
        created_conv_id = new_conv_id
        now_str = core.now_iso()
        new_worker_entry = {
            "worker_id": worker_id,
            "role": args.role,
            "display_role": display_role,
            "mode": mode,
            "repo_dir": repo_dir,
            "work_dir": work_dir,
            "worktree_path": worktree_path,
            "branch": branch_name,
            "conversation_id": new_conv_id,
            "generation": generation,
            "history": [],
            "title": title,
            "task_title": task_title,
            "worker_model": worker_model_id,
            "worker_model_enum": worker_model_enum,
            "status": "working",
            "baseline_step": -1,
            "dispatched_at": now_str,
            "dispatch_count": 1,
            "rework_round": 0,
            "last_notified_step": None,
            "last_notified_state": "",
            "watermark_warned_conv_id": "",
            "created_at": now_str,
            "updated_at": now_str,
        }

        def _commit_hire(st: Dict[str, Any]) -> None:
            c_obj = st.setdefault("companies", {}).get(cid)
            if not isinstance(c_obj, dict):
                raise core.CompanyNotFoundError(f"项目不存在: {cid}")
            # P2-2：锁内统一复检 --replace 旧员工状态与残留 worktree_path（覆盖 readonly/worktree 模式，消除 TOCTOU）
            ex_cur = (c_obj.get("workers") or {}).get(worker_id)
            if isinstance(ex_cur, dict) and str(ex_cur.get("status") or "").strip() != "archived":
                if not args.replace:
                    raise ValueError(f"员工 `{worker_id}` 已存在且未归档；如需续派请用 dispatch，如需换人请用 rotate-worker")
                if str(ex_cur.get("status") or "").strip() == "working":
                    raise ValueError(f"拒绝替换员工 `{worker_id}`：旧员工仍处于 `working` 在途态")
                ex_wt = str(ex_cur.get("worktree_path") or "").strip()
                if ex_wt and os.path.exists(ex_wt):
                    raise ValueError(f"拒绝替换员工 `{worker_id}`：旧员工关联的 worktree 目录仍存在（{ex_wt}）")
            # --replace 成功提交时，释放旧员工在其他仓库/旧模式下遗留的写锁
            if isinstance(replaced_old_worker, dict):
                locks_map = c_obj.get("write_locks")
                if isinstance(locks_map, dict):
                    keep_norm = core.normalize_repo_path(repo_dir) if mode == "write-shared" else ""
                    for lk_key in list(locks_map.keys()):
                        lk_entry = locks_map.get(lk_key)
                        if not isinstance(lk_entry, dict):
                            continue
                        if str(lk_entry.get("worker_id") or "") != worker_id:
                            continue
                        if keep_norm and core.normalize_repo_path(str(lk_entry.get("repo_path") or lk_key)) == keep_norm:
                            continue
                        locks_map.pop(lk_key, None)
            c_obj.setdefault("workers", {})[worker_id] = new_worker_entry
            c_obj["updated_at"] = now_str

        core.update_state(state_dir, _commit_hire)
        hire_committed = True
    except Exception:
        if not hire_committed:
            if created_conv_id:
                try:
                    core.update_conversation_annotations(
                        created_conv_id,
                        title=f"[派单失败] {title or worker_id}",
                        archived=True,
                    )
                except Exception:
                    pass
            _rollback_hire_resources()
        raise

    replaced_old_conv_id = ""
    replaced_old_archived = False
    replaced_old_marked_read = False
    replace_archive_warning = ""
    if isinstance(replaced_old_worker, dict):
        replaced_old_conv_id = str(replaced_old_worker.get("conversation_id") or "").strip()
        if replaced_old_conv_id and replaced_old_conv_id != new_conv_id:
            old_title = str(replaced_old_worker.get("title") or worker_id)
            old_arch_title = old_title if old_title.startswith("[已归档]") else f"[已归档] {old_title}"
            try:
                old_arch_res = core.update_conversation_annotations(
                    replaced_old_conv_id,
                    title=old_arch_title,
                    archived=True,
                    tags=["project-console", "worker-retired", f"project:{cid}"],
                )
                if isinstance(old_arch_res, dict) and "error" not in old_arch_res:
                    replaced_old_archived = True
                    try:
                        mr_old = _try_mark_conversation_read(
                            replaced_old_conv_id,
                            w=replaced_old_worker,
                            check_blocking=True,
                            allow_already_read_skip=False,
                        )
                        replaced_old_marked_read = bool(mr_old.get("ok") and not mr_old.get("skipped"))
                    except Exception:
                        replaced_old_marked_read = False
                else:
                    err_txt = str(old_arch_res.get("error") or "rpc_failed") if isinstance(old_arch_res, dict) else "unexpected_response"
                    replace_archive_warning = f"被替换旧员工对话 `{replaced_old_conv_id}` 自动归档失败（不阻断新员工创建）: {err_txt}"
            except Exception as exc:
                replace_archive_warning = f"被替换旧员工对话 `{replaced_old_conv_id}` 自动归档失败（不阻断新员工创建）: {type(exc).__name__}: {exc}"

    core.sync_console_activity_badge(state_dir, cid)

    model_fallback_reason = str(model_spec.get("fallback_reason") or "").strip()
    out = {
        "ok": True,
        "company_id": cid,
        "worker_id": worker_id,
        "conversation_id": new_conv_id,
        "mode": mode,
        "work_dir": work_dir,
        "branch": branch_name,
        "title": title,
        "worker_model": worker_model_id,
        "worker_model_enum": worker_model_enum,
        "via": create_res.get("via"),
        "warnings": list(create_res.get("warnings", [])),
    }
    lines = [
        f"已招聘并派单给员工 `{worker_id}`（{display_role}，模式={mode}）",
        f"- 对话标题：{title}",
        f"- 工作目录：{work_dir}" + (f"（分支 {branch_name}）" if branch_name else ""),
    ]
    if replaced_old_conv_id and replaced_old_conv_id != new_conv_id:
        out["replaced_old_conversation_id"] = replaced_old_conv_id
        out["replaced_old_archived"] = replaced_old_archived
        out["replaced_old_marked_read"] = replaced_old_marked_read
        if replace_archive_warning:
            out["warnings"].append(replace_archive_warning)
            lines.append(f"- 旧员工归档提示：{replace_archive_warning}")
        elif replaced_old_archived:
            read_note = "并已消蓝点" if replaced_old_marked_read else ""
            lines.append(f"- 已自动归档被替换旧员工对话 `{replaced_old_conv_id}`{read_note}")
    if model_fallback_reason:
        out["model_fallback_reason"] = model_fallback_reason
        lines.append(f"- 模型提示：{model_fallback_reason}")
    if carbon_cap_reason:
        out["carbon_capped"] = True
        out["carbon_cap_reason"] = carbon_cap_reason
        out["warnings"].append(carbon_cap_reason)
        lines.append(f"- 成本封顶提示：{carbon_cap_reason}")
    if xhigh_cap_reason:
        out["xhigh_capped"] = True
        out["xhigh_cap_reason"] = xhigh_cap_reason
        out["warnings"].append(xhigh_cap_reason)
        lines.append(f"- 成本封顶提示：{xhigh_cap_reason}")
    _print_output(out, args.json, lines)
    return 0


def cmd_dispatch(args: argparse.Namespace) -> int:
    state_dir = core.get_state_dir(args.state_dir or None)
    _, cid, comp = _ensure_company(state_dir, args.company_id)
    if not comp:
        _print_output({"ok": False, "error": "未找到活跃项目"}, args.json)
        return 1

    worker_id = args.worker_id.strip()
    w = (comp.get("workers") or {}).get(worker_id)
    if not isinstance(w, dict) or w.get("status") == "archived":
        _print_output({"ok": False, "error": f"员工 `{worker_id}` 不存在或已归档"}, args.json)
        return 1

    current_rework = int(w.get("rework_round", 0))
    if args.rework and current_rework >= 3 and not args.force:
        _print_output({
            "ok": False,
            "rework_limit_reached": True,
            "rework_round": current_rework,
            "max_rework_rounds": 3,
            "error": (
                f"员工 `{worker_id}` 已达到返工上限（{current_rework}/3 轮），已硬拦截。"
                "请停下来向老板汇报卡点与建议，或由老板确认后显式加 --force 强制打回。"
            ),
        }, args.json)
        return 2

    conv_id = str(w.get("conversation_id") or "")
    t_path = core.find_transcript_path(core.get_brain_root(), conv_id)
    events, max_step = core.load_transcript(t_path)
    health = core.analyze_context_health(events, os.path.join(core.get_brain_root(), conv_id), core.get_app_data_dir())

    if health.get("should_rotate") and not args.force:
        _print_output({
            "ok": False,
            "rotate_recommended": True,
            "error": (
                f"员工 `{worker_id}` 当前上下文已达 {health['context_usage_pct']}% "
                f"（健康={health['health_level']}，污染={health['pollution_level']}），"
                "建议先执行 rotate-worker 透明换人接力，或显式加 --force 强制续派。"
            ),
            "health": health,
        }, args.json)
        return 2

    profile = core.load_profile(core.get_app_data_dir())
    cli_model = getattr(args, "model", None)
    cli_model_spec: Optional[Dict[str, Any]] = None
    if cli_model is not None and str(cli_model).strip():
        try:
            cli_model_spec = core.resolve_worker_model_spec(raw_model=str(cli_model).strip(), profile=profile)
        except ValueError as exc:
            _print_output({"ok": False, "error": str(exc)}, args.json)
            return 1

    mode = str(w.get("mode") or "readonly")
    repo_dir = str(w.get("repo_dir") or comp.get("workspace_dir"))
    lock_newly_acquired = False

    def _rollback_disp_lock() -> None:
        if not lock_newly_acquired:
            return
        def _rel(st: Dict[str, Any]) -> None:
            c_obj = (st.get("companies") or {}).get(cid)
            if isinstance(c_obj, dict):
                core.release_write_lock(c_obj, repo_dir, worker_id)
        core.update_state(state_dir, _rel)

    if mode == "write-shared":
        def _acquire_disp_lock(st: Dict[str, Any]) -> Tuple[bool, str, bool]:
            c_obj = (st.get("companies") or {}).get(cid)
            if not isinstance(c_obj, dict):
                return False, f"项目不存在: {cid}", False
            norm_repo = core.normalize_repo_path(repo_dir)
            prev_lock = (c_obj.get("write_locks") or {}).get(norm_repo)
            already_held_by_self = isinstance(prev_lock, dict) and str(prev_lock.get("worker_id") or "") == worker_id
            ok_l, msg_l = core.acquire_write_lock(c_obj, repo_dir, worker_id, state=st, current_company_id=cid)
            return ok_l, msg_l, bool(ok_l and not already_held_by_self)

        _, (ok_lock, lock_msg, lock_newly_acquired) = core.update_state(state_dir, _acquire_disp_lock)
        if not ok_lock:
            _print_output({"ok": False, "error": lock_msg}, args.json)
            return 1

    prompt_body = _read_text_arg(args.prompt, args.prompt_file, "派单内容")
    if not prompt_body.strip():
        _rollback_disp_lock()
        _print_output({"ok": False, "error": "必须提供 --prompt 或 --prompt-file"}, args.json)
        return 1

    task_title = (args.task_title or w.get("task_title") or "续派任务").strip()
    ticket = _build_worker_ticket(
        company_id=cid,
        company_name=str(comp.get("name") or cid),
        worker_id=worker_id,
        display_role=str(w.get("display_role") or w.get("role") or worker_id),
        mode=mode,
        work_dir=str(w.get("work_dir") or comp.get("workspace_dir")),
        task_title=task_title,
        body=prompt_body,
        constraints_path=str(comp.get("constraints_path") or ""),
        is_followup=True,
    )

    allow_carbon = core.resolve_allow_carbon(profile)
    allow_xhigh = core.resolve_allow_xhigh(profile)
    carbon_cap_reason = str(cli_model_spec.get("carbon_cap_reason") or "").strip() if isinstance(cli_model_spec, dict) else ""
    xhigh_cap_reason = str(cli_model_spec.get("xhigh_cap_reason") or "").strip() if isinstance(cli_model_spec, dict) else ""
    custom_agent_spec = None
    cascade_config = None
    updated_worker_model: Optional[str] = None
    updated_worker_enum: Optional[str] = None
    model_fallback_reason = ""
    src_cfg = core.extract_source_execution_config(conv_id, events) if conv_id else {}
    ceo_id = str(comp.get("ceo_conversation_id") or "")

    if cli_model_spec is not None:
        if cli_model_spec.get("mode") == "inherit":
            ceo_cfg: Dict[str, Any] = {}
            if ceo_id:
                ceo_events, _ = core.load_transcript(core.find_transcript_path(core.get_brain_root(), ceo_id))
                ceo_cfg = core.extract_source_execution_config(ceo_id, ceo_events)
            hit_cap, cap_kind, hit_model = _detect_over_cap_in_source(
                ceo_cfg,
                comp.get("ceo_model"),
                comp.get("ceo_model_enum"),
                allow_carbon=allow_carbon,
                allow_xhigh=allow_xhigh,
            )
            if hit_cap:
                (
                    updated_worker_model,
                    updated_worker_enum,
                    custom_agent_spec,
                    cascade_config,
                    cap_reason_str,
                ) = _cap_over_cap_to_single(profile, ceo_cfg or src_cfg, cap_kind, hit_model, "控制台")
                if cap_kind == "carbon":
                    carbon_cap_reason = cap_reason_str
                else:
                    xhigh_cap_reason = cap_reason_str
            else:
                updated_worker_model = "inherit"
                updated_worker_enum = ""
                if core._has_effective_execution_config(ceo_cfg):
                    custom_agent_spec, cascade_config = core.build_cascade_message_config(ceo_cfg)
                    updated_worker_enum = str(ceo_cfg.get("plan_model") or "").strip()
        else:
            updated_worker_model = str(cli_model_spec["model_id"])
            updated_worker_enum = str(cli_model_spec["enum"])
            custom_agent_spec, cascade_config = core.build_single_model_cascade_config(
                updated_worker_enum,
                base_source_cfg=src_cfg,
            )
    elif core._has_effective_execution_config(src_cfg):
        hit_cap, cap_kind, hit_model = _detect_over_cap_in_source(
            src_cfg,
            allow_carbon=allow_carbon,
            allow_xhigh=allow_xhigh,
        )
        if hit_cap:
            (
                updated_worker_model,
                updated_worker_enum,
                custom_agent_spec,
                cascade_config,
                cap_reason_str,
            ) = _cap_over_cap_to_single(profile, src_cfg, cap_kind, hit_model, "历史员工会话")
            if cap_kind == "carbon":
                carbon_cap_reason = cap_reason_str
            else:
                xhigh_cap_reason = cap_reason_str
        else:
            custom_agent_spec, cascade_config = core.build_cascade_message_config(src_cfg)
    else:
        saved_model = str(w.get("worker_model") or "").strip()
        if saved_model.lower() == "inherit":
            ceo_cfg = {}
            if ceo_id:
                ceo_events, _ = core.load_transcript(core.find_transcript_path(core.get_brain_root(), ceo_id))
                ceo_cfg = core.extract_source_execution_config(ceo_id, ceo_events)
            hit_cap, cap_kind, hit_model = _detect_over_cap_in_source(
                ceo_cfg,
                comp.get("ceo_model"),
                comp.get("ceo_model_enum"),
                allow_carbon=allow_carbon,
                allow_xhigh=allow_xhigh,
            )
            if hit_cap:
                (
                    updated_worker_model,
                    updated_worker_enum,
                    custom_agent_spec,
                    cascade_config,
                    cap_reason_str,
                ) = _cap_over_cap_to_single(profile, ceo_cfg or src_cfg, cap_kind, hit_model, "控制台")
                if cap_kind == "carbon":
                    carbon_cap_reason = cap_reason_str
                else:
                    xhigh_cap_reason = cap_reason_str
            elif core._has_effective_execution_config(ceo_cfg):
                custom_agent_spec, cascade_config = core.build_cascade_message_config(ceo_cfg)
        else:
            try:
                fb_spec = core.resolve_worker_model_spec(raw_model=saved_model or None, profile=profile)
            except ValueError as exc:
                fb_reason = (
                    f"历史员工模型 `{saved_model}` 在当前环境无法解析（{exc}），"
                    "已安全降级为 inherit（跟随当前控制台/宿主默认模型）；"
                    "可在 project-console-profile.json 中配置 default_worker_model。"
                )
                fb_spec = {
                    "mode": "inherit",
                    "enum": "",
                    "model_enum": "",
                    "model_id": "inherit",
                    "label": "inherit (安全降级)",
                    "fallback_reason": fb_reason,
                }
            model_fallback_reason = str(fb_spec.get("fallback_reason") or "").strip()
            if not carbon_cap_reason:
                carbon_cap_reason = str(fb_spec.get("carbon_cap_reason") or "").strip()
            if not xhigh_cap_reason:
                xhigh_cap_reason = str(fb_spec.get("xhigh_cap_reason") or "").strip()
            if fb_spec.get("mode") == "inherit":
                ceo_cfg = {}
                if ceo_id:
                    ceo_events, _ = core.load_transcript(core.find_transcript_path(core.get_brain_root(), ceo_id))
                    ceo_cfg = core.extract_source_execution_config(ceo_id, ceo_events)
                hit_cap, cap_kind, hit_model = _detect_over_cap_in_source(
                    ceo_cfg,
                    comp.get("ceo_model"),
                    comp.get("ceo_model_enum"),
                    allow_carbon=allow_carbon,
                    allow_xhigh=allow_xhigh,
                )
                if hit_cap:
                    (
                        updated_worker_model,
                        updated_worker_enum,
                        custom_agent_spec,
                        cascade_config,
                        cap_reason_str,
                    ) = _cap_over_cap_to_single(profile, ceo_cfg or src_cfg, cap_kind, hit_model, "控制台")
                    if cap_kind == "carbon":
                        carbon_cap_reason = cap_reason_str
                    else:
                        xhigh_cap_reason = cap_reason_str
                else:
                    if model_fallback_reason:
                        updated_worker_model = "inherit"
                        updated_worker_enum = ""
                    if core._has_effective_execution_config(ceo_cfg):
                        custom_agent_spec, cascade_config = core.build_cascade_message_config(ceo_cfg)
                        if model_fallback_reason:
                            updated_worker_enum = str(ceo_cfg.get("plan_model") or "").strip()
            else:
                updated_worker_model = str(fb_spec["model_id"])
                updated_worker_enum = str(fb_spec["enum"])
                custom_agent_spec, cascade_config = core.build_single_model_cascade_config(
                    updated_worker_enum,
                    base_source_cfg=src_cfg,
                )

    try:
        send_res = core.send_message_to_conversation(
            conv_id,
            ticket,
            custom_agent_spec=custom_agent_spec,
            cascade_config=cascade_config,
        )
    except Exception:
        _rollback_disp_lock()
        raise
    if not send_res.get("ok"):
        _rollback_disp_lock()
        _print_output({"ok": False, "error": send_res.get("error", "派单失败"), "detail": send_res.get("detail", "")}, args.json)
        return 1

    now_str = core.now_iso()

    def _commit_dispatch(st: Dict[str, Any]) -> int:
        c_obj = (st.get("companies") or {}).get(cid)
        if not isinstance(c_obj, dict):
            raise core.CompanyNotFoundError(f"项目不存在: {cid}")
        cur_w = (c_obj.get("workers") or {}).get(worker_id)
        if not isinstance(cur_w, dict):
            raise ValueError(f"员工 `{worker_id}` 不存在")
        cur_w["task_title"] = task_title
        cur_w["status"] = "working"
        cur_w["baseline_step"] = max_step
        cur_w["dispatched_at"] = now_str
        cur_w["dispatch_count"] = int(cur_w.get("dispatch_count") or 1) + 1
        cur_w["last_notified_step"] = None
        cur_w["last_notified_state"] = ""
        cur_w.pop("blocked_at_step", None)
        if updated_worker_model is not None:
            cur_w["worker_model"] = updated_worker_model
        if updated_worker_enum is not None:
            cur_w["worker_model_enum"] = updated_worker_enum
        if args.rework:
            cur_w["rework_round"] = int(cur_w.get("rework_round", 0)) + 1
        cur_w.pop("last_report", None)
        cur_w["updated_at"] = now_str
        c_obj["updated_at"] = now_str
        return int(cur_w.get("rework_round", 0)), int(cur_w["dispatch_count"])

    _, (new_rework_round, new_dispatch_count) = core.update_state(state_dir, _commit_dispatch)
    core.sync_console_activity_badge(state_dir, cid)

    out = {
        "ok": True,
        "worker_id": worker_id,
        "conversation_id": conv_id,
        "task_title": task_title,
        "baseline_step": max_step,
        "dispatch_count": new_dispatch_count,
        "rework_round": new_rework_round,
    }
    disp_lines = [f"已向员工 `{worker_id}` 续派任务：{task_title}（基准步数={max_step}）"]
    if model_fallback_reason:
        out["model_fallback_reason"] = model_fallback_reason
        disp_lines.append(f"- 模型提示：{model_fallback_reason}")
    if carbon_cap_reason:
        out["carbon_capped"] = True
        out["carbon_cap_reason"] = carbon_cap_reason
        disp_lines.append(f"- 成本封顶提示：{carbon_cap_reason}")
    if xhigh_cap_reason:
        out["xhigh_capped"] = True
        out["xhigh_cap_reason"] = xhigh_cap_reason
        disp_lines.append(f"- 成本封顶提示：{xhigh_cap_reason}")
    _print_output(out, args.json, disp_lines)
    return 0


def _inspect_single_worker(
    comp: Dict[str, Any],
    worker_id: str,
    w: Dict[str, Any],
    full_reply: bool,
    max_chars: int = 0,
) -> Tuple[Dict[str, Any], List[str]]:
    conv_id = str(w.get("conversation_id") or "")
    rpc_data = core.fetch_conversation_state(conv_id)
    run_state = core.extract_run_state(rpc_data)
    t_path = core.find_transcript_path(core.get_brain_root(), conv_id)
    events, max_step = core.load_transcript(t_path)
    conv_dir = os.path.join(core.get_brain_root(), conv_id)

    wd = core.analyze_watchdog(
        events=events,
        run_state=run_state,
        baseline_step=int(w.get("baseline_step", -1)),
        conv_dir=conv_dir,
        dispatched_at=str(w.get("dispatched_at") or ""),
        conv_id=conv_id,
    )
    health = core.analyze_context_health(events, conv_dir, core.get_app_data_dir())
    if isinstance(max_chars, int) and max_chars > 0:
        reply_limit = max_chars
    elif full_reply:
        reply_limit = 4000
    else:
        reply_limit = 1200

    raw_latest = ""
    for obj in reversed(events):
        if obj.get("type") == "PLANNER_RESPONSE":
            txt = core.extract_reply_text(obj)
            if txt:
                raw_latest = txt
                break
    latest_reply = _tail_reply_text(raw_latest, reply_limit)
    last_report = w.get("last_report")
    report_summary = str(last_report.get("summary") or "").strip() if isinstance(last_report, dict) else ""

    item = {
        "worker_id": worker_id,
        "display_role": w.get("display_role"),
        "mode": w.get("mode"),
        "status": w.get("status"),
        "run_state": run_state,
        "max_step": max_step,
        "transcript_path": t_path or "",
        "watchdog": wd,
        "health": health,
        "latest_reply": latest_reply,
        "last_report": last_report,
    }
    lines = [
        f"=== 检查：`{worker_id}`（{w.get('display_role')}, {w.get('mode')}） ===",
        f"状态={w.get('status')} | 运行态={run_state} | 诊断={wd['diagnosis']} | 步数={max_step}(基准 {w.get('baseline_step', -1)})",
        f"水位={health['context_usage_pct']}% | {health['health_level']}/污染{health['pollution_level']} | 建议轮岗={health['should_rotate']}",
    ]
    if wd.get("startup_error"):
        lines.append(f"启动报错：{wd['startup_error']}")
    if health["est_calls_to_compaction"] is not None:
        lines.append(f"预计剩余：{health['est_calls_to_compaction']} 次（+{health['avg_tokens_per_call_recent']:,} tok/call）")
    if health["recent_stateful_tools"]:
        lines.append(f"活状态：{', '.join(health['recent_stateful_tools'])}")
    if wd["blocking_signals"]:
        lines.append(f"阻塞信号：{', '.join(wd['blocking_signals'])}")
    if wd["touched_files_recent"]:
        lines.append("本轮改动：" + ", ".join(wd["touched_files_recent"][:10]))
    if t_path:
        lines.append(f"日志：{t_path}")
    if report_summary:
        lines.append(f"主动回报摘要：{report_summary}")
    lines.append("--- 最新回复 ---\n" + (latest_reply or "(暂无)"))
    return item, lines


def cmd_check(args: argparse.Namespace) -> int:
    state_dir = core.get_state_dir(args.state_dir or None)
    _, cid, comp = _ensure_company(state_dir, args.company_id)
    if not comp:
        _print_output({"ok": False, "error": "未找到活跃项目"}, args.json)
        return 1

    workers = comp.get("workers") or {}
    worker_id = str(args.worker_id or "").strip()
    check_all = bool(getattr(args, "all", False) or not worker_id)
    max_chars = int(getattr(args, "max_chars", 0) or 0)
    include_idle = bool(getattr(args, "include_idle", False))

    if check_all:
        now_ts = core.now_epoch()
        items: List[Dict[str, Any]] = []
        all_lines: List[str] = []
        folded_idle_labels: List[str] = []
        for wid, w in workers.items():
            if not isinstance(w, dict) or w.get("status") == "archived":
                continue
            item, w_lines = _inspect_single_worker(comp, wid, w, bool(args.full_reply), max_chars=max_chars)
            items.append(item)
            wd_obj = item.get("watchdog") or {}
            health_obj = item.get("health") or {}
            is_accepted_idle = _is_accepted_normal_idle(
                item.get("status"),
                w.get("accepted_at"),
                wd_obj.get("blocking_signals"),
                wd_obj.get("startup_error", ""),
                diagnosis=wd_obj.get("diagnosis", ""),
            )
            if is_accepted_idle and not include_idle:
                pct = health_obj.get("context_usage_pct", 0.0)
                idle_dur = _format_idle_duration(core.compute_worker_idle_hours(w, now_ts=now_ts))
                if idle_dur:
                    folded_idle_labels.append(f"{wid}[idle {idle_dur} {pct}%]")
                else:
                    folded_idle_labels.append(f"{wid}[idle {pct}%]")
                continue
            if all_lines:
                all_lines.append("")
            all_lines.extend(w_lines)
        if folded_idle_labels:
            if all_lines:
                all_lines.append("")
            all_lines.append(
                f"已折叠 {len(folded_idle_labels)} 名已验收空闲员工（{', '.join(folded_idle_labels)}；加 --include-idle 展开详情）"
            )
        if not items:
            all_lines = ["（暂无非归档员工）"]
        out = {
            "ok": True,
            "company_id": cid,
            "count": len(items),
            "workers": items,
        }
        _print_output(out, args.json, all_lines)
        return 0

    w = workers.get(worker_id)
    if not isinstance(w, dict):
        # 查单员工时回退冷档案，确保已归档员工历史可查
        arch_workers = core.load_workers_archive(state_dir, cid)
        w = arch_workers.get(worker_id)
    if not isinstance(w, dict):
        _print_output({"ok": False, "error": f"员工 `{worker_id}` 不存在"}, args.json)
        return 1

    item, lines = _inspect_single_worker(comp, worker_id, w, bool(args.full_reply), max_chars=max_chars)
    out = {"ok": True, "company_id": cid, **item}
    _print_output(out, args.json, lines)
    return 0


def cmd_audit(args: argparse.Namespace) -> int:
    state_dir = core.get_state_dir(args.state_dir or None)
    state, cid, comp = _ensure_company(state_dir, args.company_id)
    if not comp:
        _print_output({"ok": False, "error": "未找到活跃项目"}, args.json)
        return 1

    worker_id = args.worker_id.strip()
    w = (comp.get("workers") or {}).get(worker_id)
    if not isinstance(w, dict):
        _print_output({"ok": False, "error": f"员工 `{worker_id}` 不存在"}, args.json)
        return 1

    conv_id = str(w.get("conversation_id") or "")
    events, _ = core.load_transcript(core.find_transcript_path(core.get_brain_root(), conv_id))
    baseline_step = int(w.get("baseline_step", -1))
    touched_recent = core.extract_touched_files(events, after_step=baseline_step)

    work_dir = str(w.get("work_dir") or comp.get("workspace_dir"))
    mode = str(w.get("mode") or "readonly")
    full_diff = bool(getattr(args, "full_diff", False))
    git_audit = core.run_git_audit(work_dir, touched_files=touched_recent, full_diff=full_diff)

    # 精准判定只读越权：放行安全回报/临时摘要路径，但任何仓库/工作区/state.json/constraints.md/worktrees/插件源码修改仍 100% 拦截
    worker_touched_changes = git_audit.get("worker_touched_changes") or []
    touched_recent_violations: List[str] = []
    if mode == "readonly":
        brain_root_for_audit = core.get_brain_root()
        ws_dir_for_audit = str(comp.get("workspace_dir") or "")
        for p in touched_recent:
            if not core.is_readonly_safe_report_path(
                p,
                state_dir=state_dir,
                company_id=cid,
                brain_root=brain_root_for_audit,
                conv_id=conv_id,
                workspace_dir=ws_dir_for_audit,
                work_dir=work_dir,
            ):
                touched_recent_violations.append(p)
    violation = bool(mode == "readonly" and (len(worker_touched_changes) > 0 or len(touched_recent_violations) > 0))
    readonly_shell_write_warnings = (
        core.detect_readonly_shell_write_warnings(events, after_step=baseline_step)
        if mode == "readonly"
        else []
    )

    lock_released = False
    mark_read_res: Optional[Dict[str, Any]] = None
    marked_read = False
    auto_archived = False
    auto_archive_reason = ""
    auto_archive_warning = ""
    if args.accept or args.release_lock:
        repo_dir = str(w.get("repo_dir") or comp.get("workspace_dir"))
        now_str = core.now_iso()
        worker_snapshot_before_accept = dict(w)

        def _commit_audit(st: Dict[str, Any]) -> bool:
            c_obj = (st.get("companies") or {}).get(cid)
            if not isinstance(c_obj, dict):
                return False
            cur_w = (c_obj.get("workers") or {}).get(worker_id)
            if isinstance(cur_w, dict) and args.accept:
                try:
                    prev_rework = int(cur_w.get("rework_round") or 0)
                except (TypeError, ValueError):
                    prev_rework = 0
                if prev_rework > 0:
                    cur_w["last_accepted_rework_round"] = prev_rework
                    cur_w["last_accepted_rework_at"] = now_str
                cur_w["status"] = "idle"
                cur_w["rework_round"] = 0
                cur_w.pop("blocked_at_step", None)
                cur_w["accepted_at"] = now_str
                cur_w["updated_at"] = now_str
            released = False
            if args.release_lock or (args.accept and mode == "write-shared"):
                ok_rel, rel_msg = core.release_write_lock(c_obj, repo_dir, worker_id)
                released = ok_rel and rel_msg == "released"
            c_obj["updated_at"] = now_str
            return released

        _, lock_released = core.update_state(state_dir, _commit_audit)

        if args.accept and conv_id:
            mark_read_res = _try_mark_conversation_read(
                conv_id,
                w=worker_snapshot_before_accept,
                events=events,
                check_blocking=True,
                allow_already_read_skip=False,
            )
            if mark_read_res.get("ok") and not mark_read_res.get("skipped"):
                marked_read = True
                mark_ts = core.now_iso()
                mark_mod = str(mark_read_res.get("last_modified_time") or "")

                def _record_mark_read(st: Dict[str, Any]) -> None:
                    c_obj = (st.get("companies") or {}).get(cid)
                    if not isinstance(c_obj, dict):
                        return
                    cur_w = (c_obj.get("workers") or {}).get(worker_id)
                    if not isinstance(cur_w, dict):
                        return
                    if str(cur_w.get("conversation_id") or "").strip() != conv_id:
                        return
                    cur_w["last_marked_read_at"] = mark_ts
                    if mark_mod:
                        cur_w["last_marked_read_modified_time"] = mark_mod

                core.update_state(state_dir, _record_mark_read)

        if args.accept:
            core.sync_console_activity_badge(state_dir, cid)
            # 验收通过后回填最新水位，若满足 4 道安全门禁且水位 >= 40.0%，顺手自动归档
            eff_pct: Optional[float] = None
            eff_health_level = ""
            if events:
                try:
                    eff_app_data = core.get_app_data_dir()
                    audit_profile = core.load_profile(eff_app_data)
                    aud_health = core.analyze_context_health(
                        events,
                        os.path.join(core.get_brain_root(), conv_id) if conv_id else "",
                        eff_app_data,
                        profile=audit_profile,
                    )
                    h_pct = aud_health.get("context_usage_pct")
                    h_tok = aud_health.get("current_tokens") or 0
                    if h_pct is not None and (float(h_pct) > 0.0 or int(h_tok) > 0):
                        eff_pct = float(h_pct)
                        eff_health_level = str(aud_health.get("health_level") or "")
                except (OSError, ValueError, KeyError, RuntimeError) as exc:
                    eff_pct = None
                    print(
                        f"[project-console] 警告：验收计算员工 `{worker_id}` 水位失败（{type(exc).__name__}: {exc}）",
                        file=sys.stderr,
                    )
            if eff_pct is not None:
                def _save_audit_health(st: Dict[str, Any]) -> None:
                    c_obj = (st.get("companies") or {}).get(cid)
                    if not isinstance(c_obj, dict):
                        return
                    cur_w = (c_obj.get("workers") or {}).get(worker_id)
                    if not isinstance(cur_w, dict):
                        return
                    if str(cur_w.get("conversation_id") or "").strip() != conv_id:
                        return
                    cur_w["last_context_usage_pct"] = eff_pct
                    if eff_health_level:
                        cur_w["last_health_level"] = eff_health_level

                core.update_state(state_dir, _save_audit_health)

            fresh_state = core.load_state(state_dir)
            fresh_comp = (fresh_state.get("companies") or {}).get(cid)
            fresh_w = (fresh_comp.get("workers") or {}).get(worker_id) if isinstance(fresh_comp, dict) else None
            if isinstance(fresh_comp, dict) and isinstance(fresh_w, dict) and str(fresh_w.get("status") or "") == "idle":
                check_pct = eff_pct
                if check_pct is None and fresh_w.get("last_context_usage_pct") is not None:
                    try:
                        check_pct = float(fresh_w.get("last_context_usage_pct"))
                    except (TypeError, ValueError):
                        check_pct = None
                if check_pct is not None and check_pct >= float(core.DEFAULT_HIGH_WATER_ARCHIVE_PCT):
                    blockers = core.get_worker_archive_blockers(fresh_comp, worker_id, fresh_w)
                    if not blockers:
                        reason = f"high_water({check_pct:.1f}%)"
                        cand = {
                            "worker_id": worker_id,
                            "conversation_id": str(fresh_w.get("conversation_id") or "").strip(),
                            "title": str(fresh_w.get("title") or worker_id),
                            "display_role": str(fresh_w.get("display_role") or fresh_w.get("role") or worker_id),
                            "idle_hours": core.compute_worker_idle_hours(fresh_w),
                            "context_usage_pct": check_pct,
                            "reason": reason,
                        }
                        try:
                            arch_exec = core.execute_auto_archive_candidates(
                                state_dir,
                                cid,
                                [cand],
                                dry_run=False,
                                mark_read=not marked_read,
                            )
                            if int(arch_exec.get("archived_count") or 0) == 1:
                                auto_archived = True
                                auto_archive_reason = reason
                            elif arch_exec.get("errors"):
                                auto_archive_warning = str(arch_exec["errors"][0].get("error") or "rpc_failed")
                        except Exception as exc:
                            auto_archive_warning = f"{type(exc).__name__}: {exc}"

    out = {
        "ok": True,
        "worker_id": worker_id,
        "mode": mode,
        "work_dir": work_dir,
        "touched_files_recent": touched_recent,
        "readonly_violation": violation,
        "readonly_violation_files": touched_recent_violations,
        "readonly_shell_write_warnings": readonly_shell_write_warnings,
        "accepted": bool(args.accept),
        "lock_released": lock_released,
        "marked_read": marked_read,
        "auto_archived": auto_archived,
        "git_audit": git_audit,
    }
    if auto_archive_reason:
        out["auto_archive_reason"] = auto_archive_reason
    if auto_archive_warning:
        out["auto_archive_warning"] = auto_archive_warning
    if mark_read_res is not None:
        out["mark_read_result"] = mark_read_res
    lines = [
        f"=== 验收审计：`{worker_id}`（模式={mode}） ===",
        f"目录：{work_dir} | 分支：{git_audit.get('branch') or 'N/A'} | 员工本轮触碰改动：{len(worker_touched_changes)} 个 | 工作区其他已有改动：{len(git_audit.get('other_workspace_changes') or [])} 个 | 未跟踪新文件：{len(git_audit.get('untracked_files') or [])} 个",
    ]
    if violation:
        lines.append("[高危告警] 该员工为只读模式 (readonly)，但检测到本人存在文件写入/修改行为，请立即核查！")
        if touched_recent_violations:
            total_viol = len(touched_recent_violations)
            preview_viol = ", ".join(touched_recent_violations[:5])
            count_note = f"（共 {total_viol} 条，仅展示前 5 条）" if total_viol > 5 else f"（共 {total_viol} 条）"
            lines.append(f"  越权触碰路径：{preview_viol} {count_note}")
    if readonly_shell_write_warnings:
        lines.append(f"[只读 Shell 写命令提醒] 检测到 {len(readonly_shell_write_warnings)} 条疑似修改/写操作命令，请复核：")
        for warn in readonly_shell_write_warnings[:5]:
            lines.append(f"  - step={warn['step_index']} ({','.join(warn['reasons'])}): {warn['command_preview']}")
    if worker_touched_changes:
        lines.append("本员工触碰且变更的文件：" + ", ".join(x["path"] for x in worker_touched_changes[:12]))
    other_changes = git_audit.get("other_workspace_changes") or []
    if other_changes:
        if full_diff or len(other_changes) <= 5:
            lines.append(
                f"工作区其他已有改动（未归因给本员工，共 {len(other_changes)} 个）："
                + ", ".join(x["path"] for x in other_changes)
            )
        else:
            head_paths = ", ".join(x["path"] for x in other_changes[:5])
            lines.append(
                f"工作区其他已有改动（未归因给本员工）：{head_paths} ... 共 {len(other_changes)} 个，加 --full-diff 查看全部"
            )
    if git_audit.get("diff_stat"):
        lines.append("\n" + git_audit["diff_stat"])
    if args.accept:
        accept_suffix = "，并已释放主仓写锁" if lock_released else ""
        if marked_read:
            accept_suffix += "，已自动标为已读"
        elif mark_read_res and mark_read_res.get("skipped"):
            accept_suffix += "（未自动标为已读，保留蓝点供核查）"
        if auto_archived:
            lines.append(f"\n已验收通过{accept_suffix}；水位已达 40%+（{auto_archive_reason}）无复用价值，已自动归档。")
        elif auto_archive_warning:
            lines.append(f"\n已验收通过，员工 `{worker_id}` 转为 idle{accept_suffix}（高水位自动归档异常已降级保留 idle：{auto_archive_warning}）。")
        else:
            lines.append(f"\n已验收通过，员工 `{worker_id}` 转为 idle{accept_suffix}。")
    _print_output(out, args.json, lines)
    return 0


def cmd_rotate_worker(args: argparse.Namespace) -> int:
    state_dir = core.get_state_dir(args.state_dir or None)
    state, cid, comp = _ensure_company(state_dir, args.company_id)
    if not comp:
        _print_output({"ok": False, "error": "未找到活跃项目"}, args.json)
        return 1

    worker_id = args.worker_id.strip()
    w = (comp.get("workers") or {}).get(worker_id)
    if not isinstance(w, dict) or w.get("status") == "archived":
        _print_output({"ok": False, "error": f"员工 `{worker_id}` 不存在或已归档"}, args.json)
        return 1

    handoff_text = _read_text_arg(args.handoff, args.handoff_file, "轮岗交接单")
    if not handoff_text.strip():
        _print_output({"ok": False, "error": "必须提供 --handoff 或 --handoff-file"}, args.json)
        return 1

    old_conv_id = str(w.get("conversation_id") or "")
    old_gen = int(w.get("generation", 1))
    new_gen = old_gen + 1
    display_role = str(w.get("display_role") or w.get("role") or worker_id)
    mode = str(w.get("mode") or "readonly")
    work_dir = str(w.get("work_dir") or comp.get("workspace_dir"))
    task_title = (args.task_title or w.get("task_title") or f"{display_role} 接力任务").strip()
    new_title = f"[员工·{display_role} #{new_gen}] {task_title}"

    ceo_id = str(comp.get("ceo_conversation_id") or "")
    profile = core.load_profile(core.get_app_data_dir())
    cli_model = getattr(args, "model", None)
    cli_model_spec: Optional[Dict[str, Any]] = None
    if cli_model is not None and str(cli_model).strip():
        try:
            cli_model_spec = core.resolve_worker_model_spec(raw_model=str(cli_model).strip(), profile=profile)
        except ValueError as exc:
            _print_output({"ok": False, "error": str(exc)}, args.json)
            return 1

    allow_carbon = core.resolve_allow_carbon(profile)
    allow_xhigh = core.resolve_allow_xhigh(profile)
    carbon_cap_reason = str(cli_model_spec.get("carbon_cap_reason") or "").strip() if isinstance(cli_model_spec, dict) else ""
    xhigh_cap_reason = str(cli_model_spec.get("xhigh_cap_reason") or "").strip() if isinstance(cli_model_spec, dict) else ""
    custom_agent_spec = None
    cascade_config = None
    plan_execute = False
    fallback_model = core.DEFAULT_WORKER_MODEL
    worker_model_id = str(w.get("worker_model") or "").strip()
    worker_model_enum = str(w.get("worker_model_enum") or "").strip()
    model_fallback_reason = ""
    stateful_tools: List[str] = []

    old_src_cfg: Dict[str, Any] = {}
    if old_conv_id:
        old_events, _ = core.load_transcript(core.find_transcript_path(core.get_brain_root(), old_conv_id))
        old_src_cfg = core.extract_source_execution_config(old_conv_id, old_events)
        old_health = core.analyze_context_health(old_events, os.path.join(core.get_brain_root(), old_conv_id), core.get_app_data_dir())
        stateful_tools = list(old_health.get("recent_stateful_tools") or [])

    if cli_model_spec is not None:
        if cli_model_spec.get("mode") == "inherit":
            ceo_cfg: Dict[str, Any] = {}
            if ceo_id:
                ceo_events, _ = core.load_transcript(core.find_transcript_path(core.get_brain_root(), ceo_id))
                ceo_cfg = core.extract_source_execution_config(ceo_id, ceo_events)
            hit_cap, cap_kind, hit_model = _detect_over_cap_in_source(
                ceo_cfg,
                comp.get("ceo_model"),
                comp.get("ceo_model_enum"),
                allow_carbon=allow_carbon,
                allow_xhigh=allow_xhigh,
            )
            if hit_cap:
                (
                    worker_model_id,
                    worker_model_enum,
                    custom_agent_spec,
                    cascade_config,
                    cap_reason_str,
                ) = _cap_over_cap_to_single(profile, ceo_cfg or old_src_cfg, cap_kind, hit_model, "控制台")
                if cap_kind == "carbon":
                    carbon_cap_reason = cap_reason_str
                else:
                    xhigh_cap_reason = cap_reason_str
                fallback_model = worker_model_id
                plan_execute = False
            else:
                worker_model_id = "inherit"
                worker_model_enum = ""
                fallback_model = "pro"
                if ceo_id:
                    plan_execute = bool(ceo_cfg.get("plan_execute"))
                    fallback_model = str(ceo_cfg.get("fallback_model_name") or "").strip() or "pro"
                    custom_agent_spec, cascade_config = core.build_cascade_message_config(ceo_cfg)
                    worker_model_enum = str(ceo_cfg.get("plan_model") or "").strip()
        else:
            worker_model_id = str(cli_model_spec["model_id"])
            worker_model_enum = str(cli_model_spec["enum"])
            fallback_model = worker_model_id
            plan_execute = False
            custom_agent_spec, cascade_config = core.build_single_model_cascade_config(
                worker_model_enum,
                base_source_cfg=old_src_cfg,
            )
    elif core._has_effective_execution_config(old_src_cfg):
        hit_cap, cap_kind, hit_model = _detect_over_cap_in_source(
            old_src_cfg,
            allow_carbon=allow_carbon,
            allow_xhigh=allow_xhigh,
        )
        if hit_cap:
            (
                worker_model_id,
                worker_model_enum,
                custom_agent_spec,
                cascade_config,
                cap_reason_str,
            ) = _cap_over_cap_to_single(profile, old_src_cfg, cap_kind, hit_model, "上一任员工会话")
            if cap_kind == "carbon":
                carbon_cap_reason = cap_reason_str
            else:
                xhigh_cap_reason = cap_reason_str
            fallback_model = worker_model_id
            plan_execute = False
        else:
            plan_execute = bool(old_src_cfg.get("plan_execute"))
            fallback_model = str(old_src_cfg.get("fallback_model_name") or "").strip() or worker_model_id or core.DEFAULT_WORKER_MODEL
            custom_agent_spec, cascade_config = core.build_cascade_message_config(old_src_cfg)
            if not worker_model_enum:
                worker_model_enum = str(old_src_cfg.get("plan_model") or "").strip()
    elif worker_model_id.lower() == "inherit":
        ceo_cfg = {}
        if ceo_id:
            ceo_events, _ = core.load_transcript(core.find_transcript_path(core.get_brain_root(), ceo_id))
            ceo_cfg = core.extract_source_execution_config(ceo_id, ceo_events)
        hit_cap, cap_kind, hit_model = _detect_over_cap_in_source(
            ceo_cfg,
            comp.get("ceo_model"),
            comp.get("ceo_model_enum"),
            allow_carbon=allow_carbon,
            allow_xhigh=allow_xhigh,
        )
        if hit_cap:
            (
                worker_model_id,
                worker_model_enum,
                custom_agent_spec,
                cascade_config,
                cap_reason_str,
            ) = _cap_over_cap_to_single(profile, ceo_cfg or old_src_cfg, cap_kind, hit_model, "控制台")
            if cap_kind == "carbon":
                carbon_cap_reason = cap_reason_str
            else:
                xhigh_cap_reason = cap_reason_str
            fallback_model = worker_model_id
            plan_execute = False
        else:
            fallback_model = "pro"
            if ceo_id:
                plan_execute = bool(ceo_cfg.get("plan_execute"))
                fallback_model = str(ceo_cfg.get("fallback_model_name") or "").strip() or "pro"
                custom_agent_spec, cascade_config = core.build_cascade_message_config(ceo_cfg)
                worker_model_enum = str(ceo_cfg.get("plan_model") or "").strip()
    else:
        try:
            fb_spec = core.resolve_worker_model_spec(raw_model=worker_model_id or None, profile=profile)
        except ValueError as exc:
            fb_reason = (
                f"原员工模型 `{worker_model_id}` 在当前环境无法解析（{exc}），"
                "已安全降级为 inherit（跟随当前控制台/宿主默认模型）；"
                "可在 project-console-profile.json 中配置 default_worker_model。"
            )
            fb_spec = {
                "mode": "inherit",
                "enum": "",
                "model_enum": "",
                "model_id": "inherit",
                "label": "inherit (安全降级)",
                "fallback_reason": fb_reason,
            }
        model_fallback_reason = str(fb_spec.get("fallback_reason") or "").strip()
        if not carbon_cap_reason:
            carbon_cap_reason = str(fb_spec.get("carbon_cap_reason") or "").strip()
        if not xhigh_cap_reason:
            xhigh_cap_reason = str(fb_spec.get("xhigh_cap_reason") or "").strip()
        if fb_spec.get("mode") == "inherit":
            ceo_cfg = {}
            if ceo_id:
                ceo_events, _ = core.load_transcript(core.find_transcript_path(core.get_brain_root(), ceo_id))
                ceo_cfg = core.extract_source_execution_config(ceo_id, ceo_events)
            hit_cap, cap_kind, hit_model = _detect_over_cap_in_source(
                ceo_cfg,
                comp.get("ceo_model"),
                comp.get("ceo_model_enum"),
                allow_carbon=allow_carbon,
                allow_xhigh=allow_xhigh,
            )
            if hit_cap:
                (
                    worker_model_id,
                    worker_model_enum,
                    custom_agent_spec,
                    cascade_config,
                    cap_reason_str,
                ) = _cap_over_cap_to_single(profile, ceo_cfg or old_src_cfg, cap_kind, hit_model, "控制台")
                if cap_kind == "carbon":
                    carbon_cap_reason = cap_reason_str
                else:
                    xhigh_cap_reason = cap_reason_str
                fallback_model = worker_model_id
                plan_execute = False
            else:
                worker_model_id = "inherit"
                worker_model_enum = ""
                fallback_model = "pro"
                if ceo_id:
                    plan_execute = bool(ceo_cfg.get("plan_execute"))
                    fallback_model = str(ceo_cfg.get("fallback_model_name") or "").strip() or "pro"
                    custom_agent_spec, cascade_config = core.build_cascade_message_config(ceo_cfg)
                    worker_model_enum = str(ceo_cfg.get("plan_model") or "").strip()
        else:
            worker_model_id = str(fb_spec["model_id"])
            worker_model_enum = str(fb_spec["enum"])
            fallback_model = worker_model_id
            plan_execute = False
            custom_agent_spec, cascade_config = core.build_single_model_cascade_config(
                worker_model_enum,
                base_source_cfg=old_src_cfg,
            )

    stateful_note = ""
    if stateful_tools:
        stateful_note = f"\n\n> 外部活状态提示：上一任员工使用过 {', '.join(stateful_tools)}，请先确认会话/进程状态后再操作，勿重复开启或误杀。"

    ticket = _build_worker_ticket(
        company_id=cid,
        company_name=str(comp.get("name") or cid),
        worker_id=worker_id,
        display_role=display_role,
        mode=mode,
        work_dir=work_dir,
        task_title=task_title,
        body=f"你接班自上一任 `{worker_id}`（#{old_gen}）。以下是交接单：\n\n{handoff_text.strip()}{stateful_note}",
        constraints_path=str(comp.get("constraints_path") or ""),
        is_followup=False,
    )

    ws_uris = [core.path_to_file_uri(work_dir)] if mode == "worktree" else (comp.get("workspace_uris") or [core.path_to_file_uri(work_dir)])
    create_res = core.create_conversation_and_send(
        workspace_uris=ws_uris,
        project_id=str(comp.get("project_id") or ""),
        environment_id=str(comp.get("environment_id") or ""),
        title=new_title,
        tags=["project-console", "worker", f"project:{cid}", f"role:{w.get('role')}"],
        prompt_text=ticket,
        plan_execute=plan_execute,
        custom_agent_spec=custom_agent_spec,
        cascade_config=cascade_config,
        pinned=False,
        fallback_model=fallback_model,
    )
    if not create_res.get("ok"):
        orphan_id = str(create_res.get("new_conversation_id") or "").strip()
        if orphan_id:
            try:
                core.update_conversation_annotations(
                    orphan_id,
                    title=f"[派单失败] {new_title}",
                    archived=True,
                )
            except Exception:
                pass
        _print_output({"ok": False, "error": create_res.get("error", "轮岗创建新员工失败")}, args.json)
        return 1

    new_conv_id = create_res["new_conversation_id"]
    now_str = core.now_iso()

    def _commit_rotate(st: Dict[str, Any]) -> Tuple[bool, str]:
        c_obj = (st.get("companies") or {}).get(cid)
        if not isinstance(c_obj, dict):
            return False, f"项目不存在: {cid}"
        cur_w = (c_obj.get("workers") or {}).get(worker_id)
        if not isinstance(cur_w, dict):
            return False, f"员工 `{worker_id}` 不存在"
        if str(cur_w.get("conversation_id") or "").strip() != old_conv_id:
            return False, f"员工 `{worker_id}` 对话已并发变更（预期 `{old_conv_id}`，实际 `{cur_w.get('conversation_id')}`）"
        if str(cur_w.get("status") or "").strip() == "archived":
            return False, f"员工 `{worker_id}` 已被并发归档，已取消轮岗落盘"
        cur_w.setdefault("history", []).append({
            "generation": old_gen,
            "conversation_id": old_conv_id,
            "rotated_at": now_str,
        })
        cur_w["conversation_id"] = new_conv_id
        cur_w["generation"] = new_gen
        cur_w["title"] = new_title
        cur_w["task_title"] = task_title
        if worker_model_id:
            cur_w["worker_model"] = worker_model_id
        if worker_model_enum:
            cur_w["worker_model_enum"] = worker_model_enum
        cur_w["status"] = "working"
        cur_w["baseline_step"] = -1
        cur_w["dispatched_at"] = now_str
        cur_w["dispatch_count"] = 1
        cur_w["rework_round"] = 0
        cur_w["last_notified_step"] = None
        cur_w["last_notified_state"] = ""
        cur_w.pop("blocked_at_step", None)
        cur_w["watermark_warned_conv_id"] = ""
        cur_w.pop("last_report", None)
        # 彻底清空上一任旧对话状态字段，防验收回退读到旧高水位或旧 accepted_at 被误自动归档
        cur_w["last_context_usage_pct"] = None
        cur_w["last_health_level"] = None
        cur_w["last_seen_step"] = -1
        cur_w["last_diagnosis"] = None
        cur_w["accepted_at"] = None
        cur_w["last_marked_read_modified_time"] = None
        cur_w["last_marked_read_at"] = None
        cur_w.pop("last_run_state", None)
        cur_w.pop("last_startup_error", None)
        cur_w.pop("last_stateful_tools", None)
        cur_w.pop("last_accepted_rework_round", None)
        cur_w.pop("last_accepted_rework_at", None)
        cur_w["updated_at"] = now_str
        c_obj["updated_at"] = now_str
        return True, "ok"

    # 先落盘新员工（锁内复核 old_conv_id 防并发冲突），落盘成功后再归档旧对话
    try:
        _, (rotate_committed, rotate_err) = core.update_state(state_dir, _commit_rotate)
    except Exception:
        if new_conv_id and new_conv_id != old_conv_id:
            try:
                core.update_conversation_annotations(
                    new_conv_id,
                    title=f"[轮岗失败] {new_title}",
                    archived=True,
                )
            except Exception:
                pass
        raise
    if not rotate_committed:
        if new_conv_id and new_conv_id != old_conv_id:
            try:
                core.update_conversation_annotations(
                    new_conv_id,
                    title=f"[轮岗冲突] {new_title}",
                    archived=True,
                )
            except Exception:
                pass
        _print_output(
            {"ok": False, "worker_id": worker_id, "conflict": True, "error": rotate_err},
            args.json,
            [f"轮岗已中止：{rotate_err}"],
        )
        return 1

    archived_old = False
    old_marked_read = False
    archive_old_warning = ""
    if args.archive_old and old_conv_id and old_conv_id != new_conv_id:
        try:
            arch_res = core.update_conversation_annotations(
                old_conv_id,
                title=f"[已轮岗] {w.get('title') or worker_id}",
                archived=True,
                tags=["project-console", "worker-retired", f"project:{cid}"],
            )
            if isinstance(arch_res, dict) and "error" not in arch_res:
                archived_old = True
            else:
                err_txt = str(arch_res.get("error") or "rpc_failed") if isinstance(arch_res, dict) else "unexpected_response"
                archive_old_warning = f"旧对话 `{old_conv_id}` 归档失败（新员工已成功落盘，不受影响）: {err_txt}"
        except Exception as exc:
            archive_old_warning = f"旧对话 `{old_conv_id}` 归档失败（新员工已成功落盘，不受影响）: {type(exc).__name__}: {exc}"
        if archive_old_warning:
            print(f"[project-console] 警告：{archive_old_warning}", file=sys.stderr)
        if archived_old:
            try:
                mr = _try_mark_conversation_read(old_conv_id, w=w, check_blocking=True, allow_already_read_skip=False)
                old_marked_read = bool(mr.get("ok") and not mr.get("skipped"))
            except Exception:
                old_marked_read = False

    core.sync_console_activity_badge(state_dir, cid)

    out: Dict[str, Any] = {
        "ok": True,
        "worker_id": worker_id,
        "old_conversation_id": old_conv_id,
        "new_conversation_id": new_conv_id,
        "generation": new_gen,
        "archived_old": archived_old,
        "old_marked_read": old_marked_read,
        "title": new_title,
        "work_dir": work_dir,
    }
    if archive_old_warning:
        out["archive_old_warning"] = archive_old_warning
    if stateful_tools:
        out["stateful_tools_warning"] = f"上一任员工涉及外部活状态: {', '.join(stateful_tools)}，已在交接单中提醒衔接。"
    if model_fallback_reason:
        out["model_fallback_reason"] = model_fallback_reason
    if carbon_cap_reason:
        out["carbon_capped"] = True
        out["carbon_cap_reason"] = carbon_cap_reason
    if xhigh_cap_reason:
        out["xhigh_capped"] = True
        out["xhigh_cap_reason"] = xhigh_cap_reason

    lines = [
        f"员工 `{worker_id}` 已透明轮岗至 #{new_gen}（保留原角色、权限模式与写锁/分支）",
        f"- 新对话：{new_title} (`{new_conv_id}`)",
        f"- 老对话归档：{'成功' if archived_old else ('失败（已警告，新员工不受影响）' if archive_old_warning else '跳过')}",
    ]
    if archive_old_warning:
        lines.append(f"- 警告：{archive_old_warning}")
    if stateful_tools:
        lines.append(f"- 活状态提示：已提醒接班员工衔接 {', '.join(stateful_tools)}")
    if model_fallback_reason:
        lines.append(f"- 模型提示：{model_fallback_reason}")
    if carbon_cap_reason:
        lines.append(f"- 成本封顶提示：{carbon_cap_reason}")
    if xhigh_cap_reason:
        lines.append(f"- 成本封顶提示：{xhigh_cap_reason}")
    _print_output(out, args.json, lines)
    return 0


def cmd_handoff_ceo(args: argparse.Namespace) -> int:
    state_dir = core.get_state_dir(args.state_dir or None)
    state, cid, comp = _ensure_company(state_dir, args.company_id)
    if not comp:
        _print_output({"ok": False, "error": "未找到活跃项目"}, args.json)
        return 1

    summary_text = _read_text_arg(args.summary, args.summary_file, "交班摘要")
    if not summary_text.strip():
        _print_output({"ok": False, "error": "必须提供 --summary 或 --summary-file"}, args.json)
        return 1

    old_ceo_id = str(comp.get("ceo_conversation_id") or "")
    old_gen = int(comp.get("ceo_generation", 1))
    comp_name = str(comp.get("name") or cid)
    new_gen = old_gen + 1
    allow_custom_title = bool(getattr(args, "allow_custom_title", False))
    new_title, ignored_custom_title = _resolve_console_handoff_title(
        comp_name, new_gen, getattr(args, "title", ""), allow_custom_title
    )
    archive_old = bool(getattr(args, "archive_old", True))

    warnings: List[str] = []
    ignore_title_notice = ""
    if ignored_custom_title:
        ignore_title_notice = (
            f"已忽略未加 --allow-custom-title 的非标标题“{ignored_custom_title}”，"
            f"强制使用标准标题“{new_title}”。"
        )
        warnings.append(ignore_title_notice)
        print(f"[project-console] {ignore_title_notice}", file=sys.stderr)
    if new_title == _format_console_title(comp_name, new_gen) and ("[续]" in comp_name):
        warnings.append("项目名中包含旧 [续] 标记，建议清理项目名并保留默认统一标题格式“[项目控制台] 项目名 #N”。")

    active_lines: List[str] = []
    for wid, w in (comp.get("workers") or {}).items():
        if isinstance(w, dict) and w.get("status") != "archived":
            sf = f"，活状态={','.join(w['last_stateful_tools'])}" if w.get("last_stateful_tools") else ""
            active_lines.append(
                f"- `{wid}`（{w.get('display_role') or w.get('role')}，模式={w.get('mode')}，状态={w.get('status')}，"
                f"对话=`{w.get('conversation_id')}`，任务={w.get('task_title') or '无'}{sf}）"
            )
    roster_md = "\n".join(active_lines) if active_lines else "- 暂无活跃员工"

    ctl_script = os.path.join(SCRIPT_DIR, "console_ctl.py").replace("\\", "/")
    prompt = "\n".join([
        f"【项目控制台交班】项目：{comp_name}（`{cid}`）| 第 {new_gen} 班",
        f"你接班自上一任项目控制台（`{old_ceo_id}`，第 {old_gen} 班）。",
        f"- 主项目目录：`{comp.get('workspace_dir')}`",
        f"- 项目账本：`{core.get_state_path(state_dir)}`",
        f"- 全局红线账本：`{comp.get('constraints_path')}`",
        "",
        "## 交班摘要",
        summary_text.strip(),
        "",
        "## 当前员工花名册",
        roster_md,
        "",
        "## 接班动作",
        f"请先运行 `python -B \"{ctl_script}\" board --company-id \"{cid}\"` 确认最新团队状态与守护进程心跳，"
        "然后用通俗简短的语言向老板报到，说明已无损接管所有员工与红线约束，等待老板下一条指令。",
    ])

    old_events: List[Dict[str, Any]] = []
    if old_ceo_id:
        old_events, _ = core.load_transcript(core.find_transcript_path(core.get_brain_root(), old_ceo_id))

    profile = core.load_profile(core.get_app_data_dir())
    allow_carbon = core.resolve_allow_carbon(profile)
    allow_xhigh = core.resolve_allow_xhigh(profile)
    cli_model = getattr(args, "model", None)
    apply_advice = bool(getattr(args, "apply_advice", False))
    raw_model_req = str(cli_model or "").strip()
    use_recommended = apply_advice or raw_model_req.lower() == "recommended"
    advice_used: Optional[Dict[str, Any]] = None
    cli_model_spec: Optional[Dict[str, Any]] = None

    if use_recommended:
        comp_copy = dict(comp)
        comp_copy.setdefault("company_id", cid)
        advice_used = core.recommend_console_model(
            comp_copy,
            events=old_events if old_ceo_id else None,
            brain_root=core.get_brain_root(),
            app_data_dir=core.get_app_data_dir(),
            profile=profile,
        )
        rec_model = str(advice_used.get("recommended_model") or "").strip()
        if rec_model:
            cli_model_spec = core.resolve_worker_model_spec(raw_model=rec_model, profile=profile)
    elif raw_model_req:
        try:
            cli_model_spec = core.resolve_worker_model_spec(raw_model=raw_model_req, profile=profile)
        except ValueError as exc:
            _print_output({"ok": False, "error": str(exc)}, args.json)
            return 1

    carbon_cap_reason = str(cli_model_spec.get("carbon_cap_reason") or "").strip() if isinstance(cli_model_spec, dict) else ""
    xhigh_cap_reason = str(cli_model_spec.get("xhigh_cap_reason") or "").strip() if isinstance(cli_model_spec, dict) else ""
    if carbon_cap_reason:
        warnings.append(carbon_cap_reason)
    if xhigh_cap_reason:
        warnings.append(xhigh_cap_reason)

    if args.dry_run:
        planned_old_actions = (
            ["unpin", "rename", "mark_read"] + (["archive"] if archive_old else [])
            if old_ceo_id
            else []
        )
        dry_out: Dict[str, Any] = {
            "ok": True,
            "dry_run": True,
            "new_title": new_title,
            "archive_old_planned": bool(archive_old and old_ceo_id),
            "planned_old_actions": planned_old_actions,
            "prompt_preview": prompt,
            "warnings": warnings,
        }
        if ignored_custom_title:
            dry_out["ignored_custom_title"] = ignored_custom_title
        if advice_used is not None:
            dry_out["advice_verdict"] = advice_used.get("verdict")
            dry_out["recommended_model"] = advice_used.get("recommended_model") or ""
        if cli_model_spec is not None:
            dry_out["selected_model"] = cli_model_spec
        if carbon_cap_reason:
            dry_out["carbon_capped"] = True
            dry_out["carbon_cap_reason"] = carbon_cap_reason
        if xhigh_cap_reason:
            dry_out["xhigh_capped"] = True
            dry_out["xhigh_cap_reason"] = xhigh_cap_reason
        _print_output(dry_out, args.json)
        return 0

    custom_agent_spec = None
    cascade_config = None
    plan_execute = False
    fallback_model = "pro"
    src_cfg: Dict[str, Any] = {}
    if old_ceo_id:
        src_cfg = core.extract_source_execution_config(old_ceo_id, old_events)

    new_model_id = "inherit"
    new_model_enum = str(src_cfg.get("plan_model") or "").strip()
    new_model_label = "沿用原控制台模型"
    old_model_raw = str(
        comp.get("ceo_model")
        or comp.get("ceo_model_enum")
        or src_cfg.get("plan_model")
        or core.get_latest_planner_model(old_events)
        or ""
    ).strip()
    old_model_enum = str(
        comp.get("ceo_model_enum")
        or src_cfg.get("plan_model")
        or core.get_latest_planner_model(old_events)
        or ""
    ).strip()

    if cli_model_spec is not None and cli_model_spec.get("mode") == "single":
        new_model_id = str(cli_model_spec["model_id"])
        new_model_enum = str(cli_model_spec["enum"])
        new_model_label = str(cli_model_spec.get("label") or new_model_id)
        plan_execute = False
        fallback_model = new_model_id
        custom_agent_spec, cascade_config = core.build_single_model_cascade_config(
            new_model_enum,
            base_source_cfg=src_cfg,
        )
    else:
        hit_cap, cap_kind, hit_model = _detect_over_cap_in_source(
            src_cfg,
            old_model_raw,
            old_model_enum,
            allow_carbon=allow_carbon,
            allow_xhigh=allow_xhigh,
        )
        if hit_cap:
            (
                new_model_id,
                new_model_enum,
                custom_agent_spec,
                cascade_config,
                cap_reason_str,
            ) = _cap_over_cap_to_single(profile, src_cfg, cap_kind, hit_model, "原控制台")
            plan_execute = False
            fallback_model = new_model_id
            if cap_kind == "carbon":
                carbon_cap_reason = cap_reason_str
                new_model_label = core.CARBON_CAP_MODEL_LABEL
                cli_model_spec = {
                    "mode": "single",
                    "enum": new_model_enum,
                    "model_id": new_model_id,
                    "label": new_model_label,
                    "carbon_capped": True,
                    "carbon_cap_reason": carbon_cap_reason,
                }
            else:
                xhigh_cap_reason = cap_reason_str
                new_model_label = new_model_id
                cli_model_spec = {
                    "mode": "single",
                    "enum": new_model_enum,
                    "model_id": new_model_id,
                    "label": new_model_label,
                    "xhigh_capped": True,
                    "xhigh_cap_reason": xhigh_cap_reason,
                }
            warnings.append(cap_reason_str)
        else:
            plan_execute = bool(src_cfg.get("plan_execute"))
            fallback_model = str(src_cfg.get("fallback_model_name") or "").strip() or "pro"
            custom_agent_spec, cascade_config = core.build_cascade_message_config(src_cfg)
            if new_model_enum:
                _, fam_lbl = core.classify_model_family(new_model_enum)
                if fam_lbl and fam_lbl != "当前模型":
                    new_model_label = f"沿用原控制台模型（{fam_lbl}）"

    model_switched = False
    if cli_model_spec is not None and cli_model_spec.get("mode") == "single":
        if not old_model_raw and not old_model_enum:
            model_switched = True
        else:
            old_fam, _ = core.classify_model_family(old_model_raw or old_model_enum)
            new_fam, _ = core.classify_model_family(new_model_id or new_model_enum)
            same_enum = bool(
                old_model_enum
                and new_model_enum
                and core._normalize_model_key(old_model_enum) == core._normalize_model_key(new_model_enum)
            )
            same_id = bool(
                old_model_raw
                and new_model_id
                and core._normalize_model_key(old_model_raw) == core._normalize_model_key(new_model_id)
            )
            if not (same_enum or same_id or (old_fam != "unknown" and old_fam == new_fam and same_enum)):
                model_switched = True

    create_res = core.create_conversation_and_send(
        workspace_uris=comp.get("workspace_uris") or [core.path_to_file_uri(str(comp.get("workspace_dir")))],
        project_id=str(comp.get("project_id") or ""),
        environment_id=str(comp.get("environment_id") or ""),
        title=new_title,
        tags=["project-console", "console", f"project:{cid}"],
        prompt_text=prompt,
        plan_execute=plan_execute,
        custom_agent_spec=custom_agent_spec,
        cascade_config=cascade_config,
        pinned=True,
        fallback_model=fallback_model,
    )
    if not create_res.get("ok"):
        _print_output({"ok": False, "error": create_res.get("error", "创建新项目控制台失败")}, args.json)
        return 1

    new_ceo_id = create_res["new_conversation_id"]
    old_updated = False
    old_archived = False
    old_archive_warning = ""
    old_marked_read = False
    old_mark_read_result: Optional[Dict[str, Any]] = None
    can_manage_old = bool(old_ceo_id and old_ceo_id != new_ceo_id)
    if old_ceo_id and old_ceo_id == new_ceo_id:
        warnings.append("检测到新旧控制台会话 ID 相同，已跳过旧窗取消置顶、归档与消蓝点以防误操作。")
    elif can_manage_old:
        old_title = _format_handed_off_title(comp_name, old_gen)
        old_tags = ["project-console", "console-retired", f"project:{cid}"]
        # 1) 先对旧控制台执行非归档更新（取消置顶 + 改名），严禁在账本落盘前携带 archived=True
        try:
            old_res = core.update_conversation_annotations(
                old_ceo_id,
                title=old_title,
                pinned=False,
                tags=old_tags,
            )
            if isinstance(old_res, dict) and "error" not in old_res:
                old_updated = True
            else:
                err_msg = str(old_res.get("error") or "rpc_failed") if isinstance(old_res, dict) else "unexpected_response"
                warnings.append(f"旧控制台取消置顶与改名失败（不阻断交班）: {err_msg}")
        except Exception as exc:
            warnings.append(f"旧控制台取消置顶与改名失败（不阻断交班）: {type(exc).__name__}: {exc}")
        # 2) 在账本落盘与归档前先消除旧 [已交班] 控制台窗口未读小蓝点（失败温和忽略不阻断交班）
        old_last_mod = ""
        try:
            traj_res = core.fetch_all_trajectory_summaries()
            if isinstance(traj_res, dict) and traj_res.get("ok"):
                cand_sum = (traj_res.get("summaries") or {}).get(old_ceo_id)
                if isinstance(cand_sum, dict):
                    old_last_mod = str(cand_sum.get("lastModifiedTime") or "").strip()
        except Exception:
            old_last_mod = ""
        try:
            old_mark_read_result = core.mark_conversation_read(
                old_ceo_id,
                last_modified_time=old_last_mod,
            )
            old_marked_read = bool(isinstance(old_mark_read_result, dict) and old_mark_read_result.get("ok"))
        except Exception as exc:
            old_mark_read_result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    # 3) 核心账本原子落盘必须严格先于 archived=True（防自归档触发宿主强杀导致切班记录丢失）
    now_str = core.now_iso()

    def _commit_handoff(st: Dict[str, Any]) -> None:
        c_obj = (st.get("companies") or {}).get(cid)
        if not isinstance(c_obj, dict):
            raise core.CompanyNotFoundError(f"项目不存在: {cid}")
        hist_entry: Dict[str, Any] = {
            "generation": old_gen,
            "conversation_id": old_ceo_id,
            "handed_off_at": now_str,
            "archived": False,
        }
        if can_manage_old and archive_old:
            hist_entry["archive_requested"] = True
        if old_marked_read:
            hist_entry["marked_read"] = True
            hist_entry["marked_read_at"] = now_str
        if model_switched:
            hist_entry["model_switched"] = True
            hist_entry["switched_from"] = old_model_raw or old_model_enum
            hist_entry["switched_to"] = new_model_id
            hist_entry["switched_at"] = now_str
        c_obj.setdefault("ceo_history", []).append(hist_entry)
        c_obj["ceo_conversation_id"] = new_ceo_id
        c_obj["ceo_generation"] = new_gen
        c_obj["ceo_watermark_warned_conv_id"] = ""
        c_obj["activity_badge_state"] = {
            "ceo_conversation_id": new_ceo_id,
            "working_count": None,
            "blocked_count": None,
            "base_title": core.strip_console_activity_badge(new_title).strip(),
            "title": core.strip_console_activity_badge(new_title).strip(),
            "updated_at": now_str,
        }
        c_obj.pop("model_advice_dismissed_turn", None)
        if cli_model_spec is not None and cli_model_spec.get("mode") == "single":
            c_obj["ceo_model"] = new_model_id
            c_obj["ceo_model_enum"] = new_model_enum
        if model_switched:
            c_obj["last_model_switch_at"] = now_str
            c_obj["last_model_switch_from"] = old_model_raw or old_model_enum
            c_obj["last_model_switch_to"] = new_model_id
            c_obj["last_model_switch_generation"] = new_gen
            c_obj["model_switch_count"] = int(c_obj.get("model_switch_count") or 0) + 1
        c_obj["updated_at"] = now_str

    core.update_state(state_dir, _commit_handoff)

    # 4) 最后一步才执行旧窗归档；若此瞬间被宿主强杀，核心账本与消蓝点已完整落盘
    if can_manage_old and archive_old:
        try:
            arch_res = core.update_conversation_annotations(old_ceo_id, archived=True)
            if isinstance(arch_res, dict) and "error" not in arch_res:
                old_archived = True
            else:
                err_msg = str(arch_res.get("error") or "rpc_failed") if isinstance(arch_res, dict) else "unexpected_response"
                old_archive_warning = f"旧控制台自动归档失败（已降级不阻断交班）: {err_msg}"
                warnings.append(old_archive_warning)
        except Exception as exc:
            old_archive_warning = f"旧控制台自动归档失败（已降级不阻断交班）: {type(exc).__name__}: {exc}"
            warnings.append(old_archive_warning)
        if old_archived:
            archived_at_str = core.now_iso()

            def _mark_old_archived(st: Dict[str, Any]) -> None:
                c_obj = (st.get("companies") or {}).get(cid)
                if not isinstance(c_obj, dict):
                    return
                for h in reversed(c_obj.get("ceo_history") or []):
                    if (
                        isinstance(h, dict)
                        and str(h.get("conversation_id") or "") == old_ceo_id
                        and int(h.get("generation", -1)) == old_gen
                    ):
                        h["archived"] = True
                        h["archived_at"] = archived_at_str
                        c_obj["updated_at"] = archived_at_str
                        break

            try:
                core.update_state(state_dir, _mark_old_archived)
            except Exception as exc:
                warnings.append(f"旧控制台归档状态回写账本失败（可稍后运行 cleanup-handoffs 补标）: {type(exc).__name__}: {exc}")

    # 5) 交班顺带收口旧班里已闲置 >= 0.5h（30 分钟）或水位 >= 25.0% 的安全 idle 员工（单步异常绝不阻塞交班主流程）
    auto_archived_workers: List[Dict[str, Any]] = []
    auto_archive_errors: List[Dict[str, Any]] = []
    try:
        sweep_res = core.auto_archive_company_workers(
            state_dir=state_dir,
            company_id=cid,
            idle_hours=core.DEFAULT_IDLE_ARCHIVE_HOURS,
            high_water_pct=25.0,
            max_idle_keep=core.DEFAULT_MAX_IDLE_KEEP,
            dry_run=False,
        )
        if isinstance(sweep_res, dict):
            auto_archived_workers = list(sweep_res.get("archived") or [])
            auto_archive_errors = list(sweep_res.get("errors") or [])
            if auto_archive_errors:
                warnings.append(f"交班顺带归档旧班员工存在 {len(auto_archive_errors)} 例失败（已跳过不阻断交班）。")
    except Exception as exc:
        warnings.append(f"交班顺带归档旧班员工异常（已忽略不阻断交班）: {type(exc).__name__}: {exc}")

    all_warnings = [*warnings, *(create_res.get("warnings") or [])]
    out: Dict[str, Any] = {
        "ok": True,
        "company_id": cid,
        "old_ceo_conversation_id": old_ceo_id,
        "new_ceo_conversation_id": new_ceo_id,
        "new_ceo_generation": new_gen,
        "new_title": new_title,
        "new_pinned": True,
        "new_model": new_model_id,
        "new_model_enum": new_model_enum,
        "new_model_label": new_model_label,
        "model_switched": model_switched,
        "plan_execute": plan_execute,
        "archive_old": archive_old,
        "old_unpinned_and_renamed": old_updated,
        "old_archived": old_archived,
        "old_marked_read": old_marked_read,
        "auto_archived_workers_count": len(auto_archived_workers),
        "auto_archived_workers": auto_archived_workers,
        "warnings": all_warnings,
    }
    if ignored_custom_title:
        out["ignored_custom_title"] = ignored_custom_title
    if old_archive_warning:
        out["old_archive_warning"] = old_archive_warning
    if old_mark_read_result is not None:
        out["old_mark_read_result"] = old_mark_read_result
    if advice_used is not None:
        out["advice_verdict"] = advice_used.get("verdict")
        out["recommended_model_applied"] = bool(cli_model_spec is not None)
    if carbon_cap_reason:
        out["carbon_capped"] = True
        out["carbon_cap_reason"] = carbon_cap_reason
    if xhigh_cap_reason:
        out["xhigh_capped"] = True
        out["xhigh_cap_reason"] = xhigh_cap_reason
    if old_archived:
        old_arch_note = "，已自动归档"
    elif archive_old and old_archive_warning:
        old_arch_note = "（自动归档失败已降级跳过）"
    elif not archive_old:
        old_arch_note = "（已按 --no-archive-old 保留未归档）"
    else:
        old_arch_note = ""
    old_read_note = "，并已消除未读小蓝点" if old_marked_read else ""
    lines = [
        "项目控制台已完成自动置顶交班！",
        f"- 新项目控制台（已置顶）：{new_title} (`{new_ceo_id}`)",
        f"- 新控制台模型：{new_model_label}",
        f"- 旧项目控制台已取消置顶并改名为 `{_format_handed_off_title(comp_name, old_gen)}`{old_arch_note}{old_read_note}",
        "- 后台守护进程将在下一轮自动改向新项目控制台投递战报。",
        "- 请点击左侧列表顶部置顶的新项目控制台窗口继续指挥。",
    ]
    if auto_archived_workers:
        arch_ids = ", ".join(str(x.get("worker_id") or "") for x in auto_archived_workers[:10])
        lines.insert(-2, f"- 已顺带自动归档旧班超期/偏高水位空闲员工 {len(auto_archived_workers)} 名：{arch_ids}")
    if ignore_title_notice:
        lines.insert(1, f"- 提示：{ignore_title_notice}")
    if carbon_cap_reason:
        lines.insert(2, f"- 成本封顶提示：{carbon_cap_reason}")
    if xhigh_cap_reason:
        lines.insert(2, f"- 成本封顶提示：{xhigh_cap_reason}")
    _print_output(out, args.json, lines)
    return 0


def _build_auto_switch_summary(comp: Dict[str, Any], cid: str, advice: Dict[str, Any]) -> str:
    """当 auto-switch 未显式传 --summary/--summary-file 时，自动合成精简高保真交班摘要。"""
    action = str(advice.get("auto_action") or "none")
    action_desc = "自动升级至更高配模型以稳住质量" if action == "upgrade" else "自动降级至更省额模型并清理历史包袱"
    rec_label = str(advice.get("recommended_model_label") or advice.get("recommended_model") or "推荐模型")
    reason = str(advice.get("roi_gate_reason") or advice.get("advice_text") or "").strip()
    workers = comp.get("workers") if isinstance(comp.get("workers"), dict) else {}
    active_items: List[str] = []
    for wid, w in workers.items():
        if not isinstance(w, dict) or w.get("status") == "archived":
            continue
        active_items.append(
            f"- `{wid}`（{w.get('display_role') or w.get('role') or wid}，状态={w.get('status')}，"
            f"模式={w.get('mode')}，任务={w.get('task_title') or '无'}）"
        )
    worker_block = "\n".join(active_items) if active_items else "- 当前无活跃在途员工"
    return "\n".join([
        f"### 自动智能切模交班（{action_desc} -> {rec_label}）",
        f"- 触发依据：{reason}",
        f"- 主项目目录：`{comp.get('workspace_dir')}`",
        f"- 全局红线账本：`{comp.get('constraints_path')}`（已自动继承，请勿丢失约束）",
        "",
        "### 当前员工概况",
        worker_block,
    ])


def cmd_auto_switch(args: argparse.Namespace) -> int:
    state_dir = core.get_state_dir(args.state_dir or None)
    _, cid, comp = _ensure_company(state_dir, args.company_id)
    if not comp:
        _print_output({"ok": False, "error": "未找到活跃项目，请先运行 init"}, args.json)
        return 1

    brain_root = core.get_brain_root()
    app_data = core.get_app_data_dir()
    profile = core.load_profile(app_data)
    comp_copy = dict(comp)
    comp_copy.setdefault("company_id", cid)
    advice = core.recommend_console_model(
        comp_copy,
        brain_root=brain_root,
        app_data_dir=app_data,
        profile=profile,
    )

    auto_eligible = bool(advice.get("auto_eligible"))
    auto_action = str(advice.get("auto_action") or "none")
    roi_reason = str(advice.get("roi_gate_reason") or "")
    if not auto_eligible or auto_action not in ("upgrade", "downgrade"):
        out_stay = {
            "ok": True,
            "company_id": cid,
            "switched": False,
            "auto_switch_enabled": bool(advice.get("auto_switch_enabled", True)),
            "auto_eligible": False,
            "auto_action": "none",
            "cooldown_active": bool(advice.get("cooldown_active")),
            "reason": roi_reason or "当前未满足自动切模条件，维持当前模型",
            "current_model_label": advice.get("current_model_label", ""),
        }
        _print_output(
            out_stay,
            args.json,
            [f"维持当前模型（{advice.get('current_model_label') or '当前模型'}）：{out_stay['reason']}"],
        )
        return 0

    custom_summary = _read_text_arg(getattr(args, "summary", None), getattr(args, "summary_file", None), "交班摘要")
    eff_summary = custom_summary.strip() or _build_auto_switch_summary(comp, cid, advice)
    eff_title = str(getattr(args, "title", "") or "").strip()
    allow_custom_title = bool(getattr(args, "allow_custom_title", False))

    handoff_args = argparse.Namespace(
        state_dir=args.state_dir,
        company_id=cid,
        summary=eff_summary,
        summary_file=None,
        title=eff_title,
        allow_custom_title=allow_custom_title,
        model="recommended",
        apply_advice=True,
        archive_old=True,
        dry_run=bool(getattr(args, "dry_run", False)),
        json=bool(getattr(args, "json", False)),
    )
    if getattr(args, "dry_run", False):
        comp_name = str(comp.get("name") or cid)
        new_gen = int(comp.get("ceo_generation", 1)) + 1
        new_title, ignored_custom_title = _resolve_console_handoff_title(
            comp_name, new_gen, eff_title, allow_custom_title
        )
        ignore_title_notice = ""
        if ignored_custom_title:
            ignore_title_notice = (
                f"已忽略未加 --allow-custom-title 的非标标题“{ignored_custom_title}”，"
                f"强制使用标准标题“{new_title}”。"
            )
            print(f"[project-console] {ignore_title_notice}", file=sys.stderr)
        dry_out: Dict[str, Any] = {
            "ok": True,
            "company_id": cid,
            "dry_run": True,
            "switched": False,
            "auto_eligible": True,
            "auto_action": auto_action,
            "new_title": new_title,
            "archive_old_planned": bool(comp.get("ceo_conversation_id")),
            "recommended_model": advice.get("recommended_model") or "",
            "recommended_model_label": advice.get("recommended_model_label") or "",
            "reason": roi_reason,
            "summary_preview": eff_summary,
        }
        dry_lines = [
            f"[演练] 自动切模就绪（{auto_action} -> {advice.get('recommended_model_label')}）：{roi_reason}",
            f"- 预计新标题：{new_title}",
        ]
        if ignored_custom_title:
            dry_out["ignored_custom_title"] = ignored_custom_title
            dry_lines.append(f"- 提示：{ignore_title_notice}")
        _print_output(
            dry_out,
            args.json,
            dry_lines,
        )
        return 0
    return cmd_handoff_ceo(handoff_args)


def cmd_model_advice(args: argparse.Namespace) -> int:
    state_dir = core.get_state_dir(args.state_dir or None)
    brain_root = core.get_brain_root()
    app_data = core.get_app_data_dir()
    profile = core.load_profile(app_data)

    all_companies = bool(getattr(args, "all_companies", False))
    dismiss = bool(getattr(args, "dismiss", False))
    targets: List[Tuple[str, Dict[str, Any]]] = []
    if all_companies:
        state = core.load_state(state_dir, include_archived=False)
        for c_id, c_obj in (state.get("companies") or {}).items():
            if isinstance(c_obj, dict):
                targets.append((c_id, c_obj))
    else:
        _, cid, comp = _ensure_company(state_dir, args.company_id)
        if not comp:
            _print_output({"ok": False, "error": "未找到活跃项目，请先运行 init"}, args.json)
            return 1
        targets.append((cid, comp))

    advices: List[Dict[str, Any]] = []
    for c_id, c_obj in targets:
        comp_copy = dict(c_obj)
        comp_copy.setdefault("company_id", c_id)
        adv = core.recommend_console_model(
            comp_copy,
            brain_root=brain_root,
            app_data_dir=app_data,
            profile=profile,
        )
        if dismiss:
            dismiss_turn = int(adv["metrics"].get("user_turns_total") or adv["metrics"].get("total_turns") or 0)
            now_str = core.now_iso()

            def _record_dismiss(st: Dict[str, Any], target_cid: str = c_id, dt: int = dismiss_turn, ts: str = now_str) -> None:
                c_target = (st.get("companies") or {}).get(target_cid)
                if isinstance(c_target, dict):
                    c_target["model_advice_dismissed_turn"] = dt
                    c_target["updated_at"] = ts

            core.update_state(state_dir, _record_dismiss)
            comp_copy["model_advice_dismissed_turn"] = dismiss_turn
            adv = core.recommend_console_model(
                comp_copy,
                brain_root=brain_root,
                app_data_dir=app_data,
                profile=profile,
            )
            adv["dismissed_at_turn"] = dismiss_turn
        advices.append(adv)

    lines = ["=== 控制台模型配比建议（近 6 轮滑动窗口，纯本地 0 Token） ==="]
    if not advices:
        lines.append("（暂无已登记项目）")
    for adv in advices:
        m = adv["metrics"]
        cd_note = (
            f" | 降级提示冷却中（剩 {adv['cooldown_remaining_turns']} 轮）"
            if adv.get("suppressed_by_cooldown")
            else ""
        )
        lines.append(
            f"- {adv['name']}（`{adv['company_id']}`）| 当前：{adv['current_model_label']} | "
            f"近 {m['window_size']}/{m['total_turns']} 轮（常规 {round(m['routine_ratio'] * 100)}%）| "
            f"近期并发峰值 {m['peak_concurrency']} 路{cd_note}"
        )
        lines.append(f"  建议：{adv['advice_text']}")
        auto_status_txt = (
            f"就绪（{adv['auto_action']}）"
            if adv.get("auto_eligible")
            else "维持现状"
        )
        lines.append(f"  自动切模：{auto_status_txt}（{adv.get('roi_gate_reason') or '未达触发门控'}）")
        if adv["reasons"]:
            lines.append(f"  依据：{'；'.join(adv['reasons'])}")
        if dismiss:
            lines.append(f"  已记录拒绝：未来 {core.MODEL_ADVICE_COOLDOWN_TURNS} 轮内看板不再重复提示降级（升级告警仍即时提醒）。")

    allow_carbon = core.resolve_allow_carbon(profile)
    allow_xhigh = core.resolve_allow_xhigh(profile)
    auto_switch_enabled = core.resolve_auto_model_switch_enabled(profile)
    default_worker_model_cfg = (
        str(profile.get("default_worker_model") or "").strip() if isinstance(profile, dict) else ""
    ) or core.DEFAULT_WORKER_MODEL_LABEL
    policy_summary = {
        "default_worker_model": default_worker_model_cfg,
        "allow_carbon": allow_carbon,
        "allow_xhigh": allow_xhigh,
        "auto_model_switch": auto_switch_enabled,
    }
    policy_line = (
        f"当前策略：默认员工={default_worker_model_cfg} | "
        f"Carbon={'已放行' if allow_carbon else '已禁用(封顶Neon High)'} | "
        f"XHigh={'已放行' if allow_xhigh else '已禁用(收敛High)'} | "
        f"自动切模={'开启' if auto_switch_enabled else '关闭'}"
    )
    lines.append(policy_line)

    if all_companies:
        out: Dict[str, Any] = {
            "ok": True,
            "count": len(advices),
            "dismissed": dismiss,
            "policy_summary": policy_summary,
            "advices": advices,
        }
    else:
        out = {"ok": True, "dismissed": dismiss, "policy_summary": policy_summary, **advices[0]}
    _print_output(out, args.json, lines)
    return 0


def cmd_calibrate(args: argparse.Namespace) -> int:
    res = core.calibrate_from_local_history(
        brain_root=core.get_brain_root(),
        app_data_dir=core.get_app_data_dir(),
        max_conversations=args.max_conversations,
    )
    if not res.get("ok"):
        _print_output(res, args.json, [f"本地历史校准中止：{res.get('error', '未知错误')}"])
        return 1
    prof = res["profile"]
    lines = [
        f"本地历史校准完成：{res['profile_path']}",
        f"- 扫描对话：{prof['scanned_conversations']} 个",
        f"- 默认压缩阈值：{prof['default_compaction_threshold']:,} tokens",
        f"- 模型专属阈值：{len(prof['model_compaction_thresholds'])} 项",
        f"- 正常编辑频次基线 (P90)：{prof['normal_edit_churn_p90']} 次",
    ]
    _print_output(res, args.json, lines)
    return 0


def cmd_evolve(args: argparse.Namespace) -> int:
    state_dir = core.get_state_dir(args.state_dir or None)
    res = core.analyze_console_evolve(
        brain_root=core.get_brain_root(),
        app_data_dir=core.get_app_data_dir(),
        state_dir=state_dir,
        max_conversations=args.max_conversations,
        include_all=args.all,
        mark_reviewed=args.mark_reviewed,
    )
    sc = res["signal_counts"]
    ih = res.get("infra_health") or {}
    backlog = int(res.get("unscanned_backlog_count") or 0)
    backlog_hint = f"，尚余未审 {backlog} 个" if backlog > 0 else ""
    lines = [
        f"=== 项目控制台自迭代体检（{'只读模式' if res['read_only'] else '已更新复盘游标'}） ===",
        f"扫描新增会话：{res['scanned_count']} 个（控制台 {res['console_count']} / 员工 {res['worker_count']}，跳过已复盘 {res['skipped_reviewed_count']}{backlog_hint}）",
        f"信号汇总：用户纠偏={sc['user_corrections']} | 黑话/边界={sc['jargon_or_boundary']} | 阻塞/未唤醒={sc['blocking_or_unawakened']} | 高水位膨胀={sc['high_watermark_bloat']} | 工具摩擦={sc['tool_friction']}",
    ]
    if ih:
        age_txt = f"{ih['cursor_age_days']}天" if ih.get("cursor_age_days") is not None else "无游标"
        lines.append(
            f"基础设施：主账本={ih.get('state_size_kb', 0)}KB | 冷档案={ih.get('archive_size_kb', 0)}KB | "
            f"已归档占比={round(float(ih.get('archived_ratio') or 0) * 100, 1)}% | "
            f"孤儿worktree={ih.get('orphan_worktree_count', 0)} | "
            f"未归档旧班={ih.get('unarchived_ceo_history', 0)} | 游标账龄={age_txt}"
        )
    advices = res.get("model_advices") or []
    if advices:
        lines.append("控制台模型配比建议：")
        for adv in advices:
            tag = f"（建议：{adv['short_label']}）" if adv.get("short_label") else ""
            lines.append(f"  - {adv['name']} (`{adv['company_id']}`) | {adv['current_model_label']}{tag}：{adv['advice_text']}")
    _print_output(res, args.json, lines)
    return 0


def cmd_watch_start(args: argparse.Namespace) -> int:
    state_dir = core.get_state_dir(args.state_dir or None)
    _, cid, comp = _ensure_company(state_dir, args.company_id)
    if not comp:
        _print_output({"ok": False, "error": "未找到活跃项目"}, args.json)
        return 1

    st = _get_daemon_status(state_dir, cid)
    if st["running"]:
        _print_output(
            {"ok": True, "already_running": True, **st},
            args.json,
            [f"守护进程已在运行中（pid={st['pid']}），无需重复启动。"],
        )
        return 0

    debounce_seconds = int(getattr(args, "debounce_seconds", 45))
    daemon_script = os.path.join(SCRIPT_DIR, "console_daemon.py")
    cmd = [
        sys.executable,
        "-B",
        daemon_script,
        "--company-id",
        cid,
        "--state-dir",
        state_dir,
        "--interval",
        str(args.interval),
        "--idle-exit-minutes",
        str(args.idle_exit_minutes),
        "--stall-minutes",
        str(args.stall_minutes),
        "--debounce-seconds",
        str(debounce_seconds),
    ]

    daemon_cmd_str = (
        f'python -B "{daemon_script}" --company-id "{cid}" '
        f'--state-dir "{state_dir}" --interval {args.interval} '
        f'--idle-exit-minutes {args.idle_exit_minutes} --stall-minutes {args.stall_minutes} '
        f'--debounce-seconds {debounce_seconds}'
    )

    def _popen_daemon(flags: int):
        return subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=os.environ.copy(),
            creationflags=flags,
            start_new_session=(os.name != "nt"),
            close_fds=True,
        )

    proc = None
    if os.name == "nt":
        DETACHED_PROCESS = 0x00000008
        CREATE_NO_WINDOW = 0x08000000
        CREATE_NEW_PROCESS_GROUP = 0x00000200
        CREATE_BREAKAWAY_FROM_JOB = 0x01000000
        base_flags = DETACHED_PROCESS | CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
        try:
            proc = _popen_daemon(base_flags | CREATE_BREAKAWAY_FROM_JOB)
        except (OSError, PermissionError):
            proc = _popen_daemon(base_flags)
    else:
        proc = _popen_daemon(0)

    # 等待 0.6s 实测存活，防止 Windows Job Object 秒杀后仍谎报成功
    time.sleep(0.6)
    exit_code = proc.poll()
    alive = (exit_code is None) and core.is_pid_alive(proc.pid)
    if not alive:
        out_fail = {
            "ok": False,
            "started": False,
            "killed_by_host": True,
            "pid": proc.pid,
            "exit_code": exit_code,
            "company_id": cid,
            "daemon_command": daemon_cmd_str,
            "error": (
                "守护进程启动后立即退出（常见原因：当前终端宿主的 Job Object 会回收子进程）。"
                "请改用宿主工具 run_command(..., IsDaemon=True) 直接运行下方命令。"
            ),
        }
        _print_output(
            out_fail,
            args.json,
            [
                f"守护进程启动后立即退出（pid={proc.pid}, exit_code={exit_code}），未谎报成功。",
                f"请改用 run_command(IsDaemon=True) 直接启动：\n  {daemon_cmd_str}",
            ],
        )
        return 1

    out = {
        "ok": True,
        "started": True,
        "pid": proc.pid,
        "company_id": cid,
        "interval": args.interval,
        "log_path": core.get_daemon_log_path(state_dir, cid),
    }
    _print_output(
        out,
        args.json,
        [f"零轮询守护进程已启动并通过存活确认（pid={proc.pid}，每 {args.interval}s 静默巡检一次，0 Token 消耗）。"],
    )
    return 0


def cmd_watch_stop(args: argparse.Namespace) -> int:
    state_dir = core.get_state_dir(args.state_dir or None)
    _, cid, comp = _ensure_company(state_dir, args.company_id)
    if not comp:
        _print_output({"ok": False, "error": "未找到活跃项目"}, args.json)
        return 1

    st = _get_daemon_status(state_dir, cid)
    pid = st.get("pid")
    stopped = False
    warning = ""
    remove_pid_file = True
    if st.get("pid_reused") and pid:
        warning = f"进程 pid={pid} 的命令行不包含 console_daemon.py（PID 可能已被系统复用），已跳过终止并清理过期 PID 文件。"
    elif st["running"] and pid:
        cmdline = core.get_process_command_line(int(pid))
        if cmdline and "console_daemon.py" in cmdline.lower():
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True)
                stopped = True
            else:
                try:
                    os.kill(int(pid), signal.SIGTERM)
                    stopped = True
                except OSError:
                    pass
        elif cmdline is None:
            warning = f"无法查询进程 pid={pid} 的命令行，为防止误杀无关进程已保守跳过终止，请人工核查。"
            remove_pid_file = False
        else:
            warning = f"进程 pid={pid} 的命令行不包含 console_daemon.py（PID 可能已被系统复用），已跳过终止并清理过期 PID 文件。"
    if remove_pid_file and os.path.isfile(st["pid_path"]):
        try:
            os.remove(st["pid_path"])
        except OSError:
            pass
    out: Dict[str, Any] = {"ok": True, "stopped": stopped, "pid": pid}
    if warning:
        out["warning"] = warning
    msg = (
        f"守护进程已停止（pid={pid}）。"
        if stopped
        else (warning or "守护进程当前未在运行。")
    )
    _print_output(out, args.json, [msg])
    return 0


def cmd_watch_status(args: argparse.Namespace) -> int:
    state_dir = core.get_state_dir(args.state_dir or None)
    _, cid, comp = _ensure_company(state_dir, args.company_id)
    if not comp:
        _print_output({"ok": False, "error": "未找到活跃项目"}, args.json)
        return 1

    st = _get_daemon_status(state_dir, cid)
    st["ok"] = True
    st["company_id"] = cid
    st["last_heartbeat_at"] = core.get_daemon_last_heartbeat_at(state_dir, cid, comp)
    st["pending_events_count"] = len(comp.get("pending_events") or [])
    _print_output(
        st,
        args.json,
        [
            f"守护进程：{'运行中 pid=' + str(st['pid']) if st['running'] else '未运行'}",
            f"最近心跳：{st['last_heartbeat_at'] or '无'} | 待投递战报：{st['pending_events_count']} 条",
        ],
    )
    return 0


def _resolve_report_target(
    companies: Dict[str, Any],
    explicit_cid: str,
    worker_id: str,
    curr_conv: str,
) -> Tuple[str, Optional[Dict[str, Any]], Optional[str]]:
    """防串台定位 report-done 目标 (company_id, company_obj, error_msg)。"""
    if not isinstance(companies, dict) or not companies:
        return "", None, "未找到对应项目"

    wid_matches: List[Tuple[str, Dict[str, Any], Dict[str, Any]]] = []
    for c_id, c_obj in companies.items():
        if not isinstance(c_obj, dict):
            continue
        w_obj = (c_obj.get("workers") or {}).get(worker_id)
        if isinstance(w_obj, dict):
            wid_matches.append((c_id, c_obj, w_obj))

    # 1) 环境变量会话 ID 精准反查（防止旧工单带错 --company-id 或同名员工串写）
    if curr_conv:
        conv_matches = [
            (c_id, c_obj, w_obj)
            for c_id, c_obj, w_obj in wid_matches
            if str(w_obj.get("conversation_id") or "").strip() == curr_conv
        ]
        if len(conv_matches) == 1:
            return conv_matches[0][0], conv_matches[0][1], None
        if len(conv_matches) > 1:
            for c_id, c_obj, _ in conv_matches:
                if explicit_cid and c_id == explicit_cid:
                    return c_id, c_obj, None
            return "", None, f"检测到多个项目存在相同会话与员工 `{worker_id}`，拒绝写入以防串台"

    # 2) 显式 --company-id 命中且包含该员工
    if explicit_cid and explicit_cid in companies:
        target_comp = companies[explicit_cid]
        if isinstance(target_comp, dict):
            w_obj = (target_comp.get("workers") or {}).get(worker_id)
            if isinstance(w_obj, dict):
                reg_conv = str(w_obj.get("conversation_id") or "").strip()
                if curr_conv and reg_conv and reg_conv != curr_conv:
                    return (
                        "",
                        None,
                        f"当前会话 `{curr_conv}` 与项目 `{explicit_cid}` 中员工 `{worker_id}` 登记会话不符，拒绝写入以防串台",
                    )
                return explicit_cid, target_comp, None

    # 3) 按全局唯一 worker_id 反查归属（兼容拆账后旧工单仍携带旧 --company-id）
    if len(wid_matches) == 1:
        return wid_matches[0][0], wid_matches[0][1], None
    if len(wid_matches) > 1:
        hit_ids = ", ".join(c_id for c_id, _, _ in wid_matches)
        return "", None, f"多个项目（{hit_ids}）均存在员工 `{worker_id}` 且无法通过会话确认归属，拒绝写入以防串台"

    if explicit_cid and explicit_cid not in companies:
        return "", None, f"项目不存在: {explicit_cid}"
    return "", None, f"员工 `{worker_id}` 不存在"


def cmd_report_done(args: argparse.Namespace) -> int:
    state_dir = core.get_state_dir(args.state_dir or None)
    worker_id = args.worker_id.strip()
    explicit_cid = (args.company_id or "").strip()
    curr_conv = core.get_current_conversation_id()

    state = core.load_state(state_dir, include_archived=True)
    cid, comp, err = _resolve_report_target(state.get("companies") or {}, explicit_cid, worker_id, curr_conv)
    if err or not comp:
        _print_output({"ok": False, "error": err or "未找到对应项目"}, args.json)
        return 1

    w = (comp.get("workers") or {}).get(worker_id)
    if not isinstance(w, dict):
        _print_output({"ok": False, "error": f"员工 `{worker_id}` 不存在"}, args.json)
        return 1

    summary = _read_text_arg(args.summary, args.summary_file, "回报摘要").strip()
    now_str = core.now_iso()
    conv_id = str(w.get("conversation_id") or "").strip()
    _, rep_max_step = core.load_transcript(core.find_transcript_path(core.get_brain_root(), conv_id)) if conv_id else ([], -1)
    # 防止同批工具调用尚未 flush 导致 reported_at_step 回退于已观测步数
    last_seen = w.get("last_seen_step")
    if isinstance(last_seen, int) and last_seen > rep_max_step:
        rep_max_step = last_seen
    report_payload = {
        "status": args.status,
        "summary": core.truncate_text(summary or "员工已完成本轮任务", 600),
        "reported_at": now_str,
        "reported_at_step": rep_max_step,
        "notified": False,
    }

    def _commit_report(st: Dict[str, Any]) -> Tuple[str, str, str]:
        comp_map = st.get("companies") or {}
        t_cid, t_comp, t_err = _resolve_report_target(comp_map, cid, worker_id, curr_conv)
        if t_err or not t_comp:
            # 热账本未找到时联合冷档案再次定位（仅留痕冷档案，绝不复活回热账本）
            merged_comps: Dict[str, Any] = {}
            arch_by_cid: Dict[str, Dict[str, Any]] = {}
            for m_cid, m_comp in comp_map.items():
                if not isinstance(m_comp, dict):
                    continue
                arch_map = core.load_workers_archive(state_dir, m_cid, strict=True)
                arch_by_cid[m_cid] = arch_map
                m_copy = dict(m_comp)
                mw = dict(arch_map)
                if isinstance(m_comp.get("workers"), dict):
                    mw.update(m_comp["workers"])
                m_copy["workers"] = mw
                merged_comps[m_cid] = m_copy
            t_cid, _, t_err = _resolve_report_target(merged_comps, cid, worker_id, curr_conv)
            if t_err or not t_cid:
                raise ValueError(t_err or f"员工 `{worker_id}` 不存在")
            arch_map = arch_by_cid.get(t_cid) or {}
            arch_w = arch_map.get(worker_id)
            if not isinstance(arch_w, dict):
                raise ValueError(f"员工 `{worker_id}` 不存在")
            arch_w["last_report"] = dict(report_payload)
            if rep_max_step >= 0:
                arch_w["last_seen_step"] = rep_max_step
            arch_w["updated_at"] = now_str
            core.save_workers_archive(state_dir, t_cid, arch_map)
            return t_cid, "archived", "archived"
        cur_w = (t_comp.get("workers") or {}).get(worker_id)
        if not isinstance(cur_w, dict):
            arch_map = core.load_workers_archive(state_dir, t_cid, strict=True)
            arch_w = arch_map.get(worker_id)
            if not isinstance(arch_w, dict):
                raise ValueError(f"员工 `{worker_id}` 不存在")
            arch_w["last_report"] = dict(report_payload)
            if rep_max_step >= 0:
                arch_w["last_seen_step"] = rep_max_step
            arch_w["updated_at"] = now_str
            core.save_workers_archive(state_dir, t_cid, arch_map)
            return t_cid, "archived", "archived"
        prev_status = str(cur_w.get("status") or "").strip()
        rep_obj = dict(report_payload)
        if prev_status == "idle":
            # 若同一秒内先 accept 后 report-done，安全推进 reported_at +1s 确保严格晚于 accepted_at
            acc_raw = str(cur_w.get("accepted_at") or "").strip()
            acc_dt = core.parse_iso_datetime(acc_raw) if acc_raw else None
            rep_dt = core.parse_iso_datetime(str(rep_obj.get("reported_at") or ""))
            if acc_dt is not None and (rep_dt is None or rep_dt <= acc_dt):
                try:
                    rep_obj["reported_at"] = (acc_dt + timedelta(seconds=1)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                except (OverflowError, OSError, ValueError):
                    rep_obj["reported_at"] = core.now_iso()
            new_worker_status = "blocked" if args.status == "blocked" else "review"
            cur_w["status"] = new_worker_status
            cur_w["last_report"] = rep_obj
            if rep_max_step >= 0:
                cur_w["last_seen_step"] = rep_max_step
            if args.status == "blocked":
                cur_w["blocked_at_step"] = rep_max_step
            else:
                cur_w.pop("blocked_at_step", None)
        elif prev_status == "archived":
            # 已归档员工不强行复活，仅留痕 last_report，由控制台人工核查或重新派单
            new_worker_status = "archived"
            cur_w["last_report"] = rep_obj
            if rep_max_step >= 0:
                cur_w["last_seen_step"] = rep_max_step
        else:
            new_worker_status = prev_status
            cur_w["last_report"] = rep_obj
            if rep_max_step >= 0:
                cur_w["last_seen_step"] = rep_max_step
            if args.status == "blocked":
                cur_w["blocked_at_step"] = rep_max_step
            else:
                cur_w.pop("blocked_at_step", None)
        cur_w["updated_at"] = now_str
        t_comp["updated_at"] = now_str
        return t_cid, prev_status, new_worker_status

    _, (final_cid, prev_status, new_worker_status) = core.update_state(state_dir, _commit_report)

    out: Dict[str, Any] = {"ok": True, "company_id": final_cid, "worker_id": worker_id, "status": args.status}
    if explicit_cid and explicit_cid != final_cid:
        out["rerouted_from_company_id"] = explicit_cid

    if prev_status == "idle":
        core.sync_console_activity_badge(state_dir, final_cid)
        out["restored_from_idle"] = True
        out["worker_status"] = new_worker_status
        msg_lines = [
            f"已记录员工 `{worker_id}` 回报（{args.status}，项目={final_cid}），"
            f"已将员工状态从 idle 自动拉回 {new_worker_status}，等待后台守护进程推送给项目控制台。"
        ]
    elif prev_status == "archived":
        archived_warning = (
            f"员工 `{worker_id}` 当前状态为 archived（已归档），后台守护不会自动推送该回报，"
            "请由控制台人工核查或重新派单。"
        )
        out["archived"] = True
        out["worker_status"] = "archived"
        out["daemon_will_notify"] = False
        out["archived_warning"] = archived_warning
        msg_lines = [
            f"[归档告警] 已留痕员工 `{worker_id}` 回报（{args.status}，项目={final_cid}）；{archived_warning}"
        ]
    else:
        msg_lines = [f"已记录员工 `{worker_id}` 回报（{args.status}，项目={final_cid}），等待后台守护进程推送给项目控制台。"]

    _print_output(out, args.json, msg_lines)
    return 0


def cmd_cleanup_worktree(args: argparse.Namespace) -> int:
    state_dir = core.get_state_dir(args.state_dir or None)
    state, cid, comp = _ensure_company(state_dir, args.company_id, include_archived=True)
    if not comp:
        _print_output({"ok": False, "error": "未找到活跃项目"}, args.json)
        return 1

    worker_id = args.worker_id.strip()
    w = (comp.get("workers") or {}).get(worker_id)
    if not isinstance(w, dict):
        _print_output({"ok": False, "error": f"员工 `{worker_id}` 不存在"}, args.json)
        return 1

    wt_path = str(w.get("worktree_path") or "")
    if not wt_path:
        _print_output({"ok": False, "error": f"员工 `{worker_id}` 没有关联独立 worktree"}, args.json)
        return 1

    repo_dir = str(w.get("repo_dir") or comp.get("workspace_dir"))
    res = core.remove_git_worktree(repo_dir, wt_path, force=args.force)
    if not res.get("ok"):
        _print_output(res, args.json)
        return 1

    branch_name = str(w.get("branch") or "").strip()
    deleted_branch = ""
    branch_delete_warning = ""
    if bool(getattr(args, "delete_branch", False)) and branch_name:
        flag = "-D" if args.force else "-d"
        rc_b, out_b, err_b = core._run_git(repo_dir, ["branch", flag, branch_name], timeout=15)
        if rc_b == 0:
            deleted_branch = branch_name
        else:
            branch_delete_warning = f"删除分支 `{branch_name}` 失败: {(err_b or out_b).strip()}"

    now_str = core.now_iso()
    fallback_work_dir = repo_dir

    def _commit_cleanup(st: Dict[str, Any]) -> None:
        c_obj = (st.get("companies") or {}).get(cid)
        if not isinstance(c_obj, dict):
            return
        cur_w = (c_obj.get("workers") or {}).get(worker_id)
        if isinstance(cur_w, dict):
            cur_w["worktree_path"] = ""
            cur_w["work_dir"] = fallback_work_dir
            if deleted_branch:
                cur_w["branch"] = ""
            cur_w["updated_at"] = now_str
        else:
            # 热账本未找到时在锁内严格读取冷档案，同步清理已归档员工的 worktree_path
            arch_map = core.load_workers_archive(state_dir, cid, strict=True)
            arch_w = arch_map.get(worker_id)
            if isinstance(arch_w, dict):
                arch_w["worktree_path"] = ""
                arch_w["work_dir"] = fallback_work_dir
                if deleted_branch:
                    arch_w["branch"] = ""
                arch_w["updated_at"] = now_str
                core.save_workers_archive(state_dir, cid, arch_map)
        c_obj["updated_at"] = now_str

    core.update_state(state_dir, _commit_cleanup)

    out_cwt: Dict[str, Any] = {
        "ok": True,
        "worker_id": worker_id,
        "removed_worktree": wt_path,
        "deleted_branch": deleted_branch,
    }
    if branch_delete_warning:
        out_cwt["branch_delete_warning"] = branch_delete_warning
    lines_cwt = [f"已清理独立分支目录：{wt_path}"]
    if deleted_branch:
        lines_cwt.append(f"已同时删除关联分支：{deleted_branch}")
    elif branch_delete_warning:
        lines_cwt.append(f"告警：{branch_delete_warning}")
    _print_output(out_cwt, args.json, lines_cwt)
    return 0


def cmd_clear_unread(args: argparse.Namespace) -> int:
    state_dir = core.get_state_dir(args.state_dir or None)
    _, cid, comp = _ensure_company(state_dir, args.company_id, include_archived=True)
    if not comp:
        _print_output({"ok": False, "error": "未找到活跃项目"}, args.json)
        return 1

    workers = comp.get("workers") or {}
    worker_id = str(getattr(args, "worker_id", "") or "").strip()
    clear_all = bool(getattr(args, "all", False) or not worker_id)
    if not clear_all:
        if not isinstance(workers.get(worker_id), dict):
            _print_output({"ok": False, "error": f"员工 `{worker_id}` 不存在"}, args.json)
            return 1
        target_items = [(worker_id, workers[worker_id])]
    else:
        target_items = [(wid, w) for wid, w in workers.items() if isinstance(w, dict)]

    traj_res = core.fetch_all_trajectory_summaries()
    if not traj_res.get("ok"):
        _print_output(
            {"ok": False, "error": f"读取会话轨迹摘要失败: {traj_res.get('error', 'unknown error')}"},
            args.json,
        )
        return 1
    summaries = traj_res.get("summaries") or {}

    cleared: List[Dict[str, Any]] = []
    already_read: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []
    ledger_updates: Dict[str, Dict[str, str]] = {}

    for wid, w in target_items:
        w_status = str(w.get("status") or "").strip()
        conv_id = str(w.get("conversation_id") or "").strip()
        if w_status not in ("idle", "archived"):
            skipped.append({"worker_id": wid, "conversation_id": conv_id, "reason": f"status:{w_status or 'unknown'}"})
            continue
        is_blk, blk_reason = _is_worker_blocked_or_waiting(w)
        if is_blk:
            skipped.append({"worker_id": wid, "conversation_id": conv_id, "reason": blk_reason})
            continue
        if not conv_id:
            skipped.append({"worker_id": wid, "conversation_id": "", "reason": "empty_conversation_id"})
            continue

        # 先检查当前主对话，再检查已轮岗历史对话（仅处理 IDLE 且确实未读的会话）
        summary = summaries.get(conv_id)
        if not isinstance(summary, dict):
            skipped.append({"worker_id": wid, "conversation_id": conv_id, "reason": "trajectory_not_found"})
        else:
            info = core.extract_trajectory_unread_info(summary)
            if not info["is_idle"]:
                skipped.append({"worker_id": wid, "conversation_id": conv_id, "reason": f"not_idle:{info['status'] or 'UNKNOWN'}"})
            elif not info["needs_mark_read"]:
                already_read.append({"worker_id": wid, "conversation_id": conv_id})
            else:
                mr = core.mark_conversation_read(conv_id, last_modified_time=info["last_modified_time"])
                if mr.get("ok"):
                    cleared.append({
                        "worker_id": wid,
                        "conversation_id": conv_id,
                        "last_user_view_time": mr.get("last_user_view_time", ""),
                    })
                    ledger_updates[wid] = {
                        "conv_id": conv_id,
                        "at": core.now_iso(),
                        "last_modified_time": info["last_modified_time"],
                    }
                else:
                    errors.append({
                        "worker_id": wid,
                        "conversation_id": conv_id,
                        "error": str(mr.get("error") or "rpc_failed"),
                    })

        # 顺便清理该已完工/已归档员工 history 中遗留的空闲未读老对话
        for h in (w.get("history") or []):
            if not isinstance(h, dict):
                continue
            h_cid = str(h.get("conversation_id") or "").strip()
            if not h_cid or h_cid == conv_id:
                continue
            h_sum = summaries.get(h_cid)
            if not isinstance(h_sum, dict):
                continue
            h_info = core.extract_trajectory_unread_info(h_sum)
            if not h_info["is_idle"] or not h_info["needs_mark_read"]:
                continue
            h_mr = core.mark_conversation_read(h_cid, last_modified_time=h_info["last_modified_time"])
            if h_mr.get("ok"):
                cleared.append({
                    "worker_id": wid,
                    "conversation_id": h_cid,
                    "history": True,
                    "last_user_view_time": h_mr.get("last_user_view_time", ""),
                })
            else:
                errors.append({
                    "worker_id": wid,
                    "conversation_id": h_cid,
                    "history": True,
                    "error": str(h_mr.get("error") or "rpc_failed"),
                })

    if ledger_updates:
        def _commit_cleared(st: Dict[str, Any]) -> None:
            c_obj = (st.get("companies") or {}).get(cid)
            if not isinstance(c_obj, dict):
                return
            c_workers = c_obj.get("workers") or {}
            arch_map: Optional[Dict[str, Any]] = None
            arch_dirty = False
            for w_id, upd in ledger_updates.items():
                cur_w = c_workers.get(w_id)
                if not isinstance(cur_w, dict):
                    if arch_map is None:
                        arch_map = core.load_workers_archive(state_dir, cid, strict=True)
                    arch_w = arch_map.get(w_id)
                    if isinstance(arch_w, dict) and str(arch_w.get("conversation_id") or "").strip() == upd["conv_id"]:
                        arch_w["last_marked_read_at"] = upd["at"]
                        if upd["last_modified_time"]:
                            arch_w["last_marked_read_modified_time"] = upd["last_modified_time"]
                        arch_dirty = True
                    continue
                if str(cur_w.get("conversation_id") or "").strip() != upd["conv_id"]:
                    continue
                cur_w["last_marked_read_at"] = upd["at"]
                if upd["last_modified_time"]:
                    cur_w["last_marked_read_modified_time"] = upd["last_modified_time"]
            if arch_dirty and arch_map is not None:
                core.save_workers_archive(state_dir, cid, arch_map)

        core.update_state(state_dir, _commit_cleared)

    out = {
        "ok": True,
        "company_id": cid,
        "cleared_count": len(cleared),
        "already_read_count": len(already_read),
        "skipped_count": len(skipped),
        "error_count": len(errors),
        "cleared": cleared,
        "already_read": already_read,
        "skipped": skipped,
        "errors": errors,
    }
    lines = [
        f"未读小蓝点清理完成：已消除 {len(cleared)} 个（原已读 {len(already_read)} 个，跳过 {len(skipped)} 个"
        + (f"，失败 {len(errors)} 个" if errors else "")
        + "）。"
    ]
    _print_output(out, args.json, lines)
    return 0


def cmd_cleanup_handoffs(args: argparse.Namespace) -> int:
    state_dir = core.get_state_dir(args.state_dir or None)
    all_companies = bool(getattr(args, "all_companies", False))
    dry_run = bool(getattr(args, "dry_run", False))

    state = core.load_state(state_dir)
    all_comp_map = state.get("companies") or {}
    # 全局保护集合：绝不归档任何已登记项目的当前活跃控制台对话
    active_ceo_ids = {
        str(c_obj.get("ceo_conversation_id") or "").strip()
        for c_obj in all_comp_map.values()
        if isinstance(c_obj, dict) and str(c_obj.get("ceo_conversation_id") or "").strip()
    }

    targets: List[Tuple[str, Dict[str, Any]]] = []
    if all_companies:
        for c_id, c_obj in all_comp_map.items():
            if isinstance(c_obj, dict):
                targets.append((c_id, c_obj))
        scope_label = "all_companies"
    else:
        _, cid, comp = _ensure_company(state_dir, args.company_id)
        if not comp:
            _print_output({"ok": False, "error": "未找到活跃项目，请先运行 init"}, args.json)
            return 1
        targets.append((cid, comp))
        scope_label = cid

    traj_res = core.fetch_all_trajectory_summaries()
    summaries = traj_res.get("summaries") or {} if isinstance(traj_res, dict) and traj_res.get("ok") else {}
    unread_warning = ""
    if not (isinstance(traj_res, dict) and traj_res.get("ok")):
        err_t = str(traj_res.get("error") or "unknown") if isinstance(traj_res, dict) else "unexpected_response"
        unread_warning = f"读取轨迹摘要失败（仅跳过消蓝点，不影响补归档）: {err_t}"

    seen_conv_ids = set()
    cleaned: List[Dict[str, Any]] = []
    planned: List[Dict[str, Any]] = []
    already_clean: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []
    active_ceo_skipped_count = 0
    ledger_updates: Dict[str, Dict[str, Dict[str, Any]]] = {}

    for c_id, c_obj in targets:
        comp_name = str(c_obj.get("name") or c_id)
        for h in (c_obj.get("ceo_history") or []):
            if not isinstance(h, dict):
                continue
            h_cid = str(h.get("conversation_id") or "").strip()
            h_gen = h.get("generation", "?")
            if not h_cid:
                skipped.append({"company_id": c_id, "conversation_id": "", "generation": h_gen, "reason": "empty_conversation_id"})
                continue
            if h_cid in active_ceo_ids:
                active_ceo_skipped_count += 1
                skipped.append({"company_id": c_id, "conversation_id": h_cid, "generation": h_gen, "reason": "active_ceo"})
                continue
            if h_cid in seen_conv_ids:
                continue
            seen_conv_ids.add(h_cid)

            rpc_data = core.fetch_conversation_state(h_cid)
            if not isinstance(rpc_data, dict) or "error" in rpc_data:
                err_s = str(rpc_data.get("error") or "rpc_failed") if isinstance(rpc_data, dict) else "unexpected_response"
                skipped.append({"company_id": c_id, "conversation_id": h_cid, "generation": h_gen, "reason": f"fetch_failed:{err_s}"})
                continue
            conv_obj = core.extract_conversation_obj(rpc_data)
            if not conv_obj:
                skipped.append({"company_id": c_id, "conversation_id": h_cid, "generation": h_gen, "reason": "conversation_not_found"})
                continue

            ann = conv_obj.get("annotations") if isinstance(conv_obj.get("annotations"), dict) else {}
            cur_title = str(ann.get("title") or "").strip()
            stripped_title = core.strip_console_activity_badge(cur_title).strip()
            needs_strip_badge = bool(cur_title and stripped_title != cur_title)
            needs_archive = ann.get("archived") is not True
            needs_unpin = ann.get("pinned") is True
            # 若宿主侧已归档，但账本中明确记录 archived=False（如自归档瞬间被强杀未及回写），需幂等补标
            needs_ledger_backfill = (not needs_archive) and (h.get("archived") is False)

            h_sum = summaries.get(h_cid)
            needs_mark_read = False
            last_mod = ""
            if isinstance(h_sum, dict):
                u_info = core.extract_trajectory_unread_info(h_sum)
                if u_info["is_idle"] and u_info["needs_mark_read"]:
                    needs_mark_read = True
                    last_mod = u_info["last_modified_time"]

            if (
                not needs_archive
                and not needs_unpin
                and not needs_strip_badge
                and not needs_mark_read
                and not needs_ledger_backfill
            ):
                already_clean.append({"company_id": c_id, "conversation_id": h_cid, "generation": h_gen})
                continue

            planned_actions: List[str] = []
            if needs_unpin:
                planned_actions.append("unpin")
            if needs_archive:
                planned_actions.append("archive")
            if needs_strip_badge:
                planned_actions.append("strip_badge")
            if needs_mark_read:
                planned_actions.append("mark_read")
            if needs_ledger_backfill:
                planned_actions.append("backfill_archived")

            if dry_run:
                planned.append({
                    "company_id": c_id,
                    "conversation_id": h_cid,
                    "generation": h_gen,
                    "title": cur_title,
                    "actions": planned_actions,
                })
                continue

            item_archived = False
            item_unpinned = False
            item_stripped_badge = False
            item_marked_read = False
            item_err: List[str] = []

            if needs_archive or needs_unpin or needs_strip_badge:
                upd_kw: Dict[str, Any] = {}
                if needs_archive:
                    upd_kw["archived"] = True
                if needs_unpin:
                    upd_kw["pinned"] = False
                if not cur_title or "[已交班]" not in stripped_title:
                    upd_kw["title"] = _format_handed_off_title(comp_name, h_gen)
                elif needs_strip_badge:
                    upd_kw["title"] = stripped_title
                try:
                    upd_res = core.update_conversation_annotations(h_cid, **upd_kw)
                    if isinstance(upd_res, dict) and "error" not in upd_res:
                        item_archived = needs_archive
                        item_unpinned = needs_unpin
                        item_stripped_badge = needs_strip_badge
                    else:
                        err_u = str(upd_res.get("error") or "rpc_failed") if isinstance(upd_res, dict) else "unexpected_response"
                        item_err.append(f"archive_or_unpin:{err_u}")
                except Exception as exc:
                    item_err.append(f"archive_or_unpin:{type(exc).__name__}: {exc}")

            if needs_mark_read:
                try:
                    mr = core.mark_conversation_read(h_cid, last_modified_time=last_mod)
                    if isinstance(mr, dict) and mr.get("ok"):
                        item_marked_read = True
                    else:
                        err_m = str(mr.get("error") or "rpc_failed") if isinstance(mr, dict) else "unexpected_response"
                        item_err.append(f"mark_read:{err_m}")
                except Exception as exc:
                    item_err.append(f"mark_read:{type(exc).__name__}: {exc}")

            if item_archived or item_unpinned or item_stripped_badge or item_marked_read or needs_ledger_backfill:
                cleaned_entry: Dict[str, Any] = {
                    "company_id": c_id,
                    "conversation_id": h_cid,
                    "generation": h_gen,
                    "archived": item_archived or needs_ledger_backfill,
                    "unpinned": item_unpinned,
                    "marked_read": item_marked_read,
                }
                if item_stripped_badge:
                    cleaned_entry["stripped_badge"] = True
                if needs_ledger_backfill:
                    cleaned_entry["ledger_backfilled"] = True
                cleaned.append(cleaned_entry)
                now_ts = core.now_iso()
                rec = ledger_updates.setdefault(c_id, {}).setdefault(h_cid, {})
                if item_archived or needs_ledger_backfill:
                    rec["archived"] = True
                    rec["archived_at"] = now_ts
                if item_marked_read:
                    rec["marked_read"] = True
                    rec["marked_read_at"] = now_ts
            if item_err:
                errors.append({
                    "company_id": c_id,
                    "conversation_id": h_cid,
                    "generation": h_gen,
                    "error": "; ".join(item_err),
                })

    if not dry_run and ledger_updates:
        def _commit_cleanup_handoffs(st: Dict[str, Any]) -> None:
            comp_map = st.get("companies") or {}
            for c_id, cid_updates in ledger_updates.items():
                c_obj = comp_map.get(c_id)
                if not isinstance(c_obj, dict):
                    continue
                for h in (c_obj.get("ceo_history") or []):
                    if not isinstance(h, dict):
                        continue
                    h_cid = str(h.get("conversation_id") or "").strip()
                    upd = cid_updates.get(h_cid)
                    if upd:
                        h.update(upd)
                        if upd.get("archived") is True:
                            h["archive_backfilled"] = True

        core.update_state(state_dir, _commit_cleanup_handoffs)

    out: Dict[str, Any] = {
        "ok": True,
        "dry_run": dry_run,
        "scope": scope_label,
        "active_ceo_skipped_count": active_ceo_skipped_count,
        "cleaned_count": len(cleaned),
        "planned_count": len(planned),
        "already_clean_count": len(already_clean),
        "skipped_count": len(skipped),
        "error_count": len(errors),
        "cleaned": cleaned,
        "planned": planned,
        "already_clean": already_clean,
        "skipped": skipped,
        "errors": errors,
    }
    if unread_warning:
        out["unread_warning"] = unread_warning

    if dry_run:
        lines = [
            f"[演练] 历史旧控制台补清理扫描完成（范围={scope_label}）：计划处理 {len(planned)} 个"
            f"（已干净 {len(already_clean)} 个，跳过 {len(skipped)} 个，含保护活跃控制台 {active_ceo_skipped_count} 个）。"
        ]
    else:
        lines = [
            f"历史旧控制台补清理完成（范围={scope_label}）：已处理 {len(cleaned)} 个"
            f"（原已干净 {len(already_clean)} 个，跳过 {len(skipped)} 个，含保护活跃控制台 {active_ceo_skipped_count} 个"
            + (f"，失败 {len(errors)} 个" if errors else "")
            + "）。"
        ]
    if unread_warning:
        lines.append(f"告警：{unread_warning}")
    _print_output(out, args.json, lines)
    return 0


def cmd_archive_worker(args: argparse.Namespace) -> int:
    state_dir = core.get_state_dir(args.state_dir or None)
    _, cid, comp = _ensure_company(state_dir, args.company_id)
    if not comp:
        _print_output({"ok": False, "error": "未找到活跃项目"}, args.json)
        return 1

    worker_id = args.worker_id.strip()
    w = (comp.get("workers") or {}).get(worker_id)
    if not isinstance(w, dict):
        arch_workers = core.load_workers_archive(state_dir, cid)
        if isinstance(arch_workers.get(worker_id), dict):
            msg_already = f"员工 `{worker_id}` 已归档（位于冷档案）"
            _print_output({"ok": False, "already_archived": True, "error": msg_already}, args.json, [msg_already])
            return 1
        _print_output({"ok": False, "error": f"员工 `{worker_id}` 不存在"}, args.json)
        return 1

    force = bool(getattr(args, "force", False))
    if not force:
        blockers = core.get_worker_archive_blockers(comp, worker_id, w)
        if blockers:
            reasons_text = "；".join(b["reason"] for b in blockers)
            err_msg = f"拒绝归档员工 `{worker_id}`：{reasons_text}。确认强行归档请加 --force。"
            _print_output(
                {
                    "ok": False,
                    "worker_id": worker_id,
                    "blocked": True,
                    "blockers": blockers,
                    "error": err_msg,
                },
                args.json,
                [err_msg],
            )
            return 1

    conv_id = str(w.get("conversation_id") or "").strip()
    archived_conv = False
    marked_read = False
    mark_ts = ""
    mark_mod = ""
    orig_title = str(w.get("title") or worker_id)
    orig_conv_title = orig_title
    orig_tags = ["project-console", "worker", f"project:{cid}", f"role:{w.get('role') or 'worker'}"]
    if conv_id:
        try:
            pre_rpc = core.fetch_conversation_state(conv_id)
            pre_conv = core.extract_conversation_obj(pre_rpc)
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
            arch_res = core.update_conversation_annotations(
                conv_id,
                title=arch_title,
                archived=True,
                tags=["project-console", "worker-retired", f"project:{cid}"],
            )
        except Exception as exc:
            err_msg = f"归档员工 `{worker_id}` 对话失败（账本保持未归档以防状态分裂）: {type(exc).__name__}: {exc}"
            _print_output(
                {"ok": False, "worker_id": worker_id, "archived_conversation": False, "error": err_msg},
                args.json,
                [err_msg],
            )
            return 1
        if not isinstance(arch_res, dict) or "error" in arch_res:
            err_raw = str(arch_res.get("error") or "rpc_failed") if isinstance(arch_res, dict) else "unexpected_response"
            err_msg = f"归档员工 `{worker_id}` 对话失败（账本保持未归档以防状态分裂）: {err_raw}"
            _print_output(
                {"ok": False, "worker_id": worker_id, "archived_conversation": False, "error": err_msg},
                args.json,
                [err_msg],
            )
            return 1
        archived_conv = True
        mr = _try_mark_conversation_read(conv_id, w=w, check_blocking=True, allow_already_read_skip=False)
        if mr.get("ok") and not mr.get("skipped"):
            marked_read = True
            mark_ts = core.now_iso()
            mark_mod = str(mr.get("last_modified_time") or "")

    now_str = core.now_iso()

    def _commit_archive(st: Dict[str, Any]) -> Tuple[bool, str, List[Dict[str, str]]]:
        c_obj = (st.get("companies") or {}).get(cid)
        if not isinstance(c_obj, dict):
            return False, "company_missing", []
        cur_w = (c_obj.get("workers") or {}).get(worker_id)
        if not isinstance(cur_w, dict):
            return False, "worker_missing", []
        if str(cur_w.get("conversation_id") or "").strip() != conv_id:
            return False, "conversation_changed", []
        if not force:
            post_blockers = core.get_worker_archive_blockers(c_obj, worker_id, cur_w)
            if post_blockers:
                return False, "; ".join(b["reason"] for b in post_blockers), post_blockers
        core.release_worker_locks(c_obj, worker_id)
        cur_w["status"] = "archived"
        cur_w["archived_at"] = now_str
        cur_w["archive_reason"] = "manual_force" if force else "manual"
        if marked_read:
            cur_w["last_marked_read_at"] = mark_ts
            if mark_mod:
                cur_w["last_marked_read_modified_time"] = mark_mod
        cur_w["updated_at"] = now_str
        c_obj["updated_at"] = now_str
        return True, "ok", []

    _, (committed, commit_reason, commit_blockers) = core.update_state(state_dir, _commit_archive)
    if not committed:
        rollback_attempted = False
        rollback_ok = False
        rollback_err = ""
        if archived_conv and conv_id:
            rollback_attempted = True
            try:
                rb_res = core.update_conversation_annotations(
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
        rb_note = ""
        if rollback_attempted:
            rb_note = "已反向恢复原对话状态。" if rollback_ok else f"反向恢复原对话失败: {rollback_err}"
            print(f"[project-console] 归档竞态冲突：{worker_id}（{conv_id}）{rb_note}", file=sys.stderr)
        if commit_reason == "conversation_changed":
            err_msg = f"归档员工 `{worker_id}` 已中止：归档期间该员工已切换为新对话，账本保持未归档且未释放写锁。"
        elif commit_blockers:
            err_msg = f"归档员工 `{worker_id}` 已中止（状态变化命中门禁）：{commit_reason}。账本保持未归档且未释放写锁。"
        else:
            err_msg = f"归档员工 `{worker_id}` 已中止：{commit_reason}。"
        if rb_note:
            err_msg += rb_note
        fail_out: Dict[str, Any] = {
            "ok": False,
            "worker_id": worker_id,
            "conflict": True,
            "reason": commit_reason,
            "blockers": commit_blockers,
            "archived_conversation": archived_conv,
            "rollback_attempted": rollback_attempted,
            "rollback_ok": rollback_ok,
            "error": err_msg,
        }
        if rollback_err:
            fail_out["rollback_error"] = rollback_err
        _print_output(fail_out, args.json, [err_msg])
        return 1
    core.sync_console_activity_badge(state_dir, cid)

    arch_msg = f"员工 `{worker_id}` 已归档并释放相关写锁" + ("，并已自动标为已读。" if marked_read else "。")
    _print_output(
        {
            "ok": True,
            "worker_id": worker_id,
            "archived_conversation": archived_conv,
            "marked_read": marked_read,
            "forced": force,
            "archived_at": now_str,
        },
        args.json,
        [arch_msg],
    )
    return 0


def cmd_cleanup_workers(args: argparse.Namespace) -> int:
    state_dir = core.get_state_dir(args.state_dir or None)
    all_companies = bool(getattr(args, "all_companies", False))
    dry_run = bool(getattr(args, "dry_run", False))
    idle_hours = float(getattr(args, "idle_hours", core.DEFAULT_IDLE_ARCHIVE_HOURS))
    high_water_pct = float(getattr(args, "high_water_pct", core.DEFAULT_HIGH_WATER_ARCHIVE_PCT))
    max_idle_keep = int(getattr(args, "max_idle_keep", core.DEFAULT_MAX_IDLE_KEEP))
    explicit_cid = str(getattr(args, "company_id", "") or "").strip()

    if all_companies and explicit_cid:
        _print_output({"ok": False, "error": "--all-companies 与 --company-id 不能同时指定"}, args.json)
        return 1

    targets: List[Tuple[str, str]] = []
    if all_companies:
        state = core.load_state(state_dir, include_archived=False)
        for c_id, c_obj in (state.get("companies") or {}).items():
            if isinstance(c_obj, dict):
                targets.append((c_id, str(c_obj.get("name") or c_id)))
        scope_label = "all-companies"
    else:
        _, cid, comp = _ensure_company(state_dir, args.company_id)
        if not comp:
            _print_output({"ok": False, "error": "未找到活跃项目，请先运行 init"}, args.json)
            return 1
        targets.append((cid, str(comp.get("name") or cid)))
        scope_label = cid

    summaries: Optional[Dict[str, Any]] = None
    if not dry_run and targets:
        try:
            traj_res = core.fetch_all_trajectory_summaries()
            if isinstance(traj_res, dict) and traj_res.get("ok"):
                summaries = traj_res.get("summaries") or {}
        except Exception:
            summaries = None

    planned: List[Dict[str, Any]] = []
    archived: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []
    total_kept_idle = 0

    for c_id, _ in targets:
        res = core.auto_archive_company_workers(
            state_dir=state_dir,
            company_id=c_id,
            idle_hours=idle_hours,
            high_water_pct=high_water_pct,
            max_idle_keep=max_idle_keep,
            dry_run=dry_run,
            summaries=summaries,
        )
        planned.extend(res.get("planned") or [])
        archived.extend(res.get("archived") or [])
        skipped.extend({"company_id": c_id, **s} for s in (res.get("skipped") or []))
        errors.extend(res.get("errors") or [])
        total_kept_idle += int(res.get("kept_idle_count") or 0)

    out: Dict[str, Any] = {
        "ok": True,
        "dry_run": dry_run,
        "scope": scope_label,
        "thresholds": {
            "idle_hours": idle_hours,
            "high_water_pct": high_water_pct,
            "max_idle_keep": max_idle_keep,
        },
        "planned_count": len(planned),
        "archived_count": len(archived),
        "skipped_count": len(skipped),
        "error_count": len(errors),
        "kept_idle_count": total_kept_idle,
        "planned": planned,
        "archived": archived,
        "skipped": skipped,
        "errors": errors,
    }
    if dry_run:
        lines = [
            f"[演练] 闲置员工批量清理预览（范围={scope_label} | 阈值：idle>={idle_hours}h / 水位>={high_water_pct}% / 上限={max_idle_keep}）："
            f"拟归档 {len(planned)} 名，保留安全空闲 {total_kept_idle} 名，门禁跳过 {len(skipped)} 名。"
        ]
        for item in planned:
            lines.append(f"  - [{item.get('company_id')}] `{item.get('worker_id')}` -> {item.get('reason')}")
    else:
        lines = [
            f"闲置员工批量清理完成（范围={scope_label} | 阈值：idle>={idle_hours}h / 水位>={high_water_pct}% / 上限={max_idle_keep}）："
            f"已归档 {len(archived)} 名，保留安全空闲 {total_kept_idle} 名，门禁跳过 {len(skipped)} 名"
            + (f"，失败 {len(errors)} 名" if errors else "")
            + "。"
        ]
        for item in archived:
            lines.append(f"  - [{item.get('company_id')}] `{item.get('worker_id')}` ({item.get('reason')})")
        for err in errors:
            lines.append(f"  - [失败] [{err.get('company_id')}] `{err.get('worker_id')}`: {err.get('error')}")
    _print_output(out, args.json, lines)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="项目控制台 (Project Console) 主控 CLI")
    parser.add_argument("--state-dir", default="", help="状态目录覆盖")
    parser.add_argument("--company-id", default="", help="项目 ID（默认自动匹配当前控制台对话）")
    parser.add_argument("--json", action="store_true", help="输出 JSON 格式")

    # 允许全局参数同时放在子命令之前或之后（SUPPRESS 避免未显式传入时覆盖前置参数）
    sub_common = argparse.ArgumentParser(add_help=False)
    sub_common.add_argument("--state-dir", default=argparse.SUPPRESS, help="状态目录覆盖")
    sub_common.add_argument("--company-id", default=argparse.SUPPRESS, help="项目 ID（默认自动匹配当前控制台对话）")
    sub_common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="输出 JSON 格式")

    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", parents=[sub_common], help="初始化并绑定当前对话为项目控制台")
    p_init.add_argument("--name", default="", help="项目名称")
    p_init.add_argument("--workspace", default="", help="主项目目录")
    p_init.add_argument("--ceo-id", default="", help="显式指定控制台对话 ID")
    p_init.add_argument("--project-id", default="", help="显式指定 Antigravity projectId")
    p_init.add_argument("--pin", action="store_true", help="自动置顶并重命名当前控制台对话")
    p_init.set_defaults(func=cmd_init)

    p_board = sub.add_parser("board", parents=[sub_common], help="查看项目控制台全局看板")
    p_board.add_argument("--include-archived", action="store_true")
    p_board.add_argument("--include-idle", action="store_true", help="展开已验收空闲员工的完整多行详情")
    p_board.set_defaults(func=cmd_board)

    p_hire = sub.add_parser("hire", parents=[sub_common], help="招聘并创建新员工对话")
    p_hire.add_argument("--worker-id", required=True)
    p_hire.add_argument("--role", default="worker")
    p_hire.add_argument("--display-role", default="")
    p_hire.add_argument("--mode", choices=("readonly", "write-shared", "worktree"), default="readonly")
    p_hire.add_argument("--workspace", default="")
    p_hire.add_argument("--branch", default="")
    p_hire.add_argument("--task-title", default="")
    p_hire.add_argument("--prompt", default=None)
    p_hire.add_argument("--prompt-file", default=None)
    p_hire.add_argument("--model", "--worker-model", dest="model", default=None, help="指定员工模型（默认禁用 Carbon、最高满配封顶 Gemini Neon (High)；常规角色默认 Gemini Helium (High)，reviewer/architect 保底 Gemini Neon (High)，支持 neon-high / helium-high / inherit）")
    p_hire.add_argument("--model-from-ceo", dest="model_from_ceo", action="store_true", default=False, help="向后兼容：等价于 --model inherit")
    p_hire.add_argument("--no-model-from-ceo", dest="model_from_ceo", action="store_false")
    p_hire.add_argument("--replace", action="store_true")
    p_hire.set_defaults(func=cmd_hire)

    p_disp = sub.add_parser("dispatch", parents=[sub_common], help="向已有员工续派任务或打回返工")
    p_disp.add_argument("--worker-id", required=True)
    p_disp.add_argument("--task-title", default="")
    p_disp.add_argument("--prompt", default=None)
    p_disp.add_argument("--prompt-file", default=None)
    p_disp.add_argument("--model", "--worker-model", dest="model", default=None, help="可选覆盖员工本次续派模型（传 inherit 继承控制台）")
    p_disp.add_argument("--rework", action="store_true")
    p_disp.add_argument("--force", action="store_true")
    p_disp.set_defaults(func=cmd_dispatch)

    p_chk = sub.add_parser("check", parents=[sub_common], help="查看单个或全部非归档员工详情、最新回复与健康度")
    chk_group = p_chk.add_mutually_exclusive_group()
    chk_group.add_argument("--worker-id", default="", help="指定单个员工 ID")
    chk_group.add_argument("--all", action="store_true", help="批量查看全部非归档员工（默认）")
    p_chk.add_argument("--full-reply", action="store_true", help="将回复上限从 1200 字放宽至 4000 字")
    p_chk.add_argument("--max-chars", type=int, default=0, help="显式指定回复末尾最大字符数（0 为按默认/full-reply）")
    p_chk.add_argument("--include-idle", action="store_true", help="在 --all 文本模式下展开已验收空闲员工详情")
    p_chk.set_defaults(func=cmd_check)

    p_aud = sub.add_parser("audit", parents=[sub_common], help="对员工工作区做脏区隔离 Git 验收审计")
    p_aud.add_argument("--worker-id", required=True)
    p_aud.add_argument("--accept", action="store_true")
    p_aud.add_argument("--release-lock", action="store_true")
    p_aud.add_argument("--full-diff", action="store_true", help="显式输出全仓 diff_stat 与全部历史脏文件")
    p_aud.set_defaults(func=cmd_audit)

    p_rot = sub.add_parser("rotate-worker", parents=[sub_common], help="员工高水位透明轮岗")
    p_rot.add_argument("--worker-id", required=True)
    p_rot.add_argument("--task-title", default="")
    p_rot.add_argument("--handoff", default=None)
    p_rot.add_argument("--handoff-file", default=None)
    p_rot.add_argument("--model", "--worker-model", dest="model", default=None, help="可选指定接班员工模型（默认继承老员工或 Gemini Helium (High)，传 inherit 继承控制台）")
    p_rot.add_argument("--archive-old", dest="archive_old", action="store_true", default=True)
    p_rot.add_argument("--no-archive-old", dest="archive_old", action="store_false")
    p_rot.set_defaults(func=cmd_rotate_worker)

    p_hceo = sub.add_parser("handoff-ceo", parents=[sub_common], help="项目控制台自动置顶交班")
    p_hceo.add_argument("--summary", default=None)
    p_hceo.add_argument("--summary-file", default=None)
    p_hceo.add_argument("--title", default="", help="可选覆盖标题（默认硬锁统一格式“[项目控制台] 项目名 #N”；未加 --allow-custom-title 时非标标题会被自动忽略，防止旧会话破坏对齐）")
    p_hceo.add_argument("--allow-custom-title", action="store_true", help="显式允许使用自定义 --title 覆盖统一标准标题“[项目控制台] 项目名 #N”")
    p_hceo.add_argument("--model", default=None, help="可选切换新控制台单模型（如 helium-high / neon-high，或 recommended 按最新建议自动切换；默认禁用 Carbon、最高封顶 Gemini Neon (High)，不传则 100%% 保留原模型）")
    p_hceo.add_argument("--apply-advice", action="store_true", help="等价于 --model recommended，按当前升降级建议一键切换")
    p_hceo.add_argument("--archive-old", dest="archive_old", action="store_true", default=True, help="交班后自动归档旧控制台（默认开启）")
    p_hceo.add_argument("--no-archive-old", dest="archive_old", action="store_false", help="跳过旧控制台自动归档")
    p_hceo.add_argument("--dry-run", action="store_true")
    p_hceo.set_defaults(func=cmd_handoff_ceo)

    p_ch = sub.add_parser("cleanup-handoffs", parents=[sub_common], help="批量补归档历史已交班且未归档的旧控制台并消蓝点")
    p_ch.add_argument("--all-companies", action="store_true", help="扫描并清理全部已登记项目（默认仅当前/指定项目）")
    p_ch.add_argument("--dry-run", action="store_true", help="仅预览计划动作，不执行任何归档或修改")
    p_ch.set_defaults(func=cmd_cleanup_handoffs)

    p_ma = sub.add_parser("model-advice", parents=[sub_common], help="评估控制台大脑模型升降级建议与 ROI 自动切模判定（纯本地 0 Token）")
    p_ma.add_argument("--all-companies", action="store_true", help="汇总评估全部已登记项目")
    p_ma.add_argument("--dismiss", action="store_true", help="记录暂不切换，冷却 6 轮内看板不再重复提示降级")
    p_ma.set_defaults(func=cmd_model_advice)

    p_as = sub.add_parser("auto-switch", parents=[sub_common], help="按 ROI 防横跳门控一键自检并自动置顶切模（未达标则 0 副作用静默返回）")
    p_as.add_argument("--summary", default=None, help="可选定制交班摘要（省略则自动合成精简摘要）")
    p_as.add_argument("--summary-file", default=None, help="可选定制交班摘要文件")
    p_as.add_argument("--title", default="", help="可选覆盖标题（默认硬锁统一格式“[项目控制台] 项目名 #N”；未加 --allow-custom-title 时非标标题会被自动忽略，防止旧会话破坏对齐）")
    p_as.add_argument("--allow-custom-title", action="store_true", help="显式允许使用自定义 --title 覆盖统一标准标题“[项目控制台] 项目名 #N”")
    p_as.add_argument("--dry-run", action="store_true", help="仅演练判定与摘要，不实际创建新窗口")
    p_as.set_defaults(func=cmd_auto_switch)

    p_cal = sub.add_parser("calibrate", parents=[sub_common], help="纯本地只读历史校准（生成匿名预设）")
    p_cal.add_argument("--max-conversations", type=int, default=100)
    p_cal.set_defaults(func=cmd_calibrate)

    p_evo = sub.add_parser("evolve", parents=[sub_common], help="纯只读增量自迭代体检")
    p_evo.add_argument("--all", action="store_true")
    p_evo.add_argument("--max-conversations", type=int, default=30)
    p_evo.add_argument("--mark-reviewed", action="store_true")
    p_evo.set_defaults(func=cmd_evolve)

    p_ws = sub.add_parser("watch-start", parents=[sub_common], help="启动零轮询后台守护进程")
    p_ws.add_argument("--interval", type=int, default=15)
    p_ws.add_argument("--idle-exit-minutes", type=int, default=30)
    p_ws.add_argument("--stall-minutes", type=int, default=5)
    p_ws.add_argument("--debounce-seconds", type=int, default=45, help="多路完工合并冷却窗口秒数（默认 45，设为 0 关闭）")
    p_ws.set_defaults(func=cmd_watch_start)

    p_wst = sub.add_parser("watch-stop", parents=[sub_common], help="停止零轮询后台守护进程")
    p_wst.set_defaults(func=cmd_watch_stop)

    p_wstat = sub.add_parser("watch-status", parents=[sub_common], help="查看零轮询后台守护进程状态")
    p_wstat.set_defaults(func=cmd_watch_status)

    p_rep = sub.add_parser("report-done", parents=[sub_common], help="供员工主动回报完工或阻塞")
    p_rep.add_argument("--worker-id", required=True)
    p_rep.add_argument("--status", choices=("done", "blocked"), default="done")
    p_rep.add_argument("--summary", default=None, help="简短结果摘要（避免嵌套中英文引号；含引号或较长时推荐 --summary-file）")
    p_rep.add_argument("--summary-file", default=None, help="推荐：UTF-8 摘要文件路径，避免 PowerShell 引号解析裂解")
    p_rep.set_defaults(func=cmd_report_done)

    p_cwt = sub.add_parser("cleanup-worktree", parents=[sub_common], help="安全移除员工关联的 git worktree")
    p_cwt.add_argument("--worker-id", required=True)
    p_cwt.add_argument("--force", action="store_true")
    p_cwt.add_argument("--delete-branch", action="store_true", help="同时删除员工关联的 Git 分支")
    p_cwt.set_defaults(func=cmd_cleanup_worktree)

    p_arch = sub.add_parser("archive-worker", parents=[sub_common], help="安全归档不再需要的员工（支持 4 道安全门禁，--force 强行越过）")
    p_arch.add_argument("--worker-id", required=True)
    p_arch.add_argument("--force", action="store_true", help="强制越过 4 道安全门禁并同步释放写锁")
    p_arch.set_defaults(func=cmd_archive_worker)

    p_cw = sub.add_parser("cleanup-workers", parents=[sub_common], help="批量安全清理闲置超期/高水位/超上限的 idle 员工")
    p_cw.add_argument("--all-companies", action="store_true", help="扫描并清理全部已登记项目")
    p_cw.add_argument("--idle-hours", type=float, default=core.DEFAULT_IDLE_ARCHIVE_HOURS, help=f"闲置超期归档阈值（小时，默认 {core.DEFAULT_IDLE_ARCHIVE_HOURS}）")
    p_cw.add_argument("--high-water-pct", type=float, default=core.DEFAULT_HIGH_WATER_ARCHIVE_PCT, help=f"高水位必退阈值（百分比，默认 {core.DEFAULT_HIGH_WATER_ARCHIVE_PCT}）")
    p_cw.add_argument("--max-idle-keep", type=int, default=core.DEFAULT_MAX_IDLE_KEEP, help=f"单项目保留安全 idle 员工上限（默认 {core.DEFAULT_MAX_IDLE_KEEP}）")
    p_cw.add_argument("--dry-run", action="store_true", help="仅预览拟归档名单与原因，不写盘不调 RPC")
    p_cw.set_defaults(func=cmd_cleanup_workers)

    p_cu = sub.add_parser("clear-unread", parents=[sub_common], help="清理已完工且空闲员工的未读小蓝点")
    cu_group = p_cu.add_mutually_exclusive_group()
    cu_group.add_argument("--worker-id", default="", help="指定单个员工 ID")
    cu_group.add_argument("--all", action="store_true", help="清理全部已验收/已归档且空闲员工（默认）")
    p_cu.set_defaults(func=cmd_clear_unread)

    return parser


def main() -> int:
    core.configure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args()
    try:
        return int(args.func(args))
    except (OSError, TimeoutError, json.JSONDecodeError) as exc:
        _print_output(
            {"ok": False, "error": f"{type(exc).__name__}: {exc}"},
            bool(getattr(args, "json", False)),
            [f"执行失败（{type(exc).__name__}）：{exc}"],
        )
        return 1
    except (FileNotFoundError, core.CompanyNotFoundError, ValueError) as exc:
        _print_output({"ok": False, "error": str(exc)}, bool(getattr(args, "json", False)))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
