"""额度查询、缓存和挑选备用。只用标准库，兼容 Python 3.9。

统一的查询结果（Quota）：
    成功：{"ok": True, "windows": [{"name": 窗口名, "remaining": 剩余百分比(0–100), "resets_at": 秒级时间戳或 None}],
           "allowed": True/False/None, "fetched_at": 秒}
    失败：{"ok": False, "reason": 见 REASONS, "detail": 原因}
           其中 ssh/geo/auth/missing/connect 表示 agent 不可用（DOWN_REASONS）；timeout/parse/other 只是没查到额度。

判据：
    exhausted：allowed 是 False、codex 返回了 rateLimitReachedType，或者任一窗口剩余 ≤ 0；
    low：任一窗口剩余 < 阈值；
    down：查询结果（或 10 分钟内的标记）说明 agent 不可用；
    unknown：没查到额度，但不能说明 agent 不可用；
    ok：其余。
"""
from __future__ import annotations

import calendar
import json
import os
import re
import shlex
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

MARK = "@@AGENT-HUB-QUOTA@@"
RC_MARK = "@@AGENT-HUB-QUOTA-RC="
CACHE_TTL = 300           # 查询结果缓存 5 分钟
EXHAUSTED_TTL = 30 * 60   # 判为用完、又不知道重置时间时，标记多久
DOWN_TTL = 10 * 60        # "不可用"标记保留多久：过期后下一次派活重新试原 agent
DOWN_REASONS = ("ssh", "geo", "auth", "missing", "connect")
QUERY_TIMEOUT = 90        # 一次查询（含 ssh、登录 shell）最多等多久

# ---------------------------------------------------------------- 在执行机器上运行的脚本
# codex 没有查额度的命令：启动 app-server，按 JSON-RPC 先 initialize，再 account/rateLimits/read（实测）。
CODEX_PROBE = r'''
import json, os, select, subprocess, sys, time
deadline = time.time() + 40
def out(o):
    print("@@AGENT-HUB-QUOTA@@" + json.dumps(o))
try:
    p = subprocess.Popen([sys.argv[1], "app-server", "--listen", "stdio://"], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
except OSError as e:
    out({"spawn_error": str(e)}); sys.exit(0)
def send(o):
    p.stdin.write(json.dumps(o) + "\n"); p.stdin.flush()
buf = [b""]
def recv(i):
    # 直接读文件描述符再自己分行：带缓冲的 readline 配 select，会把同时到达的第二行卡在缓冲区里
    fd = p.stdout.fileno()
    while True:
        while b"\n" in buf[0]:
            line, buf[0] = buf[0].split(b"\n", 1)
            try:
                m = json.loads(line.decode("utf-8", "replace"))
            except ValueError:
                continue
            if isinstance(m, dict) and m.get("id") == i:
                return m
        left = deadline - time.time()
        if left <= 0:
            return {"timeout": True}
        r, _, _ = select.select([fd], [], [], left)
        if not r:
            continue
        chunk = os.read(fd, 65536)
        if not chunk:
            return {"eof": True}
        buf[0] += chunk
try:
    try:
        send({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "agent_hub_quota", "version": "1"}}})
        m = recv(1)
        if "result" in m:
            send({"method": "initialized"})
            send({"id": 2, "method": "account/rateLimits/read"})
            m = recv(2)
    except OSError as e:  # app-server 启动后马上退出：写 stdin 会 BrokenPipe
        m = {"eof": True, "detail": str(e)}
    out(m)
finally:
    try:
        p.stdin.close()
        p.wait(5)
    except Exception:
        p.kill()
'''


def query_script(agent_type: str, bin_: str, init: List[str]) -> str:
    """在执行机器上运行的查询脚本。输出里用标记行包住结果，避开登录 shell 的横幅。"""
    lines = list(init)
    if agent_type == "codex":
        lines.append(f"python3 - {shlex.quote(bin_)} <<'AGENT_HUB_PY'\n{CODEX_PROBE.strip()}\nAGENT_HUB_PY")
        lines.append(f'echo "{RC_MARK}$?"')
    elif agent_type == "agy":
        lines.append(f'echo "{MARK}"; {shlex.quote(bin_)} usage --json 2>&1; echo "{RC_MARK}$?"')
    else:
        raise ValueError(f"不支持查询 {agent_type} 的额度")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- 解析
def _fail(reason: str, detail: str) -> dict:
    return {"ok": False, "reason": reason, "detail": " ".join(str(detail).split())[:300]}


