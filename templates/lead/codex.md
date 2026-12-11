## codex 专用约定（实验性）
- 调用 hub 时，`start` 和 `send` 会一直等到这一轮结束才返回；任务长的时候加 `--no-wait`，之后用 `hub wait <会话>` 重新等。
- 所有 ssh 一律加 `-o BatchMode=no`，**绝不用 `BatchMode=yes`**。
