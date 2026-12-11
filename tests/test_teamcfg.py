"""teamcfg 的单测：只用脱敏的示例配置（tests/fixtures），兼容 Python 3.9。

运行：python3 -m unittest discover -s tests -v
"""
import copy
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import teamcfg  # noqa: E402
from teamcfg import Config, ConfigError  # noqa: E402

FIX = ROOT / "tests" / "fixtures" / "basic" / "config"


def old_compose(rules, text):
    """旧版 hub 的 compose（e782bba hub 第 321–323 行），用来对照兼容模式。"""
    return f"[角色与规则：每一轮都适用]\n{rules}\n\n[本轮请求]\n{text}" if rules else text


class TempConfig:
    """把示例配置复制到临时目录，方便单测里改坏它。"""

    def __enter__(self):
        self.dir = Path(tempfile.mkdtemp())
        shutil.copytree(FIX, self.dir / "config")
        return self.dir / "config"

    def __exit__(self, *exc):
        shutil.rmtree(self.dir)

    @staticmethod
    def edit(cfgdir, rel, fn):
        p = cfgdir / rel
        d = json.loads(p.read_text(encoding="utf-8"))
        fn(d)
        p.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")


class RenderTest(unittest.TestCase):
    def test_dotted_placeholder(self):
        self.assertEqual(teamcfg.render("负责人 ${team.lead.name}", {"team": {"lead": {"name": "X"}}}), "负责人 X")

    def test_strict_missing_raises(self):
        with self.assertRaises(ConfigError) as cm:
            teamcfg.render("${a.b} ${c}", {"a": {"b": 1}})
        self.assertIn("c", str(cm.exception))

    def test_lenient_missing_fills_unknown(self):
        self.assertEqual(teamcfg.render("${a.b}|${c}", {"a": {"b": 1}}, strict=False), "1|未知")

    def test_shell_dollars_untouched(self):
        text = "运行 $HOME/x，参数 $1，子命令 $(date)，价格 $5，占位 ${a.b}"
        self.assertEqual(teamcfg.render(text, {"a": {"b": "OK"}}), "运行 $HOME/x，参数 $1，子命令 $(date)，价格 $5，占位 OK")

    def test_lenient_collects_warning(self):
        w = []
        self.assertEqual(teamcfg.render("${x.y}", {}, strict=False, warnings=w), "未知")
        self.assertEqual(len(w), 1)
        self.assertIn("x.y", w[0])

    def test_flatten_values(self):
        flat = teamcfg.flatten({"x": None, "y": True, "z": ["a", "b"], "w": []})
        self.assertEqual(flat, {"x": "未知", "y": "是", "z": "a、b", "w": "无"})


class LoadTest(unittest.TestCase):
    def test_default_group_loads(self):
        c = Config(ROOT, cfgdir=FIX)
        self.assertEqual(c.group_name, "default")
        self.assertEqual(sorted(c.agents()), ["gpu1", "mac1", "rev"])
        self.assertEqual(c.warnings, [])

    def test_explicit_group(self):
        c = Config(ROOT, group="alt", cfgdir=FIX)
        self.assertEqual(c.lead["type"], "agy")
        self.assertEqual(c.agent("gpu1")["role"], "reviewer")

    def test_missing_active_group(self):
        with TempConfig() as cfg:
            (cfg / "active_group").unlink()
            with self.assertRaises(ConfigError) as cm:
                Config(ROOT, cfgdir=cfg)
            self.assertIn("active_group", str(cm.exception))

    def test_bad_json_names_file(self):
        with TempConfig() as cfg:
            (cfg / "groups" / "default.json").write_text("{bad", encoding="utf-8")
            with self.assertRaises(ConfigError) as cm:
                Config(ROOT, cfgdir=cfg)
            self.assertIn("default.json", str(cm.exception))

    def test_unknown_agent(self):
        c = Config(ROOT, cfgdir=FIX)
        with self.assertRaises(ConfigError):
            c.agent("nope")


