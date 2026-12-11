"""quota.py 的测试：解析用远程机器上实测的输出（已去掉账户信息）；codex 查询脚本用假的 codex 程序端到端跑。"""
import calendar
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import quota  # noqa: E402

NOW = calendar.timegm((2026, 12, 8, 7, 30, 0, 0, 0, 0))

CODEX_RESULT = {"id": 2, "result": {"ordinaryUsageAllowed": True, "rateLimits": {
    "limitId": "codex", "primary": {"usedPercent": 50, "windowDurationMins": 10080, "resetsAt": 1797090207},
    "secondary": None, "planType": "prolite", "rateLimitReachedType": None}}}

AGY_USAGE = {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [
    {"name": "Gemini Models", "buckets": [
        {"id": "gemini-weekly", "name": "Weekly Limit Remaining", "window": "weekly",
         "remaining_fraction": 0.8170104026794434, "reset_time": "2026-12-13T00:11:03Z"},
        {"id": "gemini-5h", "name": "Five Hour Limit Remaining", "window": "5h",
         "remaining_fraction": 0.9602188467979431, "reset_time": "2026-12-08T12:14:11Z"}]},
    {"name": "Claude and GPT models", "buckets": [
        {"id": "3p-weekly", "name": "Weekly Limit Remaining", "window": "weekly", "remaining_fraction": 0.02,
         "reset_time": "1970-01-01T00:00:00Z"},
        {"id": "3p-5h", "name": "Five Hour Limit Remaining", "window": "5h", "remaining_fraction": 1,
         "reset_time": "1970-01-01T00:00:00Z"}]}]}}}

CLAUDE_TEXT = ("You are currently using your subscription.\n\n"
               "Current session: 33% used · resets Dec 8, 11:20am (UTC)\n"
               "Current week (all models): 55% used · resets Dec 12, 9am (UTC)\n")


def banner(s):
    return "Last login: somewhere\nwelcome\n" + s


