"""teamcfg：读取和校验 agent-hub 的配置，渲染角色规则。

配置布局：
  team.json                    通用：角色、agent 类型、讨论轮数、语言（进 git）
  config/machines/<机器>.json  机器配置（不进 git）
  config/groups/<组>.json      agent group：负责人、各 agent 的机器/角色/模型/effort/并发（不进 git）
  config/active_group          当前用哪套 group

只用标准库，兼容 Python 3.9。
"""
from __future__ import annotations

import copy
import json
import re
import shlex
from pathlib import Path
from typing import Any, Dict, List, Optional

ROLES = ("reviewer", "executor")
LEAD_NAMES = {"claude-code": "Claude", "codex": "Codex", "agy": "Agy"}
LEAD_TYPES = ("claude-code", "codex", "agy")
UNKNOWN = "未知"


class ConfigError(Exception):
    """配置有问题。message 里写明文件、字段和原因。"""


# ---------------------------------------------------------------- 渲染
PLACEHOLDER = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_.]*)\}")
"""只认显式的 ${a.b.c}；正文里的 $HOME、$1、$(cmd) 原样保留。"""


def flatten(value: Any, prefix: str = "", out: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """把嵌套 dict 展开成 {"a.b.c": 值}；列表用中文顿号连接；None 记为"未知"。"""
    out = {} if out is None else out
    if isinstance(value, dict):
        for k, v in value.items():
            flatten(v, f"{prefix}.{k}" if prefix else str(k), out)
    elif prefix:
        if value is None:
            out[prefix] = UNKNOWN
        elif isinstance(value, bool):
            out[prefix] = "是" if value else "否"
        elif isinstance(value, (list, tuple)):
            out[prefix] = "、".join(str(x) for x in value) if value else "无"
        else:
            out[prefix] = str(value)
    return out


def placeholders(text: str) -> List[str]:
    return sorted(set(PLACEHOLDER.findall(text)))


def render(text: str, ctx: Dict[str, Any], strict: bool = True, warnings: Optional[List[str]] = None) -> str:
    """strict=True：缺字段就抛 ConfigError（单测、安装时用）；
    strict=False：缺字段填"未知"，并把告警追加到 warnings（hub 派活时用，不因缺一个字段就派不出去）。"""
    flat = flatten(ctx)
    missing = [p for p in placeholders(text) if p not in flat]
    if missing:
        if strict:
            raise ConfigError(f"模板缺少字段：{', '.join(missing)}")
        if warnings is not None:
            warnings.append(f"模板缺少字段，已填\"{UNKNOWN}\"：{', '.join(missing)}")
    return PLACEHOLDER.sub(lambda m: flat.get(m.group(1), UNKNOWN), text)


# ---------------------------------------------------------------- 读取
def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"{path}：文件不存在")
    except ValueError as e:
        raise ConfigError(f"{path}：不是合法的 JSON（{e}）")


# team.local.json 能覆盖的字段（白名单）和合法值
LOCAL_ROLE_KEYS = {"codex": ("sandbox", "approval"), "agy": ("mode",)}
PERM_VALUES = {"sandbox": ("read-only", "workspace-write", "danger-full-access"),
               "approval": ("untrusted", "on-failure", "on-request", "never"),
               "mode": ("plan", "accept-edits", "auto")}
PROMPT_NAMES = ("executor", "reviewer", "lead")
PROMPT_MAX = 64 * 1024


def validate_team_local(d) -> List[str]:
    """<cfgdir>/team.local.json：只能覆盖 roles.<角色>.codex.{sandbox,approval} 和 roles.<角色>.agy.mode。"""
    if not isinstance(d, dict):
        return ["顶层必须是 JSON 对象"]
    errs = [f"不能覆盖 {k}（只能写 roles）" for k in d if k != "roles"]
    roles = d.get("roles", {})
    if not isinstance(roles, dict):
        return errs + ["roles 必须是对象"]
    for r, spec in roles.items():
        if r not in ROLES:
            errs.append(f"roles.{r}：角色只能是 {'/'.join(ROLES)}")
            continue
        if not isinstance(spec, dict):
            errs.append(f"roles.{r}：必须是对象")
            continue
        for t, perms in spec.items():
            if t not in LOCAL_ROLE_KEYS:
                errs.append(f"roles.{r}.{t}：只能覆盖 {'/'.join(LOCAL_ROLE_KEYS)} 的权限设置（rules、schema 不能在这里改）")
                continue
            if not isinstance(perms, dict):
                errs.append(f"roles.{r}.{t}：必须是对象")
                continue
            for k, v in perms.items():
                if k not in LOCAL_ROLE_KEYS[t]:
                    errs.append(f"roles.{r}.{t}.{k}：不能覆盖（{t} 只能改 {'、'.join(LOCAL_ROLE_KEYS[t])}）")
                elif v not in PERM_VALUES[k]:
                    errs.append(f"roles.{r}.{t}.{k}：必须是 {'/'.join(PERM_VALUES[k])} 之一，现在是 {v!r}")
    return errs


