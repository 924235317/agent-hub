"""安装向导和探测（install.py 调用）：部署方式、机器、group、负责人、agent、挂载目录、自检。

和外界打交道只经过两个对象，单测时可以换成假的：
  Asker   向用户提问；--yes 时直接用默认值（也就是已有的配置）
  Runner  在本机或经 ssh 在远程运行探测脚本
"""
import base64
import concurrent.futures
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import teamcfg

ROOT = Path(__file__).resolve().parent
BEGIN, END = "__HUB_BEGIN__", "__HUB_END__"
PROBE_TIMEOUT = 120  # 有的机器（如加载 conda 的 macOS）登录 shell 要一分多钟才起来
COMMON_EFFORTS = ["low", "medium", "high", "xhigh", "max"]
EFFORT_SUFFIX = re.compile(r"-(low|medium|high|xhigh|max)$")
LEAD_NAMES = teamcfg.LEAD_NAMES
CLEAR = "-"  # 可清空的字段：输入 - 表示清空（直接回车是沿用当前值）
NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")
PING = ("这是安装自检。不要运行任何命令，不要读写文件。只回复一行，格式："
        "PONG <你的角色英文名：reviewer 或 executor> <[你的运行环境] 段里写的 Python 版本> "
        "<[你的运行环境] 段里写的外网访问方式：有代理写 proxy，直连写 direct>")


class WizardError(Exception):
    pass


# ---------------------------------------------------------------- 提问
class Asker:
    def __init__(self, yes=False, input_fn=input, out=print):
        self.yes, self.input, self.out = yes, input_fn, out

    def ask(self, q: str, default: Optional[str] = None, allow_empty=True) -> Optional[str]:
        if self.yes:
            return default
        while True:
            ans = self.input(f"{q}" + (f" [{default}]" if default not in (None, "") else "") + "：").strip()
            if ans:
                return ans
            if default not in (None, "") or allow_empty:
                return default
            self.out("  这一项不能为空")

    def yesno(self, q: str, default: bool = True) -> bool:
        if self.yes:
            return default
        ans = self.input(f"{q} [{'Y/n' if default else 'y/N'}]：").strip().lower()
        return default if not ans else ans in ("y", "yes", "是")

    def choose(self, q: str, options: List[Tuple[object, str]], default=None):
        """options: [(值, 说明)]；可以输编号，也可以直接输值。"""
        if self.yes:
            return default
        values = [v for v, _ in options]
        has_default = default in values
        self.out(q)
        for i, (v, label) in enumerate(options, 1):
            self.out(f"  {i}) {label}" + ("  ← 当前" if has_default and v == default else ""))
        while True:
            ans = self.input("选择" + (f" [{options[values.index(default)][1]}]" if has_default else "") + "：").strip()
            if not ans and has_default:
                return default
            if ans.isdigit() and 1 <= int(ans) <= len(options):
                return options[int(ans) - 1][0]
            for v in values:
                if ans == str(v) or (v is None and ans.lower() == "null"):
                    return v
            self.out("  没有这个选项")

    def ask_clearable(self, q: str, default: Optional[str]) -> Optional[str]:
        """可清空的字段：回车沿用当前值，输入 - 清空。"""
        hint = f"（回车沿用当前值，输入 {CLEAR} 清空）" if default else "（留空不设）"
        ans = self.ask(q + hint, default)
        return None if ans in (None, "", CLEAR) else ans

    def ask_int(self, q: str, default: int) -> int:
        if self.yes and not (isinstance(default, int) and not isinstance(default, bool) and default >= 1):
            raise WizardError(f"{q}：现有的值 {default!r} 不是正整数，--yes 没法替你改：去掉 --yes 运行向导")
        while True:
            ans = self.ask(q, str(default))
            if str(ans).isdigit() and int(ans) >= 1:
                return int(ans)
            self.out("  请输入正整数")


# ---------------------------------------------------------------- 运行探测
class Runner:
    def local(self, script: str, timeout: int = PROBE_TIMEOUT):
        shell = os.environ.get("SHELL") or "/bin/sh"
        return self._run([shell, "-l", "-s"], script, timeout)

    def ssh(self, alias: str, script: str, timeout: int = PROBE_TIMEOUT):
        return self._run(["ssh", "-o", "BatchMode=no", "-o", "ConnectTimeout=20", "--", alias, "${SHELL:-/bin/sh} -l -s"],
                         script, timeout)

    def ssh_ok(self, alias: str) -> Tuple[bool, str]:
        rc, out, err = self._run(["ssh", "-o", "BatchMode=no", "-o", "ConnectTimeout=20", "--", alias, "true"], "", 60)
        return rc == 0, (err or out).strip()

    @staticmethod
    def _run(argv, script, timeout):
        try:
            r = subprocess.run(argv, input=script, capture_output=True, text=True, timeout=timeout)
            return r.returncode, r.stdout, r.stderr
        except subprocess.TimeoutExpired:
            return 124, "", f"超时（{timeout} 秒）"