class ValidateTest(unittest.TestCase):
    def assert_error(self, cfg, *needles):
        with self.assertRaises(ConfigError) as cm:
            Config(ROOT, cfgdir=cfg)
        for n in needles:
            self.assertIn(n, str(cm.exception))

    def test_model_field_must_exist(self):
        with TempConfig() as cfg:
            TempConfig.edit(cfg, "groups/default.json", lambda d: d["agents"]["mac1"].pop("model"))
            self.assert_error(cfg, "agents.mac1", "model", "显式写 null")

    def test_effort_field_must_exist(self):
        with TempConfig() as cfg:
            TempConfig.edit(cfg, "groups/default.json", lambda d: d["agents"]["rev"].pop("effort"))
            self.assert_error(cfg, "agents.rev", "effort")

    def test_unsupported_param(self):
        with TempConfig() as cfg:
            def f(d):
                d["agents"]["rev"]["effort"] = "high"
            TempConfig.edit(cfg, "groups/default.json", f)
            # team.json 里 agy 支持 effort，所以这里应该通过；换一个不支持的类型参数来测
            Config(ROOT, cfgdir=cfg)
        team = json.loads((ROOT / "team.json").read_text(encoding="utf-8"))
        machines = teamcfg.load_machines(FIX)
        group = json.loads((FIX / "groups" / "default.json").read_text(encoding="utf-8"))
        team2 = copy.deepcopy(team)
        team2["agent_types"]["agy"]["params"] = ["model"]
        group["agents"]["rev"]["effort"] = "high"
        errs = teamcfg.validate_group("default", group, team2, machines)
        self.assertTrue(any("不支持参数 effort" in e for e in errs), errs)

    def test_bad_role_and_machine(self):
        with TempConfig() as cfg:
            def f(d):
                d["agents"]["gpu1"]["role"] = "boss"
                d["agents"]["mac1"]["machine"] = "ghost"
            TempConfig.edit(cfg, "groups/default.json", f)
            self.assert_error(cfg, "agents.gpu1：role", "ghost")

    def test_bad_lead_type(self):
        with TempConfig() as cfg:
            TempConfig.edit(cfg, "groups/default.json", lambda d: d["lead"].update(type="gpt"))
            self.assert_error(cfg, "lead.type")

    def test_underscore_agent_name(self):
        with TempConfig() as cfg:
            def f(d):
                d["agents"]["_meta"] = dict(d["agents"]["rev"])
            TempConfig.edit(cfg, "groups/default.json", f)
            self.assert_error(cfg, "下划线")

    def test_mounts_only_on_ssh(self):
        with TempConfig() as cfg:
            TempConfig.edit(cfg, "machines/local.json", lambda d: d.update(mounts={"x": "/y"}))
            self.assert_error(cfg, "mounts 只能写在远程")

    def test_ssh_machine_needs_hub_dir(self):
        with TempConfig() as cfg:
            TempConfig.edit(cfg, "machines/mac1.json", lambda d: d.pop("hub_dir"))
            self.assert_error(cfg, "mac1.json", "hub_dir")

    def test_type_errors_reported_not_raised(self):
        cases = [
            ("groups/default.json", lambda d: d["agents"]["gpu1"].update(max_running=True), "max_running 必须是正整数"),
            ("groups/default.json", lambda d: d["agents"]["gpu1"].update(cwd=""), "cwd 必须是非空字符串"),
            ("groups/default.json", lambda d: d["agents"]["gpu1"].update(model=""), "model 必须是非空字符串或 null"),
            ("groups/default.json", lambda d: d["agents"]["rev"].update(login_shell="yes"), "login_shell"),
            ("groups/default.json", lambda d: d.update(lead="Claude"), "lead 必须是对象"),
            ("groups/default.json", lambda d: d["agents"].update(gpu1="x"), "agents.gpu1：必须是对象"),
            ("machines/gpu1.json", lambda d: d.update(proxy="http://p"), "proxy 必须是对象"),
            ("machines/gpu1.json", lambda d: d.update(proxy={"no_proxy": "x"}), "proxy 至少要有 http 或 all"),
            ("machines/gpu1.json", lambda d: d.update(max_running_total=0), "max_running_total"),
            ("machines/gpu1.json", lambda d: d.update(init="echo hi"), "init 必须是字符串列表"),
            ("machines/gpu1.json", lambda d: d.update(has_setsid="no"), "has_setsid"),
            ("machines/gpu1.json", lambda d: d.update(home=None), "home 必须是非空字符串"),
        ]
        for rel, fn, needle in cases:
            with self.subTest(needle=needle), TempConfig() as cfg:
                TempConfig.edit(cfg, rel, fn)
                self.assert_error(cfg, needle)

    def test_machine_top_level_not_object(self):
        with TempConfig() as cfg:
            (cfg / "machines" / "gpu1.json").write_text("[1, 2]", encoding="utf-8")
            self.assert_error(cfg, "gpu1.json：顶层必须是 JSON 对象")

    def test_team_lead_types_validated(self):
        team = json.loads((ROOT / "team.json").read_text(encoding="utf-8"))
        team["lead_types"].pop("codex")
        self.assertTrue(any("lead_types.codex" in e for e in teamcfg.validate_team(team)))
        self.assertEqual(teamcfg.validate_team(json.loads((ROOT / "team.json").read_text(encoding="utf-8"))), [])

    def test_effort_mismatch_is_warning_not_error(self):
        with TempConfig() as cfg:
            TempConfig.edit(cfg, "groups/default.json", lambda d: d["agents"]["gpu1"].update(effort="max"))
            c = Config(ROOT, cfgdir=cfg)
            self.assertEqual(len(c.warnings), 1)
            self.assertIn("model-a", c.warnings[0])

    def test_effort_ultra_allowed_when_probed(self):
        with TempConfig() as cfg:
            TempConfig.edit(cfg, "groups/default.json", lambda d: d["agents"]["gpu1"].update(effort="ultra"))
            self.assertEqual(Config(ROOT, cfgdir=cfg).warnings, [])