def merge_team_local(team: dict, local: dict) -> dict:
    """深合并到 roles.<角色>.<类型>.<字段>，其余原样（rules、schema 跟着 team.json 走）。"""
    out = copy.deepcopy(team)
    for r, spec in (local.get("roles") or {}).items():
        for t, perms in spec.items():
            out["roles"][r].setdefault(t, {}).update(perms)
    return out


def load_team(root: Path, cfgdir: Optional[Path] = None, local: bool = True) -> dict:
    """team.json，再合并 (cfgdir 或 root/config)/team.local.json（有的话）。local=False 只读 team.json。"""
    team = _read_json(root / "team.json")
    errs = validate_team(team)
    if errs:
        raise ConfigError("team.json 有问题：\n  " + "\n  ".join(errs))
    p = (Path(cfgdir) if cfgdir else root / "config") / "team.local.json"
    if local and p.exists():
        d = _read_json(p)
        errs = validate_team_local(d)
        if errs:
            raise ConfigError(f"{p} 有问题：\n  " + "\n  ".join(errs))
        team = merge_team_local(team, d)
    return team


def prompt_path(root: Path, cfgdir: Path, name: str, default: Optional[Path] = None) -> Path:
    """角色提示词：<cfgdir>/prompts/<name>.md 存在就用它（网页改的），否则用仓库里的模板。"""
    p = Path(cfgdir) / "prompts" / f"{name}.md"
    if p.exists():
        return p
    return default or (Path(root) / "templates" / ("lead.md" if name == "lead" else f"roles/{name}.md"))


def load_machines(cfgdir: Path) -> Dict[str, dict]:
    d = cfgdir / "machines"
    if not d.is_dir():
        raise ConfigError(f"{d}：目录不存在")
    return {p.stem: _read_json(p) for p in sorted(d.glob("*.json"))}


def active_group_name(cfgdir: Path) -> str:
    p = cfgdir / "active_group"
    if not p.exists():
        raise ConfigError(f"{p}：不存在。运行 install.py 选择一套 group，或用 hub start --group 指定")
    name = p.read_text(encoding="utf-8").strip()
    if not name:
        raise ConfigError(f"{p}：是空的")
    return name


def load_group(cfgdir: Path, name: str) -> dict:
    return _read_json(cfgdir / "groups" / f"{name}.json")


# ---------------------------------------------------------------- 校验
def _is_pos_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 1


def _is_nonempty_str(v) -> bool:
    return isinstance(v, str) and v.strip() != ""


def validate_team(team) -> List[str]:
    if not isinstance(team, dict):
        return ["顶层必须是 JSON 对象"]
    errs = []
    for key in ("language", "max_rounds", "agent_types", "roles", "lead_default", "lead_types"):
        if key not in team:
            errs.append(f"缺少字段 {key}")
    if "max_rounds" in team and not _is_pos_int(team["max_rounds"]):
        errs.append("max_rounds 必须是正整数")
    types = team.get("agent_types")
    if not isinstance(types, dict):
        errs.append("agent_types 必须是对象")
        types = {}
    for t, spec in types.items():
        if not isinstance(spec, dict) or "params" not in spec or "bin" not in spec:
            errs.append(f"agent_types.{t}：必须是对象，并且有 bin 和 params")
    roles = team.get("roles") if isinstance(team.get("roles"), dict) else {}
    for r in ROLES:
        spec = roles.get(r)
        if not isinstance(spec, dict):
            errs.append(f"roles.{r}：缺少，或者不是对象")
            continue
        if "rules" not in spec:
            errs.append(f"roles.{r}：缺少 rules")
        for t, keys in LOCAL_ROLE_KEYS.items():
            for k in keys:
                v = (spec.get(t) or {}).get(k) if isinstance(spec.get(t), dict) else None
                if v is not None and v not in PERM_VALUES[k]:
                    errs.append(f"roles.{r}.{t}.{k}：必须是 {'/'.join(PERM_VALUES[k])} 之一，现在是 {v!r}")
    lts = team.get("lead_types") if isinstance(team.get("lead_types"), dict) else {}
    for lt in LEAD_TYPES:
        spec = lts.get(lt)
        if not isinstance(spec, dict) or not spec.get("instructions_file") or not spec.get("adapter"):
            errs.append(f"lead_types.{lt}：必须是对象，并且有 instructions_file 和 adapter")
    return errs


MACHINE_REQUIRED = ("connection", "os", "home", "shell", "python")


