# Changelog

本项目重要变更均记录于此文档。

## [Unreleased]

### Added
- **P1/P2 健壮性与轮岗原子性加固**：
  - `load_state(strict=False)` 支持严格读模式，`update_state()` 强制严格读取：文件存在但损坏/读取报错/非 dict 时直接抛错中止，绝不拿空账本覆盖磁盘真实账本；
  - `cmd_rotate_worker` 改为“先锁内复核 `conversation_id` 落盘新员工，后归档旧对话”（归档失败仅警告不破坏新员工），并彻底清空旧对话 `last_context_usage_pct`/`last_health_level`/`last_seen_step`/`last_diagnosis`/`accepted_at`/`last_marked_read_*`/`rework_round` 等字段，防新员工验收回退读到旧高水位误自动归档；
  - `console_daemon.py` 移除对 `archived` 员工的周期性 `fetch_all_trajectory_summaries()` 重复扫描，仅检查未归档合规 `idle` 员工；
  - `normalize_repo_path()` 补上 `os.path.realpath()` 与 `console_git.py` 对齐，防 Windows 8.3 短路径或软链绕过写锁互斥；
  - `cmd_hire()` 在抢占写锁或创建 worktree 后补齐异常回滚保护（释放写锁、移除 worktree 与新建分支、尽力归档孤儿对话）；
  - `_get_daemon_status()` 与守护启动单实例检查补齐 `console_daemon.py` 命令行校验防 PID 复用误判，PID 文件改为锁内原子写入；
  - `execute_auto_archive_candidates` 与 `cmd_archive_worker` 在两阶段竞态拒写时尽力发起反向补偿 RPC（`archived=False`、还原原标题与标签）并输出冲突诊断；收窄缺失水位补算与验收水位计算的宽泛 `except Exception` 避免静默吞编程级错误。
- **员工全生命周期自动归档与 `cleanup-workers`（新增第 21 个子命令）**：`archive-worker` 默认启用 4 道安全门禁（拦截在途/未清 worktree/持写锁/新鲜未推回报，支持 `--force` 强行越过），新增 `cleanup-workers` 支持单/跨项目按闲置时长、水位 `>=40%`、保留上限批量安全归档；`audit --accept` 水位 `>=40%` 自动归档、`handoff-ceo` 顺带收口旧班超期/偏高水位员工、守护每 15 分钟低频清扫及退出前清场。
- **守护主动 0-Token 切模评估与返工留痕**：新增守护进程低频主动切模评估与 `MODEL_ADVICE_READY` 推送（严格去重、仅在真实送达后落盘冷却、全员空闲无新轮次不重复轰炸以保护 30 分钟优雅退出）；`audit --accept` 留痕返工轮次，完善风险分层提速规则。
- **防 `send_message` 绕单与防吞 `idle` 回报**：明确严禁控制台用 `send_message` 私下唤醒续派在册员工；`report-done` 对 `idle` 员工自动拉回 `review`/`blocked`（对 `archived` 员工留痕并告警不强行复活），守护兜底识别新鲜未推 `idle` 回报防止吞战报。
- **看板与巡检默认折叠已验收空闲员工 + 真实闲置时长展示**：`board` 与 `check` 新增 `--include-idle` 布尔参数（默认 `False`）。已验收正常空闲员工（`status == "idle"` 且 `accepted_at` 非空且无阻塞/启动报错）在 `board` 文本模式折叠为紧凑 1 行并直接展示真实闲置时长与水位，在 `check --all` 文本模式折叠为末尾 1 行摘要；指定 `--worker-id` 或 `--include-idle` 仍全展开，`--json` 输出保持向后兼容。
- **低频维护 CLI 手册拆分**：新增 `skills/project-console/references/cli-reference.md`，将低频维护、守护、校准与体检命令详细参数从 `SKILL.md` 迁移出去以降低常驻上下文开销。
- **标题尾部极简动态活动微标**：新增 `strip_console_activity_badge`、`format_console_activity_title`、`count_console_activity_workers` 与 `sync_console_activity_badge`，当非归档员工处于 `working` / `blocked` 时在控制台标题末尾挂载 ` · 👥N` / ` · 🔴M` / ` · 👥N 🔴M`，全员空闲自动还原纯净标题（兼容剥离历史旧 ` · ⏳N` / ` · ⚠M` 尾标）；状态签名跨进程缓存（无跳变 0 RPC 0 刷盘），派单/续派/轮岗/验收/归档 0 延迟触发，守护巡检与退出清理自动兜底；内置自适应未读蓝点防护（改名前已未读绝不误消，仅改名前已读且异常触发假蓝点时补消）与异常降级容错。
- **开源分享精装**：重写面向外部用户与 Antigravity AI 一键自动安装的 `README.md`，补全全部 21 个 CLI 子命令速查（含 `cleanup-workers` 与 `archive-worker --force` 安全门禁）、快速上手、隐私与模型定制说明及常见 FAQ。
- **工程配套完善**：新增 `.gitattributes`（统一 LF 换行符）、`CHANGELOG.md` 与 GitHub Actions CI（`.github/workflows/ci.yml`，覆盖 `windows-latest` 与 `ubuntu-latest` Python 3.11 全量单元测试）。
- **跨平台测试校验**：核查并确保单元测试在 Windows 与 POSIX（Ubuntu）环境下均兼容通过。

### Changed
- **收紧员工闲置自动归档默认阈值至 30 分钟（`0.5h`）**：`DEFAULT_IDLE_ARCHIVE_HOURS` 从 `4.0` 收紧为 `0.5`，与后台守护 30 分钟空闲优雅退场同步；`handoff-ceo` 顺带清扫旧班员工同步使用 `0.5h`（保持 `high_water_pct=25.0`）；守护进程退出前最终清扫仅在 `idle_exit_sec >= DEFAULT_IDLE_ARCHIVE_HOURS * 3600 - 60` 时启用 60 秒时钟对齐容差，既防验收时间比 `idle_since` 晚几秒漏清，又避免显式设置短 `--idle-exit-minutes` 时提前误归档；同步更新 `SKILL.md`、`cli-reference.md` 与 `README.md`。
- **开源账号模型安全降级**：`resolve_worker_model_spec` 在动态 `GetCascadeModelConfigData` 成功返回非空列表且未显式指定模型时，若默认员工模型未命中则安全降级为 `inherit`（返回空枚举与可读 `fallback_reason`，温和提示配置 `default_worker_model`），不再盲目回退死枚举；动态列表为空或离线时继续保留 `STATIC_MODEL_SPECS` 静态兜底。
- **`SKILL.md` 轻量瘦身与省额守则更新**：主文仅保留高频核心命令速查并指针至 `references/cli-reference.md`；新增“跑完 `board` 勿重复调 `watch-status`”与“仅优先续派热手低水位空闲员工”等省额提醒。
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