# 报错文字来自实测（代理不通、未登录）和真实故障
GEO_TEXT = ("location is not supported", "unsupported_country_region_territory")
AUTH_TEXT = ("sign in", "authentication required", "not logged in", "please log in", "please login", "login required",
             "unauthorized", "authentication failed", "authentication timed out")
CONNECT_TEXT = ("could not resolve", "connection refused", "connection reset", "connection error", "failed to connect",
                "network is unreachable", "network error", "no route to host", "error sending request", "dns error",
                "proxyconnect", "workspace routing discovery failed")  # 最后一条：codex 连不上时 turn.failed 的原文


def _classify(text: str) -> str:
    """把报错文字归到 REASONS 里的一类。只能喂错误字段 / 错误输出，不能喂 agent 的回复正文。"""
    t = text.lower()
    if any(k in t for k in GEO_TEXT):
        return "geo"
    if any(k in t for k in AUTH_TEXT):
        return "auth"
    if any(k in t for k in CONNECT_TEXT):
        return "connect"
    if "timed out" in t or "timeout" in t:
        return "timeout"
    return "other"


def parse_codex(out: str, now: Optional[float] = None) -> dict:
    now = time.time() if now is None else now
    line = next((ln for ln in reversed(out.splitlines()) if ln.startswith(MARK)), None)
    if line is None:
        return _fail("parse", f"没有找到查询结果：{out.strip()[-200:]}")
    try:
        m = json.loads(line[len(MARK):])
    except ValueError:
        return _fail("parse", line[:200])
    if "spawn_error" in m:
        return _fail("missing", f"启动 codex 失败：{m['spawn_error']}")
    if m.get("timeout"):
        return _fail("timeout", "codex app-server 40 秒内没有回应")
    if m.get("eof"):
        return _fail(_classify(m.get("detail") or ""), "codex app-server 提前退出" + (f"：{m['detail']}" if m.get("detail") else ""))
    if m.get("error"):
        msg = (m["error"] or {}).get("message", "")
        return _fail(_classify(msg), f"codex：{msg}")
    try:
        rl = m["result"]["rateLimits"]
        allowed = m["result"].get("ordinaryUsageAllowed")
        windows = []
        for key in ("primary", "secondary"):
            w = rl.get(key)
            if not w:
                continue
            mins = w.get("windowDurationMins")
            windows.append({"name": _window_name(mins) or key,
                            "remaining": max(0.0, 100.0 - float(w["usedPercent"])),
                            "resets_at": int(w["resetsAt"]) if w.get("resetsAt") else None})
    except (KeyError, TypeError, ValueError) as e:
        return _fail("parse", f"codex 返回的格式变了：{e!r}")
    if not windows and allowed is None:
        return _fail("parse", "codex 没有返回任何额度窗口")
    r = {"ok": True, "windows": windows, "allowed": allowed if isinstance(allowed, bool) else None,
         "fetched_at": int(now)}
    if rl.get("rateLimitReachedType"):
        r["reached"] = f"rateLimitReachedType={rl['rateLimitReachedType']}"  # 后端说已经撞上某种上限：算用尽
    return r


def _window_name(mins) -> Optional[str]:
    if not isinstance(mins, (int, float)):
        return None
    if mins == 300:
        return "5 小时窗口"
    if mins == 10080:
        return "周窗口"
    return f"{int(mins)} 分钟窗口"


def agy_category(model: Optional[str]) -> str:
    """agy 的额度按模型类别分开算：gemini（Gemini Models）或 3p（Claude and GPT models）。
    没指定模型时，实测默认是 gemini-4-neon-high，按 gemini 算。"""
    return "gemini" if not model or model.lower().startswith("gemini") else "3p"