def validate_machine(name: str, m) -> List[str]:
    where = f"machines/{name}.json"
    if not isinstance(m, dict):
        return [f"{where}：顶层必须是 JSON 对象"]
    errs = [f"{where}：缺少字段 {k}" for k in MACHINE_REQUIRED if k not in m]
    if m.get("connection") == "ssh" and "home" in m and not _is_nonempty_str(m["home"]):
        errs.append(f"{where}：ssh 机器的 home 必须是非空字符串")
    conn = m.get("connection")
    if conn not in ("local", "ssh"):
        errs.append(f"{where}：connection 必须是 local 或 ssh，现在是 {conn!r}")
    if conn == "ssh":
        for k in ("ssh", "hub_dir"):
            if not _is_nonempty_str(m.get(k)):
                errs.append(f"{where}：ssh 机器必须有非空的 {k}")
    for k in ("proxy", "mounts", "route", "models"):
        if m.get(k) is not None and not isinstance(m[k], dict):
            errs.append(f"{where}：{k} 必须是对象或 null")
    proxy = m.get("proxy")
    if isinstance(proxy, dict):
        if not (proxy.get("http") or proxy.get("all")):
            errs.append(f"{where}：proxy 至少要有 http 或 all")
        for k in ("http", "all", "no_proxy"):
            if proxy.get(k) is not None and not isinstance(proxy[k], str):
                errs.append(f"{where}：proxy.{k} 必须是字符串")
    if m.get("mounts") and conn != "ssh":
        errs.append(f"{where}：mounts 只能写在远程（ssh）机器上")
    if isinstance(m.get("mounts"), dict):
        for local, remote in m["mounts"].items():
            if not _is_nonempty_str(remote):
                errs.append(f"{where}：mounts.{local} 必须是非空字符串（远程路径）")
    for k in ("init", "notes"):
        if k in m and not (isinstance(m[k], list) and all(isinstance(x, str) for x in m[k])):
            errs.append(f"{where}：{k} 必须是字符串列表")
    if m.get("max_running_total") is not None and not _is_pos_int(m["max_running_total"]):
        errs.append(f"{where}：max_running_total 必须是正整数或 null")
    for k in ("has_timeout", "has_setsid"):
        if m.get(k) is not None and not isinstance(m[k], bool):
            errs.append(f"{where}：{k} 必须是 true/false/null")
    q = m.get("quota_threshold_percent")
    if q is not None and (isinstance(q, bool) or not isinstance(q, (int, float)) or not 0 <= q <= 100):
        errs.append(f"{where}：quota_threshold_percent 必须是 0–100 的数或 null")
    return errs


DEFAULT_QUOTA_THRESHOLD = 5


def quota_threshold(machine: dict) -> float:
    """剩余额度低于这个百分比就换备用。机器文件没写就用默认值 5。"""
    q = machine.get("quota_threshold_percent")
    return DEFAULT_QUOTA_THRESHOLD if q is None else q


def fallback_entries(agent: dict) -> List[dict]:
    """把 fallback 列表统一成 [{"agent": 名, "model": 模型或 None}]。
    "agy-gpu1" → {"agent": "agy-gpu1", "model": None}；{"agent": "agy-gpu1", "model": "m"} 原样。
    同一 agent 换模型（比如 agy 换一类模型）只能用对象写法，且必须写 model。"""
    out = []
    for e in agent.get("fallback") or []:
        if isinstance(e, str):
            out.append({"agent": e, "model": None})
        elif isinstance(e, dict):
            out.append({"agent": e.get("agent"), "model": e.get("model")})
    return out


def _validate_lead_fallback(where: str, lead: dict, team: dict) -> List[str]:
    """lead.fallback：额度不足时的备用负责人，{"type": 负责人类型, "name": 可选}。
    它和主负责人在同一个工作目录里各有一份说明文件，所以两者读的文件名必须不同（Claude 读 CLAUDE.md，codex/agy 读 AGENTS.md）。"""
    fb = lead.get("fallback")
    if fb is None:
        return []
    w = f"{where}：lead.fallback"
    if not isinstance(fb, dict):
        return [f"{w} 必须是对象或 null，比如 {{\"type\": \"codex\"}}"]
    errs = []
    extra = set(fb) - {"type", "name"}
    if extra:
        errs.append(f"{w}：未知字段 {', '.join(sorted(extra))}（只能有 type、name）")
    if "name" in fb and not _is_nonempty_str(fb["name"]):
        errs.append(f"{w}.name 必须是非空字符串")
    t = fb.get("type")
    lts = team.get("lead_types") or {}
    if t not in LEAD_TYPES:
        errs.append(f"{w}.type 必须是 {'/'.join(LEAD_TYPES)} 之一，现在是 {t!r}")
    elif t == lead.get("type"):
        errs.append(f"{w}.type 和主负责人是同一种（{t}）：同一种 agent 的额度是同一份，起不到备用的作用")
    elif (lts.get(t) or {}).get("instructions_file") == (lts.get(lead.get("type")) or {}).get("instructions_file"):
        errs.append(f"{w}.type：{t} 和主负责人 {lead.get('type')} 读的都是 "
                    f"{(lts.get(t) or {}).get('instructions_file')}，两份说明没法放在同一个工作目录里")
    return errs


def may_back_up(a: dict, target: dict) -> bool:
    """target 能不能写进 a 的 fallback：同一台机器都可以；跨机器只限审核员对审核员。
    （执行任务的代码在原来那台机器上，换机器没法接着做；能不能真的跨机器，运行时还要看任务，见 hub 的 portable。）"""
    return a.get("machine") == target.get("machine") or a.get("role") == target.get("role") == "reviewer"


