#!/usr/bin/env python3
"""项目控制台 (Project Console) 路径 URI、Git Worktree 与脏区隔离审计模块。"""

import os
import re
import subprocess
import tempfile
import urllib.parse
from typing import Any, Dict, List, Optional, Set, Tuple

from console_state import parse_tool_args, truncate_text


_READONLY_FORBIDDEN_BASENAMES = frozenset({"state.json", "constraints.md", ".state.lock"})
_READONLY_REPORT_ALLOWED_EXTS = frozenset({".md", ".txt", ".json"})
_BRAIN_REPORT_BASENAME_RE = re.compile(
    r"^(?![.\s])[^\\/:*?\"<>|\r\n]+\.(?:txt|md)$",
    re.IGNORECASE,
)
_GIT_CONFIG_READONLY_MODES = frozenset({
    "--get",
    "--get-all",
    "--get-regexp",
    "--get-urlmatch",
    "--list",
    "-l",
})
_GIT_CONFIG_WRITE_FLAGS = frozenset({
    "--unset",
    "--unset-all",
    "--add",
    "--replace-all",
    "--edit",
    "-e",
    "--remove-section",
    "--rename-section",
    "--set",
    "--set-all",
})
_GIT_CONFIG_WRITE_SUBCMDS = frozenset({
    "set",
    "unset",
    "rename-section",
    "remove-section",
    "edit",
})
_GIT_CONFIG_SAFE_FLAGS_NO_ARG = frozenset({
    "--show-origin",
    "--show-scope",
    "--local",
    "--global",
    "--system",
    "--worktree",
    "--includes",
    "--no-includes",
    "--null",
    "-z",
    "--name-only",
    "--fixed-value",
    "--bool",
    "--int",
    "--bool-or-int",
    "--path",
    "--expiry-date",
})
_GIT_CONFIG_SAFE_FLAGS_WITH_ARG = frozenset({
    "--file",
    "-f",
    "--blob",
    "--type",
    "--default",
    "--comment",
})
_GIT_CONFIG_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*\.[A-Za-z0-9._-]+$")
_GIT_GLOBAL_OPTS_WITH_ARG = frozenset({
    "-C",
    "-c",
    "--git-dir",
    "--work-tree",
    "--namespace",
    "--super-prefix",
    "--attr-source",
})
_GIT_DANGEROUS_GLOBAL_OPTS = frozenset({
    "--exec-path",
    "--config-env",
})
_GIT_SAFE_CONFIG_OVERRIDE_KEYS = frozenset({
    "core.quotepath",
    "color.ui",
    "i18n.logoutputencoding",
})
_GIT_WRITE_SUBCOMMANDS = frozenset({
    "add",
    "commit",
    "push",
    "pull",
    "fetch",
    "merge",
    "rebase",
    "reset",
    "checkout",
    "switch",
    "restore",
    "clean",
    "rm",
    "mv",
    "cherry-pick",
    "revert",
    "am",
    "apply",
    "init",
    "clone",
    "update-ref",
    "symbolic-ref",
    "update-index",
    "gc",
    "prune",
    "repack",
    "pack-refs",
    "format-patch",
    "filter-branch",
    "filter-repo",
})
_GIT_STASH_READONLY_SUBCMDS = frozenset({"list", "show"})
_GIT_WORKTREE_WRITE_SUBCMDS = frozenset({
    "add",
    "remove",
    "move",
    "lock",
    "unlock",
    "prune",
    "repair",
})
_GIT_NOTES_WRITE_SUBCMDS = frozenset({"add", "append", "edit", "remove", "copy", "merge", "prune"})
_GIT_SUBMODULE_READONLY_SUBCMDS = frozenset({"status", "summary"})
_GIT_MAINTENANCE_WRITE_SUBCMDS = frozenset({"run", "start", "stop", "register", "unregister"})
_GIT_BUNDLE_WRITE_SUBCMDS = frozenset({"create", "unbundle"})
_GIT_OUTPUT_OPT_RE = re.compile(r"^--out(?:p(?:u(?:t)?)?)?(?:=.*)?$", re.IGNORECASE)
_GIT_BRANCH_READONLY_FLAGS = frozenset({
    "--list",
    "-l",
    "--show-current",
    "--contains",
    "--no-contains",
    "--merged",
    "--no-merged",
    "--points-at",
})
_GIT_TAG_READONLY_FLAGS = frozenset({
    "--list",
    "-l",
    "--verify",
    "-v",
    "-n",
    "--contains",
    "--no-contains",
    "--merged",
    "--no-merged",
    "--points-at",
})
_SHELL_WRAPPER_NAMES = frozenset({
    "bash",
    "sh",
    "zsh",
    "cmd",
    "cmd.exe",
    "powershell",
    "powershell.exe",
    "pwsh",
    "pwsh.exe",
})
_TEMP_ROOT_ENV_RE = re.compile(
    r"^(?:\$\{?env:(?:temp|tmp)\}?|%(?:temp|tmp)%|\$\{?tmpdir\}?)[\\/]?$",
    re.IGNORECASE,
)
_TEMP_SUBPATH_ENV_RE = re.compile(
    r"^(?:\$\{?env:(?:temp|tmp)\}?|%(?:temp|tmp)%|\$\{?tmpdir\}?)[\\/][^\\/;,\|`$()+<>\r\n]+(?:[\\/][^\\/;,\|`$()+<>\r\n]+)*$",
    re.IGNORECASE,
)
_TEMP_POSIX_ROOT_RE = re.compile(r"^(?:/private)?/tmp/?$")
_TEMP_POSIX_SUBPATH_RE = re.compile(
    r"^(?:/private)?/tmp/[^/;\s,\|`$()+<>\r\n]+(?:/[^/;\s,\|`$()+<>\r\n]+)*$"
)
_TEMP_DOTNET_GETTEMP_ROOT_RE = re.compile(
    r"^\[(?:system\.)?io\.path\]::gettemppath\(\)$",
    re.IGNORECASE,
)
_PS_VAR_ASSIGN_RE = re.compile(r"^\s*\$([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+?)\s*$")
_POSIX_VAR_ASSIGN_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.+?)\s*$")
_PS_WRITE_CMDLET_CORE = (
    r"(?:Set-Content|Add-Content|Out-File|New-Item|Remove-Item|Move-Item|Copy-Item|Rename-Item|Clear-Content)"
)
_PS_WRITE_CMDLET_RE = re.compile(
    rf"(?:[A-Za-z0-9_.]+\\)?({_PS_WRITE_CMDLET_CORE})\b",
    re.IGNORECASE,
)
_PS_WRITE_CMDLET_FULL_RE = re.compile(
    rf"^(?:[A-Za-z0-9_.]+\\)?({_PS_WRITE_CMDLET_CORE})$",
    re.IGNORECASE,
)
_POSIX_WRITE_CMD_RE = re.compile(
    r"^(?:sudo\s+)?(rm|mv|cp|mkdir|rmdir|touch|chmod|chown|truncate|tee)\b",
    re.IGNORECASE,
)
_POSIX_INPLACE_EDIT_RE = re.compile(r"\b(?:sed|perl)\s+-i\b", re.IGNORECASE)
_RENAME_BAD_CHARS_RE = re.compile(r"[\\/:$;,|()`+<>\r\n]")
_VALUE_UNSAFE_RE = re.compile(r"\$\(|`|;|\||\r|\n")
_PLUGIN_ROOT_DIR = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)


