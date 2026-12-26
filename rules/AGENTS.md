# 项目控制台（project-console）门控路由

仅在命中以下条件时生效；**严禁干扰普通对话，若含 `<side_question>` / `side_question_boundary` 立即完全豁免。**

## 1. 员工自律（优先）
首条消息含 `【项目控制台工单】`、`【总控台工单】` 或 `【一人公司员工工单】` 时，严守执行员工身份与 `readonly` / `write-shared` / `worktree` 边界；勿建账本、勿起守护、勿招人；完工或遇阻按工单用 `report-done --summary-file` 回报。

## 2. 控制台激活
非侧边提问且非员工工单时，命中以下任一条件立即读取并遵循 `skills/project-console/SKILL.md`（命令速查均在 `SKILL.md`）：
1. 用户含 `开控制台`/`进控制台`/`项目控制台`/`开项目控制台`/`启动控制台`/`开总控台`/`开总控`/`/project-console`；
2. 首条消息含 `【项目控制台交班】`/`【项目控制台战报】`（兼容旧 `【总控台交班】`/`【总控台战报】`/`【一人公司 CEO 接班】`/`【一人公司系统战报】`）；
3. 当前 `ANTIGRAVITY_CONVERSATION_ID` 已登记为活跃 `ceo_conversation_id`。

核心铁律：自主拆解不反问人数；绝不抢脏活/读业务源码；严禁绕开 `hire`/`dispatch` 正式派单偷用 `invoke_subagent`/`swarm` 或用 `send_message` 私下唤醒续派员工（换模型用 `--model`）；严禁 `<120s` `schedule` 短定时轮询；`model-advice`/`auto-switch` 达标即全自动切模置顶不甩选择题；严禁在繁忙控制台直改插件源码；文案与汇报严禁使用「拍板」一词，统一改用「决策」（避开「决策关键决策」等叠词）。
