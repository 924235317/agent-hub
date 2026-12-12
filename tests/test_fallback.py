"""hub 的额度备用端到端测试。

本机起假的 codex / agy 程序（放在临时 PATH 里），hub 真的启动、等待、解析它们的输出；
额度查询换成假的（不连任何机器）。覆盖派活前换人、中途接手、会话链等场景。
"""
import argparse
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
from test_hub import FIX, load_module  # noqa: E402

FAKE_CODEX = r'''#!/usr/bin/env python3
import json, os, sys
d = os.environ["FAKE_DIR"]
mode_file = os.path.join(d, "codex.mode")
modes = open(mode_file).read().split() if os.path.exists(mode_file) else []
n = len([f for f in os.listdir(d) if f.startswith("codex.call")]) + 1
mode = modes[n - 1] if len(modes) >= n else (modes[-1] if modes else "ok")
prompt = sys.stdin.read()
json.dump({"argv": sys.argv[1:], "prompt": prompt}, open(os.path.join(d, "codex.call%d" % n), "w"))
print(json.dumps({"type": "thread.started", "thread_id": "th%d" % n}))
print(json.dumps({"type": "item.completed", "item": {"type": "command_execution", "command": "pytest -q", "exit_code": 1}}))
print(json.dumps({"type": "item.completed", "item": {"type": "file_change", "changes": [{"path": "src/a.py"}]}}))
if mode == "quota":
    print(json.dumps({"type": "turn.failed", "error": {"message": "You’ve hit your usage limit. Try again at 3pm."}}))
    sys.exit(1)
if mode == "fail":
    print(json.dumps({"type": "turn.failed", "error": {"message": "stream disconnected"}}))
    sys.exit(1)
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps({"summary": "codex done %d" % n})}}))
print(json.dumps({"type": "turn.completed", "usage": {}}))
'''

FAKE_AGY = r'''#!/usr/bin/env python3
import json, os, sys
d = os.environ["FAKE_DIR"]
mode_file = os.path.join(d, "agy.mode")
modes = open(mode_file).read().split() if os.path.exists(mode_file) else []
n = len([f for f in os.listdir(d) if f.startswith("agy.call")]) + 1
mode = modes[n - 1] if len(modes) >= n else (modes[-1] if modes else "ok")
argv = sys.argv[1:]
prompt = argv[argv.index("-p") + 1] if "-p" in argv else ""
json.dump({"argv": argv, "prompt": prompt}, open(os.path.join(d, "agy.call%d" % n), "w"))
if mode == "quota":
    print(json.dumps({"conversation_id": "cv%d" % n, "status": "ERROR",
                      "error": {"message": "You have exhausted your quota on this model."}}))
    sys.stderr.write('AGY_ERROR: {"status":"RESOURCE_EXHAUSTED"}\n')
    sys.exit(3)
print(json.dumps({"conversation_id": "cv%d" % n, "status": "SUCCESS", "response": "agy done %d" % n}))
'''


def ns(**kw):
    base = dict(agent=None, name="t", cwd=None, repo=None, worktree=False, base=None, group="fb", rules=None,
                schema=None, no_env=False, no_schema=False, sandbox=None, mode=None, model=None, effort=None,
                codex_config=None, agy_settings=None, text="TASK CARD: do X", file=None, no_wait=False, stall_min=20,
                no_fallback=False, session=None, watch=False, read=None, diff=None)
    base.update(kw)
    return argparse.Namespace(**base)


def Q(remaining, reset=None, ok=True, allowed=None):
    if not ok:
        return {"ok": False, "reason": "timeout", "detail": "fake"}
    return {"ok": True, "allowed": allowed, "fetched_at": 0,
            "windows": [{"name": "周窗口", "remaining": remaining, "resets_at": reset}]}


