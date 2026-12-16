"""hub：config/ 模式、旧 hosts.json 模式逐字一致、参数优先级、并发统计。

旧版 hub 从 git 的 HUB_BASELINE（默认 a5599b9；没有这段历史就跳过）取出来，放进临时目录和同一份 hosts.json 一起加载，
逐个函数对比输出。不启动任何 agent，不连任何机器。
"""
import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "tests" / "fixtures" / "basic" / "config"
BASELINE = os.environ.get("HUB_BASELINE", "a5599b9")
sys.path.insert(0, str(ROOT))
import teamcfg  # noqa: E402

HOSTS = {
    "agy": {"type": "agy", "bin": "agy", "max_running": 2, "default_cwd": "/home/alice/hub/workspace"},
    "gpu1": {"type": "codex", "shell": "bash", "setsid": True, "bin": "codex", "hub_dir": "/data/bob/.agent-hub",
             "default_cwd": "/data/bob/tmp", "init": ["export http_proxy=http://127.0.0.1:8080"], "max_running": 3,
             "ssh": "gpu1"},
    "agy-mac": {"type": "agy", "shell": "zsh", "setsid": False, "bin": "agy", "hub_dir": "/Users/carol/.agent-hub",
                "default_cwd": "/Users/carol/.agent-hub/agy-workspace", "init": ["source ~/.zshrc"], "max_running": 2,
                "ssh": "mac1"},
}


def load_module(path, name):
    loader = SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def ns(**kw):
    base = dict(agent=None, name="t", cwd=None, repo=None, worktree=False, base=None, group=None, rules=None,
                schema=None, no_env=False, no_schema=False, sandbox=None, mode=None, model=None, effort=None,
                codex_config=None, agy_settings=None, text="hi", file=None, no_wait=True, stall_min=20)
    base.update(kw)
    return argparse.Namespace(**base)


class HubEnv(unittest.TestCase):
    """每个测试一个临时目录：config/（可选）、hosts.json、.hub/。"""
    use_config = True

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hubt-"))
        (self.tmp / "hosts.json").write_text(json.dumps(HOSTS), encoding="utf-8")
        if self.use_config:
            shutil.copytree(FIX, self.tmp / "config")
        self.hub = load_module(ROOT / "hub", f"hub_new_{id(self)}")
        h = self.hub
        h.CFGDIR, h.HOSTS_FILE = self.tmp / "config", self.tmp / "hosts.json"
        h.STATE = self.tmp / ".hub"
        h.SESSIONS, h.LOCKS, h.LOCAL_TURNS = h.STATE / "sessions", h.STATE / "locks", h.STATE / "turns"
        h._hosts, h._configs = None, {}

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def edit(self, rel, fn):
        p = self.tmp / "config" / rel
        d = json.loads(p.read_text(encoding="utf-8"))
        fn(d)
        p.write_text(json.dumps(d), encoding="utf-8")

    def turn(self, s, n=1):
        base = f"/T/{s['id']}.{n}"
        return {"n": n, "prompt": base + ".prompt", "out": base + ".out", "err": base + ".err", "x": base + ".exit"}