def parse_agy(out: str, model: Optional[str] = None, now: Optional[float] = None) -> dict:
    now = time.time() if now is None else now
    if MARK not in out:
        return _fail("parse", f"没有找到查询结果：{out.strip()[-200:]}")
    body = out.split(MARK, 1)[1]
    rc_m = re.search(re.escape(RC_MARK) + r"(\d+)", body)
    rc = int(rc_m.group(1)) if rc_m else None
    body = body[:rc_m.start()] if rc_m else body
    d = _find_json(body, "command")
    if rc not in (0, None) or d is None:
        if rc in (0, None):
            return _fail("parse", f"agy usage 的输出里没有 JSON：{body.strip()[:200]}")
        return _fail("missing" if rc in (126, 127) else _classify(body), f"agy usage 退出码 {rc}：{body.strip()[:200]}")
    try:
        groups = d["command"]["data"]["groups"]
        cat = agy_category(model)
        windows = []
        for g in groups:
            for b in g.get("buckets") or []:
                bid = str(b.get("id", ""))
                if not bid.startswith(cat + "-"):
                    continue
                windows.append({"name": f"{g.get('name', cat)} {b.get('name') or b.get('window') or bid}",
                                "remaining": max(0.0, float(b["remaining_fraction"]) * 100),
                                "resets_at": _rfc3339(b.get("reset_time"))})
    except (KeyError, TypeError, ValueError) as e:
        return _fail("parse", f"agy usage 的格式变了：{e!r}")
    if not windows:
        return _fail("parse", f"agy usage 里没有 {agy_category(model)} 类别的额度窗口")
    return {"ok": True, "windows": windows, "allowed": None, "fetched_at": int(now)}


def _find_json(text: str, key: str) -> Optional[dict]:
    """在混了日志的文本里找第一个含 key 的 JSON 对象（stderr 合并进来时可能有别的花括号）。"""
    dec = json.JSONDecoder()
    i = text.find("{")
    while i >= 0:
        try:
            obj, _ = dec.raw_decode(text, i)
            if isinstance(obj, dict) and key in obj:
                return obj
        except ValueError:
            pass
        i = text.find("{", i + 1)
    return None


def _rfc3339(s) -> Optional[int]:
    """'2026-12-13T00:11:03Z' → 时间戳。没用过的类别返回 1970-01-01，当作"不知道重置时间"。"""
    if not isinstance(s, str):
        return None
    m = re.match(r"(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)(?:\.\d+)?Z$", s)
    if not m:
        return None
    ts = calendar.timegm(tuple(int(x) for x in m.groups()) + (0, 0, 0))
    return ts if ts > 0 else None


MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun",
                                       "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
CLAUDE_LINE = re.compile(r"^\s*(Current [^:]+):\s*(\d+(?:\.\d+)?)%\s*used"
                         r"(?:\s*·\s*resets\s+(.+?)\s*\(([^)]+)\))?", re.M)


def parse_claude_usage(text: str, now: Optional[float] = None) -> dict:
    """解析 `claude -p "/usage"` 的 result 文本。每一行 "Current ...: N% used · resets Dec 8, 11:20am (UTC)"
    都是一个窗口，周额度可能有好几行，全部收进来（任一行低于阈值都算不够）。"""
    now = time.time() if now is None else now
    windows = []
    for name, used, when, tz in CLAUDE_LINE.findall(text or ""):
        windows.append({"name": name.strip(), "remaining": max(0.0, 100.0 - float(used)),
                        "resets_at": _claude_time(when, tz, now) if when else None})
    if not windows:
        return _fail("parse", f"/usage 的输出里没有额度行：{(text or '').strip()[:200]}")
    return {"ok": True, "windows": windows, "allowed": None, "fetched_at": int(now)}


def _claude_time(when: str, tz: str, now: float) -> Optional[int]:
    """'Dec 8, 11:20am' / 'Dec 12, 9am'，不带年份。只认 UTC；按"离现在最近的未来（允许 1 天误差）"补年份，处理跨年。"""
    if tz.strip().upper() != "UTC":
        return None
    m = re.match(r"([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2}),?\s+(\d{1,2})(?::(\d\d))?\s*([ap]m)", when.strip(), re.I)
    if not m:
        return None
    mon = MONTHS.get(m.group(1).lower())
    if not mon:
        return None
    hour = int(m.group(3)) % 12 + (12 if m.group(5).lower() == "pm" else 0)
    year = time.gmtime(now).tm_year
    for y in (year - 1, year, year + 1):
        try:
            ts = calendar.timegm((y, mon, int(m.group(2)), hour, int(m.group(4) or 0), 0, 0, 0, 0))
        except ValueError:
            continue
        if ts >= now - 86400:
            return ts
    return None


def parse_query(agent_type: str, out: str, model: Optional[str] = None, now: Optional[float] = None) -> dict:
    if agent_type == "codex":
        return parse_codex(out, now)
    if agent_type == "agy":
        return parse_agy(out, model, now)
    raise ValueError(agent_type)


