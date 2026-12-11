"""备用负责人：lead.fallback 的校验、说明段渲染、安装器写两份说明和 hook、向导提问、
hub 顺带查负责人额度。不连任何机器，不调用真的 claude。"""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import teamcfg  # noqa: E402
from teamcfg import Config, ConfigError  # noqa: E402
from test_hub import load_module  # noqa: E402
from test_install import RootEnv  # noqa: E402
from test_teamcfg import TempConfig  # noqa: E402
from test_wizard import WizardEnv  # noqa: E402


def set_fb(fb):
    return lambda d: d["lead"].__setitem__("fallback", fb)


class ValidateTest(unittest.TestCase):
    def check(self, edit, *needles):
        with TempConfig() as cfg:
            TempConfig.edit(cfg, "groups/default.json", edit)
            if not needles:
                return Config(ROOT, cfgdir=cfg)
            with self.assertRaises(ConfigError) as cm:
                Config(ROOT, cfgdir=cfg)
            for n in needles:
                self.assertIn(n, str(cm.exception))

    def test_ok(self):
        c = self.check(set_fb({"type": "codex"}))
        fb = c.fallback_lead()
        self.assertEqual(fb.lead, {"type": "codex", "name": "Codex", "workdir": "/home/alice/proj"})
        self.assertEqual(fb.primary_lead["type"], "claude-code")
        self.assertEqual(c.lead["type"], "claude-code", "原 Config 不受影响")
        self.assertIsNone(self.check(lambda d: None).fallback_lead())

    def test_errors(self):
        self.check(set_fb({"type": "claude-code"}), "和主负责人是同一种")
        self.check(set_fb({"type": "nope"}), "lead.fallback.type 必须是")
        self.check(set_fb({"type": "codex", "x": 1}), "未知字段 x")
        self.check(set_fb({"type": "codex", "name": ""}), "lead.fallback.name 必须是非空字符串")
        self.check(set_fb("codex"), "lead.fallback 必须是对象")

    def test_same_instructions_file_rejected(self):
        def f(d):
            d["lead"]["type"] = "codex"
            d["lead"]["fallback"] = {"type": "agy"}
        self.check(f, "读的都是 AGENTS.md")


class RenderTest(unittest.TestCase):
    def render(self, edit):
        with TempConfig() as cfg:
            TempConfig.edit(cfg, "groups/default.json", edit)
            c = Config(ROOT, cfgdir=cfg)
            main = teamcfg.render_lead(c, "~/agent-hub/hub", "~/.agent-hub/hooks/vy_remote.py")
            fb = c.fallback_lead()
            return main, (teamcfg.render_lead(fb, "~/agent-hub/hub", "~/.agent-hub/hooks/vy_remote.py") if fb else None)

    def test_primary_and_backup_blocks(self):
        main, backup = self.render(set_fb({"type": "codex", "name": "Codex"}))
        self.assertIn("## 额度不足时交接给备用负责人（Codex）", main)
        self.assertIn('claude -p \\"/usage\\"'.replace("\\", ""), main)
        self.assertIn("AGENTS.md", main)
        self.assertNotIn("你是备用负责人", main)
        self.assertTrue(backup.startswith("# Codex 的身份：项目负责人"))
        self.assertIn("## 你是备用负责人", backup)
        self.assertIn("平时的负责人是 Claude（它读同一目录下的 `CLAUDE.md`）", backup)
        self.assertIn("hub status --all", backup)
        self.assertIn("## codex 专用约定", backup, "用备用负责人那一类的适配段")
        self.assertNotIn("## 额度不足时交接给备用负责人", backup)

    def test_no_fallback_no_handoff(self):
        main, backup = self.render(lambda d: None)
        self.assertIsNone(backup)
        self.assertNotIn("交接给备用负责人", main)
        self.assertIn("换备用完全由 hub 自动做", main, "hub 的备用说明总是有")

    def test_non_claude_primary_note(self):
        def f(d):
            d["lead"]["type"] = "codex"
            d["lead"]["fallback"] = {"type": "claude-code"}
        main, backup = self.render(f)
        self.assertIn("hub 目前只会查 Claude Code 负责人的额度", main)
        self.assertIn("平时的负责人是", backup)


