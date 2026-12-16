"""本地覆盖：config/team.local.json（角色权限）和 config/prompts/*.md（角色提示词）。"""
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import teamcfg  # noqa: E402
from teamcfg import Config, ConfigError  # noqa: E402
from test_teamcfg import TempConfig  # noqa: E402


class TeamLocalTest(unittest.TestCase):
    def test_merge_only_touches_listed_fields(self):
        with TempConfig() as cfg:
            (cfg / "team.local.json").write_text(json.dumps({"roles": {"reviewer": {"agy": {"mode": "accept-edits"}}}}))
            c = Config(ROOT, cfgdir=cfg)
            base = json.loads((ROOT / "team.json").read_text(encoding="utf-8"))
            self.assertEqual(c.team["roles"]["reviewer"]["agy"]["mode"], "accept-edits")
            self.assertEqual(c.team["roles"]["reviewer"]["rules"], base["roles"]["reviewer"]["rules"])
            self.assertEqual(c.team["roles"]["reviewer"]["codex"], base["roles"]["reviewer"]["codex"])
            self.assertEqual(c.team["roles"]["executor"], base["roles"]["executor"])

    def test_rejects_non_whitelisted(self):
        cases = [({"language": "en"}, "不能覆盖 language"),
                 ({"roles": {"reviewer": {"rules": "x.md"}}}, "rules、schema 不能在这里改"),
                 ({"roles": {"reviewer": {"codex": {"model": "x"}}}}, "不能覆盖"),
                 ({"roles": {"reviewer": {"codex": {"sandbox": "root"}}}}, "必须是 read-only"),
                 ({"roles": {"boss": {}}}, "角色只能是")]
        for d, needle in cases:
            with self.subTest(d=d), TempConfig() as cfg:
                (cfg / "team.local.json").write_text(json.dumps(d))
                with self.assertRaises(ConfigError) as cm:
                    Config(ROOT, cfgdir=cfg)
                self.assertIn(needle, str(cm.exception))

    def test_other_cfgdir_not_polluted(self):
        """--root / 测试用别的 cfgdir 时，不读 root/config 下的真实文件。"""
        with TempConfig() as cfg:
            team = teamcfg.load_team(ROOT, cfgdir=cfg)
            self.assertEqual(team, json.loads((ROOT / "team.json").read_text(encoding="utf-8")))

    def test_team_json_perm_values_checked(self):
        team = json.loads((ROOT / "team.json").read_text(encoding="utf-8"))
        team["roles"]["executor"]["agy"]["mode"] = "yolo"
        self.assertTrue(any("mode" in e for e in teamcfg.validate_team(team)))


class PromptOverrideTest(unittest.TestCase):
    def test_role_prompt_override_and_reset(self):
        with TempConfig() as cfg:
            c = Config(ROOT, cfgdir=cfg)
            name = next(n for n, a in c.agents().items() if a["role"] == "reviewer")
            default = c.compose_blocks(name, strict=True)["rules"]
            (cfg / "prompts").mkdir()
            (cfg / "prompts" / "reviewer.md").write_text("我是 ${team.lead.name} 的审核员", encoding="utf-8")
            c = Config(ROOT, cfgdir=cfg)
            self.assertEqual(c.compose_blocks(name, strict=True)["rules"], f"我是 {c.lead['name']} 的审核员")
            # 备用 agent 按任务角色渲染：执行者接审核任务也用覆盖后的审核员规则
            ex = next(n for n, a in c.agents().items() if a["role"] == "executor")
            self.assertIn("的审核员", c.compose_blocks(ex, strict=True, role="reviewer")["rules"])
            self.assertNotIn("的审核员", c.compose_blocks(ex, strict=True)["rules"][:20])
            (cfg / "prompts" / "reviewer.md").unlink()
            self.assertEqual(Config(ROOT, cfgdir=cfg).compose_blocks(name, strict=True)["rules"], default)

    def test_lead_prompt_override_and_memory_template(self):
        with TempConfig() as cfg:
            c = Config(ROOT, cfgdir=cfg)
            self.assertIn("项目负责人", teamcfg.render_lead(c, "~/hub", "~/hook.py"))
            self.assertEqual(teamcfg.render_lead(c, "~/hub", "~/hook.py", lead_template="LEAD ${team.lead.name}")
                             .split("\n")[0], f"LEAD {c.lead['name']}")
            (cfg / "prompts").mkdir()
            (cfg / "prompts" / "lead.md").write_text("自定义负责人规则", encoding="utf-8")
            self.assertTrue(teamcfg.render_lead(Config(ROOT, cfgdir=cfg), "~/hub", "~/hook.py").startswith("自定义负责人规则"))


if __name__ == "__main__":
    unittest.main()
