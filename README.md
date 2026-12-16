# agent-hub

负责人（Claude Code、codex 或 agy）通过 `hub` 给本机和远程机器上的 agent（codex、agy）派活、多轮对话、读回复。
只用 Python 标准库，不需要数据库或队列服务。

安装和配置见 **[INSTALL.md](INSTALL.md)**。

## 角色分工

谁当负责人、哪台机器上的哪个 agent 担任什么角色、用什么模型，都写在配置里（`config/groups/<组>.json`），可以有多套。

| 角色 | 做什么 | 默认权限（`team.json`） |
|---|---|---|
| 负责人 | 写方案、拆任务、做决定、验收、合并、向用户汇报 | 规则写进它的项目说明文件（标记段） |
| 审核员 | 审方案、审任务卡、审代码改动，只提意见 | 只读：codex `--sandbox read-only`，agy `--mode plan` |
| 执行者 | 按任务卡改代码、跑测试 | codex `--sandbox workspace-write`；agy `--mode accept-edits` |

- 派活时，hub 每一轮都会在提示前面附上三段：角色规则（`templates/roles/`）、团队段、运行环境段。
- 运行环境段写的是这台机器的系统、Python、代理、不能在本机运行的目录等，从配置生成。
- 不往任何机器上写身份文件。

## 命令

```bash
hub start <agent> --name N (--text T | --file F) [--group G] [--repo R --worktree [--base B]] [--cwd D] \
          [--rules F] [--schema F] [--no-env] [--no-schema] [--sandbox S] [--mode M] [--model M] [--effort E] \
          [--codex-config K=V]... [--agy-settings S] [--no-wait] [--stall-min 20] [--no-fallback] \
          [--read DIR]... [--diff RANGE]          # 后两个给审核员：放开读目录；配合 --repo 由 hub 生成 diff 文件
hub send  <会话> (--text T | --file F) [--no-wait] [--stall-min 20] [--no-fallback]   # 同一会话的下一轮（codex: exec resume；agy: --conversation）
hub wait  <会话> [--stall-min 20]          # 重新等待正在跑的一轮
hub read  <会话> [--turn N] [--raw]        # 读某一轮的回复、命令、改动的文件
hub status [--all]                         # 所有会话一览
hub web   [--port 8765] [--root DIR] [--show-url] [--new-token]   # 网页配置界面（见下文"网页配置"）
hub stop  <会话>                          # 停止（已做的改动不撤销）
```

- 下面写的 `hub` 指 hub 的完整路径，比如 `~/agent-hub/hub`。安装器不改 PATH，想直接敲 `hub` 就自己加个别名。
- **参数优先级**：命令行 > group 里这个 agent 的配置 > 不传。group 里显式写 `null`，就表示用 agent 自己的配置。group 里缺 `model` 或 `effort` 字段时，hub 拒绝派活。
- `--group`：用哪套 group，默认是 `config/active_group`。续轮自动沿用开会话时的 group。
- `--rules`、`--schema`：替换角色默认的规则和回复格式。`--no-env` 不附团队段和运行环境段。
- `--codex-config K=V`：只对 codex 有效，原样传给 `codex exec -c`，可以重复多次。只作用于这一个会话，不改 config.toml。例如加上 `--codex-config features.memories=false`，就能让这个会话不读写 ~/.codex/memories。
- `--agy-settings`：只对 agy 有效，原样传给 `agy --settings`，可以是执行机器上的文件路径，也可以是内联 JSON。只作用于这一个会话。典型用法是在无人值守的 plan 模式下给只读命令开白名单：`{"permissions":{"allow":["command(ls)","command(grep)"]}}`。
- `--diff <提交范围>`（配合 `--repo`）、`--read <目录>`：给审核员用。`--diff` 让 hub 在执行机器上运行 `git diff <提交范围>`，把输出（含提交列表和改动统计）存成文件，并把路径附在第一轮提示后面；`--read` 放开额外目录的读权限，可以写多个。负责人在提示里只写目的、背景和重点，不用把代码贴进去。路径都写执行机器上的绝对路径。带了这两个参数的任务只能换同一台机器上的备用。
- `start` / `send` 默认**一直等到这一轮结束**才退出，并打印回复摘要。负责人把它放到后台运行，结束时会收到通知。
- 配置了挂载目录时，**命令必须以 hub 的完整路径开头**。路由 hook 只在开头认出它，才会在本机执行；前面加了 `sleep`、`cd` 之类的命令，就会被当成普通命令转到远程执行。