# ---------------------------------------------------------------- 旧方式：和旧版逐字一致
class LegacyIdentityTest(HubEnv):
    use_config = False

    @classmethod
    def setUpClass(cls):
        cls.oldtmp = Path(tempfile.mkdtemp(prefix="hubold-"))
        src = subprocess.run(["git", "-C", str(ROOT), "show", f"{BASELINE}:hub"], capture_output=True, text=True,
                             check=True).stdout
        (cls.oldtmp / "hub").write_text(src, encoding="utf-8")
        (cls.oldtmp / "hosts.json").write_text(json.dumps(HOSTS), encoding="utf-8")
        cls.old = load_module(cls.oldtmp / "hub", "hub_old")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.oldtmp, ignore_errors=True)

    def sessions(self):
        """覆盖各种参数组合的旧式会话（用新版 new_session 生成，再和旧版的字段默认值核对）。"""
        variants = [
            dict(agent="gpu1"),
            dict(agent="gpu1", model="m1", effort="high", codex_config=["a=1", "b=2"]),
            dict(agent="gpu1", sandbox="read-only", schema=str(ROOT / "templates" / "reviewer.schema.json")),
            dict(agent="agy"),
            dict(agent="agy", mode="accept-edits", model="g", effort="max", agy_settings='{"x":1}'),
            dict(agent="agy-mac", rules=str(ROOT / "templates" / "roles" / "reviewer.md")),
        ]
        for v in variants:
            s, cfg = self.hub.new_session(ns(**v))
            yield v, s, cfg

    def test_session_fields_same_as_old(self):
        for v, s, cfg in self.sessions():
            with self.subTest(v=v):
                self.assertEqual(cfg, HOSTS[v["agent"]])
                self.assertEqual(s["sandbox"], v.get("sandbox", "workspace-write"))
                self.assertEqual(s["mode"], v.get("mode", "plan"))
                self.assertEqual(s["cwd"], HOSTS[v["agent"]]["default_cwd"])
                old_keys = {"id", "agent", "name", "status", "native_id", "cwd", "repo", "worktree", "base", "sandbox",
                            "mode", "model", "effort", "agy_settings", "codex_config", "rules", "schema_text", "turns",
                            "created_at", "waiter_pid"}
                self.assertEqual(set(s), old_keys, "旧方式下状态文件字段必须和以前一样")

    def test_commands_and_prompts_identical(self):
        for v, s, cfg in self.sessions():
            for n in (1, 2):
                with self.subTest(v=v, turn=n):
                    s2 = dict(s, native_id="NID", schema_remote="/T/x.schema.json" if s["schema_text"] else None)
                    t = self.turn(s2, n)
                    self.assertEqual(self.hub.build_command(s2, cfg, t), self.old.build_command(s2, cfg, t))
                    self.assertEqual(self.hub.runner_script(s2, cfg, t), self.old.runner_script(s2, cfg, t))
                    self.assertEqual(self.hub.compose(s2, "请求正文"), self.old.compose(s2, "请求正文"))

    def test_local_shell_unchanged(self):
        self.assertEqual(self.hub.local_argv(HOSTS["agy"], "/x.sh"), ["sh", "/x.sh"])

    def test_group_flag_rejected(self):
        with self.assertRaises(SystemExit):
            self.hub.new_session(ns(agent="gpu1", group="default"))

    def test_unknown_agent(self):
        with self.assertRaises(SystemExit):
            self.hub.new_session(ns(agent="nope"))

    def test_agents_from_hosts(self):
        self.assertEqual(self.hub.agents(), list(HOSTS))


