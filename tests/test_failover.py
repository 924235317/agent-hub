"""agent 不可用时自动换备用的端到端测试：假 codex / agy / ssh，不连任何机器。"""
import argparse
import io
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from test_fallback import FAKE_AGY, FAKE_CODEX, FallbackEnv, Q, ns  # noqa: E402

GEO = "FAILED_PRECONDITION (code 400): User location is not supported for the API use."
# agy 遇到地区限制时的真实输出形状：stdout 的 JSON 没有 error 字段，报错只在 stderr
GEO_AGY = f'''
if mode == "geo":
    print(json.dumps({{"conversation_id": "cv%d" % n, "status": "ERROR", "response": ""}}))
    sys.stderr.write("error: {GEO}\\nAGY_ERROR: " + json.dumps({{"short_error": "{GEO}", "error_code": 400}}) + "\\n")
    sys.exit(3)
if mode == "slow":
    import time
    time.sleep(float(open(os.path.join(d, "slow")).read()))
if mode == "quoted":
    print(json.dumps({{"conversation_id": "c", "status": "SUCCESS", "response": "log says: {GEO}"}}))
    sys.exit(0)
'''
FAKE_SSH = r'''#!/bin/sh
# 假 ssh：在本机运行 stdin 里的脚本。ssh.mode：down=建连失败；drop=执行到启动命令时断开；hang 不模拟
m=$(cat "$FAKE_DIR/ssh.mode" 2>/dev/null)
if [ "$m" = down ]; then echo "ssh: connect to host 10.0.0.1 port 22: Connection refused" >&2; exit 255; fi
s=$(cat)
if [ "$m" = drop ]; then case "$s" in *nohup*) echo "$s" | sh >/dev/null; exit 255;; esac; fi
echo "$s" | sh -s
'''


class FailoverEnv(FallbackEnv):
    def setUp(self):
        super().setUp()
        b = self.tmp / "bin"
        py = "#!" + sys.executable
        agy = FAKE_AGY.replace('if mode == "quota":', GEO_AGY + 'if mode == "quota":', 1)
        (b / "agy").write_text(agy.replace("#!/usr/bin/env python3", py, 1))
        (b / "ssh").write_text(FAKE_SSH)
        (b / "ssh").chmod(0o755)
        cfg = self.tmp / "config"
        m = json.loads((cfg / "machines" / "gpu1.json").read_text())
        m.update(hub_dir=str(self.tmp / "rhub"), home=str(self.tmp), proxy=None, mounts={}, route={},
                 init=[f"export PATH={b}:$PATH"])
        (cfg / "machines" / "gpu1.json").write_text(json.dumps(m))
        g = json.loads((cfg / "groups" / "fb.json").read_text())
        mk = lambda t, role, fb: {"machine": "gpu1", "type": t, "role": role, "model": "model-a" if t == "codex" else None,
                                  "effort": None, "max_running": 2, "cwd": str(self.tmp / f"r-{t}"), "fallback": fb}
        g["agents"].update(gx=mk("codex", "executor", ["ga"]), ga=mk("agy", "reviewer", ["gx", "la"]))
        g["agents"]["la"]["fallback"] = ["ga"]
        (cfg / "groups" / "fb.json").write_text(json.dumps(g))
        (self.tmp / "r-codex").mkdir()
        self.quotas.update(gx=Q(80), ga=Q(80))
        real = self.hub.query_cand
        self.hub.DOWN_WAIT = 0.2

        def with_marks(c, x, fresh=False):  # 额度是假的，标记是真的
            h = c.host_cfg(x["agent"])
            return (not fresh and self.hub.quota_cache().down(self.hub.quota.down_keys(h["machine"], h["type"]))) or real(c, x, fresh)
        self.hub.query_cand = with_marks
        self.watchers = []

        def fake_spawn(s):  # 不起真的后台进程：记下来，需要时在线程里跑
            self.watchers.append(s["id"])
            s["waiter_pid"] = None
            self.hub.save(s)
        self.hub.spawn_watcher = fake_spawn

    def ssh(self, mode):
        (self.fake / "ssh.mode").write_text(mode)

    def start(self, agent, **kw):
        return self.run_cmd(self.hub.cmd_start, ns(agent=agent, **kw))

    def marks(self):
        return sorted(p.name for p in (self.hub.STATE / "quota").glob("down__*"))


