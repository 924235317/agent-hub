"""install.py 本地部分（C4a）的测试。全部在 --root 临时目录里跑，HOME 指向虚构的 /home/alice，不碰真实文件。"""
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
FAKE_HOME = "/home/alice"


def load_install():
    loader = SourceFileLoader("install_mod", str(ROOT / "install.py"))
    spec = importlib.util.spec_from_loader("install_mod", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


inst = load_install()


class RootEnv(unittest.TestCase):
    def setUp(self):
        self.r = Path(tempfile.mkdtemp(prefix="instt-"))
        shutil.copytree(FIX, self.p(ROOT / "config"))

    def tearDown(self):
        shutil.rmtree(self.r, ignore_errors=True)

    def p(self, path) -> Path:
        """真实路径在 --root 下对应的位置。"""
        path = Path(str(path).replace("~", FAKE_HOME, 1)) if str(path).startswith("~") else Path(path)
        return self.r / path.relative_to("/")

    def run_inst(self, *args, input_text=None):
        env = dict(os.environ, HOME=FAKE_HOME)
        r = subprocess.run([sys.executable, str(ROOT / "install.py"), "--root", str(self.r), *args],
                           capture_output=True, text=True, env=env, input=input_text, timeout=60)
        return r.returncode, r.stdout + r.stderr

    def run_files(self, *args, input_text=None):
        """只跑生成文件的两步（hook、负责人说明文件），不进向导。返回 (最大退出码, 两次输出的列表)。"""
        r1 = self.run_inst(*args, "--only", "hook", input_text=input_text)
        r2 = self.run_inst(*args, "--only", "lead", input_text=input_text)
        return max(r1[0], r2[0]), [r1[1], r2[1]]

    def files(self):
        return sorted(str(x.relative_to(self.r)) for x in self.r.rglob("*") if x.is_file())

    def edit(self, rel, fn):
        p = self.p(ROOT / "config" / rel)
        d = json.loads(p.read_text(encoding="utf-8"))
        fn(d)
        p.write_text(json.dumps(d), encoding="utf-8")

    def read(self, path):
        return self.p(path).read_text(encoding="utf-8")


class FreshInstallTest(RootEnv):
    def test_fresh_then_idempotent(self):
        rc, out = self.run_files("--yes")
        self.assertEqual(rc, 0, out)
        hook = self.p("~/.agent-hub/hooks/vy_remote.py")
        route = json.loads(self.read("~/.agent-hub/hooks/vy_remote.json"))
        self.assertEqual(hook.read_text(encoding="utf-8"), (ROOT / "hooks" / "vy_remote.py").read_text(encoding="utf-8"))
        self.assertTrue(os.access(hook, os.X_OK))
        self.assertEqual({s["host"] for s in route["servers"]}, {"gpu1", "mac1"})
        self.assertEqual(route["hub_path"], str(ROOT / "hub"))
        settings = json.loads(self.read("~/.claude/settings.json"))
        cmds = [(g["matcher"], h["command"]) for g in settings["hooks"]["PreToolUse"] for h in g["hooks"]]
        self.assertEqual(cmds, [("Bash", f"python3 -I {FAKE_HOME}/.agent-hub/hooks/vy_remote.py"),
                                ("Grep|Glob", f"python3 -I {FAKE_HOME}/.agent-hub/hooks/vy_remote.py")])
        lead = self.read("/home/alice/proj/CLAUDE.md")
        self.assertTrue(lead.startswith(inst.MARK_BEGIN + "\n"))
        self.assertTrue(lead.endswith(inst.MARK_END + "\n"))
        self.assertIn("~/.agent-hub/hooks/vy_remote.py", lead)
        before = self.files()
        rc, outs = self.run_files("--yes")
        self.assertEqual(rc, 0, outs)
        for o in outs:
            self.assertIn("没有需要写入的文件", o)
        self.assertEqual(self.files(), before, "第二次运行不应写任何文件（也不应产生备份）")

    def test_dry_run_writes_nothing(self):
        before = self.files()
        rc, outs = self.run_files("--dry-run")
        self.assertEqual(rc, 0, outs)
        self.assertEqual(self.files(), before)
        self.assertIn("+++ /home/alice/proj/CLAUDE.md", outs[1])
        self.assertIn("+++ /home/alice/.claude/settings.json", outs[0], "dry-run 也要预览到注册这一步")

    def test_interactive_decline(self):
        rc, out = self.run_inst("--only", "lead", input_text="n\n" * 10)
        self.assertEqual(rc, 0, out)
        self.assertFalse(self.p("/home/alice/proj/CLAUDE.md").exists())
        self.assertIn("[跳过]", out)

    def test_no_mounts_no_hook(self):
        for m in ("gpu1", "mac1"):
            self.edit(f"machines/{m}.json", lambda d: d.update(mounts={}))
        rc, out = self.run_files("--yes")
        self.assertEqual(rc, 0, out)
        self.assertFalse(self.p("~/.agent-hub/hooks/vy_remote.py").exists())
        self.assertFalse(self.p("~/.claude/settings.json").exists())
        self.assertNotIn("PreToolUse", self.read("/home/alice/proj/CLAUDE.md"))

    def test_no_mounts_existing_hook_only_noted(self):
        self.run_files("--yes")
        for m in ("gpu1", "mac1"):
            self.edit(f"machines/{m}.json", lambda d: d.update(mounts={}))
        rc, out = self.run_inst("--yes", "--only", "hook")
        self.assertIn("没有自动删除", out)
        self.assertTrue(self.p("~/.agent-hub/hooks/vy_remote.py").exists())

    def test_broken_config_reported(self):
        self.p(ROOT / "config" / "active_group").write_text("nope\n", encoding="utf-8")
        rc, out = self.run_inst("--yes", "--only", "lead")
        self.assertEqual(rc, 2)
        self.assertIn("[错误] 配置有问题", out)

    def test_decline_route_table_skips_registration(self):
        rc, out = self.run_inst("--only", "hook", input_text="n\n" * 5)
        self.assertEqual(rc, 0, out)
        self.assertIn("后面的 hook 脚本和注册都跳过了", out)
        self.assertFalse(self.p("~/.claude/settings.json").exists())
        self.assertFalse(self.p("~/.agent-hub/hooks/vy_remote.py").exists())

    def test_decline_script_skips_registration(self):
        rc, out = self.run_inst("--only", "hook", input_text="y\nn\ny\n")
        self.assertIn("hook 注册跳过了", out)
        self.assertFalse(self.p("~/.claude/settings.json").exists())

    def test_broken_settings_json(self):
        p = self.p("~/.claude/settings.json")
        p.parent.mkdir(parents=True)
        p.write_text("{oops", encoding="utf-8")
        rc, out = self.run_inst("--yes", "--only", "hook")
        self.assertEqual(rc, 2)
        self.assertIn("不是合法的 JSON", out)

    def test_no_mounts_old_location_noted(self):
        for m in ("gpu1", "mac1"):
            self.edit(f"machines/{m}.json", lambda d: d.update(mounts={}))
        p = self.p("~/.claude/settings.json")
        p.parent.mkdir(parents=True)
        p.write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
            {"type": "command", "command": "python3 /x/.claude/hooks/vy_remote.py"}]}]}}), encoding="utf-8")
        rc, out = self.run_inst("--yes", "--only", "hook")
        self.assertIn("settings.json 里的 PreToolUse 条目", out)