# ---------------------------------------------------------------- config/ 模式
class ConfigModeTest(HubEnv):
    def test_defaults_from_group_and_role(self):
        s, cfg = self.hub.new_session(ns(agent="gpu1"))
        self.assertEqual((s["group"], s["machine"], s["role"]), ("default", "gpu1", "executor"))
        self.assertEqual((s["model"], s["effort"], s["sandbox"], s.get("approval")),
                         ("model-a", "high", "workspace-write", "never"))
        self.assertIsNone(s["rules"])
        self.assertEqual(s["schema_text"], (ROOT / "templates" / "executor.schema.json").read_text(encoding="utf-8"))
        self.assertEqual(s["host"], cfg)
        cmd = self.hub.build_command(dict(s, schema_remote=None), cfg, self.turn(s))
        self.assertIn("--model model-a", cmd)
        self.assertIn("model_reasoning_effort=\"high\"", cmd)
        self.assertIn("approval_policy=\"never\"", cmd)

    def test_group_default_model_reaches_command(self):
        def f(d):
            d["defaults"] = {"codex": {"model": "model-def", "effort": "low"}}
            d["agents"]["gpu1"]["model"] = d["agents"]["gpu1"]["effort"] = "default"
        self.edit("groups/default.json", f)
        s, cfg = self.hub.new_session(ns(agent="gpu1"))
        self.assertEqual((s["model"], s["effort"]), ("model-def", "low"))
        cmd = self.hub.build_command(dict(s, schema_remote=None), cfg, self.turn(s))
        self.assertIn("--model model-def", cmd)
        self.assertNotIn("default", cmd.replace("model-def", ""))

    def test_null_model_effort_not_passed(self):
        s, cfg = self.hub.new_session(ns(agent="mac1"))
        self.assertIsNone(s["model"])
        self.assertIsNone(s["effort"])
        cmd = self.hub.build_command(dict(s, schema_remote=None), cfg, self.turn(s))
        self.assertNotIn("--model", cmd)
        self.assertNotIn("model_reasoning_effort", cmd)

    def test_cli_overrides_and_any_effort(self):
        s, cfg = self.hub.new_session(ns(agent="gpu1", model="other", effort="ultra", sandbox="read-only"))
        self.assertEqual((s["model"], s["effort"], s["sandbox"]), ("other", "ultra", "read-only"))
        self.assertIn("model_reasoning_effort=\"ultra\"", self.hub.build_command(dict(s, schema_remote=None), cfg,
                                                                                 self.turn(s)))

    def test_cli_effort_choices_removed(self):
        out = subprocess.run([sys.executable, str(ROOT / "hub"), "start", "--help"], capture_output=True, text=True)
        self.assertNotIn("{low,medium,high,xhigh,max}", out.stdout)

    def test_agy_reviewer_mode_and_shell(self):
        s, cfg = self.hub.new_session(ns(agent="rev"))
        self.assertEqual((s["mode"], s["role"]), ("plan", "reviewer"))
        self.assertEqual(self.hub.local_argv(cfg, "/x.sh"), ["sh", "/x.sh"])

    def test_group_flag_and_login_shell(self):
        s, cfg = self.hub.new_session(ns(agent="rev", group="alt"))
        self.assertEqual((s["group"], s["role"], s["mode"], s["model"]), ("alt", "executor", "accept-edits", "m-x"))
        self.assertEqual(self.hub.local_argv(cfg, "/x.sh"), [cfg["shell"], "-l", "/x.sh"])

    def test_schema_flags(self):
        s, _ = self.hub.new_session(ns(agent="gpu1", no_schema=True))
        self.assertIsNone(s["schema_text"])
        self.assertTrue(s["no_schema"])
        f = self.tmp / "my.schema.json"
        f.write_text('{"type":"object"}', encoding="utf-8")
        s, _ = self.hub.new_session(ns(agent="gpu1", schema=str(f), no_schema=True))
        self.assertEqual(s["schema_text"], '{"type":"object"}')

    def test_compose_blocks(self):
        s, _ = self.hub.new_session(ns(agent="gpu1"))
        p = self.hub.compose(s, "正文")
        for h in ("[角色与规则：每一轮都适用]\n", "\n[团队]\n", "\n[你的运行环境]\n", "\n[本轮请求]\n正文"):
            self.assertIn(h, p)
        self.assertIn("gpu1", p.split("[你的运行环境]")[1])
        s2, _ = self.hub.new_session(ns(agent="gpu1", no_env=True))
        p2 = self.hub.compose(s2, "正文")
        self.assertNotIn("\n[团队]\n", p2)
        self.assertNotIn("\n[你的运行环境]\n", p2)
        rules = self.tmp / "r.md"
        rules.write_text("只做 X", encoding="utf-8")
        s3, _ = self.hub.new_session(ns(agent="gpu1", rules=str(rules)))
        p3 = self.hub.compose(s3, "正文")
        self.assertTrue(p3.startswith("[角色与规则：每一轮都适用]\n只做 X\n\n[团队]\n"))

    def test_send_keeps_group_and_rerenders(self):
        s, _ = self.hub.new_session(ns(agent="rev", group="alt"))
        (self.tmp / "config" / "active_group").write_text("default\n", encoding="utf-8")
        self.hub._configs = {}
        p = self.hub.compose(s, "x")
        executor_rules = teamcfg.render((ROOT / "templates" / "roles" / "executor.md").read_text(encoding="utf-8"),
                                        teamcfg.Config(ROOT, group="alt", cfgdir=self.tmp / "config").team_ctx(),
                                        strict=False)
        self.assertIn(executor_rules.strip().splitlines()[0], p)
        # 机器文件改了（代理），续轮生效
        self.edit("machines/local.json", lambda d: d.update(proxy={"http": "http://127.0.0.1:9999"}))
        self.hub._configs = {}
        self.hub.refresh_host(s)
        self.assertIn("http://127.0.0.1:9999", " ".join(s["host"]["init"]))
        self.assertIn("http://127.0.0.1:9999", self.hub.compose(s, "x"))

    def test_send_refused_when_agent_changed(self):
        changes = [("已从 group 里删除", lambda d: d["agents"].pop("mac1")),
                   ("机器 mac1 → gpu1", lambda d: d["agents"]["mac1"].update(machine="gpu1")),
                   ("类型 codex → agy", lambda d: d["agents"]["mac1"].update(type="agy")),
                   ("角色 executor → reviewer", lambda d: d["agents"]["mac1"].update(role="reviewer"))]
        for needle, fn in changes:
            with self.subTest(needle=needle):
                shutil.rmtree(self.tmp / "config")
                shutil.copytree(FIX, self.tmp / "config")
                self.hub._configs = {}
                s, cfg = self.hub.new_session(ns(agent="mac1"))
                self.edit("groups/default.json", fn)
                self.hub._configs = {}
                with self.assertRaises(SystemExit) as cm:
                    self.hub.refresh_host(s)
                self.assertIn(needle, str(cm.exception.code))
                self.assertEqual(self.hub.cfg_of(s), cfg, "read/stop 仍按快照找到机器")

    def test_effort_mismatch_warns_but_passes(self):
        import io
        from contextlib import redirect_stderr
        buf = io.StringIO()
        with redirect_stderr(buf):
            s, cfg = self.hub.new_session(ns(agent="gpu1", effort="xhigh"))  # 探测记录：model-a 支持 low/medium/high/ultra
        self.assertIn("没有 xhigh", buf.getvalue())
        self.assertEqual(s["effort"], "xhigh")

    def test_cli_param_type_checks(self):
        for kw, needle in ((dict(agent="rev", sandbox="read-only"), "--sandbox"),
                           (dict(agent="rev", codex_config=["a=1"]), "--codex-config"),
                           (dict(agent="gpu1", mode="plan"), "--mode"),
                           (dict(agent="gpu1", agy_settings="{}"), "--agy-settings"),
                           (dict(agent="gpu1", model=""), "--model 不能是空字符串"),
                           (dict(agent="gpu1", effort="  "), "--effort 不能是空字符串")):
            with self.subTest(kw=kw), self.assertRaises(SystemExit) as cm:
                self.hub.new_session(ns(**kw))
            self.assertIn(needle, str(cm.exception.code))
        team = json.loads((ROOT / "team.json").read_text(encoding="utf-8"))
        team["agent_types"]["agy"]["params"] = ["model"]
        self.hub._configs = {}
        c = self.hub.get_config()
        c.team = team
        with self.assertRaises(SystemExit) as cm:
            self.hub.new_session(ns(agent="rev", effort="high"))
        self.assertIn("不支持这个参数", str(cm.exception.code))

    def test_missing_active_group_or_bad_json_no_fallback(self):
        (self.tmp / "config" / "active_group").unlink()
        with self.assertRaises(SystemExit):
            self.hub.new_session(ns(agent="gpu1"))
        (self.tmp / "config" / "active_group").write_text("default\n", encoding="utf-8")
        (self.tmp / "config" / "groups" / "default.json").write_text("{oops", encoding="utf-8")
        self.hub._configs = {}
        with self.assertRaises(SystemExit):
            self.hub.new_session(ns(agent="gpu1"))

    def test_missing_model_field_refused(self):
        self.edit("groups/default.json", lambda d: d["agents"]["gpu1"].pop("model"))
        with self.assertRaises(SystemExit) as cm:
            self.hub.new_session(ns(agent="gpu1"))
        self.assertIn("显式写 null", str(cm.exception.code))

    def test_broken_config_no_fallback(self):
        (self.tmp / "config" / "active_group").write_text("nope\n", encoding="utf-8")
        with self.assertRaises(SystemExit):
            self.hub.new_session(ns(agent="gpu1"))

    def test_legacy_session_in_config_mode(self):
        old = {"id": "gpu1-x-0000", "agent": "gpu1", "rules": "R", "status": "idle"}
        self.assertEqual(self.hub.cfg_of(old), HOSTS["gpu1"])
        self.assertEqual(self.hub.compose(old, "T"), "[角色与规则：每一轮都适用]\nR\n\n[本轮请求]\nT")
        self.assertEqual(self.hub.machine_of(old), "gpu1")
        self.assertEqual(self.hub.machine_of({"agent": "agy"}), "local")
        self.assertIsNone(self.hub.machine_of({"agent": "gone"}))

    def test_agents_from_group(self):
        self.assertEqual(self.hub.agents(), ["gpu1", "mac1", "rev"])
        self.assertEqual(self.hub.agents("alt"), ["gpu1", "rev"])


