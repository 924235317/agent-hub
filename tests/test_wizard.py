"""安装向导和探测（C4b）的测试：ssh、本机探测和用户输入都是假的，全部在 --root 临时目录里跑。"""
import contextlib
import io
import argparse
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import teamcfg  # noqa: E402
import wizard  # noqa: E402
from test_install import FAKE_HOME, FIX, inst  # noqa: E402

CODEX_MODELS = {"models": [{"slug": "model-a", "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"},
                                                                               {"effort": "ultra"}]},
                           {"slug": "model-b", "supported_reasoning_levels": []}]}
AGY_MODELS = "Fetching available models...\ng-neon-high\tG Neon (High)\ng-plain\tG Plain\n"


def b64(s):
    return base64.b64encode(s.encode()).decode()


def probe_out(uname="Linux", home="/data/bob", user="bob", shell="bash", python="3.10", timeout=1, setsid=1,
              codex=True, codex_login=1, agy=False, agy_login=1, role_files=(), banner="Welcome!\nLast login: x\n"):
    lines = [banner + wizard.BEGIN, f"uname={uname}", f"home={home}", f"user={user}", f"shell={shell}",
             f"python={python}", f"has_timeout={timeout}", f"has_setsid={setsid}",
             f"codex_path={'/usr/bin/codex' if codex else ''}", f"agy_path={'/usr/bin/agy' if agy else ''}"]
    if codex:
        lines += ["codex_version=codex-cli 0.173.0", f"codex_login={codex_login}",
                  f"codex_models={b64(json.dumps(CODEX_MODELS))}"]
    if agy:
        lines += ["agy_version=1.5.26", f"agy_login={agy_login}", f"agy_models={b64(AGY_MODELS)}"]
    lines += [f"role_file={f}" for f in role_files]
    return "\n".join(lines + [wizard.END, "bye"]) + "\n"


class FakeRunner:
    def __init__(self, local=None, remote=None, reachable=None):
        self.local_out = local or probe_out(home=FAKE_HOME, user="alice", codex=False, agy=True)
        self.remote = remote or {}
        self.reachable = reachable or {}
        self.scripts = []

    def local(self, script, timeout=120):
        self.scripts.append(("local", script))
        return 0, self.local_out, ""

    def ssh(self, alias, script, timeout=120):
        self.scripts.append((alias, script))
        out = self.remote.get(alias)
        return (0, out, "") if out is not None else (255, "", "ssh: connect to host failed")

    def ssh_ok(self, alias):
        ok = self.reachable.get(alias, alias in self.remote)
        return ok, "" if ok else "Connection refused"


class ScriptedInput:
    """按顺序给出答案；记下每个问题，答案用完就报错（方便看卡在哪一问）。"""

    def __init__(self, answers):
        self.answers, self.prompts = list(answers), []

    def __call__(self, prompt):
        self.prompts.append(prompt)
        if not self.answers:
            raise AssertionError("答案用完了，最后几个问题：\n" + "\n".join(self.prompts[-5:]))
        return self.answers.pop(0)


class WizardEnv(unittest.TestCase):
    def setUp(self):
        self.r = Path(tempfile.mkdtemp(prefix="wizt-"))
        shutil.copytree(FIX, self.cfg_real())
        self._home = os.environ.get("HOME")
        os.environ["HOME"] = FAKE_HOME
        self.out = []

    def tearDown(self):
        os.environ["HOME"] = self._home
        shutil.rmtree(self.r, ignore_errors=True)

    def cfg_real(self, *parts):
        return self.r / (ROOT / "config").relative_to("/") / Path(*parts)

    def make(self, answers=(), yes=False, runner=None, group=None, dry_run=False):
        # 写文件的确认由 Installer 自动通过（yes=True）；向导的提问走 ScriptedInput（Asker 自己的 yes）
        a = argparse.Namespace(root=str(self.r), yes=True, dry_run=dry_run, group=group, allow_nested_cwd=False)
        self.inst = inst.Installer(a)
        self.input = ScriptedInput(answers)
        self.runner = runner or FakeRunner()
        asker = wizard.Asker(yes=yes, input_fn=self.input, out=self.out.append)
        return wizard.Wizard(self.inst, asker=asker, runner=self.runner)

    def machine(self, name):
        return json.loads(self.cfg_real("machines", f"{name}.json").read_text(encoding="utf-8"))

    def group(self, name):
        return json.loads(self.cfg_real("groups", f"{name}.json").read_text(encoding="utf-8"))

    def edit(self, rel, fn):
        p = self.cfg_real(rel)
        d = json.loads(p.read_text(encoding="utf-8"))
        fn(d)
        p.write_text(json.dumps(d), encoding="utf-8")


