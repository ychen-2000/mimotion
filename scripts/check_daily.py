#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""检查北京时间当天是否已有成功的定时刷步 run，没有则触发通知，可选延迟复查后自动补跑。"""

import argparse
import datetime
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional

BEIJING_TZ = datetime.timezone(datetime.timedelta(hours=8))
DEFAULT_REPO = "ychen-2000/mimotion"
RUN_WORKFLOW = "run.yml"
NOTIFY_WORKFLOW = "notify.yml"
LOG_PREFIX = "[check_daily]"


def log(message: str) -> None:
    print("{} {}".format(LOG_PREFIX, message))


def fail(message: str, code: int = 1) -> int:
    print("{} 错误：{}".format(LOG_PREFIX, message), file=sys.stderr)
    return code


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="检查北京时间当天是否有成功的定时刷步 run，没有则触发通知"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只打印将要执行的操作，不真正触发 workflow",
    )
    parser.add_argument(
        "--date",
        dest="check_date",
        metavar="YYYY-MM-DD",
        help="指定检查日期（北京时间），默认今天",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="即使今天已有成功 run 也强制执行后续动作",
    )
    parser.add_argument(
        "--auto-recover",
        action="store_true",
        help="开启延迟复查后自动补跑模式（默认只提醒不补跑）",
    )
    parser.add_argument(
        "--recheck-delay",
        type=int,
        default=900,
        metavar="SECONDS",
        help="首次检查无成功 run 后等待多少秒复查（默认 900）",
    )
    return parser.parse_args(argv)


def resolve_date(value: Optional[str]) -> datetime.date:
    if not value:
        return datetime.datetime.now(BEIJING_TZ).date()
    try:
        return datetime.datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        raise ValueError("日期格式错误，应为 YYYY-MM-DD：{}".format(value))


