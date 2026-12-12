"""审核员自己读代码：--diff 生成 diff 文件、--read 放开目录、agy 用 --add-dir，以及对换备用的影响。"""
import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from test_failover import FailoverEnv  # noqa: E402
from test_fallback import Q, ns  # noqa: E402


class ReviewReadTest(FailoverEnv):
    def setUp(self):
        super().setUp()
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        g = lambda *a: subprocess.run(["git", "-C", str(self.repo), *a], check=True, capture_output=True)
        g("init", "-q", "-b", "main")
        (self.repo / "a.py").write_text("x = 1\n")
        g("add", "a.py")
        g("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
        g("checkout", "-qb", "feature")
        (self.repo / "a.py").write_text("x = 2\n")
        g("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "change x")

    def test_diff_file_generated_and_agy_can_read_it(self):
        rc, _ = self.start("la", repo=str(self.repo), diff="main..feature", read=[str(self.work)], text="审一下 x 的改动")
        self.assertEqual(rc, 0, self.err.getvalue())
        s = self.only("la")
        diff = Path(s["diff_file"]).read_text()
        self.assertIn("change x", diff)
        self.assertIn("-x = 1", diff)
        self.assertIn("+x = 2", diff)
        call = self.call("agy", 1)
        argv = call["argv"]
        dirs = [argv[i + 1] for i, x in enumerate(argv) if x == "--add-dir"]
        self.assertEqual(dirs, [str(self.work), str(Path(s["diff_file"]).parent)])
        self.assertIn("plan", argv, "仍然是只读模式")
        self.assertIn(s["diff_file"], call["prompt"])
        self.assertIn("[审核材料：hub 自动附加]", call["prompt"])
        self.assertNotIn("+x = 2", call["prompt"], "代码不贴进提示，由审核员自己读")
        self.assertEqual(s["cwd"], str(self.repo), "仓库就是工作区")
        self.assertFalse(s["portable"])

    def test_later_turns_keep_read_access_without_repeating_note(self):
        self.start("la", read=[str(self.work)], text="R1")
        sid = self.only("la")["id"]
        self.run_cmd(self.hub.cmd_send, ns(session=sid, text="R2"))
        self.assertIn("--add-dir", self.call("agy", 2)["argv"])
        self.assertNotIn("[审核材料：hub", self.call("agy", 2)["prompt"])

    def test_bad_range_not_started(self):
        rc, _ = self.start("la", repo=str(self.repo), diff="main..nope")
        self.assertIn("生成 diff 失败", str(rc))
        self.assertEqual(self.only("la")["turns"][0]["status"], "not_started")

    def test_argument_checks(self):
        self.assertIn("需要 --repo", str(self.start("la", diff="main..feature")[0]))
        self.assertIn("绝对路径", str(self.start("la", read=["rel/dir"])[0]))

    def test_codex_reviewer_gets_no_add_dir(self):
        rc, _ = self.start("lc2", repo=str(self.repo), diff="main..feature")
        self.assertEqual(rc, 0, self.err.getvalue())
        argv = " ".join(self.call("codex", 1)["argv"])
        self.assertNotIn("--add-dir", argv)
        self.assertIn("--sandbox read-only", argv)

    def test_review_with_read_access_never_crosses_machines(self):
        self.modes("agy", "geo")
        rc, _ = self.start("la", read=[str(self.work)])
        self.assertEqual(rc, 4, "本机审核员不可用，又不能换机器：没有备用")
        self.assertFalse([s for s in self.sessions().values() if s["agent"] == "ga"])

    def test_same_machine_backup_keeps_read_access(self):
        """远程机器上的审核员不可用：同机器的 codex 只读接手，diff 文件和仓库照样能用。"""
        self.modes("agy", "geo")
        rc, _ = self.start("ga", repo=str(self.repo), diff="main..feature", text="审 x")
        self.assertEqual(rc, 0, self.err.getvalue())
        a, b = self.only("ga"), self.only("gx")
        self.assertEqual((b["role"], b["sandbox"], b["cwd"]), ("reviewer", "read-only", str(self.repo)))
        self.assertEqual(b["diff_file"], a["diff_file"])
        self.assertTrue(Path(a["diff_file"]).exists())
        self.assertIn(a["diff_file"], self.call("codex", 1)["prompt"])
        self.assertEqual(self.call("codex", 1)["prompt"].count("[审核材料：hub"), 1, "说明只出现一次")
        self.assertFalse([s for s in self.sessions().values() if s["agent"] == "la"], "不换到别的机器")

    def agy_dirs(self, n):
        argv = self.call("agy", n)["argv"]
        return [argv[i + 1] for i, x in enumerate(argv) if x == "--add-dir"]

    def test_header_with_tilde_range_has_no_stray_quotes(self):
        rc, _ = self.start("la", repo=str(self.repo), diff="HEAD~1..HEAD")
        self.assertEqual(rc, 0, self.err.getvalue())
        first = Path(self.only("la")["diff_file"]).read_text().splitlines()[0]
        self.assertEqual(first, f"# git diff HEAD~1..HEAD（仓库 {self.repo}，由 hub 生成）")

    def test_hostile_text_is_not_executed(self):
        evil = self.tmp / "pwned"
        rc, _ = self.start("la", repo=str(self.repo), diff=f'main..feature"; touch {evil}; "')
        self.assertFalse(evil.exists())
        self.assertIn("生成 diff 失败", str(rc))

    def test_missing_repo_is_not_created(self):
        ghost = self.tmp / "no-such-repo"
        rc, _ = self.start("la", repo=str(ghost), diff="main..feature")
        self.assertIn("目录不存在", str(rc))
        self.assertFalse(ghost.exists(), "用户写错的路径不能替它建出来")
        rc, _ = self.start("la", name="r2", repo=str(ghost))
        self.assertFalse(ghost.exists())

    def test_missing_read_dir_refused(self):
        rc, _ = self.start("la", read=[str(self.tmp / "nope")])
        self.assertIn("目录不存在", str(rc))

    def test_repo_outside_workspace_is_opened(self):
        rc, _ = self.start("la", cwd=str(self.work), repo=str(self.repo), diff="main..feature")
        self.assertEqual(rc, 0, self.err.getvalue())
        self.assertIn(str(self.repo), self.agy_dirs(1))

    def test_relative_repo_refused_with_diff(self):
        self.assertIn("绝对路径", str(self.start("la", repo="rel", diff="main..feature")[0]))

    def test_predispatch_backup_agy_gets_add_dirs(self):
        """codex 审核员额度不够，派活前换成同机器的 agy：agy 要带上 --add-dir。"""
        self.quotas["lc2"] = Q(1)
        g = json.loads((self.tmp / "config" / "groups" / "fb.json").read_text())
        g["agents"]["lc2"]["fallback"] = ["la"]
        (self.tmp / "config" / "groups" / "fb.json").write_text(json.dumps(g))
        self.hub._configs.clear()
        rc, _ = self.start("lc2", repo=str(self.repo), diff="main..feature", read=[str(self.work)])
        self.assertEqual(rc, 0, self.err.getvalue())
        s = self.only("la")
        self.assertEqual(self.agy_dirs(1), [str(self.work), str(Path(s["diff_file"]).parent)])
        self.assertEqual(self.call("agy", 1)["prompt"].count("[审核材料：hub"), 1)
        self.assertEqual([x["agent"] for x in self.sessions().values()], ["la"], "派活前就换了，原审核员没有启动")

    def test_second_turn_takeover_keeps_files(self):
        self.start("ga", repo=str(self.repo), diff="main..feature", text="R1")
        a = self.only("ga")
        self.modes("agy", "ok", "geo")
        rc, _ = self.run_cmd(self.hub.cmd_send, ns(session=a["id"], text="R2"))
        self.assertEqual(rc, 0, self.err.getvalue())
        b = self.only("gx")
        self.assertEqual(b["diff_file"], a["diff_file"])
        p = self.call("codex", 1)["prompt"]
        self.assertIn(a["diff_file"], p, "第 1 轮的请求（含材料说明）附在交接里")
        self.assertIn("R2", p.split("[这一步的原请求]")[1])

    def test_legacy_mode_refuses(self):
        import shutil
        shutil.rmtree(self.tmp / "config")
        self.hub._configs.clear()
        (self.tmp / "hosts.json").write_text(json.dumps({"la": {"type": "agy", "bin": "agy", "default_cwd": str(self.work)}}))
        rc, _ = self.start("la", group=None, read=[str(self.work)])
        self.assertIn("需要 config/", str(rc))

if __name__ == "__main__":
    unittest.main()
