#!/usr/bin/env python3
"""PreToolUse hook：挂载目录里的代码一律改到对应的远程服务器上执行。

支持两种 agent 的 hook 协议（按输入自动识别）：
  - Claude Code：输入 {tool_name, tool_input, cwd}，处理 Bash / Grep / Glob；
    输出 hookSpecificOutput（permissionDecision=deny 或 updatedInput 改写）。
  - agy：输入 {cwd, toolCall: {name, args}}，只处理 run_command（agy 没有专用的搜索工具）；
    输出 {"decision": "allow"|"deny", "reason", "overwrite": {"CommandLine": ...}}。
    agy 遇到 hook 出错（非 0 退出、输出不是 JSON）会放行，所以 agy 协议下任何错误都输出 deny，退出码为 0。

路由表在同目录的 vy_remote.json（由安装器根据 config/machines/*.json 生成；环境变量 VY_REMOTE_CONFIG 可指定别的路径）：
  {"version": 1, "hub_path": "...", "servers": [{"host", "shell", "mappings": [[本地, 远程], ...],
    "tmp", "path_pattern", "import_pattern"}]}
  本地路径可以写相对家目录的，也可以写绝对路径；mappings 的第一项是默认远程目录。
路由表缺失或损坏时 fail-closed：除了 "#local" 开头的命令，Bash/Grep/Glob/run_command 一律拒绝。

判定规则：
  1. 当前工作目录在某台服务器的挂载目录下；或
  2. 命令文本里出现某台服务器的挂载目录路径 / 远程路径，或内联代码 import 了那台服务器上的包；
  -> 改写为 ssh <该服务器> 执行（路径映射为服务器路径）。
  同一条命令同时涉及两台服务器 -> 拒绝，要求拆开。
  3. 兜底：命令要运行的本地文件不在挂载目录下，但内容引用了某台服务器的路径/包
  -> 拒绝，要求把脚本放到该服务器的 tmp 目录后再运行。
  4. 本地递归扫描会进入挂载目录的命令 -> 拒绝；Grep/Glob 覆盖挂载目录 -> 拒绝。

逃生口：命令以 "#local" 开头时去掉该前缀，在本机执行。
"""
import base64
import json
import os
import re
import shlex
import sys

HOME = os.path.expanduser("~")
CONFIG_PATH = os.environ.get("VY_REMOTE_CONFIG") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "vy_remote.json")


def local_path(p):
    """路由表里的本地路径：绝对路径、~/...、相对家目录的写法都可以，统一成规范化的绝对路径。"""
    return os.path.normpath(os.path.join(HOME, os.path.expanduser(p)))


class Server:
    def __init__(self, host, shell, mappings, tmp, path_pat, import_pat=None):
        self.host, self.shell, self.tmp = host, shell, local_path(tmp)
        # 本地路径 -> 服务器路径；第一个是默认远程目录
        self.mappings = [(local_path(local), remote) for local, remote in mappings]
        self.path_pat, self.import_pat = path_pat, import_pat


class RouteConfigError(Exception):
    pass


