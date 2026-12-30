#!/usr/bin/env python3
"""项目控制台 (Project Console) 本地 RPC 通信、模型解析与双模型/单模型配置构造模块。"""

import copy
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from console_state import (
    count_console_activity_workers,
    format_console_activity_title,
    format_console_title,
    get_current_project_id,
    load_state,
    now_iso,
    resolve_company,
    strip_console_activity_badge,
    truncate_text,
    update_state,
)


DEFAULT_WORKER_MODEL = "gemini-helium-high"
DEFAULT_WORKER_MODEL_ENUM = "MODEL_PLACEHOLDER_M556"
DEFAULT_WORKER_MODEL_LABEL = "Gemini Helium (High)"

HIGH_TIER_WORKER_ROLES = frozenset({"reviewer", "architect"})
HIGH_TIER_WORKER_MODEL = "gemini-4-neon-high"
HIGH_TIER_WORKER_MODEL_ENUM = "MODEL_PLACEHOLDER_M532"
HIGH_TIER_WORKER_MODEL_LABEL = "Gemini Neon (High)"

CARBON_CAP_MODEL = HIGH_TIER_WORKER_MODEL
CARBON_CAP_MODEL_ENUM = HIGH_TIER_WORKER_MODEL_ENUM
CARBON_CAP_MODEL_LABEL = HIGH_TIER_WORKER_MODEL_LABEL

MODEL_TIER_RANK: Dict[str, int] = {
    "hydrogen": 1,
    "helium": 2,
    "neon": 3,
    "carbon": 4,
}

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
        "aliases": ("carbon", "carbon-high", "gemini-carbon-high", "gemini-4-carbon-high"),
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


def _resolve_hook(name: str, local_func: Any) -> Any:
    """兼容 mock.patch('console_core.xxx') / mock.patch.object(core, 'xxx')，同时支持子模块独立导入与直接 patch。"""
    core_mod = sys.modules.get("console_core")
    if core_mod is not None:
        attr = getattr(core_mod, name, None)
        orig = _ORIG_HOOKS.get(name)
        if attr is not None and attr is not orig:
            return attr
    return local_func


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
    fn = _resolve_hook("call_conversation_service", call_conversation_service)
    return fn("GetConversation", {"conversationId": conv_id}, timeout=8)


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
    fn = _resolve_hook("call_conversation_service", call_conversation_service)
    return fn(
        "UpdateConversation",
        {"conversationId": conv_id, "annotations": annotations},
        timeout=10,
    )


def _parse_rfc3339_utc(ts: str) -> Optional[datetime]:
    """安全解析 RFC3339 UTC 时间戳（兼容纳秒精度 9 位小数），失败返回 None。"""
    raw = str(ts or "").strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    m = re.match(r"^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})(?:\.(\d+))?(.*)$", raw)
    if not m:
        return None
    head, frac, tz_part = m.group(1), m.group(2) or "", m.group(3) or ""
    if frac:
        frac_us = (frac + "000000")[:6]
        normalized = f"{head}.{frac_us}{tz_part}"
    else:
        normalized = f"{head}{tz_part}"
    try:
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _format_rfc3339_ms_utc(dt: datetime) -> str:
    """格式化为标准 RFC3339 UTC 毫秒时间戳（...Z），与宿主已读时间格式一致。"""
    utc_dt = dt.astimezone(timezone.utc) if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc_dt.microsecond // 1000:03d}Z"


def compute_last_user_view_time(
    last_modified_time: str = "",
    now_dt: Optional[datetime] = None,
) -> str:
    """计算已读时间：max(now_utc, lastModifiedTime + 1s)，输出 RFC3339 UTC 毫秒格式。"""
    if now_dt is None:
        base_now = datetime.now(timezone.utc)
    elif now_dt.tzinfo is None:
        base_now = now_dt.replace(tzinfo=timezone.utc)
    else:
        base_now = now_dt.astimezone(timezone.utc)
    mod_dt = _parse_rfc3339_utc(last_modified_time)
    target = max(base_now, mod_dt + timedelta(seconds=1)) if mod_dt is not None else base_now
    return _format_rfc3339_ms_utc(target)


def fetch_all_trajectory_summaries(timeout: int = 10) -> Dict[str, Any]:
    """调用 GetAllCascadeTrajectories 获取所有会话轨迹摘要（含 lastModifiedTime 与已读标记）。"""
    ls_fn = _resolve_hook("call_language_server_service", call_language_server_service)
    try:
        resp = ls_fn("GetAllCascadeTrajectories", {}, timeout=timeout)
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "summaries": {}}
    if not isinstance(resp, dict) or "error" in resp:
        err = str(resp.get("error") or "unexpected response") if isinstance(resp, dict) else "unexpected response"
        return {"ok": False, "error": err, "summaries": {}}
    summaries = resp.get("trajectorySummaries")
    if not isinstance(summaries, dict):
        summaries = {}
    return {"ok": True, "summaries": summaries}