def run_query(agent_type: str, bin_: str, init: List[str], model: Optional[str],
              run: Callable[[str, int], Tuple[int, str, str]], remote: bool = True) -> dict:
    """run(script, timeout) → (rc, stdout, stderr)：在执行机器上跑脚本（本机或 ssh）。连不上、超时都转成失败结果，不抛异常。"""
    try:
        rc, out, err = run(query_script(agent_type, bin_, init), QUERY_TIMEOUT)
    except subprocess.TimeoutExpired:
        return _fail("timeout", f"查询超过 {QUERY_TIMEOUT} 秒")
    except OSError as e:
        return _fail("ssh" if remote else "other", str(e))
    if remote and rc == 255 and MARK not in out:
        return _fail("ssh", f"ssh 连不上：{err.strip()[:200]}")
    r = parse_query(agent_type, out, model)
    if not r["ok"] and r["reason"] == "parse" and err.strip() and MARK not in out:
        r = _fail(_classify(err) if _classify(err) != "other" else "parse", f"{r['detail']}；stderr：{err.strip()[:200]}")
    return r


# ---------------------------------------------------------------- 判据
def status(qt: dict, threshold: float) -> str:
    """ok / low / exhausted / down（agent 不可用）/ unknown（没查到额度）。"""
    if not qt.get("ok"):
        return "down" if qt.get("reason") in DOWN_REASONS else "unknown"
    if qt.get("allowed") is False or qt.get("reached") or any(w["remaining"] <= 0 for w in qt["windows"]):
        return "exhausted"
    if any(w["remaining"] < threshold for w in qt["windows"]):
        return "low"
    return "ok"


def lowest(qt: dict) -> Optional[dict]:
    ws = qt.get("windows") or []
    return min(ws, key=lambda w: w["remaining"]) if ws else None


def fmt_time(ts: Optional[int]) -> str:
    return time.strftime("%m-%d %H:%M UTC", time.gmtime(ts)) if ts else "重置时间未知"


def fmt_pct(x: float) -> str:
    """10% 以下保留 1 位小数，避免 4.6% 显示成"5%"、0.4% 显示成"0%"。"""
    return f"{x:.0f}%" if x >= 10 or x == int(x) else f"{x:.1f}%"


def describe(qt: dict) -> str:
    """一句话：'剩余 3%（5 小时窗口，12-08 12:14 UTC 重置）'。用尽的情况带上原因和重置时间。"""
    if not qt.get("ok"):
        if qt.get("reason") in DOWN_REASONS:
            until = f"，{fmt_time(qt['down_until'])} 之后再试" if qt.get("down_until") else ""
            return f"不可用（{REASONS[qt['reason']]}：{qt.get('detail', '')}{until}）"
        return f"额度查询失败（{REASONS.get(qt.get('reason'), qt.get('reason'))}：{qt.get('detail', '')}）"
    w = lowest(qt)
    reset = f"，{fmt_time(w['resets_at'])} 重置" if w and w.get("resets_at") else ""
    if qt.get("exhausted_until"):
        return f"已撞上限（{qt.get('detail') or '原因未记录'}），{fmt_time(qt['exhausted_until'])} 前不再派给它"
    if qt.get("allowed") is False:
        return f"账户当前不允许使用计划内额度（ordinaryUsageAllowed=false{reset}）"
    if qt.get("reached"):
        return f"已经撞上限（{qt['reached']}{reset}）"
    if w is None:
        return "没有额度窗口信息"
    return f"剩余 {fmt_pct(w['remaining'])}（{w['name']}{reset or '，重置时间未知'}）"


REASONS = {"ssh": "机器连不上", "geo": "所在地区不支持", "auth": "未登录或认证失败", "missing": "程序启动不了",
           "connect": "连不上模型服务", "timeout": "超时", "parse": "格式解析失败", "other": "其他错误"}