# ---------------------------------------------------------------- 纯函数
class ProbeParsingTest(unittest.TestCase):
    def test_script_is_posix_and_has_proxy(self):
        s = wizard.probe_script({"http": "http://p:1", "all": "socks5://p:2"})
        self.assertIn("export http_proxy=http://p:1", s)
        self.assertIn("all_proxy=socks5://p:2", s)
        self.assertLess(s.index("http_proxy"), s.index(wizard.BEGIN), "代理要在拉模型列表之前设好")
        for sh in ("sh", "dash", "bash", "zsh"):
            if shutil.which(sh):
                r = subprocess.run([sh, "-n"], input=s, capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, f"{sh} -n: {r.stderr}")

    def test_script_runs_with_sh(self):
        """真的用 sh 跑一遍（不登录、去掉 codex/agy，避免联网），确认输出能解析。"""
        s = wizard.probe_script(None)
        env = {"PATH": "/usr/bin:/bin", "HOME": "/tmp", "SHELL": "/bin/bash"}
        r = subprocess.run(["sh", "-s"], input=s, capture_output=True, text=True, env=env, timeout=30)
        kv = wizard.parse_probe(r.stdout)
        self.assertIsNotNone(kv, r.stdout + r.stderr)
        self.assertEqual(kv["home"], "/tmp")
        self.assertEqual(kv["shell"], "bash")
        self.assertRegex(kv["python"], r"^3\.\d+$")
        self.assertIn(kv["has_timeout"], ("0", "1"))

    def test_parse_probe_ignores_banner(self):
        kv = wizard.parse_probe(probe_out(banner="x=1\nMOTD home=/evil\n", role_files=[".codex/AGENTS.md"]))
        self.assertEqual(kv["home"], "/data/bob")
        self.assertNotIn("x", kv)
        self.assertEqual(kv["role_files"], [".codex/AGENTS.md"])
        self.assertIsNone(wizard.parse_probe("no markers here"))
        self.assertIsNone(wizard.parse_probe(wizard.BEGIN + "\nhome=/x\n"))  # 截断

    def test_parse_models(self):
        self.assertEqual(wizard.parse_codex_models(json.dumps(CODEX_MODELS)),
                         [{"id": "model-a", "efforts": ["low", "high", "ultra"]}, {"id": "model-b", "efforts": None}])
        self.assertIsNone(wizard.parse_codex_models("not json"))
        self.assertEqual([m["id"] for m in wizard.parse_agy_models(AGY_MODELS)], ["g-neon-high", "g-plain"])
        self.assertIsNone(wizard.parse_agy_models("Fetching available models...\n"))

    def test_build_machine_keeps_user_fields(self):
        old = {"connection": "ssh", "ssh": "gpu1", "proxy": {"http": "x"}, "mounts": {"work/a": "/r/a"},
               "route": {"tmp": "work/a"}, "init": ["echo hi"], "notes": ["n"], "max_running_total": 3,
               "hub_dir": "/custom/hub", "models": {"agy": [{"id": "keep"}]}}
        kv = wizard.parse_probe(probe_out())
        m = wizard.build_machine(kv, "ssh", "gpu1", old, {"http": "y"})
        self.assertEqual((m["mounts"], m["route"], m["init"], m["notes"], m["max_running_total"], m["hub_dir"]),
                         (old["mounts"], old["route"], old["init"], old["notes"], 3, "/custom/hub"))
        self.assertEqual(m["proxy"], {"http": "y"})
        self.assertEqual(m["models"]["agy"], [{"id": "keep"}], "这次没探测到的类型保留上次的模型列表")
        self.assertEqual(m["models"]["codex"][0]["id"], "model-a")
        self.assertEqual((m["os"], m["python"], m["has_timeout"], m["has_setsid"]), ("linux", "3.10", True, True))
        self.assertEqual(m["detected"]["codex"]["login"], True)
        self.assertEqual(teamcfg.validate_machine("gpu1", m), [])

    def test_build_new_mac(self):
        kv = wizard.parse_probe(probe_out(uname="Darwin", home="/Users/carol", shell="zsh", python="", timeout=0,
                                          setsid=0))
        m = wizard.build_machine(kv, "ssh", "mac1", None, None)
        self.assertEqual((m["os"], m["python"], m["has_timeout"], m["hub_dir"]), ("macos", None, False, "/Users/carol/.agent-hub"))
        self.assertEqual(teamcfg.validate_machine("mac1", m), [])

    def test_login_hint(self):
        h = wizard.login_hint("mac1", {"connection": "ssh", "ssh": "mac1", "os": "macos"}, "agy")
        self.assertIn("真正的终端", h)
        self.assertIn("codex login", wizard.login_hint("local", {"connection": "local"}, "codex"))

    def test_check_pong(self):
        m = {"python": "3.10", "proxy": {"http": "x"}}
        row = wizard.check_pong({"note": ""}, "PONG executor 3.10 proxy", "executor", m)
        self.assertEqual((row["result"], row["role"], row["python"], row["proxy"]), ("PONG", "对", "对", "对"))
        row = wizard.check_pong({"note": ""}, "`PONG` reviewer 3.9 direct", "executor", m)
        self.assertTrue(row["role"].startswith("不对") and row["python"].startswith("不对") and row["proxy"].startswith("不对"))
        row = wizard.check_pong({"note": "", "result": "失败"}, "I cannot do that", "executor", m)
        self.assertEqual(row["result"], "失败")
        self.assertIn("I cannot", row["note"])