## 文件

| 位置 | 内容 | 进 git |
|---|---|---|
| `team.json` | 角色定义（规则文件、回复格式、sandbox、mode）、负责人类型、各类 agent 支持的参数 | 是 |
| `templates/` | 角色规则、团队段、运行环境段、负责人规则和各类负责人的适配段、回复格式 | 是 |
| `hooks/vy_remote.py` | 路由 hook：挂载目录里的命令转到对应机器执行（Claude Code 下同时拦 Bash 和 Grep/Glob）；支持 Claude Code 和 agy 两种协议，配置有问题时 fail-closed | 是 |
| `install.py`、`wizard.py`、`teamcfg.py` | 安装器、向导和探测、配置加载与渲染 | 是 |
| `config.example/` | 脱敏的配置示例 | 是 |
| `config/` | 你的配置：`machines/`、`groups/`、`active_group`；网页写的 `team.local.json`（角色权限覆盖）、`prompts/<角色>.md`（提示词覆盖）、`backups/`（网页保存前的批次备份） | 否 |
| `webui.py`、`web/index.html` | 网页配置界面 | 是 |
| `.hub/sessions/<会话>.json` | 每个会话一个状态文件：group、agent、机器、开会话时的机器配置快照、会话 ID、轮次、状态 | 否 |
| `.hub/prompts/`、`.hub/turns/` | 每一轮提问的原文；本机 agent 每一轮的输出 | 否 |
| `.hub/quota/` | 额度查询的缓存、"已撞上限"和"不可用"的标记 | 否 |
| `.hub/watch/`、`.hub/stops/` | 后台等待进程的输出；`hub stop` 留下的标记 | 否 |
| `<机器>:~/.agent-hub/turns/` | 远程每一轮的输出、stderr、退出码、启动脚本 | — |
| `<机器>:~/.agent-hub/wt/<会话>` | 任务的 git worktree（分支 `hub/<会话>`） | — |

## 网页配置

```bash
hub web                 # 打印 http://127.0.0.1:8765/#token=...，Ctrl-C 停止
hub web --show-url      # 只打印网址（口令固定，存在 config/web.token，可以存成书签）
hub web --new-token     # 换口令，旧网址立即失效
ssh -L 8765:127.0.0.1:8765 <这台机器>   # 从别的电脑访问时先建端口转发，再打开上面的网址
```

- 能改：当前 group 的 agent（角色、模型、effort、并发、工作目录、备用顺序，增删 agent）、每种 agent 类型的**默认模型**、负责人的备用、当前用哪个 group、角色权限、角色提示词（执行者、审核员、负责人）。
- 不在网页改：机器配置（连接、代理、挂载，用 `install.py`）；负责人的类型、名字、工作目录；回复格式和负责人适配段。
- **默认模型**：group 里写 `"defaults": {"codex": {"model": "...", "effort": "..."}}`，agent 的 `model`/`effort` 写 `"default"` 就用它。加载配置时就换成实际值，hub 其他地方看到的都是实际模型名。
- **角色权限、提示词的覆盖**写在 `config/team.local.json`、`config/prompts/<角色>.md`，不改仓库里的 `team.json` 和模板；"恢复默认"就是删掉覆盖文件。`team.local.json` 只能改 codex 的 sandbox/approval 和 agy 的 mode。
- 保存前用 hub 自己的校验检查、预览要改的每个文件；校验不过不写任何文件。配置在打开页面后被别人改过，保存会被拒绝（409）。每次保存、切换、恢复前把涉及的文件备份成一批，保留最近 20 批。
- 生效：新开的会话全部生效；已有会话续轮时，角色提示词、并发上限、备用生效，模型、effort、权限沿用开会话时的设置；用 `--rules` 开的会话不受提示词修改影响。保存时同时重新生成负责人说明文件和路由 hook（相当于 `install.py --only hook` 和 `--only lead`）。
- 安全：只监听 127.0.0.1，只接受 Host 为 localhost/127.0.0.1/[::1] 的请求；所有接口都要口令（放在网址 `#` 后面，不进服务器日志，页面加载后从地址栏去掉）。口令固定存在 `config/web.token`（权限 0600），第一次启动时生成；`--new-token` 换口令，开着的服务马上生效。

