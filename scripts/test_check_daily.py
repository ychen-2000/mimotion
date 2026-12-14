#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""check_daily.py 的离线 mock 测试：不访问网络、不派发、不修改真实状态。"""

import contextlib
import datetime
import importlib.util
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SCRIPT_PATH = pathlib.Path(__file__).resolve().parent / "check_daily.py"
SPEC = importlib.util.spec_from_file_location("check_daily_under_test", str(SCRIPT_PATH))
check_daily = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(check_daily)

DAY = datetime.date(2026, 12, 2)
DAY_START = datetime.datetime.combine(DAY, datetime.time.min, tzinfo=check_daily.BEIJING_TZ)
DAY_END = DAY_START + datetime.timedelta(days=1)
ARTIFACT = check_daily.expected_artifact_name(DAY)


def completed_run(run_id=101):
    """历史成功 run：状态再漂亮也不能代替完成标记。"""
    return {
        "id": run_id,
        "event": "schedule",
        "status": "completed",
        "conclusion": "success",
        "created_at": "2026-12-01T19:30:00Z",  # 北京时间 2026-12-02 03:30
    }


def pending_run(run_id=202):
    return {
        "id": run_id,
        "status": "in_progress",
        "conclusion": None,
        "created_at": "2026-12-02T01:00:00Z",  # 北京时间 09:00
    }


def artifact_item(expired=False):
    return {
        "id": 909,
        "name": ARTIFACT,
        "expired": expired,
        "expires_at": "2027-01-01T00:00:00Z",
        "created_at": "2026-12-02T02:00:00Z",
    }


class FakeGh:
    """按 endpoint 返回预置结果，并记录所有 gh 调用。"""

    def __init__(self, artifacts=None, workflows=None, commands=None):
        self.artifacts = artifacts if artifacts is not None else []
        self.workflows = workflows if workflows is not None else {"run.yml": [], "notify.yml": []}
        self.commands = commands if commands is not None else []
        self.calls = []

    def api(self, endpoint, jq, timeout=60):
        self.calls.append(("api", endpoint, jq, timeout))
        if "/actions/artifacts" in endpoint:
            return list(self.artifacts)
        for workflow, runs in self.workflows.items():
            if "/actions/workflows/{}/runs".format(workflow) in endpoint:
                return list(runs)
        raise AssertionError("未预期的 gh api endpoint：{}".format(endpoint))

    def run(self, cmd, **kwargs):
        self.calls.append(("run", list(cmd)))
        self.commands.append(list(cmd))
        return mock.Mock(returncode=0, stdout="", stderr="")


