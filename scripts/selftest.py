#!/usr/bin/env python3
"""Local self-tests for backfill/date/step changes. Safe: no network, no GitHub writes."""

from __future__ import annotations

import importlib
import json
import os
import re
import sys
import tempfile
import types
import datetime as _dt
from datetime import datetime as _datetime, timedelta as _timedelta, timezone as _timezone
from pathlib import Path
from unittest import mock as _mock


def _install_test_stubs() -> None:
    """Provide lightweight stand-ins for runtime-only deps so logic can be tested offline."""
    if "pytz" not in sys.modules:
        pytz = types.ModuleType("pytz")
        pytz.timezone = lambda _name: _timezone(_timedelta(hours=8))
        sys.modules["pytz"] = pytz
    if "requests" not in sys.modules:
        requests = types.ModuleType("requests")
        requests.exceptions = types.SimpleNamespace(RequestException=Exception)
        sys.modules["requests"] = requests
    if "Crypto" not in sys.modules:
        crypto = types.ModuleType("Crypto")
        cipher = types.ModuleType("Crypto.Cipher")
        random_mod = types.ModuleType("Crypto.Random")
        cipher.AES = types.SimpleNamespace(block_size=16, new=lambda *a, **k: None)
        random_mod.get_random_bytes = lambda n: b"\x00" * n
        sys.modules["Crypto"] = crypto
        sys.modules["Crypto.Cipher"] = cipher
        sys.modules["Crypto.Random"] = random_mod
    if sys.version_info < (3, 10):
        # Python 3.9 cannot evaluate the repository's PEP 604 annotations in aes_help.
        fake_aes_help = types.ModuleType("util.aes_help")
        fake_aes_help.encrypt_data = lambda plain, key, iv=None: plain
        fake_aes_help.decrypt_data = lambda cipher_text, key, iv=None: cipher_text
        fake_aes_help.HM_AES_KEY = b"xeNtBVqzDc6tuNTh"
        fake_aes_help.HM_AES_IV = b"MAAAYAAAAAAAAABg"
        sys.modules["util.aes_help"] = fake_aes_help


_install_test_stubs()

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))


def check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)
    print(f"PASS {message}")