class HostCfgTest(unittest.TestCase):
    def setUp(self):
        self.c = Config(ROOT, cfgdir=FIX)

    def test_remote_linux(self):
        h = self.c.host_cfg("gpu1")
        self.assertEqual((h["ssh"], h["shell"], h["setsid"], h["hub_dir"]), ("gpu1", "bash", True, "/data/bob/.agent-hub"))
        self.assertEqual(h["default_cwd"], "/data/bob/tmp")
        self.assertEqual(h["max_running"], 3)
        self.assertEqual(h["init"][0], "export http_proxy=http://127.0.0.1:8080 https_proxy=http://127.0.0.1:8080 "
                                       "HTTP_PROXY=http://127.0.0.1:8080 HTTPS_PROXY=http://127.0.0.1:8080")
        self.assertIn("export all_proxy=socks5://127.0.0.1:8080 ALL_PROXY=socks5://127.0.0.1:8080", h["init"])
        self.assertIn("export no_proxy=localhost,example.internal NO_PROXY=localhost,example.internal", h["init"])

    def test_remote_macos(self):
        h = self.c.host_cfg("mac1")
        self.assertFalse(h["setsid"])
        self.assertEqual(h["init"], ["[ -f ~/.zshrc ] && source ~/.zshrc >/dev/null 2>&1 || true"])

    def test_local_without_login_shell(self):
        h = self.c.host_cfg("rev")
        self.assertNotIn("ssh", h)
        self.assertNotIn("shell", h)  # 本机 agent 不写 login_shell=true 就保持用 sh

    def test_local_with_login_shell(self):
        h = Config(ROOT, group="alt", cfgdir=FIX).host_cfg("rev")
        self.assertEqual(h["shell"], "bash")

    def test_role_defaults(self):
        d = self.c.role_defaults("gpu1")
        self.assertEqual((d["model"], d["effort"], d["sandbox"], d["approval"]), ("model-a", "high", "workspace-write", "never"))
        self.assertTrue(d["rules_path"].endswith("templates/roles/executor.md"))
        r = self.c.role_defaults("rev")
        self.assertEqual((r["model"], r["effort"], r["mode"]), (None, None, "plan"))
        a = Config(ROOT, group="alt", cfgdir=FIX).role_defaults("gpu1")
        self.assertEqual(a["sandbox"], "read-only")  # 同一台机器在另一套 group 里是审核员


