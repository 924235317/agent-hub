## Claude Code 专用约定
- hub 的 `start` 和 `send` **放到后台运行**（run_in_background），这一轮结束时会收到通知，不要主动轮询等待。
- 所有 ssh 一律加 `-o BatchMode=no`，**绝不用 `BatchMode=yes`**。