class SettingsMergeTest(RootEnv):
    OTHER = {"type": "command", "command": "node /x/wechat-hook", "timeout": 15}

    def sample(self):
        return {"model": "x", "hooks": {
            "PreToolUse": [
                {"matcher": "Bash", "hooks": [{"type": "command", "command": "python3 -I /old/.claude/hooks/vy_remote.py"}]},
                {"matcher": "Grep|Glob", "hooks": [{"type": "command", "command": "python3 -I /old/.claude/hooks/vy_remote.py"}]},
                {"matcher": "AskUserQuestion", "hooks": [self.OTHER]},
                {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo mine"},
                                              {"type": "command", "command": "python3 /old/vy_remote.py"}]}],
            "Stop": [{"hooks": [self.OTHER]}]}}

    def test_merge_replaces_only_route_entries(self):
        new = inst.merge_claude_settings(self.sample(), "python3 -I /new/vy_remote.py")
        pre = new["hooks"]["PreToolUse"]
        self.assertEqual([g["matcher"] for g in pre], ["Bash", "Grep|Glob", "AskUserQuestion", "Bash"])
        self.assertEqual(pre[0]["hooks"][0]["command"], "python3 -I /new/vy_remote.py")
        self.assertEqual(pre[2]["hooks"], [self.OTHER])
        self.assertEqual(pre[3]["hooks"], [{"type": "command", "command": "echo mine"}])
        self.assertEqual(new["hooks"]["Stop"], self.sample()["hooks"]["Stop"])
        self.assertEqual(new["model"], "x")
        self.assertEqual(inst.merge_claude_settings(new, "python3 -I /new/vy_remote.py"), new, "合并必须幂等")

    def test_merge_into_empty(self):
        new = inst.merge_claude_settings({}, "C")
        self.assertEqual([g["matcher"] for g in new["hooks"]["PreToolUse"]], ["Bash", "Grep|Glob"])

    def test_install_keeps_other_hooks_and_indent(self):
        p = self.p("~/.claude/settings.json")
        p.parent.mkdir(parents=True)
        p.write_text(json.dumps(self.sample(), indent=4) + "\n", encoding="utf-8")
        rc, out = self.run_inst("--yes", "--only", "hook")
        self.assertEqual(rc, 0, out)
        text = p.read_text(encoding="utf-8")
        self.assertIn('\n    "model"', text)
        d = json.loads(text)
        self.assertEqual(d["hooks"]["Stop"], self.sample()["hooks"]["Stop"])
        self.assertEqual(len(list(p.parent.glob("settings.json.bak-*"))), 1)