class ComposeTest(unittest.TestCase):
    def setUp(self):
        self.c = Config(ROOT, cfgdir=FIX)

    def test_legacy_identical_to_old_hub(self):
        for rules in (None, "", "规则 A"):
            self.assertEqual(teamcfg.compose_prompt(None, rules, "做事"), old_compose(rules, "做事"))

    def test_blocks_order(self):
        p = teamcfg.compose_prompt(self.c.compose_blocks("gpu1", strict=True), None, "做事")
        heads = [h for h in ("[角色与规则：每一轮都适用]", "[团队]", "[你的运行环境]", "[本轮请求]")]
        idx = [p.index(h) for h in heads]
        self.assertEqual(idx, sorted(idx))
        self.assertIn("你的角色：执行者", p)
        self.assertIn("负责人 Claude", p)

    def test_no_env_drops_team_and_env(self):
        p = teamcfg.compose_prompt(self.c.compose_blocks("gpu1"), None, "做事", no_env=True)
        self.assertNotIn("\n[团队]\n", p)
        self.assertNotIn("\n[你的运行环境]\n", p)

    def test_rules_override_keeps_env(self):
        p = teamcfg.compose_prompt(self.c.compose_blocks("gpu1"), "自定义规则", "做事")
        self.assertIn("自定义规则", p)
        self.assertNotIn("你的角色：执行者", p)
        self.assertIn("[你的运行环境]", p)

    def test_env_content(self):
        env = self.c.compose_blocks("mac1", strict=True)["env"]
        self.assertIn("Python：3.9", env)
        self.assertIn("缺少的命令：timeout、setsid", env)
        self.assertIn("直连", env)
        env = self.c.compose_blocks("gpu1", strict=True)["env"]
        self.assertIn("http://127.0.0.1:8080", env)
        self.assertIn("外网出口需要在美国", env)

    def test_proxy_all_only(self):
        with TempConfig() as cfg:
            TempConfig.edit(cfg, "machines/gpu1.json", lambda d: d.update(proxy={"all": "socks5://127.0.0.1:9"}))
            c = Config(ROOT, cfgdir=cfg)
            env = c.compose_blocks("gpu1", strict=True)["env"]
            self.assertIn("socks5://127.0.0.1:9", env)
            self.assertNotIn("None", env)
            self.assertNotIn("None", teamcfg.servers_table(c))

    def test_mount_paths_normalized(self):
        with TempConfig() as cfg:
            home = str(Path.home())
            TempConfig.edit(cfg, "machines/gpu1.json", lambda d: d.update(mounts={"~/work/a/": "/r/a", home + "/work/b": "/r/b"}))
            c = Config(ROOT, cfgdir=cfg)
            env = c.compose_blocks("rev", strict=True)["env"]
            self.assertIn("`~/work/a`", env)
            self.assertIn("`~/work/b`", env)
            self.assertNotIn("~//", env)
            self.assertNotIn("~/~", env)

    def test_unknown_shell_gets_lc(self):
        with TempConfig() as cfg:
            TempConfig.edit(cfg, "machines/gpu1.json", lambda d: (d.update(shell="ksh"), d["route"].pop("shell_cmd")))
            c = Config(ROOT, cfgdir=cfg)
            d = teamcfg.hook_route_config(c, "/x/hub")
            self.assertEqual([x["shell"] for x in d["servers"] if x["host"] == "gpu1"], ["ksh -lc"])
            self.assertIn("`ksh -lc`", teamcfg.servers_table(c))

    def test_mount_rule_only_for_local_agents(self):
        local = self.c.compose_blocks("rev", strict=True)["env"]
        self.assertIn("~/work/gpu1", local)
        self.assertIn("~/work/mac1", local)
        self.assertNotIn("挂载", self.c.compose_blocks("gpu1", strict=True)["env"])

    def test_team_block(self):
        t = self.c.compose_blocks("rev", strict=True)["team"]
        self.assertIn("审核员：rev（local）", t)
        self.assertIn("执行者：gpu1（gpu1）、mac1（mac1）", t)

    def test_all_templates_resolve_strictly(self):
        for g in ("default", "alt"):
            c = Config(ROOT, group=g, cfgdir=FIX)
            for n in c.agents():
                c.compose_blocks(n, strict=True)  # 不抛异常就说明没有缺字段