def load_config(path):
    """读路由表，返回 (servers, hub_path)。任何问题都抛 RouteConfigError。"""
    try:
        with open(path, encoding="utf-8") as f:
            cfg = json.load(f)
    except FileNotFoundError:
        raise RouteConfigError(f"找不到路由表 {path}")
    except (OSError, ValueError) as e:
        raise RouteConfigError(f"路由表 {path} 读不出来：{e}")
    try:
        if not isinstance(cfg, dict) or type(cfg.get("version")) is not int or cfg["version"] != 1:
            raise RouteConfigError("顶层必须是对象且 version 为 1")
        hub = cfg.get("hub_path")
        if not isinstance(hub, str) or not hub:
            raise RouteConfigError("缺少 hub_path")
        raw = cfg.get("servers")
        if not isinstance(raw, list) or not raw:  # 装了路由 hook 就至少有一台服务器；空表说明生成出错
            raise RouteConfigError("servers 必须是非空列表")
        servers = []
        for i, s in enumerate(raw):
            maps = s["mappings"]
            if not maps or not all(isinstance(m, list) and len(m) == 2 and all(isinstance(x, str) and x for x in m)
                                    for m in maps):
                raise RouteConfigError(f"servers[{i}].mappings 必须是非空的 [本地, 远程] 列表")
            for k in ("host", "shell", "tmp", "path_pattern"):
                if not isinstance(s.get(k), str) or not s[k]:
                    raise RouteConfigError(f"servers[{i}].{k} 必须是非空字符串")
            imp = s.get("import_pattern")
            if imp is not None and not isinstance(imp, str):
                raise RouteConfigError(f"servers[{i}].import_pattern 必须是字符串或 null")
            servers.append(Server(s["host"], s["shell"], maps, s["tmp"], re.compile(s["path_pattern"]),
                                  re.compile(imp, re.MULTILINE) if imp else None))
        return servers, local_path(hub)
    except RouteConfigError:
        raise
    except (KeyError, TypeError, AttributeError, re.error) as e:
        raise RouteConfigError(f"路由表 {path} 格式不对：{type(e).__name__}: {e}")


try:
    SERVERS, HUB_PATH = load_config(CONFIG_PATH)
    CONFIG_ERROR = None
except RouteConfigError as _e:
    SERVERS, HUB_PATH, CONFIG_ERROR = [], None, str(_e)

ALL_MAPPINGS = [(local, remote, s) for s in SERVERS for local, remote in s.mappings]

SCAN_LIMIT = 2 * 1024 * 1024
# 只有"执行"文件的命令才做兜底扫描（rm/cat/cp 等只操作文件，不拦）
EXEC_PAT = re.compile(
    r"(?:^|[\s;&|(`])(?:python[\d.]*|ipython|pytest|py\.test|bash|sh|zsh|source|\.|node|torchrun"
    r"|uv\s+run|conda\s+run|bazel|xargs|env|nohup|timeout)(?=\s)"
    r"|(?:^|[;&|(`])\s*\.{0,2}/\S",
)


def local_aliases(root):
    rel = os.path.relpath(root, HOME)
    if rel == ".." or rel.startswith(".." + os.sep):  # 家目录之外的路径只有绝对写法
        return [root]
    return [root, "~/" + rel, "$HOME/" + rel, "${HOME}/" + rel]


def local_mgmt_pattern(hub_path):
    """本机管理命令（连接、挂载、hub）不转发。"""
    hub = "|".join(re.escape(a) for a in local_aliases(hub_path)) if hub_path else ""
    return re.compile(r"^\s*(ssh|sshfs|scp|rsync|fusermount3?|findmnt|mount|umount"
                      + (r"|" + hub if hub else "") + r")(?=\s|$)")


LOCAL_MGMT = local_mgmt_pattern(HUB_PATH)


# ---------------------------------------------------------------- 协议
class Protocol:
    """Claude Code 协议。"""
    name = "claude"

    def __init__(self, data):
        self.data = data
        self.tool_input = data.get("tool_input") or {}
        self.tool = data.get("tool_name")
        self.cwd = data.get("cwd") or os.getcwd()

    def kind(self):
        return {"Bash": "bash", "Grep": "search", "Glob": "search"}.get(self.tool)

    def command(self):
        return self.tool_input.get("command") or ""

    def _emit(self, obj):
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", **obj}}, ensure_ascii=False))
        sys.exit(0)

    def deny(self, reason):
        self._emit({"permissionDecision": "deny", "permissionDecisionReason": reason})

    def rewrite(self, new_cmd, context):
        self._emit({"updatedInput": {**self.tool_input, "command": new_cmd}, "additionalContext": context})

    def allow(self):
        sys.exit(0)