class LeadFileTest(RootEnv):
    LEAD = "/home/alice/proj/CLAUDE.md"

    def put(self, text):
        f = self.p(self.LEAD)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")

    def test_existing_without_marker_not_written(self):
        self.put("# 旧规则\n第二行\n")
        rc, out = self.run_inst("--yes", "--only", "lead")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.read(self.LEAD), "# 旧规则\n第二行\n")
        self.assertIn("--migrate", out)

    def test_existing_marker_updated_rest_kept(self):
        self.put("前言\n\n" + inst.make_block("旧内容") + "\n后记\n")
        rc, out = self.run_inst("--yes", "--only", "lead")
        text = self.read(self.LEAD)
        self.assertTrue(text.startswith("前言\n\n" + inst.MARK_BEGIN))
        self.assertTrue(text.endswith(inst.MARK_END + "\n\n后记\n"))
        self.assertNotIn("旧内容", text)
        self.assertEqual(len(list(self.p(self.LEAD).parent.glob("CLAUDE.md.bak-*"))), 1)

    def test_migrate_range(self):
        self.put("保留1\n旧A\n旧B\n保留2\n")
        rc, out = self.run_inst("--yes", "--migrate", self.LEAD, "--from", "2", "--to", "3")
        self.assertEqual(rc, 0, out)
        text = self.read(self.LEAD)
        self.assertTrue(text.startswith("保留1\n" + inst.MARK_BEGIN))
        self.assertTrue(text.endswith(inst.MARK_END + "\n保留2\n"))
        self.assertNotIn("旧A", text)
        rc, out = self.run_inst("--yes", "--only", "lead")  # 迁移后再装：说明文件不变
        self.assertIn(f"[不变] {self.LEAD}", out)

    def test_migrate_whole_and_errors(self):
        self.put("旧A\n旧B\n")
        rc, out = self.run_inst("--yes", "--migrate", self.LEAD, "--from", "2")
        self.assertEqual(rc, 2)
        rc, out = self.run_inst("--yes", "--migrate", self.LEAD, "--from", "1", "--to", "9")
        self.assertEqual(rc, 2)
        rc, out = self.run_inst("--yes", "--migrate", self.LEAD)
        self.assertEqual(rc, 0, out)
        self.assertTrue(self.read(self.LEAD).startswith(inst.MARK_BEGIN))
        rc, out = self.run_inst("--yes", "--migrate", self.LEAD)
        self.assertEqual(rc, 2)
        self.assertIn("已经有标记段", out)

    def test_remove_lead(self):
        self.put("前言\n\n" + inst.make_block("x") + "\n后记\n")
        rc, out = self.run_inst("--yes", "--remove-lead", self.LEAD)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.read(self.LEAD), "前言\n\n后记\n")

    def test_remove_lead_only_block_keeps_file_by_default(self):
        self.put(inst.make_block("x"))
        rc, out = self.run_inst("--yes", "--remove-lead", self.LEAD)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.read(self.LEAD), "")
        rc, out = self.run_inst("--remove-lead", self.LEAD, input_text="y\n")  # 没有标记段了
        self.assertEqual(rc, 2)

    def test_remove_lead_delete_when_asked(self):
        self.put(inst.make_block("原始内容"))
        rc, out = self.run_inst("--remove-lead", self.LEAD, input_text="y\ny\n")
        self.assertEqual(rc, 0, out)
        self.assertFalse(self.p(self.LEAD).exists())
        baks = list(self.p(self.LEAD).parent.glob("CLAUDE.md.bak-*"))
        self.assertEqual(len(baks), 1)
        self.assertEqual(baks[0].read_text(encoding="utf-8"), inst.make_block("原始内容"), "备份必须保留原文")

    def test_migrate_empty_file(self):
        self.put("")
        rc, out = self.run_inst("--yes", "--migrate", self.LEAD)
        self.assertEqual(rc, 0, out)
        self.assertTrue(self.read(self.LEAD).startswith(inst.MARK_BEGIN))

    def test_backup_names_never_collide(self):
        self.put("a\n")
        i = inst.Installer(type("A", (), dict(root=str(self.r), yes=True, dry_run=False))())
        f = self.p(self.LEAD)
        b1 = i.backup_path(f)
        b1.write_text("x", encoding="utf-8")
        self.assertNotEqual(i.backup_path(f), b1)

    def test_marker_errors(self):
        with self.assertRaises(inst.InstallError):
            inst.find_block(inst.MARK_BEGIN + "\nx\n")
        with self.assertRaises(inst.InstallError):
            inst.find_block(inst.make_block("a") + inst.make_block("b"))
        self.put(inst.MARK_BEGIN + "\n半截\n")
        rc, out = self.run_inst("--yes", "--only", "lead")
        self.assertEqual(rc, 2)
        self.assertIn("标记段不完整", out)