class ParseTest(unittest.TestCase):
    def test_codex(self):
        r = quota.parse_codex(banner(quota.MARK + json.dumps(CODEX_RESULT)), NOW)
        self.assertTrue(r["ok"])
        self.assertEqual(r["windows"], [{"name": "周窗口", "remaining": 50.0, "resets_at": 1797090207}])
        self.assertIs(r["allowed"], True)

    def test_codex_errors(self):
        auth = {"id": 2, "error": {"code": -32600, "message": "codex account authentication required to read rate limits"}}
        self.assertEqual(quota.parse_codex(quota.MARK + json.dumps(auth))["reason"], "auth")
        self.assertEqual(quota.parse_codex(quota.MARK + '{"timeout": true}')["reason"], "timeout")
        self.assertEqual(quota.parse_codex("no marker here")["reason"], "parse")
        bad = {"id": 2, "result": {"rateLimits": {"primary": {"usedPercent": "x"}}}}
        self.assertEqual(quota.parse_codex(quota.MARK + json.dumps(bad))["reason"], "parse")

    def test_codex_not_allowed_is_exhausted(self):
        d = json.loads(json.dumps(CODEX_RESULT))
        d["result"]["ordinaryUsageAllowed"] = False
        r = quota.parse_codex(quota.MARK + json.dumps(d))
        self.assertEqual(quota.status(r, 5), "exhausted")

    def test_codex_reached_type_is_exhausted(self):
        d = json.loads(json.dumps(CODEX_RESULT))
        d["result"]["rateLimits"]["rateLimitReachedType"] = "rate_limit_reached"
        r = quota.parse_codex(quota.MARK + json.dumps(d))
        self.assertEqual(quota.status(r, 5), "exhausted")
        self.assertIn("rateLimitReachedType", quota.describe(r))

    def test_agy_category_filter(self):
        out = banner(quota.MARK + "\n" + json.dumps(AGY_USAGE) + "\n" + quota.RC_MARK + "0\n")
        g = quota.parse_agy(out, None, NOW)
        self.assertEqual([round(w["remaining"], 1) for w in g["windows"]], [81.7, 96.0])
        self.assertEqual(g["windows"][1]["resets_at"], calendar.timegm((2026, 12, 8, 12, 14, 11, 0, 0, 0)))
        self.assertEqual(quota.status(g, 5), "ok")
        p = quota.parse_agy(out, "claude-opus-5-5", NOW)
        self.assertEqual(quota.status(p, 5), "low", "Claude/GPT 类别周额度剩 2%")
        self.assertIsNone(p["windows"][0]["resets_at"], "1970 当作重置时间未知")

    def test_agy_not_logged_in(self):
        out = (quota.MARK + "\nError: Please sign in to view account usage. Launch the CLI without arguments to sign in.\n"
               + quota.RC_MARK + "1\n")
        r = quota.parse_agy(out)
        self.assertEqual((r["ok"], r["reason"]), (False, "auth"))

    def test_claude(self):
        r = quota.parse_claude_usage(CLAUDE_TEXT, NOW)
        self.assertEqual([w["remaining"] for w in r["windows"]], [67.0, 45.0])
        self.assertEqual(r["windows"][0]["resets_at"], calendar.timegm((2026, 12, 8, 11, 20, 0, 0, 0, 0)))
        self.assertEqual(r["windows"][1]["resets_at"], calendar.timegm((2026, 12, 12, 9, 0, 0, 0, 0, 0)))

    def test_claude_year_rollover_and_extra_week_lines(self):
        now = calendar.timegm((2026, 12, 30, 12, 0, 0, 0, 0, 0))
        text = ("Current session: 10% used · resets Jan 2, 3pm (UTC)\n"
                "Current week (all models): 20% used · resets Dec 31, 12am (UTC)\n"
                "Current week (Opus): 97% used · resets Jan 3, 12pm (UTC)\n")
        r = quota.parse_claude_usage(text, now)
        self.assertEqual(r["windows"][0]["resets_at"], calendar.timegm((2027, 1, 2, 15, 0, 0, 0, 0, 0)))
        self.assertEqual(r["windows"][1]["resets_at"], calendar.timegm((2026, 12, 31, 0, 0, 0, 0, 0, 0)))
        self.assertEqual(r["windows"][2]["resets_at"], calendar.timegm((2027, 1, 3, 12, 0, 0, 0, 0, 0)))
        self.assertEqual(quota.status(r, 5), "low", "单独限额的那一行剩 3%，也算不够")

    def test_claude_non_utc_and_garbage(self):
        r = quota.parse_claude_usage("Current session: 5% used · resets Dec 8, 11:20am (PST)\n", NOW)
        self.assertIsNone(r["windows"][0]["resets_at"])
        self.assertEqual(quota.parse_claude_usage("hello")["reason"], "parse")


class ChooseTest(unittest.TestCase):
    @staticmethod
    def q(*remaining, allowed=None, reset=None):
        return {"ok": True, "allowed": allowed,
                "windows": [{"name": f"w{i}", "remaining": r, "resets_at": reset} for i, r in enumerate(remaining)]}

    FAIL = {"ok": False, "reason": "timeout", "detail": "x"}

    def test_original_ok(self):
        self.assertEqual(quota.choose([("a", self.q(50, 6)), ("b", self.q(90))], 5)["pick"], "a")

    def test_low_switches_to_first_ok_fallback(self):
        r = quota.choose([("a", self.q(50, 3)), ("b", self.q(4)), ("c", self.q(80))], 5)
        self.assertEqual(r["pick"], "c")
        self.assertIn("a 剩余 3%", r["reason"])
        self.assertIn("改用 c", r["reason"])

    def test_original_query_failed_dispatches_original(self):
        r = quota.choose([("a", self.FAIL), ("b", self.q(90))], 5)
        self.assertEqual(r["pick"], "a")
        self.assertIn("超时", r["warnings"][0])

    def test_all_low_picks_most_remaining_not_exhausted(self):
        r = quota.choose([("a", self.q(2)), ("b", self.q(4)), ("c", self.q(0))], 5)
        self.assertEqual(r["pick"], "b")
        self.assertTrue(any("剩余最多" in w for w in r["warnings"]))

    def test_all_exhausted_errors_with_reset_times(self):
        r = quota.choose([("a", self.q(0, reset=NOW + 3600)), ("b", self.q(50, allowed=False))], 5)
        self.assertIsNone(r["pick"])
        self.assertIn("都用完了", r["error"])
        self.assertIn("ordinaryUsageAllowed=false", r["error"])

    def test_exhausted_original_unknown_backup(self):
        r = quota.choose([("a", self.q(0)), ("b", self.FAIL)], 5)
        self.assertEqual(r["pick"], "b")

    def test_threshold_zero_never_low(self):
        self.assertEqual(quota.status(self.q(0.5), 0), "ok")