def _validate_fallback(at: str, name: str, a: dict, agents: dict, types: dict) -> List[str]:
    fb = a.get("fallback")
    if fb is None:
        return []
    if not isinstance(fb, list):
        return [f"{at}：fallback 必须是列表或 null"]
    errs, seen = [], set()
    for i, e in enumerate(fb):
        w = f"{at}：fallback[{i}]"
        if isinstance(e, dict):
            extra = set(e) - {"agent", "model"}
            if extra:
                errs.append(f"{w}：未知字段 {', '.join(sorted(extra))}（只能有 agent、model）")
            if not _is_nonempty_str(e.get("model")):
                errs.append(f"{w}：对象写法必须有非空的 model（只换 agent 直接写名字）")
                continue
            if e["model"] == DEFAULT:
                errs.append(f"{w}：备用的 model 不能写 \"default\"（想用目标 agent 配置的模型就只写名字）")
                continue
        elif not isinstance(e, str):
            errs.append(f"{w}：必须是 agent 名，或 {{\"agent\": 名, \"model\": 模型}}")
            continue
        ent = {"agent": e, "model": None} if isinstance(e, str) else {"agent": e.get("agent"), "model": e["model"]}
        target = agents.get(ent["agent"]) if isinstance(ent["agent"], str) else None
        if not isinstance(target, dict):
            errs.append(f"{w}：备用 agent {ent['agent']!r} 不在这个 group 里")
            continue
        if ent["agent"] == name and ent["model"] in (None, a.get("model")):
            errs.append(f"{w}：不能把自己（同一个模型）当备用")
            continue
        if not may_back_up(a, target):
            errs.append(f"{w}：备用 agent {ent['agent']} 在 {target.get('machine')}，"
                        f"和 {name}（{a.get('machine')}）不在同一台机器上（只有审核员之间可以跨机器）")
        ttype = target.get("type")
        if ent["model"] is not None and "model" not in (((types.get(ttype) if isinstance(ttype, str) else None) or {})
                                                         .get("params", [])):
            errs.append(f"{w}：{ttype} 不支持参数 model")
        # 不写 model 等于用目标 agent 配置的 model：两种写法指向同一个模型时算重复
        key = (ent["agent"], ent["model"] if ent["model"] is not None else target.get("model"))
        if key in seen:
            errs.append(f"{w}：和前面的条目重复")
        seen.add(key)
    return errs


AGENT_REQUIRED = ("machine", "type", "role", "model", "effort", "max_running", "cwd")
DEFAULT = "default"  # agent 的 model/effort 写这个：用 group 的 defaults 里这种类型的值


def resolve_group(g: dict) -> dict:
    """把 agent 的 model/effort 里的 "default" 换成 group.defaults[类型] 的值，返回新的 group（不改原对象）。
    defaults 里没有对应值的保持 "default" 原样，由 validate_group 报错。"""
    if not isinstance(g, dict) or not isinstance(g.get("agents"), dict):
        return g
    defaults = g.get("defaults") if isinstance(g.get("defaults"), dict) else {}
    out = dict(g, agents={})
    for name, a in g["agents"].items():
        if isinstance(a, dict):
            a = dict(a)
            d = defaults.get(a.get("type")) if isinstance(defaults.get(a.get("type")), dict) else {}
            for p in ("model", "effort"):
                if a.get(p) == DEFAULT and p in d:
                    a[p] = d[p]
        out["agents"][name] = a
    return out


def _validate_defaults(where: str, g: dict, types: dict) -> List[str]:
    d = g.get("defaults")
    if d is None:
        return []
    if not isinstance(d, dict):
        return [f"{where}：defaults 必须是对象，比如 {{\"codex\": {{\"model\": \"...\", \"effort\": \"...\"}}}}"]
    errs = []
    for t, v in d.items():
        at = f"{where}：defaults.{t}"
        if t not in types:
            errs.append(f"{at}：类型 {t!r} 不在 team.json 的 agent_types 里")
            continue
        if not isinstance(v, dict):
            errs.append(f"{at}：必须是对象")
            continue
        for p, val in v.items():
            if p not in ("model", "effort"):
                errs.append(f"{at}：未知字段 {p}（只能有 model、effort）")
            elif val is not None and p not in types[t].get("params", []):
                errs.append(f"{at}：{t} 不支持参数 {p}，只能写 null")
            elif val == DEFAULT:
                errs.append(f"{at}.{p}：默认值里不能再写 \"default\"")
            elif val is not None and not _is_nonempty_str(val):
                errs.append(f"{at}.{p}：必须是非空字符串或 null")
    return errs