# ---------------------------------------------------------------- 探测步骤
class ProbeStepTest(WizardEnv):
    def test_only_probe_updates_probed_fields(self):
        runner = FakeRunner(remote={"gpu1": probe_out(python="3.12"),
                                    "mac1": probe_out(uname="Darwin", home="/Users/carol", user="carol", shell="zsh",
                                                      python="3.9", timeout=0, setsid=0, codex=True, codex_login=0,
                                                      agy=True, agy_login=0)})
        w = self.make(yes=True, runner=runner)
        before = self.machine("gpu1")
        w.step_probe()
        g = self.machine("gpu1")
        self.assertEqual(g["python"], "3.12")
        self.assertEqual((g["mounts"], g["route"], g["proxy"]), (before["mounts"], before["route"], before["proxy"]))
        self.assertTrue(any("mac1" in x and "真正的终端" in x for x in w.warnings))
        self.assertTrue(any("mac1" in x and "codex login" in x for x in w.warnings))
        gpu1_script = [s for a, s in runner.scripts if a == "gpu1"][0]
        self.assertIn("export http_proxy=http://127.0.0.1:8080", gpu1_script, "远程探测要带上这台机器的代理")
        self.assertEqual(len(list(self.cfg_real("machines").glob("gpu1.json.bak-*"))), 1)

    def test_unreachable_machine_kept(self):
        before = self.cfg_real("machines", "mac1.json").read_text(encoding="utf-8")
        w = self.make(yes=True, runner=FakeRunner(remote={"gpu1": probe_out()}))
        w.step_probe()
        self.assertEqual(self.cfg_real("machines", "mac1.json").read_text(encoding="utf-8"), before)
        self.assertTrue(any("mac1 探测失败" in x and "其他机器照常继续" in x for x in w.warnings))

    def test_role_file_noted(self, ):
        w = self.make(yes=True, runner=FakeRunner(remote={"gpu1": probe_out(role_files=[".codex/AGENTS.md"]),
                                                          "mac1": probe_out()}))
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            w.step_probe()
        self.assertIn("~/.codex/AGENTS.md 里有角色描述", buf.getvalue())

    def test_dry_run_writes_nothing(self):
        before = {p.name: p.read_text(encoding="utf-8") for p in self.cfg_real("machines").glob("*.json")}
        w = self.make(yes=True, dry_run=True, runner=FakeRunner(remote={"gpu1": probe_out(python="3.12"),
                                                                        "mac1": probe_out()}))
        w.step_probe()
        after = {p.name: p.read_text(encoding="utf-8") for p in self.cfg_real("machines").glob("*.json")}
        self.assertEqual(before, after)


