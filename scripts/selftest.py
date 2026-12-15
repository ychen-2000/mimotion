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

    # Step strategy: fixed partial slots use time ratio; manual/final use full range with 9000 floor.
    import main as app

    app.config = {"MIN_STEP": "18000", "MAX_STEP": "25000"}
    app.time_bj = app.get_beijing_time().replace(hour=2, minute=30, second=0, microsecond=0)

    os.environ.pop("GITHUB_EVENT_NAME", None)
    os.environ.pop("GITHUB_EVENT_SCHEDULE", None)
    os.environ.pop("CRON_HOURS", None)
    app.get_beijing_time = lambda: _dt.datetime(2026, 11, 29, 2, 30)
    scheduled_min, scheduled_max = app.get_min_max_for_run(False, False)
    check((scheduled_min, scheduled_max) == (2045, 2840), "02:30 partial run uses time ratio")
    app.get_beijing_time = lambda: _dt.datetime(2026, 11, 29, 9, 30)
    app.time_bj = _dt.datetime(2026, 11, 29, 9, 30)
    delayed_min, delayed_max = app.get_min_max_for_run(False, False)
    check((delayed_min, delayed_max) == (7772, 10795), "09:30 last partial run uses time ratio")

    os.environ["GITHUB_EVENT_NAME"] = "workflow_dispatch"
    manual_min, manual_max = app.get_min_max_for_run(True, False)
    check((manual_min, manual_max) == (18000, 25000), "manual dispatch uses full configured range")

    app.config = {"MIN_STEP": "5000", "MAX_STEP": "6000"}
    manual_min, manual_max = app.get_min_max_for_run(True, False)
    check((manual_min, manual_max) == (9000, 9000), "manual dispatch floors at 9000 steps")

    # 末次定时执行用完整步数范围刷满，身份只看事件 cron，不看实际运行时间。
    app.config = {"MIN_STEP": "15000", "MAX_STEP": "16000"}
    os.environ["GITHUB_EVENT_NAME"] = "schedule"
    os.environ["GITHUB_EVENT_SCHEDULE"] = app.FINAL_SCHEDULE_CRON
    app.get_beijing_time = lambda: _dt.datetime(2026, 11, 29, 10, 23)
    final_min, final_max = app.get_min_max_for_run(True, app.is_final_scheduled_run(app.config))
    check((final_min, final_max) == (15000, 16000), "10:23 final scheduled run uses full range (fills steps)")
    # 09:30 是倒数第二次，即使被延迟到 10:40 仍按时间比例、不是末次身份。
    os.environ["GITHUB_EVENT_SCHEDULE"] = app.PARTIAL_SCHEDULE_CRON
    app.get_beijing_time = lambda: _dt.datetime(2026, 11, 29, 10, 40)
    app.time_bj = _dt.datetime(2026, 11, 29, 10, 40)
    middle_min, middle_max = app.get_min_max_for_run(False, app.is_final_scheduled_run(app.config))
    check(middle_max < 16000, "delayed 09:30 partial stays time-ratio (not final)")
    os.environ.pop("GITHUB_EVENT_NAME", None)
    os.environ.pop("GITHUB_EVENT_SCHEDULE", None)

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

    # 运行身份：只认字面量 github.event.schedule；实际小时/CRON_HOURS/PUSH_PLUS_HOUR 不再改变身份。
    app.config = {}
    original_bjt = app.get_beijing_time
    os.environ["CRON_HOURS"] = "0,1,2,12,18,20,22"
    os.environ["GITHUB_EVENT_NAME"] = "schedule"
    os.environ["GITHUB_EVENT_SCHEDULE"] = app.FINAL_SCHEDULE_CRON
    app.get_beijing_time = lambda: _dt.datetime(2026, 11, 29, 10, 23)
    check(app.is_final_scheduled_run({}) is True, "literal final cron counted as final")
    app.get_beijing_time = lambda: _dt.datetime(2026, 11, 29, 20, 0)
    check(app.is_final_scheduled_run({}) is True, "delayed final cron stays final")
    os.environ["GITHUB_EVENT_SCHEDULE"] = app.PARTIAL_SCHEDULE_CRON
    app.get_beijing_time = lambda: _dt.datetime(2026, 11, 29, 10, 40)
    check(app.is_final_scheduled_run({}) is False, "delayed partial cron never becomes final")
    os.environ["GITHUB_EVENT_SCHEDULE"] = app.FINAL_SCHEDULE_CRON
    check(app.is_final_scheduled_run({"PUSH_PLUS_HOUR": "20"}) is True,
          "PUSH_PLUS_HOUR does not override literal final cron")
    os.environ["GITHUB_EVENT_NAME"] = "workflow_dispatch"
    app.get_beijing_time = lambda: _dt.datetime(2026, 11, 29, 10, 23)
    check(app.is_final_scheduled_run({}) is False, "manual dispatch is never final even at final time")

    os.environ["GITHUB_EVENT_NAME"] = "schedule"
    os.environ["GITHUB_EVENT_SCHEDULE"] = "30 0 * * *"
    check(app.get_scheduled_run_kind() == "partial", "02:30 cron is scheduled partial")
    for hour in ("1", "18", "20", "22"):
        os.environ["GITHUB_EVENT_SCHEDULE"] = f"30 {hour} * * *"
        check(app.get_scheduled_run_kind() == "partial", f"UTC hour {hour} cron is scheduled partial")
    os.environ["GITHUB_EVENT_SCHEDULE"] = app.FINAL_SCHEDULE_CRON
    check(app.get_scheduled_run_kind() == "final", "10:23 cron is final by event identity")
    os.environ["GITHUB_EVENT_SCHEDULE"] = app.CLOUD_SCHEDULE_CRON
    check(app.is_cloud_scheduled_run() is True, "20:00 cron is identified as cloud check")
    check(app.get_scheduled_run_kind() == "cloud" and not app.is_final_scheduled_run({})
          and not app.is_partial_scheduled_run(),
          "cloud check is distinct from final and partial identities")
    os.environ["GITHUB_EVENT_SCHEDULE"] = "0 3 * * *"
    check(app.get_scheduled_run_kind() == "partial", "unknown schedule is guarded as partial")
    app.get_beijing_time = original_bjt
    os.environ.pop("GITHUB_EVENT_NAME", None)
    os.environ.pop("GITHUB_EVENT_SCHEDULE", None)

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

    env_keys = ("GITHUB_EVENT_NAME", "GITHUB_EVENT_SCHEDULE", "GITHUB_TOKEN", "GITHUB_REPOSITORY")
    old_env = {key: os.environ.get(key) for key in env_keys}
    old_get_bjt = app.get_beijing_time
    try:
        app.get_beijing_time = lambda: FIXED_NOW
        os.environ["GITHUB_REPOSITORY"] = "owner/repo"
        os.environ["GITHUB_TOKEN"] = "test-token"

        # 场景1：昨天有未过期的精确命名 artifact -> 不通知。
        os.environ["GITHUB_EVENT_NAME"] = "schedule"
        os.environ["GITHUB_EVENT_SCHEDULE"] = app.FINAL_SCHEDULE_CRON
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
        os.environ["GITHUB_EVENT_SCHEDULE"] = app.FINAL_SCHEDULE_CRON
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
        old_env = {key: os.environ.get(key) for key in ("GITHUB_EVENT_NAME", "GITHUB_EVENT_SCHEDULE", "MIMOTION_DATE", "CRON_HOURS")}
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

            # 北京 10:23 的末次定时：写 marker。
            os.environ["GITHUB_EVENT_NAME"] = "schedule"
            os.environ["GITHUB_EVENT_SCHEDULE"] = app.FINAL_SCHEDULE_CRON
            app.get_beijing_time = lambda: _dt.datetime(2026, 11, 29, 10, 23)
            _install_execute_stubs(app, results_ok)
            app.execute(full_range_run=True)
            check(marker.is_file(), "10:23 final scheduled success writes completion marker")

            # 北京 02:30 的中间槽位：即使全部成功也不写 marker。
            marker.unlink()
            os.environ["GITHUB_EVENT_SCHEDULE"] = app.PARTIAL_SCHEDULE_CRON
            app.get_beijing_time = lambda: _dt.datetime(2026, 11, 29, 2, 30)
            _install_execute_stubs(app, results_ok, full_range=False)
            app.execute(full_range_run=False)
            check(not marker.exists(), "intermediate scheduled success does not write completion marker")

            # 状态决策只计算一次：执行中途跨过 10:23 也不改变步数范围和完成结论。
            marker.unlink(missing_ok=True)
            decisions = []
            original_is_final = app.is_final_scheduled_run

            def _counting_is_final(_config):
                decisions.append(1)
                return True if len(decisions) == 1 else False

            app.is_final_scheduled_run = _counting_is_final
            app.get_beijing_time = lambda: _dt.datetime(2026, 11, 29, 10, 30)
            event_name = os.environ["GITHUB_EVENT_NAME"]
            schedule = os.environ["GITHUB_EVENT_SCHEDULE"]
            config_value = app.config
            try:
                app.config = {"MIN_STEP": "15000", "MAX_STEP": "16000"}
                os.environ["GITHUB_EVENT_SCHEDULE"] = app.FINAL_SCHEDULE_CRON
                final = app.is_final_scheduled_run(app.config)
                full_range = event_name == "workflow_dispatch" or final
                min_step, max_step = app.get_min_max_for_run(full_range, final)
                app.get_beijing_time = lambda: _dt.datetime(2026, 11, 29, 10, 40)
                _install_execute_stubs(app, results_ok, full_range=full_range)
                app.execute(full_range)
            finally:
                app.is_final_scheduled_run = original_is_final
                app.config = config_value
                os.environ["GITHUB_EVENT_NAME"] = event_name
                os.environ["GITHUB_EVENT_SCHEDULE"] = schedule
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

    # 中间槽位防覆盖预检：终时段、已有完成标记、API 异常均跳过；仅身份为 partial 才生效。
    partial_check_env = ("GITHUB_EVENT_NAME", "GITHUB_EVENT_SCHEDULE", "GITHUB_TOKEN", "GITHUB_REPOSITORY",
                         "GITHUB_RUN_ID", "MIMOTION_DATE")
    old_partial_env = {key: os.environ.get(key) for key in partial_check_env}
    old_artifact_check = app._completion_artifact_exists
    try:
        os.environ["GITHUB_EVENT_NAME"] = "schedule"
        os.environ["GITHUB_EVENT_SCHEDULE"] = app.PARTIAL_SCHEDULE_CRON
        os.environ["GITHUB_TOKEN"] = "test-token"
        os.environ["GITHUB_REPOSITORY"] = "owner/repo"
        os.environ["GITHUB_RUN_ID"] = "123456"
        os.environ["MIMOTION_DATE"] = "2026-12-02"
        before_final = _datetime(2026, 12, 2, 9, 52, tzinfo=_timezone(_timedelta(hours=8)))
        at_final = _datetime(2026, 12, 2, 10, 23, tzinfo=_timezone(_timedelta(hours=8)))
        delayed = _datetime(2026, 12, 2, 16, 5, tzinfo=_timezone(_timedelta(hours=8)))

        app._completion_artifact_exists = lambda token, date, now: (_ for _ in ()).throw(
            AssertionError("artifact API must not be queried after final slot start")
        )
        check(app.should_skip_partial_run("test-token", "2026-12-02", at_final)
              == (True, "reached-final-slot-start-10:23-bj"),
              "partial run at 10:23 skips before any API query")
        before_noon = _datetime(2026, 12, 2, 11, 59, 59, tzinfo=_timezone(_timedelta(hours=8)))
        check(app.should_skip_partial_run("test-token", "2026-12-02", before_noon)
              == (True, "reached-final-slot-start-10:23-bj"),
              "partial run through 11:59:59 skips to leave final window")

        app._completion_artifact_exists = lambda token, date, now: True
        check(app.should_skip_partial_run("test-token", "2026-12-02", before_final)
              == (True, "target-date-completion-artifact-exists"),
              "partial run skips when target-date completion artifact exists")

        def _raise_api(_token, _date, _now):
            raise RuntimeError("API down")

        app._completion_artifact_exists = _raise_api
        check(app.should_skip_partial_run("test-token", "2026-12-02", before_final)
              == (True, "completion-artifact-check-failed"),
              "partial run skips when artifact API query fails")

        app._completion_artifact_exists = lambda token, date, now: False
        os.environ.pop("GITHUB_TOKEN", None)
        check(app.should_skip_partial_run("", "2026-12-02", before_final)
              == (True, "missing-github-token-or-repository-cannot-verify-completion"),
              "partial run skips when completion cannot be verified")
        os.environ["GITHUB_TOKEN"] = "test-token"
        check(app.should_skip_partial_run("test-token", "2026-12-02", before_final)
              == (False, "no-completion-artifact-and-before-final-slot-start"),
              "partial run proceeds only before final slot with verified no artifact")

        os.environ["GITHUB_EVENT_SCHEDULE"] = app.FINAL_SCHEDULE_CRON
        check(app.should_skip_partial_run("test-token", "2026-12-02", delayed)[0] is False,
              "final schedule is exempt from partial skip guard")
        os.environ["GITHUB_EVENT_SCHEDULE"] = "0 3 * * *"
        check(app.should_skip_partial_run("test-token", "2026-12-02", at_final)[0] is True,
              "unknown/stale schedule cron is treated as partial and guarded")
        os.environ["GITHUB_EVENT_NAME"] = "workflow_dispatch"
        check(app.should_skip_partial_run("test-token", "2026-12-02", delayed)[0] is False,
              "manual run is exempt from partial skip guard")
    finally:
        app._completion_artifact_exists = old_artifact_check
        for key, value in old_partial_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    # 延迟 partial 升级：北京 10:23（含）后，按 run API 的 created_at 确认同日归属，且无完成凭证才全量恢复。
    late_env = ("GITHUB_EVENT_NAME", "GITHUB_EVENT_SCHEDULE", "GITHUB_TOKEN", "GITHUB_REPOSITORY",
                "GITHUB_RUN_ID", "MIMOTION_DATE")
    old_late_env = {key: os.environ.get(key) for key in late_env}
    old_run_api = app._github_api_request
    late_now = _datetime(2026, 12, 2, 17, 47, tzinfo=_timezone(_timedelta(hours=8)))
    # created_at=09:47Z -> 北京 17:47，同日、晚于首个 02:30 部分槽位，且不晚于运行时刻。
    same_day_created = {"created_at": "2026-12-02T09:47:00Z"}
    try:
        os.environ["GITHUB_EVENT_NAME"] = "schedule"
        os.environ["GITHUB_EVENT_SCHEDULE"] = app.PARTIAL_SCHEDULE_CRON
        os.environ["GITHUB_TOKEN"] = "test-token"
        os.environ["GITHUB_REPOSITORY"] = "owner/repo"
        os.environ["GITHUB_RUN_ID"] = "123456"
        os.environ["MIMOTION_DATE"] = "2026-12-02"

        def _late_api(created, has_marker):
            calls = []

            def _fake(url, token, payload=None, timeout=None):
                calls.append(url)
                assert token == "test-token"
                if "/actions/runs/123456" in url:
                    return created
                if "/actions/artifacts" in url:
                    artifacts = []
                    if has_marker:
                        artifacts = [{
                            "name": "mimotion-complete-2026-12-02",
                            "expired": False,
                            "deleted_at": None,
                            "expires_at": "2026-12-09T12:00:00Z",
                        }]
                    return {"artifacts": artifacts}
                raise AssertionError(f"unexpected URL: {url}")

            return calls, _fake

        calls, fake = _late_api(same_day_created, False)
        with _mock.patch.object(app, "_github_api_request", fake):
            promoted, reason = app.should_promote_late_partial("test-token", "2026-12-02", late_now)
        check(promoted is True and reason == "late-partial-promoted-to-full-recovery",
              "10:23+ partial with same-BJ-date run created_at and no marker promotes")
        check(any("/repos/owner/repo/actions/runs/123456" in url for url in calls),
              "promotion uses exact GET /repos/{repo}/actions/runs/{GITHUB_RUN_ID}")

        calls, fake = _late_api(same_day_created, True)
        with _mock.patch.object(app, "_github_api_request", fake):
            promoted, reason = app.should_promote_late_partial("test-token", "2026-12-02", late_now)
        check(promoted is False and reason == "target-date-completion-artifact-exists",
              "same-day partial with existing marker does not promote")

        def _boom(url, token, payload=None, timeout=None):
            raise RuntimeError("API down")

        with _mock.patch.object(app, "_github_api_request", _boom):
            try:
                app.should_promote_late_partial("test-token", "2026-12-02", late_now)
            except RuntimeError as exc:
                check("late-recovery-verification-failed" in str(exc),
                      "run/artifact API error raises visibly and blocks promotion/write")
            else:
                raise AssertionError("run/artifact API error was swallowed")

        # created_at 落在北京时间前一日的部分槽位之前：保守拒绝，避免把跨日 run 当同日恢复。
        previous_day_created = {"created_at": "2026-12-01T15:00:00Z"}  # 北京 12/01 23:00
        calls, fake = _late_api(previous_day_created, False)
        with _mock.patch.object(app, "_github_api_request", fake):
            promoted, reason = app.should_promote_late_partial("test-token", "2026-12-02", late_now)
        check(promoted is False and reason == "run-created-at-not-target-beijing-date",
              "run created on previous Beijing day cannot promote")

        # 同日但早于第一个部分槽位（北京 01:00）同样证据不足。
        too_early_created = {"created_at": "2026-12-01T17:00:00Z"}  # 北京 12/02 01:00
        calls, fake = _late_api(too_early_created, False)
        with _mock.patch.object(app, "_github_api_request", fake):
            promoted, reason = app.should_promote_late_partial("test-token", "2026-12-02", late_now)
        check(promoted is False and reason == "run-created-before-first-partial-slot-ambiguous",
              "run created before first partial slot is rejected as ambiguous")

        # 未知/历史 cron 即使有同日 created_at 也不能升级。
        os.environ["GITHUB_EVENT_SCHEDULE"] = "0 3 * * *"
        calls, fake = _late_api(same_day_created, False)
        with _mock.patch.object(app, "_github_api_request", fake):
            promoted, reason = app.should_promote_late_partial("test-token", "2026-12-02", late_now)
        check(promoted is False and reason == "unknown-cron-cannot-promote",
              "unknown cron cannot promote even with same-day run creation")

        # 10:23 的边界：10:22:59 不进入升级路径，10:23:00 进入；不再有 12:00 宽限期。
        os.environ["GITHUB_EVENT_SCHEDULE"] = app.PARTIAL_SCHEDULE_CRON
        calls, fake = _late_api(same_day_created, False)
        with _mock.patch.object(app, "_github_api_request", fake):
            promoted, reason = app.should_promote_late_partial(
                "test-token", "2026-12-02",
                _datetime(2026, 12, 2, 10, 22, 59, tzinfo=_timezone(_timedelta(hours=8))))
        check(promoted is False and reason == "before-final-slot-start-10:23-bj" and calls == [],
              "10:22:59 never promotes and makes no API calls")
        boundary_created = {"created_at": "2026-12-01T18:30:00Z"}  # 北京 12/02 02:30
        calls, fake = _late_api(boundary_created, False)
        with _mock.patch.object(app, "_github_api_request", fake):
            promoted, _ = app.should_promote_late_partial(
                "test-token", "2026-12-02",
                _datetime(2026, 12, 2, 10, 23, tzinfo=_timezone(_timedelta(hours=8))))
        check(promoted is True, "10:23:00 inclusive promotion boundary")

        # created_at 晚于运行时刻不可信，按 API 错误抛出，绝不写入。
        future_created = {"created_at": "2026-12-02T23:00:00Z"}  # 北京 12/03 07:00
        calls, fake = _late_api(future_created, False)
        with _mock.patch.object(app, "_github_api_request", fake):
            try:
                app.should_promote_late_partial("test-token", "2026-12-02", late_now)
            except RuntimeError as exc:
                check("late-recovery-verification-failed" in str(exc),
                      "future run created_at cannot promote")
            else:
                raise AssertionError("future run created_at was accepted")

        # 手动触发完全不经过 run-created guard。
        os.environ["GITHUB_EVENT_NAME"] = "workflow_dispatch"
        with _mock.patch.object(app, "_github_api_request", _boom):
            promoted, reason = app.should_promote_late_partial("test-token", "2026-12-02", late_now)
        check(promoted is False and reason == "not-a-scheduled-partial-run",
              "manual trigger is never treated as a late partial")
        check(app.should_skip_partial_run("test-token", "2026-12-02", late_now)[0] is False,
              "manual trigger is never blocked by partial skip guard")
    finally:
        app._github_api_request = old_run_api
        for key, value in old_late_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    with _mock.patch.object(app, "_dispatch_notify") as notify:
        app.notify_late_partial_recovery("2026-12-02", (2, 1, None))
        check(notify.call_count == 0, "incomplete late recovery has no success notice")
        app.notify_late_partial_recovery("2026-12-02", (2, 2, "marker.txt"))
        check(notify.call_count == 1 and "延迟任务恢复完成" in notify.call_args.args[0],
              "late recovery uses distinct notice and requires written marker")

    # 20:00 云端核对：有效标记静默；查询异常不改数据但抛错给工作流告警；缺失才完整恢复。
    cloud_now = _datetime(2026, 12, 2, 20, 0, tzinfo=_timezone(_timedelta(hours=8)))
    with _mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "owner/repo"}):
        for has_marker in (True, False):
            with _mock.patch.object(app, "_completion_artifact_exists", return_value=has_marker):
                check(app.recovery_is_needed("test-token", "2026-12-02", cloud_now) is not has_marker,
                      f"recovery requires confirmed absence of marker (has_marker={has_marker})")
        with _mock.patch.object(app, "_completion_artifact_exists", side_effect=RuntimeError("API down")):
            try:
                app.recovery_is_needed("test-token", "2026-12-02", cloud_now)
            except RuntimeError as exc:
                check("API down" in str(exc), "recovery query error propagates without submission")
            else:
                raise AssertionError("recovery query error was swallowed")
    with _mock.patch.object(app, "_dispatch_notify") as notify:
        app.notify_cloud_recovery("2026-12-02", (2, 1, None))
        check(notify.call_count == 0, "incomplete cloud recovery has no success notice")
        app.notify_cloud_recovery("2026-12-02", (2, 2, "marker.txt"))
        check(notify.call_count == 1 and "待工作流上传" in notify.call_args.args[1],
              "cloud notice requires written marker and does not claim upload")

    with _mock.patch.object(app, "_dispatch_notify") as notify:
        date = "2026-12-02"
        success = (3, 3, "marker.txt")
        app.notify_manual_backfill("workflow_dispatch", False, date, (3, 2, None))
        app.notify_manual_backfill("workflow_dispatch", True, date, success)
        app.notify_manual_backfill("schedule", False, date, success)
        check(notify.call_count == 0, "manual success notice excludes partial failure, Mac recovery, and schedules")
        app.notify_manual_backfill("workflow_dispatch", False, date, success)
        check(notify.call_count == 1 and date in notify.call_args.args[0],
              "manual full success dispatches one dated PushPlus notice")

    # Artifact query uses server-side exact name filter, and malformed responses fail loudly.
    with _mock.patch.object(app, "_github_api_request", return_value={"artifacts": []}) as api:
        check(app._completion_artifact_exists("t", "2026-12-02", FIXED_NOW) is False,
              "empty exact artifact query is treated as no marker")
        query = api.call_args.args[0]
        check("name=mimotion-complete-2026-12-02" in query and "per_page=100" in query,
              "artifact API uses exact name filter")
    with _mock.patch.object(app, "_github_api_request", return_value={"unexpected": "shape"}):
        try:
            app._completion_artifact_exists("t", "2026-12-02", FIXED_NOW)
        except ValueError:
            print("PASS malformed artifact API response raises")
        else:
            raise AssertionError("malformed artifact API response accepted")

    # Workflow wiring exists (重复的账号失败推送步骤已删除).
    workflow = (ROOT / ".github/workflows/run.yml").read_text(encoding="utf-8")
    for needle in [
        "target_date:",
        "MIMOTION_DATE: ${{ inputs.target_date }}",
        "GITHUB_EVENT_NAME: ${{ github.event_name }}",
        "GITHUB_EVENT_SCHEDULE: ${{ github.event.schedule }}",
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
    for cron in ("'30 0,1,18,20,22 * * *'", "'23 2 * * *'", "'0 12 * * *'"):
        check(f"- cron: {cron}" in workflow, f"run.yml contains fixed cron {cron}")
    for old_cron in ("'30 3,4,5,6 * * *'", "'53 6 * * *'", "'23 7 * * *'"):
        check(f"- cron: {old_cron}" not in workflow, f"run.yml removed stale cron {old_cron}")
    check("cancel-in-progress: false" in workflow and "group: mimotion-brush-steps" in workflow,
          "all schedules including cloud check share the non-cancelling concurrency group")
    check("CRON_HOURS" not in workflow, "run.yml no longer rewrites schedule via CRON_HOURS")
    workflow_dir = ROOT / ".github/workflows"
    check(all(not (workflow_dir / name).exists() for name in ("cron.yml", "star.yml", "inspect_configs.yml")),
          "retired workflows are removed")
    check((workflow_dir / "notify.yml").is_file(), "PushPlus notification workflow is kept")
    publish_pos = workflow.index("name: Publish completion marker")
    persist_pos = workflow.index("name: persist tokens")
    check(publish_pos < persist_pos, "workflow publishes completion artifact before token persistence")

    # 20:00 云端任务的日期归属必须精确到本次 run created_at。实际观测：
    # 2026-12-04T20:04:00Z = 北京 12/05 04:04，应恢复 12/04，绝不写入 12/05。
    cloud_env = ("GITHUB_EVENT_NAME", "GITHUB_EVENT_SCHEDULE", "GITHUB_TOKEN", "GITHUB_REPOSITORY",
                 "GITHUB_RUN_ID", "MIMOTION_DATE")
    old_cloud_env = {key: os.environ.get(key) for key in cloud_env}
    old_run_api = app._github_api_request
    observed_now = _datetime(2026, 12, 5, 4, 4, tzinfo=_timezone(_timedelta(hours=8)))
    try:
        os.environ["GITHUB_EVENT_NAME"] = "schedule"
        os.environ["GITHUB_EVENT_SCHEDULE"] = app.CLOUD_SCHEDULE_CRON
        os.environ["GITHUB_TOKEN"] = "test-token"
        os.environ["GITHUB_REPOSITORY"] = "owner/repo"
        os.environ["GITHUB_RUN_ID"] = "123456"
        os.environ.pop("MIMOTION_DATE", None)

        calls = []

        def _fake_run_api(url, token, payload=None, timeout=None):
            calls.append(url)
            assert token == "test-token"
            return {"created_at": "2026-12-04T20:04:00Z"}

        with _mock.patch.object(app, "_github_api_request", _fake_run_api):
            inferred, reason = app.resolve_cloud_target_date(observed_now)
        check(inferred == "2026-12-04" and "mapped-to-yesterday" in reason,
              "observed 20:04Z Dec 4 / 04:04 Dec 5 cloud run maps to 2026-12-04, never today")
        check(any("/repos/owner/repo/actions/runs/123456" in url for url in calls),
              "overnight cloud date uses exact current GITHUB_RUN_ID metadata")

        # 前一日 20:00 之后创建的 run 也归属前一日；今天 10:23–20:00 创建则歧义拒绝。
        with _mock.patch.object(app, "_github_api_request",
                                lambda *a, **k: {"created_at": "2026-12-04T12:00:00Z"}):
            inferred, _ = app.resolve_cloud_target_date(observed_now)
        check(inferred == "2026-12-04", "previous-day created_at at/after 20:00 BJ maps to previous day")
        with _mock.patch.object(app, "_github_api_request",
                                lambda *a, **k: {"created_at": "2026-12-05T12:10:00Z"}):
            inferred, reason = app.resolve_cloud_target_date(
                _datetime(2026, 12, 5, 20, 10, tzinfo=_timezone(_timedelta(hours=8)))
            )
        check(inferred == "2026-12-05" and "mapped-to-today" in reason,
              "normal same-day 20:00 cloud run maps to today using exact metadata")

        with _mock.patch.object(app, "_github_api_request",
                                lambda *a, **k: {"created_at": "2026-12-05T03:00:00Z"}):
            try:
                app.resolve_cloud_target_date(
                    _datetime(2026, 12, 5, 12, 0, tzinfo=_timezone(_timedelta(hours=8)))
                )
            except RuntimeError as exc:
                check("ambiguous" in str(exc), "current-day 10:23–20:00 cloud creation is rejected as ambiguous")
            else:
                raise AssertionError("ambiguous cloud creation was accepted")

        # 超过一天、未知 cron 或 API 失败都不猜日期，并发出可见告警。
        ambiguous_cases = [
            ({"created_at": "2026-12-03T20:04:00Z"}, observed_now),
            ({"unexpected": "shape"}, observed_now),
            (RuntimeError("API down"), observed_now),
        ]
        for response, now in ambiguous_cases:
            if isinstance(response, Exception):
                side_effect = lambda *a, _exc=response, **k: (_ for _ in ()).throw(_exc)
                patch = _mock.patch.object(app, "_github_api_request", side_effect)
            else:
                patch = _mock.patch.object(app, "_github_api_request", return_value=response)
            with patch, _mock.patch.object(app, "_dispatch_notify") as notify:
                try:
                    app.resolve_cloud_target_date(now)
                except (RuntimeError, ValueError):
                    pass
                else:
                    raise AssertionError(f"stale/unknown cloud metadata accepted: {response}")
                app.dispatch_verification_alert("20:00 云端任务", RuntimeError("test-ambiguity"))
            check(notify.call_count == 1 and "安全跳过" in notify.call_args.args[0],
                  "cloud ambiguity is observable via notify workflow alert")

        os.environ["GITHUB_EVENT_SCHEDULE"] = app.PARTIAL_SCHEDULE_CRON
        with _mock.patch.object(app, "_github_api_request",
                                lambda *a, **k: {"created_at": "2026-12-04T20:04:00Z"}):
            try:
                app.resolve_cloud_target_date(observed_now)
            except RuntimeError as exc:
                check("not-a-cloud-scheduled-run" in str(exc), "non-cloud cron cannot use overnight mapping")
            else:
                raise AssertionError("non-cloud cron accepted overnight mapping")
    finally:
        app._github_api_request = old_run_api
        for key, value in old_cloud_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    # Ambiguous 20:00 cloud run created today 10:23–20:00: before alerting, read ONLY
    # yesterday's completion artifact via the existing helper. Present -> silent exit 0;
    # missing or lookup error -> keep the original alert; other resolver errors unchanged.
    # Tested through the small pure helper + typed exception, without live dispatch/writes.
    ambiguous_created = "2026-12-11T04:58:53Z"  # Beijing 12:58:53, inside 10:23–20:00 window
    ambiguity_now = _datetime(2026, 12, 11, 12, 59, tzinfo=_timezone(_timedelta(hours=8)))
    yesterday_date = "2026-12-10"

    # The ambiguous condition raises a distinct, typed error (not a generic RuntimeError
    # that other resolver failures could accidentally match).
    check(issubclass(app.CloudTargetDateAmbiguousError, RuntimeError)
          and app.CloudTargetDateAmbiguousError.TOKEN == "created-today-10:23-to-20:00-ambiguous"
          and "ambiguous" in str(app.CloudTargetDateAmbiguousError()),
          "today-10:23-to-20:00 ambiguity is a typed, identifiable exception")
    check(app.CloudTargetDateAmbiguousError().args[0]
          != "cloud-date-verification-failed: run-created-at-outside-bounded-24h-window",
          "other resolver errors cannot be confused with the ambiguous condition")

    # The helper is read-only and delegates to the existing artifact lookup with yesterday's
    # Beijing date, preserving the token and runtime timestamp.
    calls = []
    with _mock.patch.object(app, "_completion_artifact_exists",
                            lambda tok, date, now: calls.append((tok, date, now)) or True):
        check(app.ambiguous_cloud_yesterday_complete("test-token", ambiguity_now) is True,
              "ambiguous cloud: yesterday artifact present -> read-only precheck returns true")
    check(len(calls) == 1 and calls[0] == ("test-token", yesterday_date, ambiguity_now),
          "ambiguous cloud precheck queries exact yesterday Beijing artifact via existing helper")

    calls = []
    with _mock.patch.object(app, "_completion_artifact_exists",
                            lambda tok, date, now: calls.append((tok, date, now)) or False):
        check(app.ambiguous_cloud_yesterday_complete("test-token", ambiguity_now) is False,
              "ambiguous cloud: yesterday artifact missing -> caller still alerts")
    check(len(calls) == 1 and calls[0][1] == yesterday_date,
          "missing artifact still performs exactly one yesterday lookup")

    def _raise_artifact_lookup(*_a, **_k):
        raise RuntimeError("artifact API down")

    with _mock.patch.object(app, "_completion_artifact_exists", _raise_artifact_lookup):
        check(app.ambiguous_cloud_yesterday_complete("test-token", ambiguity_now) is False,
              "ambiguous cloud: yesterday artifact lookup error -> caller still alerts")

    # Injected lookup exercises the same code path with a realistic yesterday artifact
    # (expires after now) while keeping the test isolated from the network.
    yesterday_artifact = {
        "name": f"mimotion-complete-{yesterday_date}",
        "expired": False, "deleted_at": None,
        "expires_at": "2026-12-17T04:00:00Z",
    }
    with _mock.patch.object(app, "_github_api_request",
                            lambda *a, **k: {"artifacts": [yesterday_artifact]}):
        check(app._completion_artifact_exists("test-token", yesterday_date, ambiguity_now) is True,
              "yesterday completion artifact with exact name and unexpired TTL is valid")

    # Only the ambiguous condition should be caught by the typed handler. Verify the
    # resolver still raises that exact type for created_at 04:58:53Z on 2026-12-11,
    # and raises plain RuntimeError for the neighboring non-ambiguous cases.
    cloud_env = ("GITHUB_EVENT_NAME", "GITHUB_EVENT_SCHEDULE", "GITHUB_TOKEN", "GITHUB_REPOSITORY",
                 "GITHUB_RUN_ID")
    old_cloud_env = {key: os.environ.get(key) for key in cloud_env}
    try:
        os.environ["GITHUB_EVENT_NAME"] = "schedule"
        os.environ["GITHUB_EVENT_SCHEDULE"] = app.CLOUD_SCHEDULE_CRON
        os.environ["GITHUB_TOKEN"] = "test-token"
        os.environ["GITHUB_REPOSITORY"] = "owner/repo"
        os.environ["GITHUB_RUN_ID"] = "123456"
        with _mock.patch.object(app, "_github_api_request",
                                lambda *a, **k: {"created_at": ambiguous_created}):
            try:
                app.resolve_cloud_target_date(ambiguity_now)
            except app.CloudTargetDateAmbiguousError:
                print("PASS 2026-12-11T04:58:53Z cloud run raises typed ambiguity error")
            else:
                raise AssertionError("ambiguous cloud run did not raise typed error")
        # Neighboring windows still map to a date; they must NOT be typed as the
        # special ambiguity that triggers the yesterday-artifact precheck.
        for created, now, expected_date in [
            ("2026-12-11T01:00:00Z", ambiguity_now, "2026-12-10"),  # Beijing 09:00, before 10:23
            ("2026-12-11T12:10:00Z",
             _datetime(2026, 12, 11, 20, 11, tzinfo=_timezone(_timedelta(hours=8))),
             "2026-12-11"),  # Beijing 20:10, at/after 20:00
        ]:
            with _mock.patch.object(app, "_github_api_request",
                                    lambda *a, _c=created, **k: {"created_at": _c}):
                inferred, _reason = app.resolve_cloud_target_date(now)
            check(inferred == expected_date,
                  f"non-ambiguous cloud creation {created} maps to {expected_date} without typed ambiguity")

        # Truly stale/out-of-window creation stays an ordinary verification failure,
        # distinct from the typed ambiguity that reads yesterday's artifact.
        with _mock.patch.object(app, "_github_api_request",
                                lambda *a, **k: {"created_at": "2026-12-09T01:00:00Z"}):
            try:
                app.resolve_cloud_target_date(ambiguity_now)
            except app.CloudTargetDateAmbiguousError:
                raise AssertionError("stale cloud creation mis-typed as the 10:23–20:00 ambiguity")
            except RuntimeError:
                print("PASS stale cloud creation stays ordinary error, no yesterday-artifact precheck")
            else:
                raise AssertionError("stale cloud creation accepted")
    finally:
        for key, value in old_cloud_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    # 2026-12-15 真实故障回放：20:00 云端任务次日 17:08 才启动，昨天已有凭证，
    # 但当天还没有凭证。旧逻辑查到昨天完成后直接静默退出，导致当天无人补跑。
    replay_now = _datetime(2026, 12, 15, 17, 8, 25, tzinfo=_timezone(_timedelta(hours=8)))
    replay_created = "2026-12-15T09:08:02Z"  # 北京 17:08:02，落在 10:23–20:00 歧义窗口
    replay_yesterday = "2026-12-14"
    # 上面的 finally 已恢复环境变量；这里重新声明云端定时任务身份。
    replay_env = ("GITHUB_EVENT_NAME", "GITHUB_EVENT_SCHEDULE", "GITHUB_TOKEN", "GITHUB_REPOSITORY",
                  "GITHUB_RUN_ID")
    old_replay_env = {key: os.environ.get(key) for key in replay_env}
    try:
        os.environ["GITHUB_EVENT_NAME"] = "schedule"
        os.environ["GITHUB_EVENT_SCHEDULE"] = app.CLOUD_SCHEDULE_CRON
        os.environ["GITHUB_TOKEN"] = "test-token"
        os.environ["GITHUB_REPOSITORY"] = "owner/repo"
        os.environ["GITHUB_RUN_ID"] = "123456"
        with _mock.patch.object(app, "_github_api_request",
                                lambda *a, **k: {"created_at": replay_created}):
            try:
                app.resolve_cloud_target_date(replay_now)
            except app.CloudTargetDateAmbiguousError:
                print("PASS 2026-12-15T09:08:02Z delayed cloud run is typed as ambiguous")
            else:
                raise AssertionError("2026-12-15 delayed cloud run was not ambiguous")
    finally:
        for key, value in old_replay_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    # 昨天有凭证：不再静默退出，而是转为检查今天，交给后续恢复流程补跑。
    replay_calls = []
    with _mock.patch.object(app, "_completion_artifact_exists",
                            lambda tok, date, now: replay_calls.append((date, now)) or True):
        resolved = app.resolve_ambiguous_cloud_target("test-token", replay_now)
    check(resolved is not None and resolved[0] == "2026-12-15",
          "yesterday complete + today incomplete -> delayed cloud run targets today, not silent exit")
    check(resolved[1] == "ambiguous-cloud-yesterday-complete-target-today",
          "delayed cloud run records that it switched to today after yesterday was confirmed")
    check(replay_calls == [(replay_yesterday, replay_now)],
          "delayed cloud run still verifies yesterday exactly once, never writes or queries today here")

    # 昨天没有凭证：日期仍不唯一，必须告警而不是猜测补跑今天或昨天。
    with _mock.patch.object(app, "_completion_artifact_exists", lambda *a, **k: False):
        check(app.resolve_ambiguous_cloud_target("test-token", replay_now) is None,
              "yesterday incomplete -> delayed cloud run keeps alerting instead of guessing")

    # 昨天凭证查询失败：按未完成处理，仍然告警。
    with _mock.patch.object(app, "_completion_artifact_exists", _raise_artifact_lookup):
        check(app.resolve_ambiguous_cloud_target("test-token", replay_now) is None,
              "yesterday artifact lookup error -> delayed cloud run keeps alerting")

    # 同日 partial 的 10:23 起走完整恢复；10:22:59 保持原时间比例，不引入 12:00 宽限期。
    partial_boundary_env = ("GITHUB_EVENT_NAME", "GITHUB_EVENT_SCHEDULE", "GITHUB_TOKEN", "GITHUB_REPOSITORY",
                            "GITHUB_RUN_ID")
    old_partial_boundary_env = {key: os.environ.get(key) for key in partial_boundary_env}
    old_artifact_check = app._completion_artifact_exists
    try:
        os.environ["GITHUB_EVENT_NAME"] = "schedule"
        os.environ["GITHUB_EVENT_SCHEDULE"] = app.PARTIAL_SCHEDULE_CRON
        os.environ["GITHUB_TOKEN"] = "test-token"
        os.environ["GITHUB_REPOSITORY"] = "owner/repo"
        os.environ["GITHUB_RUN_ID"] = "123456"
        app._completion_artifact_exists = lambda token, date, now: False
        before_boundary = _datetime(2026, 12, 2, 10, 22, 59, tzinfo=_timezone(_timedelta(hours=8)))
        at_boundary = _datetime(2026, 12, 2, 10, 23, tzinfo=_timezone(_timedelta(hours=8)))
        check(app.should_skip_partial_run("test-token", "2026-12-02", before_boundary)[0] is False,
              "10:22:59 partial still follows the original partial path")
        check(app.should_skip_partial_run("test-token", "2026-12-02", at_boundary)
              == (True, "reached-final-slot-start-10:23-bj"),
              "10:23 partial leaves the window for full recovery with no 12:00 grace")

        app._completion_artifact_exists = lambda token, date, now: False
        run_api_calls = []

        def _fake_partial_run_api(url, token, payload=None, timeout=None):
            run_api_calls.append(url)
            return {"created_at": "2026-12-02T01:00:00Z"}  # BJ 09:00, after first partial slot

        late_now = _datetime(2026, 12, 2, 14, 0, tzinfo=_timezone(_timedelta(hours=8)))
        with _mock.patch.object(app, "_github_api_request", _fake_partial_run_api):
            promoted, reason = app.should_promote_late_partial("test-token", "2026-12-02", late_now)
        check(promoted is True and reason == "late-partial-promoted-to-full-recovery",
              "partial after 10:23 promotes to full recovery without former 12:00 grace")
        check(any("/actions/runs/123456" in url for url in run_api_calls),
              "same-day partial promotion also uses exact current run metadata")
    finally:
        app._completion_artifact_exists = old_artifact_check
        for key, value in old_partial_boundary_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    # 跨夜恢复只发区分措辞的成功提醒；成功 marker 在后续 YAML 步骤才上传，不能立刻当作重复执行依据。
    with _mock.patch.object(app, "_dispatch_notify") as notify:
        app.notify_overnight_cloud_recovery("2026-12-04", (2, 1, None), "mapped-to-yesterday")
        check(notify.call_count == 0, "incomplete overnight recovery has no success notice")
        app.notify_overnight_cloud_recovery("2026-12-04", (2, 2, "marker.txt"), "mapped-to-yesterday")
        check(notify.call_count == 1
              and "前一日 20:00" in notify.call_args.args[0]
              and "2026-12-04" in notify.call_args.args[0]
              and "而非当天" in notify.call_args.args[1],
              "overnight success notice distinguishes previous-day recovery from today")

    print("ALL SELF-TESTS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
