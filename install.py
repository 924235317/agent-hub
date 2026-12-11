#!/usr/bin/env python3
"""agent-hub 安装器。

    install.py [--dry-run] [--yes] [--root DIR] [--group G | --use-group G] [--allow-nested-cwd]
               [--only probe|machines|group|hook|lead|selftest]
    install.py --migrate FILE [--from N --to M]
    install.py --remove-lead FILE
    install.py --export DIR

每个文件写入前都显示 diff；已有文件先备份成 <文件>.bak-<时间>；内容没变就不写。
  --dry-run   只显示 diff，不写任何文件
  --yes       不再逐个确认（diff 照样显示，备份照样做）
  --root DIR  所有读写都改到 DIR 下（绝对路径 /a/b 变成 DIR/a/b），只用于测试
  --group G   只编辑这一套 group，不改 active_group
  --use-group G  把 active_group 切到 G，并重新渲染负责人说明段和 hook
  --only      只运行其中一步（probe/machines/group/selftest 属于向导）
  --migrate   给还没有标记段的负责人说明文件做一次性迁移：把第 N–M 行（默认整个文件）换成标记段
  --remove-lead  删掉负责人说明文件里的标记段
  --export DIR   只导出 git 跟踪的文件；先扫描 config 里的主机名、用户名、家目录、路径、包名，有就拒绝导出
                 （敏感词只来自当前 config/；加 --dry-run 只扫描不复制）
"""
import argparse
import copy
import difflib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import List, Optional

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
import teamcfg  # noqa: E402
import wizard  # noqa: E402

MARK_BEGIN = "<!-- team:begin 由 agent-hub/install.py 生成，改配置后重新运行安装器，不要手改这一段 -->"
MARK_END = "<!-- team:end -->"
BEGIN_RE = re.compile(r"^<!-- team:begin\b.*-->[ \t]*$", re.M)
END_RE = re.compile(r"^<!-- team:end -->[ \t]*$", re.M)
HOOK_NAME = "vy_remote.py"
AGY_HOOK_KEY = "agent-hub-route"
STEPS = ("probe", "machines", "group", "hook", "lead", "selftest")


class InstallError(Exception):
    pass


class NeedsMigrate(Exception):
    pass


# ---------------------------------------------------------------- 标记段
def find_block(text: str):
    """返回标记段的 (起, 止) 字符位置（含两行标记和结尾换行）；没有返回 None；不成对或有多段时报错。"""
    begins, ends = list(BEGIN_RE.finditer(text)), list(END_RE.finditer(text))
    if not begins and not ends:
        return None
    if len(begins) != 1 or len(ends) != 1 or ends[0].start() < begins[0].start():
        raise InstallError(f"标记段不完整或不止一段（begin {len(begins)} 个，end {len(ends)} 个），请手工修好再运行")
    end = ends[0].end()
    if text[end:end + 1] == "\n":
        end += 1
    return begins[0].start(), end


def make_block(body: str) -> str:
    return f"{MARK_BEGIN}\n{body.rstrip()}\n{MARK_END}\n"


def upsert_block(text: Optional[str], body: str) -> str:
    """文件不存在：新建，只有标记段。存在且有标记段：替换。存在但没有标记段：NeedsMigrate。"""
    block = make_block(body)
    if text is None:
        return block
    span = find_block(text)
    if span is None:
        raise NeedsMigrate()
    return text[:span[0]] + block + text[span[1]:]


def migrate_text(text: str, body: str, frm: Optional[int] = None, to: Optional[int] = None) -> str:
    """把第 frm–to 行（从 1 数，含两端；不写就是整个文件）换成标记段。"""
    if find_block(text) is not None:
        raise InstallError("这个文件已经有标记段了，不需要迁移；直接运行安装器即可更新")
    lines = text.splitlines(keepends=True)
    if frm is None and to is None:
        if not lines:  # 空文件（比如 --remove-lead 后保留下来的）
            return make_block(body)
        frm, to = 1, len(lines)
    if frm is None or to is None or not (1 <= frm <= to <= len(lines)):
        raise InstallError(f"--from/--to 必须一起写，且 1 ≤ from ≤ to ≤ {len(lines)}")
    return "".join(lines[:frm - 1]) + make_block(body) + "".join(lines[to:])