def check_gh() -> int:
    if shutil.which("gh") is None:
        return fail("未找到 gh CLI，请先安装 GitHub CLI（https://cli.github.com/）。", 2)
    try:
        proc = subprocess.run(
            ["gh", "auth", "status"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        return fail("gh auth status 超时，请检查 GitHub CLI 状态。", 2)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        return fail(
            "gh 未登录或认证无效：{}".format(detail or "请先运行 gh auth login"),
            2,
        )
    return 0


def parse_json_stream(text: str) -> List[Dict[str, Any]]:
    """gh api --jq 会输出多个连续的 JSON 对象，逐个解析。"""
    decoder = json.JSONDecoder()
    items: List[Dict[str, Any]] = []
    index = 0
    length = len(text)
    while index < length:
        while index < length and text[index].isspace():
            index += 1
        if index >= length:
            break
        obj, end = decoder.raw_decode(text, index)
        if isinstance(obj, dict):
            items.append(obj)
        index = end
    return items


def get_runs(repo: str, workflow: str) -> List[Dict[str, Any]]:
    endpoint = "repos/{}/actions/workflows/{}/runs?per_page=100".format(repo, workflow)
    jq = ".workflow_runs[] | {id, event, conclusion, created_at, run_started_at, display_title}"
    log("正在查询 {} 最近 100 条运行记录...".format(workflow))
    try:
        proc = subprocess.run(
            ["gh", "api", endpoint, "--jq", jq],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError("gh api 查询超时（60 秒）")
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(
            "gh api 查询失败：{}".format(detail or "returncode={}".format(proc.returncode))
        )
    try:
        return parse_json_stream(proc.stdout or "")
    except ValueError as exc:
        raise RuntimeError("无法解析 gh api 返回结果：{}".format(exc))


def parse_created_at(value: Any) -> Optional[datetime.datetime]:
    if not isinstance(value, str) or not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(BEIJING_TZ)


def is_scheduled_success(run: Dict[str, Any], day_start: datetime.datetime) -> bool:
    if run.get("event") != "schedule" or run.get("conclusion") != "success":
        return False
    created = parse_created_at(run.get("created_at"))
    return created is not None and created >= day_start


def build_content(check_day: datetime.date, repo: str) -> str:
    actions_url = "https://github.com/{}/actions/workflows/{}".format(repo, RUN_WORKFLOW)
    return (
        "日期：{}（北京时间）\n"
        "说明：今天没有成功的定时刷步 run（run.yml，event=schedule，conclusion=success）。"
        "GitHub 定时任务可能未触发或执行失败，请检查。\n"
        "Actions 链接：{}"
    ).format(check_day.isoformat(), actions_url)


def build_recovered_title(check_day: datetime.date) -> str:
    return "mimotion 已自动补跑（{}）".format(check_day.isoformat())


def build_recovered_content(check_day: datetime.date, repo: str) -> str:
    actions_url = "https://github.com/{}/actions/workflows/{}".format(repo, RUN_WORKFLOW)
    return (
        "日期：{}（北京时间）\n"
        "说明：检测到当天无成功的定时执行，已自动补跑。\n"
        "run.yml 链接：{}"
    ).format(check_day.isoformat(), actions_url)


def has_auto_recover_notification(
    notify_runs: List[Dict[str, Any]], check_day: datetime.date
) -> bool:
    for run in notify_runs:
        title = str(run.get("display_title") or "")
        if "已自动补跑" not in title:
            continue
        created = parse_created_at(run.get("created_at"))
        if created is not None and created.date() == check_day:
            return True
    return False


def run_command(cmd: List[str], error_message: str) -> int:
    log("将执行：{}".format(shlex.join(cmd)))
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        return fail("{} 超时（60 秒）。".format(error_message))
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        return fail(
            "{}：{}".format(
                error_message,
                detail or "returncode={}".format(proc.returncode),
            )
        )
    return 0


def trigger_notify(
    repo: str, title: str, content: str, dry_run: bool, dry_label: str
) -> int:
    cmd = [
        "gh", "workflow", "run", NOTIFY_WORKFLOW,
        "-R", repo,
        "-f", "title={}".format(title),
        "-f", "content={}".format(content),
    ]
    if dry_run:
        log("[dry-run] {}：{}".format(dry_label, shlex.join(cmd)))
        log("[dry-run] 通知内容：{}".format(content.replace("\n", " / ")))
        return 0
    log("正在触发 notify.yml 推送提醒...")
    return run_command(cmd, "触发 notify.yml 失败")


def auto_recover(
    repo: str,
    check_day: datetime.date,
    day_start: datetime.datetime,
    recheck_delay: int,
    dry_run: bool,
    forced: bool,
) -> int:
    try:
        runs = get_runs(repo, RUN_WORKFLOW)
    except RuntimeError as exc:
        return fail(str(exc))

    matched = [run for run in runs if is_scheduled_success(run, day_start)]
    if matched and not forced:
        ids = ", ".join(str(run.get("id")) for run in matched[:3])
        suffix = " 等" if len(matched) > 3 else ""
        log("今天已有成功定时 run（id={}{}），无需补跑。".format(ids, suffix))
        return 0

    if forced:
        log("已指定 --force，忽略已有成功 run，继续延迟复查流程。")

    if dry_run:
        log("[dry-run] 将等待 {} 秒后复查（实际不会 sleep）。".format(recheck_delay))
    else:
        log("首次检查未发现成功 run，等待 {} 秒后复查。".format(recheck_delay))
        time.sleep(recheck_delay)

    log("正在复查 {} 是否有成功定时 run...".format(check_day.isoformat()))
    try:
        recheck_runs = get_runs(repo, RUN_WORKFLOW)
    except RuntimeError as exc:
        return fail(str(exc))
    recheck_matched = [run for run in recheck_runs if is_scheduled_success(run, day_start)]
    if recheck_matched and not forced:
        ids = ", ".join(str(run.get("id")) for run in recheck_matched[:3])
        suffix = " 等" if len(recheck_matched) > 3 else ""
        log("复查发现成功 run（id={}{}），说明只是延迟执行，无需补跑。".format(ids, suffix))
        return 0
    if recheck_matched and forced:
        log("复查发现成功 run（id={}），但已指定 --force，继续补跑流程。".format(
            recheck_matched[0].get("id")
        ))
    else:
        log("复查仍无成功 run，准备补跑。")

    try:
        notify_runs = get_runs(repo, NOTIFY_WORKFLOW)
    except RuntimeError as exc:
        return fail(str(exc))
    if has_auto_recover_notification(notify_runs, check_day) and not forced:
        log("今天已有“已自动补跑”通知，跳过补跑以避免重复触发。")
        return 0

    run_cmd = [
        "gh", "workflow", "run", RUN_WORKFLOW,
        "-R", repo,
        "-f", "target_date={}".format(check_day.isoformat()),
    ]
    if dry_run:
        log("[dry-run] 将触发当天补跑：{}".format(shlex.join(run_cmd)))
    else:
        log("正在触发 run.yml 补跑当天刷步...")
        code = run_command(run_cmd, "触发 run.yml 补跑失败")
        if code:
            return code
        log("run.yml 补跑已触发。")

    title = build_recovered_title(check_day)
    content = build_recovered_content(check_day, repo)
    return trigger_notify(
        repo,
        title,
        content,
        dry_run,
        "将推送已自动补跑通知",
    )


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    repo = os.environ.get("GITHUB_REPOSITORY") or DEFAULT_REPO

    if args.recheck_delay < 0:
        return fail("--recheck-delay 不能为负数。")

    try:
        check_day = resolve_date(args.check_date)
    except ValueError as exc:
        return fail(str(exc))

    code = check_gh()
    if code:
        return code

    day_start = datetime.datetime.combine(check_day, datetime.time.min, tzinfo=BEIJING_TZ)
    log("检查日期：{}（北京时间）".format(check_day.isoformat()))
    log("仓库：{}".format(repo))

    if args.auto_recover:
        return auto_recover(
            repo,
            check_day,
            day_start,
            args.recheck_delay,
            args.dry_run,
            args.force,
        )

    # 原有行为：真实查询当天是否有成功的定时 run，dry-run 只影响是否真正触发通知。
    try:
        runs = get_runs(repo, RUN_WORKFLOW)
    except RuntimeError as exc:
        return fail(str(exc))

    matched = [run for run in runs if is_scheduled_success(run, day_start)]
    if matched and not args.force:
        ids = ", ".join(str(run.get("id")) for run in matched[:3])
        suffix = " 等" if len(matched) > 3 else ""
        log("今天已有成功的定时刷步 run（id={}{}），不通知。".format(ids, suffix))
        return 0

    if args.force:
        log("已指定 --force，忽略已有成功 run，强制触发通知。")
    else:
        log("今天没有成功的定时刷步 run，准备触发通知。")

    content = build_content(check_day, repo)
    return trigger_notify(
        repo,
        "mimotion 今日未刷步",
        content,
        args.dry_run,
        "将执行",
    )


if __name__ == "__main__":
    sys.exit(main())
