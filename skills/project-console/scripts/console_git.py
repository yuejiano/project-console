#!/usr/bin/env python3
"""项目控制台 (Project Console) 路径 URI、Git Worktree 与脏区隔离审计模块。"""

import os
import re
import subprocess
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

from console_state import parse_tool_args, truncate_text


READONLY_SHELL_WRITE_PATTERNS: Tuple[Tuple[str, str], ...] = (
    (
        "shell_redirect_write",
        r"(?:^|[^0-9&<>=!-])>>?(?![=>])\s*(?!/dev/null\b|\$null\b|NUL\b|&\d)[^\s;|&'\"<>]+",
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


def _strip_inline_code_payloads(cmd: str) -> str:
    """剥离 here-string、heredoc 及 python -c 内联代码正文，防止 >= / -> 等符号误判为 shell 重定向写。"""
    if not cmd:
        return ""
    # 1) PowerShell here-string: @' ... '@ 或 @" ... "@（保留管道后面的真实 shell 命令）
    cleaned = re.sub(r"@'[\s\S]*?'@", " <HERE_STRING> ", cmd)
    cleaned = re.sub(r'@"[\s\S]*?"@', " <HERE_STRING> ", cleaned)
    # 2) POSIX heredoc 正文（保留命令头部如 cat > out.txt）
    cleaned = re.sub(
        r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1[^\r\n]*\r?\n[\s\S]*?\r?\n\s*\2(?:\r?\n|$)",
        " <HEREDOC>\n",
        cleaned,
    )
    # 3) python/python3 -c "..." 或 '...' 内联代码正文（保留命令前后的真实 shell 重定向）
    cleaned = re.sub(
        r'(\b(?:python3?|py)(?:\.exe)?(?:\s+-[A-Za-z]+)*\s+-c\s+)(?:"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\')',
        r'\1"<PY_INLINE>"',
        cleaned,
        flags=re.IGNORECASE,
    )
    return cleaned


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
    real_p = os.path.normcase(os.path.realpath(os.path.normpath(file_path)))
    real_root = os.path.normcase(os.path.realpath(os.path.normpath(repo_root)))
    try:
        rel = os.path.relpath(real_p, real_root)
    except ValueError:
        return os.path.normcase(real_p).replace("\\", "/")
    return os.path.normcase(rel).replace("\\", "/")


def run_git_audit(
    target_dir: str,
    touched_files: Optional[List[str]] = None,
    full_diff: bool = False,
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

    # 默认瘦身：指定 touched_files 且未开 full_diff 时，仅对本员工触碰且已追踪变更路径算 diff_stat
    stat_out = ""
    staged_stat_out = ""
    if touched_files is not None and not full_diff:
        diff_paths = [e["path"] for e in worker_touched_changes if e["status"] != "??"]
        if diff_paths:
            _, stat_out, _ = _run_git(repo_root, ["diff", "--stat", "--", *diff_paths])
            _, staged_stat_out, _ = _run_git(repo_root, ["diff", "--cached", "--stat", "--", *diff_paths])
    else:
        _, stat_out, _ = _run_git(repo_root, ["diff", "--stat"])
        _, staged_stat_out, _ = _run_git(repo_root, ["diff", "--cached", "--stat"])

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
            sanitized_cmd = _strip_inline_code_payloads(cmd)
            matched_reasons: List[str] = []
            for label, pat in READONLY_SHELL_WRITE_PATTERNS:
                if re.search(pat, sanitized_cmd, flags=re.IGNORECASE):
                    matched_reasons.append(label)
            if matched_reasons:
                warnings.append({
                    "step_index": step if isinstance(step, int) else -1,
                    "reasons": matched_reasons,
                    "command_preview": truncate_text(re.sub(r"\s+", " ", cmd), 160, compact=True),
                })
    return warnings