class MachinesStepTest(WizardEnv):
    def test_interactive_register(self):
        runner = FakeRunner(remote={"gpu1": probe_out(), "newbox": probe_out(home="/home/nb", user="nb")})
        answers = ["2",          # 部署方式：有远程
                   "",           # 本机走代理？否（默认）
                   "", "", "", "", "",  # 重新探测 gpu1：是；走代理：是；沿用 http、all、no_proxy
                   "",           # gpu1 修改挂载？否
                   "n",          # 重新探测 mac1：否
                   "y", "newbox", "",  # 添加新机器：别名、名字
                   "",           # newbox 走代理？否（默认）
                   "",           # 设置挂载？是
                   "work/newbox/", "/srv/nb/", "work/nb-tmp", "/srv/tmp", "",  # 两个挂载，结束
                   "2",          # 临时代码目录选第二个
                   r"^\s*import\s+nbpkg\b",  # import 规则
                   "n"]          # 不再添加
        w = self.make(answers, runner=runner)
        w.step_machines()
        self.assertEqual(self.input.answers, [], self.input.prompts)
        nb = self.machine("newbox")
        self.assertEqual(nb["ssh"], "newbox")
        self.assertEqual(nb["mounts"], {"work/newbox": "/srv/nb", "work/nb-tmp": "/srv/tmp"})
        self.assertEqual(nb["route"]["tmp"], "work/nb-tmp")
        self.assertEqual(nb["route"]["shell_cmd"], "bash -lc")
        self.assertIsNone(self.machine("local")["proxy"])
        route = teamcfg.hook_route_config(teamcfg.Config(ROOT, cfgdir=self.cfg_real()), "/x/hub")
        self.assertIn("newbox", [s["host"] for s in route["servers"]])

    def test_local_only(self):
        w = self.make(["1", "y", "http://127.0.0.1:9", "", ""])
        w.step_machines()
        self.assertEqual(self.machine("local")["proxy"], {"http": "http://127.0.0.1:9", "no_proxy": "localhost,127.0.0.1"})
        self.assertIn("agy", self.machine("local")["detected"])

    def test_unreachable_new_machine(self):
        w = self.make(["2", "", "n", "n", "y", "ghost", "", "n"], runner=FakeRunner())
        w.step_machines()
        self.assertFalse(self.cfg_real("machines", "ghost.json").exists())
        self.assertTrue(any("连不上 ghost" in x for x in w.warnings))


# ---------------------------------------------------------------- group 步骤
class GroupStepTest(WizardEnv):
    def setUp(self):
        super().setUp()
        self.edit("machines/gpu1.json", lambda d: d.update(detected={"codex": {"path": "/usr/bin/codex", "login": True}}))
        self.edit("machines/local.json", lambda d: d.update(detected={"agy": {"path": "/usr/bin/agy", "login": False}},
                                                            models={"agy": [{"id": "g-neon-high", "efforts": None}]}))

    def test_yes_keeps_existing_group(self):
        before = self.cfg_real("groups", "default.json").read_text(encoding="utf-8")
        w = self.make(yes=True)
        self.assertEqual(w.step_group(), "default")
        self.assertEqual(json.loads(self.cfg_real("groups", "default.json").read_text(encoding="utf-8")), json.loads(before))
        self.assertEqual(self.cfg_real("active_group").read_text(encoding="utf-8"), "default\n")

    def test_yes_without_group_errors(self):
        self.cfg_real("active_group").unlink()
        with self.assertRaises(wizard.WizardError):
            self.make(yes=True).step_group()

    def test_new_group_interactive(self):
        # 依次：新建 group g3；负责人 claude-code、名字默认、工作目录；
        # gpu1：加入、执行者、model-a、effort 第 4 项（探测到 low/medium/high/ultra，选 ultra）、并发默认、派活目录默认；
        # 本机 agy：加入、审核员、模型 g-neon-high、effort 第 6 项（null）、并发默认、派活目录默认、不用登录 shell；
        # 最后不切换 active_group
        answers = ["3", "g3", "1", "", "/home/alice/w3", "",  # 最后的 "" 是备用负责人：不设
                   "", "", "", "4", "", "",
                   "y", "", "", "6", "", "", "",  # 本机 agy 没登录，默认不加入，要明确答 y
                   "n"]                      # 不切换 active_group
        w = self.make(answers)
        self.assertEqual(w.step_group(), "g3")
        self.assertEqual(self.input.answers, [], self.input.prompts)
        g = self.group("g3")
        self.assertEqual(g["lead"], {"type": "claude-code", "name": "Claude", "workdir": "/home/alice/w3"})
        self.assertEqual(g["agents"]["gpu1"], {"machine": "gpu1", "type": "codex", "role": "executor", "model": "model-a",
                                               "effort": "ultra", "max_running": 2,
                                               "cwd": "/data/bob/.agent-hub/work/gpu1"})
        self.assertEqual(g["agents"]["agy"], {"machine": "local", "type": "agy", "role": "reviewer",
                                              "model": "g-neon-high", "effort": None, "max_running": 2,
                                              "cwd": "~/.agent-hub/work/agy", "login_shell": False})
        self.assertEqual(self.cfg_real("active_group").read_text(encoding="utf-8"), "default\n")
        self.assertTrue(any("本机 上的 agy 没有登录" in x for x in w.warnings))


    def test_group_flag_does_not_switch(self):
        w = self.make(yes=True, group="alt")
        w.step_group()
        self.assertEqual(self.cfg_real("active_group").read_text(encoding="utf-8"), "default\n")

    def test_same_type_reviewer_warning(self):
        self.edit("groups/default.json", lambda d: d["lead"].update(type="agy", name="Agy"))
        w = self.make(yes=True)
        w.step_group()
        self.assertTrue(any("同一种 agent（agy）又当审核员" in x for x in w.warnings))

    def test_invalid_result_not_written(self):
        self.edit("groups/default.json", lambda d: d["agents"]["gpu1"].update(machine="ghost"))
        before = self.cfg_real("groups", "default.json").read_text(encoding="utf-8")
        with self.assertRaises(wizard.WizardError):
            self.make(yes=True).step_group()
        self.assertEqual(self.cfg_real("groups", "default.json").read_text(encoding="utf-8"), before)


