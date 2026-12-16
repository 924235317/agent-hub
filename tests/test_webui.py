"""网页配置的后端（webui.Store）和 HTTP 层：全部在 --root 临时目录里，不碰真实配置和说明文件。"""
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.request
import urllib.error
from http.server import ThreadingHTTPServer as HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import webui  # noqa: E402

FIX = ROOT / "tests" / "fixtures" / "basic" / "config"


class StoreEnv(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hubweb-t-"))
        self.cfgdir = self.tmp / ROOT.relative_to(ROOT.anchor) / "config"
        shutil.copytree(FIX, self.cfgdir)
        self.store = webui.Store(str(self.tmp))
        self.real_mtimes = self.snapshot_real()

    def tearDown(self):
        self.assertEqual(self.snapshot_real(), self.real_mtimes, "真实的配置和说明文件不能被改")
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def snapshot_real():
        paths = [ROOT / "config", Path.home() / ".claude" / "settings.json", Path.home() / ".agent-hub" / "hooks"]
        out = {}
        for p in paths:
            for q in ([p] if p.is_file() else (sorted(p.rglob("*")) if p.is_dir() else [])):
                if q.is_file():
                    out[str(q)] = q.stat().st_mtime_ns
        return out

    def group(self):
        return json.loads((self.cfgdir / "groups" / "default.json").read_text(encoding="utf-8"))

    def lead_file(self):
        return self.tmp / "home/alice/proj/CLAUDE.md"

    def save(self, changes, versions=None):
        return self.store.apply(lambda: self.store.changes_to_files(changes), versions or self.store.versions(), "保存")


class StoreTest(StoreEnv):
    def test_state(self):
        s = self.store.state()
        self.assertEqual(s["active"], "default")
        self.assertEqual(set(s["groups"]), {"default", "alt"})
        self.assertIn("gpu1", s["group"]["agents"])
        self.assertFalse(s["prompts"]["reviewer"]["overridden"])
        self.assertIn("team.lead.name", s["placeholders"]["reviewer"])
        self.assertIn("site.agents_table", s["placeholders"]["lead"])
        self.assertEqual(s["perm_values"]["mode"], ["plan", "accept-edits", "auto"])

    def test_save_model_default_and_lead_regenerated(self):
        g = self.group()
        g["agents"]["gpu1"]["model"] = "default"
        res = self.save({"group": {"agents": g["agents"], "defaults": {"codex": {"model": "m-new", "effort": "low"}}}})
        self.assertTrue(res["ok"])
        self.assertEqual(self.group()["agents"]["gpu1"]["model"], "default")
        self.assertEqual(self.group()["defaults"]["codex"]["model"], "m-new")
        self.assertEqual(self.group()["lead"]["workdir"], "/home/alice/proj", "lead 关键字段保留磁盘值")
        self.assertIn("m-new（默认）", self.lead_file().read_text(encoding="utf-8"))
        self.assertTrue(all(w.startswith(str(self.tmp)) or w.startswith("config/") for w in res["written"]), res["written"])

    def test_invalid_rejected_and_nothing_written(self):
        g = self.group()
        g["agents"]["gpu1"]["role"] = "boss"
        before = (self.cfgdir / "groups" / "default.json").read_text(encoding="utf-8")
        with self.assertRaises(webui.WebError) as cm:
            self.save({"group": {"agents": g["agents"]}})
        self.assertEqual(cm.exception.status, 400)
        self.assertTrue(any("role" in e for e in cm.exception.errors))
        self.assertEqual((self.cfgdir / "groups" / "default.json").read_text(encoding="utf-8"), before)
        self.assertFalse(self.lead_file().exists())
        self.assertEqual(self.store.list_backups(), [])

    def test_lead_fields_not_editable(self):
        with self.assertRaises(webui.WebError):
            self.store.changes_to_files({"group": {"lead": {"workdir": "/etc"}}})

    def test_conflict_409(self):
        v = self.store.versions()
        self.save({"team_local": {"roles": {"reviewer": {"agy": {"mode": "plan"}}}}}, v)
        with self.assertRaises(webui.WebError) as cm:
            self.save({"team_local": None}, v)
        self.assertEqual(cm.exception.status, 409)

    def test_team_local_and_prompts(self):
        self.save({"team_local": {"roles": {"executor": {"codex": {"sandbox": "read-only"}}}},
                   "prompts": {"reviewer": "审核员 ${team.lead.name}", "lead": "# 负责人 ${team.lead.name}\n"}})
        self.assertTrue((self.cfgdir / "team.local.json").exists())
        self.assertEqual((self.cfgdir / "prompts" / "reviewer.md").read_text(encoding="utf-8"), "审核员 ${team.lead.name}")
        self.assertIn("# 负责人 Claude", self.lead_file().read_text(encoding="utf-8"))
        self.save({"prompts": {"reviewer": None}, "team_local": None})
        self.assertFalse((self.cfgdir / "prompts" / "reviewer.md").exists())
        self.assertFalse((self.cfgdir / "team.local.json").exists())

    def test_prompt_validation(self):
        bad = [({"reviewer": "${nope.x}"}, "模板缺少字段"),
               ({"reviewer": "   "}, "不能为空"),
               ({"lead": "x\n<!-- team:end -->\n"}, "team:end"),
               ({"executor": "x" * (64 * 1024 + 1)}, "超过")]
        for p, needle in bad:
            with self.subTest(p=list(p)):
                with self.assertRaises(webui.WebError) as cm:
                    self.save({"prompts": p})
                self.assertTrue(any(needle in e for e in cm.exception.errors), cm.exception.errors)
        with self.assertRaises(webui.WebError):
            self.store.changes_to_files({"prompts": {"../x": "a"}})

    def test_bad_team_local_rejected(self):
        with self.assertRaises(webui.WebError) as cm:
            self.save({"team_local": {"roles": {"reviewer": {"codex": {"sandbox": "root"}}}}})
        self.assertTrue(cm.exception.errors)

    def test_switch_group_and_restore_batch(self):
        v = self.store.versions()
        res = self.store.apply(lambda: self.store.changes_to_files({"active_group": "alt"}), v, "切换")
        self.assertEqual(self.store.active(), "alt")
        batch = res["backup"]
        self.assertEqual(self.store.list_backups()[0]["id"], batch)
        self.store.restore(batch, self.store.versions())
        self.assertEqual(self.store.active(), "default")
        self.assertEqual(len(self.store.list_backups()), 2, "恢复前当前状态也备份了一批")

    def test_restore_deletes_files_that_did_not_exist(self):
        res = self.save({"prompts": {"executor": "执行者 ${team.lead.name}"}})
        self.store.restore(res["backup"], self.store.versions())
        self.assertFalse((self.cfgdir / "prompts" / "executor.md").exists())

    def test_restore_rejects_bad_names(self):
        for b in ("../x", "20261216-000000-000000/../..", "abc"):
            with self.assertRaises(webui.WebError):
                self.store.restore(b, self.store.versions())

    def test_prune_keeps_20(self):
        for i in range(webui.KEEP_BATCHES + 3):
            self.save({"prompts": {"executor": f"执行者 {i}"}})
        self.assertEqual(len(self.store.list_backups()), webui.KEEP_BATCHES)

    def test_preview_writes_nothing(self):
        g = self.group()
        g["agents"]["gpu1"]["max_running"] = 9
        res = self.store.plan(self.store.changes_to_files({"group": {"agents": g["agents"]}}))
        self.assertTrue(res["ok"])
        self.assertTrue(any("max_running" in d["diff"] or "9" in d["diff"] for d in res["diffs"]))
        self.assertEqual(self.group()["agents"]["gpu1"]["max_running"], 3)
        self.assertFalse(self.lead_file().exists())

    def test_existing_lead_file_without_markers_refused(self):
        self.lead_file().parent.mkdir(parents=True)
        self.lead_file().write_text("手写的说明\n", encoding="utf-8")
        with self.assertRaises(webui.WebError) as cm:
            self.save({"prompts": {"executor": "执行者"}})
        self.assertIn("没有标记段", " ".join(cm.exception.errors))
        self.assertFalse((self.cfgdir / "prompts" / "executor.md").exists())


class StoreReviewR1Test(StoreEnv):
    """代码审核 r1 补的回归测试。"""

    def home(self, rel):
        return self.tmp / Path.home().relative_to("/") / rel

    def test_noop_save_writes_nothing(self):
        s = self.store.state()
        self.save({"group": {"agents": s["group"]["agents"], "defaults": None, "lead_fallback": None},
                   "team_local": None, "prompts": {}})  # 先把 hook、说明文件生成出来
        before = (self.cfgdir / "groups" / "default.json").read_text(encoding="utf-8")
        n = len(self.store.list_backups())
        res = self.save({"group": {"agents": s["group"]["agents"], "defaults": None, "lead_fallback": None},
                         "team_local": None, "prompts": {"executor": s["prompts"]["executor"]["text"]}})
        self.assertEqual((res["written"], res["backup"]), ([], None))
        self.assertEqual(len(self.store.list_backups()), n)
        self.assertEqual((self.cfgdir / "groups" / "default.json").read_text(encoding="utf-8"), before)
        self.assertFalse((self.cfgdir / "team.local.json").exists())

    def test_prompt_only_change_keeps_group_file_format(self):
        before = (self.cfgdir / "groups" / "default.json").read_text(encoding="utf-8")
        s = self.store.state()
        res = self.save({"group": {"agents": s["group"]["agents"]}, "prompts": {"executor": "执行者"}})
        self.assertNotIn("config/groups/default.json", res["written"])
        self.assertEqual((self.cfgdir / "groups" / "default.json").read_text(encoding="utf-8"), before)

    def test_names_with_newline_rejected(self):
        g = self.group()
        g["agents"]["gpu1\n"] = g["agents"].pop("gpu1")
        with self.assertRaises(webui.WebError):
            self.store.changes_to_files({"group": {"agents": g["agents"]}})
        with self.assertRaises(webui.WebError):
            self.store.changes_to_files({"active_group": "alt\n"})
        with self.assertRaises(webui.WebError):
            self.store.restore("20261216-000000-000000\n", self.store.versions())

    def test_team_local_must_be_object(self):
        for bad in ([], "", 0):
            with self.assertRaises(webui.WebError):
                self.store.changes_to_files({"team_local": bad})

    def test_hook_and_lead_outputs(self):
        self.save({"prompts": {"executor": "执行者"}})
        hook = self.home(".agent-hub/hooks/vy_remote.py")
        self.assertTrue(hook.exists())
        self.assertTrue(hook.stat().st_mode & 0o111, "hook 脚本要可执行")
        route = json.loads(self.home(".agent-hub/hooks/vy_remote.json").read_text(encoding="utf-8"))
        self.assertIn("gpu1", json.dumps(route))
        self.assertIn("vy_remote.py", self.home(".claude/settings.json").read_text(encoding="utf-8"))

    def test_lead_fallback_writes_second_file(self):
        self.save({"group": {"lead_fallback": {"type": "agy", "name": "Agy"}}})
        self.assertEqual(self.group()["lead"]["fallback"], {"type": "agy", "name": "Agy"})
        self.assertTrue((self.tmp / "home/alice/proj/AGENTS.md").exists())
        self.save({"group": {"lead_fallback": None}})
        self.assertNotIn("fallback", self.group()["lead"])

    def test_restore_regenerates_lead_file(self):
        self.save({"prompts": {"lead": "# 旧规则 ${team.lead.name}\n"}})
        res = self.save({"prompts": {"lead": "# 新规则 ${team.lead.name}\n"}})
        self.assertIn("新规则", self.lead_file().read_text(encoding="utf-8"))
        self.store.restore(res["backup"], self.store.versions())
        self.assertIn("旧规则", self.lead_file().read_text(encoding="utf-8"))
        self.assertNotIn("新规则", self.lead_file().read_text(encoding="utf-8"))

    def test_nested_cwd_refused(self):
        g = self.group()
        g["lead"]["type"] = "codex"  # 负责人读 AGENTS.md，本机 codex agent 也读 AGENTS.md
        (self.cfgdir / "groups" / "default.json").write_text(json.dumps(g), encoding="utf-8")
        g["agents"]["lc"] = {"machine": "local", "type": "codex", "role": "executor", "model": None, "effort": None,
                             "max_running": 1, "cwd": "/home/alice/proj/sub"}
        with self.assertRaises(webui.WebError) as cm:
            self.save({"group": {"agents": g["agents"]}})
        self.assertIn("派活目录", " ".join(cm.exception.errors))
        self.assertNotIn("lc", self.group()["agents"])

    def test_capture_never_commits(self):
        cap = webui.Capture(str(self.tmp))
        with self.assertRaises(RuntimeError):
            cap.commit(Path("/x"), "y")
        with self.assertRaises(RuntimeError):
            cap.remove(Path("/x"))


class FakeRunner:
    """按机器返回假的探测输出。"""

    def __init__(self, outputs):
        self.outputs, self.calls = outputs, []

    def _out(self, key, script):
        self.calls.append((key, script))
        return self.outputs[key]

    def local(self, script, timeout=None):
        return self._out("local", script)

    def ssh(self, alias, script, timeout=None):
        return self._out(alias, script)


def probe_out(codex=None, agy=None):
    import base64
    b = lambda s: base64.b64encode(s.encode()).decode()
    lines = ["欢迎", "__HUB_BEGIN__"]
    if codex is not None:
        lines.append("codex_models=" + b(json.dumps({"models": [{"slug": s, "supported_reasoning_levels":
                                                                 [{"effort": "low"}, {"effort": "high"}]} for s in codex]})))
    if agy is not None:
        lines.append("agy_models=" + b("".join(f"{m}\t{m.upper()}\n" for m in agy)))
    lines.append("__HUB_END__")
    return 0, "\n".join(lines) + "\n", ""


class RefreshModelsTest(StoreEnv):
    def test_refresh_writes_only_models(self):
        ssh_gpu1 = json.loads((self.cfgdir / "machines" / "gpu1.json").read_text(encoding="utf-8"))["ssh"]
        ssh_mac1 = json.loads((self.cfgdir / "machines" / "mac1.json").read_text(encoding="utf-8"))["ssh"]
        before_gpu1 = json.loads((self.cfgdir / "machines" / "gpu1.json").read_text(encoding="utf-8"))
        self.store.runner = FakeRunner({"local": probe_out(agy=["g-1", "g-2"]),
                                        ssh_gpu1: probe_out(codex=["c-9"], agy=[]),
                                        ssh_mac1: (255, "", "ssh: connect timed out")})
        res = self.store.refresh_models()
        self.assertEqual(res["machines"]["local"], {"agy": 2})
        self.assertIn("error", res["machines"]["mac1"])
        self.assertIn("没查到模型", res["machines"]["gpu1"]["note"])
        local = json.loads((self.cfgdir / "machines" / "local.json").read_text(encoding="utf-8"))
        self.assertEqual([m["id"] for m in local["models"]["agy"]], ["g-1", "g-2"])
        gpu1 = json.loads((self.cfgdir / "machines" / "gpu1.json").read_text(encoding="utf-8"))
        self.assertEqual(gpu1["models"]["codex"], [{"id": "c-9", "efforts": ["low", "high"]}])
        self.assertEqual({k: v for k, v in gpu1.items() if k != "models"},
                         {k: v for k, v in before_gpu1.items() if k != "models"}, "只改 models 字段")
        s = self.store.state()
        self.assertEqual(s["machines"]["gpu1"]["models"]["codex"][0]["id"], "c-9")

    def test_one_machine_error_does_not_lose_others(self):
        class Boom(FakeRunner):
            def ssh(self, alias, script, timeout=None):
                raise OSError("没有 ssh")
        self.store.runner = Boom({"local": probe_out(agy=["g-1"])})
        res = self.store.refresh_models()
        self.assertEqual(res["machines"]["local"], {"agy": 1})
        self.assertIn("没有 ssh", res["machines"]["gpu1"]["error"])

    def test_script_lists_models_only(self):
        s = webui.models_script({"http": "http://127.0.0.1:7897"})
        self.assertIn("codex debug models", s)
        self.assertIn("agy models", s)
        self.assertIn("127.0.0.1:7897", s)
        self.assertNotIn("login status", s)


class TokenFileTest(StoreEnv):
    def test_created_once_private_and_stable(self):
        tf = webui.TokenFile(self.cfgdir)
        t1 = tf.get()
        self.assertRegex(t1, r"^[A-Za-z0-9_-]{20,}$")
        self.assertEqual((self.cfgdir / "web.token").stat().st_mode & 0o777, 0o600)
        self.assertEqual(webui.TokenFile(self.cfgdir).get(), t1, "重启后口令不变")

    def test_rotate_takes_effect_without_restart(self):
        tf = webui.TokenFile(self.cfgdir)
        t1 = tf.get()
        t2 = webui.TokenFile(self.cfgdir).create(replace=True)
        self.assertNotEqual(t1, t2)
        self.assertEqual(tf.get(), t2, "开着的服务按文件取当前口令")

    def test_loose_permissions_tightened_and_bad_content_refused(self):
        tf = webui.TokenFile(self.cfgdir)
        tf.get()
        os.chmod(self.cfgdir / "web.token", 0o644)
        tf.get()
        self.assertEqual((self.cfgdir / "web.token").stat().st_mode & 0o777, 0o600)
        (self.cfgdir / "web.token").write_text("short\n")
        with self.assertRaises(webui.TokenError):
            webui.TokenFile(self.cfgdir).get()
        with self.assertRaises(SystemExit):
            webui.main(["--root", str(self.tmp), "--show-url"])

    def test_concurrent_get_never_empty(self):
        tf = webui.TokenFile(self.cfgdir)
        got, errs = [], []

        def worker(i):
            try:
                got.append(tf.create(replace=True) if i % 5 == 0 else tf.get())
            except Exception as e:  # noqa: BLE001
                errs.append(e)
        ts = [threading.Thread(target=worker, args=(i,)) for i in range(40)]
        [x.start() for x in ts]
        [x.join() for x in ts]
        self.assertEqual(errs, [])
        self.assertTrue(all(got))
        self.assertEqual([p.name for p in self.cfgdir.glob(".web.token.*")], [], "不留临时文件")

    def test_token_not_copied_to_preview_tmp(self):
        webui.TokenFile(self.cfgdir).get()
        import unittest.mock as um
        made = []
        real_mkdtemp = webui.tempfile.mkdtemp

        def mk(**kw):
            made.append(real_mkdtemp(**kw))
            return made[-1]
        with um.patch.object(webui.tempfile, "mkdtemp", mk), um.patch.object(webui.shutil, "rmtree", lambda *a, **k: None):
            self.store.plan({})
        seen = {"has": (Path(made[0]) / "config" / "web.token").exists()}
        self.assertTrue((Path(made[0]) / "config" / "groups").is_dir())
        shutil.rmtree(made[0])
        self.assertFalse(seen["has"])

    def test_cli_show_and_new(self):
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            webui.main(["--root", str(self.tmp), "--show-url"])
            webui.main(["--root", str(self.tmp), "--show-url"])
        a, b = out.getvalue().split()
        self.assertEqual(a, b)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            webui.main(["--root", str(self.tmp), "--new-token"])
        self.assertNotIn(a.split("token=")[1], out.getvalue())

    def test_http_uses_current_file_token(self):
        tf = webui.TokenFile(self.cfgdir)
        srv = HTTPServer(("127.0.0.1", 0), webui.make_handler(self.store, tf.get))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            def get(tok):
                r = urllib.request.Request(f"http://127.0.0.1:{srv.server_port}/api/state", headers={"X-Hub-Token": tok})
                try:
                    return urllib.request.urlopen(r).status
                except urllib.error.HTTPError as e:
                    return e.code
            old = tf.get()
            self.assertEqual(get(old), 200)
            new = webui.TokenFile(self.cfgdir).create(replace=True)
            self.assertEqual(get(old), 401)
            self.assertEqual(get(new), 200)
        finally:
            srv.shutdown()
            srv.server_close()


class HttpTest(StoreEnv):
    def setUp(self):
        super().setUp()
        self.srv = HTTPServer(("127.0.0.1", 0), webui.make_handler(self.store, "tok"))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_port}"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        super().tearDown()

    def req(self, path, body=None, token="tok", host=None):
        r = urllib.request.Request(self.base + path, data=None if body is None else json.dumps(body).encode(),
                                   method="GET" if body is None else "POST")
        if token:
            r.add_header("X-Hub-Token", token)
        if host:
            r.add_header("Host", host)
        try:
            with urllib.request.urlopen(r) as resp:
                return resp.status, json.loads(resp.read() or b"{}") if path.startswith("/api") else resp.read()
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def test_token_required_everywhere(self):
        self.assertEqual(self.req("/api/state", token=None)[0], 401)
        self.assertEqual(self.req("/api/state", token="bad")[0], 401)
        self.assertEqual(self.req("/api/save", {"changes": {}}, token=None)[0], 401)
        self.assertEqual(self.req("/api/state")[0], 200)

    def test_host_checked(self):
        self.assertEqual(self.req("/api/state", host="evil.example:80")[0], 403)
        self.assertEqual(self.req("/api/state", host="localhost:1234")[0], 200)

    def test_save_flow_and_conflict(self):
        st, s = self.req("/api/state")
        ag = s["group"]["agents"]
        ag["mac1"]["max_running"] = 5
        st, p = self.req("/api/preview", {"changes": {"group": {"agents": ag}}})
        self.assertTrue(p["ok"])
        self.assertNotIn("_outputs", p)
        st, r = self.req("/api/save", {"changes": {"group": {"agents": ag}}, "versions": s["versions"]})
        self.assertEqual(st, 200, r)
        st, r = self.req("/api/save", {"changes": {"group": {"agents": ag}}, "versions": s["versions"]})
        self.assertEqual(st, 409)

    def raw(self, path, body: bytes, headers):
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_port, timeout=5)
        c.putrequest("POST", path)
        for k, v in headers.items():
            c.putheader(k, v)
        c.endheaders()
        if body:
            c.send(body)
        r = c.getresponse()
        st = r.status
        c.close()
        return st

    def test_bad_content_length_and_non_object(self):
        h = {"X-Hub-Token": "tok", "Host": "127.0.0.1"}
        self.assertEqual(self.raw("/api/preview", b"", dict(h, **{"Content-Length": "-1"})), 400)
        self.assertEqual(self.raw("/api/preview", b"", dict(h, **{"Content-Length": "abc"})), 400)
        self.assertEqual(self.req("/api/preview", [])[0], 400)
        self.assertEqual(self.req("/api/save", "x")[0], 400)

    def test_host_variants(self):
        self.assertEqual(self.req("/api/state", host="LOCALHOST:8765")[0], 200)
        self.assertEqual(self.req("/api/state", host="[::1]evil.com")[0], 403)
        self.assertEqual(self.req("/api/state", host="[::1]:8765")[0], 200)

    def test_switch_restore_backups_over_http(self):
        st, s = self.req("/api/state")
        st, r = self.req("/api/active_group", {"name": "alt", "versions": s["versions"]})
        self.assertEqual(st, 200, r)
        st, b = self.req("/api/backups")
        self.assertEqual(b["backups"][0]["id"], r["backup"])
        st, s = self.req("/api/state")
        self.assertEqual(s["active"], "alt")
        st, r2 = self.req("/api/restore", {"batch": r["backup"], "versions": s["versions"]})
        self.assertEqual(st, 200, r2)
        self.assertEqual(self.req("/api/state")[1]["active"], "default")

    def test_body_limit(self):
        st = self.raw("/api/preview", b"", {"X-Hub-Token": "tok", "Host": "127.0.0.1",
                                            "Content-Length": str(webui.MAX_BODY + 10)})
        self.assertEqual(st, 413)  # 不读请求体就拒绝


if __name__ == "__main__":
    unittest.main()