READONLY_SHELL_WRITE_PATTERNS: Tuple[Tuple[str, str], ...] = (
    (
        "shell_redirect_write",
        r"(?:^|[^\s<>=!&*-]|\d+|&|\*)>>?(?![=>])\s*(?!/dev/null(?:\s|$|[;|&])|\$null(?:\s|$|[;|&])|NUL(?:\s|$|[;|&])|&\d+(?:\s|$|[;|&]))(?:\"[^\"]*\"|'[^']*'|[^\s;|&<>]+)",
    ),
    (
        "powershell_file_write",
        rf"(?:^|[^A-Za-z0-9_])(?:[A-Za-z0-9_.]+\\)?{_PS_WRITE_CMDLET_CORE}\b",
    ),
    (
        "posix_file_write",
        r"(?:^|[;&|]\s*)(?:rm|mv|cp|mkdir|rmdir|touch|chmod|chown|truncate|tee)\b|\b(?:sed|perl)\s+-i\b",
    ),
    (
        "git_write_command",
        r"\bgit\b(?:\s+-C\s+(?:\"[^\"]+\"|\S+))*\s+(?:add|commit|push|merge|rebase|reset|checkout|switch|restore|clean|rm|mv|cherry-pick|revert|stash(?!\s+(?:list|show)\b)(?:\s+(?:push|pop|apply|drop|clear|save|store|branch|create))?|tag\s+-[adfs]|branch\s+-[dDmM]|worktree\s+(?:add|remove|move|lock|unlock|prune|repair)|config\s+(?:--unset|--unset-all|--add|--replace-all|--edit|-e\b|--remove-section|--rename-section|(?!--(?:get|get-all|get-regexp|get-urlmatch|list|show-origin|show-scope|local|global|system|worktree)\b|-l\b)[A-Za-z0-9-]+\.[A-Za-z0-9._-]+\s+\S))\b",
    ),
)


def _norm_real_abs(path: str) -> str:
    return os.path.normcase(os.path.realpath(os.path.normpath(os.path.abspath(path))))


def _is_subpath(child_real: str, parent_real: str) -> bool:
    if not child_real or not parent_real:
        return False
    try:
        common = os.path.commonpath([child_real, parent_real])
    except ValueError:
        return False
    return common == parent_real and child_real != parent_real


def _collect_temp_roots() -> List[str]:
    candidates: List[str] = [tempfile.gettempdir()]
    for env_key in ("TMP", "TEMP", "TMPDIR"):
        val = os.environ.get(env_key, "").strip()
        if val:
            candidates.append(val)
    if os.name != "nt":
        candidates.extend(["/tmp", "/private/tmp"])
    roots: List[str] = []
    seen: Set[str] = set()
    for c in candidates:
        if not c:
            continue
        try:
            real = _norm_real_abs(c)
        except OSError:
            continue
        if real not in seen:
            seen.add(real)
            roots.append(real)
    return roots


def is_readonly_safe_report_path(
    file_path: str,
    state_dir: str = "",
    company_id: str = "",
    brain_root: str = "",
    conv_id: str = "",
    workspace_dir: str = "",
    work_dir: str = "",
) -> bool:
    """判断只读员工触碰的路径是否属于允许的安全回报/临时摘要路径。

    仅放行：
    1) state_dir/companies/<company_id>/tasks/、tickets/ 与 reports/ 下的安全文本文件（.md/.txt/.json）；
    2) brain_root/<conv_id>/ 下非隐藏目录内的非隐藏安全文本摘要/报告（.txt/.md）；
    3) 系统临时目录（%TEMP%/TMP/TMPDIR/tempfile.gettempdir()//tmp）下的临时文件。

    严格拒绝控制字符/NUL 字节、尾随空格/点、隐藏目录/文件、state.json / constraints.md / .state.lock、
    worktrees/、插件源码目录、业务工作区文件、可执行脚本、路径穿越 .. 以及跨项目/跨会话路径。
    """
    raw_input = str(file_path or "")
    # 严格拦截 NUL 字节及任何控制字符（在 strip/realpath 之前 fail-closed）
    if any(ord(ch) < 32 for ch in raw_input):
        return False

    # 在 strip() 之前检查尾随空格/点与 ADS 冒号，防止 "a.md " 被 strip() 静默放行
    raw_unstripped = raw_input
    if len(raw_unstripped) >= 2 and raw_unstripped[0] == raw_unstripped[-1] and raw_unstripped[0] in ('"', "'"):
        raw_unstripped = raw_unstripped[1:-1]
    raw_rest_orig = os.path.splitdrive(raw_unstripped)[1]
    if ":" in raw_rest_orig:
        return False
    raw_parts_orig = [p for p in re.split(r"[\\/]+", raw_rest_orig) if p]
    if any(p not in (".", "..") and (p.endswith(" ") or p.endswith(".")) for p in raw_parts_orig):
        return False

    raw = raw_unstripped.strip()
    if not raw or not os.path.isabs(raw):
        return False

    try:
        real_p = _norm_real_abs(raw)
    except OSError:
        return False

    base_name = os.path.basename(real_p).lower()
    if not base_name or base_name.endswith(" ") or base_name.endswith("."):
        return False
    if base_name in _READONLY_FORBIDDEN_BASENAMES:
        return False

    # 1) 插件生产源码目录（及当前脚本所在仓根）一律严禁
    try:
        plugin_real = _norm_real_abs(_PLUGIN_ROOT_DIR)
        if real_p == plugin_real or _is_subpath(real_p, plugin_real):
            return False
    except OSError:
        pass

    # 2) 业务工作区/员工工作目录一律严禁（优先于 state_dir 与 %TEMP% 放行判断）
    for denied in (work_dir, workspace_dir):
        if denied:
            denied_real = _norm_real_abs(denied)
            if real_p == denied_real or _is_subpath(real_p, denied_real):
                return False

    # 3) 项目状态目录下仅放行当前项目的 tasks/、tickets/ 与 reports/（统一仅限 .md/.txt/.json，
    #    严禁隐藏目录/隐藏文件、worktrees/ 及其他任何状态文件）
    if state_dir:
        state_real = _norm_real_abs(state_dir)
        if real_p == state_real or _is_subpath(real_p, state_real):
            cid = str(company_id or "").strip()
            if not cid or os.sep in cid or "/" in cid or ".." in cid:
                return False
            comp_real = os.path.join(state_real, "companies", os.path.normcase(cid))
            for sub_name in ("tasks", "tickets", "reports"):
                sub_real = _norm_real_abs(os.path.join(comp_real, sub_name))
                if _is_subpath(real_p, sub_real):
                    rel_parts = os.path.relpath(real_p, sub_real).replace("\\", "/").split("/")
                    if any(part.startswith(".") or part.endswith(" ") or part.endswith(".") for part in rel_parts):
                        return False
                    ext = os.path.splitext(base_name)[1].lower()
                    return ext in _READONLY_REPORT_ALLOWED_EXTS
            return False

    # 4) 宿主会话产物目录下仅放行本会话非隐藏目录内的安全文本报告/摘要（.txt|.md）
    if brain_root:
        brain_real = _norm_real_abs(brain_root)
        if real_p == brain_real or _is_subpath(real_p, brain_real):
            cid_conv = str(conv_id or "").strip()
            if not cid_conv or os.sep in cid_conv or "/" in cid_conv or ".." in cid_conv:
                return False
            conv_real = _norm_real_abs(os.path.join(brain_real, cid_conv))
            if not _is_subpath(real_p, conv_real):
                return False
            rel_parts = os.path.relpath(real_p, conv_real).replace("\\", "/").split("/")
            if any(part.startswith(".") or part.endswith(" ") or part.endswith(".") for part in rel_parts):
                return False
            return bool(_BRAIN_REPORT_BASENAME_RE.match(os.path.basename(real_p)))

    # 5) 系统临时目录（已排除上述全部敏感根目录与禁止文件名）
    for tmp_root in _collect_temp_roots():
        if _is_subpath(real_p, tmp_root):
            return True

    return False