class AgyProtocol(Protocol):
    name = "agy"

    def __init__(self, data):
        self.data = data
        call = data.get("toolCall") or {}
        self.tool = call.get("name")
        self.tool_input = call.get("args") or {}
        self.cwd = data.get("cwd") or os.getcwd()

    def kind(self):
        return "bash" if self.tool == "run_command" else None

    def command(self):
        return self.tool_input.get("CommandLine") or ""

    def _emit(self, obj):
        print(json.dumps(obj, ensure_ascii=False))
        sys.exit(0)

    def deny(self, reason):
        self._emit({"decision": "deny", "reason": reason})

    def rewrite(self, new_cmd, context):
        self._emit({"decision": "allow", "overwrite": {"CommandLine": new_cmd}})

    def allow(self):
        self._emit({"decision": "allow"})


def protocol_of(data):
    if not isinstance(data, dict):
        raise ValueError("hook 输入不是 JSON 对象")
    return AgyProtocol(data) if "toolCall" in data else Protocol(data)


# ---------------------------------------------------------------- 判定
def under(path, root):
    path, root = os.path.normpath(path), os.path.normpath(root)
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def server_of_path(path):
    for local, _, s in ALL_MAPPINGS:
        if under(path, local):
            return s
    return None


def servers_mentioned(cmd):
    """命令文本里提到了哪些服务器（挂载路径、远程路径或那台服务器上的包）。"""
    hit = []
    for s in SERVERS:
        if (any(a in cmd for local, _ in s.mappings for a in local_aliases(local))
                or s.path_pat.search(cmd) or (s.import_pat and s.import_pat.search(cmd))):
            hit.append(s)
    return hit


def to_remote(cmd, server):
    # 先替换长的别名，避免部分替换
    pairs = [(a, remote) for local, remote in server.mappings for a in local_aliases(local)]
    for alias, remote in sorted(pairs, key=lambda p: -len(p[0])):
        cmd = cmd.replace(alias, remote)
    return cmd


def first_mentioned_remote(cmd, server):
    """命令文本里最先出现的那个挂载目录（本地别名或远程路径都算）对应的远程目录；一个都没出现时返回 None。
    路径两侧都要求边界：前面不能紧跟路径字符（避免 /tmp/x/workspace/proj 这种更长路径的后缀被当成远程目录），
    后面紧跟的是结尾、"/" 或非路径字符（避免 codes/vy 命中 codes/vy_other）。
    同一位置命中多个时取更长的那个；再相同时按 mappings 的顺序。"""
    best = None  # (位置, -匹配长度, 映射序号)
    for idx, (local, remote) in enumerate(server.mappings):
        for alias in local_aliases(local) + [remote]:
            m = re.search(r"(?<![\w./~$-])" + re.escape(alias) + r"(?![\w.-])", cmd)
            if m:
                key = (m.start(), -len(alias), idx)
                if best is None or key < best:
                    best = key
    return server.mappings[best[2]][1] if best else None


def remote_cwd(cwd, server, cmd):
    """远程起始目录：cwd 在挂载目录下就用对应的远程目录；否则用命令里最先提到的挂载目录；都没有才用默认（第一个）。"""
    for local, remote in server.mappings:
        if under(cwd, local):
            return remote + os.path.normpath(cwd)[len(local):]
    return first_mentioned_remote(cmd, server) or server.mappings[0][1]


def tokens_and_bases(cmd, cwd):
    try:
        tokens = shlex.split(cmd, comments=True)
    except ValueError:
        tokens = cmd.split()
    # 命令里 cd 过的目录也作为相对路径的基准
    bases = [cwd] + [os.path.join(cwd, os.path.expandvars(os.path.expanduser(tokens[i + 1])))
                     for i, t in enumerate(tokens[:-1]) if t == "cd"]
    return tokens, bases