def validate_group(gname: str, g, team: dict, machines: Dict[str, dict]) -> List[str]:
    where = f"groups/{gname}.json"
    if not isinstance(g, dict):
        return [f"{where}：顶层必须是 JSON 对象"]
    errs = []
    lead = g.get("lead")
    if not isinstance(lead, dict):
        errs.append(f"{where}：lead 必须是对象")
        lead = {}
    if lead.get("type") not in LEAD_TYPES:
        errs.append(f"{where}：lead.type 必须是 {'/'.join(LEAD_TYPES)} 之一，现在是 {lead.get('type')!r}")
    for k in ("name", "workdir"):
        if not _is_nonempty_str(lead.get(k)):
            errs.append(f"{where}：lead.{k} 必须是非空字符串")
    errs += _validate_lead_fallback(where, lead, team)
    agents = g.get("agents")
    if not isinstance(agents, dict) or not agents:
        return errs + [f"{where}：agents 必须是非空的对象"]
    types = team.get("agent_types", {})
    errs += _validate_defaults(where, g, types)
    defaults = g.get("defaults") if isinstance(g.get("defaults"), dict) else {}
    resolved = resolve_group(g)["agents"]
    for name, a in agents.items():
        at = f"{where}：agents.{name}"
        if name.startswith("_"):
            errs.append(f"{at}：agent 名不能以下划线开头")
        if not isinstance(a, dict):
            errs.append(f"{at}：必须是对象")
            continue
        for k in AGENT_REQUIRED:
            if k not in a:  # model/effort 不允许缺省：想用 agent 自己的配置就显式写 null
                errs.append(f"{at}：缺少字段 {k}" + ("（想用 agent 自己的配置请显式写 null）" if k in ("model", "effort") else ""))
        if "machine" in a and a["machine"] not in machines:
            errs.append(f"{at}：machine {a.get('machine')!r} 在 config/machines/ 里找不到")
        if "type" in a and a["type"] not in types:
            errs.append(f"{at}：type {a.get('type')!r} 不在 team.json 的 agent_types 里")
        if "role" in a and a["role"] not in ROLES:
            errs.append(f"{at}：role 必须是 {'/'.join(ROLES)} 之一")
        supported = (types.get(a.get("type")) or {}).get("params", [])
        for p in ("model", "effort"):
            if p not in a or a[p] is None:
                continue
            if a[p] == DEFAULT:
                d = defaults.get(a.get("type"))
                if not isinstance(d, dict) or p not in d:
                    errs.append(f"{at}：{p} 写了 \"default\"，但 defaults.{a.get('type')} 里没有 {p}")
                continue
            if not _is_nonempty_str(a[p]):
                errs.append(f"{at}：{p} 必须是非空字符串或 null")
            elif p not in supported:
                errs.append(f"{at}：{a.get('type')} 不支持参数 {p}，只能写 null")
        if "max_running" in a and not _is_pos_int(a["max_running"]):
            errs.append(f"{at}：max_running 必须是正整数")
        if "cwd" in a and not _is_nonempty_str(a["cwd"]):
            errs.append(f"{at}：cwd 必须是非空字符串")
        if "login_shell" in a and not isinstance(a["login_shell"], bool):
            errs.append(f"{at}：login_shell 必须是 true 或 false")
        errs += _validate_fallback(at, name, resolved[name], resolved, types)  # 按实际模型查重复、自引用
    return errs


def group_warnings(gname: str, g: dict, machines: Dict[str, dict]) -> List[str]:
    """只告警、不拒绝的问题：探测数据可能过期，最终由 agent 的命令行自己校验。"""
    warns = []
    for name, a in (resolve_group(g).get("agents") or {}).items():
        if a.get("effort") is None or a.get("model") is None:
            continue
        allowed = model_efforts(machines.get(a.get("machine")) or {}, a.get("type"), a.get("model"))
        if allowed and a["effort"] not in allowed:
            warns.append(f"groups/{gname}.json：agents.{name}：探测记录里模型 {a['model']} 只支持 "
                         f"{'/'.join(allowed)}，配置的是 effort={a['effort']}（探测记录可能过期，仍会照常传给 agent）")
    return warns


def model_efforts(machine: dict, agent_type: str, model: str) -> Optional[List[str]]:
    """探测到的"模型 → 支持的 effort"。没探测过就返回 None（不校验）。"""
    for m in (machine.get("models") or {}).get(agent_type) or []:
        if m.get("id") == model:
            return m.get("efforts")
    return None