def _strip_inline_code_payloads(cmd: str) -> str:
    """剥离 here-string、heredoc 及 python -c 内联代码正文，防止 >= / -> 等符号误判为 shell 重定向写。"""
    if not cmd:
        return ""
    # 1) PowerShell here-string: @' ... '@ 或 @" ... "@（保留管道后面的真实 shell 命令；占位符不含 < > 防误触发重定向）
    cleaned = re.sub(r"@'[\s\S]*?'@", " __HERE_STRING__ ", cmd)
    cleaned = re.sub(r'@"[\s\S]*?"@', " __HERE_STRING__ ", cleaned)
    # 2) POSIX heredoc 正文（完整保留命令头部，如 cat > out.txt 或 cat <<'EOF' | tee out.txt）
    cleaned = re.sub(
        r"(<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2[^\r\n]*)\r?\n[\s\S]*?\r?\n\s*\3[ \t]*(?:\r?\n|$)",
        r"\1\n",
        cleaned,
    )
    # 3) python/python3 -c "..." 或 '...' 内联代码正文（保留命令前后的真实 shell 重定向）
    cleaned = re.sub(
        r'(\b(?:python3?|py)(?:\.exe)?(?:\s+-[A-Za-z]+)*\s+-c\s+)(?:"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\')',
        r'\1"__PY_INLINE__"',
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


def _split_shell_quote_aware(
    text: str,
    split_pipes: bool = False,
    ps_backslash_literal: bool = False,
) -> List[str]:
    """按语句分隔符（; / && / || / 换行，及可选 |）做引号与括号感知切分。

    当 `ps_backslash_literal=True` 时按 PowerShell 双引号规则解析（`\\` 为字面字符，仅 `` ` `` 转义）。
    """
    parts: List[str] = []
    buf: List[str] = []
    quote = ""
    paren_depth = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if quote:
            buf.append(ch)
            if quote == "'" and ch == "'":
                # PowerShell 单引号内 '' 为转义
                if i + 1 < n and text[i + 1] == "'":
                    buf.append(text[i + 1])
                    i += 2
                    continue
                quote = ""
            elif quote == '"':
                if ps_backslash_literal:
                    if ch == "`" and i + 1 < n:
                        buf.append(text[i + 1])
                        i += 2
                        continue
                    if ch == '"' and i + 1 < n and text[i + 1] == '"':
                        buf.append(text[i + 1])
                        i += 2
                        continue
                    if ch == '"':
                        quote = ""
                else:
                    if ch == "\\" and i + 1 < n:
                        buf.append(text[i + 1])
                        i += 2
                        continue
                    if ch == '"':
                        quote = ""
            i += 1
            continue

        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "(":
            paren_depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == ")":
            if paren_depth > 0:
                paren_depth -= 1
            buf.append(ch)
            i += 1
            continue

        if paren_depth == 0:
            if ch in (";", "\r", "\n"):
                seg = "".join(buf).strip()
                if seg:
                    parts.append(seg)
                buf = []
                i += 1
                continue
            if i + 1 < n and text[i : i + 2] in ("&&", "||"):
                seg = "".join(buf).strip()
                if seg:
                    parts.append(seg)
                buf = []
                i += 2
                continue
            if split_pipes and ch == "|":
                seg = "".join(buf).strip()
                if seg:
                    parts.append(seg)
                buf = []
                i += 1
                continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _tokenize_shell_args(text: str, ps_backslash_literal: bool = False) -> List[str]:
    """引号与括号感知的参数切分（用于 PowerShell/POSIX 临时路径及 Git 命令检查）。"""
    tokens: List[str] = []
    buf: List[str] = []
    quote = ""
    paren_depth = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if quote:
            buf.append(ch)
            if quote == "'" and ch == "'":
                if i + 1 < n and text[i + 1] == "'":
                    buf.append(text[i + 1])
                    i += 2
                    continue
                quote = ""
            elif quote == '"':
                if ps_backslash_literal:
                    if ch == "`" and i + 1 < n:
                        buf.append(text[i + 1])
                        i += 2
                        continue
                    if ch == '"' and i + 1 < n and text[i + 1] == '"':
                        buf.append(text[i + 1])
                        i += 2
                        continue
                    if ch == '"':
                        quote = ""
                else:
                    if ch == "\\" and i + 1 < n:
                        buf.append(text[i + 1])
                        i += 2
                        continue
                    if ch == '"':
                        quote = ""
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "(":
            paren_depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == ")":
            if paren_depth > 0:
                paren_depth -= 1
            buf.append(ch)
            i += 1
            continue
        if ch.isspace() and paren_depth == 0:
            if buf:
                tokens.append("".join(buf))
                buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    if buf:
        tokens.append("".join(buf))
    return tokens


def _strip_outer_wrappers(expr: str) -> str:
    s = str(expr or "").strip()
    changed = True
    while changed and len(s) >= 2:
        changed = False
        if s[0] == "(" and s[-1] == ")":
            depth = 0
            balanced = True
            for idx, ch in enumerate(s):
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0 and idx < len(s) - 1:
                        balanced = False
                        break
            if balanced and depth == 0:
                s = s[1:-1].strip()
                changed = True
                continue
        if (s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'"):
            s = s[1:-1].strip()
            changed = True
    return s


def _has_parent_traversal(expr: str) -> bool:
    """剥离引号与常见运算符/空白后严格拦截任何 `..` 路径穿越。"""
    cleaned = re.sub(r"[\"'`+;,()|\s]+", "", str(expr or ""))
    return ".." in cleaned


def _strip_single_outer_pair(expr: str) -> str:
    s = str(expr or "").strip()
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")):
        return s[1:-1].strip()
    return s


def _is_temp_root_expr(expr: str, temp_root_vars: Set[str]) -> bool:
    """匹配明确的系统临时根目录表达式（仅用于 Join-Path base，绝不直接作为写/删目标）。"""
    s = _strip_outer_wrappers(expr)
    if not s or _has_parent_traversal(s):
        return False
    if any(ch in s for ch in (";", "|", ",", "`", "+", "<", ">", "\r", "\n")):
        return False
    if "$(" in s:
        return False
    if _TEMP_DOTNET_GETTEMP_ROOT_RE.fullmatch(s):
        return True
    if _TEMP_ROOT_ENV_RE.fullmatch(s) or _TEMP_POSIX_ROOT_RE.fullmatch(s):
        return True
    m_var = re.fullmatch(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?", s)
    if m_var and m_var.group(1).lower() in temp_root_vars:
        return True
    return False


def _is_safe_temp_subpath_expr(
    expr: str,
    temp_root_vars: Set[str],
    temp_subpath_vars: Set[str],
    allow_mktemp: bool = False,
) -> bool:
    """严格判定表达式是否为临时目录下的安全**子路径**（fail-closed：任何可疑字符/复合表达式一律 False）。"""
    raw = str(expr or "").strip()
    if not raw or "," in raw or _has_parent_traversal(raw):
        return False
    s = _strip_outer_wrappers(raw)
    if not s or "," in s or _has_parent_traversal(s):
        return False

    # mktemp 结果仅允许在变量赋值 RHS 识别为新建临时子路径
    if allow_mktemp and re.fullmatch(r"\$\(\s*mktemp(?:\s+-[a-zA-Z0-9]+|\s+['\"]?[A-Za-z0-9_./-]+['\"]?)*\s*\)", s, flags=re.IGNORECASE):
        return True

    if any(ch in s for ch in (";", "|", "`", "+", "<", ">", "\r", "\n")):
        return False
    if "$(" in s:
        return False

    # PowerShell Join-Path <root-or-subpath> <safe-child>
    if re.match(r"^join-path\b", s, flags=re.IGNORECASE):
        jp_tokens = _tokenize_shell_args(s)
        pos_args: List[str] = []
        idx = 1
        base_arg = ""
        child_arg = ""
        while idx < len(jp_tokens):
            tok = jp_tokens[idx]
            tl = tok.lower()
            if tl == "-path" and idx + 1 < len(jp_tokens):
                base_arg = jp_tokens[idx + 1]
                idx += 2
                continue
            if tl == "-childpath" and idx + 1 < len(jp_tokens):
                child_arg = jp_tokens[idx + 1]
                idx += 2
                continue
            if tok.startswith("-"):
                return False
            pos_args.append(tok)
            idx += 1
        if not base_arg and pos_args:
            base_arg = pos_args[0]
            pos_args = pos_args[1:]
        if not child_arg and pos_args:
            child_arg = pos_args[0]
            pos_args = pos_args[1:]
        if pos_args or not base_arg or not child_arg:
            return False
        base_ok = _is_temp_root_expr(base_arg, temp_root_vars) or _is_safe_temp_subpath_expr(
            base_arg, temp_root_vars, temp_subpath_vars, allow_mktemp=False
        )
        if not base_ok:
            return False
        c_clean = _strip_single_outer_pair(child_arg)
        if not c_clean or _has_parent_traversal(c_clean):
            return False
        if _RENAME_BAD_CHARS_RE.search(c_clean):
            return False
        return True

    # 拒绝其他任何含括号的表达式（如 GetTempPath() 裸根或子表达式）
    if "(" in s or ")" in s:
        return False

    # 环境变量临时子路径 ($env:TEMP\sub / %TEMP%\sub / $TMPDIR/sub) 或 POSIX /tmp/sub（严禁裸根目录）
    if _TEMP_SUBPATH_ENV_RE.fullmatch(s) or _TEMP_POSIX_SUBPATH_RE.fullmatch(s):
        return True

    # 同一命令中已确认指向临时子路径的变量 ($tmp / $tmp\foo / ${tmp}/foo)
    m_var = re.fullmatch(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?(?:[\\/][^\\/;,\|`$()+<>\r\n]+(?:[\\/][^\\/;,\|`$()+<>\r\n]+)*)?", s)
    if m_var and m_var.group(1).lower() in temp_subpath_vars:
        return True

    return False


def _update_temp_vars_from_assignment(
    stmt: str,
    temp_root_vars: Set[str],
    temp_subpath_vars: Set[str],
) -> None:
    m_ps = _PS_VAR_ASSIGN_RE.match(stmt)
    if m_ps:
        var_name = m_ps.group(1).lower()
        rhs = m_ps.group(2).strip()
        temp_root_vars.discard(var_name)
        temp_subpath_vars.discard(var_name)
        if _is_safe_temp_subpath_expr(rhs, temp_root_vars, temp_subpath_vars, allow_mktemp=False):
            temp_subpath_vars.add(var_name)
        elif _is_temp_root_expr(rhs, temp_root_vars):
            temp_root_vars.add(var_name)
        return
    m_px = _POSIX_VAR_ASSIGN_RE.match(stmt)
    if m_px:
        var_name = m_px.group(1).lower()
        rhs = m_px.group(2).strip()
        temp_root_vars.discard(var_name)
        temp_subpath_vars.discard(var_name)
        if _is_safe_temp_subpath_expr(rhs, temp_root_vars, temp_subpath_vars, allow_mktemp=True):
            temp_subpath_vars.add(var_name)
        elif _is_temp_root_expr(rhs, temp_root_vars):
            temp_root_vars.add(var_name)


def _extract_redirects_outside_quotes(stmt: str) -> List[str]:
    """引号感知扫描语句中引号外的所有重定向目标（覆盖 > / >> / 1> / 2> / &> / *> 及引号目标）。

    排除真正的无文件落盘重定向（2>&1 / 1>&2 / >&2 / /dev/null / $null / NUL）。
    未闭合引号或悬空重定向返回非法占位字符串以触发 fail-closed 告警。
    """
    targets: List[str] = []
    quote = ""
    i = 0
    n = len(stmt)
    while i < n:
        ch = stmt[i]
        if quote:
            if quote == "'" and ch == "'":
                if i + 1 < n and stmt[i + 1] == "'":
                    i += 2
                    continue
                quote = ""
            elif quote == '"':
                if ch == "\\" and i + 1 < n:
                    i += 2
                    continue
                if ch == '"':
                    quote = ""
            i += 1
            continue

        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if ch == "<" and i + 1 < n and stmt[i + 1] == "<":
            i += 2
            continue
        if ch == ">":
            prev_ch = stmt[i - 1] if i > 0 else ""
            if prev_ch in ("<", "=", "-", "!"):
                i += 1
                continue
            j = i + 1
            if j < n and stmt[j] == ">":
                j += 1
            if j < n and stmt[j] == "=":
                i = j + 1
                continue
            while j < n and stmt[j] in (" ", "\t"):
                j += 1
            if j >= n:
                targets.append("")
                break
            if stmt[j] in ("'", '"'):
                tq = stmt[j]
                k = j + 1
                closed = False
                while k < n:
                    if tq == "'" and stmt[k] == "'":
                        if k + 1 < n and stmt[k + 1] == "'":
                            k += 2
                            continue
                        k += 1
                        closed = True
                        break
                    if tq == '"':
                        if stmt[k] == "\\" and k + 1 < n:
                            k += 2
                            continue
                        if stmt[k] == '"':
                            k += 1
                            closed = True
                            break
                    k += 1
                if not closed:
                    targets.append("<UNCLOSED_QUOTE>")
                    break
                raw_tgt = stmt[j:k]
                i = k
            else:
                k = j
                while k < n and not stmt[k].isspace() and stmt[k] not in (";", "|", "&", "<", ">"):
                    if stmt[k] == "&" and k == j:
                        k += 1
                        continue
                    k += 1
                # 处理 2>&1 / >&2 这类紧跟在 > 后的 &digit
                if k == j and stmt[j] == "&":
                    k = j + 1
                    while k < n and stmt[k].isdigit():
                        k += 1
                raw_tgt = stmt[j:k]
                i = k

            stripped_lower = _strip_single_outer_pair(raw_tgt).lower()
            if re.fullmatch(r"&\d+", raw_tgt):
                continue
            if stripped_lower in ("/dev/null", "$null", "nul"):
                continue
            targets.append(raw_tgt)
            continue
        i += 1
    return targets


def _all_redirects_are_temp(
    stmt: str,
    temp_root_vars: Set[str],
    temp_subpath_vars: Set[str],
) -> bool:
    """Fail-closed：仅当成功解析出非空重定向目标且全部是安全临时子路径时才返回 True。"""
    targets = _extract_redirects_outside_quotes(stmt)
    if not targets:
        return False
    return all(
        _is_safe_temp_subpath_expr(t, temp_root_vars, temp_subpath_vars, allow_mktemp=False)
        for t in targets
    )


def _value_is_safe_literal(val: str) -> bool:
    raw = str(val or "").strip()
    if _VALUE_UNSAFE_RE.search(raw):
        return False
    # 非单引号字面量禁止括号，防止 $(...) / (Set-Content ...) 注入
    is_single_quoted = len(raw) >= 2 and raw[0] == "'" and raw[-1] == "'" and "'" not in raw[1:-1].replace("''", "")
    if not is_single_quoted and ("(" in raw or ")" in raw):
        return False
    return True


def _ps_cmdlet_targets_temp_only(
    seg: str,
    temp_root_vars: Set[str],
    temp_subpath_vars: Set[str],
) -> bool:
    """Fail-closed 校验单条 PowerShell 管道段是否仅安全操作临时子路径。"""
    if "$(" in seg or "`" in seg:
        return False
    tokens = _tokenize_shell_args(seg)
    if not tokens:
        return False
    # 严格要求写 cmdlet 位于管道段首个 token（支持模块前缀如 Microsoft.PowerShell.Management\Set-Content）
    m_cmd = _PS_WRITE_CMDLET_FULL_RE.fullmatch(tokens[0])
    if not m_cmd:
        return False
    cmd_name = m_cmd.group(1).lower()

    args = tokens[1:]
    path_vals: List[str] = []
    dest_vals: List[str] = []
    name_vals: List[str] = []
    newname_vals: List[str] = []
    other_vals: List[str] = []
    has_value_flag = False
    pos_args: List[str] = []
    value_flags = {
        "-value", "-encoding", "-itemtype", "-type", "-inputobject",
        "-width", "-erroraction", "-warningaction", "-informationaction",
        "-filter", "-include", "-exclude", "-delimiter",
    }
    i = 0
    while i < len(args):
        tok = args[i]
        tl = tok.lower()
        if tl in ("-path", "-filepath", "-literalpath"):
            if i + 1 >= len(args):
                return False
            path_vals.append(args[i + 1])
            i += 2
            continue
        if tl == "-destination":
            if i + 1 >= len(args):
                return False
            dest_vals.append(args[i + 1])
            i += 2
            continue
        if tl == "-name":
            if i + 1 >= len(args):
                return False
            name_vals.append(args[i + 1])
            i += 2
            continue
        if tl == "-newname":
            if i + 1 >= len(args):
                return False
            newname_vals.append(args[i + 1])
            i += 2
            continue
        if tl in value_flags:
            if i + 1 >= len(args):
                return False
            if tl in ("-value", "-inputobject"):
                has_value_flag = True
            other_vals.append(args[i + 1])
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        pos_args.append(tok)
        i += 1

    # 校验所有值参数不含子表达式 / 命令分隔符
    for ov in other_vals:
        if not _value_is_safe_literal(ov):
            return False

    # 校验 -Name / -NewName 不含穿越、路径分隔符、盘符或变量
    for nv in name_vals + newname_vals:
        nc = _strip_single_outer_pair(nv)
        if not nc or _has_parent_traversal(nc) or _RENAME_BAD_CHARS_RE.search(nc):
            return False

    # 任何目标参数或位置目标包含逗号（数组多目标）直接 fail-closed
    for tv in path_vals + dest_vals:
        if "," in tv:
            return False

    if cmd_name == "move-item":
        srcs: List[str] = list(path_vals)
        dsts: List[str] = list(dest_vals)
        rem_pos = list(pos_args)
        if not srcs and rem_pos:
            srcs.append(rem_pos.pop(0))
        if not dsts and rem_pos:
            dsts.append(rem_pos.pop(0))
        if rem_pos or not srcs or not dsts:
            return False
        if any("," in v for v in srcs + dsts):
            return False
        return all(
            _is_safe_temp_subpath_expr(v, temp_root_vars, temp_subpath_vars, allow_mktemp=False)
            for v in srcs + dsts
        )

    if cmd_name == "copy-item":
        dsts = list(dest_vals)
        rem_pos = list(pos_args)
        if not path_vals and rem_pos:
            rem_pos.pop(0)  # 源路径
        if not dsts and rem_pos:
            dsts.append(rem_pos.pop(0))
        if rem_pos or not dsts:
            return False
        if any("," in v for v in dsts):
            return False
        return all(
            _is_safe_temp_subpath_expr(v, temp_root_vars, temp_subpath_vars, allow_mktemp=False)
            for v in dsts
        )

    if cmd_name == "rename-item":
        targets: List[str] = list(path_vals)
        rem_pos = list(pos_args)
        if not targets and rem_pos:
            targets.append(rem_pos.pop(0))
        if not newname_vals and rem_pos:
            nn = _strip_single_outer_pair(rem_pos.pop(0))
            if not nn or _has_parent_traversal(nn) or _RENAME_BAD_CHARS_RE.search(nn):
                return False
        if rem_pos or not targets:
            return False
        if any("," in v for v in targets):
            return False
        return all(
            _is_safe_temp_subpath_expr(v, temp_root_vars, temp_subpath_vars, allow_mktemp=False)
            for v in targets
        )

    # Set-Content / Add-Content / Out-File / New-Item / Remove-Item / Clear-Content
    targets = list(path_vals)
    if targets:
        if pos_args:
            # 仅在未传 -Value 的 Set-Content/Add-Content 上不允许多余位置目标；稳妥起见全部 fail-closed
            if cmd_name in ("remove-item", "clear-content", "new-item", "out-file") or has_value_flag or len(pos_args) > 1:
                return False
            if not _value_is_safe_literal(pos_args[0]):
                return False
    else:
        if not pos_args:
            return False
        if cmd_name in ("set-content", "add-content") and not has_value_flag and len(pos_args) == 2:
            if not _value_is_safe_literal(pos_args[1]):
                return False
            targets = [pos_args[0]]
        else:
            targets = list(pos_args)

    if any("," in v for v in targets):
        return False
    return all(
        _is_safe_temp_subpath_expr(v, temp_root_vars, temp_subpath_vars, allow_mktemp=False)
        for v in targets
    )


def _posix_cmd_targets_temp_only(
    seg: str,
    temp_root_vars: Set[str],
    temp_subpath_vars: Set[str],
) -> bool:
    """Fail-closed 校验单条 POSIX 管道段是否仅安全操作临时子路径。"""
    if "$(" in seg or "`" in seg:
        return False
    if _POSIX_INPLACE_EDIT_RE.search(seg):
        return False
    m = _POSIX_WRITE_CMD_RE.match(seg.strip())
    if not m:
        return False
    cmd_name = m.group(1).lower()
    tokens = _tokenize_shell_args(seg.strip())
    start_idx = 2 if tokens and tokens[0].lower() == "sudo" else 1
    args = tokens[start_idx:]

    pos_args: List[str] = []
    target_dir = ""
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--":
            pos_args.extend(args[i + 1 :])
            break
        if cmd_name == "truncate" and tok in ("-s", "--size", "-r", "--reference") and i + 1 < len(args):
            i += 2
            continue
        if cmd_name in ("cp", "mv") and tok in ("-t", "--target-directory") and i + 1 < len(args):
            target_dir = args[i + 1]
            i += 2
            continue
        if tok.startswith("-") and tok != "-":
            i += 1
            continue
        pos_args.append(tok)
        i += 1

    if cmd_name in ("rm", "mkdir", "rmdir", "touch", "truncate", "tee"):
        return bool(pos_args) and all(
            _is_safe_temp_subpath_expr(p, temp_root_vars, temp_subpath_vars, allow_mktemp=False)
            for p in pos_args
        )
    if cmd_name == "mv":
        # mv 必须同时校验所有源路径与目标路径都位于安全临时子路径内
        if target_dir:
            return bool(pos_args) and _is_safe_temp_subpath_expr(target_dir, temp_root_vars, temp_subpath_vars, allow_mktemp=False) and all(
                _is_safe_temp_subpath_expr(p, temp_root_vars, temp_subpath_vars, allow_mktemp=False)
                for p in pos_args
            )
        return len(pos_args) >= 2 and all(
            _is_safe_temp_subpath_expr(p, temp_root_vars, temp_subpath_vars, allow_mktemp=False)
            for p in pos_args
        )
    if cmd_name == "cp":
        if target_dir:
            return _is_safe_temp_subpath_expr(target_dir, temp_root_vars, temp_subpath_vars, allow_mktemp=False)
        return len(pos_args) >= 2 and _is_safe_temp_subpath_expr(pos_args[-1], temp_root_vars, temp_subpath_vars, allow_mktemp=False)
    if cmd_name in ("chmod", "chown"):
        return len(pos_args) >= 2 and all(
            _is_safe_temp_subpath_expr(p, temp_root_vars, temp_subpath_vars, allow_mktemp=False)
            for p in pos_args[1:]
        )
    return False


def _cmd_basename_lower(token: str) -> str:
    cleaned = _strip_single_outer_pair(token).replace("\\", "/")
    return cleaned.rsplit("/", 1)[-1].lower()


def _git_config_args_is_write(args: List[str]) -> bool:
    """严格判定 `git config` 参数是否为写操作或未知危险操作（fail-closed）。"""
    mode = ""
    pos_args: List[str] = []
    after_double_dash = False
    i = 0
    while i < len(args):
        raw = args[i]
        tok = _strip_single_outer_pair(raw)
        if after_double_dash:
            pos_args.append(tok)
            i += 1
            continue
        if tok == "--":
            after_double_dash = True
            i += 1
            continue
        tok_low = tok.lower()
        if tok_low in _GIT_CONFIG_WRITE_FLAGS:
            return True
        if tok_low in _GIT_CONFIG_READONLY_MODES:
            mode = tok_low
            i += 1
            continue
        if tok_low in _GIT_CONFIG_SAFE_FLAGS_NO_ARG:
            i += 1
            continue
        if tok_low in _GIT_CONFIG_SAFE_FLAGS_WITH_ARG:
            i += 2
            continue
        if any(tok_low.startswith(f + "=") for f in _GIT_CONFIG_SAFE_FLAGS_WITH_ARG):
            i += 1
            continue
        if tok.startswith("-"):
            # 未知短/长选项（含合并短选项如 -le）一律 fail-closed 视作写风险
            return True
        pos_args.append(tok)
        i += 1

    if mode in ("--list", "-l"):
        return len(pos_args) != 0
    if mode in ("--get", "--get-all", "--get-regexp", "--get-urlmatch"):
        return not (1 <= len(pos_args) <= 2)
    # 兼容 Git 2.46+ 子命令形式
    if pos_args and pos_args[0].lower() in _GIT_CONFIG_WRITE_SUBCMDS:
        return True
    # 无显式只读模式标志：仅放行严格单参数 `<section.key>` 查询
    if len(pos_args) == 1 and _GIT_CONFIG_KEY_RE.fullmatch(pos_args[0]):
        return False
    return True


def _git_tokens_is_write(args: List[str]) -> bool:
    """解析真实 `git` 调用的参数列表，精确判定是否包含写操作。"""
    i = 0
    n = len(args)
    while i < n:
        tok = _strip_single_outer_pair(args[i])
        if tok == "--":
            i += 1
            break
        tok_low = tok.lower()
        if tok_low in _GIT_DANGEROUS_GLOBAL_OPTS or any(
            tok_low.startswith(opt + "=") for opt in _GIT_DANGEROUS_GLOBAL_OPTS
        ):
            return True
        if tok in _GIT_GLOBAL_OPTS_WITH_ARG:
            if tok == "-c":
                if i + 1 >= n:
                    return True
                kv = _strip_single_outer_pair(args[i + 1])
                cfg_key = kv.split("=", 1)[0].strip().lower()
                if cfg_key not in _GIT_SAFE_CONFIG_OVERRIDE_KEYS:
                    return True
            i += 2
            continue
        if tok.startswith("-c") and len(tok) > 2:
            kv = tok[2:]
            cfg_key = kv.split("=", 1)[0].strip().lower()
            if cfg_key not in _GIT_SAFE_CONFIG_OVERRIDE_KEYS:
                return True
            i += 1
            continue
        if tok.startswith("-C") and len(tok) > 2:
            i += 1
            continue
        if any(tok.startswith(opt + "=") for opt in _GIT_GLOBAL_OPTS_WITH_ARG if opt.startswith("--")):
            i += 1
            continue
        if tok.startswith("-"):
            i += 1
            continue
        break

    if i >= n:
        return False

    subcmd = _strip_single_outer_pair(args[i]).lower()
    rest = [_strip_single_outer_pair(t) for t in args[i + 1 :]]

    if subcmd in _GIT_WRITE_SUBCOMMANDS:
        return True

    if subcmd == "stash":
        # 紧随 stash 后的首个参数必须直接为 list/show，此前出现任何选项（如 -m list / -u list）一律判写
        if not rest:
            return True
        sub_action = rest[0].lower()
        if sub_action not in _GIT_STASH_READONLY_SUBCMDS:
            return True
        if any(_GIT_OUTPUT_OPT_RE.match(t) for t in rest[1:]):
            return True
        return False

    if subcmd in ("diff", "log", "show", "archive"):
        for t in rest:
            tl = t.lower()
            if _GIT_OUTPUT_OPT_RE.match(tl):
                return True
            if subcmd == "archive" and (tl == "-o" or (tl.startswith("-o") and not tl.startswith("--"))):
                return True
        return False

    if subcmd == "config":
        return _git_config_args_is_write(rest)

    if subcmd == "worktree":
        for t in rest:
            if t == "--":
                break
            if t.startswith("-"):
                continue
            return t.lower() in _GIT_WORKTREE_WRITE_SUBCMDS
        return False

    if subcmd == "notes":
        for t in rest:
            if t == "--":
                break
            if t.startswith("-"):
                continue
            return t.lower() in _GIT_NOTES_WRITE_SUBCMDS
        return False

    if subcmd == "submodule":
        for t in rest:
            if t == "--":
                break
            if t.startswith("-"):
                continue
            return t.lower() not in _GIT_SUBMODULE_READONLY_SUBCMDS
        return False

    if subcmd == "maintenance":
        for t in rest:
            if t == "--":
                break
            if t.startswith("-"):
                continue
            return t.lower() in _GIT_MAINTENANCE_WRITE_SUBCMDS
        return False

    if subcmd == "bundle":
        for t in rest:
            if t == "--":
                break
            if t.startswith("-"):
                continue
            return t.lower() in _GIT_BUNDLE_WRITE_SUBCMDS
        return False

    if subcmd == "branch":
        has_readonly_flag = False
        pos_args: List[str] = []
        after_dd = False
        for t in rest:
            if after_dd:
                pos_args.append(t)
                continue
            if t == "--":
                after_dd = True
                continue
            tl = t.lower()
            if tl in (
                "--delete",
                "--move",
                "--copy",
                "--force",
                "--set-upstream-to",
                "--unset-upstream",
                "--edit-description",
                "--create-reflog",
            ) or tl.startswith("--set-upstream-to="):
                return True
            if tl in _GIT_BRANCH_READONLY_FLAGS or any(
                tl.startswith(f + "=") for f in ("--contains", "--no-contains", "--merged", "--no-merged", "--points-at")
            ):
                has_readonly_flag = True
                continue
            if t.startswith("-") and not t.startswith("--"):
                if any(ch in "dDmMcCf" for ch in t[1:]):
                    return True
                if "l" in t[1:]:
                    has_readonly_flag = True
                continue
            if not t.startswith("-"):
                pos_args.append(t)
        if pos_args and not has_readonly_flag:
            return True
        return False

    if subcmd == "tag":
        has_readonly_flag = False
        pos_args = []
        after_dd = False
        for t in rest:
            if after_dd:
                pos_args.append(t)
                continue
            if t == "--":
                after_dd = True
                continue
            tl = t.lower()
            if tl in ("--annotate", "--delete", "--force", "--sign", "--message", "--file") or any(
                tl.startswith(opt + "=") for opt in ("--message", "--file")
            ):
                return True
            if tl in _GIT_TAG_READONLY_FLAGS or any(
                tl.startswith(f + "=") for f in ("--contains", "--no-contains", "--merged", "--no-merged", "--points-at")
            ):
                has_readonly_flag = True
                continue
            if t.startswith("-") and not t.startswith("--"):
                if any(ch in "adfsumF" for ch in t[1:]):
                    return True
                if any(ch in "lvn" for ch in t[1:]):
                    has_readonly_flag = True
                continue
            if not t.startswith("-"):
                pos_args.append(t)
        if pos_args and not has_readonly_flag:
            return True
        return False

    return False


def _extract_embedded_subcommands(seg: str, ps_backslash_literal: bool = False) -> List[str]:
    """提取引号外 `(...)` / `{...}` 及非单引号内 `$(...)` / POSIX 反引号命令替换文本。"""
    found: List[str] = []
    quote = ""
    i = 0
    n = len(seg)
    while i < n:
        ch = seg[i]
        if quote == "'":
            if ch == "'":
                if i + 1 < n and seg[i + 1] == "'":
                    i += 2
                    continue
                quote = ""
            i += 1
            continue

        if quote == '"':
            if ps_backslash_literal:
                if ch == "`" and i + 1 < n:
                    i += 2
                    continue
                if ch == '"' and i + 1 < n and seg[i + 1] == '"':
                    i += 2
                    continue
                if ch == '"':
                    quote = ""
                    i += 1
                    continue
            else:
                if ch == "\\" and i + 1 < n:
                    i += 2
                    continue
                if ch == '"':
                    quote = ""
                    i += 1
                    continue
                if ch == "`":
                    j = i + 1
                    while j < n:
                        if seg[j] == "\\" and j + 1 < n:
                            j += 2
                            continue
                        if seg[j] == "`":
                            break
                        j += 1
                    if j < n:
                        inner = seg[i + 1 : j].strip()
                        if inner:
                            found.append(inner)
                        i = j + 1
                        continue
            if ch == "$" and i + 1 < n and seg[i + 1] == "(":
                depth = 1
                j = i + 2
                while j < n and depth > 0:
                    if seg[j] == "(":
                        depth += 1
                    elif seg[j] == ")":
                        depth -= 1
                    j += 1
                inner = seg[i + 2 : j - 1].strip() if depth == 0 else seg[i + 2 :].strip()
                if inner:
                    found.append(inner)
                i = j
                continue
            i += 1
            continue

        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue

        if ch == "$" and i + 1 < n and seg[i + 1] == "(":
            depth = 1
            j = i + 2
            while j < n and depth > 0:
                if seg[j] == "(":
                    depth += 1
                elif seg[j] == ")":
                    depth -= 1
                j += 1
            inner = seg[i + 2 : j - 1].strip() if depth == 0 else seg[i + 2 :].strip()
            if inner:
                found.append(inner)
            i = j
            continue

        if ch in ("(", "{"):
            close_ch = ")" if ch == "(" else "}"
            depth = 1
            j = i + 1
            while j < n and depth > 0:
                if seg[j] == ch:
                    depth += 1
                elif seg[j] == close_ch:
                    depth -= 1
                j += 1
            inner = seg[i + 1 : j - 1].strip() if depth == 0 else seg[i + 1 :].strip()
            if inner:
                found.append(inner)
            i = j
            continue

        if ch == "`":
            j = i + 1
            while j < n and seg[j] != "`":
                j += 1
            if j < n:
                inner = seg[i + 1 : j].strip()
                if inner:
                    found.append(inner)
                i = j + 1
                continue

        i += 1
    return found


def _split_single_amp_outside_quotes(seg: str, ps_backslash_literal: bool = False) -> List[str]:
    """切分 cmd 风格的 `cmd1 & cmd2`（保留段首 `&` 调用符与 `>&1` / `&&`）。"""
    parts: List[str] = []
    buf: List[str] = []
    quote = ""
    depth = 0
    i = 0
    n = len(seg)
    while i < n:
        ch = seg[i]
        if quote:
            buf.append(ch)
            if quote == "'" and ch == "'":
                if i + 1 < n and seg[i + 1] == "'":
                    buf.append(seg[i + 1])
                    i += 2
                    continue
                quote = ""
            elif quote == '"':
                if ps_backslash_literal:
                    if ch == "`" and i + 1 < n:
                        buf.append(seg[i + 1])
                        i += 2
                        continue
                    if ch == '"' and i + 1 < n and seg[i + 1] == '"':
                        buf.append(seg[i + 1])
                        i += 2
                        continue
                    if ch == '"':
                        quote = ""
                else:
                    if ch == "\\" and i + 1 < n:
                        buf.append(seg[i + 1])
                        i += 2
                        continue
                    if ch == '"':
                        quote = ""
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch in ("(", "{"):
            depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch in (")", "}") and depth > 0:
            depth -= 1
            buf.append(ch)
            i += 1
            continue
        if ch == "&" and depth == 0:
            prev_nonspace = "".join(buf).strip()
            prev_ch = seg[i - 1] if i > 0 else ""
            next_ch = seg[i + 1] if i + 1 < n else ""
            if prev_nonspace and prev_ch not in (">", "&") and next_ch != "&":
                parts.append(prev_nonspace)
                buf = []
                i += 1
                continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _stmt_has_git_write_track(stmt: str, ps_backslash_literal: bool, _depth: int = 0) -> bool:
    """按指定引号规则单轨解析语句与管道段头，识别真实 `git` 写操作。"""
    if not stmt or _depth > 4:
        return False
    for raw_pipe_seg in _split_shell_quote_aware(stmt, split_pipes=True, ps_backslash_literal=ps_backslash_literal):
        for seg in _split_single_amp_outside_quotes(raw_pipe_seg, ps_backslash_literal=ps_backslash_literal):
            if not seg:
                continue
            for inner in _extract_embedded_subcommands(seg, ps_backslash_literal=ps_backslash_literal):
                if _stmt_has_git_write(inner, _depth + 1):
                    return True
            tokens = _tokenize_shell_args(seg, ps_backslash_literal=ps_backslash_literal)
            if not tokens:
                continue
            idx = 0
            # 跳过段首调用符 `&`、环境变量赋值与常见前缀包装命令
            while idx < len(tokens):
                tok = _strip_single_outer_pair(tokens[idx])
                tok_base = _cmd_basename_lower(tok)
                if tok == "&":
                    idx += 1
                    continue
                if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", tok):
                    idx += 1
                    continue
                if tok_base in ("command", "exec", "time", "call", "builtin"):
                    idx += 1
                    continue
                if tok_base == "env":
                    idx += 1
                    while idx < len(tokens):
                        opt = _strip_single_outer_pair(tokens[idx])
                        if opt == "--":
                            idx += 1
                            break
                        if opt in ("-u", "--unset", "-C", "--chdir"):
                            idx += 2
                            continue
                        if opt in ("-S", "--split-string"):
                            if idx + 1 < len(tokens):
                                split_cmd = _strip_single_outer_pair(tokens[idx + 1])
                                if _stmt_has_git_write(split_cmd, _depth + 1):
                                    return True
                            idx += 2
                            continue
                        if opt.startswith("-") or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", opt):
                            idx += 1
                            continue
                        break
                    continue
                if tok_base in ("sudo", "nice"):
                    idx += 1
                    while idx < len(tokens):
                        opt = _strip_single_outer_pair(tokens[idx])
                        if opt in ("-u", "-g", "-n", "-h", "-C", "-p"):
                            idx += 2
                            continue
                        if opt.startswith("-"):
                            idx += 1
                            continue
                        break
                    continue
                break
            if idx >= len(tokens):
                continue
            cmd_name = _cmd_basename_lower(tokens[idx])
            if cmd_name in ("git", "git.exe"):
                if _git_tokens_is_write(tokens[idx + 1 :]):
                    return True
            elif cmd_name in ("iex", "invoke-expression"):
                tail_tokens = tokens[idx + 1 :]
                if tail_tokens and _strip_single_outer_pair(tail_tokens[0]).lower() == "-command":
                    tail_tokens = tail_tokens[1:]
                if tail_tokens:
                    if _stmt_has_git_write(_strip_single_outer_pair(tail_tokens[0]), _depth + 1):
                        return True
                    if len(tail_tokens) > 1 and _stmt_has_git_write(" ".join(tail_tokens), _depth + 1):
                        return True
            elif cmd_name in _SHELL_WRAPPER_NAMES:
                is_posix_sh = cmd_name in ("bash", "sh", "zsh")
                is_cmd_sh = cmd_name in ("cmd", "cmd.exe")
                for j in range(idx + 1, len(tokens)):
                    flag = _strip_single_outer_pair(tokens[j]).lower()
                    matched_exec_flag = (
                        (is_posix_sh and (flag == "-c" or bool(re.fullmatch(r"-[a-z]*c[a-z]*", flag))))
                        or (is_cmd_sh and flag in ("/c", "/k", "-c", "-k"))
                        or (not is_posix_sh and not is_cmd_sh and flag in ("-c", "-command", "-encodedcommand", "-enc"))
                    )
                    if not matched_exec_flag:
                        continue
                    tail_tokens = tokens[j + 1 :]
                    if not tail_tokens:
                        break
                    if flag in ("-encodedcommand", "-enc") and not is_posix_sh and not is_cmd_sh:
                        import base64
                        raw_b64 = _strip_single_outer_pair(tail_tokens[0])
                        try:
                            decoded = base64.b64decode(raw_b64, validate=True).decode("utf-16le", errors="strict")
                        except Exception:
                            decoded = ""
                        if decoded and _stmt_has_git_write(decoded, _depth + 1):
                            return True
                        break
                    # 统一递归检测剩余整段（修复无引号 -Command git reset --hard / cmd /c git add . 截断）
                    if _stmt_has_git_write(_strip_single_outer_pair(tail_tokens[0]), _depth + 1):
                        return True
                    if len(tail_tokens) > 1 and _stmt_has_git_write(" ".join(tail_tokens), _depth + 1):
                        return True
                    break
    return False


def _stmt_has_git_write(stmt: str, _depth: int = 0) -> bool:
    """fail-closed 双轨扫描：同时按 POSIX 与 PowerShell 双引号规则检测真实 `git` 写操作。"""
    if not stmt or _depth > 4:
        return False
    return _stmt_has_git_write_track(stmt, ps_backslash_literal=False, _depth=_depth) or _stmt_has_git_write_track(
        stmt, ps_backslash_literal=True, _depth=_depth
    )


def detect_readonly_shell_write_warnings(
    events: List[Dict[str, Any]],
    after_step: int = -1,
) -> List[Dict[str, Any]]:
    """启发式扫描只读员工本轮 run_command 中的明显写文件/删文件/Git写操作，提醒控制台复核。

    严格 Fail-Closed 降噪原则：
    - 仅放行无落盘重定向的纯 PowerShell here-string / POSIX heredoc / python -c 管道；
    - 仅放行仅设置进程优先级（PriorityClass = 'BelowNormal'）及 100% 证实仅针对临时目录**子路径**
      （$env:TEMP\\sub / Join-Path GetTempPath() sub / /tmp/sub / $TMPDIR/sub / mktemp）的操作；
    - Git 写命令按引号感知的命令段头与子命令语义精确判定，放行只读 `git config`（含严格单参数
      `<section.key>` 查询）与 `git stash list/show`，继续拦截真实写操作与命令拼接绕过；
    - 任何未知目标、解析失败、逗号多目标、子表达式 $(...)、反引号、路径穿越 ..、移出工作区、
      删除临时根目录本身或 Git 写命令一律 fail-closed 保留告警。
    """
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
            stmts = _split_shell_quote_aware(sanitized_cmd, split_pipes=False)
            temp_root_vars: Set[str] = set()
            temp_subpath_vars: Set[str] = set()
            matched_reasons: List[str] = []
            seen_reasons: Set[str] = set()

            def _add_reason(lbl: str) -> None:
                if lbl not in seen_reasons:
                    seen_reasons.add(lbl)
                    matched_reasons.append(lbl)

            for stmt in stmts:
                _update_temp_vars_from_assignment(stmt, temp_root_vars, temp_subpath_vars)

                # 1) 引号感知全量重定向扫描（覆盖 > / >> / 1> / 2> / &> / *> 与引号目标）
                redir_targets = _extract_redirects_outside_quotes(stmt)
                if redir_targets and not all(
                    _is_safe_temp_subpath_expr(t, temp_root_vars, temp_subpath_vars, allow_mktemp=False)
                    for t in redir_targets
                ):
                    _add_reason("shell_redirect_write")

                # 2) Git 写命令语义检查（引号感知段头解析，消除搜索/打印引号正文与只读查询误报）
                if _stmt_has_git_write(stmt):
                    _add_reason("git_write_command")

                # 3) 其他写命令模式扫描（严格 fail-closed）
                for label, pat in READONLY_SHELL_WRITE_PATTERNS:
                    if label in ("shell_redirect_write", "git_write_command"):
                        continue
                    if not re.search(pat, stmt, flags=re.IGNORECASE):
                        continue
                    if label == "powershell_file_write":
                        pipe_segs = _split_shell_quote_aware(stmt, split_pipes=True)
                        ps_hits = [ps for ps in pipe_segs if _PS_WRITE_CMDLET_RE.search(ps)]
                        if ps_hits and all(
                            _ps_cmdlet_targets_temp_only(ps, temp_root_vars, temp_subpath_vars)
                            for ps in ps_hits
                        ):
                            continue
                    elif label == "posix_file_write":
                        pipe_segs = _split_shell_quote_aware(stmt, split_pipes=True)
                        px_hits = [
                            ps for ps in pipe_segs
                            if _POSIX_WRITE_CMD_RE.match(ps.strip()) or _POSIX_INPLACE_EDIT_RE.search(ps)
                        ]
                        if px_hits and all(
                            _posix_cmd_targets_temp_only(ps, temp_root_vars, temp_subpath_vars)
                            for ps in px_hits
                        ):
                            continue
                    _add_reason(label)

            if matched_reasons:
                warnings.append({
                    "step_index": step if isinstance(step, int) else -1,
                    "reasons": matched_reasons,
                    "command_preview": truncate_text(re.sub(r"\s+", " ", cmd), 160, compact=True),
                })
    return warnings