class DownDuringTurnTest(FailoverEnv):
    def test_real_geo_error_moves_review_to_other_machine(self):
        self.modes("agy", "geo", "ok")
        rc, out = self.start("la", text="REVIEW THIS")
        self.assertEqual(rc, 0, self.err.getvalue())
        a, b = self.only("la"), self.only("ga")
        self.assertEqual((a["status"], a["quota_next"], b["status"]), ("down", b["id"], "idle"))
        self.assertIn("所在地区不支持", a["turns"][0]["down_reason"])
        self.assertEqual(b["cwd"], str(self.tmp / "r-agy"), "换了机器：用备用自己的目录")
        p = self.call("agy", 2)["prompt"]
        self.assertIn("另一台机器", p)
        self.assertIn("REVIEW THIS", p.split("[这一步的原请求]")[1])
        self.assertEqual(self.marks(), ["down__local__agy.json"])
        _, out = self.run_cmd(self.hub.cmd_status, argparse.Namespace(all=True))
        self.assertIn(f"down → {b['id']}", out)

    def test_marked_agent_skipped_then_retried_after_expiry(self):
        self.modes("agy", "geo", "ok")
        self.start("la")
        self.start("la", name="second")
        self.assertEqual(len([s for s in self.sessions().values() if s["agent"] == "la"]), 1, "标记期内直接派备用")
        f = self.hub.STATE / "quota" / "down__local__agy.json"
        d = json.loads(f.read_text())
        d["down_until"] = time.time() - 1
        f.write_text(json.dumps(d))
        self.start("la", name="third")
        third = [s for s in self.sessions().values() if s["name"] == "third"]
        self.assertEqual([s["agent"] for s in third], ["la"], "过期后自动换回原 agent")

    def test_success_clears_mark(self):
        self.hub.quota_cache().mark_down("down__local__agy", "geo", "x")
        self.hub.quota_cache().mark_down("down__gpu1", "ssh", "x")
        rc, _ = self.start("la")  # 两边都标着不可用：仍然试一次原 agent
        self.assertEqual((rc, self.only("la")["status"]), (0, "idle"))
        self.assertEqual(self.marks(), ["down__gpu1.json"])

    def test_error_text_in_reply_is_not_down(self):
        self.modes("agy", "quoted")
        rc, _ = self.start("la")
        self.assertEqual((rc, self.marks()), (0, []))

    def test_missing_binary_takes_over_but_bad_cwd_does_not(self):
        (self.tmp / "bin" / "codex").unlink()
        os.environ["PATH"] = f"{self.tmp / 'bin'}:/usr/bin:/bin"
        rc, _ = self.start("lc")
        self.assertEqual(rc, 0, self.err.getvalue())
        self.assertIn("程序启动不了", self.only("lc")["turns"][0]["down_reason"])
        self.assertEqual(self.only("la")["role"], "executor")
        self.hub.quota_cache().drop("down__local__codex")
        rc, _ = self.start("lc", name="badcwd", cwd=str(self.tmp / "nope"))
        s = [x for x in self.sessions().values() if x["name"] == "badcwd"]
        self.assertEqual((rc, len(s), s[0]["status"]), (1, 1, "failed"))

    def test_recheck_says_down_takes_over(self):
        self.modes("codex", "fail")
        seq = iter([Q(50), {"ok": False, "reason": "auth", "detail": "not logged in"}])
        self.quotas["lc"] = lambda: next(seq)
        self.start("lc")
        self.assertEqual(self.only("lc")["status"], "down")

    def test_no_backup_left_keeps_status_and_can_resend(self):
        rc, _ = self.start("la")
        sid = self.only("la")["id"]
        self.modes("agy", "geo")
        (self.fake / "agy.mode").write_text("geo geo geo ok")
        self.modes("codex", "fail")
        self.quotas["gx"] = lambda: Q(50)
        rc, _ = self.run_cmd(self.hub.cmd_send, ns(session=sid, text="R2", no_fallback=True))
        self.assertEqual((rc, self.sessions()[sid]["status"]), (1, "failed"), "--no-fallback：普通失败")
        self.assertNotIn("quota_next", self.sessions()[sid])

    def test_executor_never_crosses_machines(self):
        self.modes("codex", "quota")
        self.modes("agy", "geo")
        rc, _ = self.start("gx")
        self.assertEqual(rc, 4)
        self.assertEqual(sorted(s["agent"] for s in self.sessions().values()), ["ga", "gx"])

    def test_review_with_cwd_or_write_access_is_not_portable(self):
        for kw in ({"cwd": str(self.work)}, {"mode": "accept-edits"}, {"agy_settings": "{}"}):
            s, _ = self.hub.new_session(ns(agent="la", **kw))
            self.assertFalse(s["portable"], kw)
        self.modes("agy", "geo")
        rc, _ = self.start("la", cwd=str(self.work))
        self.assertEqual((rc, self.only("la")["status"]), (4, "failed"))