## 可靠性

- 任务在执行机器上后台运行（nohup，Linux 上再加 setsid），ssh 断开不影响。
- 判断一轮是否结束：看退出码文件，并且解析输出确认是否成功；空回复也算失败。
- 进程已经不在、却没有退出码，标为 `uncertain`：先 `hub read` 确认它做了什么，不要直接重跑。
- 长时间（默认 20 分钟，用 `--stall-min` 调，0 关闭）没有新输出时，`start`、`send`、`wait` 会以 `stalled?` 状态退出，提醒去看一眼。任务本身继续运行，后台等待进程也接着等。
- 并发上限有两层：每个 agent 的 `max_running`，按 (group, agent) 统计；机器文件里的 `max_running_total`，按机器跨所有 group 统计。在本机文件锁下统计，满了就在本机排队等空位。
- 状态文件先写临时文件再整体替换，不会出现写了一半的文件。

## 额度不足或 agent 不可用时换备用

用 `config/` 时才有。各 agent 的备用写在 group 里：`"fallback": ["agy-gpu1"]`，可以互为备用：
- 同一台机器上的任何 agent 都可以；
- 另一台机器上的，只限审核员给审核员当备用，而且只接"可以换机器"的任务：只读的审核任务，没有 `--cwd`、`--repo`、`--diff`、`--read`、`--agy-settings`、`--codex-config`。换了机器就用备用自己的派活目录，提示里会说明"读不到的路径要明说"。

**什么算不可用**（只看错误事件、错误字段和 stderr 的错误行，不看 agent 的回复正文）：

| 原因 | 判据 |
|---|---|
| 机器连不上 | ssh 退出码 255，或者写任务文件超时 |
| 所在地区不支持 | 报错里有 `location is not supported` 等 |
| 未登录或认证失败 | 报错或额度查询的输出里有登录提示 |
| 程序启动不了 | codex 起不来；或者退出码 126/127 且 stderr 有 not found 之类（工作目录不存在不算） |
| 连不上模型服务 | 报错里有连接被拒、域名解析失败之类 |

任务本身失败不算；额度查询超时、格式变了也不算。

**派活前**（`start`，以及 `send` 的每一轮）hub 先查这个 agent 的额度，同时看它能不能用：
- 怎么查：
  - codex 通过 `codex app-server` 的 `account/rateLimits/read` 查；
  - agy 用 `agy usage --json` 查，只看这次要用的模型类别（Gemini，或者 Claude 和 GPT）；
  - 远程 agent 通过 ssh 在那台机器上查。
  - 查询结果在 `.hub/quota/` 里缓存 5 分钟；过了重置时间自动作废；没查到额度的不缓存。
- 额度判据：任一窗口剩余低于阈值（机器文件里的 `quota_threshold_percent`，默认 5），或者 codex 返回 `ordinaryUsageAllowed=false`，就算不够。
- 不够或不可用时，依次考虑：
  1. `fallback` 里第一个可用、额度也够的；
  2. 额度低但没用尽的里面剩余最多的；
  3. 查不到状态的备用；
  4. 只剩不可用的：仍然真的试一次，优先原 agent（标记可能过时，不因为它拒绝派活）；
  5. 全部用尽：不派，报错并列出各自的重置时间。
- 只是没查到额度（超时、格式变了）：照常派原 agent，只警告。

**不可用的标记和自动恢复**：
- 发现不可用，就在 `.hub/quota/down__*.json` 里记 10 分钟：ssh 不通记在机器上，其余记在"机器 + agent 类型"上。期间直接派备用，不再等它超时。
- 过期后的下一次派活重新试原 agent。一轮正常做完，或者重新连上机器，立刻清掉对应的标记。

**角色跟着任务走**：
- 备用按这项任务的角色运行，用那个角色的规则和权限。比如 agy 平时是审核员，接手执行者的任务时用 `accept-edits`；codex 接手审核任务时用 `read-only`。
- 原会话是只读的（角色默认，或者显式指定了 `--sandbox read-only`、`--mode plan`），换了类型的备用也只读。
- 权限只作用于这一个会话。