class CacheTest(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.c = quota.Cache(self.d, ttl=300)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.d)

    def test_ttl_reset_and_failures(self):
        qt = {"ok": True, "allowed": None, "fetched_at": NOW, "windows": [{"name": "w", "remaining": 50, "resets_at": NOW + 100}]}
        self.c.put("k", qt)
        self.assertIsNotNone(self.c.get("k", NOW + 50))
        self.assertIsNone(self.c.get("k", NOW + 150), "过了重置时间作废")
        self.c.put("k", dict(qt, windows=[]))
        self.assertIsNone(self.c.get("k", NOW + 301), "过了 TTL 作废")
        self.c.put("f", {"ok": False, "reason": "timeout", "detail": ""})
        self.assertIsNone(self.c.get("f", NOW), "查询失败不写缓存")

    def test_exhausted_mark_survives_fresh(self):
        self.c.mark_exhausted("k", NOW + 7200, "hit limit", now=NOW)
        calls = []
        r = quota.get_quota(self.c, "k", lambda: calls.append(1) or {"ok": True, "windows": [], "allowed": None},
                            fresh=True, now=NOW + 60)
        self.assertEqual(calls, [], "已耗尽标记在重置前不重新查")
        self.assertEqual(quota.status(r, 5), "exhausted")
        self.assertIn("hit limit", quota.describe(r))
        self.assertIn(quota.fmt_time(NOW + 7200), quota.describe(r))
        self.assertNotIn("ordinaryUsageAllowed", quota.describe(r))
        self.assertIsNone(self.c.get("k", NOW + 7201))
        err = quota.choose([("a", r)], 5)["error"]
        self.assertIn("hit limit", err)
        self.assertIn(quota.fmt_time(NOW + 7200), err, "拒派时列出重置时间")

    def test_exhausted_mark_unknown_reset_uses_default(self):
        self.c.mark_exhausted("k", None, "x", now=NOW)
        self.assertIsNotNone(self.c.get("k", NOW + quota.EXHAUSTED_TTL - 1))
        self.assertIsNone(self.c.get("k", NOW + quota.EXHAUSTED_TTL + 1))

    def test_keys(self):
        self.assertEqual(quota.cache_key("gpu1", "codex", "gpt-x"), "gpu1__codex")
        self.assertEqual(quota.cache_key("gpu1", "agy", None), "gpu1__agy__gemini")
        self.assertEqual(quota.cache_key("gpu1", "agy", "claude-opus-5-5"), "gpu1__agy__3p")


FAKE_CODEX = r'''#!/usr/bin/env python3
import json, sys, os
mode = os.environ.get("FAKE_MODE", "ok")
inited = False
for line in sys.stdin:
    m = json.loads(line)
    if m.get("method") == "initialize":
        print(json.dumps({"method": "noise/notification", "params": {}}), flush=True)
        print(json.dumps({"id": m["id"], "result": {"userAgent": "fake"}}), flush=True)
    elif m.get("method") == "initialized":
        inited = True
    elif m.get("method") == "account/rateLimits/read":
        if mode == "auth":
            print(json.dumps({"id": m["id"], "error": {"code": -32600, "message": "codex account authentication required to read rate limits"}}), flush=True)
        elif not inited:
            print(json.dumps({"id": m["id"], "error": {"code": -32600, "message": "Not initialized"}}), flush=True)
        else:
            print(json.dumps(%s), flush=True)
''' % repr(CODEX_RESULT)


