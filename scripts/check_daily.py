#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用云端完成标记检查北京时间当天是否已完整刷步，缺失时在复查后决定提醒或补跑。

成功标准只有一个：GitHub 仓库中存在未过期的 artifact
``mimotion-complete-YYYY-MM-DD``。它只在云端一次完整执行（全部账号成功、
完整步数范围，包含手动补跑）后上传。workflow run 的状态、事件类型、通知
标题都不能代替这个标记。
"""

import argparse
import datetime
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple

BEIJING_TZ = datetime.timezone(datetime.timedelta(hours=8))
DEFAULT_REPO = "ychen-2000/mimotion"
RUN_WORKFLOW = "run.yml"
NOTIFY_WORKFLOW = "notify.yml"
LOG_PREFIX = "[check_daily]"
LOCAL_MODE_ENV = "MIMOTION_LOCAL_CHECK"

ARTIFACT_PREFIX = "mimotion-complete-"
PENDING_STATUSES = frozenset(["queued", "in_progress", "waiting", "pending", "requested"])
ACTIVE_STATUSES = PENDING_STATUSES | frozenset(["waiting_for_approval"])

# 未指定 --date 的定时调用若跨过北京时间午夜，继续使用启动当天会有风险：
# 云端标记、补跑日期和去重键都可能指向已经过去的日期。此时只提示，不改日期、不派发。
PENDING_STATUS_FALLBACK = "unknown"

# 本地 21:30 模式：云端 20:00 完整槽位早已过去，因此首次检查不需要再等 15 分钟。
# 提交补跑后只在一个有界窗口内低频复查，不把“已接受请求”误报为“已完成”。
LOCAL_CONFIRM_WINDOW_SECONDS = 20 * 60
LOCAL_RECHECK_INTERVAL_SECONDS = 45
GH_AUTH_TIMEOUT_SECONDS = 30
GH_API_TIMEOUT_SECONDS = 60
GH_COMMAND_TIMEOUT_SECONDS = 60
GH_AUTH_MAX_ATTEMPTS = 3
GH_AUTH_RETRY_DELAY_SECONDS = 5


def log(message: str) -> None:
    print("{} {}".format(LOG_PREFIX, message))


def fail(message: str, code: int = 1) -> int:
    print("{} 错误：{}".format(LOG_PREFIX, message), file=sys.stderr)
    return code


def warn(message: str) -> None:
    print("{} 警告：{}".format(LOG_PREFIX, message), file=sys.stderr)


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="检查北京时间当天是否已有云端完成标记，没有则触发通知，可选延迟复查后自动补跑"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只打印将要执行的操作，不真正触发 workflow，也不写入本地去重状态",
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
        help="忽略本地去重状态，强制执行后续动作",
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
        help="首次检查无完成标记后等待多少秒复查（默认 900）",
    )
    parser.add_argument(
        "--allow-other-date",
        action="store_true",
        help="允许对非北京时间当天的日期执行补跑（默认仅允许 --auto-recover 补跑当天）",
    )
    parser.add_argument(
        "--state-file",
        metavar="PATH",
        help="本地补跑去重状态文件（默认 ~/.mimotion/check_daily_dispatch.json）",
    )
    parser.add_argument(
        "--local",
        action="store_true",
        help=(
            "本机 21:30 检查模式：桌面通知网络/失败，缺失且无在途任务时只提交一次补跑，"
            "随后在有界窗口内复查完成标记"
        ),
    )
    parser.add_argument(
        "--confirm-timeout",
        type=int,
        default=LOCAL_CONFIRM_WINDOW_SECONDS,
        metavar="SECONDS",
        help="本地模式提交补跑后的最长确认窗口（默认 1200 秒）",
    )
    parser.add_argument(
        "--local-recheck-interval",
        type=int,
        default=LOCAL_RECHECK_INTERVAL_SECONDS,
        metavar="SECONDS",
        help="本地模式提交补跑后的复查间隔（默认 45 秒）",
    )
    args = parser.parse_args(argv)
    env_local = str(os.environ.get(LOCAL_MODE_ENV) or "").strip().lower()
    if env_local in {"1", "true", "yes", "on"}:
        args.local = True
    return args


def now_beijing() -> datetime.datetime:
    return datetime.datetime.now(BEIJING_TZ)


def resolve_date(value: Optional[str]) -> datetime.date:
    if not value:
        return now_beijing().date()
    try:
        return datetime.datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        raise ValueError("日期格式错误，应为 YYYY-MM-DD：{}".format(value))


def expected_artifact_name(check_day: datetime.date) -> str:
    return "{}{}".format(ARTIFACT_PREFIX, check_day.isoformat())


def is_gh_network_failure(text: str) -> bool:
    """gh 输出（stderr+stdout）是否属于网络/超时类失败，不区分大小写。"""
    lowered = (text or "").lower()
    markers = (
        "timeout",
        "timed out",
        "tls handshake",
        "connection reset",
        "connection refused",
        "no such host",
        "dial tcp",
        "i/o timeout",
        "eof",
        "network is unreachable",
        "超时",
    )
    return any(marker in lowered for marker in markers)


def check_gh() -> int:
    if shutil.which("gh") is None:
        return fail("未找到 gh CLI，请先安装 GitHub CLI（https://cli.github.com/）。", 2)

    attempts = 0
    network_failure = False
    detail = ""
    while attempts < GH_AUTH_MAX_ATTEMPTS:
        attempts += 1
        try:
            proc = subprocess.run(
                ["gh", "auth", "status"],
                capture_output=True,
                text=True,
                timeout=GH_AUTH_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            network_failure = True
            detail = "gh auth status 超时（{} 秒）".format(GH_AUTH_TIMEOUT_SECONDS)
        else:
            if proc.returncode == 0:
                return 0
            detail = (proc.stderr or proc.stdout or "").strip()
            # stderr 与 stdout 合并判断，避免网络标记分散在两处时漏判。
            combined = "{} {}".format(proc.stderr or "", proc.stdout or "")
            network_failure = is_gh_network_failure(combined)

        if not network_failure or attempts >= GH_AUTH_MAX_ATTEMPTS:
            break
        warn(
            "gh 预检遇到网络/超时问题（第 {}/{} 次），{} 秒后重试。".format(
                attempts, GH_AUTH_MAX_ATTEMPTS, GH_AUTH_RETRY_DELAY_SECONDS
            )
        )
        time.sleep(GH_AUTH_RETRY_DELAY_SECONDS)

    if network_failure:
        return fail(
            "gh 预检遇到网络/超时问题（已尝试 {} 次）：{}".format(attempts, detail),
            2,
        )
    return fail("gh 未登录或认证无效：{}".format(detail or "请先运行 gh auth login"), 2)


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


def gh_api(endpoint: str, jq: str, timeout: int = GH_API_TIMEOUT_SECONDS) -> List[Dict[str, Any]]:
    # repo 和 workflow 由调用方构造并校验；这里只传固定参数，不使用 shell。
    try:
        proc = subprocess.run(
            ["gh", "api", endpoint, "--jq", jq],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError("gh api 查询超时（{} 秒）".format(timeout))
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


def is_valid_pending_run(run: Dict[str, Any], day_start: datetime.datetime,
                         day_end: datetime.datetime) -> bool:
    """只把北京时间检查日内的未完成 run 当成“可能还在跑”。"""
    status = str(run.get("status") or PENDING_STATUS_FALLBACK).strip().lower()
    if status not in ACTIVE_STATUSES:
        return False
    created = parse_created_at(run.get("created_at"))
    if created is None:
        return False
    return day_start <= created < day_end


def get_pending_runs(repo: str, workflow: str, day_start: datetime.datetime,
                     day_end: datetime.datetime) -> List[Dict[str, Any]]:
    # 保留日期上界，避免无限回溯 GitHub 默认排序；created 范围是闭开区间。
    endpoint = (
        "repos/{}/actions/workflows/{}/runs"
        "?per_page=100&status=in_progress&created=>={}&created=<{}"
    ).format(
        repo,
        workflow,
        day_start.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        day_end.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    jq = ".workflow_runs[] | {id, status, conclusion, created_at, display_title}"
    log("正在查询 {} 当前未完成的运行记录...".format(workflow))
    runs = gh_api(endpoint, jq)
    return [run for run in runs if is_valid_pending_run(run, day_start, day_end)]


def get_active_artifact(repo: str, name: str) -> Optional[Dict[str, Any]]:
    """按精确名称查询未过期 artifact；名称是唯一成功判据。"""
    endpoint = "repos/{}/actions/artifacts?per_page=100&name={}".format(repo, name)
    jq = ".artifacts[] | {id, name, expired, expires_at, created_at}"
    log("正在查询完成标记 artifact：{}".format(name))
    artifacts = gh_api(endpoint, jq)
    for item in artifacts:
        if item.get("name") != name:
            continue
        if str(item.get("expired", "false")).lower() == "true":
            continue
        return item
    return None


def artifact_status(repo: str, check_day: datetime.date) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """返回 (是否已有有效完成标记, artifact 详情)。API 异常向上抛出，调用方 fail-safe。"""
    has_marker = get_active_artifact(repo, expected_artifact_name(check_day)) is not None
    return has_marker, None


def build_content(check_day: datetime.date, repo: str) -> str:
    actions_url = "https://github.com/{}/actions/workflows/{}".format(repo, RUN_WORKFLOW)
    name = expected_artifact_name(check_day)
    return (
        "日期：{}（北京时间）\n"
        "说明：今天没有云端完成标记（artifact：{}）。标记只在一次完整执行"
        "（全部账号成功、完整步数范围，包含手动补跑）后上传。请检查定时任务和执行日志。\n"
        "Actions 链接：{}"
    ).format(check_day.isoformat(), name, actions_url)


def build_recovered_title(check_day: datetime.date) -> str:
    return "mimotion 已提交补跑（{}）".format(check_day.isoformat())


def build_recovered_content(check_day: datetime.date, repo: str) -> str:
    actions_url = "https://github.com/{}/actions/workflows/{}".format(repo, RUN_WORKFLOW)
    name = expected_artifact_name(check_day)
    return (
        "日期：{}（北京时间）\n"
        "说明：检测到当天无完成标记，已提交补跑请求；是否成功请以云端完成标记 {} 为准。\n"
        "run.yml 链接：{}"
    ).format(check_day.isoformat(), name, actions_url)


def build_pending_title(check_day: datetime.date) -> str:
    return "mimotion 刷步仍在进行（{}）".format(check_day.isoformat())


def build_pending_content(check_day: datetime.date, repo: str, run_ids: List[Any]) -> str:
    actions_url = "https://github.com/{}/actions/workflows/{}".format(repo, RUN_WORKFLOW)
    ids = ", ".join(str(run_id) for run_id in run_ids[:3])
    suffix = " 等" if len(run_ids) > 3 else ""
    name = expected_artifact_name(check_day)
    return (
        "日期：{}（北京时间）\n"
        "说明：已有刷步任务排队或运行中（run id：{}{}），但尚未确认达标。"
        "本次不重复派发；完成后以云端完成标记 {} 作为成功判据。\n"
        "Actions 链接：{}"
    ).format(check_day.isoformat(), ids or "未知", suffix, name, actions_url)


def has_auto_recover_notification(
    notify_runs: List[Dict[str, Any]], check_day: datetime.date
) -> bool:
    """兼容历史通知；仅用于去重，不用于判定成功。"""
    for run in notify_runs:
        title = str(run.get("display_title") or "")
        if "已自动补跑" not in title and "已提交补跑" not in title:
            continue
        created = parse_created_at(run.get("created_at"))
        if created is not None and created.date() == check_day:
            return True
    return False


def run_command(cmd: List[str], error_message: str,
                quiet: bool = False) -> Tuple[int, str]:
    """执行命令并返回 (退出码, 失败详情)；quiet 时由调用方统一打印错误。"""
    log("将执行：{}".format(shlex.join(cmd)))
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=GH_COMMAND_TIMEOUT_SECONDS
        )
    except subprocess.TimeoutExpired:
        detail = "超时（{} 秒）".format(GH_COMMAND_TIMEOUT_SECONDS)
        if not quiet:
            fail("{} {}".format(error_message, detail))
        return 1, detail
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        detail = detail or "returncode={}".format(proc.returncode)
        if not quiet:
            fail("{}：{}".format(error_message, detail))
        return proc.returncode, detail
    return 0, ""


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
    code, _ = run_command(cmd, "触发 notify.yml 失败")
    return code


def default_state_file() -> str:
    return os.path.join(
        os.path.expanduser("~"), ".mimotion", "check_daily_dispatch.json"
    )


def load_state(path: str) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        warn("读取补跑去重状态失败，按无记录处理：{}".format(exc))
        return {}
    return data if isinstance(data, dict) else {}


def has_dispatched(state: Dict[str, Any], check_day: datetime.date) -> bool:
    record = state.get(check_day.isoformat())
    if not isinstance(record, dict):
        return False
    return bool(record.get("dispatched"))


def mark_dispatched(path: str, state: Dict[str, Any], check_day: datetime.date,
                    dry_run: bool) -> bool:
    """只记录“已提交补跑”；dry-run 不落盘。返回本次是否由 False 变为 True。"""
    if dry_run:
        log("[dry-run] 不写入补跑去重状态：{}".format(path))
        return False
    if has_dispatched(state, check_day):
        return False
    state[check_day.isoformat()] = {
        "dispatched": True,
        "submitted_at": now_beijing().isoformat(),
        "workflow": RUN_WORKFLOW,
        "target_date": check_day.isoformat(),
        "meaning": "submitted, not necessarily successful",
    }
    parent = os.path.dirname(os.path.abspath(path))
    try:
        if parent:
            os.makedirs(parent, exist_ok=True)
        fd, temp_path = tempfile.mkstemp(prefix=".check_daily_dispatch.", dir=parent or ".")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(state, handle, ensure_ascii=False, indent=2, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, path)
        except Exception:
            if os.path.exists(temp_path):
                os.unlink(temp_path)
            raise
    except OSError as exc:
        # 状态写不进去就不能保证不重复派发，因此宁可不派发。
        warn("写入补跑去重状态失败，已取消本次派发：{}".format(exc))
        return False
    return True


def describe_gh_error(error: BaseException) -> str:
    """区分 gh 网络/API/认证错误；超时不武断判为凭据失效。"""
    text = str(error).strip()
    lowered = text.lower()
    if any(token in lowered for token in ("timed out", "timeout", "超时")):
        return "GitHub 查询超时（可能是网络或 API 响应慢）：{}".format(text)
    if any(token in lowered for token in ("network", "dns", "connection", "tls", "ssl")):
        return "GitHub 网络连接异常：{}".format(text)
    if any(token in lowered for token in (
        "unauthorized", "authentication", "bad credentials", "not logged in", "auth"
    )):
        return "GitHub 认证失败：{}".format(text)
    return "GitHub API 返回错误：{}".format(text)


def desktop_notify(title: str, message: str, dry_run: bool) -> bool:
    """用 osascript argv 传参，避免把通知内容拼进 AppleScript 源码。"""
    if dry_run:
        log("[dry-run] 不发送桌面通知：{} / {}".format(title, message.replace("\n", " / ")))
        return True
    if sys.platform != "darwin":
        warn("非 macOS 环境，跳过桌面通知：{} / {}".format(title, message))
        return False
    if shutil.which("osascript") is None:
        warn("未找到 osascript，无法发送桌面通知：{} / {}".format(title, message))
        return False
    script = 'on run argv\n' \
             '    display notification (item 2 of argv) with title (item 1 of argv)\n' \
             'end run'
    cmd = ["/usr/bin/osascript", "-e", script, "--", title, message]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as exc:
        warn("发送桌面通知失败：{}".format(exc))
        return False
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        warn("发送桌面通知失败：{}".format(detail or "returncode={}".format(proc.returncode)))
        return False
    return True


def notify_network_error(repo: str, check_day: datetime.date,
                         error: BaseException, dry_run: bool) -> None:
    detail = describe_gh_error(error)
    desktop_notify(
        "mimotion 本地检查遇到网络/GitHub 问题",
        "{}；日期 {}，仓库 {}。未派发、未判定成功。".format(
            detail, check_day.isoformat(), repo
        ),
        dry_run,
    )


def wait_seconds(seconds: int, dry_run: bool, reason: str) -> None:
    if seconds <= 0:
        return
    if dry_run:
        log("[dry-run] 不等待（{}）：{} 秒。".format(reason, seconds))
    else:
        log("等待 {} 秒后{}。".format(seconds, reason))
        time.sleep(seconds)


def dispatch_pending_notification(repo: str, check_day: datetime.date,
                                  pending_runs: List[Dict[str, Any]],
                                  dry_run: bool) -> int:
    """补跑已在途：不重复派发，发出可执行的提醒（或 dry-run 打印）。"""
    ids = [run.get("id") for run in pending_runs if run.get("id") is not None]
    warn(
        "{} 的补跑仍在进行中（run id：{}），未发现完成标记；本次不重复派发。"
        "请在标记 {} 出现后再判定成功。".format(
            check_day.isoformat(),
            ", ".join(str(run_id) for run_id in ids[:3]) or "未知",
            expected_artifact_name(check_day),
        )
    )
    return trigger_notify(
        repo,
        build_pending_title(check_day),
        build_pending_content(check_day, repo, ids),
        dry_run,
        "将推送补跑仍在进行提醒",
    )


def auto_recover(
    repo: str,
    check_day: datetime.date,
    day_start: datetime.datetime,
    day_end: datetime.datetime,
    recheck_delay: int,
    state_path: str,
    dry_run: bool,
    forced: bool,
    allow_other_date: bool = False,
) -> int:
    """先查标记 → 等待一次 → 再查标记和进行中 run → 紧邻派发前再查状态。"""

    def marker_ok(phase: str) -> bool:
        has_marker, _ = artifact_status(repo, check_day)
        if not has_marker:
            return False
        if forced:
            log("{}发现完成标记，但 --force 已指定，继续流程。".format(phase))
            return False
        log("{}发现有效完成标记，无需补跑。".format(phase))
        return True

    def pending_runs(phase: str) -> List[Dict[str, Any]]:
        pending = get_pending_runs(repo, RUN_WORKFLOW, day_start, day_end)
        if pending and forced:
            warn("{}存在进行中的 run，但 --force 已指定，继续进入补跑流程。".format(phase))
            return []
        return pending

    log("首次检查 {} 的云端完成标记...".format(check_day.isoformat()))
    try:
        if marker_ok("首次检查"):
            return 0
        wait_seconds(recheck_delay, dry_run, "复查完成标记和刷步状态")
        if marker_ok("复查"):
            return 0
        pending = pending_runs("复查")
    except RuntimeError as exc:
        return fail(str(exc))
    if not allow_other_date and now_beijing().date() != check_day:
        return fail("复查期间已跨过北京时间午夜，本次取消补跑。", 2)
    if pending:
        return dispatch_pending_notification(repo, check_day, pending, dry_run)

    # 紧邻派发前重新读取本地状态；另一个进程可能刚写入，避免日期键重复派发。
    state = load_state(state_path)
    if has_dispatched(state, check_day) and not forced:
        log("本地状态显示 {} 已提交过补跑，本次不重复派发。".format(check_day.isoformat()))
        return 0

    # 先写状态再派发：写失败则不派发；dry-run 完全不写状态。
    if not forced and not mark_dispatched(state_path, state, check_day, dry_run):
        if dry_run:
            log("[dry-run] 跳过记录，继续打印将要执行的补跑命令。")
        else:
            return fail("无法写入补跑去重状态，已取消派发。")

    run_cmd = [
        "gh", "workflow", "run", RUN_WORKFLOW,
        "-R", repo,
        "-f", "target_date={}".format(check_day.isoformat()),
    ]
    if dry_run:
        log("[dry-run] 将提交当天补跑请求：{}".format(shlex.join(run_cmd)))
    else:
        log("正在提交 run.yml 补跑当天刷步...")
        code, _ = run_command(run_cmd, "提交 run.yml 补跑失败")
        if code:
            return code
        # API 接受请求只代表“已提交补跑”，成功与否只看完成标记。
        log("run.yml 补跑已提交；是否成功请以完成标记为准，不视为成功。")

    return trigger_notify(
        repo,
        build_recovered_title(check_day),
        build_recovered_content(check_day, repo),
        dry_run,
        "将推送已提交补跑通知",
    )


def local_check_args(args: argparse.Namespace) -> argparse.Namespace:
    """本地模式不等待 15 分钟；仍保留两次 artifact 查询，避免只看一次就误判。"""
    args.auto_recover = True
    args.recheck_delay = 0
    return args


def run_local_check(args: argparse.Namespace, repo: str, check_day: datetime.date,
                    day_start: datetime.datetime, day_end: datetime.datetime) -> int:
    """21:30 本机检查：查标记 → 无标记只在无在途任务时提交一次 → 有界复查。"""
    dry_run = args.dry_run
    confirm_timeout = max(0, args.confirm_timeout - args.recheck_delay)
    interval = args.local_recheck_interval
    max_attempts = 1 + (confirm_timeout // max(1, interval)) + 1

    def marker_ok(phase: str) -> bool:
        has_marker, _ = artifact_status(repo, check_day)
        if has_marker:
            log("{}{} 的完成标记有效，判定当天已完成。".format(phase, check_day.isoformat()))
            return True
        return False

    def pending() -> List[Dict[str, Any]]:
        found = get_pending_runs(repo, RUN_WORKFLOW, day_start, day_end)
        return [run for run in found if not args.force]

    try:
        log("本地模式首次检查 {} 的完成标记...".format(check_day.isoformat()))
        if marker_ok(""):
            return 0
        # 即使 recheck-delay=0，也保留第二次 artifact 查询确认，不给单次查询误判机会。
        wait_seconds(args.recheck_delay, dry_run, "复查完成标记")
        if marker_ok("复查："):
            return 0
        in_flight = pending()
    except RuntimeError as exc:
        notify_network_error(repo, check_day, exc, dry_run)
        return fail(describe_gh_error(exc))

    if in_flight:
        ids = [str(run.get("id")) for run in in_flight if run.get("id") is not None]
        detail = "run id：{}".format(", ".join(ids[:3]) or "未知")
        warn("{} 已有在途任务（{}），本次不重复派发。".format(check_day.isoformat(), detail))
        desktop_notify(
            "mimotion 已有任务在途",
            "{}；已等待首轮复查仍未确认完成标记，本次不重复派发。请留意后续桌面通知。".format(
                detail
            ),
            dry_run,
        )
        return wait_for_marker(
            repo, check_day, confirm_timeout, interval, max_attempts, dry_run,
            "在途任务", None,
        )

    state_path = args.state_file or default_state_file()
    state = load_state(state_path)
    if has_dispatched(state, check_day) and not args.force:
        log("本地状态显示 {} 已提交过补跑，本次不重复派发。".format(check_day.isoformat()))
        return wait_for_marker(
            repo, check_day, confirm_timeout, interval, max_attempts, dry_run,
            "先前已提交的补跑", None,
        )

    if not args.force and not mark_dispatched(state_path, state, check_day, dry_run):
        if dry_run:
            log("[dry-run] 跳过状态写入，继续打印将执行的补跑命令。")
        else:
            message = "无法写入补跑去重状态，已取消派发，避免重复提交。"
            warn(message)
            desktop_notify(
                "mimotion 本地检查失败",
                "{} 日期 {}。".format(message, check_day.isoformat()),
                dry_run,
            )
            return fail(message)

    run_cmd = [
        "gh", "workflow", "run", RUN_WORKFLOW,
        "-R", repo,
        "-f", "target_date={}".format(check_day.isoformat()),
        "-f", "recovery=true",
    ]
    if dry_run:
        log("[dry-run] 将提交当天补跑请求：{}".format(shlex.join(run_cmd)))
    else:
        log("正在提交带 recovery=true 的 run.yml 补跑当天刷步...")
        code, detail = run_command(run_cmd, "提交 run.yml 补跑失败", quiet=True)
        if code:
            message = "提交补跑失败（退出码 {}：{}），未确认完成标记。".format(code, detail)
            warn("提交 run.yml 补跑失败：{}".format(detail))
            desktop_notify(
                "mimotion 本地检查失败",
                "{} 日期 {}，仓库 {}。".format(message, check_day.isoformat(), repo),
                dry_run,
            )
            return code
        log("补跑请求已被 GitHub 接受；这不等于成功，继续在有界窗口内复查完成标记。")

    return wait_for_marker(
        repo, check_day, confirm_timeout, interval, max_attempts, dry_run,
        "新提交的补跑", run_cmd,
    )


def wait_for_marker(repo: str, check_day: datetime.date, confirm_timeout: int,
                    interval: int, max_attempts: int, dry_run: bool, context: str,
                    run_cmd: Optional[List[str]]) -> int:
    """有界复查；只在完成标记出现时宣告成功，否则明确提示未确认。"""
    artifact_name = expected_artifact_name(check_day)
    if confirm_timeout <= 0:
        subject = "mimotion 补跑未在时限内确认"
        detail = (
            "日期 {}，仓库 {}；{} 的确认窗口为 0 秒，未在提交后立即发现完成标记 {}。"
            "补跑请求（含 recovery=true）可能已被接受，但不能据此判定成功；"
            "请检查 Actions 与网络。"
        ).format(check_day.isoformat(), repo, context, artifact_name)
        if run_cmd:
            detail += " 派发命令：{}".format(shlex.join(run_cmd))
        warn(detail)
        desktop_notify(subject, detail, dry_run)
        return 1

    for attempt in range(1, max_attempts + 1):
        if attempt > 1:
            wait_seconds(interval, dry_run, "复查完成标记")
        try:
            has_marker, _ = artifact_status(repo, check_day)
        except RuntimeError as exc:
            notify_network_error(repo, check_day, exc, dry_run)
            return fail(describe_gh_error(exc))
        if has_marker:
            log("{} 的完成标记已确认，判定当天已完成。".format(check_day.isoformat()))
            return 0

    subject = "mimotion 补跑未在时限内确认"
    detail = (
        "日期 {}，仓库 {}；{} 已检查 {} 次仍未发现完成标记 {}。"
        "补跑请求（含 recovery=true）可能已被接受，但不能据此判定成功；"
        "请检查 Actions 与网络。"
    ).format(
        check_day.isoformat(), repo, context, max_attempts, artifact_name
    )
    if run_cmd:
        detail += " 派发命令：{}".format(shlex.join(run_cmd))
    warn(detail)
    desktop_notify(subject, detail, dry_run)
    return 1


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    repo = os.environ.get("GITHUB_REPOSITORY") or DEFAULT_REPO

    if args.recheck_delay < 0:
        return fail("--recheck-delay 不能为负数。")
    if args.local:
        args = local_check_args(args)
        if args.local_recheck_interval > args.confirm_timeout and args.confirm_timeout > 0:
            args.local_recheck_interval = args.confirm_timeout
    if args.confirm_timeout < 0:
        return fail("--confirm-timeout 不能为负数。")
    if args.local_recheck_interval <= 0:
        return fail("--local-recheck-interval 必须大于 0。")

    initial_day = now_beijing().date()
    forced_date = bool(args.check_date)
    if args.local and not forced_date:
        # 定时任务的本地时区可能不是北京时间；显式换算到北京时间当天，避免查错日期。
        args.check_date = initial_day.isoformat()
        forced_date = True
    try:
        check_day = resolve_date(args.check_date)
    except ValueError as exc:
        return fail(str(exc))

    code = check_gh()
    if code:
        if args.local:
            desktop_notify(
                "mimotion 本地检查失败",
                "gh 预检失败（退出码 {}；可能是未安装、未登录或网络问题），日期 {}。"
                "未派发，详情见日志。".format(code, check_day.isoformat()),
                args.dry_run,
            )
        return code

    # 未指定 --date 的调用若跨日，立刻停止：不能混用两个日期的标记、补跑参数和去重键。
    current_day = now_beijing().date()
    if not forced_date and current_day != initial_day:
        return fail(
            "北京时间日期已从 {} 跨到 {}，本次默认日期调用不执行任何查询或派发；"
            "请重新运行，必要时显式传入 --date。".format(
                initial_day.isoformat(), current_day.isoformat()
            ),
            2,
        )
    if forced_date and current_day != initial_day:
        log(
            "注意：北京时间日期已从 {} 跨到 {}；按显式 --date {} 继续。".format(
                initial_day.isoformat(), current_day.isoformat(), check_day.isoformat()
            )
        )

    # 本地自动补跑默认只允许当天；CLI 显式补历史日期必须带 --allow-other-date。
    if args.auto_recover and check_day != current_day and not args.allow_other_date:
        return fail(
            "--auto-recover 默认只允许补跑北京时间当天 {}；检查日期为 {}。"
            "如确需补跑历史日期，请显式添加 --allow-other-date。".format(
                current_day.isoformat(), check_day.isoformat()
            ),
            2,
        )

    day_start = datetime.datetime.combine(check_day, datetime.time.min, tzinfo=BEIJING_TZ)
    day_end = day_start + datetime.timedelta(days=1)
    log("检查日期：{}（北京时间）".format(check_day.isoformat()))
    log("仓库：{}".format(repo))

    if args.local:
        return run_local_check(args, repo, check_day, day_start, day_end)

    if args.auto_recover:
        state_path = args.state_file or default_state_file()
        return auto_recover(
            repo,
            check_day,
            day_start,
            day_end,
            args.recheck_delay,
            state_path,
            args.dry_run,
            args.force,
            args.allow_other_date,
        )

    # 提醒模式：同样只看完成标记；dry-run 只影响是否真正触发通知。
    try:
        has_marker, _ = artifact_status(repo, check_day)
    except RuntimeError as exc:
        return fail(str(exc))
    if has_marker and not args.force:
        log("已发现有效完成标记，不通知。")
        return 0
    if args.force:
        log("已指定 --force，忽略已有完成标记，强制触发通知。")
    else:
        log("没有找到有效完成标记，准备触发通知。")

    return trigger_notify(
        repo,
        "mimotion 今日未刷步",
        build_content(check_day, repo),
        args.dry_run,
        "将执行",
    )


if __name__ == "__main__":
    sys.exit(main())