class InstallerIntegrationTest(WizardEnv):
    def test_full_yes_run_with_fake_runner(self):
        runner = FakeRunner(remote={"gpu1": probe_out(), "mac1": probe_out(uname="Darwin", home="/Users/carol",
                                                                            shell="zsh", python="3.9")})
        w = self.make(yes=True, runner=runner)
        self.inst.run(None, wiz=w)
        lead = (self.r / "home/alice/proj/CLAUDE.md").read_text(encoding="utf-8")
        self.assertIn(inst.MARK_BEGIN, lead)
        self.assertTrue((self.r / "home/alice/.agent-hub/hooks/vy_remote.json").exists())
        self.assertTrue((self.r / "home/alice/.claude/settings.json").exists())

    def test_selftest_skipped_under_root(self):
        w = self.make(yes=True)
        self.assertEqual(w.step_selftest(teamcfg.Config(ROOT, cfgdir=self.cfg_real())), [])


# ---------------------------------------------------------------- 第 1 轮审核补的测试
class ReviewFixTest(WizardEnv):
    def test_clear_proxy(self):
        self.edit("machines/local.json", lambda d: d.update(proxy={"http": "http://p:1", "all": "socks5://p:2"}))
        w = self.make(["n"])
        self.assertIsNone(w.ask_proxy("本机", self.machine("local")["proxy"]))
        w = self.make(["", "", "-", ""])  # 走代理、http 沿用、all 清空、no_proxy 默认
        self.assertEqual(w.ask_proxy("本机", self.machine("local")["proxy"]),
                         {"http": "http://p:1", "no_proxy": "localhost,127.0.0.1"})

    def test_yes_keeps_all_only_proxy(self):
        w = self.make(yes=True)
        self.assertEqual(w.ask_proxy("x", {"all": "socks5://p:2"}), {"all": "socks5://p:2"})

    def test_lead_switch_name_default(self):
        g = {"lead": {"type": "claude-code", "name": "Claude", "workdir": "/w"}, "agents": {}}
        self.make(["codex", "", "", ""]).ask_lead(g)
        self.assertEqual(g["lead"]["name"], "Codex")
        g = {"lead": {"type": "claude-code", "name": "Ann", "workdir": "/w"}, "agents": {}}
        self.make(["", "", "", ""]).ask_lead(g)
        self.assertEqual(g["lead"]["name"], "Ann")

    def test_missing_machine_agent_removed(self):
        g = {"lead": {"type": "claude-code", "name": "C", "workdir": "/w"},
             "agents": {"x": {"machine": "ghost", "type": "codex", "role": "executor"}}}
        w = self.make(["y"] + ["n"] * 10)
        w.ask_agents(g, {})
        self.assertNotIn("x", g["agents"])

    def test_parse_probe_markers_by_line(self):
        out = "motd mentions " + wizard.END + "\n" + wizard.BEGIN + "\nhome=/x\n"
        self.assertIsNone(wizard.parse_probe(out), "横幅里提到 END、真正的输出被截断：算失败")
        out = wizard.END + "\n" + wizard.BEGIN + "\nhome=/x\n role_file = .codex/AGENTS.md \n" + wizard.END + "\n"
        self.assertEqual(wizard.parse_probe(out), {"home": "/x", "role_files": [".codex/AGENTS.md"]})

    def test_agy_login_needs_models(self):
        kv = wizard.parse_probe(probe_out(codex=False, agy=True).replace(
            "agy_models=" + b64(AGY_MODELS), "agy_models=" + b64("Fetching available models...\n")))
        self.assertFalse(wizard.build_machine(kv, "local", None, None, None)["detected"]["agy"]["login"])

    def test_hub_dir_null_filled(self):
        m = wizard.build_machine(wizard.parse_probe(probe_out()), "ssh", "h", {"hub_dir": None}, None)
        self.assertEqual(m["hub_dir"], "/data/bob/.agent-hub")

    def test_probe_script_has_step_timeout(self):
        s = wizard.probe_script(None)
        self.assertIn("_t codex login status", s)
        self.assertIn("_t agy models", s)
        self.assertNotIn("$T ", s, "zsh 不拆分变量，不能把带参数的命令放进变量")

    def test_step_timeout_wrapper_runs(self):
        """真的用 sh 跑包装函数：有没有 timeout 都要能执行带参数的命令。"""
        s = wizard.probe_script(None)
        line = [x for x in s.splitlines() if x.startswith("if command -v timeout")][0]
        for path in ("/usr/bin:/bin", "/nonexistent"):
            r = subprocess.run(["/bin/sh", "-c", line + '\n_t /bin/echo a "b c"'], capture_output=True, text=True,
                               env={"PATH": path})
            self.assertEqual(r.stdout, "a b c\n", (path, r.stderr))

    def test_ask_int_yes_invalid(self):
        with self.assertRaises(wizard.WizardError):
            wizard.Asker(yes=True).ask_int("并发", -1)
        self.assertEqual(wizard.Asker(yes=True).ask_int("并发", 3), 3)

    def test_choose_null_default_and_input(self):
        out = []
        a = wizard.Asker(input_fn=ScriptedInput([""]), out=out.append)
        self.assertIsNone(a.choose("effort", [("high", "high"), (None, "null")], None))
        self.assertTrue(any("← 当前" in x and "null" in x for x in out))
        a = wizard.Asker(input_fn=ScriptedInput(["null"]), out=lambda x: None)
        self.assertIsNone(a.choose("effort", [("high", "high"), (None, "null")], "high"))

    def test_machine_name_validated(self):
        runner = FakeRunner(remote={"gpu1": probe_out(), "mac1": probe_out(), "u@box": probe_out()})
        w = self.make(["2", "", "n", "n", "y", "u@box", "local", "a/b", "box2", "", "n", "n"], runner=runner)
        w.step_machines()
        self.assertTrue(self.cfg_real("machines", "box2.json").exists())
        self.assertEqual(self.input.answers, [], self.input.prompts)

    def test_bad_import_pattern_reasked(self):
        m = {"shell": "bash", "mounts": {}, "route": {}}
        w = self.make(["y", "work/x", "/r/x", "", "", "(", r"^import\s+x"])
        w.ask_mounts("box", m)
        self.assertEqual(m["route"]["import_pattern"], r"^import\s+x")

    def test_root_mount(self):
        m = {"shell": "bash", "mounts": {}, "route": {}}
        self.make(["y", "work/root", "/", "", "", ""]).ask_mounts("box", m)
        self.assertEqual(m["mounts"], {"work/root": "/"})

    def test_dry_run_fresh_machines_visible(self):
        shutil.rmtree(self.cfg_real("machines"))
        w = self.make(["1", ""], dry_run=True)
        w.step_machines()
        self.assertIn("local", w.machines())
        self.assertFalse(self.cfg_real("machines").exists())

    def test_runner_ssh_argv(self):
        from unittest import mock
        calls = []

        def fake_run(argv, **kw):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")
        with mock.patch.object(wizard.subprocess, "run", fake_run):
            wizard.Runner().ssh("-oProxyCommand=x", "echo")
            wizard.Runner().ssh_ok("box")
        self.assertEqual(len(calls), 2)
        for argv, host in zip(calls, ("-oProxyCommand=x", "box")):
            self.assertEqual(argv[:3], ["ssh", "-o", "BatchMode=no"])
            self.assertNotIn("BatchMode=yes", " ".join(argv))
            self.assertEqual(argv[argv.index("--") + 1], host)