class GroupSwitchTest(RootEnv):
    def test_use_group_lead_changes(self):
        self.run_files("--yes")
        rc, out = self.run_inst("--yes", "--use-group", "alt")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.read(ROOT / "config" / "active_group"), "alt\n")
        agents_md = self.read("/home/alice/proj2/AGENTS.md")
        self.assertIn("## agy 专用约定（实验性）", agents_md)
        hooks = json.loads(self.read("/home/alice/proj2/.agents/hooks.json"))
        self.assertEqual(hooks[inst.AGY_HOOK_KEY]["PreToolUse"][0]["matcher"], "run_command")
        self.assertIn("--remove-lead /home/alice/proj/CLAUDE.md", out)
        self.assertIn("实验性", out)
        self.assertTrue(self.p("/home/alice/proj/CLAUDE.md").exists(), "旧负责人文件不自动删")

    def test_use_group_same_lead_rerenders(self):
        self.run_files("--yes")
        g = json.loads(self.p(ROOT / "config" / "groups" / "default.json").read_text(encoding="utf-8"))
        g["agents"]["mac1"]["max_running"] = 7
        self.p(ROOT / "config" / "groups" / "g2.json").write_text(json.dumps(g), encoding="utf-8")
        rc, out = self.run_inst("--yes", "--use-group", "g2")
        self.assertEqual(rc, 0, out)
        self.assertIn("| 7 |", self.read("/home/alice/proj/CLAUDE.md"))
        self.assertNotIn("--remove-lead", out)
        rc, out = self.run_inst("--yes", "--use-group", "g2")
        self.assertIn("没有需要写入的文件", out)
        # 工作目录写法不同（~ 和绝对路径）不算换了负责人
        self.edit("groups/g2.json", lambda d: d["lead"].update(workdir="~/proj"))
        rc, out = self.run_inst("--yes", "--use-group", "default")
        self.assertNotIn("--remove-lead", out)

    def test_use_group_declined_changes_nothing(self):
        self.run_files("--yes")
        rc, out = self.run_inst("--use-group", "alt", input_text="n\n" + "y\n" * 10)
        self.assertIn("active_group 没有切换", out)
        self.assertEqual(self.read(ROOT / "config" / "active_group"), "default\n")
        self.assertFalse(self.p("/home/alice/proj2/AGENTS.md").exists())

    def test_nested_note_printed_once(self):
        self.edit("groups/alt.json", lambda d: d["agents"]["rev"].update(cwd="/home/alice/proj2/work"))
        rc, out = self.run_inst("--yes", "--use-group", "alt", "--allow-nested-cwd")
        self.assertEqual(out.count("[提示] 派活目录嵌套（已用 --allow-nested-cwd 放行）"), 1)

    def test_nested_same_instructions_file(self):
        # 负责人 agy（AGENTS.md），本机 codex 也读 AGENTS.md：嵌套要拒绝
        self.edit("machines/local.json", lambda d: None)
        self.edit("groups/alt.json", lambda d: d["agents"].update(
            loc={"machine": "local", "type": "codex", "role": "executor", "model": None, "effort": None,
                 "max_running": 1, "cwd": "/home/alice/proj2/c"}))
        rc, out = self.run_inst("--yes", "--use-group", "alt")
        self.assertEqual(rc, 2)
        self.assertIn("AGENTS.md", out)

    def test_group_flag_keeps_active(self):
        rc, out = self.run_inst("--yes", "--group", "alt", "--only", "lead")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.read(ROOT / "config" / "active_group"), "default\n")
        self.assertTrue(self.p("/home/alice/proj/CLAUDE.md").exists())
        self.assertFalse(self.p("/home/alice/proj2/AGENTS.md").exists())

    def test_nested_cwd_refused(self):
        self.edit("groups/alt.json", lambda d: d["agents"]["rev"].update(cwd="/home/alice/proj2/work"))
        rc, out = self.run_inst("--yes", "--use-group", "alt")
        self.assertEqual(rc, 2)
        self.assertIn("--allow-nested-cwd", out)
        self.assertEqual(self.read(ROOT / "config" / "active_group"), "default\n",
                         "检查失败时不应已经切换 active_group")
        rc, out = self.run_inst("--yes", "--use-group", "alt", "--allow-nested-cwd")
        self.assertEqual(rc, 0, out)

    def test_nested_different_type_ok(self):
        # 负责人是 claude-code，agy 派活目录在它下面：agy 不读 CLAUDE.md，放行
        self.edit("groups/default.json", lambda d: d["agents"]["rev"].update(cwd="/home/alice/proj/sub"))
        rc, out = self.run_files("--yes")
        self.assertEqual(rc, 0, out)

    def test_codex_lead_no_hook(self):
        self.edit("groups/default.json", lambda d: d["lead"].update(type="codex", name="Codex"))
        rc, outs = self.run_files("--yes")
        self.assertEqual(rc, 0, outs)
        self.assertIn("没有可用的 hook", outs[0])
        self.assertFalse(self.p("~/.claude/settings.json").exists())
        self.assertFalse(self.p("~/.agent-hub/hooks/vy_remote.py").exists(), "用不上的 hook 文件不写")
        self.assertIn("没有 hook 强制执行", self.read("/home/alice/proj/AGENTS.md"))