def probe_script(proxy: Optional[dict]) -> str:
    """只用 POSIX sh。输出夹在两行标记之间，登录欢迎信息不影响解析。模型列表 base64 成一行。"""
    lines = teamcfg.proxy_init(proxy) + [
        f"echo {BEGIN}",
        'echo "uname=$(uname -s)"',
        'echo "home=$HOME"',
        'echo "user=$(id -un)"',
        'echo "shell=${SHELL##*/}"',
        "echo \"python=$(python3 -c 'import sys; v = sys.version_info; print(str(v[0]) + chr(46) + str(v[1]))' 2>/dev/null)\"",
        "command -v timeout >/dev/null 2>&1 && echo has_timeout=1 || echo has_timeout=0",
        "command -v setsid >/dev/null 2>&1 && echo has_setsid=1 || echo has_setsid=0",
        # 单个 CLI 卡住不要拖垮整台机器的探测：有 timeout 就给每条加 30 秒上限（macOS 默认没有 timeout）
        # 用函数而不是 T="timeout 30" 再写 $T：zsh 默认不按空格拆分变量，$T 会被当成一个命令名
        "if command -v timeout >/dev/null 2>&1; then _t() { timeout 30 \"$@\"; }; else _t() { \"$@\"; }; fi",
        "for b in codex agy; do",
        '  p=$(command -v $b 2>/dev/null)',
        '  echo "${b}_path=$p"',
        '  [ -n "$p" ] && echo "${b}_version=$($b --version 2>/dev/null | head -n 1)"',
        "done",
        "if command -v codex >/dev/null 2>&1; then",
        "  _t codex login status >/dev/null 2>&1 && echo codex_login=1 || echo codex_login=0",
        '  echo "codex_models=$(_t codex debug models 2>/dev/null | base64 | tr -d \'\\n\')"',
        "fi",
        "if command -v agy >/dev/null 2>&1; then",
        '  m=$(_t agy models 2>/dev/null); rc=$?',
        '  [ $rc -eq 0 ] && echo agy_login=1 || echo agy_login=0',  # 还要解析出模型才算登录，见 build_machine
        '  echo "agy_models=$(printf %s "$m" | base64 | tr -d \'\\n\')"',
        "fi",
        "for f in .codex/AGENTS.md .gemini/AGENTS.md; do",
        '  [ -f "$HOME/$f" ] && grep -q -i -E "审核员|执行者|负责人|reviewer|executor" "$HOME/$f" 2>/dev/null && echo "role_file=$f"',
        "done",
        f"echo {END}",
    ]
    return "\n".join(lines) + "\n"


def parse_probe(out: str) -> Optional[Dict[str, object]]:
    """标记按整行匹配：取第一条 BEGIN 行之后、它后面第一条 END 行之前；没有完整的一对就算失败。"""
    lines = [x.strip() for x in out.splitlines()]
    if BEGIN not in lines:
        return None
    start = lines.index(BEGIN) + 1
    if END not in lines[start:]:
        return None
    kv: Dict[str, object] = {}
    for line in lines[start:lines.index(END, start)]:
        if "=" in line:
            k, v = (x.strip() for x in line.split("=", 1))
            if k == "role_file":
                kv.setdefault("role_files", []).append(v)
            else:
                kv[k] = v
    return kv


def b64text(s: str) -> str:
    try:
        return base64.b64decode(s or "").decode("utf-8", errors="replace")
    except ValueError:
        return ""


def parse_codex_models(text: str) -> Optional[List[dict]]:
    try:
        d = json.loads(text)
    except ValueError:
        return None
    out = []
    for m in d.get("models") or []:
        if m.get("slug"):
            levels = [x.get("effort") for x in m.get("supported_reasoning_levels") or [] if x.get("effort")]
            out.append({"id": m["slug"], "efforts": levels or None})
    return out or None