def referenced_remote_files(cmd, cwd):
    """返回 [(本地文件, 服务器)]：命令运行的、不在挂载目录下、但内容引用了某台服务器的文件。"""
    tokens, bases = tokens_and_bases(cmd, cwd)
    cands = []
    for tok in tokens:
        tok = tok.split("=", 1)[-1] if tok.startswith("--") else tok
        p = os.path.expandvars(os.path.expanduser(tok))
        if p and not p.startswith("-"):
            cands += [os.path.normpath(os.path.join(b, p)) for b in bases]
    hits = []
    for p in dict.fromkeys(cands):
        if server_of_path(p):
            continue
        try:
            if not os.path.isfile(p) or os.path.getsize(p) > SCAN_LIMIT:
                continue
            with open(p, "r", errors="ignore") as f:
                text = f.read()
        except OSError:
            continue
        for s in SERVERS:
            if s.path_pat.search(text) or (s.import_pat and s.import_pat.search(text)):
                hits.append((p, s))
                break
    return hits


def check_search(proto):
    """Grep/Glob 会经 sshfs 遍历目录，很慢：搜索范围涉及挂载目录时拒绝，改用 Bash 的 rg/find。"""
    tool_input, cwd = proto.tool_input, proto.cwd
    path = tool_input.get("path") or cwd
    path = os.path.normpath(os.path.join(cwd, os.path.expanduser(path)))
    pattern = os.path.expanduser(tool_input.get("pattern") or "")
    for local, _, s in ALL_MAPPINGS:
        # 搜索路径在挂载目录内，或挂载目录在搜索路径内（会被递归进去），或 Glob 模式直接写了挂载目录
        if under(path, local) or under(local, path) or any(a in pattern for a in local_aliases(local)):
            proto.deny(f"{local} 是 {s.host} 的 sshfs 挂载，Grep/Glob 遍历会非常慢。请改用 Bash 执行 rg / find"
                       f"（会被转发到 {s.host} 上原生执行），例如：rg -n '<pattern>' {local}/<子目录>；"
                       f"若要搜索 {path} 中其它内容，请把 path 指到不包含挂载目录的子目录。")
    proto.allow()


# 递归扫描、且不遵守 .ignore 的命令；rg/fd/ag 默认遵守 .ignore，只有关掉忽略规则时才算
SCAN_PAT = re.compile(
    r"(?:^|[\s;&|(`])(?:find|du|tree|locate"
    r"|e?grep\s+(?:[^|;&]*\s)?(?:-[a-zA-Z]*[rR][a-zA-Z]*|--recursive|--dereference-recursive)"
    r"|ls\s+(?:[^|;&]*\s)?-[a-zA-Z]*R[a-zA-Z]*"
    r"|(?:rg|fd|fdfind|ag)\s+(?:[^|;&]*\s)?(?:--no-ignore\S*|-[a-zA-Z]*u[a-zA-Z]*))(?=\s|$)"
)


def scan_covers_mapped(cmd, cwd):
    """扫描类命令的目标若是挂载目录的上级（会递归进挂载目录），返回 (挂载目录, 服务器)。"""
    if not SCAN_PAT.search(cmd):
        return None
    tokens, bases = tokens_and_bases(cmd, cwd)
    targets = []
    for tok in tokens:
        p = os.path.expandvars(os.path.expanduser(tok))
        if not p or p.startswith("-"):
            continue
        p = os.path.normpath(os.path.join(bases[-1], p))
        if os.path.isdir(p):
            targets.append(p)
    if not targets:  # 没写目录参数：扫描当前目录（或最后 cd 到的目录）
        targets = [os.path.normpath(bases[-1])]
    for t in targets:
        for local, _, s in ALL_MAPPINGS:
            if under(local, t) and not under(t, local):
                return local, s
    return None


def strip_local(cmd):
    """以 #local 开头就返回去掉前缀后的命令，否则返回 None。"""
    s = cmd.lstrip()
    return s[len("#local"):].lstrip() if s.startswith("#local") else None