class SshTest(FailoverEnv):
    def test_second_backup_of_original_is_tried(self):
        self.modes("agy", "geo", "ok")
        self.modes("codex", "quota")
        rc, _ = self.start("ga", text="REVIEW")  # ga 地区限制 → gx 额度用完 → ga 的第二个备用 la
        self.assertEqual(rc, 0, self.err.getvalue())
        self.assertEqual([self.only(a)["status"] for a in ("ga", "gx", "la")], ["down", "quota", "idle"])

    def test_remote_happy_path(self):
        rc, _ = self.start("gx")
        self.assertEqual((rc, self.only("gx")["status"]), (0, "idle"), self.err.getvalue())

    def test_ssh_down_review_moves_executor_stops(self):
        self.ssh("down")
        rc, _ = self.start("ga", text="REVIEW")
        self.assertEqual(rc, 0, self.err.getvalue())
        self.assertEqual(self.only("ga")["turns"][0]["status"], "not_started")
        self.assertIn("还没有开始执行", self.call("agy", 1)["prompt"])
        self.only("la")
        self.assertFalse([s for s in self.sessions().values() if s["agent"] == "gx"], "同机器的备用也连不上，不去试")
        rc, out = self.start("gx")
        self.assertEqual(rc, 4)
        self.assertIn("没有备用能接手", out)
        self.assertEqual(self.only("gx")["turns"][0]["status"], "not_started")

    def test_predispatch_cross_machine_adds_note_and_own_cwd(self):
        self.hub.quota_cache().mark_down("down__gpu1", "ssh", "x")
        self.start("ga", text="REVIEW")
        s = self.only("la")
        self.assertEqual(s["cwd"], str(self.tmp / "agyw"))
        self.assertIn("另一台机器", self.call("agy", 1)["prompt"])

    def test_launch_unknown_executor_uncertain_reviewer_moves(self):
        self.ssh("drop")
        rc, _ = self.start("gx")
        self.assertIn("不确定", str(rc))
        self.assertEqual(self.only("gx")["status"], "uncertain")
        self.assertEqual(len(self.sessions()), 1, "可能已经启动：不换备用")
        rc, _ = self.start("ga", text="REVIEW")
        self.assertEqual(rc, 0, self.err.getvalue())
        self.assertEqual(self.only("ga")["status"], "down")

    def lose_connection(self, agent, **kw):
        """任务跑起来以后断线。"""
        (self.fake / "slow").write_text("1.5")
        real = self.hub.Remote.probe
        n = []

        def probe(host, turn):
            n.append(1)
            if len(n) == 2:
                self.ssh("down")
            return real(host, turn)
        with mock.patch.object(self.hub.Remote, "probe", probe):
            return self.start(agent, **kw)

    def test_review_lost_midrun_moves_after_wait(self):
        self.modes("agy", "slow", "ok")
        rc, _ = self.lose_connection("ga", text="REVIEW")
        self.assertEqual(rc, 0, self.err.getvalue())
        self.assertEqual((self.only("ga")["status"], self.only("la")["status"]), ("down", "idle"))

    def test_executor_lost_midrun_waits_and_finishes(self):
        codex = self.tmp / "bin" / "codex"
        codex.write_text(codex.read_text().replace('if mode == "quota":', 'import time; time.sleep(1.2)\nif mode == "quota":', 1))
        threading.Timer(2.0, lambda: self.ssh("")).start()
        rc, _ = self.lose_connection("gx")
        self.assertEqual((rc, self.only("gx")["status"]), (0, "idle"), self.err.getvalue())
        self.assertEqual(len(self.sessions()), 1)
        self.assertIn("不换备用", self.err.getvalue())
        self.assertEqual(self.marks(), [], "重新连上：清掉机器标记")


class ProbeRaceTest(FailoverEnv):
    def test_finish_between_two_checks_is_not_uncertain(self):
        seq = [{"exit": None, "size": 5, "alive": False}, {"exit": "0", "size": 5, "alive": False}]
        host = mock.Mock(probe=mock.Mock(side_effect=seq))
        self.assertEqual(self.hub.probe_turn(host, {})["exit"], "0")
        host = mock.Mock(probe=mock.Mock(return_value={"exit": "", "size": 5, "alive": True}))
        self.assertIsNone(self.hub.probe_turn(host, {})["exit"])


