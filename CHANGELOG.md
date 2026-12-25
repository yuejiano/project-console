# Changelog

本项目重要变更均记录于此文档。

## [Unreleased]

### Added
- **看板与巡检默认折叠已验收空闲员工 + `[可复用]` 标注**：`board` 与 `check` 新增 `--include-idle` 布尔参数（默认 `False`）。已验收正常空闲员工（`status == "idle"` 且 `accepted_at` 非空且无阻塞/启动报错）在 `board` 文本模式折叠为紧凑 1 行（水位 `< 25%` 显式标 `[可复用]`），在 `check --all` 文本模式折叠为末尾 1 行摘要；指定 `--worker-id` 或 `--include-idle` 仍全展开，`--json` 输出保持向后兼容。
- **低频维护 CLI 手册拆分**：新增 `skills/project-console/references/cli-reference.md`，将低频维护、守护、校准与体检命令详细参数从 `SKILL.md` 迁移出去以降低常驻上下文开销。
- **标题尾部极简动态活动微标**：新增 `strip_console_activity_badge`、`format_console_activity_title`、`count_console_activity_workers` 与 `sync_console_activity_badge`，当非归档员工处于 `working` / `blocked` 时在控制台标题末尾挂载 ` · 👥N` / ` · 🔴M` / ` · 👥N 🔴M`，全员空闲自动还原纯净标题（兼容剥离历史旧 ` · ⏳N` / ` · ⚠M` 尾标）；状态签名跨进程缓存（无跳变 0 RPC 0 刷盘），派单/续派/轮岗/验收/归档 0 延迟触发，守护巡检与退出清理自动兜底；内置自适应未读蓝点防护（改名前已未读绝不误消，仅改名前已读且异常触发假蓝点时补消）与异常降级容错。
- **开源分享精装**：重写面向外部用户与 Antigravity AI 一键自动安装的 `README.md`，补全全部 20 个 CLI 子命令速查、快速上手、隐私与模型定制说明及常见 FAQ。
- **工程配套完善**：新增 `.gitattributes`（统一 LF 换行符）、`CHANGELOG.md` 与 GitHub Actions CI（`.github/workflows/ci.yml`，覆盖 `windows-latest` 与 `ubuntu-latest` Python 3.11 全量单元测试）。
- **跨平台测试校验**：核查并确保单元测试在 Windows 与 POSIX（Ubuntu）环境下均兼容通过。

### Changed
- **开源账号模型安全降级**：`resolve_worker_model_spec` 在动态 `GetCascadeModelConfigData` 成功返回非空列表且未显式指定模型时，若默认员工模型未命中则安全降级为 `inherit`（返回空枚举与可读 `fallback_reason`，温和提示配置 `default_worker_model`），不再盲目回退死枚举；动态列表为空或离线时继续保留 `STATIC_MODEL_SPECS` 静态兜底。
- **`SKILL.md` 轻量瘦身与省额守则更新**：主文仅保留高频核心命令速查并指针至 `references/cli-reference.md`；新增“跑完 `board` 勿重复调 `watch-status`”与“优先复用 `[可复用]` 低水位空闲员工”两条省额提醒。
- **控制台标题硬锁（防旧会话覆盖）**：`handoff-ceo` 与 `auto-switch` 新增 `--allow-custom-title` 开关并保留 `--title` 兼容参数；默认硬锁统一格式 `[项目控制台] 项目名 #N`，未带 `--allow-custom-title` 传入非标 `--title` 时强制忽略并输出 stderr / 非 JSON 提示（JSON 仅在忽略时附带 `ignored_custom_title`）。
- **统一控制台标题规范**：封装 `_format_console_title` 与 `_format_handed_off_title`，所有控制台命名入口（`init --pin`、`handoff-ceo`、`auto-switch`）统一生成 `[项目控制台] 项目名 #N`，已交班旧窗统一为 `[已交班] 项目名 #N`（`cleanup-handoffs` 继续兼容已有 `[已交班]` 前缀的历史窗口）。
- **清理文档诱导与内部痕迹**：移除 `SKILL.md` / `README.md` 中诱导手动覆盖 `--title` 的提示，清理对外文档与主控脚本注释中的旧内部来源表述（代码兼容别名保留并标注 `legacy alias`）。
- **完善许可证与忽略规则**：补全 `LICENSE` 版权信息为 `Copyright (c) 2026 yuejiano`，完善 `.gitignore`（补充 `.env`、`*.log`、`*.pid`、`.vscode/`、`.idea/`、`*.swp` 等）。

### Fixed
- **只读审计误报双杀**：新增 `is_readonly_safe_report_path`，`audit` 对 `readonly` 员工仅放行 `companies/<cid>/tasks/`、`companies/<cid>/tickets/`、本会话 `brain/<conv_id>/report*.txt|summary*.txt` 及系统临时目录安全回报路径，对工作区/`state.json`/`constraints.md`/`worktrees/`/插件源码写入仍 100% 高危拦截；`detect_readonly_shell_write_warnings` 放行纯 heredoc/here-string 管道、`PriorityClass = 'BelowNormal'` 及仅面向临时目录的测试脚本写入与清理，保留工作区写盘与 Git 写命令严格告警。
- **Windows 8.3 短路径审计失配**：将 `console_git.py` 中 `_to_repo_rel_norm` 的路径规范化改为 `os.path.normcase(os.path.realpath(os.path.normpath(...)))`，修复 Windows CI 环境下短路径（如 `RUNNER~1`）与 `git` 返回长路径（如 `runneradmin`）前缀失配导致审计归类错误的问题，并补充跨平台回归单测。

## [1.0.0] - 2026-12

### Added
- **核心协作基线（`v1.0.0-baseline`）**：自主拆解编排、`readonly` / `write-shared` / `worktree` 三档防冲突隔离、零轮询后台守护、高水位透明轮岗、自动置顶交班、精准脏区隔离审计、本地历史校准与只读自迭代体检。
- **稳定性与防撞加固**：中文项目名稳定短哈希 ID、跨进程文件锁 `state_file_lock` 与跨项目同仓写锁互斥、60s 宽限期与首步启动报错透视、后台任务防误判完工、员工前台防卡顿礼让约束与 `--summary-file` 推荐回报规范。
- **架构模块化**：核心脚本拆分为 `console_state.py`、`console_rpc.py`、`console_git.py`、`console_analytics.py`、`console_daemon.py` 与 `console_ctl.py`，并保留 `console_core.py` 向后兼容门面。
- **智能省额与自动化体验**：默认员工 `Gemini Helium (High)` 单模型直跑、近 6 轮窗口 `model-advice` 与 ROI 防横跳门控 `auto-switch` 自动置顶切模、交班默认先落盘后归档旧窗、`cleanup-handoffs` 历史批量补归档及 `clear-unread` 遗留未读小蓝点清理。
