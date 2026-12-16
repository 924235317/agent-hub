#!/usr/bin/env python3
"""agent-hub 的网页配置界面：hub web [--port 8765] [--root DIR]

只监听 127.0.0.1；从别的电脑访问用 ssh -L 8765:127.0.0.1:8765 <这台机器>。
网页能改：当前 group 的 agent、默认模型、负责人的备用、当前用哪个 group、角色权限（team.local.json）、
角色提示词（config/prompts/*.md）。保存前用 hub 自己的校验检查，写前全部检查完；按批次备份，可以恢复。
保存后：新开的会话全部生效；已有会话续轮时，角色提示词、并发上限、备用生效，模型和权限沿用开会话时的设置。
负责人说明文件（CLAUDE.md / AGENTS.md）和路由 hook 在保存时重新生成。
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import difflib
import errno
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import shutil
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, List, Optional

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
import install  # noqa: E402
import teamcfg  # noqa: E402
import wizard  # noqa: E402
from concurrent.futures import ThreadPoolExecutor  # noqa: E402

NAME_RE = re.compile(r"\A[A-Za-z0-9_-]+\Z")  # \Z：$ 会放过结尾的换行
BATCH_RE = re.compile(r"\A\d{8}-\d{6}-\d{6}\Z")
HOST_RE = re.compile(r"(?:localhost|127\.0\.0\.1|\[::1\])(?::\d+)?")
KEEP_BATCHES = 20
MAX_BODY = 1024 * 1024


class WebError(Exception):
    def __init__(self, status: int, msg: str, errors: Optional[List[str]] = None):
        super().__init__(msg)
        self.status, self.msg, self.errors = status, msg, errors or []


def sha(text: Optional[str]) -> Optional[str]:
    return None if text is None else hashlib.sha256(text.encode("utf-8")).hexdigest()


def atomic_write(p: Path, content: str, mode: Optional[int] = None):
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=f".{p.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        if mode is not None:
            os.chmod(tmp, mode)  # 替换前就设好权限，不留不可执行的窗口
        elif p.exists():
            shutil.copymode(p, tmp)
        else:
            os.chmod(tmp, 0o644)
        os.replace(tmp, p)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


class Capture(install.Installer):
    """install 的 hook / lead 步骤，但不写盘、不交互：要写的内容记进 self.out = {真实路径: (旧, 新)}。"""

    def __init__(self, root: Optional[str]):
        super().__init__(argparse.Namespace(root=root, yes=True, dry_run=False, allow_nested_cwd=False))
        self.out: Dict[Path, tuple] = {}
        self.msgs: List[str] = []

    def read(self, path):
        p = self.real(path)
        if p in self.out:
            return self.out[p][1]
        return p.read_text(encoding="utf-8") if p.exists() else None

    def write(self, path, content, mode=None):
        p = self.real(Path(path).expanduser())
        old = p.read_text(encoding="utf-8") if p.exists() else None
        if old == content:
            self.out.pop(p, None)
            return False
        self.out[p] = (old, content, mode)
        return True

    def in_place(self, path, content):
        return self.read(path) == content

    def json_in_place(self, path, obj):
        old = self.read(path)
        try:
            return old is not None and json.loads(old) == obj
        except ValueError:
            return False

    def note(self, msg):
        self.msgs.append(msg)

    # 防呆：hook / lead 步骤要是以后直接调用这些写盘方法，宁可报错也不能悄悄写盘
    def commit(self, *a, **k):
        raise RuntimeError("Capture 不应该直接写盘（install.Installer.commit 被调用了）")

    def remove(self, *a, **k):
        raise RuntimeError("Capture 不应该删文件（install.Installer.remove 被调用了）")

    def review(self, *a, **k):
        raise RuntimeError("Capture 不应该交互确认（install.Installer.review 被调用了）")

    def write_lead(self, cfg):
        path = self.lead_file(cfg)
        body = teamcfg.render_lead(cfg, teamcfg.tilde(str(self.hub_path)), teamcfg.tilde(str(self.hook_dst)))
        try:
            new = install.upsert_block(self.read(path), body)
        except install.NeedsMigrate:
            raise WebError(400, f"{path} 已存在但没有标记段：先运行 install.py --migrate {path}")
        except install.InstallError as e:
            raise WebError(400, f"{path}：{e}")
        self.write(path, new)


def models_script(proxy: Optional[dict]) -> str:
    """只查模型列表（codex debug models、agy models），比完整探测快。输出格式和 wizard 的探测一样。"""
    lines = teamcfg.proxy_init(proxy) + [
        f"echo {wizard.BEGIN}",
        "if command -v timeout >/dev/null 2>&1; then _t() { timeout 60 \"$@\"; }; else _t() { \"$@\"; }; fi",
        "command -v codex >/dev/null 2>&1 && echo \"codex_models=$(_t codex debug models 2>/dev/null | base64 | tr -d '\\n')\"",
        "command -v agy >/dev/null 2>&1 && echo \"agy_models=$(_t agy models 2>/dev/null | base64 | tr -d '\\n')\"",
        f"echo {wizard.END}",
    ]
    return "\n".join(lines) + "\n"


def validate_prompt(name: str, text, cfg: "teamcfg.Config") -> List[str]:
    """角色提示词：名字在白名单里、非空、≤64 KB、占位符都认识；负责人规则不能含标记段边界行。"""
    if name not in teamcfg.PROMPT_NAMES:
        return [f"提示词名字只能是 {'/'.join(teamcfg.PROMPT_NAMES)}：{name!r}"]
    if not isinstance(text, str) or not text.strip():
        return [f"{name} 提示词不能为空（想用默认就点\"恢复默认\"）"]
    if len(text.encode("utf-8")) > teamcfg.PROMPT_MAX:
        return [f"{name} 提示词超过 {teamcfg.PROMPT_MAX // 1024} KB"]
    errs = []
    if name == "lead":
        if install.BEGIN_RE.search(text) or install.END_RE.search(text):
            errs.append("负责人提示词里不能有 <!-- team:begin ... --> 或 <!-- team:end --> 这样的行（会弄坏生成的说明文件）")
        ctx = teamcfg.lead_ctx(cfg, "~/hub", "~/hook.py")
    else:
        agent = next(iter(cfg.agents()))
        ctx = {**cfg.team_ctx(), **cfg.env_ctx(agent)}
    try:
        teamcfg.render(text, ctx, strict=True)
    except teamcfg.ConfigError as e:
        errs.append(f"{name} 提示词：{e}（可用的占位符见页面）")
    return errs


def placeholder_lists(cfg: "teamcfg.Config") -> Dict[str, List[str]]:
    agent = next(iter(cfg.agents()))
    role = sorted(teamcfg.flatten({**cfg.team_ctx(), **cfg.env_ctx(agent)}))
    lead = sorted(teamcfg.flatten(teamcfg.lead_ctx(cfg, "~/hub", "~/hook.py")))
    return {"executor": role, "reviewer": role, "lead": lead}


class Store:
    """配置目录的读、预览、保存、恢复。写操作都在 self.lock 里。"""

    def __init__(self, root: Optional[str] = None, runner=None):
        self.root = root
        self.runner = runner or wizard.Runner()
        self.lock = threading.Lock()
        probe = Capture(root)
        self.cfgdir = probe.cfgdir
        if not self.cfgdir.is_dir():
            raise SystemExit(f"[hub web] 没有 {self.cfgdir}：先运行 install.py 生成配置（旧的 hosts.json 方式不支持网页配置）")
        self.backups = self.cfgdir / "backups"

    # ------------------------------------------------ 文件
    def rels(self) -> List[str]:
        groups = sorted(p.name for p in (self.cfgdir / "groups").glob("*.json"))
        return (["active_group", "team.local.json"] + [f"groups/{g}" for g in groups]
                + [f"prompts/{n}.md" for n in teamcfg.PROMPT_NAMES])

    def read(self, rel: str) -> Optional[str]:
        p = self.cfgdir / rel
        return p.read_text(encoding="utf-8") if p.is_file() else None

    def versions(self) -> Dict[str, Optional[str]]:
        return {r: sha(self.read(r)) for r in self.rels()}

    def active(self, files: Optional[Dict[str, Optional[str]]] = None) -> str:
        text = (files or {}).get("active_group") if files and "active_group" in files else self.read("active_group")
        return (text or "").strip()

    @staticmethod
    def default_prompt(name: str) -> str:
        return teamcfg.prompt_path(ROOT, ROOT / "__no_overrides__", name).read_text(encoding="utf-8")

    # ------------------------------------------------ 状态
    def state(self) -> dict:
        cfg = teamcfg.Config(ROOT, cfgdir=self.cfgdir)
        base_team = teamcfg.load_team(ROOT, local=False)
        local = json.loads(self.read("team.local.json") or "{}")
        prompts = {}
        for n in teamcfg.PROMPT_NAMES:
            over = self.read(f"prompts/{n}.md")
            default = self.default_prompt(n)
            prompts[n] = {"text": over if over is not None else default, "overridden": over is not None, "default": default}
        machines = {n: {"connection": m.get("connection"), "models": m.get("models") or {}} for n, m in cfg.machines.items()}
        return {"active": cfg.group_name, "groups": [g[:-5] for g in sorted(p.name for p in (self.cfgdir / "groups").glob("*.json"))],
                "group": cfg.raw_group, "roles": {r: {t: dict(base_team["roles"][r].get(t) or {}) for t in teamcfg.LOCAL_ROLE_KEYS}
                                                   for r in teamcfg.ROLES},
                "team_local": local, "prompts": prompts, "placeholders": placeholder_lists(cfg),
                "machines": machines, "agent_types": list(cfg.team["agent_types"]),
                "roles_names": list(teamcfg.ROLES), "lead_types": list(cfg.team["lead_types"]),
                "perm_values": {k: list(v) for k, v in teamcfg.PERM_VALUES.items()},
                "common_efforts": list(wizard.COMMON_EFFORTS),
                "local_role_keys": {k: list(v) for k, v in teamcfg.LOCAL_ROLE_KEYS.items()},
                "versions": self.versions(), "backups": self.list_backups(), "warnings": cfg.warnings}

    # ------------------------------------------------ 把网页提交的改动变成文件内容
    def changes_to_files(self, ch: dict) -> Dict[str, Optional[str]]:
        """网页提交：{"group": {"agents", "defaults", "lead_fallback"}, "team_local": {...}|null,
        "prompts": {名字: 文本|null（恢复默认）}}。只编辑当前 active group；lead 只能改 fallback。"""
        if not isinstance(ch, dict):
            raise WebError(400, "请求体必须是 JSON 对象")
        files: Dict[str, Optional[str]] = {}
        gname = self.active()
        if "group" in ch:
            g = ch["group"]
            if not isinstance(g, dict):
                raise WebError(400, "group 必须是对象")
            unknown = set(g) - {"agents", "defaults", "lead_fallback"}
            if unknown:
                raise WebError(400, f"group 里不能改这些字段：{', '.join(sorted(unknown))}")
            try:
                disk = json.loads(self.read(f"groups/{gname}.json") or "{}")
            except ValueError as e:
                raise WebError(400, f"groups/{gname}.json 不是合法的 JSON（{e}），请先手工修好")
            new = copy.deepcopy(disk)
            if "agents" in g:
                if not isinstance(g["agents"], dict) or any(not NAME_RE.match(str(n)) for n in g["agents"]):
                    raise WebError(400, "agent 名只能用字母、数字、下划线和短横线")
                new["agents"] = g["agents"]
            if "defaults" in g:
                if g["defaults"]:
                    new["defaults"] = g["defaults"]
                else:
                    new.pop("defaults", None)
            if "lead_fallback" in g:
                lead = dict(new.get("lead") or {})
                if g["lead_fallback"]:
                    lead["fallback"] = g["lead_fallback"]
                else:
                    lead.pop("fallback", None)
                new["lead"] = lead  # type/name/workdir 保留磁盘上的值
            if new != disk:  # 没改就不重写（保留原文件的格式）
                files[f"groups/{gname}.json"] = json.dumps(new, ensure_ascii=False, indent=1) + "\n"
        if "team_local" in ch:
            tl = ch["team_local"]
            if tl is not None and not isinstance(tl, dict):
                raise WebError(400, "team_local 必须是对象或 null")
            try:
                disk_tl = json.loads(self.read("team.local.json") or "null")
            except ValueError:
                disk_tl = "坏的"  # 磁盘上的坏了：照写新的
            if (tl or None) != (disk_tl or None):
                files["team.local.json"] = None if not tl else json.dumps(tl, ensure_ascii=False, indent=1) + "\n"
        if "prompts" in ch:
            if not isinstance(ch["prompts"], dict):
                raise WebError(400, "prompts 必须是对象")
            for n, text in ch["prompts"].items():
                if n not in teamcfg.PROMPT_NAMES:
                    raise WebError(400, f"提示词名字只能是 {'/'.join(teamcfg.PROMPT_NAMES)}：{n!r}")
                if text is not None and self.read(f"prompts/{n}.md") is None and str(text) == self.default_prompt(n):
                    continue  # 和默认模板一样、本来也没覆盖：不生成覆盖文件
                files[f"prompts/{n}.md"] = None if text is None else str(text)
        if "active_group" in ch:
            name = ch["active_group"]
            if not isinstance(name, str) or not NAME_RE.match(name):
                raise WebError(400, "group 名只能用字母、数字、下划线和短横线")
            if self.read(f"groups/{name}.json") is None:
                raise WebError(400, f"没有 group {name}")
            files["active_group"] = name + "\n"
        return files

    # ------------------------------------------------ 预览：校验 + 算出要写的所有文件
    def plan(self, files: Dict[str, Optional[str]]) -> dict:
        """files：{配置目录里的相对路径: 新内容 或 None（删除）}。不写盘，返回校验结果和所有文件的新旧内容。"""
        for rel in files:
            if rel not in self.rels() and not (rel.startswith("groups/") and NAME_RE.match(rel[7:-5] or "")
                                                and rel.endswith(".json")):
                raise WebError(400, f"不能改这个文件：{rel}")
        tmp = Path(tempfile.mkdtemp(prefix="hubweb-"))
        try:
            shutil.copytree(self.cfgdir, tmp / "config", ignore=shutil.ignore_patterns("backups", "web.token", ".web.token.*"))
            for rel, content in files.items():
                p = tmp / "config" / rel
                if content is None:
                    with contextlib.suppress(FileNotFoundError):
                        p.unlink()
                else:
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(content, encoding="utf-8")
            errors, warnings, outputs = [], [], {}
            try:
                cfg = teamcfg.Config(ROOT, cfgdir=tmp / "config")
            except teamcfg.ConfigError as e:
                return {"ok": False, "errors": [x.strip() for x in str(e).splitlines() if x.strip()],
                        "warnings": [], "diffs": self.diffs(files, {})}
            cfg.display_cfgdir = ROOT / "config"
            warnings += cfg.warnings
            for n in teamcfg.PROMPT_NAMES:
                text = (tmp / "config" / "prompts" / f"{n}.md")
                if text.exists():
                    errors += validate_prompt(n, text.read_text(encoding="utf-8"), cfg)
            if errors:
                return {"ok": False, "errors": errors, "warnings": warnings, "diffs": self.diffs(files, {})}
            cap = Capture(self.root)
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    cap.run_steps(cfg, ("hook", "lead"))
            except (install.InstallError, teamcfg.ConfigError) as e:
                return {"ok": False, "errors": [str(e)], "warnings": warnings, "diffs": self.diffs(files, {})}
            except WebError as e:
                return {"ok": False, "errors": [e.msg], "warnings": warnings, "diffs": self.diffs(files, {})}
            outputs = cap.out
            return {"ok": True, "errors": [], "warnings": warnings + cap.msgs, "diffs": self.diffs(files, outputs),
                    "_outputs": outputs}
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def diffs(self, files, outputs) -> List[dict]:
        out = []
        for rel, new in files.items():
            old = self.read(rel)
            if old != new:
                out.append({"file": f"config/{rel}", "diff": udiff(old, new, f"config/{rel}")})
        for p, (old, new, _mode) in outputs.items():
            out.append({"file": str(p), "diff": udiff(old, new, str(p))})
        return out

    # ------------------------------------------------ 写
    def check_versions(self, versions):
        if not isinstance(versions, dict):
            raise WebError(400, "缺少 versions（页面打开时拿到的各文件版本号）")
        now = self.versions()
        changed = [r for r in set(now) | set(versions) if now.get(r) != versions.get(r)]
        if changed:
            raise WebError(409, "配置在你打开页面之后被改过了（" + "、".join(sorted(changed))
                           + "）。请刷新页面，重新做这次修改")

    def apply(self, make_files, versions, reason: str) -> dict:
        """make_files：在锁里、核对版本号之后才调用，返回要写的配置文件（读盘也在锁里，避免先读后检查）。"""
        with self.lock:
            self.check_versions(versions)
            files = {r: c for r, c in make_files().items() if self.read(r) != c}  # 只写真的变了的
            res = self.plan(files)
            if not res["ok"]:
                raise WebError(400, "校验没通过，没有写任何文件", res["errors"])
            if not files and not res["_outputs"]:
                return {"ok": True, "written": [], "backup": None, "warnings": res["warnings"], "diffs": [],
                        "versions": self.versions()}
            batch = self.backup({r: self.read(r) for r in sorted(set(files) | {"active_group"})}, reason)
            written = []
            try:
                for rel, content in files.items():
                    p = self.cfgdir / rel
                    if content is None:
                        if p.exists():
                            p.unlink()
                            written.append(f"删除 config/{rel}")
                    else:
                        atomic_write(p, content)
                        written.append(f"config/{rel}")
                for p, (_old, new, mode) in res["_outputs"].items():
                    atomic_write(p, new, mode)
                    written.append(str(p))
            except OSError as e:
                raise WebError(500, f"写入失败：{e}。已写入：{'、'.join(written) or '无'}。"
                                    f"写之前的状态在备份批次 {batch}，可以在页面上恢复")
            self.prune()
            return {"ok": True, "written": written, "backup": batch, "warnings": res["warnings"],
                    "versions": self.versions()}

    # ------------------------------------------------ 可用模型
    def refresh_models(self) -> dict:
        """到每台机器上查 codex/agy 现在能用的模型，写进 machines/<机器>.json 的 models（只改这一个字段）。
        某台机器、某种 agent 没查到就保留上次的结果。各机器并行查。"""
        mdir = self.cfgdir / "machines"
        machines = {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in sorted(mdir.glob("*.json"))}

        def one(item):
            name, m = item
            try:
                script = models_script(m.get("proxy"))
                if m.get("connection") == "ssh":
                    rc, out, err = self.runner.ssh(m["ssh"], script)
                else:
                    rc, out, err = self.runner.local(script)
            except (OSError, KeyError, TypeError, ValueError) as e:  # 一台出错不影响其他机器
                return name, None, f"{type(e).__name__}: {e}"
            kv = wizard.parse_probe(out)
            if kv is None:
                return name, None, (err or out).strip()[-300:] or f"退出码 {rc}"
            got = {}
            for t, parser in (("codex", wizard.parse_codex_models), ("agy", wizard.parse_agy_models)):
                if f"{t}_models" in kv:
                    got[t] = parser(wizard.b64text(kv[f"{t}_models"])) or []
            return name, got, None

        with ThreadPoolExecutor(max_workers=max(1, len(machines))) as ex:
            results = list(ex.map(one, machines.items()))
        report = {}
        with self.lock:
            for name, got, err in results:
                if got is None:
                    report[name] = {"error": err}
                    continue
                p = mdir / f"{name}.json"
                try:
                    m = json.loads(p.read_text(encoding="utf-8"))  # 重新读：别覆盖查询期间别人对这个文件的修改
                except (OSError, ValueError) as e:
                    report[name] = {"error": f"读不出 machines/{name}.json：{e}"}
                    continue
                models = dict(m.get("models") or {})
                for t, lst in got.items():
                    if lst:
                        models[t] = lst
                report[name] = {t: len(lst) for t, lst in got.items()}
                missing = [t for t, lst in got.items() if not lst]
                if missing:
                    report[name]["note"] = f"{'、'.join(missing)} 没查到模型（可能没登录），保留上次的结果"
                if models != (m.get("models") or {}):
                    m["models"] = models
                    try:
                        atomic_write(p, json.dumps(m, ensure_ascii=False, indent=1) + "\n")
                    except OSError as e:
                        report[name] = {"error": f"写 machines/{name}.json 失败：{e}"}
        return {"ok": True, "machines": report, "time": time.strftime("%Y-%m-%d %H:%M:%S")}

    # ------------------------------------------------ 批次备份
    def backup(self, files: Dict[str, Optional[str]], reason: str) -> str:
        self.backups.mkdir(parents=True, exist_ok=True)
        while True:
            t = time.time()
            name = time.strftime("%Y%m%d-%H%M%S", time.localtime(t)) + f"-{int(t * 1e6) % 1000000:06d}"
            try:
                (self.backups / name).mkdir()
                break
            except FileExistsError:
                time.sleep(0.000001)
        atomic_write(self.backups / name / "manifest.json",
                     json.dumps({"time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)), "reason": reason,
                                 "files": files}, ensure_ascii=False, indent=1))
        return name

    def list_backups(self) -> List[dict]:
        if not self.backups.is_dir():
            return []
        out = []
        for p in sorted(self.backups.iterdir(), reverse=True):
            if BATCH_RE.match(p.name) and p.is_dir() and not p.is_symlink():
                try:
                    m = json.loads((p / "manifest.json").read_text(encoding="utf-8"))
                    out.append({"id": p.name, "time": m.get("time"), "reason": m.get("reason"),
                                "files": sorted(m.get("files") or {})})
                except (OSError, ValueError):
                    continue
        return out

    def prune(self):
        ids = [b["id"] for b in self.list_backups()]
        for old in ids[KEEP_BATCHES:]:
            shutil.rmtree(self.backups / old, ignore_errors=True)

    def batch_files(self, batch: str) -> Dict[str, Optional[str]]:
        if not isinstance(batch, str) or not BATCH_RE.match(batch):
            raise WebError(400, "备份批次名不对")
        p = self.backups / batch
        if p.is_symlink() or not p.is_dir():
            raise WebError(404, f"没有备份批次 {batch}")
        try:
            files = json.loads((p / "manifest.json").read_text(encoding="utf-8")).get("files") or {}
        except (OSError, ValueError) as e:
            raise WebError(400, f"备份批次 {batch} 读不出来：{e}")
        if not isinstance(files, dict):
            raise WebError(400, f"备份批次 {batch} 的格式不对")
        return {r: c for r, c in files.items() if r in self.rels() or (r.startswith("groups/") and r.endswith(".json")
                                                                         and NAME_RE.match(r[7:-5]))}

    def restore(self, batch: str, versions) -> dict:
        return self.apply(lambda: self.batch_files(batch), versions, f"恢复到 {batch} 之前")


def udiff(old: Optional[str], new: Optional[str], name: str) -> str:
    return "".join(difflib.unified_diff((old or "").splitlines(keepends=True), (new or "").splitlines(keepends=True),
                                        fromfile=name + ("（不存在）" if old is None else ""),
                                        tofile=name + ("（删除）" if new is None else "（新）")))


# ---------------------------------------------------------------- HTTP
TOKEN_RE = re.compile(r"\A[A-Za-z0-9_-]{20,200}\Z")


class TokenError(Exception):
    pass


class TokenFile:
    """固定口令：<cfgdir>/web.token，权限 0600，不进 git（config/ 整个被忽略）。
    每次校验都看文件有没有换过（inode、mtime、大小），所以 --new-token 换了口令，开着的服务马上用新的。"""

    def __init__(self, cfgdir: Path):
        self.path = Path(cfgdir) / "web.token"
        self._cache = (None, "")
        self._lock = threading.Lock()  # ThreadingHTTPServer：多个线程同时校验

    def get(self) -> str:
        with self._lock:
            return self._get()

    def _get(self) -> str:
        try:
            fd = os.open(self.path, os.O_RDONLY)
        except FileNotFoundError:
            return self._create(replace=False)
        with os.fdopen(fd, encoding="utf-8") as f:
            st = os.fstat(f.fileno())  # 和读到的内容是同一个文件
            if st.st_mode & 0o077:
                os.chmod(self.path, 0o600)  # 别的账号能读就收紧
            key = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
            if self._cache[0] != key:
                tok = f.read().strip()
                if not TOKEN_RE.match(tok):
                    raise TokenError(f"{self.path} 里的口令格式不对；运行 hub web --new-token 重新生成")
                self._cache = (key, tok)
        return self._cache[1]

    def create(self, replace: bool = False) -> str:
        with self._lock:
            return self._create(replace)

    def _create(self, replace: bool) -> str:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), prefix=".web.token.")  # 0600、不撞名
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(secrets.token_urlsafe(24) + "\n")
            if replace:
                os.replace(tmp, self.path)
            else:
                try:
                    os.link(tmp, self.path)  # 已经有了（别的进程刚建）就用它的，不覆盖
                except FileExistsError:
                    pass
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)
        return self._get()


def make_handler(store: Store, token):
    """token：字符串，或返回当前口令的函数（TokenFile.get）。"""
    current = token if callable(token) else (lambda: token)
    page = (ROOT / "web" / "index.html").read_text(encoding="utf-8") if (ROOT / "web" / "index.html").exists() else ""

    class H(BaseHTTPRequestHandler):
        server_version = "agent-hub-web"

        def log_message(self, fmt, *args):  # 不把 token 打进日志
            sys.stderr.write("[hub web] %s %s\n" % (self.command, self.path.split("?")[0]))

        def send(self, status: int, body, ctype="application/json; charset=utf-8"):
            data = body if isinstance(body, bytes) else (json.dumps(body, ensure_ascii=False).encode("utf-8")
                                                          if not isinstance(body, str) else body.encode("utf-8"))
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(data)

        def host_ok(self) -> bool:
            return bool(HOST_RE.fullmatch((self.headers.get("Host") or "").strip().lower()))

        def auth(self) -> bool:
            tok = current()
            return bool(tok) and hmac.compare_digest(self.headers.get("X-Hub-Token") or "", tok)

        def body(self) -> dict:
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                raise WebError(400, "Content-Length 不对")
            if n < 0:
                raise WebError(400, "Content-Length 不对")
            if n > MAX_BODY:
                raise WebError(413, "请求太大")
            try:
                d = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                raise WebError(400, "请求体不是合法的 JSON")
            if not isinstance(d, dict):
                raise WebError(400, "请求体必须是 JSON 对象")
            return d

        def handle_api(self, method: str):
            if not self.host_ok():
                return self.send(403, {"error": "只允许用 localhost / 127.0.0.1 访问"})
            path = self.path.split("?")[0]
            if path in ("/", "/index.html") and method == "GET":
                return self.send(200, page, "text/html; charset=utf-8")
            if not path.startswith("/api/"):
                return self.send(404, {"error": "没有这个地址"})
            try:
                ok = self.auth()
            except TokenError as e:
                sys.stderr.write(f"[hub web] {e}\n")
                return self.send(500, {"error": str(e)})
            if not ok:
                return self.send(401, {"error": "口令不对：在这台机器上运行 hub web --show-url 查看网址"})
            try:
                if method == "GET" and path == "/api/state":
                    return self.send(200, store.state())
                if method == "GET" and path == "/api/backups":
                    return self.send(200, {"backups": store.list_backups()})
                if method != "POST":
                    return self.send(405, {"error": "不支持"})
                b = self.body()
                if path == "/api/refresh_models":
                    return self.send(200, store.refresh_models())
                if path == "/api/preview":
                    res = store.plan(store.changes_to_files(b.get("changes") or {}))
                    return self.send(200, {k: v for k, v in res.items() if not k.startswith("_")})
                if path == "/api/save":
                    ch = b.get("changes") or {}
                    return self.send(200, store.apply(lambda: store.changes_to_files(ch), b.get("versions"), "保存"))
                if path == "/api/active_group":
                    name = b.get("name")
                    return self.send(200, store.apply(lambda: store.changes_to_files({"active_group": name}),
                                                      b.get("versions"), f"切换到 {name}"))
                if path == "/api/restore":
                    return self.send(200, store.restore(b.get("batch"), b.get("versions")))
                return self.send(404, {"error": "没有这个接口"})
            except WebError as e:
                return self.send(e.status, {"error": e.msg, "errors": e.errors})
            except teamcfg.ConfigError as e:
                return self.send(400, {"error": str(e)})

        def do_GET(self):
            self.handle_api("GET")

        def do_POST(self):
            self.handle_api("POST")

    return H


def main(argv=None):
    p = argparse.ArgumentParser(prog="hub web", description="网页配置界面（只监听 127.0.0.1）")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--root", help="和 install.py --root 一样：所有文件都读写到这个目录下（试用、测试用）")
    p.add_argument("--show-url", action="store_true", help="只打印网址（含口令），不启动")
    p.add_argument("--new-token", action="store_true", help="换一个新口令（旧网址立即失效，开着的服务也马上用新的），打印新网址后退出")
    a = p.parse_args(argv)
    store = Store(a.root)
    tf = TokenFile(store.cfgdir)
    url = lambda: f"http://127.0.0.1:{a.port}/#token={tf.get()}"
    try:
        if a.new_token:
            tf.create(replace=True)
            print(f"[hub web] 新口令已生效，新网址：{url()}")
            return
        if a.show_url:
            print(url())
            return
        tf.get()
    except TokenError as e:
        raise SystemExit(f"[hub web] {e}")
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", a.port), make_handler(store, tf.get))  # 查模型时页面别的操作不被卡住
    except OSError as e:
        if e.errno == errno.EADDRINUSE:
            raise SystemExit(f"[hub web] 端口 {a.port} 已经被占用（可能已经开着一个 hub web）。"
                             f"换个端口：hub web --port {a.port + 1}")
        raise
    print(f"[hub web] 打开 {url()}", flush=True)
    print(f"[hub web] 口令是固定的（存在 {tf.path}），可以把网址存成书签；换口令：hub web --new-token", flush=True)
    print(f"[hub web] 从别的电脑访问：ssh -L {a.port}:127.0.0.1:{a.port} <这台机器>，再打开上面的网址；Ctrl-C 停止", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
