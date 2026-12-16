# 安装 agent-hub

`install.py` 是一个交互式向导。它会：
- 探测本机和远程机器；
- 生成 `config/`；
- 按配置写入路由 hook、负责人的项目说明文件。

**它只写本机文件**。对远程机器只做只读探测，不装软件，也不替你登录。它也不改 `~/.codex/`、`~/.gemini/` 和 shell 配置。

## 1. 准备

| 哪里 | 需要 |
|---|---|
| 本机 | Python ≥ 3.9；负责人用的 agent（Claude Code、codex 或 agy）已经装好、登录过；本机也要派活的 codex / agy（比如全部在本机部署时）同样要装好、登录过 |
| 每台远程机器 | 能用 `ssh -o BatchMode=no <别名> true` 连上（建议在 `~/.ssh/config` 里配好 Host 别名，免密更省事）；要用的 codex / agy 已经装好、登录过；有 `python3` 更好（自检会核对版本） |
| 远程目录挂到本机（可选） | 用 sshfs 之类挂好。负责人在这些目录里的命令，会被路由 hook 转到对应机器上执行 |

登录要你自己做，向导只检测、不代劳：
- codex：在那台机器上运行 `codex login`。
- agy：运行 `agy`，按提示登录。**macOS 上必须在真正的终端里登录**：在 ssh 会话里登录时，token 存成了文件，钥匙串打不开。

## 2. 拿到代码

**已经拿到导出好的目录**，直接跳到下面"放到固定位置"那一步。

要从一台已经装好的机器导出：

```bash
python3 install.py --export /path/to/agent-hub-export
```

- 导出的只有 git 跟踪的文件。
- 导出前会扫描这些文件，查找你配置里的主机名、用户名、家目录、挂载路径和包名。有命中就拒绝导出，并列出位置。
- 加 `--dry-run` 只扫描、不复制。
- 敏感词**只来自当前的 `config/`**。没写进配置的私有信息（比如旧 `hosts.json` 里的主机、你手写在文档里的内部地址）扫不到，对外分享前请再人工看一遍。

> **不要直接把这个仓库推到公开或共享的地方。** 早期提交的历史里有私有信息（旧版 hook 里写死了主机和路径），`--export` 只导出当前文件，不带历史。

把导出的目录放到新机器上的固定位置，比如 `~/agent-hub`。安装后负责人的规则里会写上 hub 的路径，所以装好以后不要再挪。

## 3. 运行向导

```bash
cd ~/agent-hub
python3 install.py             # 每个文件写入前都先显示 diff，问你 [Y/n]
```

- **第一次安装直接运行就好**：每个文件写入前都会先显示 diff，等你确认。
- `--dry-run` 只显示会写什么，不写任何文件，**也不保存你的回答**。第一次安装时 `config/` 还不存在，dry-run 只能预览配置文件，预览不到 hook 和负责人说明文件。它更适合已经装好之后，预览改动。
- 想先完整试一遍，用 `python3 install.py --root /tmp/try`：所有文件都写到这个目录下，不碰真实文件，也不做自检。

向导依次问这些问题：

1. **部署方式**：全部在本机，还是有远程 SSH 机器。
2. **本机**：
   - 是否走代理；
   - 然后探测本机：系统、shell、Python、有没有 `timeout`/`setsid`、codex 和 agy 的版本、登录状态、可用模型。
3. **远程机器**（选了"有远程"时）：
   - 已有的机器可以重新探测；
   - 新机器输入 ssh 别名和名字；
   - 问是否走代理（远程探测会带上这个代理）；
   - 设置挂载目录：本机目录（相对家目录）对应远程的哪个目录；
   - 选一个挂载目录放临时代码；
   - 可选填 import 规则：内联 Python 代码 import 了哪些包时，要转到这台机器上执行。
   - 连不上或探测失败的机器只记警告，其他机器照常继续。
4. **group**（一套 agent 分工，可以有多套）：
   - 负责人：类型（`claude-code` 完整支持；`codex`、`agy` 是实验性的）、名字、工作目录。
     - 工作目录就是你平时启动负责人的目录，负责人说明文件写在这里。
     - 备用负责人（可选）：负责人额度用完时，由你手动启动的另一种 agent，比如 Claude Code 当负责人、codex 当备用。它和负责人在同一个工作目录里各有一份说明文件，所以两者读的文件名必须不同：Claude Code 读 `CLAUDE.md`，codex 和 agy 都读 `AGENTS.md`。
     - 选 `agy` 当负责人要知道：agy 在 hook 脚本**根本起不来**时会放行（fail-open），见 §7。
   - 逐个确认 agent：机器上探测到的 codex / agy 都会列出来。
   - 每个 agent 要定：
     - 角色：审核员或执行者。
     - model 和 effort：从探测到的列表里选，可以手动输入，也可以选 `null`（表示用 agent 自己的配置）。代码里不写死任何模型；列表里标"当前"的只是你上次的选择，或探测列表的第一项。
     - 同时最多跑几个会话。
     - 派活目录。
     - 本机的 agent 还会问是否用登录 shell 运行。它依赖 `~/.profile` 之类加载的环境（PATH、conda）时选 y。
   - 没有登录的 agent 默认不加入；登录好以后再运行向导加上。
   - 额度不足或不可用时的备用：对每个 agent，逐个问"让某个 agent 接手吗"。候选是同一台机器上的 agent；审核员还可以选另一台机器上的审核员（只接审核任务）。
     - 第一次默认同机器的都接手，没有同机器备用的审核员默认加一个另一台机器上的；之后按上次的选择。
     - 全部拒绝时写成 `"fallback": []`，下次不会再默认加上。
     - 手写的"同一个 agent 换模型"条目（`{"agent": "agy-gpu1", "model": "…"}`）原样保留。