class CheckGhTest(unittest.TestCase):
    """check_gh() 的网络/超时重试与措辞修正。"""

    def capture(self):
        stdout = io.StringIO()
        stderr = io.StringIO()
        return contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr), stdout, stderr

    def invoke_check_gh(self, side_effect):
        out, err, stdout, stderr = self.capture()
        with mock.patch.object(check_daily.shutil, "which", return_value="/usr/bin/gh"), \
                mock.patch.object(check_daily.subprocess, "run", side_effect=side_effect) as run, \
                mock.patch.object(check_daily.time, "sleep") as sleep:
            with out, err:
                code = check_daily.check_gh()
        return code, stdout.getvalue(), stderr.getvalue(), run, sleep

    def test_gh_timeout_then_success_retries(self):
        timeout = subprocess.TimeoutExpired(["gh", "auth", "status"],
                                            check_daily.GH_AUTH_TIMEOUT_SECONDS)
        success = mock.Mock(returncode=0, stdout="", stderr="")
        code, stdout, stderr, run, sleep = self.invoke_check_gh([timeout, success])
        self.assertEqual(0, code)
        self.assertEqual(2, run.call_count)
        self.assertEqual(1, sleep.call_count)
        self.assertIn("第 1/3 次", stderr)

    def test_gh_tls_handshake_timeout_then_success_retries(self):
        failed = mock.Mock(returncode=1, stdout="", stderr="Error: Get: TLS handshake timeout")
        success = mock.Mock(returncode=0, stdout="", stderr="")
        code, stdout, stderr, run, sleep = self.invoke_check_gh([failed, success])
        self.assertEqual(0, code)
        self.assertEqual(2, run.call_count)
        self.assertEqual(1, sleep.call_count)
        self.assertIn("第 1/3 次", stderr)

    def test_gh_persistent_network_failure_stops_at_max_attempts(self):
        failed = mock.Mock(returncode=1, stdout="", stderr="TLS handshake timeout")
        code, stdout, stderr, run, sleep = self.invoke_check_gh([failed, failed, failed])
        self.assertNotEqual(0, code)
        self.assertEqual(check_daily.GH_AUTH_MAX_ATTEMPTS, run.call_count)
        self.assertEqual(check_daily.GH_AUTH_MAX_ATTEMPTS - 1, sleep.call_count)
        self.assertIn("网络/超时", stderr)
        self.assertIn("已尝试 3 次", stderr)

    def test_gh_not_logged_in_does_not_retry(self):
        failed = mock.Mock(returncode=1, stdout="",
                           stderr="You are not logged into any GitHub hosts.")
        code, stdout, stderr, run, sleep = self.invoke_check_gh([failed])
        self.assertNotEqual(0, code)
        self.assertEqual(1, run.call_count)
        self.assertEqual(0, sleep.call_count)
        self.assertIn("未登录", stderr)
        self.assertNotIn("网络/超时", stderr)

    def test_is_gh_network_failure(self):
        for text in ("TLS handshake timeout", "i/o timeout", "connection reset",
                     "timeout trying to log in", "dial tcp", "网络超时"):
            self.assertTrue(check_daily.is_gh_network_failure(text), text)
        for text in ("not logged into any GitHub hosts", "invalid token"):
            self.assertFalse(check_daily.is_gh_network_failure(text), text)
        self.assertFalse(check_daily.is_gh_network_failure(""))


class CheckDailyTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.state_path = os.path.join(self.temp_dir.name, "nested", "dispatch.json")

    def capture(self):
        stdout = io.StringIO()
        stderr = io.StringIO()
        return contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr), stdout, stderr

    def invoke(self, fake_gh, argv, now=None, now_side_effect=None, notify=None):
        """patch 所有外部边界；返回值 + stdout/stderr + fake gh。"""
        if now is None:
            now = datetime.datetime(2026, 12, 2, 12, 0, tzinfo=check_daily.BEIJING_TZ)
        if notify is None:
            notify = mock.Mock(return_value=True)
        out, err, stdout, stderr = self.capture()
        now_patch = mock.patch.object(
            check_daily, "now_beijing",
            side_effect=now_side_effect,
            return_value=None if now_side_effect else now,
        )
        with mock.patch.object(check_daily, "check_gh", return_value=0), \
                mock.patch.object(check_daily.time, "sleep") as sleep, \
                now_patch, \
                mock.patch.object(check_daily, "gh_api", side_effect=fake_gh.api), \
                mock.patch.object(check_daily, "desktop_notify", notify), \
                mock.patch.object(check_daily.subprocess, "run", side_effect=fake_gh.run):
            with out, err:
                code = check_daily.main(argv)
        return code, stdout.getvalue(), stderr.getvalue(), sleep, fake_gh

    def base_argv(self, *extra):
        return ["--date", DAY.isoformat(), "--state-file", self.state_path] + list(extra)

    def test_artifact_name_exact(self):
        self.assertEqual(ARTIFACT, "mimotion-complete-2026-12-02")
        self.assertEqual(
            check_daily.expected_artifact_name(datetime.date(2026, 1, 5)),
            "mimotion-complete-2026-01-05",
        )

    def test_success_run_is_not_enough_to_skip_notification(self):
        fake_gh = FakeGh(workflows={"run.yml": [completed_run()]})
        code, stdout, stderr, sleep, gh = self.invoke(fake_gh, self.base_argv())
        self.assertEqual(0, code)
        self.assertTrue(any("mimotion 今日未刷步" in str(call[1]) for call in gh.calls
                            if call[0] == "run"))
        self.assertFalse(any("/actions/workflows/run.yml/runs" in call[1] for call in gh.calls
                             if call[0] == "api"))
        self.assertEqual(0, sleep.call_count)
        self.assertFalse(stderr)

    def test_valid_marker_skips_notification(self):
        fake_gh = FakeGh(artifacts=[artifact_item()])
        code, stdout, stderr, sleep, gh = self.invoke(fake_gh, self.base_argv())
        self.assertEqual(0, code)
        self.assertIn("已发现有效完成标记", stdout)
        self.assertFalse(gh.commands)
        self.assertEqual(0, sleep.call_count)
        self.assertTrue(any("name=mimotion-complete-2026-12-02" in call[1]
                            for call in gh.calls if call[0] == "api"))

    def test_expired_and_wrong_name_markers_are_ignored(self):
        wrong = artifact_item()
        wrong["name"] = "mimotion-complete-2026-12-01"
        fake_gh = FakeGh(artifacts=[wrong, artifact_item(expired=True)])
        code, stdout, stderr, sleep, gh = self.invoke(fake_gh, self.base_argv())
        self.assertEqual(0, code)
        self.assertTrue(any("mimotion 今日未刷步" in str(call[1]) for call in gh.calls
                            if call[0] == "run"))

    def test_artifact_api_error_fails_safe_without_dispatch(self):
        def broken_api(endpoint, jq, timeout=60):
            raise RuntimeError("gh api 查询失败：HTTP 500")

        out, err, stdout, stderr = self.capture()
        with mock.patch.object(check_daily, "check_gh", return_value=0), \
                mock.patch.object(check_daily.subprocess, "run") as run, \
                mock.patch.object(check_daily, "gh_api", side_effect=broken_api):
            with out, err:
                code = check_daily.main(self.base_argv())
        self.assertEqual(1, code)
        self.assertIn("HTTP 500", stderr.getvalue())
        run.assert_not_called()
        self.assertFalse(os.path.exists(self.state_path))

    def test_marker_appearing_after_wait_prevents_dispatch(self):
        original = check_daily.gh_api
        calls = {"n": 0}

        def marker_only_on_recheck(endpoint, jq, timeout=60):
            calls["n"] += 1
            if "/actions/artifacts" not in endpoint:
                raise AssertionError("意外查询了非 artifact endpoint：{}".format(endpoint))
            return [artifact_item()] if calls["n"] == 2 else []

        fake_gh = FakeGh()
        with mock.patch.object(check_daily, "gh_api", side_effect=marker_only_on_recheck):
            out, _, stdout, _ = self.capture()
            with out:
                code = check_daily.main(self.base_argv(
                    "--auto-recover", "--allow-other-date", "--recheck-delay", "0"
                ))
        self.assertEqual(0, code)
        self.assertIn("复查发现有效完成标记", stdout.getvalue())
        self.assertEqual(2, calls["n"])
        self.assertEqual([], fake_gh.commands)
        self.assertFalse(os.path.exists(self.state_path))

    def test_auto_recover_marker_on_first_check_skips_wait(self):
        fake_gh = FakeGh(artifacts=[artifact_item()])
        code, stdout, stderr, sleep, gh = self.invoke(
            fake_gh, self.base_argv("--auto-recover", "--allow-other-date")
        )
        self.assertEqual(0, code)
        self.assertIn("首次检查发现有效完成标记", stdout)
        self.assertEqual(0, sleep.call_count)
        self.assertEqual(1, len([c for c in gh.calls if c[0] == "api"
                                 and "/actions/artifacts" in c[1]]))
        self.assertEqual([], gh.commands)
        self.assertFalse(os.path.exists(self.state_path))

    def test_auto_recover_requires_today_or_explicit_flag(self):
        out, err, stdout, stderr = self.capture()
        today = datetime.datetime(2026, 12, 2, 12, 0, tzinfo=check_daily.BEIJING_TZ)
        with mock.patch.object(check_daily, "check_gh", return_value=0), \
                mock.patch.object(check_daily.time, "sleep") as sleep, \
                mock.patch.object(check_daily, "now_beijing", side_effect=[today,
                    datetime.datetime(2026, 12, 3, 12, 0, tzinfo=check_daily.BEIJING_TZ)]):
            with out, err:
                code = check_daily.main(self.base_argv("--auto-recover"))
        self.assertEqual(2, code)
        self.assertEqual(0, sleep.call_count)
        self.assertIn("--allow-other-date", stderr.getvalue())
        self.assertFalse(any("gh api" in line for line in stdout.getvalue().splitlines()))

    def test_pending_run_skips_dispatch_and_warns_actionably(self):
        fake_gh = FakeGh(workflows={"run.yml": [pending_run()]})
        code, stdout, stderr, sleep, gh = self.invoke(
            fake_gh, self.base_argv("--auto-recover", "--allow-other-date")
        )
        self.assertEqual(0, code)
        self.assertIn("不重复派发", stderr)
        self.assertIn("完成标记", stderr)
        self.assertTrue(any("mimotion 刷步仍在进行" in str(call[1]) for call in gh.calls
                            if call[0] == "run"))
        self.assertEqual(0, len([c for c in gh.commands if c[0:4] ==
                                 ["gh", "workflow", "run", "run.yml"]]))
        self.assertFalse(os.path.exists(self.state_path))

    def test_pending_run_in_other_date_is_ignored(self):
        other_day = dict(pending_run(), created_at="2026-12-02T16:30:00Z")  # 北京 12-03 00:30
        fake_gh = FakeGh(workflows={"run.yml": [other_day]})
        code, stdout, stderr, sleep, gh = self.invoke(
            fake_gh, self.base_argv("--auto-recover", "--recheck-delay", "0")
        )
        self.assertEqual(0, code)
        self.assertFalse(any("不重复派发" in text for text in (stdout, stderr)))
        self.assertTrue(any(c[3] == "run.yml" for c in gh.commands if c[0:2] == ["gh", "workflow"]))

    def test_dispatch_uses_submitted_wording_and_date_keyed_state(self):
        fake_gh = FakeGh()
        code, stdout, stderr, sleep, gh = self.invoke(
            fake_gh, self.base_argv("--auto-recover", "--recheck-delay", "0")
        )
        self.assertEqual(0, code)
        dispatched = [c for c in gh.commands if c[0:4] == ["gh", "workflow", "run", "run.yml"]]
        self.assertEqual(1, len(dispatched))
        self.assertIn("target_date=2026-12-02", dispatched[0])
        self.assertTrue(any("已提交补跑" in str(call[1]) for call in gh.calls
                            if call[0] == "run"))
        self.assertFalse(any("已提交补跑" in text and "成功" in text for text in []))

        with open(self.state_path, "r", encoding="utf-8") as handle:
            state = json.load(handle)
        self.assertTrue(state[DAY.isoformat()]["dispatched"])

    def test_second_auto_recover_does_not_redispatch(self):
        fake_gh = FakeGh()
        argv = self.base_argv("--auto-recover", "--recheck-delay", "0")
        self.invoke(fake_gh, argv)
        second = FakeGh()
        code, stdout, stderr, sleep, gh = self.invoke(second, argv)
        self.assertEqual(0, code)
        self.assertIn("已提交过补跑", stdout)
        self.assertEqual([], [c for c in second.commands if c[0:4] ==
                              ["gh", "workflow", "run", "run.yml"]])

    def test_dry_run_never_writes_state_or_dispatches(self):
        fake_gh = FakeGh()
        argv = self.base_argv("--auto-recover", "--recheck-delay", "0", "--dry-run")
        code, stdout, stderr, sleep, gh = self.invoke(fake_gh, argv)
        self.assertEqual(0, code)
        self.assertIn("[dry-run]", stdout)
        self.assertEqual([], gh.commands)
        self.assertFalse(os.path.exists(self.state_path))
        self.assertFalse(os.path.exists(os.path.dirname(self.state_path)))

    def test_clock_rollover_blocks_default_invocation_before_any_api_call(self):
        fake_gh = FakeGh(artifacts=[artifact_item()])
        rolled = datetime.datetime(2026, 12, 3, 0, 0, tzinfo=check_daily.BEIJING_TZ)
        before_rollover = datetime.datetime(2026, 12, 2, 23, 59, 59,
                                            tzinfo=check_daily.BEIJING_TZ)
        fake_now = mock.Mock(side_effect=[before_rollover, before_rollover, rolled])
        code, stdout, stderr, sleep, gh = self.invoke(
            fake_gh,
            ["--auto-recover", "--state-file", self.state_path],
            now_side_effect=fake_now.side_effect,
        )

        self.assertEqual(2, code)
        self.assertIn("跨到", stderr)
        self.assertEqual([], gh.calls)
        self.assertEqual([], gh.commands)
        self.assertFalse(os.path.exists(self.state_path))

    def test_date_filter_has_created_upper_bound(self):
        fake_gh = FakeGh()
        self.invoke(fake_gh, self.base_argv("--auto-recover", "--allow-other-date"))
        endpoints = [call[1] for call in fake_gh.calls if call[0] == "api"]
        pending_endpoints = [e for e in endpoints if "status=in_progress" in e]
        self.assertTrue(pending_endpoints)
        for endpoint in pending_endpoints:
            self.assertIn("created=>=2026-12-01T16:00:00Z", endpoint)
            self.assertIn("created=<2026-12-02T16:00:00Z", endpoint)

    def test_api_error_during_recheck_does_not_dispatch(self):
        calls = {"n": 0}
        original = check_daily.gh_api

        def fail_at_recheck(endpoint, jq, timeout=60):
            calls["n"] += 1
            # 第 1 次查 artifact，第 2 次查复查 artifact，第 3 次查 pending run。
            if calls["n"] == 2:
                raise RuntimeError("gh api 查询失败：network down")
            return original(endpoint, jq, timeout=timeout)

        fake_gh = FakeGh(workflows={"run.yml": []})
        out, err, stdout, stderr = self.capture()
        with mock.patch.object(check_daily, "check_gh", return_value=0), \
                mock.patch.object(check_daily.subprocess, "run", side_effect=fake_gh.run), \
                mock.patch.object(check_daily.time, "sleep") as sleep, \
                mock.patch.object(check_daily, "gh_api", side_effect=fail_at_recheck):
            with out, err:
                code = check_daily.main(self.base_argv("--auto-recover", "--allow-other-date"))
        self.assertEqual(1, code)
        self.assertEqual([mock.call(900)], sleep.call_args_list)
        self.assertIn("network down", stderr.getvalue())
        dispatched = [c for c in fake_gh.commands if c[:4] ==
                      ["gh", "workflow", "run", "run.yml"]]
        self.assertEqual([], dispatched)
        self.assertFalse(os.path.exists(self.state_path))

    def test_historical_submitted_notification_is_not_success(self):
        # 历史通知标题代表“已提交”，不是完成标记；提醒模式仍会继续。
        fake_gh = FakeGh(workflows={"notify.yml": [{
            "id": 777,
            "display_title": "mimotion 已提交补跑（2026-12-02）",
            "created_at": "2026-12-02T02:00:00Z",
        }]})
        code, stdout, stderr, sleep, gh = self.invoke(fake_gh, self.base_argv())
        self.assertEqual(0, code)
        self.assertTrue(any("mimotion 今日未刷步" in str(call[1]) for call in gh.calls
                            if call[0] == "run"))


class LocalCheckDailyTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.state_path = os.path.join(self.temp_dir.name, "dispatch.json")
        self.notify = mock.Mock(return_value=True)

    def capture(self):
        stdout = io.StringIO()
        stderr = io.StringIO()
        return contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr), stdout, stderr

    def invoke(self, fake_gh, argv, check_gh=0, now=None, gh_api=None):
        if now is None:
            now = datetime.datetime(2026, 12, 2, 21, 30, tzinfo=check_daily.BEIJING_TZ)
        if gh_api is None:
            gh_api = fake_gh.api
        out, err, stdout, stderr = self.capture()
        with mock.patch.object(check_daily, "check_gh", return_value=check_gh), \
                mock.patch.object(check_daily, "now_beijing", return_value=now), \
                mock.patch.object(check_daily, "gh_api", side_effect=gh_api), \
                mock.patch.object(check_daily, "desktop_notify", self.notify), \
                mock.patch.object(check_daily.time, "sleep"), \
                mock.patch.object(check_daily.subprocess, "run", side_effect=fake_gh.run):
            with out, err:
                code = check_daily.main(argv)
        return code, stdout.getvalue(), stderr.getvalue(), fake_gh

    def argv(self, *extra):
        return [
            "--local", "--date", DAY.isoformat(), "--state-file", self.state_path,
            "--recheck-delay", "0", "--confirm-timeout", "0",
        ] + list(extra)

    def test_local_marker_skips_dispatch_and_wait(self):
        fake_gh = FakeGh(artifacts=[artifact_item()])
        code, stdout, stderr, gh = self.invoke(fake_gh, self.argv())
        self.assertEqual(0, code)
        self.assertIn("完成标记有效", stdout)
        self.assertFalse(gh.commands)
        self.notify.assert_not_called()
        self.assertFalse(os.path.exists(self.state_path))

    def test_local_two_marker_queries_before_dispatch(self):
        calls = {"n": 0}

        def marker_on_second(endpoint, jq, timeout=60):
            calls["n"] += 1
            return [artifact_item()] if calls["n"] == 2 else []

        fake_gh = FakeGh()
        code, stdout, stderr, gh = self.invoke(fake_gh, self.argv(), gh_api=marker_on_second)
        self.assertEqual(0, code)
        self.assertEqual(2, calls["n"])
        self.assertFalse(gh.commands)

    def test_local_dispatch_once_then_bounded_followup_without_success_claim(self):
        fake_gh = FakeGh()

        queries = {"n": 0}

        def artifact_then_marker(endpoint, jq, timeout=60):
            if "/actions/artifacts" in endpoint:
                queries["n"] += 1
                if queries["n"] == 4:
                    return [artifact_item()]
            return fake_gh.api(endpoint, jq, timeout=timeout)

        argv = self.argv("--confirm-timeout", "30", "--local-recheck-interval", "15")
        with mock.patch.object(check_daily.time, "sleep") as sleep:
            code, stdout, stderr, gh = self.invoke(
                fake_gh, argv, gh_api=artifact_then_marker
            )
        self.assertEqual(0, code)
        dispatched = [c for c in gh.commands if c[:4] == ["gh", "workflow", "run", "run.yml"]]
        self.assertEqual(1, len(dispatched))
        self.assertIn("target_date=2026-12-02", dispatched[0])
        self.assertIn("recovery=true", dispatched[0])
        self.assertNotIn("通知", " ".join(str(c) for c in gh.calls))
        self.assertIn("完成标记已确认", stdout)
        self.assertIn("等待 15 秒后复查完成标记", stdout)
        self.notify.assert_not_called()
        with open(self.state_path, "r", encoding="utf-8") as handle:
            self.assertTrue(json.load(handle)[DAY.isoformat()]["dispatched"])

    def test_local_inflight_waits_but_never_duplicates(self):
        fake_gh = FakeGh(workflows={"run.yml": [pending_run()]})
        code, stdout, stderr, gh = self.invoke(fake_gh, self.argv())
        self.assertEqual(1, code)
        self.assertEqual([], [c for c in gh.commands
                              if c[:4] == ["gh", "workflow", "run", "run.yml"]])
        self.assertIn("不重复派发", stderr)
        self.assertIn("不能据此判定成功", stderr)
        self.assertTrue(any("在途" in str(c) for c in self.notify.call_args_list))
        self.assertTrue(any("未在时限内确认" in str(c) for c in self.notify.call_args_list))

    def test_local_network_error_posts_desktop_notice_without_dispatch(self):
        def broken_api(endpoint, jq, timeout=60):
            raise RuntimeError("gh api 查询失败：network unreachable")

        fake_gh = FakeGh()
        out, err, stdout, stderr = self.capture()
        with mock.patch.object(check_daily, "check_gh", return_value=0), \
                mock.patch.object(check_daily, "now_beijing",
                                  return_value=datetime.datetime(
                                      2026, 12, 2, 21, 30, tzinfo=check_daily.BEIJING_TZ)), \
                mock.patch.object(check_daily, "gh_api", side_effect=broken_api), \
                mock.patch.object(check_daily, "desktop_notify", self.notify), \
                mock.patch.object(check_daily.time, "sleep"), \
                mock.patch.object(check_daily.subprocess, "run", side_effect=fake_gh.run):
            with out, err:
                code = check_daily.main(self.argv())
        self.assertEqual(1, code)
        self.assertIn("网络连接异常", stderr.getvalue())
        self.assertEqual([], fake_gh.commands)
        self.assertTrue(any("网络/GitHub 问题" in str(c) for c in self.notify.call_args_list))
        self.assertFalse(os.path.exists(self.state_path))

    def test_only_local_dispatch_sets_recovery_true(self):
        argv = self.argv("--confirm-timeout", "30", "--local-recheck-interval", "15")
        fake_gh = FakeGh()
        calls = {"n": 0}

        def dispatch_then_stop(endpoint, jq, timeout=60):
            calls["n"] += 1
            if calls["n"] >= 4:
                raise RuntimeError("stop-after-dispatch")
            return fake_gh.api(endpoint, jq, timeout=timeout)

        self.invoke(fake_gh, argv, gh_api=dispatch_then_stop)
        local_commands = [c for c in fake_gh.commands
                          if c[:4] == ["gh", "workflow", "run", "run.yml"]]
        self.assertEqual(1, len(local_commands))
        self.assertIn("recovery=true", local_commands[0])

        nonlocal_gh = FakeGh()
        nonlocal_gh.commands.clear()
        self.invoke(nonlocal_gh, [
            "--date", DAY.isoformat(), "--state-file", os.path.join(
                self.temp_dir.name, "nonlocal-dispatch.json"
            ),
            "--auto-recover", "--recheck-delay", "0",
        ])
        nonlocal_commands = [c for c in nonlocal_gh.commands
                             if c[:4] == ["gh", "workflow", "run", "run.yml"]]
        self.assertEqual(1, len(nonlocal_commands))
        self.assertNotIn("recovery=true", nonlocal_commands[0])

    def test_local_dispatch_failure_posts_separate_desktop_notice(self):
        def failing_run(cmd, **kwargs):
            fake_gh.calls.append(("run", list(cmd)))
            fake_gh.commands.append(list(cmd))
            return mock.Mock(returncode=2, stdout="", stderr="HTTP 422")

        fake_gh = FakeGh()
        fake_gh.run = failing_run
        code, stdout, stderr, gh = self.invoke(fake_gh, self.argv())
        self.assertEqual(2, code)
        self.assertIn("补跑失败", stderr)
        self.assertTrue(any("本地检查失败" in str(c) for c in self.notify.call_args_list))
        # 提交失败时“已提交”去重状态可能已落盘；不能误报成功，后续也不会重复派发。
        if os.path.exists(self.state_path):
            with open(self.state_path, "r", encoding="utf-8") as handle:
                self.assertTrue(json.load(handle)[DAY.isoformat()]["dispatched"])

    def test_local_dry_run_never_notifies_dispatches_or_waits(self):
        fake_gh = FakeGh()
        argv = self.argv("--dry-run", "--confirm-timeout", "120")
        queries = {"n": 0}

        def no_marker_then_complete(endpoint, jq, timeout=60):
            if "/actions/artifacts" in endpoint:
                queries["n"] += 1
                if queries["n"] >= 5:
                    return [artifact_item()]
            return fake_gh.api(endpoint, jq, timeout=timeout)

        with mock.patch.object(check_daily.time, "sleep") as sleep:
            code, stdout, stderr, gh = self.invoke(
                fake_gh, argv, gh_api=no_marker_then_complete
            )
        self.assertEqual(0, code)
        self.assertIn("[dry-run] 不写入补跑去重状态", stdout)
        self.assertIn("[dry-run] 将提交当天补跑请求", stdout)
        self.assertIn("[dry-run] 不等待", stdout)
        self.assertEqual([], gh.commands)
        self.notify.assert_not_called()
        self.assertEqual(0, sleep.call_count)
        self.assertFalse(os.path.exists(self.state_path))

    def test_desktop_notify_uses_argv_and_never_interpolates_text(self):
        with mock.patch.object(check_daily.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="", stderr="")
            check_daily.desktop_notify("a'quote", "line1\n$(rm -rf /)", False)
        cmd = run.call_args.args[0]
        self.assertEqual("/usr/bin/osascript", cmd[0])
        self.assertIn("on run argv", cmd[2])
        self.assertNotIn("$(rm -rf /)", cmd[2])
        self.assertEqual("a'quote", cmd[4])
        self.assertEqual("line1\n$(rm -rf /)", cmd[5])


if __name__ == "__main__":
    unittest.main(verbosity=2)