class LeadTest(unittest.TestCase):
    def test_claude_code_lead(self):
        c = Config(ROOT, cfgdir=FIX)
        text = teamcfg.render_lead(c, "/home/alice/agent-hub/hub", "/home/alice/.agent-hub/hooks/vy_remote.py")
        self.assertIn("# Claude 的身份：项目负责人", text)
        self.assertIn("## Claude Code 专用约定", text)
        self.assertIn("| `gpu1` | gpu1 | codex | executor | model-a | high | 3 |", text)
        self.assertIn("给 gpu1 的放 `~/work/gpu1-tmp/`", text)
        self.assertIn("**没有 `timeout`、`setsid`**", text)
        self.assertNotIn("${", text)

    def test_agy_lead(self):
        c = Config(ROOT, group="alt", cfgdir=FIX)
        text = teamcfg.render_lead(c, "/x/hub", "/x/hook.py")
        self.assertIn("# Gemini 的身份：项目负责人", text)
        self.assertIn("## agy 专用约定（实验性）", text)
        self.assertNotIn("${", text)

    def test_codex_lead(self):
        with TempConfig() as cfg:
            TempConfig.edit(cfg, "groups/default.json", lambda d: d["lead"].update(type="codex", name="Codex"))
            text = teamcfg.render_lead(Config(ROOT, cfgdir=cfg), "/x/hub", "/x/hook.py")
            self.assertIn("## codex 专用约定（实验性）", text)
            self.assertIn("没有 hook 强制执行", text)
            self.assertIn("绝不用 `BatchMode=yes`", text)
            self.assertNotIn("${", text)

    def test_routing_omitted_without_mounts(self):
        with TempConfig() as cfg:
            for m in ("gpu1", "mac1"):
                TempConfig.edit(cfg, f"machines/{m}.json", lambda d: d.update(mounts={}))
            c = Config(ROOT, cfgdir=cfg)
            text = teamcfg.render_lead(c, "/x/hub", "/x/hook.py")
            self.assertNotIn("PreToolUse", text)
            self.assertNotIn("#local", text)
            self.assertNotIn("挂载目录里的代码", teamcfg.servers_table(c))
            self.assertIn("绝不用 `BatchMode=yes`", text)

    def test_routing_included_with_mounts(self):
        text = teamcfg.render_lead(Config(ROOT, cfgdir=FIX), "/x/hub", "/x/hook.py")
        self.assertIn("PreToolUse hook `/x/hook.py`", text)
        self.assertIn("**hub 命令必须以 `/x/hub` 开头**", text)
        self.assertEqual(text.count("需要大量阅读、搜索或分析代码时"), 1)

    def test_no_remote_machines(self):
        with TempConfig() as cfg:
            for m in ("gpu1", "mac1"):
                (cfg / "machines" / f"{m}.json").unlink()
            TempConfig.edit(cfg, "groups/default.json",
                            lambda d: d.update(agents={"rev": d["agents"]["rev"]}))
            c = Config(ROOT, cfgdir=cfg)
            self.assertIn("没有远程服务器", teamcfg.servers_table(c))