def choose(candidates: List[Tuple[str, dict]], threshold: float) -> dict:
    """选派给谁。
    candidates：[(标签, Quota)]，第一个是原 agent，后面按 fallback 顺序。
    返回 {"pick": 标签或 None, "warnings": [...], "reason": 换人原因或 None, "error": 不派时的说明或 None}。
    1. 原 agent 够，或者只是没查到额度：派它（查不到就不派活，代价比撞上限还大）。
    2. 原 agent 额度不足或不可用：派第一个 ok 的备用。
    3. 没有 ok 的：派额度低但没用尽的里面剩余最多的；再没有，派第一个没查到状态的备用。
    4. 只剩不可用的：优先原 agent，仍然真的试一次（标记可能过时，不因为它拒绝派活）。
    5. 全部确定用尽：不派，报错并列出重置时间。"""
    warnings: List[str] = []
    name0, q0 = candidates[0]
    st = {n: status(qt, threshold) for n, qt in candidates}
    if st[name0] == "unknown":
        return {"pick": name0, "warnings": [f"{name0}：{describe(q0)}，照常派给它"], "reason": None, "error": None}
    if st[name0] == "ok":
        return {"pick": name0, "warnings": [], "reason": None, "error": None}
    reason = f"{name0} {describe(q0)}"

    def pick(n):
        return {"pick": n, "warnings": warnings, "reason": reason + (f" → 改用 {n}" if n != name0 else ""), "error": None}
    for n, qt in candidates[1:]:
        if st[n] == "ok":
            return pick(n)
        if st[n] in ("unknown", "down"):
            warnings.append(f"备用 {n}：{describe(qt)}")
    low = [(n, qt) for n, qt in candidates if st[n] == "low"]
    if low:
        n, qt = max(low, key=lambda x: lowest(x[1])["remaining"])
        warnings.append(f"没有额度够的 agent 可用，派给剩余最多的 {n}（{describe(qt)}）")
        return pick(n)
    unknown = [n for n, _ in candidates if st[n] == "unknown"]
    if unknown:
        warnings.append(f"没有确定可用的 agent，派给查不到状态的备用 {unknown[0]}")
        return pick(unknown[0])
    down = [n for n, _ in candidates if st[n] == "down"]
    if down:
        warnings.append(f"没有确定可用的 agent，仍然试一次 {down[0]}（{describe(dict(candidates)[down[0]])}）")
        return pick(down[0])
    lines = [f"- {n}：{describe(qt)}" for n, qt in candidates]
    return {"pick": None, "warnings": warnings, "reason": reason,
            "error": "原 agent 和所有备用的额度都用完了，不派活：\n" + "\n".join(lines)}