def remove_block_text(text: str) -> str:
    span = find_block(text)
    if span is None:
        raise InstallError("这个文件里没有标记段")
    before, after = text[:span[0]], text[span[1]:]
    if before.endswith("\n\n") and after.startswith("\n"):
        after = after[1:]
    return before + after


# ---------------------------------------------------------------- 负责人的 hook 注册
def is_route_hook(handler: dict) -> bool:
    return HOOK_NAME in str(handler.get("command", ""))


def merge_claude_settings(data: dict, command: str) -> dict:
    """去掉所有指向 vy_remote.py 的旧条目，在第一个旧条目的位置（没有就放最后）插入新的两条；其他 hook 原样保留。"""
    d = copy.deepcopy(data)
    pre = d.setdefault("hooks", {}).setdefault("PreToolUse", [])
    ours = [{"matcher": m, "hooks": [{"type": "command", "command": command, "timeout": 15}]}
            for m in ("Bash", "Grep|Glob")]
    out, insert_at = [], None
    for g in pre:
        hs = g.get("hooks") or []
        keep = [h for h in hs if not is_route_hook(h)]
        if len(keep) != len(hs) and insert_at is None:
            insert_at = len(out)
        if keep or not hs:
            out.append(dict(g, hooks=keep) if hs else g)
    pos = len(out) if insert_at is None else insert_at
    d["hooks"]["PreToolUse"] = out[:pos] + ours + out[pos:]
    return d


def merge_agy_hooks(data: dict, command: str) -> dict:
    d = copy.deepcopy(data)
    d[AGY_HOOK_KEY] = {"PreToolUse": [{"matcher": "run_command",
                                       "hooks": [{"type": "command", "command": command, "timeout": 30}]}]}
    return d


def json_indent(text: Optional[str]) -> int:
    m = re.search(r"\n( +)\"", text or "")
    return len(m.group(1)) if m else 2


# ---------------------------------------------------------------- 导出前的敏感词扫描
REGEX_WORDS = {"import", "from", "as"}


def sensitive_terms(cfg_machines: dict, workdirs) -> List[str]:
    """从用户配置里收集不应出现在导出文件里的字符串：主机别名、用户名、家目录、挂载和远程路径、包名、内网域名。"""
    terms = set()
    for name, m in cfg_machines.items():
        if m.get("connection") != "local":
            terms.add(name)
        for k in ("ssh", "user", "home", "hub_dir"):
            if k == "user" and m.get("connection") == "local":
                continue  # 本机用户名已经包含在家目录路径里
            if m.get(k):
                terms.add(str(m[k]))
        for local, remote in (m.get("mounts") or {}).items():
            terms.update({teamcfg.norm_local(local), str(remote).rstrip("/")})
        route = m.get("route") or {}
        if route.get("tmp"):
            terms.add(teamcfg.norm_local(route["tmp"]))
        # 只从 import 规则里取包名；path_pattern 里的词（home、data、workspace 之类）太常见，路径本身已经在上面收了
        for pat in (route.get("import_pattern"),):
            for w in re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", pat or ""):
                if w not in REGEX_WORDS:
                    terms.add(w + "*")  # 包名按前缀匹配（规则里常写成 pkg_\w+）
        for host in ((m.get("proxy") or {}).get("no_proxy") or "").split(","):
            host = host.strip().lstrip(".")
            if "." in host and not re.fullmatch(r"[\d.]+", host) and host not in ("localhost",):
                terms.add(host)
    for w in ([workdirs] if isinstance(workdirs, str) else workdirs or []):
        full = str(Path(w).expanduser())
        terms.update({full, teamcfg.tilde(full)})
    terms.add(str(Path.home()))  # 本机用户名包含在家目录路径里，单独的用户名常和普通词重名，不收
    return sorted(t for t in terms if len(t.rstrip("*")) >= 3)