def extract_trajectory_unread_info(summary: Dict[str, Any]) -> Dict[str, Any]:
    """从 GetAllCascadeTrajectories 单条摘要提取运行态与未读小蓝点判定信息。"""
    if not isinstance(summary, dict):
        return {
            "status": "",
            "is_idle": False,
            "last_modified_time": "",
            "last_user_view_time": "",
            "marked_as_unread": False,
            "needs_mark_read": False,
        }
    status = str(summary.get("status") or "").strip()
    ann = summary.get("annotations") if isinstance(summary.get("annotations"), dict) else {}
    last_mod = str(summary.get("lastModifiedTime") or "").strip()
    last_view = str(ann.get("lastUserViewTime") or "").strip()
    marked_unread = bool(ann.get("markedAsUnread") is True)

    needs_mark_read = False
    if marked_unread:
        needs_mark_read = True
    elif last_mod:
        mod_dt = _parse_rfc3339_utc(last_mod)
        view_dt = _parse_rfc3339_utc(last_view)
        if mod_dt is not None:
            needs_mark_read = (view_dt is None) or (mod_dt > view_dt)
        elif not last_view:
            needs_mark_read = True

    return {
        "status": status,
        "is_idle": status == "CASCADE_RUN_STATUS_IDLE",
        "last_modified_time": last_mod,
        "last_user_view_time": last_view,
        "marked_as_unread": marked_unread,
        "needs_mark_read": needs_mark_read,
    }


def mark_conversation_read(
    cascade_id: str,
    *,
    last_modified_time: str = "",
    timeout: int = 10,
    now_dt: Optional[datetime] = None,
) -> Dict[str, Any]:
    """温和调用 UpdateConversationAnnotations 合并写入已读时间并清除 markedAsUnread。"""
    cid = str(cascade_id or "").strip()
    if not cid:
        return {"ok": False, "error": "empty conversation_id"}
    last_user_view_time = compute_last_user_view_time(last_modified_time, now_dt=now_dt)
    ls_fn = _resolve_hook("call_language_server_service", call_language_server_service)
    body = {
        "cascadeId": cid,
        "mergeAnnotations": True,
        "annotations": {
            "lastUserViewTime": last_user_view_time,
            "markedAsUnread": False,
        },
    }
    try:
        resp = ls_fn("UpdateConversationAnnotations", body, timeout=timeout)
    except Exception as exc:
        return {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "last_user_view_time": last_user_view_time,
        }
    if not isinstance(resp, dict):
        return {
            "ok": False,
            "error": "unexpected RPC response",
            "last_user_view_time": last_user_view_time,
        }
    if "error" in resp:
        return {
            "ok": False,
            "error": str(resp.get("error") or "RPC error"),
            "detail": str(resp.get("detail") or ""),
            "last_user_view_time": last_user_view_time,
        }
    return {"ok": True, "last_user_view_time": last_user_view_time}


def _resolve_activity_badge_base_title(
    company: Dict[str, Any],
    company_id: str,
    ceo_conv_id: str,
    cache: Optional[Dict[str, Any]],
) -> str:
    """优先复用缓存或当前会话纯净 annotations.title，缺失时回退标准标题。"""
    if isinstance(cache, dict) and str(cache.get("ceo_conversation_id") or "").strip() == ceo_conv_id:
        cached_base = strip_console_activity_badge(str(cache.get("base_title") or "")).strip()
        if cached_base:
            return cached_base

    fetch_fn = _resolve_hook("fetch_conversation_state", fetch_conversation_state)
    try:
        rpc_data = fetch_fn(ceo_conv_id)
        conv_obj = extract_conversation_obj(rpc_data)
        ann = conv_obj.get("annotations") if isinstance(conv_obj, dict) else None
        raw_title = str(ann.get("title") or "").strip() if isinstance(ann, dict) else ""
        cleaned_title = strip_console_activity_badge(raw_title).strip()
        if cleaned_title:
            return cleaned_title
    except Exception:
        pass

    comp_name = str(company.get("name") or company_id).strip()
    ceo_gen = int(company.get("ceo_generation", 1) or 1)
    return format_console_title(comp_name, ceo_gen)


def _check_badge_target_still_current(
    comp_obj: Any,
    expected_ceo_id: str,
    expected_working: int,
    expected_blocked: int,
) -> Tuple[bool, str]:
    """复核最新账本中的控制台会话 ID 与在途/遇阻计数是否仍与本次目标一致。"""
    if not isinstance(comp_obj, dict):
        return False, "company_missing"
    if str(comp_obj.get("ceo_conversation_id") or "").strip() != expected_ceo_id:
        return False, "ceo_changed"
    live_w, live_b = count_console_activity_workers(comp_obj)
    if (live_w, live_b) != (expected_working, expected_blocked):
        return False, "counts_drifted"
    return True, "ok"


def _mark_badge_cache_dirty(
    state_dir: str,
    company_id: str,
    ceo_conv_id: str,
    base_title: str,
    expected_working: int,
    expected_blocked: int,
) -> None:
    """当改名 RPC 超时/失败但服务端可能已生效时，标记脏缓存以便下次对账自愈。"""
    now_str = now_iso()

    def _mut(st: Dict[str, Any]) -> None:
        c_obj = (st.get("companies") or {}).get(company_id)
        if not isinstance(c_obj, dict):
            return
        if str(c_obj.get("ceo_conversation_id") or "").strip() != ceo_conv_id:
            return
        cur_cache = c_obj.get("activity_badge_state")
        if isinstance(cur_cache, dict) and str(cur_cache.get("ceo_conversation_id") or "").strip() == ceo_conv_id:
            cached_w = cur_cache.get("working_count")
            cached_b = cur_cache.get("blocked_count")
            # 若并发进程已写入另一组非脏状态，不覆盖并发最新缓存
            if (
                not cur_cache.get("dirty")
                and isinstance(cached_w, int)
                and isinstance(cached_b, int)
                and (cached_w, cached_b) != (expected_working, expected_blocked)
            ):
                live_w, live_b = count_console_activity_workers(c_obj)
                if (live_w, live_b) == (cached_w, cached_b):
                    return
        eff_base = strip_console_activity_badge(str(base_title or "")).strip()
        if not eff_base and isinstance(cur_cache, dict):
            eff_base = strip_console_activity_badge(str(cur_cache.get("base_title") or "")).strip()
        c_obj["activity_badge_state"] = {
            "ceo_conversation_id": ceo_conv_id,
            "working_count": None,
            "blocked_count": None,
            "base_title": eff_base,
            "title": "",
            "dirty": True,
            "updated_at": now_str,
        }

    try:
        update_state(state_dir, _mut)
    except Exception:
        pass