5. **写入文件**：路由 hook、负责人说明文件（见 §4）。
6. **自检**：给每个 agent 发一次 ping，核对它回报的角色、Python 版本、是否走代理，和配置一致。

问题里方括号中的是当前值，直接回车就沿用。可以清空的项（socks 代理、import 规则）输入 `-` 清空。

`--yes` 会一律用当前值，不再提问；diff 照样显示，备份照样做。它适合配置已经有了、只想重新生成文件的情况。第一次安装不要用。

## 4. 会写哪些文件

| 文件 | 什么时候写 | 内容 |
|---|---|---|
| `config/machines/<机器>.json` | 总是 | 每台机器一个文件：连接、探测结果、代理、挂载目录 |
| `config/groups/<组>.json`、`config/active_group` | 总是 | 负责人、每个 agent 的角色/模型/effort/并发/派活目录；当前用哪套 |
| `~/.agent-hub/hooks/vy_remote.json`、`vy_remote.py` | 配置了挂载目录，而且负责人有 hook 可用 | 路由表和 hook 脚本 |
| `~/.claude/settings.json` | 配置了挂载目录，且负责人或备用负责人是 claude-code | 只合并 PreToolUse 里的路由 hook 条目（Bash、Grep\|Glob），其他内容不动 |
| `<负责人工作目录>/.agents/hooks.json` | 配置了挂载目录，且负责人是 agy | 同上，条目名 `agent-hub-route` |
| `<负责人工作目录>/CLAUDE.md`（claude-code）或 `AGENTS.md`（codex、agy） | 总是 | 负责人规则，夹在 `<!-- team:begin ... -->` 和 `<!-- team:end -->` 之间，段外的内容不动 |
| 同一个工作目录里，备用负责人读的那份说明文件 | 设了备用负责人 | 同样的规则，外加"你是备用负责人"一段：先读 `HANDOFF.md`；没有它时，按 `plan.md`、`hub status --all`、git 日志恢复现场；结束后把进度写回 `HANDOFF.md` |
| `<负责人工作目录>/.agents/hooks.json` | 备用负责人是 agy，且配置了挂载目录 | 路由 hook 的注册，和 agy 当负责人时一样 |

- 每个文件写入前都显示 diff。
- 已有的文件先备份成 `<文件>.bak-<时间>`。
- 内容没变就不写。所以重复运行是安全的：第二次什么也不写。
- 路由 hook 的写入顺序是路由表 → 脚本 → 注册。前一步没写成（比如你拒绝了），后面的就不做，避免注册了 hook 却找不到路由表。

**负责人说明文件已经存在、但没有标记段时**，向导会停下，请你先迁移一次：

```bash
python3 install.py --migrate ~/work/CLAUDE.md                 # 整个文件换成标记段
python3 install.py --migrate ~/work/CLAUDE.md --from 1 --to 40  # 只把第 1–40 行换成标记段，其余保留
```

`--migrate` 会直接写入最新的负责人规则。向导是在写说明文件这一步停下的，前面的配置和 hook 已经写好，所以迁移完只差自检：运行 `python3 install.py --only selftest`。也可以再完整运行一次 `python3 install.py`，没变的文件不会重写。

**派活目录不能放在负责人工作目录里面**，如果 agent 读的说明文件和负责人是同一个文件名（比如 agy 和 codex 都读 `AGENTS.md`）。否则它会读到负责人的规则。确实要这样放，加 `--allow-nested-cwd`。

## 5. 日常维护