def main() -> int:
    backfill = importlib.import_module("backfill")

    dates = backfill.expand_dates(["2026-11-23..2026-11-27"])
    check(
        dates == ["2026-11-23", "2026-11-24", "2026-11-25", "2026-11-26", "2026-11-27"],
        "date range expands inclusively to 23-27",
    )
    check(backfill.expand_dates(["2026-11-20", "2026-11-20"]) == ["2026-11-20"], "duplicate dates deduped")

    for bad in ["2026-02-30", "2026-11-31", "2027-01-01", "2026-11-27..2026-11-23"]:
        try:
            backfill.expand_dates([bad])
        except ValueError:
            pass
        else:
            raise AssertionError(f"invalid date/range accepted: {bad}")
    print("PASS invalid/future/backward ranges rejected")

    # Step strategy: midday scheduled uses time ratio; manual/final use full range with 9000 floor.
    import main as app

    app.config = {"MIN_STEP": "18000", "MAX_STEP": "25000"}
    app.time_bj = app.get_beijing_time().replace(hour=9, minute=0, second=0, microsecond=0)

    os.environ.pop("GITHUB_EVENT_NAME", None)
    os.environ["CRON_HOURS"] = "3,4,5,6,7,8"  # 北京 11/12/13/14/15/16，末次 16 点
    app.get_beijing_time = lambda: _dt.datetime(2026, 11, 29, 11, 30)
    scheduled_min, scheduled_max = app.get_min_max_for_run(False, False)
    check((scheduled_min, scheduled_max) == (7363, 10227), "midday scheduled run uses time ratio")

    os.environ["GITHUB_EVENT_NAME"] = "workflow_dispatch"
    manual_min, manual_max = app.get_min_max_for_run(True, False)
    check((manual_min, manual_max) == (18000, 25000), "manual dispatch uses full configured range")

    app.config = {"MIN_STEP": "5000", "MAX_STEP": "6000"}
    manual_min, manual_max = app.get_min_max_for_run(True, False)
    check((manual_min, manual_max) == (9000, 9000), "manual dispatch floors at 9000 steps")

    # 末次定时执行（北京16点，UTC8）用完整步数范围刷满
    app.config = {"MIN_STEP": "15000", "MAX_STEP": "16000"}
    os.environ["GITHUB_EVENT_NAME"] = "schedule"
    app.get_beijing_time = lambda: _dt.datetime(2026, 11, 29, 16, 30)
    final_min, final_max = app.get_min_max_for_run(True, True)
    check((final_min, final_max) == (15000, 16000), "final scheduled run uses full range (fills steps)")
    # 15:30 是倒数第二次，仍按时间比例
    app.get_beijing_time = lambda: _dt.datetime(2026, 11, 29, 15, 30)
    app.time_bj = _dt.datetime(2026, 11, 29, 15, 30)
    middle_min, middle_max = app.get_min_max_for_run(False, False)
    check(middle_max < 16000, "15:30 scheduled run still uses time ratio (not final)")
    os.environ.pop("GITHUB_EVENT_NAME", None)

    # Date resolver: explicit date wins; default falls back to Beijing today.
    import util.zepp_helper as zepp

    os.environ["MIMOTION_DATE"] = "2026-11-23"
    check(zepp.resolve_target_date() == "2026-11-23", "MIMOTION_DATE override resolved")
    os.environ.pop("MIMOTION_DATE", None)
    check(
        re.fullmatch(r"\d{4}-\d{2}-\d{2}", zepp.resolve_target_date()) is not None,
        "default target date is YYYY-MM-DD (Beijing today)",
    )
    os.environ["MIMOTION_DATE"] = "2026-13-01"
    try:
        zepp.resolve_target_date()
    except SystemExit:
        print("PASS invalid MIMOTION_DATE rejected in zepp_helper")
    else:
        raise AssertionError("invalid MIMOTION_DATE accepted in zepp_helper")
    os.environ.pop("MIMOTION_DATE", None)

    # 推送门控：失败总是推；成功仅末次推；中间/手动不推。
    import util.push_util as push_util

    sent = []
    push_util.push_to_push_plus = lambda results, summary, cfg: sent.append("pushplus")
    push_util.push_to_wechat_webhook = lambda results, summary, cfg: None
    push_util.push_to_telegram_bot = lambda results, summary, cfg: None

    fail_results = [{"user": "u", "success": False, "msg": "fail"}]
    ok_results = [{"user": "u", "success": True, "msg": "success"}]

    sent.clear()
    push_util.push_results(fail_results, "s", push_util.PushConfig(is_final_run=False))
    check(sent == ["pushplus"], "failure pushes immediately even when not final")

    sent.clear()
    push_util.push_results(ok_results, "s", push_util.PushConfig(is_final_run=True))
    check(sent == ["pushplus"], "success pushes when final run")

    sent.clear()
    push_util.push_results(ok_results, "s", push_util.PushConfig(is_final_run=False))
    check(sent == [], "success does NOT push on non-final run")

    # 末次判断：CRON_HOURS=3,4,5,6,7,8 -> 北京末次 16 点；手动触发不算末次。
    app.config = {}
    original_bjt = app.get_beijing_time
    os.environ["CRON_HOURS"] = "3,4,5,6,7,8"
    check(app.get_last_run_hour({}) == 16, "CRON_HOURS 3,4,5,6,7,8 -> Beijing 16 as last hour")
    check(app.get_last_run_hour({"PUSH_PLUS_HOUR": "20"}) == 20, "PUSH_PLUS_HOUR overrides last hour")
    os.environ["GITHUB_EVENT_NAME"] = "schedule"
    app.get_beijing_time = lambda: _dt.datetime(2026, 11, 29, 16, 30)
    check(app.is_final_scheduled_run({}) is True, "schedule at 16:30 counted as final")
    app.get_beijing_time = lambda: _dt.datetime(2026, 11, 29, 15, 30)
    check(app.is_final_scheduled_run({}) is False, "schedule at 15:30 not final")
    app.get_beijing_time = lambda: _dt.datetime(2026, 11, 29, 11, 30)
    check(app.is_final_scheduled_run({}) is False, "schedule at 11:30 not final")
    app.get_beijing_time = lambda: _dt.datetime(2026, 11, 29, 18, 10)
    check(app.is_final_scheduled_run({}) is True, "delayed schedule at 18:10 still final")
    os.environ["GITHUB_EVENT_NAME"] = "workflow_dispatch"
    app.get_beijing_time = lambda: _dt.datetime(2026, 11, 29, 16, 30)
    check(app.is_final_scheduled_run({}) is False, "manual dispatch at 16:30 not final")
    app.get_beijing_time = original_bjt
    os.environ.pop("GITHUB_EVENT_NAME", None)

    # 跨天补漏检测：以昨天完成 artifact 为准，mock urllib 覆盖有效/过期/缺失/去重场景。
    FIXED_NOW = _datetime(2026, 12, 2, 12, 0, tzinfo=_timezone(_timedelta(hours=8)))

    class _FakeResponse:
        def __init__(self, body: bytes):
            self._body = body

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return self._body

    def _fake_urlopen_factory(artifacts, notify_runs):
        calls = []

        def _fake_urlopen(request, timeout=None):
            calls.append(request)
            url = request.full_url
            assert request.get_header("Authorization") == "Bearer test-token"
            assert request.get_header("Accept") == "application/vnd.github+json"
            assert request.get_header("X-github-api-version") == "2022-11-28"
            if "notify.yml/dispatches" in url:
                body = json.loads(request.data.decode("utf-8"))
                assert body["ref"] == "master"
                assert body["inputs"]["title"] == "mimotion 昨日达标未确认（2026-12-01）"
                return _FakeResponse(b"{}")
            if "notify.yml/runs" in url:
                return _FakeResponse(json.dumps({"workflow_runs": notify_runs}).encode("utf-8"))
            if "/actions/artifacts" in url:
                return _FakeResponse(json.dumps({"artifacts": artifacts}).encode("utf-8"))
            raise AssertionError(f"unexpected URL: {url}")

        return calls, _fake_urlopen

    env_keys = ("GITHUB_EVENT_NAME", "GITHUB_TOKEN", "GITHUB_REPOSITORY")
    old_env = {key: os.environ.get(key) for key in env_keys}
    old_get_bjt = app.get_beijing_time
    try:
        app.get_beijing_time = lambda: FIXED_NOW
        os.environ["GITHUB_REPOSITORY"] = "owner/repo"
        os.environ["GITHUB_TOKEN"] = "test-token"

        # 场景1：昨天有未过期的精确命名 artifact -> 不通知。
        os.environ["GITHUB_EVENT_NAME"] = "schedule"
        valid_artifact = [{
            "name": "mimotion-complete-2026-12-01",
            "expired": False,
            "deleted_at": None,
            "expires_at": "2026-12-08T04:00:00Z",
        }]
        calls, fake = _fake_urlopen_factory(valid_artifact, [])
        with _mock.patch.object(app.urllib.request, "urlopen", fake):
            app.check_previous_day_and_notify()
        check(not any("notify.yml/dispatches" in r.full_url for r in calls)
              and not any("notify.yml/runs" in r.full_url for r in calls),
              "crossday: valid exact artifact yesterday -> no notification")

        # 场景2：昨天 artifact 缺失/过期/名称不符 -> 通知。
        invalid_artifacts = [
            {"name": "mimotion-complete-2026-12-01", "expired": True,
             "deleted_at": None, "expires_at": "2026-12-08T04:00:00Z"},
            {"name": "mimotion-complete-2026-12-01", "expired": False,
             "deleted_at": None, "expires_at": "2026-12-01T06:00:00Z"},
            {"name": "mimotion-complete-2026-12-02", "expired": False,
             "deleted_at": None, "expires_at": "2026-12-08T04:00:00Z"},
        ]
        for artifacts in invalid_artifacts:
            calls, fake = _fake_urlopen_factory([artifacts], [])
            with _mock.patch.object(app.urllib.request, "urlopen", fake):
                app.check_previous_day_and_notify()
            check(sum("notify.yml/dispatches" in r.full_url for r in calls) == 1,
                  "crossday: missing/expired/wrong-name artifact -> notification dispatched")

        # 场景3：非 schedule 触发 -> 全部跳过，连 API 都不调。
        os.environ["GITHUB_EVENT_NAME"] = "workflow_dispatch"
        calls, fake = _fake_urlopen_factory([], [])
        with _mock.patch.object(app.urllib.request, "urlopen", fake):
            app.check_previous_day_and_notify()
        check(calls == [], "crossday: non-schedule event -> skipped without API calls")

        # 防重复：今天有精确标题的成功/queued/pending notify run -> 不再 dispatch。
        os.environ["GITHUB_EVENT_NAME"] = "schedule"
        expected_title = "mimotion 昨日达标未确认（2026-12-01）"
        for run in [
            {"display_title": expected_title, "status": "completed", "conclusion": "success",
             "created_at": "2026-12-02T03:00:00Z"},
            {"display_title": expected_title, "status": "queued", "conclusion": None,
             "created_at": "2026-12-02T03:01:00Z"},
            {"display_title": expected_title, "status": "in_progress", "conclusion": None,
             "created_at": "2026-12-02T03:02:00Z"},
        ]:
            calls, fake = _fake_urlopen_factory([], [run])
            with _mock.patch.object(app.urllib.request, "urlopen", fake):
                app.check_previous_day_and_notify()
            check(not any("notify.yml/dispatches" in r.full_url for r in calls),
                  f"crossday: duplicate/success-or-pending notice today -> skipped ({run['status']})")

        # 旧标题或非当天不算去重。
        stale = [
            {"display_title": "mimotion 昨日未刷步", "status": "completed", "conclusion": "success",
             "created_at": "2026-12-02T03:00:00Z"},
            {"display_title": expected_title, "status": "completed", "conclusion": "success",
             "created_at": "2026-12-01T15:00:00Z"},
        ]
        calls, fake = _fake_urlopen_factory([], stale)
        with _mock.patch.object(app.urllib.request, "urlopen", fake):
            app.check_previous_day_and_notify()
        check(sum("notify.yml/dispatches" in r.full_url for r in calls) == 1,
              "crossday: old title or non-today notice does not suppress dispatch")
    finally:
        app.get_beijing_time = old_get_bjt
        for key, value in old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    # Completion marker: gated on full-range execution and every configured account succeeding.
    def _install_execute_stubs(app, results, full_range=True, final=False):
        app.users = "user-a#user-b"
        app.passwords = "pw-a#pw-b"
        app.use_concurrent = False
        app.sleep_seconds = 0
        app.push_config = push_util.PushConfig(is_final_run=True)
        app.run_single_account = lambda total, idx, user, passwd: results[idx]
        app.push_util.push_results = lambda results, summary, cfg: None
        app.encrypt_support = True
        app.oops = []
        app.persist_user_tokens = lambda: app.oops.append("persist_tokens")
        original_write = app.write_completion_marker

        def _record_marker(total, success_count):
            app.oops.append("write_marker")
            return original_write(total, success_count)

        app.write_completion_marker = _record_marker

    with tempfile.TemporaryDirectory() as tmpdir:
        old_cwd = os.getcwd()
        old_env = {key: os.environ.get(key) for key in ("GITHUB_EVENT_NAME", "MIMOTION_DATE", "CRON_HOURS")}
        old_write = app.write_completion_marker
        old_persist = app.persist_user_tokens
        try:
            os.chdir(tmpdir)
            os.environ["CRON_HOURS"] = "3,4,5,6,7,8"

            # 手动执行，全部成功：marker 在 token 持久化之前写入。
            os.environ["GITHUB_EVENT_NAME"] = "workflow_dispatch"
            os.environ["MIMOTION_DATE"] = "2026-12-02"
            results_ok = [
                {"success": True, "msg": "ok"},
                {"success": True, "msg": "ok"},
            ]
            _install_execute_stubs(app, results_ok)
            app.execute(full_range_run=True)
            check(app.oops == ["write_marker", "persist_tokens"],
                  "completion marker is written before token persistence")
            marker = Path(tmpdir, ".mimotion-complete", "mimotion-complete-2026-12-02.txt")
            check(marker.is_file(), "manual full-range success writes dated completion marker")
            marker_text = marker.read_text(encoding="utf-8")
            check(marker_text == "date=2026-12-02\ntotal=2\nsuccess_count=2\nfailed_count=0\n",
                  "completion marker contains only date and counts")
            for forbidden in ("user", "pw", "Traceback", "token", "password"):
                check(forbidden not in marker_text.lower(), f"completion marker excludes {forbidden!r}")

            # 任一账号失败：即使手动全量成功场景也不写 marker。
            marker.unlink()
            failed_results = [dict(results_ok[0]), {"success": False, "msg": "boom"}]
            _install_execute_stubs(app, failed_results)
            app.execute(full_range_run=True)
            check(not marker.exists(), "partial account failure does not write completion marker")

            # 空账号配置导致 execute() 失败退出，不应写 marker。
            marker.parent.mkdir(parents=True, exist_ok=True)
            app.users = "user-a"
            app.passwords = "pw-a"
            app.use_concurrent = False
            app.push_config = push_util.PushConfig(is_final_run=True)
            app.encrypt_support = False
            app.run_single_account = lambda total, idx, user, passwd: {"success": False, "msg": "boom"}
            marker.unlink(missing_ok=True)
            app.execute(full_range_run=True)
            check(not marker.exists(), "zero successful accounts does not write completion marker")

            marker.unlink(missing_ok=True)

            # 北京 16:30 的末次定时：写 marker。
            os.environ["GITHUB_EVENT_NAME"] = "schedule"
            app.get_beijing_time = lambda: _dt.datetime(2026, 11, 29, 16, 30)
            _install_execute_stubs(app, results_ok)
            app.execute(full_range_run=True)
            check(marker.is_file(), "final scheduled success writes completion marker")

            # 北京 11:30 的中间槽位：即使全部成功也不写 marker。
            marker.unlink()
            _install_execute_stubs(app, results_ok, full_range=False)
            app.execute(full_range_run=False)
            check(not marker.exists(), "intermediate scheduled success does not write completion marker")

            # 状态决策只计算一次：执行中途跨过 16:00 也不改变步数范围和完成结论。
            marker.unlink(missing_ok=True)
            decisions = []
            original_is_final = app.is_final_scheduled_run

            def _counting_is_final(_config):
                decisions.append(1)
                return True if len(decisions) == 1 else False

            app.is_final_scheduled_run = _counting_is_final
            app.get_beijing_time = lambda: _dt.datetime(2026, 11, 29, 15, 30)
            event_name = os.environ["GITHUB_EVENT_NAME"]
            config_value = app.config
            try:
                event_name = os.environ["GITHUB_EVENT_NAME"]
                config_value = app.config
                app.config = {"MIN_STEP": "15000", "MAX_STEP": "16000"}
                final = event_name == "schedule" and app.is_final_scheduled_run(app.config)
                full_range = event_name == "workflow_dispatch" or final
                min_step, max_step = app.get_min_max_for_run(full_range, final)
                app.get_beijing_time = lambda: _dt.datetime(2026, 11, 29, 16, 30)
                _install_execute_stubs(app, results_ok, full_range=full_range)
                app.execute(full_range)
            finally:
                app.is_final_scheduled_run = original_is_final
                app.config = config_value
                os.environ["GITHUB_EVENT_NAME"] = event_name
            check((min_step, max_step) == (15000, 16000) and marker.is_file() and len(decisions) == 1,
                  "run decision is computed once and reused for steps and completion")
        finally:
            os.chdir(old_cwd)
            app.write_completion_marker = old_write
            app.persist_user_tokens = old_persist
            for key, value in old_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    # Workflow wiring exists (重复的账号失败推送步骤已删除).
    workflow = (ROOT / ".github/workflows/run.yml").read_text(encoding="utf-8")
    for needle in [
        "target_date:",
        "MIMOTION_DATE: ${{ inputs.target_date }}",
        "GITHUB_EVENT_NAME: ${{ github.event_name }}",
        "GITHUB_TOKEN: ${{ secrets.PAT }}",
        "if: failure()",
        "git diff --cached --quiet",
        "name: Resolve completion marker",
        "name: Publish completion marker",
        "if: success() && steps.completion.outputs.completion_date != ''",
        "uses: actions/upload-artifact@v4",
        "name: mimotion-complete-${{ steps.completion.outputs.completion_date }}",
        "if: success() && steps.completion.outputs.completion_date != ''",
        'output_file = os.environ["GITHUB_OUTPUT"]',
        "git add encrypted_tokens.data",
    ]:
        check(needle in workflow, f"workflow contains {needle!r}")
    check("账号刷步失败时推送 PushPlus" not in workflow, "duplicate account-failure push step removed")
    publish_pos = workflow.index("name: Publish completion marker")
    persist_pos = workflow.index("name: persist tokens")
    check(publish_pos < persist_pos, "workflow publishes completion artifact before token persistence")

    print("ALL SELF-TESTS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