# ---------------------------------------------------------------- 组装
class Config:
    """一套 group 加上它用到的机器、team.json。hub 和 install 都用它。"""

    def __init__(self, root: Path, group: Optional[str] = None, cfgdir: Optional[Path] = None):
        self.root = Path(root)
        self.cfgdir = Path(cfgdir) if cfgdir else self.root / "config"
        self.team = load_team(self.root, self.cfgdir)
        self.machines = load_machines(self.cfgdir)
        self.group_name = group or active_group_name(self.cfgdir)
        self.raw_group = load_group(self.cfgdir, self.group_name)  # 原样（含 "default"），网页和团队表标注用
        self.group = self.raw_group
        errs = []
        for n, m in self.machines.items():
            errs += validate_machine(n, m)
        errs += validate_group(self.group_name, self.group, self.team, self.machines)
        if errs:
            raise ConfigError("配置有问题：\n  " + "\n  ".join(errs))
        self.group = resolve_group(self.raw_group)  # hub 等下游只见到实际值
        self.warnings = group_warnings(self.group_name, self.group, self.machines)

    @property
    def lead(self) -> dict:
        return self.group["lead"]

    def fallback_lead(self) -> Optional["Config"]:
        """备用负责人视角的 Config：lead 换成 lead.fallback（同一个工作目录），其余（团队、agent、机器）不变。
        render_lead 看到 primary_lead 就渲染"你是备用负责人"那一段。没配备用负责人返回 None。"""
        fb = self.lead.get("fallback")
        if not fb:
            return None
        c = copy.copy(self)
        c.group = dict(self.group, lead={"type": fb["type"], "name": fb.get("name") or LEAD_NAMES.get(fb["type"], fb["type"]),
                                         "workdir": self.lead["workdir"]})
        c.primary_lead = self.lead
        return c

    def agents(self) -> Dict[str, dict]:
        return dict(self.group["agents"])

    def agent(self, name: str) -> dict:
        try:
            return self.group["agents"][name]
        except KeyError:
            raise ConfigError(f"group {self.group_name} 里没有 agent {name!r}，可选：{', '.join(self.group['agents'])}")

    def host_cfg(self, name: str) -> dict:
        """拼出 hub 的 Local/Remote 需要的那份字典（字段和旧 hosts.json 一致）。"""
        a = self.agent(name)
        m = self.machines[a["machine"]]
        cfg = {"type": a["type"], "bin": self.team["agent_types"][a["type"]]["bin"],
               "default_cwd": expand_home(a["cwd"], m), "max_running": a["max_running"],
               "init": proxy_init(m.get("proxy")) + list(m.get("init") or []),
               "machine": a["machine"], "role": a["role"]}
        if m["connection"] == "ssh":
            cfg.update(ssh=m["ssh"], shell=m["shell"], setsid=bool(m.get("has_setsid")), hub_dir=m["hub_dir"])
        elif a.get("login_shell"):
            cfg.update(shell=m["shell"], login_shell=True)
        return cfg

    def role_defaults(self, name: str, role_name: Optional[str] = None) -> dict:
        """这个 agent 的角色默认值：规则、回复格式、权限、模型、effort。
        role_name：按这个角色（而不是 agent 自己配置的角色）给默认值，备用 agent 接手别的角色的任务时用。"""
        a = self.agent(name)
        role = self.team["roles"][role_name or a["role"]]
        perms = dict(role.get(a["type"]) or {})
        rname = role_name or a["role"]
        return {"rules_path": str(prompt_path(self.root, self.cfgdir, rname, self.root / role["rules"])),
                "schema_path": str(self.root / role["schema"]) if role.get("schema") else None,
                "model": a["model"], "effort": a["effort"], **perms}

    # ------------------------------------------------ 渲染上下文
    def team_ctx(self) -> dict:
        def names(role):
            items = [f"{n}（{a['machine']}）" for n, a in self.group["agents"].items() if a["role"] == role]
            return "、".join(items) or "无"
        return {"team": {"lead": {"name": self.lead["name"], "type": self.lead["type"]},
                         "reviewers": names("reviewer"), "executors": names("executor"),
                         "max_rounds": self.team["max_rounds"], "language": self.team["language"]}}

    def env_ctx(self, name: str, cwd: Optional[str] = None) -> dict:
        a = self.agent(name)
        m = self.machines[a["machine"]]
        missing = [c for c, k in (("timeout", "has_timeout"), ("setsid", "has_setsid")) if m.get(k) is False]
        proxy = m.get("proxy")
        proxy_note = f"访问外网走代理 {proxy_addr(proxy)}" if proxy else "直连，不走代理"
        notes = list(m.get("notes") or [])
        if notes:
            proxy_note += "；" + "；".join(notes)
        return {"agent": {"name": name, "cwd": cwd or a["cwd"]},
                "env": {"machine": a["machine"], "os": m.get("os"), "user": m.get("user"), "home": m.get("home"),
                        "shell": m.get("shell"), "python": m.get("python"),
                        "missing_cmds": "、".join(missing) if missing else "无",
                        "proxy_note": proxy_note, "mount_rule": self.mount_rule(a["machine"])}}

    def mount_rule(self, machine: str) -> str:
        """只有本机（connection=local）的 agent 需要知道哪些目录是远程挂载、不能在本机运行。"""
        if self.machines[machine]["connection"] != "local":
            return ""
        lines = [f"`{show_local(local)}`（{mname} 的挂载目录）" for mname, local in self.mounted_dirs()]
        if not lines:
            return ""
        return "- 以下目录是远程机器挂载到本机的：不要在本机运行里面的代码或测试，也不要递归扫描它们：" + "、".join(lines)

    def mounted_dirs(self) -> List[tuple]:
        """[(机器名, 本地挂载目录)]，按机器文件的顺序。"""
        return [(mname, local) for mname, m in self.machines.items() for local in (m.get("mounts") or {})]

    def compose_blocks(self, name: str, cwd: Optional[str] = None, strict: bool = False,
                       warnings: Optional[List[str]] = None, role: Optional[str] = None) -> Dict[str, str]:
        """返回 {"rules", "team", "env"} 三段渲染好的文本；宽松模式下缺字段的告警追加到 warnings。
        role：按这个角色渲染规则（备用 agent 接手时用任务的角色）。"""
        d = self.role_defaults(name, role)
        ctx = {**self.team_ctx(), **self.env_ctx(name, cwd)}
        tdir = self.root / "templates"
        return {"rules": render(Path(d["rules_path"]).read_text(encoding="utf-8"), ctx, strict, warnings),
                "team": render((tdir / "team.md").read_text(encoding="utf-8"), ctx, strict, warnings),
                "env": render((tdir / "env.md").read_text(encoding="utf-8"), ctx, strict, warnings).rstrip() + "\n"}