| 想做的事 | 命令 |
|---|---|
| 用网页改 agent、默认模型、角色权限、提示词、切换 group | `hub web`，保存时自动更新负责人说明文件和 hook，不用再跑下面的命令 |
| 改了 `config/` 里的模型、effort、并发、代理 | hub 下一轮派活就生效；负责人说明文件里的团队表也列着这些值，运行 `python3 install.py --only lead` 让它跟着更新 |
| 增删 agent、改角色、改负责人 | `python3 install.py --only lead`（负责人说明里的团队名单要跟着变） |
| 改了挂载目录，或换了负责人类型 | `python3 install.py --only hook`，然后 `--only lead` |
| 机器上升级了 codex/agy、换了 Python | `python3 install.py --only probe`（只更新探测到的字段，你填的代理、挂载等不动） |
| 只改某套 group，不切换 | `python3 install.py --only group --group G` |
| 切换当前使用的 group | `python3 install.py --use-group G`（会重新生成负责人说明段和 hook） |
| 换了负责人后清理旧负责人的说明段 | `python3 install.py --remove-lead <旧说明文件>` |
| 重新做自检 | `python3 install.py --only selftest` |
| 改额度阈值 | 在机器文件里写 `"quota_threshold_percent": 10`（默认 5），下一次派活就生效 |
| 增删备用 agent 或备用负责人 | `python3 install.py --only group`，然后 `--only lead`；新加的备用负责人有 hook（agy，或者 codex 当负责人时备用是 claude-code）而且配置了挂载目录的，再跑 `--only hook`；去掉备用负责人后，旧的说明段用 `--remove-lead <文件>` 删除 |
| 先在临时目录里试装 | `python3 install.py --root /tmp/try`（所有读写都改到这个目录下，不做自检） |

`--only` 可以是 `probe`、`machines`、`group`、`hook`、`lead`、`selftest`。

## 6. 从旧的 hosts.json 迁移

- `config/` 不存在时，hub 完全按旧的 `hosts.json` 运行。
- 装好之后，新会话一律用 `config/`。
- 迁移前开的旧会话，续轮时仍按 `hosts.json` 运行。旧会话的状态文件里没有 `group` 字段。
- **删 `hosts.json` 之前**，先运行 `hub status --all`，确认旧会话都已经结束、不需要续轮。

会话状态文件里记着开会话时的机器配置（`host`）和审批设置（`approval`）。续轮时 hub 会先核对 group 里这个 agent 的机器、类型、角色：
- 都没变：换成最新的机器配置，比如改过的代理下一轮就生效。
- 有一项变了：拒绝续轮，请你新开会话。`hub read`、`hub stop` 仍然可用。

## 7. 出问题时

| 现象 | 原因和处理 |
|---|---|
| 负责人的命令全被拒绝，提示路由配置有问题 | hook 读不到或读不懂 `vy_remote.json`，为了安全，除了以 `#local` 开头的命令全部拒绝（fail-closed）；Claude Code 的 Grep/Glob 没有 `#local` 写法，这时一律被拒。修好这个文件，或在终端里运行 `install.py --only hook` 重新生成 |
| 负责人是 agy，挂载目录里的命令没被转走 | agy 在 hook **脚本本身起不来**时会放行（比如 `python3` 不在 PATH、脚本被删）。脚本能运行时，出错一律输出拒绝。检查 `.agents/hooks.json` 里的命令能不能手动运行 |
| 探测某台机器超时，或报 `banner exchange` | ssh 本身连不上，先让 `ssh -o BatchMode=no <别名> true` 成功。登录 shell 很慢的机器，探测最多等 120 秒 |
| 向导说某个 agent 没有登录 | 按提示到那台机器上登录，再运行 `--only probe` |
| 自检里某个 agent "不对" | 它回报的角色、Python 版本或代理和配置不一致。常见原因是那台机器上还留着旧的身份文件（`~/.codex/AGENTS.md`、`~/.gemini/AGENTS.md` 里写了角色），向导探测时会提示。安装器不改这些文件，请自己清理 |
| 负责人是 codex | codex 没有可用的 hook，挂载目录的约束只靠说明文件里的文字规则 |
| 派活时提示"额度查询失败" | 照常派给原 agent，不影响使用。常见原因：查询超时，或者远程没有 `python3`（查 codex 额度要用它）。`--no-fallback` 可以跳过查询 |
| 派活时提示某个 agent "不可用" | hub 已经自动换备用，10 分钟后自动重试原 agent。按提示里的原因修好（登录、代理、ssh）。想立刻重试，删掉 `.hub/quota/` 里的 `down__*.json` |
| 退出码 4、"没有备用能接手" | 看输出里的 `reason`。修好以后，原因是不可用的可以直接再 `hub send`（第一轮就失败的要重新 `hub start`） |
| 派活时报"原 agent 和所有备用的额度都用完了" | 等报错里列出的重置时间之后再派。确认额度已经恢复的话（比如刚续费），删掉 `.hub/quota/` 里对应的缓存文件 |
| 一直提示"负责人额度不足：该交接了" | 按负责人规则写 `HANDOFF.md`，然后启动备用负责人。不想要这个提示，就设 `HUB_NO_LEAD_QUOTA=1` |

## 8. 装好以后

在负责人工作目录里启动负责人（比如 Claude Code），它会读到说明文件里的规则。确认 hub 能用：

```bash
~/agent-hub/hub status
```

## 9. 运行测试

```bash
python3 -m unittest discover -s tests
```

测试只用临时目录和假的 ssh，不碰真实配置。