def sync_console_activity_badge(
    state_dir: str,
    company_id: str,
    *,
    company: Optional[Dict[str, Any]] = None,
    force_restore_clean: bool = False,
) -> Dict[str, Any]:
    """按在途/遇阻员工数幂等同步控制台标题末尾动态微标。

    特性：
    - 状态签名无变化且非脏时 0 RPC、0 刷盘（跨进程持久化缓存于 company.activity_badge_state）；
    - RPC 超时/失败时标记 dirty=True 脏缓存，下次同步或 force_restore_clean=True 自动查服务端对账还原；
    - 发出改名 RPC 前与锁内回写缓存前双重复核最新账本计数，严防过期快照或并发竞态覆盖活跃微标；
    - 仅在状态跳变时更新标题，自适应蓝点防护：改名前本已未读绝不误消，改名前已读且改名后
      异常变为未读（空闲态或 markedAsUnread 被置位）时才补调一次 mark_conversation_read；
    - 全程降级容错，绝不抛出异常阻断派单、验收或守护主循环。
    """
    try:
        cid = str(company_id or "").strip()
        comp = company
        if not isinstance(comp, dict):
            state = load_state(state_dir)
            resolved_cid, resolved_comp = resolve_company(state, cid or None)
            if not isinstance(resolved_comp, dict):
                return {"ok": False, "changed": False, "skipped": True, "reason": "company_not_found"}
            cid = resolved_cid
            comp = resolved_comp

        ceo_conv_id = str(comp.get("ceo_conversation_id") or "").strip()
        if not ceo_conv_id:
            return {"ok": False, "changed": False, "skipped": True, "reason": "no_ceo_conversation"}

        if force_restore_clean:
            working_count, blocked_count = 0, 0
        else:
            working_count, blocked_count = count_console_activity_workers(comp)

        raw_cache = comp.get("activity_badge_state")
        cache = raw_cache if isinstance(raw_cache, dict) else None
        cache_matches_ceo = bool(
            cache is not None
            and str(cache.get("ceo_conversation_id") or "").strip() == ceo_conv_id
        )
        cache_is_dirty = bool(cache_matches_ceo and cache is not None and cache.get("dirty") is True)

        if not force_restore_clean:
            # 全员空闲且该控制台从未挂载过微标：0 RPC、0 刷盘
            if working_count == 0 and blocked_count == 0 and not cache_matches_ceo:
                return {
                    "ok": True,
                    "changed": False,
                    "skipped": True,
                    "reason": "never_badged_and_clean",
                    "working_count": 0,
                    "blocked_count": 0,
                    "title": "",
                }

            # 签名无变化、尾标格式未升级且非脏缓存：0 RPC、0 刷盘
            cached_title = str(cache.get("title") or "").strip() if cache is not None else ""
            cached_base = (
                strip_console_activity_badge(str(cache.get("base_title") or cached_title)).strip()
                if cache is not None
                else ""
            )
            expected_cached_title = (
                format_console_activity_title(cached_base, working_count, blocked_count)
                if cached_base
                else cached_title
            )
            if (
                cache_matches_ceo
                and not cache_is_dirty
                and cache is not None
                and cache.get("working_count") == working_count
                and cache.get("blocked_count") == blocked_count
                and cached_title
                and cached_title == expected_cached_title
            ):
                return {
                    "ok": True,
                    "changed": False,
                    "skipped": True,
                    "reason": "unchanged",
                    "working_count": working_count,
                    "blocked_count": blocked_count,
                    "title": cached_title,
                }

        live_raw_title = ""
        if force_restore_clean:
            # force_restore_clean=True 绕过短路，直读服务端最新真实标题以对账是否残留尾标
            fetch_fn = _resolve_hook("fetch_conversation_state", fetch_conversation_state)
            try:
                live_rpc = fetch_fn(ceo_conv_id)
                live_conv = extract_conversation_obj(live_rpc)
                live_ann = live_conv.get("annotations") if isinstance(live_conv, dict) else None
                live_raw_title = str(live_ann.get("title") or "").strip() if isinstance(live_ann, dict) else ""
            except Exception:
                live_raw_title = ""
            if live_raw_title:
                base_title = strip_console_activity_badge(live_raw_title).strip()
                if live_raw_title == base_title:
                    # 服务端标题本来就干净：顺手清脏标，不发 update_conversation_annotations
                    now_str = now_iso()

                    def _clear_verified_clean(st: Dict[str, Any]) -> bool:
                        c_obj = (st.get("companies") or {}).get(cid)
                        still_ok, _ = _check_badge_target_still_current(
                            c_obj, ceo_conv_id, 0, 0
                        )
                        if not still_ok:
                            return False
                        c_obj["activity_badge_state"] = {
                            "ceo_conversation_id": ceo_conv_id,
                            "working_count": 0,
                            "blocked_count": 0,
                            "base_title": base_title,
                            "title": base_title,
                            "dirty": False,
                            "updated_at": now_str,
                        }
                        return True

                    if cache_is_dirty or not cache_matches_ceo or cache is None or str(cache.get("title") or "") != base_title:
                        update_state(state_dir, _clear_verified_clean)
                    return {
                        "ok": True,
                        "changed": False,
                        "skipped": True,
                        "reason": "already_clean_verified",
                        "working_count": 0,
                        "blocked_count": 0,
                        "base_title": base_title,
                        "title": base_title,
                    }
            else:
                base_title = _resolve_activity_badge_base_title(comp, cid, ceo_conv_id, cache)
        else:
            base_title = _resolve_activity_badge_base_title(comp, cid, ceo_conv_id, cache)

        target_title = format_console_activity_title(base_title, working_count, blocked_count)
        if not target_title:
            return {
                "ok": False,
                "changed": False,
                "skipped": True,
                "reason": "empty_target_title",
                "working_count": working_count,
                "blocked_count": blocked_count,
            }

        # 目标标题未变化且非脏缓存（如交班刚重置缓存后遇到 0/0 空闲态）：不发改名 RPC
        if (
            not force_restore_clean
            and not cache_is_dirty
            and cache_matches_ceo
            and cache is not None
            and str(cache.get("title") or "") == target_title
        ):
            now_str = now_iso()

            def _sync_clean_cache(st: Dict[str, Any]) -> bool:
                c_obj = (st.get("companies") or {}).get(cid)
                still_ok, _ = _check_badge_target_still_current(
                    c_obj, ceo_conv_id, working_count, blocked_count
                )
                if not still_ok:
                    return False
                c_obj["activity_badge_state"] = {
                    "ceo_conversation_id": ceo_conv_id,
                    "working_count": working_count,
                    "blocked_count": blocked_count,
                    "base_title": base_title,
                    "title": target_title,
                    "dirty": False,
                    "updated_at": now_str,
                }
                return True

            update_state(state_dir, _sync_clean_cache)
            return {
                "ok": True,
                "changed": False,
                "skipped": True,
                "reason": "title_already_clean",
                "working_count": working_count,
                "blocked_count": blocked_count,
                "title": target_title,
            }

        # 第一道实时复核：发出改名 RPC 前重新读取最新账本，防过期快照覆盖并发活跃态
        pre_state = load_state(state_dir)
        pre_comp = (pre_state.get("companies") or {}).get(cid)
        pre_ok, pre_reason = _check_badge_target_still_current(
            pre_comp, ceo_conv_id, working_count, blocked_count
        )
        if not pre_ok:
            return {
                "ok": True,
                "changed": False,
                "skipped": True,
                "reason": f"stale_before_rpc:{pre_reason}",
                "working_count": working_count,
                "blocked_count": blocked_count,
                "title": "",
            }

        # 蓝点防护前采：仅在真正需要调用改名 RPC 时探测改名前是否已读
        traj_fn = _resolve_hook("fetch_all_trajectory_summaries", fetch_all_trajectory_summaries)
        before_known = False
        before_info: Dict[str, Any] = {}
        try:
            before_traj = traj_fn()
            if isinstance(before_traj, dict) and before_traj.get("ok"):
                before_sum = (before_traj.get("summaries") or {}).get(ceo_conv_id)
                if isinstance(before_sum, dict):
                    before_info = extract_trajectory_unread_info(before_sum)
                    before_known = True
        except Exception:
            before_known = False

        upd_fn = _resolve_hook("update_conversation_annotations", update_conversation_annotations)
        try:
            upd_res = upd_fn(ceo_conv_id, title=target_title)
        except Exception as exc:
            _mark_badge_cache_dirty(state_dir, cid, ceo_conv_id, base_title, working_count, blocked_count)
            return {
                "ok": False,
                "changed": False,
                "skipped": False,
                "dirty": True,
                "error": f"{type(exc).__name__}: {exc}",
                "working_count": working_count,
                "blocked_count": blocked_count,
                "title": target_title,
            }
        if not isinstance(upd_res, dict) or "error" in upd_res:
            err_msg = str(upd_res.get("error") or "rpc_failed") if isinstance(upd_res, dict) else "unexpected_response"
            _mark_badge_cache_dirty(state_dir, cid, ceo_conv_id, base_title, working_count, blocked_count)
            return {
                "ok": False,
                "changed": False,
                "skipped": False,
                "dirty": True,
                "error": err_msg,
                "working_count": working_count,
                "blocked_count": blocked_count,
                "title": target_title,
            }

        # 蓝点防护后检：仅当改名前本已已读、且改名后触发假未读时才消除假蓝点（绝不误消真未读战报）
        unread_guard_cleared = False
        if before_known and not before_info.get("needs_mark_read"):
            try:
                after_traj = traj_fn()
                if isinstance(after_traj, dict) and after_traj.get("ok"):
                    after_sum = (after_traj.get("summaries") or {}).get(ceo_conv_id)
                    if isinstance(after_sum, dict):
                        after_info = extract_trajectory_unread_info(after_sum)
                        became_marked_unread = bool(
                            after_info.get("marked_as_unread") and not before_info.get("marked_as_unread")
                        )
                        if after_info.get("needs_mark_read") and (after_info.get("is_idle") or became_marked_unread):
                            mr_fn = _resolve_hook("mark_conversation_read", mark_conversation_read)
                            mr_res = mr_fn(
                                ceo_conv_id,
                                last_modified_time=str(after_info.get("last_modified_time") or ""),
                            )
                            unread_guard_cleared = bool(isinstance(mr_res, dict) and mr_res.get("ok"))
            except Exception:
                unread_guard_cleared = False

        # 第二道实时复核：锁内回写缓存前复核最新账本计数，严防并发竞态把过期状态写进缓存
        now_str = now_iso()

        def _commit_badge_cache(st: Dict[str, Any]) -> Tuple[bool, str]:
            c_obj = (st.get("companies") or {}).get(cid)
            still_ok, reason = _check_badge_target_still_current(
                c_obj, ceo_conv_id, working_count, blocked_count
            )
            if not still_ok:
                return False, reason
            c_obj["activity_badge_state"] = {
                "ceo_conversation_id": ceo_conv_id,
                "working_count": working_count,
                "blocked_count": blocked_count,
                "base_title": base_title,
                "title": target_title,
                "dirty": False,
                "updated_at": now_str,
            }
            return True, "ok"

        _, (committed, commit_reason) = update_state(state_dir, _commit_badge_cache)
        if not committed:
            return {
                "ok": True,
                "changed": False,
                "skipped": True,
                "reason": f"stale_before_cache_commit:{commit_reason}",
                "working_count": working_count,
                "blocked_count": blocked_count,
                "base_title": base_title,
                "title": target_title,
                "unread_guard_cleared": unread_guard_cleared,
            }
        return {
            "ok": True,
            "changed": True,
            "skipped": False,
            "working_count": working_count,
            "blocked_count": blocked_count,
            "base_title": base_title,
            "title": target_title,
            "unread_guard_cleared": unread_guard_cleared,
        }
    except Exception as exc:
        return {
            "ok": False,
            "changed": False,
            "skipped": False,
            "error": f"{type(exc).__name__}: {exc}",
        }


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
        ls_fn = _resolve_hook("call_language_server_service", call_language_server_service)
        steps_resp = ls_fn(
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
                        or (
                            isinstance(cfg_dict, dict)
                            and isinstance(cfg_dict.get("executorConfig"), dict)
                            and cfg_dict["executorConfig"]
                        )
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

        meta_resp = ls_fn(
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
            fetch_fn = _resolve_hook("fetch_conversation_state", fetch_conversation_state)
            conv_resp = fetch_fn(conv_id)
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

    ls_fn = _resolve_hook("call_language_server_service", call_language_server_service)
    resp = ls_fn("GetCascadeModelConfigData", {}, timeout=8)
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
    norm_fn = _resolve_hook("normalize_plan_execute_model_enum", normalize_plan_execute_model_enum)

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
            compact_pc["planModel"] = norm_fn(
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
        resolved_pm = norm_fn(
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


def get_model_tier_rank(raw_model: str) -> int:
    """返回模型家族档位序（Hydrogen=1 < Helium=2 < Neon=3 < Carbon=4，未知/自定义返回 0）。"""
    norm = _normalize_model_key(raw_model)
    if not norm or norm == "inherit":
        return 0
    if any(tok in norm for tok in ("carbon", "m427", "m437", "m438", "m667")) or norm == "geminiproorchestrator":
        return MODEL_TIER_RANK["carbon"]
    if any(tok in norm for tok in ("neon", "m532", "m533", "m534", "m535", "m537")):
        return MODEL_TIER_RANK["neon"]
    if any(tok in norm for tok in ("helium", "m556", "m557", "m558", "m559")):
        return MODEL_TIER_RANK["helium"]
    if any(tok in norm for tok in ("hydrogen", "m525", "m526", "m527", "m528")):
        return MODEL_TIER_RANK["hydrogen"]
    return 0


def resolve_allow_carbon(profile: Optional[Dict[str, Any]] = None) -> bool:
    """解析 Carbon 逃生舱开关：仅在 profile 显式设置 allow_carbon=True 时放行，缺省严格为 False。"""
    return bool(isinstance(profile, dict) and profile.get("allow_carbon") is True)


def resolve_allow_xhigh(profile: Optional[Dict[str, Any]] = None) -> bool:
    """解析 XHigh 逃生舱开关：仅在 profile 显式设置 allow_xhigh=True 时放行，缺省严格为 False。"""
    return bool(isinstance(profile, dict) and profile.get("allow_xhigh") is True)


def is_xhigh_model(raw_model: Any) -> bool:
    """判断给定模型字符串或对象是否属于 XHigh 档位（如 Neon/Helium/Hydrogen XHigh 及对应占位枚举）。"""
    if isinstance(raw_model, dict):
        for k in ("model", "enum", "model_id", "modelId", "label"):
            v = raw_model.get(k)
            if v and is_xhigh_model(v):
                return True
        return False
    norm = _normalize_model_key(str(raw_model or ""))
    if not norm or norm == "inherit":
        return False
    return "xhigh" in norm or any(tok in norm for tok in ("m559", "m535", "m528"))


def downgrade_xhigh_to_high(raw_model: Any) -> str:
    """将 XHigh 模型收敛为同家族 High 模型 ID（未知家族收敛至 HIGH_TIER_WORKER_MODEL）。"""
    if isinstance(raw_model, dict):
        parts = [str(raw_model.get(k) or "") for k in ("model_id", "modelId", "label", "model", "enum")]
        norm = _normalize_model_key(" ".join(p for p in parts if p))
    else:
        norm = _normalize_model_key(str(raw_model or ""))
    if any(tok in norm for tok in ("helium", "m559")):
        return DEFAULT_WORKER_MODEL
    if any(tok in norm for tok in ("hydrogen", "m528")):
        return "gemini-4-hydrogen-high"
    if any(tok in norm for tok in ("neon", "m535")):
        return HIGH_TIER_WORKER_MODEL
    if any(tok in norm for tok in ("carbon", "m427", "m437", "m438", "m667")):
        return "gemini-4-carbon-high"
    return HIGH_TIER_WORKER_MODEL


def is_carbon_model(raw_model: Any) -> bool:
    """判断给定模型字符串或对象是否属于 Carbon 家族（含 Carbon High/Medium/Low 及 Orchestrator (Carbon)）。"""
    if isinstance(raw_model, dict):
        for k in ("model", "enum", "model_id", "modelId", "label"):
            v = raw_model.get(k)
            if v and is_carbon_model(v):
                return True
        return False
    return get_model_tier_rank(str(raw_model or "")) >= MODEL_TIER_RANK["carbon"]


def _iter_execution_config_models(source_cfg: Optional[Dict[str, Any]]) -> List[Any]:
    """按优先级提取源会话执行配置中的全部模型候选值。"""
    if not isinstance(source_cfg, dict):
        return []
    candidates: List[Any] = [
        source_cfg.get("plan_model"),
        source_cfg.get("execution_model"),
        source_cfg.get("fallback_model_name"),
        source_cfg.get("requested_model"),
    ]
    user_cfg = source_cfg.get("user_config")
    if isinstance(user_cfg, dict):
        pc = user_cfg.get("plannerConfig")
        if isinstance(pc, dict):
            candidates.append(pc.get("planModel"))
            candidates.append(pc.get("requestedModel"))
            pe = pc.get("planExecuteConfig")
            if isinstance(pe, dict):
                candidates.append(pe.get("executionModel"))
    return [c for c in candidates if c]


def _extract_model_label_text(item: Any) -> str:
    if isinstance(item, dict):
        return str(item.get("model") or item.get("modelId") or item.get("label") or item).strip()
    return str(item).strip()


def is_carbon_execution_config(source_cfg: Optional[Dict[str, Any]]) -> Tuple[bool, str]:
    """检测源会话执行配置（如 CEO 会话）是否挂载任何 Carbon 家族模型，返回 (hit, hit_model_str)。"""
    for item in _iter_execution_config_models(source_cfg):
        if is_carbon_model(item):
            return True, _extract_model_label_text(item)
    return False, ""


def is_over_cap_execution_config(
    source_cfg: Optional[Dict[str, Any]],
    allow_carbon: bool = False,
    allow_xhigh: bool = False,
) -> Tuple[bool, str, str]:
    """检测源会话执行配置是否命中被封顶模型（Carbon / XHigh），返回 (hit, cap_kind, hit_model_str)。"""
    candidates = _iter_execution_config_models(source_cfg)
    if not allow_carbon:
        for item in candidates:
            if is_carbon_model(item):
                return True, "carbon", _extract_model_label_text(item)
    if not allow_xhigh:
        for item in candidates:
            if is_xhigh_model(item):
                return True, "xhigh", _extract_model_label_text(item)
    return False, "", ""


def _model_short_alias_keys(model_id: str, label: str) -> List[str]:
    """为动态模型项派生短别名（如 Gemini Neon (High) -> neonhigh，Gemini Carbon (High) -> carbonhigh/carbon）。"""
    keys: List[str] = []
    for raw in (model_id, label):
        nk = _normalize_model_key(raw)
        if not nk:
            continue
        keys.append(nk)
        for prefix in ("gemini4", "geminipro", "gemini"):
            if nk.startswith(prefix) and len(nk) > len(prefix):
                short_k = nk[len(prefix):]
                keys.append(short_k)
                if short_k == "carbonhigh":
                    keys.append("carbon")
    return keys


def resolve_worker_model_spec(
    raw_model: Optional[str] = None,
    profile: Optional[Dict[str, Any]] = None,
    model_configs: Optional[List[Dict[str, Any]]] = None,
    role: Optional[str] = None,
) -> Dict[str, Any]:
    """解析员工模型配置：inherit 或精确单模型枚举/ID/标签。

    解析优先级（显式参数 > 角色映射 > 角色保底升档/全局默认 > 系统默认）：
    1. 显式传入 raw_model 时 100% 优先采用；
    2. 未显式指定时，若 profile.role_worker_models 为当前 role（小写归一化）配置了非空模型，优先采用；
    3. 对于内置把关角色 reviewer / architect，按模型档位序（Hydrogen < Helium < Neon < Carbon）取
       max_tier(default_worker_model, Gemini Neon (High))，实现保底升档至 Neon；
    4. 普通角色优先采用 profile.default_worker_model，未配置时默认 Gemini Helium (High)。

    成本硬封顶护栏（默认禁用 Carbon 与 XHigh）：
    - 缺省 allow_carbon=False 时，任何入口解析/命中 Carbon 家族模型均被强制拦截并自动降档封顶为
      Gemini Neon (High)，并附带 carbon_capped=True 与 carbon_cap_reason 提示；
    - 缺省 allow_xhigh=False 时，任何入口解析/命中 XHigh 档位（Neon/Helium/Hydrogen XHigh）均被自动
      收敛至同家族 High（并叠加 Neon High 硬顶），并附带 xhigh_capped=True 与 xhigh_cap_reason 提示；
    - 仅当 profile 显式配置 "allow_carbon": true / "allow_xhigh": true 时才解除对应拦截。

    兼容性与开源账号零门槛保障：
    - 当动态 GetCascadeModelConfigData 成功且返回非空列表时，若使用系统内置默认/保底模型且未命中动态列表，
      安全降级为 inherit（跟随当前控制台/宿主默认模型，不返回死枚举），并附带可读 fallback_reason。
    - 当动态列表不可用或为空时，继续回退到 STATIC_MODEL_SPECS，保持离线/旧行为 100% 兼容。
    - 当显式指定的模型无法识别时，抛 ValueError 拒绝盲发。
    """
    allow_carbon = resolve_allow_carbon(profile)
    allow_xhigh = resolve_allow_xhigh(profile)
    explicit_raw = str(raw_model or "").strip()
    norm_role = str(role or "").strip().lower()
    profile_default = str(profile.get("default_worker_model") or "").strip() if isinstance(profile, dict) else ""
    role_configured = ""
    if norm_role and isinstance(profile, dict):
        raw_role_map = profile.get("role_worker_models")
        if isinstance(raw_role_map, dict):
            for rk, rv in raw_role_map.items():
                if str(rk or "").strip().lower() == norm_role and isinstance(rv, str) and rv.strip():
                    role_configured = rv.strip()
                    break

    used_implicit_default = False
    if explicit_raw:
        candidate = explicit_raw
    elif role_configured:
        candidate = role_configured
    elif norm_role in HIGH_TIER_WORKER_ROLES:
        if profile_default and get_model_tier_rank(profile_default) >= MODEL_TIER_RANK["neon"]:
            candidate = profile_default
        else:
            candidate = HIGH_TIER_WORKER_MODEL
            used_implicit_default = True
    elif profile_default:
        candidate = profile_default
    else:
        candidate = DEFAULT_WORKER_MODEL
        used_implicit_default = True

    if candidate.lower() == "inherit":
        return {"mode": "inherit"}

    carbon_capped = False
    carbon_cap_reason = ""
    carbon_original_model = ""
    xhigh_capped = False
    xhigh_cap_reason = ""
    xhigh_original_model = ""
    if not allow_carbon and is_carbon_model(candidate):
        carbon_capped = True
        carbon_original_model = candidate
        candidate = CARBON_CAP_MODEL
        used_implicit_default = True
        carbon_cap_reason = (
            f"已启用成本封顶保护（默认禁用 Carbon，拦截 `{carbon_original_model}`），"
            f"自动降档为 {CARBON_CAP_MODEL_LABEL}"
        )
    elif not allow_xhigh and is_xhigh_model(candidate):
        xhigh_capped = True
        xhigh_original_model = candidate
        candidate = downgrade_xhigh_to_high(candidate)
        used_implicit_default = True
        xhigh_cap_reason = (
            f"已启用成本封顶保护（默认禁用 XHigh，拦截 `{xhigh_original_model}`），"
            f"自动收敛为同家族 High（{candidate}）"
        )

    def _attach_cap_meta(res: Dict[str, Any]) -> Dict[str, Any]:
        if carbon_capped:
            res["carbon_capped"] = True
            res["carbon_cap_reason"] = carbon_cap_reason
            res["requested_model"] = carbon_original_model
            print(f"[project-console] {carbon_cap_reason}", file=sys.stderr)
        if xhigh_capped:
            res["xhigh_capped"] = True
            res["xhigh_cap_reason"] = xhigh_cap_reason
            res.setdefault("requested_model", xhigh_original_model)
            print(f"[project-console] {xhigh_cap_reason}", file=sys.stderr)
        return res

    norm_target = _normalize_model_key(candidate)
    if not norm_target:
        raise ValueError(f"无法识别的员工模型: {candidate!r}")

    configs: Optional[List[Dict[str, Any]]] = model_configs
    if configs is None:
        ls_fn = _resolve_hook("call_language_server_service", call_language_server_service)
        resp = ls_fn("GetCascadeModelConfigData", {}, timeout=8)
        if isinstance(resp, dict) and "error" not in resp and isinstance(resp.get("clientModelConfigs"), list):
            configs = resp["clientModelConfigs"]
        else:
            configs = []

    def _match_in_configs(target_key: str, cfg_list: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        for entry in cfg_list:
            if not isinstance(entry, dict):
                continue
            moa = entry.get("modelOrAlias")
            enum_val = str(moa.get("model") or "").strip() if isinstance(moa, dict) else ""
            if not enum_val:
                continue
            mid = str(entry.get("modelId") or "").strip()
            lbl = str(entry.get("label") or "").strip()
            exact_keys = {_normalize_model_key(v) for v in (enum_val, mid, lbl) if v}
            if target_key in exact_keys:
                return {
                    "mode": "single",
                    "enum": enum_val,
                    "model_id": mid or candidate,
                    "label": lbl or mid or enum_val,
                }
        for entry in cfg_list:
            if not isinstance(entry, dict):
                continue
            moa = entry.get("modelOrAlias")
            enum_val = str(moa.get("model") or "").strip() if isinstance(moa, dict) else ""
            if not enum_val:
                continue
            mid = str(entry.get("modelId") or "").strip()
            lbl = str(entry.get("label") or "").strip()
            alias_keys = set(_model_short_alias_keys(mid, lbl))
            if target_key in alias_keys:
                return {
                    "mode": "single",
                    "enum": enum_val,
                    "model_id": mid or candidate,
                    "label": lbl or mid or enum_val,
                }
        return None

    # 1) 优先动态匹配 GetCascadeModelConfigData
    if configs:
        matched = _match_in_configs(norm_target, configs)
        if matched is not None:
            # 后置兜底拦截：防止动态自定义别名映射到 Carbon 或 XHigh 档位
            if not allow_carbon and is_carbon_model(matched):
                carbon_capped = True
                carbon_original_model = candidate
                candidate = CARBON_CAP_MODEL
                used_implicit_default = True
                carbon_cap_reason = (
                    f"已启用成本封顶保护（默认禁用 Carbon，拦截 `{carbon_original_model}`），"
                    f"自动降档为 {CARBON_CAP_MODEL_LABEL}"
                )
                matched = _match_in_configs(_normalize_model_key(CARBON_CAP_MODEL), configs)
                if matched is not None:
                    return _attach_cap_meta(matched)
            elif not allow_xhigh and is_xhigh_model(matched):
                xhigh_capped = True
                xhigh_original_model = candidate
                candidate = downgrade_xhigh_to_high(matched)
                used_implicit_default = True
                xhigh_cap_reason = (
                    f"已启用成本封顶保护（默认禁用 XHigh，拦截 `{xhigh_original_model}`），"
                    f"自动收敛为同家族 High（{candidate}）"
                )
                matched = _match_in_configs(_normalize_model_key(candidate), configs)
                if matched is not None:
                    return _attach_cap_meta(matched)
            else:
                return _attach_cap_meta(matched)

        # 动态列表成功且非空，但隐式默认/封顶模型未命中：安全降级为 inherit，避免回退到陌生账号报错的死枚举
        if used_implicit_default:
            target_label = HIGH_TIER_WORKER_MODEL_LABEL if candidate == HIGH_TIER_WORKER_MODEL else DEFAULT_WORKER_MODEL_LABEL
            role_hint = f"（角色 {norm_role}）" if (norm_role and candidate == HIGH_TIER_WORKER_MODEL and not carbon_capped and not xhigh_capped) else ""
            fallback_reason = (
                f"当前账号可用模型列表未包含默认员工模型{role_hint} {target_label}（{candidate}），"
                "已安全降级为 inherit（跟随当前控制台/宿主默认模型）；"
                "可在 project-console-profile.json 中配置 default_worker_model 或 role_worker_models 指定默认员工模型。"
            )
            return _attach_cap_meta({
                "mode": "inherit",
                "enum": "",
                "model_enum": "",
                "model_id": "inherit",
                "label": "inherit (安全降级)",
                "fallback_reason": fallback_reason,
                "requested_model": carbon_original_model or xhigh_original_model or candidate,
            })

    # 2) 动态不可用/为空（或显式指定模型未在动态列表中命中）时回退静态兜底表
    for spec in STATIC_MODEL_SPECS:
        keys = {
            _normalize_model_key(spec["enum"]),
            _normalize_model_key(spec["model_id"]),
            _normalize_model_key(spec["label"]),
            *(_normalize_model_key(a) for a in spec.get("aliases") or ()),
        }
        if norm_target in keys:
            static_res = {
                "mode": "single",
                "enum": spec["enum"],
                "model_id": spec["model_id"],
                "label": spec["label"],
            }
            if not allow_carbon and is_carbon_model(static_res):
                carbon_capped = True
                carbon_original_model = candidate
                carbon_cap_reason = (
                    f"已启用成本封顶保护（默认禁用 Carbon，拦截 `{carbon_original_model}`），"
                    f"自动降档为 {CARBON_CAP_MODEL_LABEL}"
                )
                return _attach_cap_meta({
                    "mode": "single",
                    "enum": CARBON_CAP_MODEL_ENUM,
                    "model_id": CARBON_CAP_MODEL,
                    "label": CARBON_CAP_MODEL_LABEL,
                })
            if not allow_xhigh and is_xhigh_model(static_res):
                xhigh_capped = True
                xhigh_original_model = candidate
                target_high_id = downgrade_xhigh_to_high(static_res)
                xhigh_cap_reason = (
                    f"已启用成本封顶保护（默认禁用 XHigh，拦截 `{xhigh_original_model}`），"
                    f"自动收敛为同家族 High（{target_high_id}）"
                )
                for h_spec in STATIC_MODEL_SPECS:
                    if h_spec["model_id"] == target_high_id:
                        return _attach_cap_meta({
                            "mode": "single",
                            "enum": h_spec["enum"],
                            "model_id": h_spec["model_id"],
                            "label": h_spec["label"],
                        })
                return _attach_cap_meta({
                    "mode": "single",
                    "enum": CARBON_CAP_MODEL_ENUM,
                    "model_id": CARBON_CAP_MODEL,
                    "label": CARBON_CAP_MODEL_LABEL,
                })
            return _attach_cap_meta(static_res)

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
    ls_fn = _resolve_hook("call_language_server_service", call_language_server_service)
    resp = ls_fn("SendUserCascadeMessage", msg_body, timeout=timeout)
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

    ls_fn = _resolve_hook("call_language_server_service", call_language_server_service)
    conv_fn = _resolve_hook("call_conversation_service", call_conversation_service)
    upd_fn = _resolve_hook("update_conversation_annotations", update_conversation_annotations)
    send_fn = _resolve_hook("send_message_to_conversation", send_message_to_conversation)

    start_resp = ls_fn("StartCascade", start_body, timeout=15)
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
            ann_resp = ls_fn(
                "UpdateConversationAnnotations",
                {"cascadeId": new_id, "mergeAnnotations": True, "annotations": ann_body},
                timeout=10,
            )
            if "error" in ann_resp:
                warnings.append(f"UpdateConversationAnnotations 失败: {ann_resp['error']}")

        if pinned:
            pin_resp = upd_fn(new_id, pinned=True, title=title or None, tags=tags or None)
            if "error" in pin_resp:
                warnings.append(f"UpdateConversation(pinned) 失败: {pin_resp['error']}")

        prompt_sent = False
        if prompt_text:
            send_res = send_fn(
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

    fb_resp = conv_fn("CreateConversation", fb_payload, timeout=15)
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
        pin_resp = upd_fn(fb_id, pinned=True)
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


_ORIG_HOOKS: Dict[str, Any] = {
    "call_conversation_service": call_conversation_service,
    "call_language_server_service": call_language_server_service,
    "fetch_conversation_state": fetch_conversation_state,
    "update_conversation_annotations": update_conversation_annotations,
    "fetch_all_trajectory_summaries": fetch_all_trajectory_summaries,
    "mark_conversation_read": mark_conversation_read,
    "sync_console_activity_badge": sync_console_activity_badge,
    "normalize_plan_execute_model_enum": normalize_plan_execute_model_enum,
    "send_message_to_conversation": send_message_to_conversation,
}