class SelftestTest(WizardEnv):
    def cfg(self):
        return teamcfg.Config(ROOT, cfgdir=self.cfg_real())

    def test_ping_error_kept(self):
        from unittest import mock
        w = self.make(yes=True)
        res = subprocess.CompletedProcess([], 2, '{"error": "agent rev 已达并发上限"}', "")
        with mock.patch.object(wizard.subprocess, "run", return_value=res):
            row = w.ping(self.cfg(), "rev")
        self.assertEqual(row["result"], "失败")
        self.assertIn("并发上限", row["note"])
        res = subprocess.CompletedProcess([], 1, "", "Traceback: boom")
        with mock.patch.object(wizard.subprocess, "run", return_value=res):
            row = w.ping(self.cfg(), "rev")
        self.assertIn("boom", row["note"])
        res = subprocess.CompletedProcess([], 1, "[hub] 新会话 x\n[hub] 第 1 轮没有启动", "")
        with mock.patch.object(wizard.subprocess, "run", return_value=res):
            row = w.ping(self.cfg(), "rev")
        self.assertNotIn("\n", row["note"])

    def test_mismatch_warned(self):
        from unittest import mock
        w = self.make(yes=True)
        w.inst.root = None  # 让自检真的跑（ping 是假的）
        row = {"result": "PONG", "role": "不对（x）", "python": "对", "proxy": "对", "note": "", "machine": "m"}
        with mock.patch.object(w, "ping", side_effect=lambda cfg, n: dict(row, agent=n)):
            w.step_selftest(self.cfg())
        self.assertTrue(any("和配置不一致" in x for x in w.warnings))

    def test_table_cell(self):
        self.assertEqual(wizard.table_cell("不对（PONG a|b\nc）"), "不对（PONG a\\|b c）")
        self.assertEqual(wizard.table_cell(None), "None")

    def test_selftest_rows_single_line(self):
        from unittest import mock
        import io
        from contextlib import redirect_stdout
        w = self.make(yes=True)
        w.inst.root = None
        row = {"result": "PONG", "role": "不对（x|y\nz）", "python": "对", "proxy": "对", "note": "a\nb", "machine": "m"}
        buf = io.StringIO()
        with mock.patch.object(w, "ping", side_effect=lambda cfg, n: dict(row, agent=n)), redirect_stdout(buf):
            w.step_selftest(self.cfg())
        rows = [l for l in buf.getvalue().splitlines() if l.startswith("| ") and "PONG" in l]
        self.assertTrue(rows)
        for l in rows:
            self.assertEqual(l.replace("\\|", "").count("|"), 8, l)

    def test_python_version_boundaries(self):
        r = wizard.check_pong({"note": ""}, "PONG executor 3.10 direct", "executor", {"python": "3.1", "proxy": None})
        self.assertTrue(r["python"].startswith("不对"))
        r = wizard.check_pong({"note": ""}, "PONG executor none direct", "executor", {"python": None, "proxy": None})
        self.assertEqual(r["python"], "-")