class WatcherTest(FailoverEnv):
    def test_no_wait_leaves_watcher_that_takes_over(self):
        self.modes("codex", "quota")
        rc, _ = self.start("lc", no_wait=True)
        sid = self.only("lc")["id"]
        self.assertEqual((rc, self.watchers), (0, [sid]))
        rc, _ = self.run_cmd(self.hub.cmd_wait, ns(session=sid, stall_min=0, watch=True))
        self.assertEqual(self.sessions()[sid]["status"], "quota")
        self.assertEqual(self.only("la")["status"], "idle")

    def test_no_fallback_leaves_no_watcher(self):
        self.start("lc", no_wait=True, no_fallback=True)
        self.assertEqual(self.watchers, [])

    def test_second_waiter_follows_chain_without_double_takeover(self):
        self.modes("codex", "quota")
        self.start("lc", no_wait=True)
        sid = self.only("lc")["id"]
        res = []
        import contextlib
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(self.err):
            ts = [threading.Thread(target=lambda w=w: res.append(self.hub.cmd_wait(ns(session=sid, stall_min=0, watch=w))))
                  for w in (True, False, False)]
            [t.start() for t in ts]
            [t.join(30) for t in ts]
        self.assertEqual(res, [0, 0, 0])
        self.assertEqual(len(self.sessions()), 2, "只接手一次")

    def test_orphan_failed_turn_gets_watcher_from_status(self):
        self.modes("codex", "quota")
        self.start("lc", no_wait=True)
        self.watchers.clear()
        time.sleep(0.5)
        self.run_cmd(self.hub.cmd_status, argparse.Namespace(all=True))
        self.assertEqual(len(self.watchers), 1, "失败的孤儿轮次交给后台进程判断要不要接手")

    def test_stop_prevents_takeover(self):
        (self.fake / "slow").write_text("20")
        self.modes("agy", "slow")
        self.start("la", no_wait=True)
        sid = self.only("la")["id"]
        t = threading.Thread(target=lambda: self.hub.cmd_wait(ns(session=sid, stall_min=0, watch=True)))
        t.start()
        time.sleep(0.4)
        self.run_cmd(self.hub.cmd_stop, ns(session=sid))
        t.join(10)
        self.assertEqual(self.sessions()[sid]["status"], "stopped")
        self.assertEqual(len(self.sessions()), 1)

    def test_stop_while_picking_backup(self):
        self.modes("codex", "quota")
        real = self.hub.takeover_pick

        def pick(c, s, *a):
            self.hub.stop_one(self.hub.load(s["id"]))
            return real(c, s, *a)
        self.hub.takeover_pick = pick
        self.start("lc")
        self.assertEqual([s["status"] for s in self.sessions().values()], ["stopped"])
        self.assertFalse((self.fake / "agy.call1").exists())

    def test_stop_during_launch_kills_started_process(self):
        (self.fake / "slow").write_text("20")
        self.modes("agy", "slow")
        real = self.hub.Local.run_bg
        pids = []

        def run_bg(host, script):  # 进程已经拉起、进程号还没记下时被叫停
            pids.append(real(host, script))
            self.hub.stop_one(self.only("la"))
            return pids[0]
        with mock.patch.object(self.hub.Local, "run_bg", run_bg):
            rc, _ = self.start("la")
        self.assertEqual((rc, self.only("la")["status"]), (1, "stopped"))
        for _ in range(50):
            try:
                if os.waitpid(pids[0], os.WNOHANG)[0]:
                    break
            except ChildProcessError:
                break
            time.sleep(0.1)
        else:
            self.fail("远程进程还在运行")

    def test_stop_before_launch_never_starts(self):
        real = self.hub.Local.put

        def put(host, path, data):
            if path.endswith(".script") or path.endswith(".sh"):
                self.hub.stop_one(self.only("la"))
            return real(host, path, data)
        with mock.patch.object(self.hub.Local, "put", put):
            self.start("la")
        self.assertEqual(self.only("la")["status"], "stopped")
        self.assertFalse((self.fake / "agy.call1").exists())

    def test_stop_marks_next_turn_while_claiming_slot(self):
        """状态已经是 running、新一轮还没记进 turns：标记要落在新的一轮上。"""
        s = {"id": "x", "status": "running", "turns": []}
        self.assertEqual(self.hub.pending_turn(s), 1)
        s["turns"] = [{"n": 1, "status": "done"}]
        self.assertEqual(self.hub.pending_turn(s), 2)
        s["turns"] = [{"n": 1, "status": "launching"}]
        self.assertIsNone(self.hub.pending_turn(s))

    def test_stop_with_stale_copy_keeps_chain(self):
        self.modes("codex", "quota")
        self.start("lc")
        a = self.only("lc")
        stale = dict(a)
        stale.pop("quota_next")
        self.hub.stop_one(stale)
        self.assertEqual(self.sessions()[a["id"]]["quota_next"], a["quota_next"])

    def test_orphan_exit_zero_with_error_status_goes_to_watcher(self):
        self.modes("codex", "ok")
        self.start("lc", no_wait=True)
        s = self.only("lc")
        time.sleep(0.5)
        Path(s["turns"][0]["out"]).write_text(json.dumps(
            {"type": "turn.failed", "error": {"message": "Quota exceeded. Check your plan and billing details."}}))
        self.watchers.clear()
        self.hub.refresh(self.hub.load(s["id"]))
        self.assertEqual(self.watchers, [s["id"]])

    def test_wait_on_queued_backup_keeps_waiting(self):
        self.modes("codex", "quota")
        self.start("lc")
        a, b = self.only("lc"), self.only("la")
        b.update(status="queued", waiter_pid=os.getpid())
        self.hub.save(b)

        def finish():
            x = self.hub.load(b["id"])
            x.update(status="idle", waiter_pid=None)
            self.hub.save(x)
        t0 = time.time()
        threading.Timer(0.6, finish).start()
        rc, out = self.run_cmd(self.hub.cmd_wait, ns(session=a["id"], stall_min=0))
        self.assertEqual(rc, 0)
        self.assertGreater(time.time() - t0, 0.5)
        self.assertIn("agy done", out)

    def test_waiter_does_not_grab_a_turn_being_launched(self):
        """别的进程已占到名额、还没记下进程号：hub wait 不能拿上一轮当本轮收尾，也不能写状态文件。"""
        self.start("lc")
        s = self.only("lc")
        helper = subprocess.Popen(["sleep", "30"])
        self.addCleanup(helper.kill)
        s.update(status="running", waiter_pid=helper.pid)
        s["turns"].append(dict(s["turns"][0], n=2, status="launching"))
        s["turns"][1].pop("pid")
        self.hub.save(s)
        before = self.sessions()[s["id"]]

        def died():
            self.assertEqual(self.sessions()[s["id"]], before, "等待期间没动状态文件")
            helper.kill()
            helper.wait()
        threading.Timer(0.5, died).start()
        rc, _ = self.run_cmd(self.hub.cmd_wait, ns(session=s["id"], stall_min=0))
        self.assertEqual((rc, self.sessions()[s["id"]]["status"]), (2, "uncertain"), "启动它的进程没了：不确定，不重跑")

    def test_stop_follows_chain(self):
        self.modes("codex", "quota")
        self.start("lc")
        a, b = self.only("lc"), self.only("la")
        b["status"] = "running"
        b["waiter_pid"] = os.getpid()
        self.hub.save(b)
        self.run_cmd(self.hub.cmd_stop, ns(session=a["id"]))
        self.assertEqual(self.sessions()[b["id"]]["status"], "stopped")

    def test_real_watcher_process(self):
        """真的起一次后台进程：锁释放后它能等到结果并退出。"""
        hub2 = self.tmp / "hubroot"
        hub2.mkdir()
        for f in ("hub", "quota.py", "teamcfg.py", "team.json", "templates"):
            (hub2 / f).symlink_to(ROOT / f)
        (hub2 / "config").symlink_to(self.tmp / "config")
        # hub 用 resolve() 找根目录，所以复制一份 hub 本体，其余用链接
        for f in ("hub", "quota.py", "teamcfg.py"):
            (hub2 / f).unlink()
            (hub2 / f).write_text((ROOT / f).read_text())
        env = dict(os.environ, HUB_NO_LEAD_QUOTA="1")
        f = hub2 / "hub"
        f.write_text(f.read_text().replace("POLL = 20", "POLL = 0.1"))
        for k in ("local__codex", "local__agy__gemini"):
            p = hub2 / ".hub" / "quota" / f"{k}.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(dict(Q(80), fetched_at=time.time())))
        self.modes("codex", "quota")
        r = subprocess.run([sys.executable, str(f), "start", "lc", "--name", "w", "--text", "x", "--no-wait", "--group", "fb"],
                           capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        for _ in range(100):
            ss = [json.loads(p.read_text()) for p in (hub2 / ".hub" / "sessions").glob("*.json")]
            if sorted(s["status"] for s in ss) == ["idle", "quota"]:
                break
            time.sleep(0.1)
        self.assertEqual(sorted((s["agent"], s["status"]) for s in ss), [("la", "idle"), ("lc", "quota")],
                         [p.read_text() for p in (hub2 / ".hub" / "watch").glob("*")])


if __name__ == "__main__":
    unittest.main()