def parse_agy_models(text: str) -> Optional[List[dict]]:
    out = []
    for line in text.splitlines():
        if "\t" in line:
            mid, label = line.split("\t", 1)
            if mid.strip():
                out.append({"id": mid.strip(), "label": label.strip(), "efforts": None})
    return out or None


OS_NAMES = {"Linux": "linux", "Darwin": "macos"}


def build_machine(kv: dict, connection: str, ssh: Optional[str], old: Optional[dict], proxy: Optional[dict]) -> dict:
    """探测结果 + 旧文件里用户填的部分（代理、init、notes、挂载、路由、并发总数）。"""
    m = dict(old or {})
    home = kv.get("home") or m.get("home")
    m.update(connection=connection, os=OS_NAMES.get(kv.get("uname"), (kv.get("uname") or "unknown").lower()),
             user=kv.get("user") or m.get("user"), home=home, shell=kv.get("shell") or m.get("shell") or "sh",
             python=kv.get("python") or None, has_timeout=kv.get("has_timeout") == "1",
             has_setsid=kv.get("has_setsid") == "1", proxy=proxy,
             probed_at=time.strftime("%Y-%m-%dT%H:%M:%S"))
    models = dict(m.get("models") or {})
    for t, parser in (("codex", parse_codex_models), ("agy", parse_agy_models)):
        got = parser(b64text(kv.get(f"{t}_models", ""))) if kv.get(f"{t}_models") else None
        if got:
            models[t] = got  # 这次没拿到就保留上次的
    m["models"] = models
    m["detected"] = {t: {"path": kv.get(f"{t}_path") or None, "version": kv.get(f"{t}_version") or None,
                         "login": kv.get(f"{t}_login") == "1"} for t in ("codex", "agy") if kv.get(f"{t}_path")}
    if "agy" in m["detected"]:  # agy models 退出码为 0 但一个模型也没列出来，不算登录
        m["detected"]["agy"]["login"] &= bool(parse_agy_models(b64text(kv.get("agy_models", ""))))
    if connection == "ssh":
        m["ssh"] = ssh
        if not m.get("hub_dir"):
            m["hub_dir"] = f"{home.rstrip('/')}/.agent-hub" if home else None
        m.setdefault("mounts", {})
        m.setdefault("route", {})
    for k, v in (("init", []), ("notes", []), ("max_running_total", None)):
        m.setdefault(k, v)
    return m


def login_hint(machine_name: str, m: dict, t: str) -> str:
    where = "本机" if m.get("connection") == "local" else f"{machine_name}（ssh -t {m.get('ssh')}）"
    cmd = "codex login" if t == "codex" else "agy（运行后按提示登录）"
    hint = f"{where} 上的 {t} 没有登录：在{where}运行 {cmd}"
    if t == "agy" and m.get("os") == "macos":
        hint += "。macOS 上的 agy 必须在真正的终端里登录（ssh 会话里 token 存成文件，钥匙串打不开）"
    return hint