class IdempotentProbeTest(WizardEnv):
    def test_unchanged_probe_keeps_timestamp(self):
        runner = FakeRunner(remote={"gpu1": probe_out(), "mac1": probe_out()})
        self.make(yes=True, runner=runner).step_probe()
        before = {p.name: p.read_text(encoding="utf-8") for p in self.cfg_real("machines").glob("*.json")}
        self.assertTrue(before)
        import time as _t
        _t.sleep(1.1)
        self.make(yes=True, runner=runner).step_probe()
        after = {p.name: p.read_text(encoding="utf-8") for p in self.cfg_real("machines").glob("*.json")}
        self.assertEqual(before, after, "探测结果没变时第二次不应写任何文件")


if __name__ == "__main__":
    unittest.main()


class FallbackWizardTest(WizardEnv):
    """ask_fallbacks：只问同机器的 agent；没设过默认全加；设过按原选择；对象写法原样保留。"""

    def agents(self):
        mk = lambda m, t: {"machine": m, "type": t, "role": "executor", "model": None, "effort": None,
                           "max_running": 1, "cwd": "/w"}
        return {"g-codex": mk("gpu1", "codex"), "g-agy": mk("gpu1", "agy"), "m-codex": mk("mac1", "codex")}

    def test_default_adds_same_machine_only(self):
        ag = self.agents()
        self.make(yes=True).ask_fallbacks(ag)
        self.assertEqual(ag["g-codex"]["fallback"], ["g-agy"])
        self.assertEqual(ag["g-agy"]["fallback"], ["g-codex"])
        self.assertNotIn("fallback", ag["m-codex"], "同机器没有别的 agent：不写 fallback")

    def test_decline_records_empty_and_is_kept(self):
        ag = self.agents()
        self.make(["n", "y"]).ask_fallbacks(ag)  # g-codex 拒绝 g-agy；g-agy 接受 g-codex
        self.assertEqual(ag["g-codex"]["fallback"], [])
        self.assertEqual(ag["g-agy"]["fallback"], ["g-codex"])
        self.make(yes=True).ask_fallbacks(ag)
        self.assertEqual(ag["g-codex"]["fallback"], [], "拒绝过的不再默认加上")

    def test_model_entry_kept_and_dangling_dropped(self):
        ag = self.agents()
        ag["g-agy"]["fallback"] = ["g-codex", {"agent": "g-agy", "model": "claude-x"}]
        ag["g-codex"]["fallback"] = ["ghost", "g-agy"]
        w = self.make(yes=True)
        with contextlib.redirect_stdout(io.StringIO()):
            w.ask_fallbacks(ag)
        self.assertTrue(any("ghost" in x for x in w.warnings))
        self.assertEqual(ag["g-agy"]["fallback"], ["g-codex", {"agent": "g-agy", "model": "claude-x"}])
        self.assertEqual(ag["g-codex"]["fallback"], ["g-agy"])