class CodexProbeEndToEnd(unittest.TestCase):
    """真的运行 query_script 生成的 shell 脚本：python3 起假的 codex app-server，走完握手。"""

    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.bin = self.d / "codex"
        self.bin.write_text(FAKE_CODEX)
        self.bin.chmod(self.bin.stat().st_mode | stat.S_IXUSR)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.d)

    def run_local(self, mode):
        def run(script, timeout):
            r = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=timeout,
                               env=dict(os.environ, FAKE_MODE=mode))
            return r.returncode, r.stdout, r.stderr
        return quota.run_query("codex", str(self.bin), ["echo banner"], "m", run)

    def test_ok(self):
        r = self.run_local("ok")
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["windows"][0]["remaining"], 50.0)

    def test_auth(self):
        r = self.run_local("auth")
        self.assertEqual((r["ok"], r["reason"]), (False, "auth"))

    def test_missing_binary(self):
        def run(script, timeout):
            r = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=timeout)
            return r.returncode, r.stdout, r.stderr
        r = quota.run_query("codex", str(self.d / "nope"), [], None, run)
        self.assertFalse(r["ok"])

    def test_ssh_failure_and_timeout(self):
        r = quota.run_query("agy", "agy", [], None, lambda s, t: (255, "", "ssh: connect to host x port 22: Connection refused"))
        self.assertEqual(r["reason"], "ssh")
        self.assertEqual(quota.status(r, 5), "down")

    def test_down_event_real_messages(self):
        """报错原文来自实测和真实故障。"""
        def cx(msg, *before):
            evs = [{"type": "error", "message": m} for m in before] + [{"type": "turn.failed", "error": {"message": msg}}]
            return quota.down_event("codex", "\n".join(map(json.dumps, evs)), "", 1)

        def agy(error, err, code=1):
            return quota.down_event("agy", json.dumps({"status": "ERROR", "error": error}), err, code)
        self.assertEqual(cx("workspace routing discovery failed")[0], "connect")
        self.assertEqual(cx("unexpected status 401 Unauthorized: Missing bearer or basic authentication in header")[0], "auth")
        self.assertIsNone(cx("Invalid schema for response_format 'codex_output_schema'"))
        self.assertIsNone(cx("context window exceeded", "Reconnecting... 5/5 (workspace routing discovery failed)"),
                          "中途重试过、最后因别的原因失败：不算")
        self.assertEqual(agy("authentication failed or timed out", "Error: authentication timed out.\n")[0], "auth")
        self.assertEqual(agy(None, "error: FAILED_PRECONDITION (code 400): User location is not supported for the API use.", 3)[0], "geo")
        plan = "failed to construct executor: plan model not specified; you must specify a valid model"
        self.assertIsNone(agy(plan, "AGY_ERROR: " + json.dumps({"short_error": plan})), "看不出原因：靠复查额度识别")
        self.assertIsNone(agy(None, "error: interrupted"))

    def test_local_failure_is_not_ssh_and_eof_detail_classified(self):
        r = quota.run_query("agy", "agy", [], None, lambda s, t: (255, "", "boom"), remote=False)
        self.assertNotEqual(quota.status(r, 5), "down")
        r = quota.parse_codex(quota.MARK + json.dumps({"eof": True, "detail": "Error: not logged in"}))
        self.assertEqual(r["reason"], "auth")

    def test_agy_usage_connection_refused_is_down(self):
        msg = ('Error: retrieving quota summary: Post "https://x/v1internal:loadCodeAssist": proxyconnect tcp: '
               "dial tcp 127.0.0.1:1: connect: connection refused")
        r = quota.parse_agy(f"{quota.MARK}\n{msg}\n{quota.RC_MARK}1\n")
        self.assertEqual((r["reason"], quota.status(r, 5)), ("connect", "down"))

        def slow(s, t):
            raise subprocess.TimeoutExpired("ssh", t)
        self.assertEqual(quota.run_query("agy", "agy", [], None, slow)["reason"], "timeout")