def expand_home(path: str, machine: dict) -> str:
    """把开头的 ~ 换成这台机器的家目录（远程路径会被 shell 引号包住，~ 不会被展开）。"""
    if path == "~" or path.startswith("~/"):
        home = str(Path.home()) if machine.get("connection") == "local" else machine.get("home")
        if not isinstance(home, str) or not home:
            raise ConfigError(f"机器的 home 没有写，没法展开路径 {path}")
        return home.rstrip("/") + path[1:]
    return path


def proxy_addr(proxy: dict) -> str:
    return proxy.get("http") or proxy.get("all") or UNKNOWN


def norm_local(p: str) -> str:
    """挂载目录、临时目录的写法统一成"相对家目录"（家目录外的保留绝对路径），去掉结尾的 /。"""
    p = str(p).strip()
    home = str(Path.home())
    if p.startswith("~/"):
        p = p[2:]
    elif p.startswith(home + "/"):
        p = p[len(home) + 1:]
    return p.rstrip("/") or p


def show_local(p: str) -> str:
    p = norm_local(p)
    return p if p.startswith("/") else "~/" + p


def proxy_init(proxy: Optional[dict]) -> List[str]:
    """把机器文件里的 proxy 展开成 export 行（等价于用户 shell 里的 proxy_on）。"""
    if not proxy:
        return []
    q = shlex.quote
    lines = []
    http = proxy.get("http")
    if http:
        lines.append(" ".join(f"{k}={q(http)}" for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY")))
    if proxy.get("all"):
        lines.append(" ".join(f"{k}={q(proxy['all'])}" for k in ("all_proxy", "ALL_PROXY")))
    if proxy.get("no_proxy"):
        lines.append(" ".join(f"{k}={q(proxy['no_proxy'])}" for k in ("no_proxy", "NO_PROXY")))
    return [f"export {x}" for x in lines]


def compose_prompt(blocks: Optional[Dict[str, str]], rules_override: Optional[str], text: str,
                   no_env: bool = False) -> str:
    """拼最终提示：[角色与规则] [团队] [你的运行环境] [本轮请求]。
    blocks 为 None（旧 hosts.json 模式）时，和旧版 hub 的 compose 完全一样。"""
    if blocks is None:
        rules = rules_override
        return f"[角色与规则：每一轮都适用]\n{rules}\n\n[本轮请求]\n{text}" if rules else text
    rules = rules_override if rules_override is not None else blocks["rules"]
    parts = [f"[角色与规则：每一轮都适用]\n{rules}"]
    if not no_env:
        parts.append(f"[团队]\n{blocks['team'].rstrip()}")
        parts.append(f"[你的运行环境]\n{blocks['env'].rstrip()}")
    parts.append(f"[本轮请求]\n{text}")
    return "\n\n".join(parts)



# ---------------------------------------------------------------- 负责人说明文件
SHELL_LABEL = {"bash": "bash -lc", "zsh": "zsh -lic"}


def agents_table(cfg: "Config") -> str:
    rows = ["| agent | 机器 | 类型 | 角色 | 模型 | effort | 并发上限 | 备用 |",
            "|---|---|---|---|---|---|---|---|"]
    for n, a in cfg.agents().items():
        fb = "、".join(f"`{e['agent']}`" + (f"（{e['model']}）" if e["model"] else "")
                      + ("（限审核任务）" if cfg.agents()[e["agent"]]["machine"] != a["machine"] else "")
                      for e in fallback_entries(a)) or "无"
        raw = (getattr(cfg, "raw_group", None) or cfg.group)["agents"].get(n) or a

        def show(p):
            v = a[p] or "用 agent 自己的配置"
            return v + "（默认）" if raw.get(p) == DEFAULT else v
        rows.append(f"| `{n}` | {a['machine']} | {a['type']} | {a['role']} | {show('model')} "
                    f"| {show('effort')} | {a['max_running']} | {fb} |")
    return "\n".join(rows)


def servers_table(cfg: "Config") -> str:
    remote = [(n, m) for n, m in cfg.machines.items() if m["connection"] == "ssh"]
    if not remote:
        return "所有 agent 都在本机，没有远程服务器。"
    rows = ["| 本地挂载目录 | 服务器 | 说明 |", "|---|---|---|"]
    tmp_lines = []
    for n, m in remote:
        mounts = "、".join(f"`{show_local(p)}`" for p in (m.get("mounts") or {})) or "（无挂载）"
        notes = [f"{m.get('os')}，用户 {m.get('user')}"]
        shell_cmd = (m.get("route") or {}).get("shell_cmd") or SHELL_LABEL.get(m.get("shell"), f"{m.get('shell')} -lc")
        notes.append(f"用 `{shell_cmd}` 执行")
        if m.get("proxy"):
            notes.append(f"访问外网需要代理 `{proxy_addr(m['proxy'])}`")
        missing = [c for c, k in (("timeout", "has_timeout"), ("setsid", "has_setsid")) if m.get(k) is False]
        if missing:
            notes.append("**没有 " + "、".join(f"`{c}`" for c in missing) + "**")
        notes += list(m.get("notes") or [])
        rows.append(f"| {mounts} | {n}（Python {m.get('python')}） | {'；'.join(notes)} |")
        tmp = (m.get("route") or {}).get("tmp")
        if tmp:
            tmp_lines.append(f"给 {n} 的放 `{show_local(tmp)}/`")
    out = "\n".join(rows)
    if cfg.mounted_dirs():
        out += "\n\n- 挂载目录里的代码**只能在对应的服务器上运行，而且由那台服务器的执行者运行**，我和审核员都不执行。"
    if tmp_lines:
        out += "\n- **临时代码**：" + "，".join(tmp_lines) + "。"
    return out


def tilde(path: str) -> str:
    """家目录下的路径显示成 ~/...，和用户平时的写法一致。"""
    home = str(Path.home())
    p = str(path)
    return "~" + p[len(home):] if p == home or p.startswith(home + "/") else p


def lead_ctx(cfg: "Config", hub_path: str, hook_path: str) -> dict:
    return {**cfg.team_ctx(),
            "site": {"hub_path": tilde(hub_path), "hook_path": tilde(hook_path), "group": cfg.group_name,
                     "group_file": tilde(str((Path(getattr(cfg, "display_cfgdir", None) or cfg.cfgdir.resolve())
                                              / "groups" / f"{cfg.group_name}.json"))),
                     "agents_table": agents_table(cfg), "servers_table": servers_table(cfg)}}


def render_lead(cfg: "Config", hub_path: str, hook_path: str, lead_template: Optional[str] = None) -> str:
    """负责人说明文件的标记段正文：通用负责人规则 + 这类负责人的适配器；
    有远程挂载目录时，再加上适配器的路由约定（<adapter>.routing.md）。
    lead_template：用这段文本代替负责人规则文件（网页预览、保存前在内存里渲染）。"""
    ctx = lead_ctx(cfg, hub_path, hook_path)
    lt = cfg.team["lead_types"][cfg.lead["type"]]
    if lead_template is None:
        lead_template = prompt_path(cfg.root, cfg.cfgdir, "lead").read_text(encoding="utf-8")
    parts = [render(lead_template, ctx, strict=True),
             render((cfg.root / lt["adapter"]).read_text(encoding="utf-8"), ctx, strict=True)]
    routing = cfg.root / lt["adapter"].replace(".md", ".routing.md")
    if cfg.mounted_dirs() and routing.exists():
        parts.append(render(routing.read_text(encoding="utf-8"), ctx, strict=True))
    primary = getattr(cfg, "primary_lead", None)
    if primary or cfg.lead.get("fallback"):
        lts = cfg.team["lead_types"]
        if primary:
            main, backup = primary, cfg.lead
        else:
            main = cfg.lead
            backup = {"type": cfg.lead["fallback"]["type"],
                      "name": cfg.lead["fallback"].get("name") or LEAD_NAMES.get(cfg.lead["fallback"]["type"])}
        hctx = dict(ctx, handoff={
            "primary": main["name"], "primary_file": lts[main["type"]]["instructions_file"],
            "backup": backup["name"], "backup_file": lts[backup["type"]]["instructions_file"],
            "quota_note": ("在 Claude Code 里调用 `hub start`、`send`、`status` 时，hub 会顺带查我的额度（`claude -p \"/usage\"`，结果缓存几分钟）。"
                           "剩余不到 5% 时，hub 的输出里会有一行 `[hub] 负责人额度不足：……该交接了`。")
            if main["type"] == "claude-code" else
            "hub 目前只会查 Claude Code 负责人的额度；我这种负责人要自己留意额度。"})
        name = "fallback.md" if primary else "handoff.md"
        parts.append(render((cfg.root / "templates" / "lead" / name).read_text(encoding="utf-8"), hctx, strict=True))
    return "\n\n".join(x.rstrip() for x in parts) + "\n"


# ---------------------------------------------------------------- 路由 hook 的路由表
def hook_route_config(cfg: "Config", hub_path: str) -> dict:
    """生成 vy_remote.json：每台有挂载目录的远程机器一项。没写 path_pattern 时用挂载目录和远程目录拼一个。"""
    servers = []
    for name, m in cfg.machines.items():
        mounts = m.get("mounts") or {}
        if m.get("connection") != "ssh" or not mounts:
            continue
        route = m.get("route") or {}
        maps = [[norm_local(local), remote.rstrip("/") or remote] for local, remote in mounts.items()]
        if not route.get("tmp"):
            raise ConfigError(f"machines/{name}.json：有 mounts 的机器必须写 route.tmp（临时代码目录）")
        pat = route.get("path_pattern") or "|".join(
            re.escape(p) + r"\b" for local, remote in maps for p in (local, remote))
        servers.append({"host": m["ssh"],
                        "shell": route.get("shell_cmd") or SHELL_LABEL.get(m["shell"], m["shell"] + " -lc"),
                        "mappings": maps, "tmp": norm_local(route["tmp"]),
                        "path_pattern": pat, "import_pattern": route.get("import_pattern") or None})
    return {"version": 1, "hub_path": hub_path, "servers": servers}