# ---------------------------------------------------------------- 向导
class Wizard:
    def __init__(self, inst, asker: Optional[Asker] = None, runner: Optional[Runner] = None):
        self.inst, self.a = inst, inst.a
        self.ask = asker or Asker(yes=inst.a.yes)
        self.run = runner or Runner()
        self.warnings: List[str] = []
        self.pending: Dict[str, dict] = {}  # --dry-run 时本轮"会写入"的机器文件，后面的步骤要看得到

    # ---------------- 读写配置（经过 Installer，--root / --dry-run / 备份都由它处理）
    def cfg_path(self, *parts) -> Path:
        return ROOT / "config" / Path(*parts)

    def read_json(self, *parts) -> Optional[dict]:
        text = self.inst.read(self.cfg_path(*parts))
        return json.loads(text) if text else None

    def machines(self) -> Dict[str, dict]:
        d = self.inst.real(self.cfg_path("machines"))
        ms = {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in sorted(d.glob("*.json"))} if d.is_dir() else {}
        ms.update(self.pending)
        return dict(sorted(ms.items()))

    def group_names(self) -> List[str]:
        d = self.inst.real(self.cfg_path("groups"))
        return [p.stem for p in sorted(d.glob("*.json"))] if d.is_dir() else []

    def active_group(self) -> Optional[str]:
        text = self.inst.read(self.cfg_path("active_group"))
        return text.strip() if text and text.strip() else None

    def save_machine(self, name: str, m: dict):
        errs = teamcfg.validate_machine(name, m)
        if errs:
            raise WizardError("机器配置不完整：" + "；".join(errs))
        self.inst.write_json(self.cfg_path("machines", f"{name}.json"), m)
        if self.a.dry_run:
            self.pending[name] = m

    def warn(self, msg: str):
        self.warnings.append(msg)
        print(f"[警告] {msg}")

    # ---------------- 探测
    def probe(self, name: str, m_old: Optional[dict], connection: str, ssh: Optional[str],
              proxy: Optional[dict]) -> Optional[dict]:
        script = probe_script(proxy)
        rc, out, err = self.run.local(script) if connection == "local" else self.run.ssh(ssh, script)
        kv = parse_probe(out)
        if kv is None:
            self.warn(f"{name} 探测失败（退出码 {rc}）：{(err or out).strip()[-300:]}；这台机器记为未知，其他机器照常继续")
            return None
        m = build_machine(kv, connection, ssh, m_old, proxy)
        if m_old and m_old.get("probed_at") and {k: v for k, v in m.items() if k != "probed_at"} == \
                {k: v for k, v in m_old.items() if k != "probed_at"}:
            m["probed_at"] = m_old["probed_at"]  # 什么都没变就不改时间，重复运行不产生写入
        for t, info in m["detected"].items():
            if not info["login"]:
                self.warn(login_hint(name, m, t))
        for f in kv.get("role_files", []):
            print(f"[提示] {name} 上的 ~/{f} 里有角色描述：派活时附上的规则会写明以这里为准，但建议清理过时的身份文件（这里不修改）")
        if m_old:
            changed = [k for k in ("os", "user", "home", "shell", "python", "has_timeout", "has_setsid")
                       if m_old.get(k) != m.get(k)]
            if changed:
                print(f"[探测] {name} 和上次相比有变化：" + "、".join(f"{k} {m_old.get(k)!r} → {m.get(k)!r}" for k in changed))
        return m

    def ask_proxy(self, where: str, old: Optional[dict]) -> Optional[dict]:
        old = old or {}
        if not self.ask.yesno(f"{where} 访问外网需要走代理？", bool(old)):
            return None
        if self.ask.yes:
            return dict(old) or None
        http = self.ask.ask("http 代理（例如 http://127.0.0.1:7897）", old.get("http"), allow_empty=False)
        allp = self.ask.ask_clearable("socks 代理（all_proxy）", old.get("all"))
        nop = self.ask.ask("不走代理的地址（no_proxy）", old.get("no_proxy") or "localhost,127.0.0.1")
        return {k: v for k, v in (("http", http), ("all", allp), ("no_proxy", nop)) if v}

    def step_probe(self):
        """--only probe：按现有机器文件重新探测，代理等用户填的部分不变。"""
        ms = self.machines()
        if not ms:
            raise WizardError("还没有机器配置：先运行完整的向导（install.py）")
        for name, m in ms.items():
            new = self.probe(name, m, m["connection"], m.get("ssh"), m.get("proxy"))
            if new:
                self.save_machine(name, new)

    def step_machines(self):
        ms = self.machines()
        has_remote = any(m.get("connection") == "ssh" for m in ms.values())
        mode = self.ask.choose("部署方式：", [("local", "全部在本机"), ("remote", "有远程 SSH 机器")],
                               "remote" if has_remote else "local")
        old_local = ms.get("local")
        proxy = self.ask_proxy("本机", (old_local or {}).get("proxy"))
        m = self.probe("local", old_local, "local", None, proxy)
        if m is None:
            raise WizardError("本机探测失败，没法继续")
        self.save_machine("local", m)
        if mode == "local":
            if has_remote:
                print("[提示] 选了全部在本机：已有的远程机器文件保留，不会用到它们的 group 可以不管")
            return
        for name, old in ms.items():
            if old.get("connection") == "ssh" and self.ask.yesno(f"重新探测远程机器 {name}（{old.get('ssh')}）？", True):
                self.register_remote(name, old.get("ssh"), old)
        while not self.ask.yes and self.ask.yesno("添加新的远程机器？", not any(
                x.get("connection") == "ssh" for x in self.machines().values())):
            alias = self.ask.ask("ssh 别名或 user@host（~/.ssh/config 里的 Host 名最好）", None, allow_empty=False)
            suggested = re.sub(r"[^A-Za-z0-9_-]", "-", alias.split("@")[-1]).strip("-") or None
            while True:
                name = self.ask.ask("给这台机器起个名字（文件名，只用字母、数字、- 和 _）", suggested, allow_empty=False)
                if NAME_RE.match(name) and name != "local":
                    break
                self.ask.out("  名字只能用字母、数字、- 和 _，而且不能叫 local")
            self.register_remote(name, alias, self.machines().get(name))

    def register_remote(self, name: str, alias: str, old: Optional[dict]):
        ok, msg = self.run.ssh_ok(alias)
        if not ok:
            self.warn(f"连不上 {alias}：{msg}。{name} 记为未知，先确认 ssh -o BatchMode=no {alias} true 能成功再重新运行")
            return
        proxy = self.ask_proxy(name, (old or {}).get("proxy"))
        m = self.probe(name, old, "ssh", alias, proxy)
        if m is None:
            return
        self.ask_mounts(name, m)
        self.save_machine(name, m)

    def ask_mounts(self, name: str, m: dict):
        """挂载目录写进远程机器文件：本机路径（相对家目录）→ 远程路径；再选临时代码目录和 import 规则。"""
        mounts = dict(m.get("mounts") or {})
        if self.ask.yes:
            return
        if mounts:
            print(f"{name} 现在的挂载目录：" + "；".join(f"~/{k} → {v}" for k, v in mounts.items()))
        if not self.ask.yesno(f"{'修改' if mounts else '设置'} {name} 的挂载目录（sshfs 挂到本机的远程目录）？", not mounts):
            return
        mounts = {}
        while True:
            local = self.ask.ask("本机挂载目录（相对家目录，如 mnt/gpu1；留空结束）", None)
            if not local:
                break
            remote = self.ask.ask(f"对应的 {name} 上的目录（绝对路径）", None, allow_empty=False)
            mounts[teamcfg.norm_local(local)] = remote.rstrip("/") or "/"
        m["mounts"] = mounts
        if not mounts:
            m["route"] = {}
            return
        route = dict(m.get("route") or {})
        keys = list(mounts)
        route["tmp"] = self.ask.choose("哪个挂载目录用来放给它的临时代码？", [(k, f"~/{k}") for k in keys],
                                       route.get("tmp") if route.get("tmp") in keys else keys[-1])
        route["shell_cmd"] = teamcfg.SHELL_LABEL.get(m["shell"], f"{m['shell']} -lc")
        while True:
            imp = self.ask.ask_clearable("内联代码 import 哪些包时要转到这台机器（Python 正则）", route.get("import_pattern"))
            try:
                if imp:
                    re.compile(imp)
                break
            except re.error as e:
                self.ask.out(f"  正则写错了：{e}")
        route["import_pattern"] = imp
        route.pop("path_pattern", None)  # 由挂载目录和远程目录自动生成
        m["route"] = route

    # ---------------- group
    def step_group(self) -> str:
        names, active = self.group_names(), self.active_group()
        if self.a.group:
            gname = self.a.group
        elif self.ask.yes:
            if not active:
                raise WizardError("还没有 group，--yes 没法替你做选择：去掉 --yes 运行向导")
            gname = active
        else:
            opts = [(n, n + ("（当前）" if n == active else "")) for n in names] + [("__new__", "新建一套")]
            gname = self.ask.choose("选择要修改的 group：", opts, active if active in names else "__new__")
            if gname == "__new__":
                gname = self.ask.ask("新 group 的名字", "default" if "default" not in names else None, allow_empty=False)
        g = self.read_json("groups", f"{gname}.json") or {"lead": {}, "agents": {}}
        ms = self.machines()
        if not ms:
            raise WizardError("还没有机器配置：先运行 install.py --only machines")
        self.ask_lead(g)
        self.ask_agents(g, ms)
        team = teamcfg.load_team(ROOT, local=False)  # 向导只用类型和角色名，不受本地覆盖影响（--root 时也不读真实文件）
        errs = teamcfg.validate_group(gname, g, team, ms)
        if errs:
            raise WizardError("group 配置有问题：" + "；".join(errs))
        self.inst.write_json(self.cfg_path("groups", f"{gname}.json"), g)
        if self.a.group:
            print(f"[提示] --group {gname}：不改 active_group（现在是 {active}）；要切换用 --use-group {gname}")
        elif active != gname and (active is None or self.ask.yesno(f"把当前使用的 group 切换成 {gname}？", True)):
            self.inst.write(self.cfg_path("active_group"), gname + "\n")
        return gname

    def ask_lead(self, g: dict):
        lead = dict(g.get("lead") or {})
        team = teamcfg.load_team(ROOT, local=False)
        opts = [(t, f"{t}（{'完整支持' if s.get('status') == 'supported' else '实验性'}）")
                for t, s in team["lead_types"].items()]
        t = self.ask.choose("负责人用哪种 agent？", opts, lead.get("type") or "claude-code")
        if team["lead_types"][t].get("status") != "supported":
            print(f"[提示] {t} 当负责人是实验性的："
                  + ("没有路由 hook，挂载目录的约束只靠说明文件里的文字规则" if t == "codex"
                     else "hook 只在它的工作目录下生效，等 hub 结果要用 hub wait"))
        old_type = lead.get("type")
        lead["type"] = t
        lead["name"] = self.ask.ask("负责人的名字（写进规则里，如 Claude）",
                                    lead.get("name") if old_type == t and lead.get("name") else LEAD_NAMES.get(t, t))
        lead["workdir"] = self.ask.ask("负责人的工作目录（说明文件写在这里）", lead.get("workdir") or str(Path.home()))
        files = {k: v.get("instructions_file") for k, v in team["lead_types"].items()}
        opts = [(None, "不设")] + [(k, f"{k}（读 {files[k]}）") for k in team["lead_types"]
                                    if k != t and files[k] != files[t]]
        old_fb = (lead.get("fallback") or {}).get("type")
        fb = self.ask.choose("负责人额度不足时，由哪种 agent 当备用负责人？（同一个工作目录，另写一份说明文件；"
                             "要和负责人读不同的说明文件）", opts, old_fb if old_fb in [o[0] for o in opts] else None)
        if fb:
            keep = lead.get("fallback") or {}
            lead["fallback"] = {"type": fb, "name": keep.get("name") if keep.get("type") == fb and keep.get("name")
                                else teamcfg.LEAD_NAMES.get(fb, fb)}
        else:
            if old_fb:
                self.warn(f"不再设备用负责人：工作目录里 {files.get(old_fb)} 的说明段不会自动删除，"
                          f"需要时运行 install.py --remove-lead <文件>")
            lead.pop("fallback", None)
        g["lead"] = lead

    def candidates(self, g: dict, ms: Dict[str, dict]) -> List[Tuple[str, str, str]]:
        """[(agent 名, 机器, 类型)]：group 里已有的 + 机器上探测到、还没加进来的。"""
        seen = {(a["machine"], a["type"]) for a in g.get("agents", {}).values()}
        out = [(n, a["machine"], a["type"]) for n, a in g.get("agents", {}).items()]
        for mname, m in ms.items():
            for t in (m.get("detected") or {}):
                if (mname, t) not in seen:
                    if m["connection"] == "local":
                        name = t
                    else:
                        name = mname if t == "codex" else f"{t}-{mname}"
                    while name in {c[0] for c in out}:
                        name += "-2"
                    out.append((name, mname, t))
        return out

    def ask_agents(self, g: dict, ms: Dict[str, dict]):
        agents = dict(g.get("agents") or {})
        team = teamcfg.load_team(ROOT, local=False)
        for name, mname, t in self.candidates(g, ms):
            old = agents.get(name)
            m = ms.get(mname)
            if m is None:
                if not self.ask.yes and self.ask.yesno(f"agent {name} 所在的机器 {mname} 没有机器文件，从 group 里去掉它？", True):
                    agents.pop(name, None)
                else:
                    self.warn(f"agent {name} 所在的机器 {mname} 没有机器文件，先保留原样（group 校验会拦下，不会写入）")
                continue
            logged_in = ((m.get("detected") or {}).get(t) or {}).get("login", True)
            default_join = bool(old) or (not self.ask.yes and logged_in)  # 新发现但没登录的默认不加
            if not self.ask.yesno(f"{'保留' if old else '加入'} {name}（{mname} 上的 {t}"
                                  f"{'，没有登录' if not logged_in else ''}）？", default_join):
                agents.pop(name, None)
                continue
            agents[name] = self.ask_agent(name, mname, t, m, old or {}, team)
            info = (m.get("detected") or {}).get(t)
            if info and not info.get("login"):
                self.warn(login_hint(mname, m, t))
        self.ask_fallbacks(agents)
        g["agents"] = agents
        lead_t = g["lead"]["type"]
        same = [n for n, a in agents.items() if a["type"] == lead_t and a["role"] == "reviewer"]
        if same:
            self.warn(f"{'、'.join(same)} 和负责人是同一种 agent（{lead_t}）又当审核员：审核会失去不同模型互相挑错的作用")

    def ask_fallbacks(self, agents: Dict[str, dict]):
        """额度不足或不可用时的备用：同一台机器上的其他 agent；审核员还可以选另一台机器上的审核员（只接审核任务）。
        - 按原来 fallback 的顺序逐条处理（顺序就是优先级）：同机器的 agent 逐个问，默认沿用原选择；
          手写的"同一 agent 换模型"条目（对象写法）仍然有效就原样保留。
        - 已经无效的条目（目标被删、换了机器、变成"自己的同一个模型"）去掉并警告。
        - 原来没提到的同机器 agent 追加在后面：没设过 fallback 默认加上，设过的默认不加。
        - 最后是另一台机器上的审核员：没设过 fallback、又没有同机器备用时，默认加上第一个，其余默认不加。"""
        def ask(name, p, default):
            where = "同机器上的" if agents[p]["machine"] == agents[name]["machine"] else f"{agents[p]['machine']} 上的审核员"
            return self.ask.yesno(f"{name} 额度不足或不可用时，让{where} {p} 接手？", default)
        for name, a in agents.items():
            old = a.get("fallback")
            peers = [n for n, b in agents.items() if n != name and b["machine"] == a["machine"]]
            remote = [n for n, b in agents.items() if b["machine"] != a["machine"] and teamcfg.may_back_up(a, b)]
            fb, seen = [], set()
            for e in old or []:
                target = e if isinstance(e, str) else (e.get("agent") if isinstance(e, dict) else None)
                model = e.get("model") if isinstance(e, dict) else None
                why = None
                if not isinstance(target, str) or target not in agents:
                    why = "已经不在 group 里"
                elif not teamcfg.may_back_up(a, agents[target]):
                    why = f"在 {agents[target]['machine']}，和 {name} 不在同一台机器上"
                elif target == name and model in (None, a.get("model")):
                    why = "和它自己用的是同一个模型"
                if why:
                    self.warn(f"{name} 的备用 {target if isinstance(target, str) else e!r}{'（' + model + '）' if model else ''}{why}，去掉")
                    continue
                if isinstance(e, dict):
                    if (target, model) not in seen:
                        fb.append(e)
                        seen.add((target, model))
                elif target not in seen and ask(name, target, True):
                    fb.append(target)
                    seen.add(target)
                else:
                    seen.add(target)
            for p in peers:
                if p not in seen and ask(name, p, old is None):
                    fb.append(p)
            for p in remote:
                if p not in seen and ask(name, p, old is None and not fb):
                    fb.append(p)
            if fb or old is not None or peers or remote:
                a["fallback"] = fb  # 拒绝全部时写 []：显式记下"没有备用"，下次不再默认加上
            else:
                a.pop("fallback", None)

    def ask_agent(self, name, mname, t, m, old, team) -> dict:
        a = dict(old)
        a.update(machine=mname, type=t)
        a["role"] = self.ask.choose(f"{name} 的角色：", [("reviewer", "审核员（只读）"), ("executor", "执行者（改代码）")],
                                    old.get("role") or ("executor" if t == "codex" else "reviewer"))
        models = (m.get("models") or {}).get(t) or []
        params = team["agent_types"][t].get("params", [])
        if "model" in params:
            opts = [(x["id"], x["id"] + (f"（{x['label']}）" if x.get("label") else "")) for x in models]
            opts += [(None, "用 agent 自己的配置（写 null）"), ("__manual__", "手动输入")]
            default = old["model"] if "model" in old else (models[0]["id"] if models else None)
            if not models:
                print(f"[提示] 没拿到 {mname} 上 {t} 的模型列表，可以手动输入或用 agent 自己的配置")
            v = self.ask.choose(f"{name} 用哪个模型？", opts, default if default in [o[0] for o in opts] else "__manual__")
            if v == "__manual__":
                v = self.ask.ask("模型名", old.get("model"), allow_empty=False)
            a["model"] = v
        else:
            a["model"] = None
        if "effort" in params:
            efforts = teamcfg.model_efforts(m, t, a["model"]) if a["model"] else None
            if a["model"] and EFFORT_SUFFIX.search(a["model"]):
                print(f"[提示] {a['model']} 的名字里已经带了推理强度，建议 effort 选 null，避免两边设置冲突")
            levels = efforts or COMMON_EFFORTS
            opts = [(e, e) for e in levels] + [(None, "用 agent 自己的配置（写 null）"), ("__manual__", "手动输入")]
            default = old["effort"] if "effort" in old else None
            v = self.ask.choose(f"{name} 的 effort" + ("（列表来自探测）" if efforts else "（常用档位）") + "：",
                                opts, default if default in [o[0] for o in opts] else "__manual__")
            if v == "__manual__":
                v = self.ask.ask("effort", old.get("effort"), allow_empty=False)
            a["effort"] = v
        else:
            a["effort"] = None
        a["max_running"] = self.ask.ask_int(f"{name} 同时最多跑几个会话", old.get("max_running") or 2)
        home = m.get("home") or "~"
        default_cwd = old.get("cwd") or (f"~/.agent-hub/work/{name}" if m["connection"] == "local"
                                         else f"{home.rstrip('/')}/.agent-hub/work/{name}")
        a["cwd"] = self.ask.ask(f"{name} 的派活目录", default_cwd, allow_empty=False)
        if m["connection"] == "local":
            a["login_shell"] = self.ask.yesno(f"{name} 用登录 shell 运行（会加载 ~/.profile 等）？", bool(old.get("login_shell")))
        return a

    # ---------------- 自检
    def step_selftest(self, cfg):
        if self.inst.root:
            print("[自检] --root 模式下不做自检（hub 不在 --root 下运行）")
            return []
        if self.a.dry_run:
            print("[自检] --dry-run 不做自检")
            return []
        names = list(cfg.agents())
        print(f"[自检] 给 group {cfg.group_name} 的 {len(names)} 个 agent 发 ping（每个最多 15 分钟）……")
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(names))) as ex:
            rows = list(ex.map(lambda n: self.ping(cfg, n), names))
        print("\n| agent | 机器 | 结果 | 角色 | Python | 代理 | 说明 |\n|---|---|---|---|---|---|---|")
        for r in rows:
            print("| " + " | ".join(table_cell(r[k]) for k in
                                    ("agent", "machine", "result", "role", "python", "proxy", "note")) + " |")
            if r["result"] != "PONG":
                self.warn(f"自检：{r['agent']} 没有正常回复（{r['note']}）")
            else:
                bad = [f"{k} {r[k]}" for k in ("role", "python", "proxy") if str(r[k]).startswith("不对")]
                if bad:
                    self.warn(f"自检：{r['agent']} 回复了，但和配置不一致：" + "；".join(bad))
        return rows

    def ping(self, cfg, name: str) -> dict:
        ag = cfg.agent(name)
        m = cfg.machines[ag["machine"]]
        row = {"agent": name, "machine": ag["machine"], "result": "失败", "role": "-", "python": "-", "proxy": "-", "note": ""}
        cmd = [sys.executable, str(ROOT / "hub"), "start", name, "--name", "selftest", "--no-schema", "--text", PING]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
        except subprocess.TimeoutExpired:
            row["note"] = "15 分钟没回复"
            return row
        reply = ""
        try:
            out = json.loads(r.stdout[r.stdout.index("{"):r.stdout.rindex("}") + 1])
            reply = str(out.get("reply") or out.get("structured") or "")
            row["note"] = "；".join(str(x) for x in (out.get("session"), out.get("error")) if x)
        except ValueError:
            pass
        if not reply and (r.returncode != 0 or not row["note"]):
            err = (r.stderr or r.stdout).strip()[-200:]
            row["note"] = "；".join(x for x in (row["note"], f"退出码 {r.returncode}", err) if x)
        row = check_pong(row, reply, ag["role"], m)
        row["note"] = " ".join(str(row["note"]).split())  # 表格一行一条：hub 的报错常常是多行
        return row


def table_cell(v) -> str:
    """Markdown 表格的一个单元格：换行压成空格，| 转义，保证一行一条、列不错位。"""
    return " ".join(str(v).split()).replace("|", "\\|")


def check_pong(row: dict, reply: str, role: str, m: dict) -> dict:
    words = reply.replace("`", " ").split()
    if "PONG" in words:
        row["result"] = "PONG"
        row["role"] = "对" if role in words else f"不对（{reply[:60]}）"
        py = m.get("python")
        if not py:
            row["python"] = "-"  # 这台机器没有 python3，没法核对
        else:
            row["python"] = "对" if re.search(rf"(?<![\d.]){re.escape(py)}(?![\d])", reply) else f"不对（应为 {py}）"
        want = "proxy" if m.get("proxy") else "direct"
        row["proxy"] = "对" if want in words else f"不对（应为 {want}）"
    elif not row["note"]:
        row["note"] = reply[:100] or "没有回复"
    return row