def scan_files(base: Path, files: List[str], terms: List[str]) -> List[str]:
    def pattern(t):
        if "/" in t:
            return re.escape(t)
        if t.endswith("*"):  # 前缀
            return r"(?<![A-Za-z0-9_-])" + re.escape(t[:-1])
        return r"(?<![A-Za-z0-9_-])" + re.escape(t) + r"(?![A-Za-z0-9_-])"
    pats = [(t.rstrip("*"), re.compile(pattern(t))) for t in terms]
    hits = []
    for rel in files:
        try:
            text = (base / rel).read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for no, line in enumerate(text.splitlines(), 1):
            for t, p in pats:
                if p.search(line):
                    hits.append(f"{rel}:{no}: 含有 {t!r}")
    return hits


def tracked_files(repo: Path) -> List[str]:
    r = subprocess.run(["git", "-C", str(repo), "ls-files", "-z"], capture_output=True, text=True)
    if r.returncode:
        raise InstallError(f"git ls-files 失败：{r.stderr.strip()}")
    return [f for f in r.stdout.split("\0") if f]


def export(repo: Path, dest: Path, terms: List[str], dry_run: bool = False) -> List[str]:
    """扫描通过才复制；返回命中列表（非空就没有导出）。dry_run 只扫描。"""
    files = tracked_files(repo)
    hits = scan_files(repo, files, terms)
    if hits or dry_run:
        return hits
    if dest.exists() and (not dest.is_dir() or any(dest.iterdir())):
        raise InstallError(f"导出目录 {dest} 已存在且不是空目录")
    for rel in files:
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(repo / rel, dest / rel)
    return []


# ---------------------------------------------------------------- 安装器
def under(path: Path, root: Path) -> bool:
    path, root = Path(os.path.normpath(path)), Path(os.path.normpath(root))
    return path == root or root in path.parents


