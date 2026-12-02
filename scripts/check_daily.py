#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""检查北京时间当天是否已有成功的定时刷步 run，没有则触发 notify.yml 推送提醒。"""

import argparse
import datetime
import json
import os
import shlex
import shutil
import subprocess
import sys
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
        help="只打印将要执行的操作，不真正触发通知",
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
        help="即使今天已有成功 run 也强制触发通知",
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


def get_runs(repo: str) -> List[Dict[str, Any]]:
    endpoint = "repos/{}/actions/workflows/{}/runs?per_page=100".format(repo, RUN_WORKFLOW)
    jq = ".workflow_runs[] | {id, event, conclusion, created_at, run_started_at}"
    log("正在查询 run.yml 最近 100 条运行记录...")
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


def build_content(check_day: datetime.date, repo: str) -> str:
    actions_url = "https://github.com/{}/actions/workflows/{}".format(repo, RUN_WORKFLOW)
    return (
        "日期：{}（北京时间）\n"
        "说明：今天没有成功的定时刷步 run（run.yml，event=schedule，conclusion=success）。"
        "GitHub 定时任务可能未触发或执行失败，请检查。\n"
        "Actions 链接：{}"
    ).format(check_day.isoformat(), actions_url)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    repo = os.environ.get("GITHUB_REPOSITORY") or DEFAULT_REPO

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

    try:
        runs = get_runs(repo)
    except RuntimeError as exc:
        return fail(str(exc))

    matched = []
    for run in runs:
        if run.get("event") != "schedule" or run.get("conclusion") != "success":
            continue
        created = parse_created_at(run.get("created_at"))
        if created is None or created < day_start:
            continue
        matched.append(run)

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
    cmd = [
        "gh", "workflow", "run", NOTIFY_WORKFLOW,
        "-R", repo,
        "-f", "title=mimotion 今日未刷步",
        "-f", "content={}".format(content),
    ]

    if args.dry_run:
        log("[dry-run] 将执行：{}".format(shlex.join(cmd)))
        log("[dry-run] 通知内容：{}".format(content.replace("\n", " / ")))
        return 0

    log("正在触发 notify.yml 推送提醒...")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        return fail("触发 notify.yml 超时（60 秒）。")
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        return fail(
            "触发 notify.yml 失败：{}".format(detail or "returncode={}".format(proc.returncode))
        )

    log("通知已触发（notify.yml）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