class LimitEventTest(unittest.TestCase):
    def test_codex_turn_failed(self):
        out = "\n".join([json.dumps({"type": "thread.started", "thread_id": "t"}),
                         json.dumps({"type": "turn.failed", "error": {"message": "You’ve hit your usage limit. Try again at 3pm."}})])
        self.assertIn("usage limit", quota.limit_event("codex", out))
        out2 = json.dumps({"type": "error", "message": "Quota exceeded. Check your plan and billing details."})
        self.assertIsNotNone(quota.limit_event("codex", out2))

    def test_codex_reply_quoting_phrase_is_not_event(self):
        out = json.dumps({"type": "item.completed", "item": {"type": "agent_message",
                          "text": "识别特征：You’ve hit your usage limit"}})
        self.assertIsNone(quota.limit_event("codex", out))
        out = json.dumps({"type": "turn.failed", "error": {"message": "stream disconnected"}})
        self.assertIsNone(quota.limit_event("codex", out), "普通失败不算")

    def test_agy(self):
        env = json.dumps({"status": "ERROR", "error": {"message": "You have exhausted your quota on this model."}})
        self.assertIsNotNone(quota.limit_event("agy", env))
        ok = json.dumps({"status": "SUCCESS", "response": "You have exhausted your quota 这句话在回复里"})
        self.assertIsNone(quota.limit_event("agy", ok))
        err = 'AGY_ERROR: {"status":"RESOURCE_EXHAUSTED","message":"Your AI credits balance is too low to continue."}'
        self.assertIsNotNone(quota.limit_event("agy", "", err))
        self.assertIsNone(quota.limit_event("agy", "", "AGY_ERROR: {\"status\":\"RESOURCE_EXHAUSTED\"}"),
                          "只有 429/RESOURCE_EXHAUSTED、没有额度文字：不算（可能是短时限流）")


class ReviewR1Test(unittest.TestCase):
    """边界情况。"""

    def test_describe_precision_and_reset(self):
        q = {"ok": True, "allowed": None, "windows": [{"name": "w", "remaining": 4.6, "resets_at": NOW}]}
        self.assertIn("剩余 4.6%", quota.describe(q))
        q["windows"][0]["remaining"] = 0.4
        self.assertIn("剩余 0.4%", quota.describe(q))
        q2 = {"ok": True, "allowed": False, "windows": [{"name": "w", "remaining": 30, "resets_at": NOW}]}
        self.assertIn(quota.fmt_time(NOW), quota.describe(q2))

    def test_classify_not_fooled_by_last_login(self):
        r = quota.run_query("agy", "agy", [], None, lambda s, t: (1, "Last login: Mon from x\n", "some failure"))
        self.assertNotEqual(r["reason"], "auth")

    def test_codex_error_null_is_not_error(self):
        d = json.loads(json.dumps(CODEX_RESULT))
        d["error"] = None
        self.assertTrue(quota.parse_codex(quota.MARK + json.dumps(d))["ok"])

    def test_agy_stderr_braces_mixed_in(self):
        out = (quota.MARK + "\nwarn: config {deprecated} ignored\n" + json.dumps(AGY_USAGE) + "\n{trailing}\n"
               + quota.RC_MARK + "0\n")
        self.assertTrue(quota.parse_agy(out, None, NOW)["ok"])

    def test_probe_broken_pipe(self):
        d = Path(tempfile.mkdtemp())
        try:
            b = d / "codex"
            b.write_text("#!/bin/sh\nexit 3\n")
            b.chmod(0o755)

            def run(script, timeout):
                r = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=timeout)
                return r.returncode, r.stdout, r.stderr
            r = quota.run_query("codex", str(b), [], None, run)
            self.assertEqual(r["reason"], "other")
            self.assertIn("提前退出", r["detail"])
        finally:
            import shutil
            shutil.rmtree(d)


if __name__ == "__main__":
    unittest.main()