class Installer:
    def __init__(self, a):
        self.a = a
        self.root = Path(a.root).resolve() if a.root else None
        self.stamp = time.strftime("%Y%m%d-%H%M%S")
        self.written, self.planned, self.notes = [], [], []
        self.hook_dst = Path.home() / ".agent-hub" / "hooks" / HOOK_NAME
        self.hub_path = ROOT / "hub"

    # ---------------- 文件操作（都经过 real()，--root 时改到 root 下）
    def real(self, path) -> Path:
        path = Path(path).expanduser()
        if not path.is_absolute():
            raise InstallError(f"内部错误：路径必须是绝对路径：{path}")
        return self.root / path.relative_to(path.anchor) if self.root else path

    def read(self, path) -> Optional[str]:
        p = self.real(path)
        return p.read_text(encoding="utf-8") if p.exists() else None

    def confirm(self, question: str, default: bool = True) -> bool:
        if self.a.yes:
            return default
        ans = input(f"{question} [{'Y/n' if default else 'y/N'}] ").strip().lower()
        return default if not ans else ans in ("y", "yes", "是")

    def note(self, msg: str):
        self.notes.append(msg)
        print(f"[提示] {msg}")

    def backup_path(self, p: Path) -> Path:
        """<文件>.bak-<时间>；同一次运行里已经有同名备份就加序号，绝不覆盖已有备份。"""
        bak, n = p.with_name(f"{p.name}.bak-{self.stamp}"), 1
        while bak.exists():
            bak, n = p.with_name(f"{p.name}.bak-{self.stamp}-{n}"), n + 1
        return bak

    def review(self, path: Path, old: Optional[str], new: str) -> bool:
        """显示 diff 并确认。返回 True 表示可以写；--dry-run 时只显示，返回 False。"""
        diff = difflib.unified_diff((old or "").splitlines(keepends=True), new.splitlines(keepends=True),
                                    fromfile=f"{path}{'（不存在）' if old is None else ''}", tofile=f"{path}（新）")
        sys.stdout.writelines(x if x.endswith("\n") else x + "\n" for x in diff)
        self.planned.append(str(path))
        if self.a.dry_run:
            print(f"[dry-run] 会写入 {path}")
            return False
        if not self.confirm(f"写入 {path}？"):
            print(f"[跳过] {path}")
            return False
        return True

    def commit(self, path: Path, content: str, mode: Optional[int] = None):
        p = self.real(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.exists():
            bak = self.backup_path(p)
            shutil.copy2(p, bak)
            print(f"[备份] {bak}")
        tmp = p.with_name(f".{p.name}.tmp-{os.getpid()}")
        tmp.write_text(content, encoding="utf-8")
        if mode is not None:
            os.chmod(tmp, mode)
        elif p.exists():
            shutil.copymode(p, tmp)
        os.replace(tmp, p)
        self.written.append(str(path))
        print(f"[写入] {path}")

    def write(self, path, content: str, mode: Optional[int] = None) -> bool:
        """返回 True 表示这次真的写了。内容没变、--dry-run、用户拒绝都返回 False。"""
        path = Path(path).expanduser()
        old = self.read(path)
        if old == content:
            print(f"[不变] {path}")
            return False
        if not self.review(path, old, content):
            return False
        self.commit(path, content, mode)
        return True

    def in_place(self, path, content: str) -> bool:
        """文件现在是不是这个内容（--dry-run 时按"会写入"算）：后续步骤依赖前面的文件已经落地时用。"""
        return self.a.dry_run or self.read(path) == content

    def write_json(self, path, obj) -> bool:
        old = self.read(path)
        if old is not None:
            try:
                if json.loads(old) == obj:
                    print(f"[不变] {path}")
                    return False
            except ValueError:
                pass
        return self.write(path, self.json_text(path, obj))

    def json_text(self, path, obj) -> str:
        return json.dumps(obj, ensure_ascii=False, indent=json_indent(self.read(path))) + "\n"

    def json_in_place(self, path, obj) -> bool:
        if self.a.dry_run:
            return True
        old = self.read(path)
        try:
            return old is not None and json.loads(old) == obj
        except ValueError:
            return False

    def load_json_file(self, path) -> dict:
        old = self.read(path)
        if not old:
            return {}
        try:
            d = json.loads(old)
        except ValueError as e:
            raise InstallError(f"{path} 不是合法的 JSON（{e}），请先修好再运行")
        if not isinstance(d, dict):
            raise InstallError(f"{path} 的顶层不是 JSON 对象，请先修好再运行")
        return d

    def remove(self, path) -> bool:
        path = Path(path).expanduser()
        p = self.real(path)
        if not p.exists():
            return False
        self.planned.append(f"删除 {path}")
        if self.a.dry_run:
            print(f"[dry-run] 会删除 {path}")
            return False
        bak = self.backup_path(p)
        os.replace(p, bak)
        self.written.append(f"删除 {path}")
        print(f"[删除] {path}（留了备份 {bak}）")
        return True

    # ---------------- 配置
    @property
    def cfgdir(self) -> Path:
        return self.real(ROOT / "config")

    def config(self, group: Optional[str] = None) -> "teamcfg.Config":
        if not self.cfgdir.is_dir():
            raise InstallError(f"没有 {self.cfgdir}：先运行安装向导生成配置（install.py，不带 --only）")
        try:
            cfg = teamcfg.Config(ROOT, group=group, cfgdir=self.cfgdir)
            cfg.display_cfgdir = ROOT / "config"  # 写进说明文件的是逻辑路径；--root 时真实路径在临时目录下
            return cfg
        except teamcfg.ConfigError as e:
            raise InstallError(f"配置有问题：{e}")

    def lead_file(self, cfg) -> Path:
        lt = cfg.team["lead_types"][cfg.lead["type"]]
        return Path(cfg.lead["workdir"]).expanduser() / lt["instructions_file"]

    def check_nested(self, cfg):
        """本机 agent 的派活目录嵌套在负责人工作目录下，而且它读的项目说明文件和负责人的是同一个文件名
        （例如负责人是 agy、agent 是 codex，都读 AGENTS.md）：它会读到负责人的说明文件。"""
        workdir = Path(cfg.lead["workdir"]).expanduser()
        lts = cfg.team["lead_types"]
        lead_file = lts[cfg.lead["type"]]["instructions_file"]
        bad = []
        for name, ag in cfg.agents().items():
            m = cfg.machines[ag["machine"]]
            reads = (lts.get(ag["type"]) or {}).get("instructions_file")
            if m["connection"] == "local" and reads == lead_file and under(Path(ag["cwd"]).expanduser(), workdir):
                bad.append(f"{name}（{ag['cwd']}）")
        if bad and not self.a.allow_nested_cwd:
            raise InstallError(f"这些 agent 的派活目录在负责人工作目录 {workdir} 下，而且和负责人读同一个说明文件 {lead_file}，"
                               f"会读到负责人的说明文件：{'、'.join(bad)}。请把派活目录移到外面"
                               f"（默认 ~/.agent-hub/work/<agent>），确实要这样做就加 --allow-nested-cwd")
        for b in bad:
            self.note(f"派活目录嵌套（已用 --allow-nested-cwd 放行）：{b}")

    def hook_command(self) -> str:
        return f"python3 -I {self.hook_dst}"

    # ---------------- 步骤
    def registered_hooks(self) -> List[str]:
        """已经注册过路由 hook 的地方（新旧位置都算），没有挂载目录时用来提示。"""
        found = []
        if self.real(self.hook_dst).exists():
            found.append(str(self.hook_dst))
        settings = Path.home() / ".claude" / "settings.json"
        try:
            d = json.loads(self.read(settings) or "{}")
            if any(is_route_hook(h) for g in d.get("hooks", {}).get("PreToolUse", []) for h in g.get("hooks") or []):
                found.append(f"{settings} 里的 PreToolUse 条目")
        except (ValueError, AttributeError):
            pass
        return found

    def step_hook(self, cfg):
        route = teamcfg.hook_route_config(cfg, str(self.hub_path))
        lt = cfg.team["lead_types"][cfg.lead["type"]]
        if not route["servers"]:
            found = self.registered_hooks()
            if found:
                self.note("现在没有远程挂载目录，不需要路由 hook；以前装的没有自动删除：" + "、".join(found))
            else:
                print("[hook] 没有远程挂载目录，不装路由 hook")
            return
        # 主负责人和备用负责人（如果有）各自要注册的 hook；两者都没有可用的 hook 就不写路由表和脚本
        leads = [cfg.lead] + ([cfg.fallback_lead().lead] if cfg.lead.get("fallback") else [])
        kinds = []
        for i, ld in enumerate(leads):
            k = cfg.team["lead_types"][ld["type"]].get("hook")
            who = "负责人" if i == 0 else "备用负责人"
            if k not in ("claude-settings", "agy-hooks-json"):
                self.note(f"{who}类型 {ld['type']} 目前没有可用的 hook：挂载目录的路由只靠说明文件里的文字规则约束")
            elif (k, ld["workdir"]) not in [(x[0], x[1]) for x in kinds]:
                kinds.append((k, ld["workdir"]))
        if not kinds:
            print("[hook] 没有需要注册的 hook，不装路由 hook 文件")
            return
        # 先写路由表、再写脚本、最后注册；前一步没落地（用户拒绝或写失败）就不做后面的，
        # 否则注册了的 hook 读不到路由表会 fail-closed，拦掉所有命令
        route_path = self.hook_dst.with_suffix(".json")
        self.write_json(route_path, route)
        if not self.json_in_place(route_path, route):
            self.note(f"{route_path} 没有写入，后面的 hook 脚本和注册都跳过了")
            return
        script = (ROOT / "hooks" / HOOK_NAME).read_text(encoding="utf-8")
        self.write(self.hook_dst, script, mode=0o755)
        if not self.in_place(self.hook_dst, script):
            self.note(f"{self.hook_dst} 没有写入，hook 注册跳过了")
            return
        for kind, workdir in kinds:
            if kind == "claude-settings":
                path = Path.home() / ".claude" / "settings.json"
                self.write_json(path, merge_claude_settings(self.load_json_file(path), self.hook_command()))
            else:
                path = Path(workdir).expanduser() / ".agents" / "hooks.json"
                self.write_json(path, merge_agy_hooks(self.load_json_file(path), self.hook_command()))

    def step_lead(self, cfg):
        """主负责人的说明段；配了 lead.fallback 时，同一个工作目录里再写备用负责人的说明段。"""
        self.write_lead(cfg)
        fb = cfg.fallback_lead()
        if fb is not None:
            print(f"[lead] 备用负责人 {fb.lead['name']}（{fb.lead['type']}）的说明段写到 {self.lead_file(fb)}")
            self.write_lead(fb)

    def write_lead(self, cfg):
        lt = cfg.team["lead_types"][cfg.lead["type"]]
        if lt.get("status") != "supported":
            self.note(f"负责人类型 {cfg.lead['type']} 是实验性的（{lt.get('status')}），限制见 INSTALL.md")
        path = self.lead_file(cfg)
        body = teamcfg.render_lead(cfg, teamcfg.tilde(str(self.hub_path)), teamcfg.tilde(str(self.hook_dst)))
        try:
            new = upsert_block(self.read(path), body)
        except NeedsMigrate:
            self.note(f"{path} 已存在但没有标记段，没有写入。先运行一次迁移："
                      f"install.py --migrate {path} [--from N --to M]（把旧的那几行换成标记段）")
            return
        self.write(path, new)

    def run_steps(self, cfg, steps, checked=False):
        """hook / lead 两步：按已经写好的配置生成文件。"""
        if not checked:
            self.check_nested(cfg)
        for st in steps:
            getattr(self, f"step_{st}")(cfg)

    def run(self, only: Optional[str], wiz: Optional["wizard.Wizard"] = None):
        """完整流程：机器 → group（含负责人、agent、挂载）→ hook → 负责人说明文件 → 自检。--only 只跑其中一步。"""
        wiz = wiz or wizard.Wizard(self)
        try:
            if only == "probe":
                wiz.step_probe()
            elif only == "machines":
                wiz.step_machines()
            elif only == "group":
                wiz.step_group()
            elif only == "selftest":
                wiz.step_selftest(self.config(None))
            elif only in ("hook", "lead"):
                self.run_steps(self.config(None), (only,))
            else:
                wiz.step_machines()
                wiz.step_group()
                if self.a.dry_run:
                    try:
                        cfg = self.config(None)
                    except InstallError:
                        print("[dry-run] 配置还没写入，后面的 hook、负责人说明文件和自检没法预览")
                        return
                    print("[dry-run] 下面的 hook 和负责人说明文件按磁盘上现有的配置预览（不含这次向导里的改动）")
                else:
                    cfg = self.config(None)
                self.run_steps(cfg, ("hook", "lead"))
                wiz.step_selftest(cfg)
        except wizard.WizardError as e:
            raise InstallError(str(e))
        finally:
            self.notes += [f"（警告）{w}" for w in wiz.warnings]

    def use_group(self, name: str):
        new = self.config(name)
        try:
            old = self.config(None)
        except InstallError:
            old = None
        self.check_nested(new)  # 先检查，检查不过就不切换
        self.write(ROOT / "config" / "active_group", name + "\n")
        if not self.in_place(ROOT / "config" / "active_group", name + "\n"):
            self.note(f"active_group 没有切换，负责人说明文件和 hook 也不动")
            return
        self.run_steps(new, ("hook", "lead"), checked=True)

        def norm(p):
            return os.path.normpath(os.path.expanduser(p))
        if old is not None and (old.lead["type"], norm(old.lead["workdir"])) != (new.lead["type"], norm(new.lead["workdir"])):
            self.note(f"负责人从 {old.lead['type']}（{old.lead['workdir']}）换成了 {new.lead['type']}"
                      f"（{new.lead['workdir']}）。旧负责人的说明文件 {self.lead_file(old)} 里的标记段和它的 hook 没有删，"
                      f"不再需要就运行 install.py --remove-lead {self.lead_file(old)}")

    def migrate(self, file: str, frm, to):
        cfg = self.config(self.a.group)
        path = Path(os.path.abspath(os.path.expanduser(file)))
        text = self.read(path)
        if text is None:
            raise InstallError(f"{path} 不存在；不存在的文件直接运行安装器就会新建")
        body = teamcfg.render_lead(cfg, teamcfg.tilde(str(self.hub_path)), teamcfg.tilde(str(self.hook_dst)))
        self.write(path, migrate_text(text, body, frm, to))

    def remove_lead(self, file: str):
        path = Path(os.path.abspath(os.path.expanduser(file)))
        text = self.read(path)
        if text is None:
            raise InstallError(f"{path} 不存在")
        new = remove_block_text(text)
        if not self.review(path, text, new):
            return
        if not new.strip() and self.confirm(f"{path} 去掉标记段后只剩空白，删掉这个文件？", default=False):
            self.remove(path)  # 原文件改名成备份，内容完整保留
        else:
            self.commit(path, new)

    def do_export(self, dest: str):
        cfg = self.config(None)
        workdirs = []
        for p in sorted(self.real(ROOT / "config" / "groups").glob("*.json")):
            try:
                workdirs.append(json.loads(p.read_text(encoding="utf-8"))["lead"]["workdir"])
            except (ValueError, KeyError, TypeError):
                pass
        terms = sensitive_terms(cfg.machines, workdirs)
        hits = export(ROOT, Path(dest).expanduser().resolve(), terms, dry_run=self.a.dry_run)
        if hits:
            print("下面这些 git 跟踪的文件里有你配置里的私有信息，没有导出：")
            for h in hits:
                print("  " + h)
            return 1
        print(f"{'[dry-run] 扫描通过，没有复制' if self.a.dry_run else f'已导出到 {dest}'}"
              f"（共扫描 {len(terms)} 个敏感词，没有命中）")
        return 0

    def summary(self):
        if self.notes:
            print("\n需要你留意：")
            for n in self.notes:
                print("  - " + n)
        if self.a.dry_run:
            print(f"\n[dry-run] 会写入 {len(self.planned)} 个文件：" + ("、".join(self.planned) or "无"))
        else:
            print(f"\n写入了 {len(self.written)} 个文件" + ("：" + "、".join(self.written) if self.written else
                                                    "（没有需要写入的文件）"))


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--yes", action="store_true")
    p.add_argument("--root")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--group")
    g.add_argument("--use-group")
    p.add_argument("--only", choices=STEPS)
    p.add_argument("--allow-nested-cwd", action="store_true")
    p.add_argument("--migrate", metavar="FILE")
    p.add_argument("--from", dest="frm", type=int)
    p.add_argument("--to", type=int)
    p.add_argument("--remove-lead", metavar="FILE")
    p.add_argument("--export", metavar="DIR")
    a = p.parse_args(argv)
    inst = Installer(a)
    try:
        if a.export:
            return inst.do_export(a.export)
        if a.migrate:
            inst.migrate(a.migrate, a.frm, a.to)
        elif a.remove_lead:
            inst.remove_lead(a.remove_lead)
        elif a.use_group:
            inst.use_group(a.use_group)
        else:
            if a.group:
                print(f"[提示] --group {a.group}：只编辑这一套 group，不改 active_group；负责人说明段和 hook 按当前 active group 生成")
            inst.run(a.only)
    except InstallError as e:
        print(f"[错误] {e}", file=sys.stderr)
        return 2
    inst.summary()
    return 0


if __name__ == "__main__":
    sys.exit(main())