class FallbackEnv(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hubfb-"))
        shutil.copytree(FIX, self.tmp / "config")
        self.work = self.tmp / "work"
        self.work.mkdir()
        group = {"lead": {"type": "claude-code", "name": "Claude", "workdir": str(self.tmp / "lead")},
                 "agents": {
                     "lc": {"machine": "local", "type": "codex", "role": "executor", "model": "m-c", "effort": None,
                            "max_running": 2, "cwd": str(self.work), "fallback": ["la"]},
                     "la": {"machine": "local", "type": "agy", "role": "reviewer", "model": None, "effort": None,
                            "max_running": 2, "cwd": str(self.tmp / "agyw"), "fallback": ["lc"]},
                     "lc2": {"machine": "local", "type": "codex", "role": "reviewer", "model": "m-c", "effort": None,
                             "max_running": 2, "cwd": str(self.work)}}}
        (self.tmp / "config" / "groups" / "fb.json").write_text(json.dumps(group), encoding="utf-8")
        self.fake = self.tmp / "fake"
        self.fake.mkdir()
        bindir = self.tmp / "bin"
        bindir.mkdir()
        for name, src in (("codex", FAKE_CODEX), ("agy", FAKE_AGY)):
            p = bindir / name
            p.write_text(src.replace("#!/usr/bin/env python3", "#!" + sys.executable, 1))
            p.chmod(0o755)
        self._env = dict(os.environ)
        os.environ["PATH"] = f"{bindir}:{os.environ['PATH']}"
        os.environ["FAKE_DIR"] = str(self.fake)
        h = self.hub = load_module(ROOT / "hub", f"hub_fb_{id(self)}")
        h.CFGDIR, h.HOSTS_FILE = self.tmp / "config", self.tmp / "hosts.json"
        h.STATE = self.tmp / ".hub"
        h.SESSIONS, h.LOCKS, h.LOCAL_TURNS = h.STATE / "sessions", h.STATE / "locks", h.STATE / "turns"
        h._hosts, h._configs = None, {}
        h.POLL = 0.05
        self.quotas = {"lc": Q(80), "la": Q(80), "lc2": Q(80)}
        self.queries = []

        def fake_query(c, x, fresh=False):
            self.queries.append((x["agent"], fresh))
            q = self.quotas[x["agent"]]
            return q() if callable(q) else q
        h.query_cand = fake_query
        self.err = io.StringIO()

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def modes(self, agent, *seq):
        (self.fake / f"{agent}.mode").write_text(" ".join(seq))

    def call(self, agent, n):
        return json.loads((self.fake / f"{agent}.call{n}").read_text())

    def run_cmd(self, fn, a):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(self.err):
            try:
                rc = fn(a)
            except SystemExit as e:
                rc = e.code
        return rc, out.getvalue()

    def sessions(self):
        return {s["id"]: s for s in self.hub.all_sessions()}

    def only(self, agent):
        ss = [s for s in self.sessions().values() if s["agent"] == agent]
        self.assertEqual(len(ss), 1, [s["id"] for s in ss])
        return ss[0]


class PreDispatchTest(FallbackEnv):
    def test_low_switches_to_backup_with_task_role(self):
        self.quotas["lc"] = Q(3, reset=2000000000)
        rc, _ = self.run_cmd(self.hub.cmd_start, ns(agent="lc"))
        self.assertEqual(rc, 0, self.err.getvalue())
        s = self.only("la")
        self.assertEqual((s["role"], s["agent_role"], s["mode"]), ("executor", "reviewer", "accept-edits"))
        self.assertEqual(s["fallback_from"]["agent"], "lc")
        self.assertNotIn("tried", s, "这一步做完了，试过的记录清空")
        self.assertEqual(s["cwd"], str(self.work), "沿用原 agent 的工作目录，不是备用自己的")
        argv = self.call("agy", 1)["argv"]
        self.assertIn("accept-edits", argv)
        self.assertIn("你的角色：执行者", self.call("agy", 1)["prompt"], "按任务角色渲染规则")
        self.assertIn("lc 剩余 3%", self.err.getvalue())
        self.assertFalse((self.fake / "codex.call1").exists(), "原 agent 不派")

    def test_ok_original_no_backup_query(self):
        self.run_cmd(self.hub.cmd_start, ns(agent="lc"))
        self.assertEqual(self.queries, [("lc", False)])
        self.only("lc")

    def test_query_failure_dispatches_original(self):
        self.quotas["lc"] = Q(0, ok=False)
        rc, _ = self.run_cmd(self.hub.cmd_start, ns(agent="lc"))
        self.assertEqual(rc, 0)
        self.only("lc")
        self.assertIn("超时", self.err.getvalue())

    def test_all_exhausted_refuses(self):
        self.quotas.update(lc=Q(0, reset=2000000000), la=Q(50, allowed=False))
        rc, _ = self.run_cmd(self.hub.cmd_start, ns(agent="lc"))
        self.assertIn("都用完了", str(rc))
        self.assertEqual(self.sessions(), {})

    def test_reviewer_task_on_codex_backup_is_read_only(self):
        self.quotas["la"] = Q(1)
        self.run_cmd(self.hub.cmd_start, ns(agent="la"))
        s = self.only("lc")
        self.assertEqual((s["role"], s["sandbox"]), ("reviewer", "read-only"))
        self.assertIn("--sandbox read-only", " ".join(self.call("codex", 1)["argv"]))

    def test_type_only_flag_dropped_for_backup(self):
        self.quotas["lc"] = Q(1)
        self.run_cmd(self.hub.cmd_start, ns(agent="lc", codex_config=["x=1"]))
        self.assertIsNone(self.only("la").get("codex_config"))
        self.assertIn("--codex-config", self.err.getvalue())

    def test_no_fallback_skips_query(self):
        self.quotas["lc"] = Q(1)
        self.modes("codex", "quota")
        rc, _ = self.run_cmd(self.hub.cmd_start, ns(agent="lc", no_fallback=True))
        self.assertEqual(self.queries, [])
        self.assertEqual(rc, 1)
        s = self.only("lc")
        self.assertEqual(s["status"], "failed", "关掉备用：撞上限也只是失败，不接手")


class TakeoverTest(FallbackEnv):
    def test_quota_event_midrun_backup_reruns_same_step(self):
        self.modes("codex", "quota")
        rc, out = self.run_cmd(self.hub.cmd_start, ns(agent="lc"))
        self.assertEqual(rc, 0, self.err.getvalue())
        a, b = self.only("lc"), self.only("la")
        self.assertEqual((a["status"], a["quota_next"]), ("quota", b["id"]))
        self.assertEqual(a["turns"][0]["status"], "quota")
        self.assertEqual(b["takeover_of"]["session"], a["id"])
        self.assertEqual((b["role"], b["mode"], b["cwd"]), ("executor", "accept-edits", str(self.work)))
        p = self.call("agy", 1)["prompt"]
        self.assertIn("[交接说明：hub 自动附加]", p)
        self.assertIn("usage limit", p)
        self.assertIn("`pytest -q`", p)
        self.assertIn("src/a.py", p)
        self.assertIn("git status", p)
        self.assertIn("TASK CARD: do X", p.split("[这一步的原请求]")[1])
        self.assertEqual(b["status"], "idle")
        first = json.loads(out[:out.index("\n}\n") + 3])
        self.assertEqual((first["status"], first["session"]), ("quota", a["id"]))
        self.assertIn("usage limit", first["quota_reason"])

    def test_plain_failure_with_quota_left_is_not_takeover(self):
        self.modes("codex", "fail")
        seq = iter([Q(50), Q(3)])  # 派活前 50%；失败后复查只是低于 5%，不算用尽
        self.quotas["lc"] = lambda: next(seq)
        rc, _ = self.run_cmd(self.hub.cmd_start, ns(agent="lc"))
        self.assertEqual(rc, 1)
        self.assertEqual(self.only("lc")["status"], "failed")
        self.assertFalse(any(s["agent"] == "la" for s in self.sessions().values()))
        self.assertIn(("lc", True), self.queries, "失败后绕过缓存复查")

    def test_failure_then_recheck_exhausted_takes_over(self):
        self.modes("codex", "fail")
        seq = iter([Q(50), Q(0, reset=2000000000)])
        self.quotas["lc"] = lambda: next(seq)
        self.run_cmd(self.hub.cmd_start, ns(agent="lc"))
        self.assertEqual(self.only("lc")["status"], "quota")
        self.assertIn("复查额度确认已经用尽", self.only("lc")["turns"][0]["quota_reason"])
        self.only("la")

    def test_recheck_failure_keeps_failed(self):
        self.modes("codex", "fail")
        seq = iter([Q(50), Q(0, ok=False)])
        self.quotas["lc"] = lambda: next(seq)
        rc, _ = self.run_cmd(self.hub.cmd_start, ns(agent="lc"))
        self.assertEqual((rc, self.only("lc")["status"]), (1, "failed"))
        self.assertIn("复查额度也失败", self.err.getvalue())

    def test_both_exhaust_stops_without_ping_pong(self):
        self.modes("codex", "quota")
        self.modes("agy", "quota")
        rc, out = self.run_cmd(self.hub.cmd_start, ns(agent="lc"))
        self.assertEqual(rc, 4)
        a, b = self.only("lc"), self.only("la")
        self.assertEqual(b["status"], "quota")
        self.assertIn("没有还没试过、又能接这个任务的备用", b["quota_stop"])
        self.assertFalse((self.fake / "codex.call2").exists(), "不切回已经试过的 lc")

    def test_done_turn_is_never_takeover(self):
        self.quotas["lc"] = Q(0)
        seq = iter([Q(50)])
        self.quotas["lc"] = lambda: next(seq)  # 第二次查询会 StopIteration：证明正常结束不复查
        rc, _ = self.run_cmd(self.hub.cmd_start, ns(agent="lc"))
        self.assertEqual((rc, self.only("lc")["status"]), (0, "idle"))

    def test_reviewer_takeover_has_no_file_list(self):
        self.modes("agy", "quota")
        self.run_cmd(self.hub.cmd_start, ns(agent="la", text="REVIEW THIS"))
        b = self.only("lc")
        self.assertEqual((b["role"], b["sandbox"]), ("reviewer", "read-only"))
        p = self.call("codex", 1)["prompt"]
        self.assertIn("重新审核", p)
        self.assertNotIn("改动过的文件", p)


class SendTest(FallbackEnv):
    def start_lc(self):
        rc, _ = self.run_cmd(self.hub.cmd_start, ns(agent="lc", text="ROUND ONE CARD"))
        self.assertEqual(rc, 0)
        return self.only("lc")

    def test_send_switches_before_dispatch_with_context(self):
        a = self.start_lc()
        self.quotas["lc"] = Q(2)
        rc, _ = self.run_cmd(self.hub.cmd_send, ns(session=a["id"], text="ROUND TWO"))
        self.assertEqual(rc, 0, self.err.getvalue())
        a2, b = self.sessions()[a["id"]], self.only("la")
        self.assertEqual(a2["replaced_by"], b["id"])
        self.assertEqual(a2["status"], "idle", "原会话上一轮的结果不变")
        self.assertNotIn("quota_next", a2)
        self.assertEqual(b["takeover_of"]["kind"], "replace")
        p = self.call("agy", 1)["prompt"]
        self.assertIn("ROUND ONE CARD", p)
        self.assertIn("codex done 1", p, "附上原会话的回复")
        self.assertIn("ROUND TWO", p.split("[这一轮的新请求]")[1])

    def test_send_to_original_follows_chain(self):
        a = self.start_lc()
        self.quotas["lc"] = Q(2)
        self.run_cmd(self.hub.cmd_send, ns(session=a["id"], text="ROUND TWO"))
        b = self.only("la")
        rc, _ = self.run_cmd(self.hub.cmd_send, ns(session=a["id"], text="ROUND THREE"))
        self.assertEqual(rc, 0, self.err.getvalue())
        self.assertIn(f"已由 {b['id']} 接替", self.err.getvalue())
        self.assertEqual(len(self.sessions()[b["id"]]["turns"]), 2)
        self.assertIn("--conversation", self.call("agy", 2)["argv"], "续的是 la 自己的会话")
        self.assertFalse((self.fake / "codex.call2").exists())

    def test_backup_session_send_not_refused_by_role_check(self):
        self.quotas["lc"] = Q(1)
        self.run_cmd(self.hub.cmd_start, ns(agent="lc"))
        b = self.only("la")
        self.quotas["lc"] = Q(80)
        rc, _ = self.run_cmd(self.hub.cmd_send, ns(session=b["id"], text="next"))
        self.assertEqual(rc, 0, self.err.getvalue())

    def test_multi_turn_quota_includes_round_one(self):
        a = self.start_lc()
        self.modes("codex", "ok", "quota")
        self.run_cmd(self.hub.cmd_send, ns(session=a["id"], text="ROUND TWO"))
        p = self.call("agy", 1)["prompt"]
        self.assertIn("[原会话第 1 轮的请求", p)
        self.assertIn("ROUND ONE CARD", p)
        self.assertIn("ROUND TWO", p.split("[这一步的原请求]")[1])

    def test_status_and_read_show_chain(self):
        self.modes("codex", "quota")
        self.run_cmd(self.hub.cmd_start, ns(agent="lc"))
        a, b = self.only("lc"), self.only("la")
        _, out = self.run_cmd(self.hub.cmd_status, argparse.Namespace(all=True))
        self.assertIn(f"quota → {b['id']}", out)
        self.assertIn(f"接替自 {a['id']}", out)
        self.assertIn("按执行者运行", out)
        _, out = self.run_cmd(self.hub.cmd_read, argparse.Namespace(session=a["id"], turn=None, raw=False))
        self.assertIn(b["id"], json.loads(out)["chain"])


class SelfReviewTest(FallbackEnv):
    def test_warns_when_reviewer_recently_wrote_code(self):
        self.quotas["lc"] = Q(1)
        self.run_cmd(self.hub.cmd_start, ns(agent="lc"))  # la 替执行者写了代码
        self.err = io.StringIO()
        self.run_cmd(self.hub.cmd_start, ns(agent="la", text="review it"))
        self.assertIn("自写自审", self.err.getvalue())

    def test_no_warning_normally(self):
        self.run_cmd(self.hub.cmd_start, ns(agent="la", text="review it"))
        self.assertNotIn("自写自审", self.err.getvalue())



class ReviewR1Test(FallbackEnv):
    """边界情况。"""

    def test_switch_back_after_original_recovers(self):
        self.quotas["lc"] = Q(1)
        self.run_cmd(self.hub.cmd_start, ns(agent="lc"))
        b = self.only("la")
        self.quotas.update(lc=Q(90), la=Q(2))  # 几小时后：lc 恢复，la 不够了
        rc, _ = self.run_cmd(self.hub.cmd_send, ns(session=b["id"], text="ROUND TWO"))
        self.assertEqual(rc, 0, self.err.getvalue())
        self.assertEqual(self.sessions()[b["id"]]["replaced_by"].split("-")[0], "lc", "能切回已经恢复的 lc")
        self.assertTrue((self.fake / "codex.call1").exists())

    def test_explicit_read_only_kept_across_types(self):
        self.quotas["lc"] = Q(1)
        self.run_cmd(self.hub.cmd_start, ns(agent="lc", sandbox="read-only"))
        s = self.only("la")
        self.assertEqual((s["role"], s["mode"]), ("executor", "plan"))
        self.assertIn("plan", self.call("agy", 1)["argv"])

    def test_takeover_keeps_read_only_and_same_type_keeps_perms(self):
        c = self.hub.get_config("fb")
        base, _ = self.hub.new_session(ns(agent="lc", sandbox="danger-full-access"))
        s = self.hub.backup_session(c, base, {"agent": "lc2", "model": "m-c"})
        self.assertEqual(s["sandbox"], "danger-full-access", "同类型：沿用原会话的权限")
        base_ro, _ = self.hub.new_session(ns(agent="lc", sandbox="read-only"))
        s = self.hub.backup_session(c, base_ro, {"agent": "la", "model": None})
        self.assertEqual(s["mode"], "plan", "原会话只读：换成 agy 也只读")

    def test_executor_taking_over_review_warns_self_review(self):
        self.run_cmd(self.hub.cmd_start, ns(agent="lc"))  # lc 正常写代码
        self.modes("agy", "quota")
        self.err = io.StringIO()
        self.run_cmd(self.hub.cmd_start, ns(agent="la", text="review it"))  # 审核中途撞上限 → lc 接手审核
        self.assertEqual(len([x for x in self.sessions().values() if x["agent"] == "lc"]), 2)
        self.assertIn("自写自审", self.err.getvalue())

    def test_agy_executor_handoff_does_not_claim_no_changes(self):
        self.quotas["lc"] = Q(1)
        self.run_cmd(self.hub.cmd_start, ns(agent="lc"))  # la 按执行者完成第 1 轮
        b = self.only("la")
        self.quotas.update(lc=Q(90), la=Q(80))
        self.modes("agy", "ok", "quota")
        rc, _ = self.run_cmd(self.hub.cmd_send, ns(session=b["id"], text="ROUND TWO"))
        self.assertEqual(rc, 0, self.err.getvalue())
        p = self.call("codex", 1)["prompt"]
        self.assertIn("不代表没有", p)
        self.assertNotIn("（没有）", p)


if __name__ == "__main__":
    unittest.main()