class PathTest(unittest.TestCase):
    def test_norm_local(self):
        home = str(Path.home())
        for raw, want in (("work/x", "work/x"), ("~/work/x/", "work/x"), (home + "/work/x", "work/x"),
                          ("/mnt/data/", "/mnt/data")):
            self.assertEqual(teamcfg.norm_local(raw), want)
        self.assertEqual(teamcfg.show_local("/mnt/data"), "/mnt/data")
        self.assertEqual(teamcfg.show_local("~/w/"), "~/w")


class TildeTest(unittest.TestCase):
    def test_tilde(self):
        home = str(Path.home())
        self.assertEqual(teamcfg.tilde(home + "/a/b"), "~/a/b")
        self.assertEqual(teamcfg.tilde("/elsewhere"), "/elsewhere")
        self.assertEqual(teamcfg.tilde(home + "x/y"), home + "x/y")


if __name__ == "__main__":
    unittest.main()


class FallbackConfigTest(unittest.TestCase):
    """fallback 字段：同机器、不引用自己、不重复；对象写法用来同一 agent 换模型。"""

    def add_gpu_agy(self, d, **extra):
        d["agents"]["gpu1-agy"] = dict({"machine": "gpu1", "type": "agy", "role": "reviewer", "model": None,
                                         "effort": None, "max_running": 1, "cwd": "/data/bob/tmp"}, **extra)

    def check(self, edit, *needles):
        with TempConfig() as cfg:
            TempConfig.edit(cfg, "groups/default.json", edit)
            if not needles:
                return Config(ROOT, cfgdir=cfg)
            with self.assertRaises(ConfigError) as cm:
                Config(ROOT, cfgdir=cfg)
            for n in needles:
                self.assertIn(n, str(cm.exception))

    def test_mutual_fallback_same_machine_ok(self):
        def f(d):
            self.add_gpu_agy(d, fallback=["gpu1"])
            d["agents"]["gpu1"]["fallback"] = ["gpu1-agy"]
        cfg = self.check(f)
        self.assertEqual(teamcfg.fallback_entries(cfg.agents()["gpu1"]), [{"agent": "gpu1-agy", "model": None}])
        self.assertIn("`gpu1-agy`", teamcfg.agents_table(cfg))

    def test_other_machine_rejected(self):
        self.check(lambda d: d["agents"]["gpu1"].__setitem__("fallback", ["mac1"]),
                   "agents.gpu1：fallback[0]", "不在同一台机器上")

    def test_unknown_agent_rejected(self):
        self.check(lambda d: d["agents"]["gpu1"].__setitem__("fallback", ["nope"]), "'nope' 不在这个 group 里")

    def test_self_rejected(self):
        self.check(lambda d: d["agents"]["gpu1"].__setitem__("fallback", ["gpu1"]), "不能把自己")

    def test_self_same_model_object_rejected(self):
        self.check(lambda d: d["agents"]["gpu1"].__setitem__("fallback", [{"agent": "gpu1", "model": "model-a"}]),
                   "不能把自己")

    def test_self_other_model_ok(self):
        def f(d):
            d["agents"]["rev"]["fallback"] = [{"agent": "rev", "model": "claude-x"}]
        cfg = self.check(f)
        self.assertEqual(teamcfg.fallback_entries(cfg.agents()["rev"]), [{"agent": "rev", "model": "claude-x"}])
        self.assertIn("`rev`（claude-x）", teamcfg.agents_table(cfg))

    def test_duplicate_rejected(self):
        def f(d):
            self.add_gpu_agy(d)
            d["agents"]["gpu1"]["fallback"] = ["gpu1-agy", "gpu1-agy"]
        self.check(f, "fallback[1]：和前面的条目重复")

    def test_object_needs_model_and_known_keys(self):
        def f(d):
            self.add_gpu_agy(d)
            d["agents"]["gpu1"]["fallback"] = [{"agent": "gpu1-agy"}, {"agent": "gpu1-agy", "model": "m", "x": 1}]
        self.check(f, "fallback[0]：对象写法必须有非空的 model", "fallback[1]：未知字段 x")

    def test_wrong_types(self):
        self.check(lambda d: d["agents"]["gpu1"].__setitem__("fallback", "gpu1-agy"), "fallback 必须是列表")
        self.check(lambda d: d["agents"]["gpu1"].__setitem__("fallback", [3]), "fallback[0]：必须是 agent 名")

    def test_no_fallback_column_says_none(self):
        cfg = self.check(lambda d: None)
        self.assertIn("| 备用 |", teamcfg.agents_table(cfg))
        self.assertIn("| 无 |", teamcfg.agents_table(cfg))


