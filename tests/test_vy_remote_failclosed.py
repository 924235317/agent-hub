"""vy_remote hook 改造后新增行为的测试：读路由表、agy 协议、fail-closed、hub 路径来自配置。

全部用临时家目录和虚构的机器名，不依赖本机布局，任何机器上都能跑。
"""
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
HOOK = ROOT / "hooks" / "vy_remote.py"
sys.path.insert(0, str(ROOT))
import teamcfg  # noqa: E402

ROUTE = {
    "version": 1,
    "hub_path": "~/tools/hub",
    "servers": [
        {"host": "alpha", "shell": "bash -lc", "mappings": [["mnt/alpha", "/srv/alpha"], ["mnt/alpha-tmp", "/srv/tmp"]],
         "tmp": "mnt/alpha-tmp", "path_pattern": r"mnt/alpha\b|/srv/alpha\b", "import_pattern": r"^\s*import\s+alphapkg\b"},
        {"host": "beta", "shell": "zsh -lic", "mappings": [["mnt/beta", "/opt/beta"]],
         "tmp": "mnt/beta-tmp", "path_pattern": r"mnt/beta\b|/opt/beta\b", "import_pattern": None},
    ],
}


class HookCase(unittest.TestCase):
    route = ROUTE

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vyfc-"))
        self.home = self.tmp / "home"
        for d in ("mnt/alpha/sub", "mnt/beta", "work", "tools"):
            (self.home / d).mkdir(parents=True)
        self.cfg = self.tmp / "route.json"
        if self.route is not None:
            self.cfg.write_text(self.route if isinstance(self.route, str) else json.dumps(self.route), encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_hook(self, payload):
        env = {"HOME": str(self.home), "PATH": os.environ.get("PATH", ""), "VY_REMOTE_CONFIG": str(self.cfg)}
        stdin = payload if isinstance(payload, str) else json.dumps(payload)
        r = subprocess.run([sys.executable, "-I", str(HOOK)], input=stdin, capture_output=True, text=True,
                           env=env, cwd=str(self.tmp), timeout=30)
        out = json.loads(r.stdout) if r.stdout.strip() else None
        return r.returncode, out, r.stderr

    def h(self, rel):
        return str(self.home / rel)

    def claude_bash(self, cmd, cwd="work"):
        return self.run_hook({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": self.h(cwd)})

    def agy(self, cmd, cwd="work", tool="run_command"):
        return self.run_hook({"cwd": self.h(cwd), "hookEventName": "PreToolUse",
                              "toolCall": {"name": tool, "args": {"CommandLine": cmd, "WaitMsBeforeAsync": 5000}}})

    def assert_claude_deny(self, res, needle=""):
        rc, out, _ = res
        self.assertEqual(rc, 0)
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn(needle, out["hookSpecificOutput"]["permissionDecisionReason"])

    def assert_agy(self, res, decision, needle=""):
        rc, out, _ = res
        self.assertEqual(rc, 0, "agy 协议下退出码必须是 0（非 0 会被 agy 当作出错而放行）")
        self.assertEqual(out["decision"], decision)
        if needle:
            self.assertIn(needle, out.get("reason", ""))


def decode_ssh(cmd):
    b64 = cmd.split("echo ", 1)[1].split(" |", 1)[0]
    return base64.b64decode(b64).decode()


class AgyProtocolTest(HookCase):
    def test_plain_local_allowed(self):
        self.assert_agy(self.agy("ls -la"), "allow")

    def test_cwd_in_mount_rewritten(self):
        rc, out, _ = self.agy("pytest -q", cwd="mnt/alpha/sub")
        self.assertEqual((rc, out["decision"]), (0, "allow"))
        new = out["overwrite"]["CommandLine"]
        self.assertTrue(new.startswith("ssh -o BatchMode=no "), new)
        self.assertIn(" alpha 'bash -lc ", new)
        self.assertEqual(decode_ssh(new), "cd /srv/alpha/sub && pytest -q")
        self.assertEqual(set(out["overwrite"]), {"CommandLine"}, "只改 CommandLine，其他参数保持 agy 原样")

    def test_tilde_alias_rewritten(self):
        rc, out, _ = self.agy("cat ~/mnt/beta/x.txt")
        self.assertIn(" beta 'zsh -lic ", out["overwrite"]["CommandLine"])
        self.assertEqual(decode_ssh(out["overwrite"]["CommandLine"]), "cd /opt/beta && cat /opt/beta/x.txt")

    def test_import_detected(self):
        rc, out, _ = self.agy("python3 - <<'EOF'\nimport alphapkg\nEOF")
        self.assertIn(" alpha ", out["overwrite"]["CommandLine"])

    def test_two_servers_denied(self):
        self.assert_agy(self.agy(f"diff {self.h('mnt/alpha')}/a {self.h('mnt/beta')}/b"), "deny", "两台服务器")

    def test_scan_denied(self):
        self.assert_agy(self.agy(f"find {self.home}/mnt -name x"), "deny", "递归扫描")

    def test_exec_ref_denied(self):
        (self.home / "work" / "s.py").write_text("open('/srv/alpha/data')\n", encoding="utf-8")
        self.assert_agy(self.agy("python work/s.py", cwd="."), "deny", "必须在 alpha 上执行")

    def test_hash_local(self):
        rc, out, _ = self.agy("  #local  ls ~/mnt/alpha", cwd="mnt/alpha")
        self.assertEqual(out, {"decision": "allow", "overwrite": {"CommandLine": "ls ~/mnt/alpha"}})

    def test_other_tools_allowed(self):
        self.assert_agy(self.agy("", tool="view_file"), "allow")

    def test_hub_from_config_is_local(self):
        self.assert_agy(self.agy("~/tools/hub status", cwd="mnt/alpha"), "allow")
        self.assertNotIn("overwrite", self.agy("~/tools/hub status", cwd="mnt/alpha")[1])

    def test_malformed_input_denies(self):
        res = self.run_hook({"cwd": self.h("work"), "toolCall": {"name": "run_command", "args": "oops"}})
        self.assert_agy(res, "deny", "vy_remote hook 出错")

    def test_truncated_json_with_toolcall_denies(self):
        self.assert_agy(self.run_hook('{"toolCall": {"name": "run_command", "args": {'), "deny", "出错")

    def test_truncated_before_toolcall_denies(self):
        self.assert_agy(self.run_hook('{"hookEventName": "PreToolUse", "cwd": "/x", "too'), "deny", "出错")


class ClaudeProtocolTest(HookCase):
    def test_hub_path_from_config(self):
        rc, out, _ = self.claude_bash("~/tools/hub status", cwd="mnt/alpha")
        self.assertEqual((rc, out), (0, None))
        rc, out, _ = self.claude_bash("$HOME/tools/hub read x", cwd="mnt/alpha")
        self.assertEqual((rc, out), (0, None))

    def test_unconfigured_hub_path_not_special(self):
        rc, out, _ = self.claude_bash("~/elsewhere/agent-hub/hub status", cwd="mnt/alpha")
        self.assertIn("updatedInput", out["hookSpecificOutput"])

    def test_remote_path_matched(self):
        rc, out, _ = self.claude_bash("ls /opt/beta")
        self.assertIn(" beta ", out["hookSpecificOutput"]["updatedInput"]["command"])

    def test_mount_outside_home(self):
        ext = self.tmp / "ext_gamma"
        (ext / "sub").mkdir(parents=True)
        route = json.loads(json.dumps(ROUTE))
        route["servers"].append({"host": "gamma", "shell": "bash -lc", "mappings": [[str(ext), "/srv/gamma"]],
                                 "tmp": str(self.tmp / "ext_gamma_tmp"), "path_pattern": r"/srv/gamma\b"})
        self.cfg.write_text(json.dumps(route), encoding="utf-8")
        rc, out, _ = self.run_hook({"tool_name": "Bash", "tool_input": {"command": f"cat {ext}/a"}, "cwd": self.h("work")})
        new = out["hookSpecificOutput"]["updatedInput"]["command"]
        self.assertIn(" gamma ", new)
        self.assertEqual(decode_ssh(new), "cd /srv/gamma && cat /srv/gamma/a")
        rc, out, _ = self.run_hook({"tool_name": "Bash", "tool_input": {"command": "pwd"}, "cwd": str(ext / "sub")})
        self.assertEqual(decode_ssh(out["hookSpecificOutput"]["updatedInput"]["command"]), "cd /srv/gamma/sub && pwd")
        # ~/../.. 之类的写法不是别名：没有其他特征时放行
        rel = os.path.relpath(str(ext), str(self.home))
        rc, out, _ = self.claude_bash(f"cat ~/{rel}/a")
        self.assertEqual((rc, out), (0, None))

    def test_tilde_and_abs_paths_in_route(self):
        route = json.loads(json.dumps(ROUTE))
        route["servers"][0]["mappings"] = [["~/mnt/alpha", "/srv/alpha"], [self.h("mnt/alpha-tmp") + "/", "/srv/tmp"]]
        route["servers"][0]["tmp"] = "~/mnt/alpha-tmp/"
        route["hub_path"] = "tools/hub"
        self.cfg.write_text(json.dumps(route), encoding="utf-8")
        rc, out, _ = self.claude_bash("pytest -q", cwd="mnt/alpha/sub")
        self.assertEqual(decode_ssh(out["hookSpecificOutput"]["updatedInput"]["command"]), "cd /srv/alpha/sub && pytest -q")
        rc, out, _ = self.claude_bash("ls", cwd="mnt/alpha-tmp")
        self.assertIn("cd /srv/tmp &&", decode_ssh(out["hookSpecificOutput"]["updatedInput"]["command"]))
        self.assertEqual(self.claude_bash("~/tools/hub status", cwd="mnt/alpha")[1], None)
        (self.home / "work" / "s.py").write_text("open('/srv/alpha/x')\n", encoding="utf-8")
        _, out, _ = self.claude_bash("python work/s.py", cwd=".")
        self.assertIn(self.h("mnt/alpha-tmp") + "/ 下再运行", out["hookSpecificOutput"]["permissionDecisionReason"])


class MissingConfigTest(HookCase):
    route = None

    def test_claude_bash_denied(self):
        self.assert_claude_deny(self.claude_bash("ls -la"), "找不到路由表")

    def test_claude_hub_denied_too(self):
        self.assert_claude_deny(self.claude_bash("~/tools/hub status"), "#local")

    def test_claude_hash_local_still_works(self):
        rc, out, _ = self.claude_bash("#local ls -la")
        self.assertEqual(out["hookSpecificOutput"]["updatedInput"]["command"], "ls -la")

    def test_claude_grep_glob_denied(self):
        for tool in ("Grep", "Glob"):
            with self.subTest(tool=tool):
                self.assert_claude_deny(self.run_hook({"tool_name": tool, "tool_input": {"pattern": "x"},
                                                       "cwd": self.h("work")}), "配置有问题")

    def test_claude_other_tool_untouched(self):
        rc, out, _ = self.run_hook({"tool_name": "Read", "tool_input": {"file_path": "/x"}, "cwd": self.h("work")})
        self.assertEqual((rc, out), (0, None))

    def test_agy_denied(self):
        self.assert_agy(self.agy("ls -la"), "deny", "找不到路由表")

    def test_agy_hash_local_still_works(self):
        self.assertEqual(self.agy("#local ls")[1], {"decision": "allow", "overwrite": {"CommandLine": "ls"}})

    def test_claude_bad_json_input_fails_closed(self):
        rc, out, err = self.run_hook("{not json")
        self.assertEqual(rc, 2)
        self.assertIn("vy_remote hook 出错", err)


class BadConfigTest(HookCase):
    def check(self, route, needle):
        self.cfg.write_text(route if isinstance(route, str) else json.dumps(route), encoding="utf-8")
        self.assert_claude_deny(self.claude_bash("ls"), needle)
        self.assert_agy(self.agy("ls"), "deny", needle)

    def test_variants(self):
        bad_regex = json.loads(json.dumps(ROUTE))
        bad_regex["servers"][0]["path_pattern"] = "("
        no_hub = {k: v for k, v in ROUTE.items() if k != "hub_path"}
        bad_maps = json.loads(json.dumps(ROUTE))
        bad_maps["servers"][1]["mappings"] = [["only-one"]]
        no_servers = {k: v for k, v in ROUTE.items() if k != "servers"}
        for route, needle in (("{oops", "读不出来"), ("[]", "version"), (bad_regex, "格式不对"),
                              (no_hub, "hub_path"), (bad_maps, "mappings"), (no_servers, "servers 必须是非空列表"),
                              ({**ROUTE, "version": 2}, "version"), ({**ROUTE, "version": True}, "version"),
                              ({**ROUTE, "servers": {}}, "servers 必须是非空列表"),
                              ({**ROUTE, "servers": ""}, "servers 必须是非空列表"),
                              ({**ROUTE, "servers": []}, "servers 必须是非空列表"),
                              ({**ROUTE, "servers": [dict(ROUTE["servers"][0], import_pattern=5)]}, "import_pattern")):
            with self.subTest(needle=needle, route=str(route)[:40]):
                self.check(route, needle)


class RouteConfigGenTest(unittest.TestCase):
    FIX = ROOT / "tests" / "fixtures" / "basic" / "config"

    def test_from_fixture(self):
        d = teamcfg.hook_route_config(teamcfg.Config(ROOT, cfgdir=self.FIX), "/x/hub")
        self.assertEqual(d["version"], 1)
        self.assertEqual(d["hub_path"], "/x/hub")
        by = {s["host"]: s for s in d["servers"]}
        self.assertEqual(set(by), {"gpu1", "mac1"})
        self.assertEqual(by["gpu1"]["mappings"], [["work/gpu1", "/data/bob/workspace"]])
        self.assertEqual(by["gpu1"]["shell"], "bash -lc")
        self.assertEqual(by["mac1"]["tmp"], "work/mac1-tmp")
        self.assertIsNone(by["mac1"]["import_pattern"])

    def test_generated_pattern_and_tmp_required(self):
        import re
        with tempfile.TemporaryDirectory() as t:
            cfg = Path(t) / "config"
            shutil.copytree(self.FIX, cfg)
            p = cfg / "machines" / "gpu1.json"
            m = json.loads(p.read_text(encoding="utf-8"))
            m["route"].pop("path_pattern")
            p.write_text(json.dumps(m), encoding="utf-8")
            d = teamcfg.hook_route_config(teamcfg.Config(ROOT, cfgdir=cfg), "/x/hub")
            pat = re.compile([s for s in d["servers"] if s["host"] == "gpu1"][0]["path_pattern"])
            self.assertTrue(pat.search("ls work/gpu1/a") and pat.search("cat /data/bob/workspace/x"))
            self.assertFalse(pat.search("ls work/gpu10"))
            m["route"].pop("tmp")
            p.write_text(json.dumps(m), encoding="utf-8")
            with self.assertRaises(teamcfg.ConfigError):
                teamcfg.hook_route_config(teamcfg.Config(ROOT, cfgdir=cfg), "/x/hub")

    def test_generated_config_loads_in_hook(self):
        d = teamcfg.hook_route_config(teamcfg.Config(ROOT, cfgdir=self.FIX), "/x/hub")
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "r.json"
            p.write_text(json.dumps(d), encoding="utf-8")
            r = subprocess.run([sys.executable, "-I", str(HOOK)], capture_output=True, text=True,
                               input=json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls"}, "cwd": t}),
                               env={"HOME": t, "PATH": os.environ.get("PATH", ""), "VY_REMOTE_CONFIG": str(p)})
            self.assertEqual((r.returncode, r.stdout.strip()), (0, ""))


if __name__ == "__main__":
    unittest.main()