class ConcurrencyTest(HubEnv):
    def running(self, agent, group, machine=None, n=1):
        out = []
        for i in range(n):
            o = {"id": f"{agent}-{group}-{i}", "agent": agent, "status": "running"}
            if group:
                o.update(group=group, machine=machine)
            out.append(o)
        return out

    def test_per_group_agent_limit(self):
        s, _ = self.hub.new_session(ns(agent="gpu1"))  # default 组 gpu1 上限 3
        self.assertIsNone(self.hub.slot_check(s, self.running("gpu1", "default", "gpu1", 2)))
        why = self.hub.slot_check(s, self.running("gpu1", "default", "gpu1", 3))
        self.assertIn("上限 3", why)
        # 别的 group 的同名 agent 不占这个 (group, agent) 的名额
        self.assertIsNone(self.hub.slot_check(s, self.running("gpu1", "alt", "gpu1", 2)))

    def test_machine_total_across_groups(self):
        s, _ = self.hub.new_session(ns(agent="gpu1"))  # gpu1 机器 max_running_total = 4
        others = self.running("gpu1", "alt", "gpu1", 1) + self.running("gpu1", "default", "gpu1", 2) \
            + self.running("gpu1", None, n=1)  # 旧会话：按 hosts.json 反查到 gpu1
        why = self.hub.slot_check(s, others)
        self.assertIn("机器 gpu1", why)
        self.assertIn("上限 4", why)
        self.assertIsNone(self.hub.slot_check(s, others[:-1]))

    def test_no_total_means_unlimited(self):
        s, _ = self.hub.new_session(ns(agent="mac1"))  # mac1 机器 max_running_total = null
        self.assertIsNone(self.hub.slot_check(s, self.running("agy-mac", None, n=5)))

    def test_legacy_session_limit(self):
        s = {"id": "gpu1-x-1", "agent": "gpu1"}
        self.assertIn("上限 3", self.hub.slot_check(s, self.running("gpu1", None, n=3)))
        self.assertIsNone(self.hub.slot_check(s, self.running("gpu1", "default", "gpu1", 3)))
        # 旧会话续轮也受机器总上限约束（gpu1 的 max_running_total = 4）
        why = self.hub.slot_check(s, self.running("gpu1", "default", "gpu1", 3) + self.running("gpu1", "alt", "gpu1", 1))
        self.assertIn("机器 gpu1", why)

    def test_legacy_running_session_without_hosts_json(self):
        (self.tmp / "hosts.json").unlink()
        self.hub._hosts = None
        old = {"id": "gpu1-x-0", "agent": "gpu1", "status": "running", "waiter_pid": None,
               "turns": [{"n": 1, "pid": 1}]}
        self.assertIs(self.hub.refresh(old), old)
        self.assertEqual(old["status"], "running")


class ExpandHomeTest(unittest.TestCase):
    def test_missing_home(self):
        with self.assertRaises(teamcfg.ConfigError):
            teamcfg.expand_home("~/w", {"connection": "ssh", "home": None})

    def test_expand(self):
        self.assertEqual(teamcfg.expand_home("~/w", {"connection": "ssh", "home": "/data/bob/"}), "/data/bob/w")
        self.assertEqual(teamcfg.expand_home("~/w", {"connection": "local"}), str(Path.home()) + "/w")
        self.assertEqual(teamcfg.expand_home("/abs/~/x", {"connection": "ssh", "home": "/h"}), "/abs/~/x")


if __name__ == "__main__":
    unittest.main()