class QuotaThresholdTest(unittest.TestCase):
    def test_default_and_explicit(self):
        self.assertEqual(teamcfg.quota_threshold({}), 5)
        self.assertEqual(teamcfg.quota_threshold({"quota_threshold_percent": None}), 5)
        self.assertEqual(teamcfg.quota_threshold({"quota_threshold_percent": 0}), 0)
        self.assertEqual(teamcfg.quota_threshold({"quota_threshold_percent": 12.5}), 12.5)

    def test_validation(self):
        base = {"connection": "local", "os": "linux", "home": "/h", "shell": "bash", "python": "3.10"}
        for bad in (-1, 101, "5", True):
            errs = teamcfg.validate_machine("m", dict(base, quota_threshold_percent=bad))
            self.assertTrue(any("quota_threshold_percent" in e for e in errs), bad)
        self.assertEqual(teamcfg.validate_machine("m", dict(base, quota_threshold_percent=5)), [])


class FallbackConfigMoreTest(FallbackConfigTest):
    """边界情况：不支持 model 的类型、空列表/null、None 与显式同模型判重、type 畸形不抛异常。"""

    def test_empty_and_null_ok(self):
        self.check(lambda d: d["agents"]["gpu1"].__setitem__("fallback", []))
        self.check(lambda d: d["agents"]["gpu1"].__setitem__("fallback", None))

    def test_type_without_model_param(self):
        def f(d):
            self.add_gpu_agy(d)
            d["agents"]["gpu1"]["fallback"] = [{"agent": "gpu1-agy", "model": "m"}]
        with TempConfig() as cfg:
            TempConfig.edit(cfg, "groups/default.json", f)
            team = json.loads((ROOT / "team.json").read_text(encoding="utf-8"))
            team["agent_types"]["agy"]["params"] = ["effort"]
            errs = teamcfg._validate_fallback("at", "gpu1", json.loads((cfg / "groups/default.json").read_text())
                                              ["agents"]["gpu1"],
                                              json.loads((cfg / "groups/default.json").read_text())["agents"],
                                              team["agent_types"])
            self.assertTrue(any("不支持参数 model" in e for e in errs), errs)

    def test_none_equals_configured_model_duplicate(self):
        def f(d):
            self.add_gpu_agy(d)
            d["agents"]["gpu1-agy"]["model"] = "m1"
            d["agents"]["gpu1"]["fallback"] = ["gpu1-agy", {"agent": "gpu1-agy", "model": "m1"}]
        self.check(f, "fallback[1]：和前面的条目重复")

        def g(d):
            self.add_gpu_agy(d)
            d["agents"]["gpu1"]["fallback"] = ["gpu1-agy", {"agent": "gpu1-agy", "model": "m1"}]
        self.check(g)  # 目标没配 model：两条指向不同模型，合法

    def test_malformed_target_type_no_exception(self):
        agents = {"a": {"machine": "x", "model": None}, "b": {"machine": "x", "type": ["bad"]}}
        errs = teamcfg._validate_fallback("at", "a", {"machine": "x", "fallback": [{"agent": "b", "model": "m"}]},
                                          agents, {"agy": {"params": ["model"]}})
        self.assertTrue(any("不支持参数 model" in e for e in errs), errs)


class QuotaThresholdBoundsTest(unittest.TestCase):
    def test_bounds_ok(self):
        base = {"connection": "local", "os": "linux", "home": "/h", "shell": "bash", "python": "3.10"}
        for ok in (0, 100, None):
            self.assertEqual(teamcfg.validate_machine("m", dict(base, quota_threshold_percent=ok)), [], ok)