class FallbackWizardOrderTest(FallbackWizardTest):
    """边界情况：保持原顺序、新 peer 的默认值、无效条目清理并告警。"""

    def agents3(self):
        ag = self.agents()
        ag["g-third"] = dict(ag["g-codex"], type="codex")
        return ag

    def run_quiet(self, ag, answers=(), yes=False):
        w = self.make(list(answers), yes=yes)
        with contextlib.redirect_stdout(io.StringIO()):
            w.ask_fallbacks(ag)
        return w

    def test_order_preserved_object_first(self):
        ag = self.agents3()
        ag["g-agy"]["fallback"] = [{"agent": "g-agy", "model": "claude-x"}, "g-third", "g-codex"]
        self.run_quiet(ag, yes=True)
        self.assertEqual(ag["g-agy"]["fallback"], [{"agent": "g-agy", "model": "claude-x"}, "g-third", "g-codex"])

    def test_new_peer_default_off_when_configured(self):
        ag = self.agents3()
        ag["g-codex"]["fallback"] = ["g-agy"]
        self.run_quiet(ag, yes=True)
        self.assertEqual(ag["g-codex"]["fallback"], ["g-agy"], "设过 fallback：新出现的 g-third 默认不加")
        self.assertEqual(ag["g-third"]["fallback"], ["g-codex", "g-agy"], "没设过：同机器的都加上")

    def test_invalid_entries_dropped_with_warning(self):
        ag = self.agents()
        ag["g-agy"]["model"] = "gem-1"
        ag["g-codex"]["fallback"] = ["m-codex", {"agent": "m-codex", "model": "x"}, "g-agy"]
        ag["g-agy"]["fallback"] = [{"agent": "g-agy", "model": "gem-1"}, "g-codex"]
        w = self.run_quiet(ag, yes=True)
        self.assertEqual(ag["g-codex"]["fallback"], ["g-agy"])
        self.assertEqual(ag["g-agy"]["fallback"], ["g-codex"])
        joined = "\n".join(w.warnings)
        self.assertIn("m-codex", joined)
        self.assertIn("不在同一台机器上", joined)
        self.assertIn("同一个模型", joined)

    def test_wizard_output_passes_validation(self):
        ag = self.agents3()
        ag["g-agy"]["fallback"] = [{"agent": "g-agy", "model": "claude-x"}, "ghost"]
        self.run_quiet(ag, yes=True)
        team = json.loads((ROOT / "team.json").read_text(encoding="utf-8"))
        for n, a in ag.items():
            self.assertEqual(teamcfg._validate_fallback("at", n, a, ag, team["agent_types"]), [], n)


class MachineKeepsThresholdTest(unittest.TestCase):
    def test_build_machine_keeps_manual_threshold(self):
        old = {"connection": "ssh", "ssh": "h", "quota_threshold_percent": 12}
        kv = wizard.parse_probe(probe_out())
        m = wizard.build_machine(kv, "ssh", "h", old, None)
        self.assertEqual(m["quota_threshold_percent"], 12)