def route_bash(proto):
    cmd, cwd = proto.command(), proto.cwd

    local_cmd = strip_local(cmd)
    if local_cmd is not None:
        proto.rewrite(local_cmd, "#local：该命令按要求在本机执行。")

    if LOCAL_MGMT.match(cmd):
        proto.allow()

    cwd_server = server_of_path(cwd)
    mentioned = servers_mentioned(cmd)
    involved = list(dict.fromkeys(([cwd_server] if cwd_server else []) + mentioned))

    if len(involved) > 1:
        proto.deny("这条命令同时涉及 " + " 和 ".join(s.host for s in involved)
                   + " 两台服务器的代码，无法在一台上执行。请拆成两条命令，各自只涉及一台服务器。")

    if not involved:
        scanned = scan_covers_mapped(cmd, cwd)
        if scanned:
            local, s = scanned
            proto.deny(f"该命令会在本机经 sshfs 递归扫描挂载目录 {local}（必须在 {s.host} 上进行）。"
                       f"要扫描它：直接以 {local}/... 为目标，会转发到 {s.host} 执行；"
                       f"只想扫描本地：把范围缩小到不包含挂载目录的子目录，或改用会遵守 .ignore 的 rg/fd。")
        files = referenced_remote_files(cmd, cwd) if EXEC_PAT.search(cmd) else []
        if files:
            p, s = files[0]
            proto.deny(f"该命令运行的本地文件引用了 {s.host} 上的代码，必须在 {s.host} 上执行："
                       + ", ".join(f for f, _ in files)
                       + f"。请把脚本放到 {s.tmp}/ 下再运行（会自动转发到 {s.host}）。")
        proto.allow()

    server = involved[0]
    rcwd = remote_cwd(cwd, server, cmd)
    script = "cd " + shlex.quote(rcwd) + " && " + to_remote(cmd, server)
    b64 = base64.b64encode(script.encode()).decode()
    new_cmd = (f"ssh -o BatchMode=no -o ConnectTimeout=15 -o LogLevel=error {server.host} "
               f"'{server.shell} \"$(echo {b64} | base64 -d)\"'")
    proto.rewrite(new_cmd, f"该命令已被 hook 改写为在 {server.host} 上执行（远程目录 {rcwd}）。")


def mentions_remote(raw):
    return any(s.path_pat.search(raw) or (s.import_pat and s.import_pat.search(raw))
               or any(a in raw for local, _ in s.mappings for a in local_aliases(local)) for s in SERVERS)


def main(raw):
    proto = protocol_of(json.loads(raw))
    kind = proto.kind()
    if kind is None:
        proto.allow()
    if CONFIG_ERROR:  # fail-closed：路由表坏了，只放行 #local
        if kind == "bash":
            local_cmd = strip_local(proto.command())
            if local_cmd is not None:
                proto.rewrite(local_cmd, "#local：该命令按要求在本机执行。")
        proto.deny(f"vy_remote 路由 hook 的配置有问题，为避免在本机误跑远程代码，已拒绝：{CONFIG_ERROR}。"
                   "请修复路由表（重新运行安装器的 --only hook）；确实要在本机执行的命令，在开头加 #local。")
    if kind == "search":
        check_search(proto)
    route_bash(proto)


if __name__ == "__main__":
    RAW = sys.stdin.read()
    try:
        main(RAW)
    except SystemExit:
        raise
    except Exception as e:
        # agy 遇到出错会放行，所以必须明确输出 deny。agy 的输入有 toolCall / hookEventName（Claude 是 hook_event_name），
        # JSON 在 toolCall 之前就截断时也能认出来
        if '"toolCall"' in RAW or '"hookEventName"' in RAW:
            print(json.dumps({"decision": "deny", "reason": f"vy_remote hook 出错：{type(e).__name__}: {e}"},
                             ensure_ascii=False))
            sys.exit(0)
        # Claude Code：疑似涉及远程服务器就拒绝（退出码 2），避免误在本机执行
        if CONFIG_ERROR or mentions_remote(RAW):
            print(f"vy_remote hook 出错：{e}", file=sys.stderr)
            sys.exit(2)
