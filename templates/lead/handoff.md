## 额度不足时交接给备用负责人（${handoff.backup}）
- ${handoff.quota_note}
- **派活前、验收前、汇报前看到这个提示，就进入交接**，不再开新任务：
  1. 在负责人工作目录写 `HANDOFF.md`：
     - 当前在做哪个项目，`plan.md` 在哪里；
     - 每张卡的状态：已合并、在审、在跑、没开始；
     - 正在跑的会话 ID（`hub status`）；
     - 没合并的分支和 worktree；
     - 下一步做什么；
     - 还在等用户回复的问题。
  2. 通知用户：额度快用完了，交接文件已经写好，请启动备用负责人 ${handoff.backup}（它读同一目录下的 `${handoff.backup_file}`）。
- 额度恢复、用户让我接回来时：
  - 先读 `HANDOFF.md`，备用负责人会把它的进度写回这里；
  - 核对 `hub status --all` 和相关仓库的 git 日志；
  - 然后把文件归档成 `HANDOFF-<时间>.md`。