# ---------------------------------------------------------------- 缓存
class Cache:
    """本机缓存：<dir>/<key>.json。
    - 查询结果缓存 CACHE_TTL 秒；任一窗口过了重置时间就作废；查询失败不写。
    - mark_exhausted：撞上限后立刻标记，直到重置时间（不知道就 EXHAUSTED_TTL）。"""

    def __init__(self, directory: Path, ttl: int = CACHE_TTL):
        self.dir, self.ttl = Path(directory), ttl

    def _path(self, key: str) -> Path:
        return self.dir / (re.sub(r"[^A-Za-z0-9_.-]", "_", key) + ".json")

    def get(self, key: str, now: Optional[float] = None) -> Optional[dict]:
        now = time.time() if now is None else now
        try:
            d = json.loads(self._path(key).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if d.get("exhausted_until"):
            if now < d["exhausted_until"]:
                return d
            return None
        if now - d.get("fetched_at", 0) > self.ttl:
            return None
        if any(w.get("resets_at") and now >= w["resets_at"] for w in d.get("windows") or []):
            return None
        return d

    def put(self, key: str, qt: dict):
        if not qt.get("ok"):
            return
        self._write(key, qt)

    def mark_exhausted(self, key: str, until: Optional[int], detail: str, now: Optional[float] = None):
        now = time.time() if now is None else now
        until = until if until and until > now else int(now + EXHAUSTED_TTL)
        self._write(key, {"ok": True, "allowed": None, "fetched_at": int(now), "exhausted_until": until,
                          "windows": [{"name": "撞上限", "remaining": 0.0, "resets_at": until}], "detail": detail})

    def down(self, keys: List[str], now: Optional[float] = None) -> Optional[dict]:
        """这些标记里还没过期的第一个，没有就返回 None。"""
        now = time.time() if now is None else now
        for k in keys:
            try:
                d = json.loads(self._path(k).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if now < d.get("down_until", 0):
                return d
        return None

    def mark_down(self, key: str, reason: str, detail: str, now: Optional[float] = None):
        now = time.time() if now is None else now
        self._write(key, dict(_fail(reason, detail), fetched_at=int(now), down_until=int(now + DOWN_TTL)))

    def drop(self, key: str):
        try:
            self._path(key).unlink()
        except OSError:
            pass

    def _write(self, key: str, d: dict):
        self.dir.mkdir(parents=True, exist_ok=True)
        p = self._path(key)
        tmp = p.with_suffix(f".tmp{os.getpid()}.{threading.get_ident()}")
        tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, p)


def cache_key(machine: str, agent_type: str, model: Optional[str]) -> str:
    """同一台机器上同一种 agent 共用一个账户：codex 一份；agy 按模型类别分开。"""
    return f"{machine}__{agent_type}" + (f"__{agy_category(model)}" if agent_type == "agy" else "")


def down_key(machine: str, agent_type: str, reason: str) -> str:
    """ssh 连不上是整台机器的事；其余原因只影响这台机器上的这一种 agent。"""
    return f"down__{machine}" + ("" if reason == "ssh" else f"__{agent_type}")


def down_keys(machine: str, agent_type: str) -> List[str]:
    return [down_key(machine, agent_type, "ssh"), down_key(machine, agent_type, "other")]


def get_quota(cache: Cache, key: str, fetch: Callable[[], dict], fresh: bool = False,
              now: Optional[float] = None) -> dict:
    """先看缓存，没有（或 fresh=True）就查询并写缓存。
    "已耗尽"标记在 fresh 时也保留，直到重置时间：fresh 只用于失败后的实时复查，标记本身就是更确定的证据。
    想强制重新查询（比如刚续费），先 cache.drop(key)。"""
    hit = cache.get(key, now)
    if hit and (not fresh or hit.get("exhausted_until")):
        return dict(hit, cached=True)
    qt = fetch()
    cache.put(key, qt)
    return qt


# ---------------------------------------------------------------- 一轮结束后：输出里有没有"撞上限"事件
# 只看错误事件 / 错误字段，不看 agent 的回复正文（回复里可能正好引用了这些字句）。
CODEX_LIMIT = ("You’ve hit your usage limit", "You've hit your usage limit",
               "Quota exceeded. Check your plan and billing details.",
               "Your workspace is out of credits", "You hit your spend cap")
AGY_LIMIT = ("You have exhausted your quota", "Your AI credits balance is too low to continue")


def error_texts(agent_type: str, out: Optional[str], err: Optional[str] = None, final: bool = False) -> List[str]:
    """一轮输出里的错误文字，不含 agent 的回复正文和命令输出。
    codex：JSONL 里 turn.failed / error 事件的 message；
    agy：JSON 信封 status 不是 SUCCESS 时的 error 字段，以及 stderr 里 AGY_ERROR / error 开头的行。
    final：codex 有 turn.failed 时只看它（error 事件里有"Reconnecting..."之类中途重试的消息，不是最终原因）。"""
    texts: List[str] = []
    last: List[str] = []
    if agent_type == "codex":
        for line in (out or "").splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            if ev.get("type") == "turn.failed" and isinstance(ev.get("error"), dict):
                last.append(str(ev["error"].get("message", "")))
                texts.append(last[-1])
            elif ev.get("type") == "error":
                texts.append(str(ev.get("message", "")))
        if final and last:
            return last
    elif agent_type == "agy":
        try:
            d = json.loads(out or "")
        except ValueError:
            d = None
        if isinstance(d, dict) and d.get("status") not in (None, "SUCCESS"):
            texts.append(json.dumps(d.get("error"), ensure_ascii=False) if not isinstance(d.get("error"), str)
                         else d["error"])
        texts += [ln for ln in (err or "").splitlines() if ln.lstrip().lower().startswith(("agy_error", "error"))]
    return texts


def limit_event(agent_type: str, out: Optional[str], err: Optional[str] = None) -> Optional[str]:
    """撞上限：返回命中的报错原文（截断），没有就返回 None。"""
    pats = {"codex": CODEX_LIMIT, "agy": AGY_LIMIT}.get(agent_type, ())
    for t in error_texts(agent_type, out, err):
        if any(p in t for p in pats):
            return " ".join(t.split())[:300]
    return None


def down_event(agent_type: str, out: Optional[str], err: Optional[str], code: Optional[int]) -> Optional[Tuple[str, str]]:
    """一轮已经失败：是不是因为 agent 不可用。返回 (原因, 报错原文) 或 None。只在这一轮失败后调用。"""
    if code in (126, 127) and re.search(r"not found|no such file|permission denied", err or "", re.I):
        return "missing", " ".join((err or "").split())[:300]  # 工作目录不存在时也是 127，但那时没有 stderr 文件
    for t in error_texts(agent_type, out, err, final=True):
        why = _classify(t)
        if why in DOWN_REASONS:
            return why, " ".join(t.split())[:300]
    return None