class InstallTest(RootEnv):
    def test_writes_both_blocks_and_agy_hook(self):
        self.edit("groups/default.json", set_fb({"type": "agy"}))
        rc, outs = self.run_files("--yes")
        self.assertEqual(rc, 0, outs)
        claude = self.read("/home/alice/proj/CLAUDE.md")
        agents = self.read("/home/alice/proj/AGENTS.md")
        self.assertIn("交接给备用负责人（Agy）", claude)
        self.assertIn("## 你是备用负责人", agents)
        self.assertIn("<!-- team:begin", agents)
        hooks = json.loads(self.read("/home/alice/proj/.agents/hooks.json"))
        self.assertIn("vy_remote.py", json.dumps(hooks), "备用 agy 也注册路由 hook")
        rc, outs2 = self.run_files("--yes")
        self.assertNotIn("[写入]", "".join(outs2), "第二次运行什么都不写")

    def test_codex_backup_notes_no_hook(self):
        self.edit("groups/default.json", set_fb({"type": "codex"}))
        rc, outs = self.run_files("--yes")
        self.assertEqual(rc, 0, outs)
        self.assertIn("## 你是备用负责人", self.read("/home/alice/proj/AGENTS.md"))
        self.assertIn("备用负责人类型 codex 目前没有可用的 hook", outs[0])

    def test_codex_primary_claude_backup_registers_claude_hook(self):
        def f(d):
            d["lead"]["type"] = "codex"
            d["lead"]["name"] = "Codex"
            d["lead"]["fallback"] = {"type": "claude-code"}
        self.edit("groups/default.json", f)
        rc, outs = self.run_files("--yes")
        self.assertEqual(rc, 0, outs)
        self.assertIn("负责人类型 codex 目前没有可用的 hook", outs[0])
        settings = self.read("/home/alice/.claude/settings.json")
        self.assertIn("vy_remote.py", settings, "主负责人没有 hook，备用负责人的 hook 仍然要注册")
        self.assertTrue(self.p("/home/alice/.agent-hub/hooks/vy_remote.json").exists())
        self.assertIn("## 你是备用负责人", self.read("/home/alice/proj/CLAUDE.md"))


class WizardLeadTest(WizardEnv):
    def test_fallback_options_and_default_name(self):
        g = {"lead": {"type": "claude-code", "name": "Claude", "workdir": "/w"}, "agents": {}}
        self.make(["", "", "", "codex"]).ask_lead(g)
        self.assertEqual(g["lead"]["fallback"], {"type": "codex", "name": "Codex"})
        self.make(["", "", "", ""]).ask_lead(g)
        self.assertEqual(g["lead"]["fallback"], {"type": "codex", "name": "Codex"}, "回车沿用")

    def test_codex_lead_cannot_pick_agy(self):
        g = {"lead": {"type": "codex", "name": "Codex", "workdir": "/w"}, "agents": {}}
        w = self.make(["", "", "", "agy", "claude-code"])
        with contextlib.redirect_stdout(io.StringIO()):
            w.ask_lead(g)
        self.assertEqual(g["lead"]["fallback"]["type"], "claude-code", "agy 不在选项里，输入无效后重问")

    def test_clear_fallback_warns(self):
        g = {"lead": {"type": "claude-code", "name": "Claude", "workdir": "/w", "fallback": {"type": "codex"}},
             "agents": {}}
        w = self.make(["", "", "", "1"])  # 第 1 项是"不设"
        with contextlib.redirect_stdout(io.StringIO()):
            w.ask_lead(g)
        self.assertNotIn("fallback", g["lead"])
        self.assertTrue(any("--remove-lead" in x for x in w.warnings))


class LeadQuotaCheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hublq-"))
        shutil.copytree(ROOT / "tests" / "fixtures" / "basic" / "config", self.tmp / "config")
        h = self.hub = load_module(ROOT / "hub", f"hub_lq_{id(self)}")
        h.CFGDIR, h.STATE = self.tmp / "config", self.tmp / ".hub"
        h._configs = {}
        self.calls = 0
        self.result = {"ok": True, "allowed": None, "fetched_at": 0,
                       "windows": [{"name": "Current week (all models)", "remaining": 3.0, "resets_at": None}]}

        def fake():
            self.calls += 1
            return dict(self.result, fetched_at=int(time.time())) if self.result.get("ok") else self.result
        h.query_claude_usage = fake
        self._env = dict(os.environ)
        os.environ["CLAUDECODE"] = "1"
        os.environ.pop("HUB_NO_LEAD_QUOTA", None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_check(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.hub.lead_quota_check()
        return err.getvalue()

    def test_low_prints_banner_and_caches(self):
        out = self.run_check()
        self.assertIn("负责人额度不足", out)
        self.assertIn("该交接了", out)
        self.assertIn("剩余 3%", out)
        self.run_check()
        self.assertEqual(self.calls, 1, "缓存几分钟，不每次都查")

    def test_ok_is_silent(self):
        self.result["windows"][0]["remaining"] = 40.0
        self.assertEqual(self.run_check(), "")

    def test_not_from_claude_code_skips(self):
        os.environ.pop("CLAUDECODE")
        self.assertEqual(self.run_check(), "")
        os.environ["CLAUDECODE"] = "1"
        os.environ["HUB_NO_LEAD_QUOTA"] = "1"
        self.assertEqual(self.run_check(), "")
        self.assertEqual(self.calls, 0)

    def test_failure_only_warns_then_cools_down(self):
        self.result = {"ok": False, "reason": "parse", "detail": "x"}
        self.assertIn("负责人额度查询失败", self.run_check())
        self.assertEqual(self.run_check(), "", "冷却期内不再查，也不再刷警告")
        self.assertEqual(self.calls, 1)
        stamp = self.hub.STATE / "quota" / "lead_failed_at"
        old = time.time() - self.hub.LEAD_QUOTA_COOLDOWN - 1
        os.utime(stamp, (old, old))
        self.run_check()
        self.assertEqual(self.calls, 2, "冷却过后重新查（失败结果本身不缓存）")

    def test_query_strips_claudecode_env(self):
        seen = {}
        real = load_module(ROOT / "hub", f"hub_lq2_{id(self)}")

        def fake_run(argv, **kw):
            seen.update(kw)

            class R:
                stdout = json.dumps({"result": "Current session: 10% used · resets Dec 8, 11:20am (UTC)"})
                stderr = ""
            return R()
        real.subprocess.run, orig = fake_run, real.subprocess.run
        try:
            q = real.query_claude_usage()
        finally:
            real.subprocess.run = orig
        self.assertTrue(q["ok"])
        self.assertNotIn("CLAUDECODE", seen["env"])
        self.assertEqual(seen["env"]["HUB_NO_LEAD_QUOTA"], "1")
        self.assertLessEqual(seen["timeout"], 15)

    def run_main(self, *argv):
        old = sys.argv
        sys.argv = ["hub", *argv]
        err = io.StringIO()
        try:
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                try:
                    self.hub.main()
                except SystemExit:
                    pass
        finally:
            sys.argv = old
        return err.getvalue()

    def test_stop_does_not_check_but_status_does(self):
        self.run_main("stop", "no-such-session")
        self.assertEqual(self.calls, 0, "hub stop 不查负责人额度")
        self.assertIn("负责人额度不足", self.run_main("status"))
        self.assertEqual(self.calls, 1)

    def test_non_claude_lead_skips(self):
        p = self.tmp / "config" / "groups" / "default.json"
        d = json.loads(p.read_text())
        d["lead"]["type"] = "codex"
        p.write_text(json.dumps(d))
        self.assertEqual(self.run_check(), "")
        self.assertEqual(self.calls, 0)


if __name__ == "__main__":
    unittest.main()