**干到一半额度用完**：一轮结束后，满足下面任一条才算"因额度中断"：
- 输出里有撞上限的报错：codex 的 `turn.failed` 写着 `You’ve hit your usage limit`、`Quota exceeded` 等；agy 写着 `You have exhausted your quota` 等。
- 这一轮失败了，而且绕过缓存复查，确认已经用尽。

只是剩余低于阈值不算；正常结束且没有报错也不算。

**派出以后 agent 不可用**：

| 情况 | 执行任务 | 只读的审核任务 |
|---|---|---|
| 确定没启动（ssh 连不上） | 同机器的备用也连不上，停下报告 | 换备用 |
| 启动命令发出后断开，有没有启动不知道 | `uncertain`，不换，先上机确认 | 换备用 |
| 运行中断线 | 一直等它重新连上，因为任务可能还在跑 | 连续断线 5 分钟后换备用 |
| 这一轮失败，报错或复查说明 agent 不可用 | 换备用，接着做 | 换备用 |

确认要换人后：
- 备用新开一个会话，同一台机器上就在**同一个工作目录**里接着做同一步，用同样的角色。
- 提示前面会附上交接说明：
  - 执行者任务：上一个 agent 执行过的命令、改过的文件，并要求先看 `git status`、`git diff`，在现有改动的基础上接着做；
  - 审核任务：直接重审；
  - 多轮会话：附上原会话第 1 轮的完整请求和最近两轮的原文。

**会话链**：
- 原会话标成 `quota → <新会话>` 或 `down → <新会话>`；派活前就换人的，标成"已由 <新会话> 接替"。
- `hub send <原会话>` 会自动转到链尾；`hub status`、`hub read` 会显示这条链。
- 同一步里已经试过的 agent 不会再切回去，所以互为备用也不会来回切。第一个备用也失败时，会接着试原 agent 排在后面的备用。都试过了就停下来报告，退出码 4；如果原因是不可用，会话保持原来的状态，恢复后可以再 `hub send`。
- `hub stop <原会话>` 会连正在接手的会话一起停；被叫停的会话绝不会再换备用。
- `--no-fallback`：这一次不查额度、不换人、不接手。

**没人等的轮次**：
- 用了 `--no-wait`，或者 `stalled?` 返回以后，hub 留一个后台等待进程（`hub wait --watch`，输出在 `.hub/watch/`），照样自动接手。
- 等待进程意外没了，`hub status` 等命令会补一个。
- 同一会话只有一个等待者（文件锁）。这时再 `hub wait`，会跟着看到整条会话链结束，再打印结果。

**限制**：
- `stalled?` 不参与额度判断：codex 撞上限不退避，agy 最多等 4 分钟，都比 `stalled?` 的阈值短。

**自写自审**：派审核任务时，如果这个 agent 最近 24 小时内做过执行者的任务，hub 会警告。

**负责人额度**：
- 负责人是 Claude Code、而且 hub 是从 Claude Code 里调用的（环境变量 `CLAUDECODE=1`）时，`hub start`、`send`、`status` 会顺带用 `claude -p "/usage"` 查负责人的额度（缓存 5 分钟，不消耗额度；查询失败后 2 分钟内不再查）。`stop`、`read`、`wait` 不查。剩余不到 5% 时，输出里会提示"该交接了"。
- `HUB_NO_LEAD_QUOTA=1` 关掉这项检查。
- 备用负责人见 INSTALL.md。

## 已知注意点

- agy 在无人值守模式下无法请求批准，需要权限的工具调用会被自动拒绝，被拒后可能什么都不输出。审核员规则里要求它只读文件、不运行命令。
- 无人值守的 agy 只能读自己工作区（会话的工作目录）里的文件。要它读别处，派活时用 `--read <目录>`（hub 转成 `agy --add-dir`）；`--repo` 给的仓库本身就是工作区。只放开读，写文件和命令仍然被拒。codex 在只读沙箱里本来就能读任何文件。
- 无人值守的 agy 没有专门的搜索工具，只能通过 `run_command` 搜索。
- macOS 默认没有 `timeout` 和 `setsid`，hub 会按机器文件里的探测结果处理。