class ExportTest(unittest.TestCase):
    def setUp(self):
        self.t = Path(tempfile.mkdtemp(prefix="expt-"))
        self.repo = self.t / "repo"
        self.repo.mkdir()
        (self.repo / "a.md").write_text("hello world\ngpus is fine\n", encoding="utf-8")
        (self.repo / "sub").mkdir()
        (self.repo / "sub" / "b.py").write_text("print(1)\n", encoding="utf-8")
        (self.repo / "untracked.txt").write_text("gpu1 secret\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        subprocess.run(["git", "-C", str(self.repo), "add", "a.md", "sub/b.py"], check=True)
        machines = {"gpu1": {"ssh": "gpu1", "user": "bob", "home": "/data/bob", "hub_dir": "/data/bob/.agent-hub",
                             "mounts": {"work/gpu1": "/data/bob/workspace"},
                             "route": {"tmp": "work/gpu1-tmp", "import_pattern": r"^\s*(?:from|import)\s+(?:secretpkg\w*)\b",
                                       "path_pattern": r"work/gpu1\b"},
                             "proxy": {"http": "http://127.0.0.1:1", "no_proxy": "localhost,.corp.example.org,10.0.0.1"}}}
        self.terms = inst.sensitive_terms(machines, "/home/alice/proj")

    def tearDown(self):
        shutil.rmtree(self.t, ignore_errors=True)

    def test_terms(self):
        for t in ("gpu1", "bob", "/data/bob", "work/gpu1", "/data/bob/workspace", "work/gpu1-tmp", "secretpkg*",
                  "corp.example.org", "/home/alice/proj"):
            self.assertIn(t, self.terms)
        self.assertNotIn("import", self.terms)
        self.assertNotIn("10.0.0.1", self.terms)

    def test_clean_export(self):
        dest = self.t / "out"
        self.assertEqual(inst.export(self.repo, dest, self.terms), [])
        self.assertEqual(sorted(str(p.relative_to(dest)) for p in dest.rglob("*") if p.is_file()), ["a.md", "sub/b.py"])

    def test_hits_block_export(self):
        (self.repo / "sub" / "b.py").write_text("import secretpkg_x\nssh gpu1\nhome=/data/bob/x\n", encoding="utf-8")
        dest = self.t / "out"
        hits = inst.export(self.repo, dest, self.terms)
        self.assertEqual({h.split(":")[1] for h in hits if h.startswith("sub/b.py:")}, {"1", "2", "3"})
        self.assertFalse(dest.exists())

    def test_terms_tilde_and_machine_names(self):
        terms = inst.sensitive_terms({"gpu-x": {"connection": "ssh", "ssh": "10.1.2.3"}, "local": {"connection": "local"}},
                                     [str(Path.home() / "projz")])
        self.assertIn("gpu-x", terms)
        self.assertIn("~/projz", terms)
        self.assertNotIn("local", terms)

    def test_dry_run_and_bad_dest(self):
        dest = self.t / "out"
        self.assertEqual(inst.export(self.repo, dest, self.terms, dry_run=True), [])
        self.assertFalse(dest.exists())
        f = self.t / "afile"
        f.write_text("x", encoding="utf-8")
        with self.assertRaises(inst.InstallError):
            inst.export(self.repo, f, self.terms)

    def test_word_boundary(self):
        hits = inst.scan_files(self.repo, ["a.md"], ["gpu"])
        self.assertEqual(hits, [], "gpus 之类的长词不应命中 gpu")
        hits = inst.scan_files(self.repo, ["a.md"], ["world"])
        self.assertEqual(len(hits), 1)
        self.assertEqual(inst.scan_files(self.repo, ["a.md"], ["hello_x"]), [])
        self.assertEqual(len(inst.scan_files(self.repo, ["a.md"], ["hel*"])), 1, "前缀词")
        self.assertEqual(inst.scan_files(self.repo, ["a.md"], ["ell*"]), [], "前缀词也要左边界")


class ExportCliTest(RootEnv):
    """走 CLI 的 --export：扫描真实仓库（git 跟踪的文件），敏感词来自 --root 下的配置。"""

    def test_hit_returns_1(self):
        # 把仓库里确实存在的词当成"机器名"：一定命中
        self.edit("machines/gpu1.json", lambda d: d.update(ssh="teamcfg"))
        dest = self.r / "out"
        rc, out = self.run_inst("--export", str(dest))
        self.assertEqual(rc, 1, out)
        self.assertIn("含有 'teamcfg'", out)
        self.assertFalse(dest.exists())

    def test_dry_run_does_not_copy(self):
        dest = self.r / "out2"
        rc, out = self.run_inst("--dry-run", "--export", str(dest))
        self.assertFalse(dest.exists())
        self.assertIn(rc, (0, 1))



class RootPathTest(RootEnv):
    def test_lead_file_shows_logical_paths(self):
        rc, out = self.run_inst("--yes", "--only", "lead")
        self.assertEqual(rc, 0, out)
        text = self.read("/home/alice/proj/CLAUDE.md")
        self.assertIn("config/groups/default.json", text)
        self.assertNotIn(str(self.r), text, "--root 的临时目录不能出现在说明文件里")


if __name__ == "__main__":
    unittest.main()
