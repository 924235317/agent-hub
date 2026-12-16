"""group 的默认模型：agent 的 model/effort 写 "default" 时用 defaults[类型] 的值。"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import teamcfg  # noqa: E402
from teamcfg import Config, ConfigError  # noqa: E402
from test_teamcfg import TempConfig  # noqa: E402


def load(edit):
    with TempConfig() as cfg:
        TempConfig.edit(cfg, "groups/default.json", edit)
        return Config(ROOT, cfgdir=cfg)


def errors(edit):
    with TempConfig() as cfg:
        TempConfig.edit(cfg, "groups/default.json", edit)
        try:
            Config(ROOT, cfgdir=cfg)
        except ConfigError as e:
            return str(e)
    return ""


class DefaultsTest(unittest.TestCase):
    def first(self, d, t):
        return next(n for n, a in d["agents"].items() if a["type"] == t)

    def test_default_resolves_and_table_marks_it(self):
        names = {}

        def f(d):
            d["defaults"] = {"codex": {"model": "m-def", "effort": "high"}}
            n = names["c"] = self.first(d, "codex")
            d["agents"][n]["model"] = "default"
            d["agents"][n]["effort"] = "default"
        cfg = load(f)
        a = cfg.agent(names["c"])
        self.assertEqual((a["model"], a["effort"]), ("m-def", "high"))
        self.assertEqual(cfg.raw_group["agents"][names["c"]]["model"], "default")
        self.assertEqual(cfg.role_defaults(names["c"])["model"], "m-def")
        self.assertIn("m-def（默认）", teamcfg.agents_table(cfg))
        self.assertIn("high（默认）", teamcfg.agents_table(cfg))

    def test_null_default_means_agent_own_config(self):
        names = {}

        def f(d):
            d["defaults"] = {"agy": {"model": None, "effort": None}}
            n = names["a"] = self.first(d, "agy")
            d["agents"][n]["model"] = "default"
        cfg = load(f)
        self.assertIsNone(cfg.agent(names["a"])["model"])
        self.assertIn("用 agent 自己的配置（默认）", teamcfg.agents_table(cfg))

    def test_existing_configs_unchanged(self):
        cfg = load(lambda d: None)
        self.assertEqual(cfg.group, cfg.raw_group)
        self.assertNotIn("（默认）", teamcfg.agents_table(cfg))

    def test_errors(self):
        def missing(d):
            d["agents"][self.first(d, "codex")]["model"] = "default"
        self.assertIn("defaults.codex 里没有 model", errors(missing))

        def bad_type(d):
            d["defaults"] = {"nope": {"model": "x"}}
        self.assertIn("不在 team.json 的 agent_types 里", errors(bad_type))

        def nested(d):
            d["defaults"] = {"codex": {"model": "default"}}
        self.assertIn("默认值里不能再写", errors(nested))

        def extra(d):
            d["defaults"] = {"codex": {"sandbox": "x"}}
        self.assertIn("未知字段 sandbox", errors(extra))

        def fb(d):
            n = self.first(d, "codex")
            d["agents"][n]["fallback"] = [{"agent": n, "model": "default"}]
        self.assertIn("备用的 model 不能写", errors(fb))

    def test_fallback_checks_use_real_model(self):
        """自己换同一个实际模型当备用：写 "default" 和写实际值都要被识别成"同一个模型"。"""
        def f(d):
            d["defaults"] = {"codex": {"model": "m-def", "effort": None}}
            n = self.first(d, "codex")
            d["agents"][n]["model"] = "default"
            d["agents"][n]["fallback"] = [{"agent": n, "model": "m-def"}]
        self.assertIn("不能把自己（同一个模型）当备用", errors(f))

    def test_warnings_use_real_values(self):
        with TempConfig() as cfg:
            def f(d):
                d["defaults"] = {"codex": {"model": "m1", "effort": "ultra"}}
                n = self.first(d, "codex")
                d["agents"][n]["model"] = d["agents"][n]["effort"] = "default"
                self.mach = d["agents"][n]["machine"]
            TempConfig.edit(cfg, "groups/default.json", f)
            TempConfig.edit(cfg, f"machines/{self.mach}.json",
                            lambda m: m.update(models={"codex": [{"id": "m1", "efforts": ["low", "high"]}]}))
            c = Config(ROOT, cfgdir=cfg)
            self.assertTrue(any("ultra" in w for w in c.warnings), c.warnings)


if __name__ == "__main__":
    unittest.main()
