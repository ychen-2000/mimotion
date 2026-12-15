# -*- coding: utf8 -*-
import math
import traceback
from datetime import datetime, timedelta, timezone, time as _dt_time
import urllib.error
import urllib.parse
import urllib.request
import pytz
import uuid

import json
import random
import re
import time
import os

from util.aes_help import encrypt_data, decrypt_data
import util.zepp_helper as zeppHelper
import util.push_util as push_util

# 获取默认值转int
def get_int_value_default(_config: dict, _key, default):
    _config.setdefault(_key, default)
    return int(_config.get(_key))


# 获取当前时间对应的最大和最小步数
def get_min_max_by_time(hour=None, minute=None):
    if hour is None:
        hour = time_bj.hour
    if minute is None:
        minute = time_bj.minute
    time_rate = min((hour * 60 + minute) / (22 * 60), 1)
    min_step = get_int_value_default(config, 'MIN_STEP', 18000)
    max_step = get_int_value_default(config, 'MAX_STEP', 25000)
    return int(time_rate * min_step), int(time_rate * max_step)


def get_min_max_for_run(full_range_run=False, final_scheduled_run=False):
    """手动执行（含补刷）与当天末次定时执行直接用完整步数范围；其余定时按时间比例。"""
    min_step = get_int_value_default(config, 'MIN_STEP', 18000)
    max_step = get_int_value_default(config, 'MAX_STEP', 25000)
    if full_range_run:
        # 手动补刷保底 9000 步，避免 CONFIG 里 MIN_STEP 配得过小
        min_step = max(min_step, 9000)
        max_step = max(max_step, min_step)
        reason = "当天末次定时执行" if final_scheduled_run else "手动触发"
        print(f"{reason}：使用完整步数范围 {min_step}~{max_step}，不按当前时间比例折算")
        return min_step, max_step
    return get_min_max_by_time()


PARTIAL_SCHEDULE_CRON = '30 0,1,18,20,22 * * *'
LATE_PARTIAL_SCHEDULE_CRON = '30 1 * * *'
FINAL_SCHEDULE_CRON = '23 2 * * *'
CLOUD_SCHEDULE_CRON = '0 12 * * *'
LEGACY_PARTIAL_SCHEDULE_CRONS = ('30 3,4,5,6 * * *', '53 6 * * *', '23 7 * * *')
FINAL_START_BJ = _dt_time(10, 23)
# 同日延迟 partial 从 10:23（含）起就进入完整恢复窗口，不再保留旧的 12:00 宽限期。
LATE_RECOVERY_START_BJ = FINAL_START_BJ
# GitHub 只暴露 run 创建时间，不暴露原始排队/触发时刻。对固定 20:00 云端 cron 采用
# 保守的 24 小时窗口映射：创建于今天 00:00–10:23 或昨天 20:00–24:00 都归属昨天；
# 今天 10:23–20:00 与更早/更晚都视为歧义，绝不猜日期，也不自动跨过一天。
OVERNIGHT_CLOUD_END_BJ = FINAL_START_BJ
PREVIOUS_CLOUD_SLOT_BJ = _dt_time(20, 0)


class CloudTargetDateAmbiguousError(RuntimeError):
    """仅表示云端 run 创建于今天 10:23–20:00，目标北京日期无法唯一判定。

    这是唯一允许在告警前预检“昨天完成 artifact”的条件；其他查询/日期错误
    仍走原有告警，不读取 artifact，也不隐藏可验证性失败。
    """

    TOKEN = "created-today-10:23-to-20:00-ambiguous"

    def __init__(self, message=None):
        super().__init__(message or f"cloud-date-verification-failed: {self.TOKEN}")


# GitHub schedule 事件只带 cron 字面量，不带“本应触发的 slot 时间”。
# 只把当前明确的 partial cron 列为可升级候选；历史/未知 cron 一律不 promotion。
# UTC cron -> 北京时间槽位：30 0,1,18,20,22 * * * => 08:30/09:30/02:30/04:30/06:30。
PROMOTABLE_PARTIAL_BJ_SLOTS = {
    PARTIAL_SCHEDULE_CRON: (_dt_time(2, 30), _dt_time(4, 30), _dt_time(6, 30),
                            _dt_time(8, 30), _dt_time(9, 30)),
    LATE_PARTIAL_SCHEDULE_CRON: (_dt_time(9, 30),),
}


def get_scheduled_cron():
    """从 schedule 事件载荷读取原始 cron；非 schedule 返回空字符串。"""
    if os.environ.get("GITHUB_EVENT_NAME", "").strip() != "schedule":
        return ""
    return os.environ.get("GITHUB_EVENT_SCHEDULE", "").strip()


def get_scheduled_run_kind():
    """按事件 cron 字面量判定运行类型，调度延迟或实际时钟都不改变身份。"""
    if os.environ.get("GITHUB_EVENT_NAME", "").strip() != "schedule":
        return "manual"
    schedule_cron = get_scheduled_cron()
    if schedule_cron == CLOUD_SCHEDULE_CRON:
        return "cloud"
    if schedule_cron == FINAL_SCHEDULE_CRON:
        return "final"
    return "partial"


def is_final_scheduled_run(_config=None):
    """只有字面量末次 cron 身份才是末次定时执行；调度延迟不改变身份。"""
    schedule_cron = get_scheduled_cron()
    result = schedule_cron == FINAL_SCHEDULE_CRON
    print(f"末次判断：事件 cron={schedule_cron!r}，末次={FINAL_SCHEDULE_CRON!r}，是否末次：{result}")
    return result


def is_cloud_scheduled_run():
    """20:00 云端核对/恢复专用身份，不参与任何账号提交。"""
    schedule_cron = get_scheduled_cron()
    result = schedule_cron == CLOUD_SCHEDULE_CRON
    print(f"云端核对判断：事件 cron={schedule_cron!r}，云端核对={CLOUD_SCHEDULE_CRON!r}，是否云端核对：{result}")
    return result


def is_partial_scheduled_run():
    """除末次与云端核对外，schedule 身份按中间槽位处理；未知 cron 也先预检。"""
    return get_scheduled_run_kind() == "partial"


def _to_beijing(value):
    bj_tz = pytz.timezone('Asia/Shanghai')
    return (value if value.tzinfo else value.replace(tzinfo=bj_tz)).astimezone(bj_tz)


def get_scheduled_run_creation(token, now):
    """按 GITHUB_RUN_ID 精确查询本次 run 的 created_at，并转换为北京时间。

    调度事件只有 cron、没有 intended slot timestamp；rerun 的事件载荷仍可能是旧 cron，
    因此日期归属使用 GitHub run API 的 created_at。GitHub 不公开原始排队时间，本检查
    只能保守确认 run 创建于目标北京日、且不早于当天第一个部分槽位，无法排除 >24h 延迟。
    """
    run_id = os.environ.get("GITHUB_RUN_ID", "").strip()
    if not token or not run_id or not run_id.isdigit():
        raise RuntimeError("缺少 GitHub token 或有效 GITHUB_RUN_ID，无法确认 run 创建时间")
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not repo:
        raise RuntimeError("缺少 GITHUB_REPOSITORY，无法确认 run 创建时间")
    # 明确只查当前 run id；不用列表猜测，也不改事件载荷。
    run_data = _github_api_request(
        f"https://api.github.com/repos/{repo}/actions/runs/{run_id}", token, timeout=20
    )
    if not isinstance(run_data, dict):
        raise ValueError(f"run API 返回格式异常：{str(run_data)[:200]}")
    created_at = _parse_github_time(run_data.get("created_at"))
    if created_at is None:
        raise ValueError("run API 未返回可解析的 created_at")
    bj_tz = pytz.timezone('Asia/Shanghai')
    created_bj = created_at.astimezone(bj_tz)
    now_bj = _to_beijing(now)
    if created_bj > now_bj:
        raise ValueError("run created_at is in the future relative to runtime")
    return created_bj, now_bj.date()


def partial_promotion_reason(schedule_cron, created_bj, target_date):
    """判断延迟 partial 是否有明确、保守的同日 cron firing 证据。"""
    slots = PROMOTABLE_PARTIAL_BJ_SLOTS.get(schedule_cron)
    if not slots:
        return False, "unknown-cron-cannot-promote"
    first_slot = min(slots)
    if str(created_bj.date()) != str(target_date):
        return False, "run-created-at-not-target-beijing-date"
    if created_bj.time() < first_slot:
        return False, "run-created-before-first-partial-slot-ambiguous"
    # created_at 落在当天首个部分槽位之后，仍无法证明“本应触发的 slot”是哪一次；
    # 只把它当作保守的 same-day association，不向 GitHub 要求它不提供的原始时间戳。
    return True, "run-created-at-confirmed-same-beijing-date-after-first-partial-slot"


def should_promote_late_partial(token, target_date, now):
    """北京 >=10:23 的 partial 只有确认同日 run 创建时间且无完成凭证才升级为完整恢复。"""
    if not is_partial_scheduled_run():
        return False, "not-a-scheduled-partial-run"
    now = _to_beijing(now)
    if now.time() < LATE_RECOVERY_START_BJ:
        return False, "before-final-slot-start-10:23-bj"
    schedule_cron = get_scheduled_cron()
    try:
        created_bj, bj_date = get_scheduled_run_creation(token, now)
        if str(bj_date) != str(target_date) or str(created_bj.date()) != str(target_date):
            return False, "run-created-at-not-target-beijing-date"
        ok, reason = partial_promotion_reason(schedule_cron, created_bj, target_date)
        if not ok:
            return False, reason
        # 精确到当前 run id 的创建时间；查不到或格式异常都按歧义处理，不执行提交。
        if _completion_artifact_exists(token, target_date, now):
            return False, "target-date-completion-artifact-exists"
    except Exception as exc:
        # 任何 API/格式/凭证异常都不写入，抛给调用方产生可见告警。
        raise RuntimeError(f"late-recovery-verification-failed: {exc}") from exc
    return True, "late-partial-promoted-to-full-recovery"


def should_skip_partial_run(token, target_date, now):
    """10:23 起把窗口留给完整主跑/升级流程；此前保持原有分段步数策略。"""
    if not is_partial_scheduled_run():
        return False, "not-a-scheduled-partial-run"
    now = _to_beijing(now)
    if now.time() >= LATE_RECOVERY_START_BJ:
        return True, "reached-final-slot-start-10:23-bj"
    if now.time() >= FINAL_START_BJ:
        return True, "reached-final-slot-start-10:23-bj"
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not token or not repo:
        return True, "missing-github-token-or-repository-cannot-verify-completion"
    try:
        artifact_found = _completion_artifact_exists(token, target_date, now)
    except Exception as exc:
        print(f"完成标记检查失败，跳过中间槽位以免覆盖已完成数据：{exc}")
        return True, "completion-artifact-check-failed"
    if artifact_found:
        return True, "target-date-completion-artifact-exists"
    return False, "no-completion-artifact-and-before-final-slot-start"


# 虚拟ip地址
def fake_ip():
    # 随便找的国内IP段：223.64.0.0 - 223.117.255.255
    return f"{223}.{random.randint(64, 117)}.{random.randint(0, 255)}.{random.randint(0, 255)}"


# 账号脱敏
def desensitize_user_name(user):
    if len(user) <= 8:
        ln = max(math.floor(len(user) / 3), 1)
        return f'{user[:ln]}***{user[-ln:]}'
    return f'{user[:3]}****{user[-4:]}'


# 获取北京时间
def get_beijing_time():
    target_timezone = pytz.timezone('Asia/Shanghai')
    # 获取当前时间
    return datetime.now().astimezone(target_timezone)


# 格式化时间
def format_now():
    return get_beijing_time().strftime("%Y-%m-%d %H:%M:%S")


# 获取时间戳
def get_time():
    current_time = get_beijing_time()
    return "%.0f" % (current_time.timestamp() * 1000)


# 获取登录code
def get_access_token(location):
    code_pattern = re.compile("(?<=access=).*?(?=&)")
    result = code_pattern.findall(location)
    if result is None or len(result) == 0:
        return None
    return result[0]


def get_error_code(location):
    code_pattern = re.compile("(?<=error=).*?(?=&)")
    result = code_pattern.findall(location)
    if result is None or len(result) == 0:
        return None
    return result[0]


class MiMotionRunner:
    def __init__(self, _user, _passwd):
        self.user_id = None
        self.device_id = str(uuid.uuid4())
        user = str(_user)
        password = str(_passwd)
        self.invalid = False
        self.log_str = ""
        if user == '' or password == '':
            self.error = "用户名或密码填写有误！"
            self.invalid = True
            pass
        self.password = password
        if (user.startswith("+86")) or "@" in user:
            user = user
        else:
            user = "+86" + user
        if user.startswith("+86"):
            self.is_phone = True
        else:
            self.is_phone = False
        self.user = user
        # self.fake_ip_addr = fake_ip()
        # self.log_str += f"创建虚拟ip地址：{self.fake_ip_addr}\n"

    # 登录
    def login(self):
        user_token_info = user_tokens.get(self.user)
        if user_token_info is not None:
            access_token = user_token_info.get("access_token")
            login_token = user_token_info.get("login_token")
            app_token = user_token_info.get("app_token")
            self.device_id = user_token_info.get("device_id")
            self.user_id = user_token_info.get("user_id")
            if self.device_id is None:
                self.device_id = str(uuid.uuid4())
                user_token_info["device_id"] = self.device_id
            ok, msg = zeppHelper.check_app_token(app_token)
            if ok:
                self.log_str += "使用加密保存的app_token\n"
                return app_token
            else:
                self.log_str += f"app_token失效 重新获取 last grant time: {user_token_info.get('app_token_time')}\n"
                # 检查login_token是否可用
                app_token, msg = zeppHelper.grant_app_token(login_token)
                if app_token is None:
                    self.log_str += f"login_token 失效 重新获取 last grant time: {user_token_info.get('login_token_time')}\n"
                    login_token, app_token, user_id, msg = zeppHelper.grant_login_tokens(access_token, self.device_id,
                                                                                         self.is_phone)
                    if login_token is None:
                        self.log_str += f"access_token 已失效：{msg} last grant time:{user_token_info.get('access_token_time')}\n"
                    else:
                        user_token_info["login_token"] = login_token
                        user_token_info["app_token"] = app_token
                        user_token_info["user_id"] = user_id
                        user_token_info["login_token_time"] = get_time()
                        user_token_info["app_token_time"] = get_time()
                        self.user_id = user_id
                        return app_token
                else:
                    self.log_str += "重新获取app_token成功\n"
                    user_token_info["app_token"] = app_token
                    user_token_info["app_token_time"] = get_time()
                    return app_token

        # access_token 失效 或者没有保存加密数据
        access_token, msg = zeppHelper.login_access_token(self.user, self.password)
        if access_token is None:
            self.log_str += "登录获取accessToken失败：%s" % msg
            return None
        # print(f"device_id:{self.device_id} isPhone: {self.is_phone}")
        login_token, app_token, user_id, msg = zeppHelper.grant_login_tokens(access_token, self.device_id,
                                                                             self.is_phone)
        if login_token is None:
            self.log_str += f"登录提取的 access_token 无效：{msg}"
            return None

        user_token_info = dict()
        user_token_info["access_token"] = access_token
        user_token_info["login_token"] = login_token
        user_token_info["app_token"] = app_token
        user_token_info["user_id"] = user_id
        # 记录token获取时间
        user_token_info["access_token_time"] = get_time()
        user_token_info["login_token_time"] = get_time()
        user_token_info["app_token_time"] = get_time()
        if self.device_id is None:
            self.device_id = uuid.uuid4()
        user_token_info["device_id"] = self.device_id
        user_tokens[self.user] = user_token_info
        return app_token

    # 主函数
    def login_and_post_step(self, min_step, max_step):
        if self.invalid:
            return "账号或密码配置有误", False
        app_token = self.login()
        if app_token is None:
            return "登陆失败！", False

        step = str(random.randint(min_step, max_step))
        # step = str(10802)
        self.log_str += f"已设置为随机步数范围({min_step}~{max_step}) 随机值:{step}\n"
        ok, msg = zeppHelper.post_fake_brand_data(step, app_token, self.user_id)
        return f"修改步数（{step}）[" + msg + "]", ok


def run_single_account(total, idx, user_mi, passwd_mi):
    idx_info = ""
    if idx is not None:
        idx_info = f"[{idx + 1}/{total}]"
    log_str = f"[{format_now()}]\n{idx_info}账号：{desensitize_user_name(user_mi)}\n"
    try:
        runner = MiMotionRunner(user_mi, passwd_mi)
        exec_msg, success = runner.login_and_post_step(min_step, max_step)
        log_str += runner.log_str
        log_str += f'{exec_msg}\n'
        exec_result = {"user": user_mi, "success": success,
                       "msg": exec_msg}
    except:
        log_str += f"执行异常:{traceback.format_exc()}\n"
        log_str += traceback.format_exc()
        exec_result = {"user": user_mi, "success": False,
                       "msg": f"执行异常:{traceback.format_exc()}"}
    print(log_str)
    return exec_result


def execute(full_range_run=False):
    user_list = users.split('#')
    passwd_list = passwords.split('#')
    exec_results = []
    if len(user_list) == len(passwd_list):
        idx, total = 0, len(user_list)
        if use_concurrent:
            import concurrent.futures
            with concurrent.futures.ThreadPoolExecutor() as executor:
                exec_results = executor.map(lambda x: run_single_account(total, x[0], *x[1]),
                                            enumerate(zip(user_list, passwd_list)))
        else:
            for user_mi, passwd_mi in zip(user_list, passwd_list):
                exec_results.append(run_single_account(total, idx, user_mi, passwd_mi))
                idx += 1
                if idx < total:
                    # 每个账号之间间隔一定时间请求一次，避免接口请求过于频繁导致异常
                    time.sleep(sleep_seconds)
        completion_marker_path = None
        success_count = 0
        push_results = []
        for result in exec_results:
            push_results.append(result)
            if result['success'] is True:
                success_count += 1
        summary = f"\n执行账号总数{total}，成功：{success_count}，失败：{total - success_count}"
        print(summary)
        push_util.push_results(push_results, summary, push_config)
        if total == 0 or success_count < total:
            print("::warning::存在执行失败的账号，已通过推送通知，但不中断工作流")
        # 先落盘完成标记，再持久化 token；后续 git push 失败不能掩盖真实成功。
        if total > 0 and success_count == total and full_range_run is True:
            completion_marker_path = write_completion_marker(total, success_count)
        if encrypt_support:
            persist_user_tokens()
        with open("mimotion_result.json", "w", encoding="utf-8") as f:
            json.dump({
                "success_count": success_count,
                "total": total,
                "failed_count": total - success_count,
                "failed": [r for r in push_results if r.get('success') is not True],
            }, f, ensure_ascii=False)
        if completion_marker_path:
            print(f"完成标记已写入：{completion_marker_path}")
        return total, success_count, completion_marker_path
    else:
        print(f"账号数长度[{len(user_list)}]和密码数长度[{len(passwd_list)}]不匹配，跳过执行")
        exit(1)


def write_completion_marker(total, success_count):
    """写入供 Action 上传的脱敏完成标记；只含北京日期和计数。"""
    output_dir = ".mimotion-complete"
    os.makedirs(output_dir, exist_ok=True)
    target_date = os.environ.get("MIMOTION_DATE", "").strip()
    if not target_date:
        target_date = get_beijing_time().strftime("%Y-%m-%d")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", target_date):
        raise ValueError(f"完成标记日期格式不正确：{target_date}")
    marker_path = os.path.join(output_dir, f"mimotion-complete-{target_date}.txt")
    content = (
        f"date={target_date}\n"
        f"total={int(total)}\n"
        f"success_count={int(success_count)}\n"
        f"failed_count={int(total) - int(success_count)}\n"
    )
    with open(marker_path, "w", encoding="utf-8") as f:
        f.write(content)
    return marker_path


def prepare_user_tokens() -> dict:
    data_path = r"encrypted_tokens.data"
    if os.path.exists(data_path):
        with open(data_path, 'rb') as f:
            data = f.read()
        try:
            decrypted_data = decrypt_data(data, aes_key, None)
            # 假设原始明文为 UTF-8 编码文本
            return json.loads(decrypted_data.decode('utf-8', errors='strict'))
        except:
            print("密钥不正确或者加密内容损坏 放弃token")
            return dict()
    else:
        return dict()


def persist_user_tokens():
    data_path = r"encrypted_tokens.data"
    origin_str = json.dumps(user_tokens, ensure_ascii=False)
    cipher_data = encrypt_data(origin_str.encode("utf-8"), aes_key, None)
    with open(data_path, 'wb') as f:
        f.write(cipher_data)
        f.flush()
        f.close()


def _github_api_request(url, token, payload=None, timeout=20):
    """用标准库调用 GitHub REST API；payload 不为 None 时发 POST，否则发 GET。"""
    body = None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "mimotion-crossday-check",
    }
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=body, headers=headers,
                                     method="POST" if payload is not None else "GET")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read().decode("utf-8", errors="replace")
    return json.loads(raw) if raw else {}


def _parse_github_time(value):
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone(timedelta(0)))
    return parsed


def _completion_artifact_exists(token, target_date, now):
    """检查仓库中是否存在目标日期的完成 artifact；只有未过期且未删除才算达标。"""
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    expected_name = f"mimotion-complete-{target_date}"
    query = urllib.parse.urlencode({"per_page": 100, "name": expected_name})
    artifacts_data = _github_api_request(
        f"https://api.github.com/repos/{repo}/actions/artifacts?{query}",
        token,
        timeout=20,
    )
    if not isinstance(artifacts_data, dict) or not isinstance(artifacts_data.get("artifacts"), list):
        raise ValueError(f"artifact API 返回格式异常：{str(artifacts_data)[:200]}")
    for artifact in artifacts_data["artifacts"]:
        if not isinstance(artifact, dict) or artifact.get("name") != expected_name:
            continue
        if artifact.get("expired") is True or artifact.get("deleted_at"):
            continue
        expires_at = _parse_github_time(artifact.get("expires_at"))
        if expires_at is not None and expires_at <= now:
            continue
        return True
    return False


def _dispatch_notify(title, content):
    """复用 notify.yml 发提醒；token/repo 缺失时只记录，不改变主流程。"""
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not token or not repo:
        print("提醒触发跳过：缺少 GITHUB_TOKEN 或 GITHUB_REPOSITORY")
        return
    try:
        _github_api_request(
            f"https://api.github.com/repos/{repo}/actions/workflows/notify.yml/dispatches",
            token,
            payload={"ref": "master", "inputs": {"title": title, "content": content}},
            timeout=20,
        )
        print(f"提醒已触发：{title}")
    except Exception as exc:
        print(f"提醒触发失败（已忽略）：{exc}")


def recovery_is_needed(token, target_date, now):
    """兜底在并发队列中真正启动后再次核对凭证；查询失败绝不写入。"""
    if not token or not os.environ.get("GITHUB_REPOSITORY", "").strip():
        raise RuntimeError("兜底缺少 GitHub 鉴权或仓库信息，无法确认完成凭证")
    return not _completion_artifact_exists(token, target_date, now)


def resolve_cloud_target_date(now):
    """用本次 run 的 created_at 精确判定 20:00 云端 cron 的目标北京日期。

    GitHub 不提供原始排队时刻，只提供 run 创建时间；这里对固定 20:00 cron 采用
    保守的 24 小时归属规则。任何无法唯一映射的情况都抛错并告警，绝不猜日期，也不
    自动跨越超过一天的补漏。
    """
    if not is_cloud_scheduled_run():
        raise RuntimeError("cloud-date-verification-failed: not-a-cloud-scheduled-run")
    now = _to_beijing(now)
    created_bj, bj_date = get_scheduled_run_creation(
        os.environ.get("GITHUB_TOKEN", "").strip(), now
    )
    if created_bj > now:
        raise RuntimeError("cloud-date-verification-failed: run-created-at-in-future")
    if created_bj.date() == bj_date:
        if created_bj.time() < OVERNIGHT_CLOUD_END_BJ:
            return (bj_date - timedelta(days=1)).isoformat(), (
                "cloud-created-today-before-10:23-mapped-to-yesterday"
            )
        if created_bj.time() >= PREVIOUS_CLOUD_SLOT_BJ:
            return bj_date.isoformat(), "cloud-created-today-at-or-after-20:00-mapped-to-today"
        # 今天 10:23 到 20:00 的创建时间无法唯一归属，拒绝猜测；仅此条件可预检昨天凭证。
        raise CloudTargetDateAmbiguousError()
    if created_bj.date() == bj_date - timedelta(days=1) and created_bj.time() >= PREVIOUS_CLOUD_SLOT_BJ:
        return (bj_date - timedelta(days=1)).isoformat(), (
            "cloud-created-yesterday-at-or-after-20:00-mapped-to-yesterday"
        )
    raise RuntimeError("cloud-date-verification-failed: run-created-at-outside-bounded-24h-window")


def ambiguous_cloud_yesterday_complete(token, now, artifact_lookup=None):
    """歧义云端 run 的只读预检：仅查“此前一日”完成凭证，查询失败按缺失处理。

    不写任何文件、不发通知；调用方仅在拿到 True 时静默退出，否则继续原有告警。
    artifact_lookup 仅供离线测试注入，默认是现成的 _completion_artifact_exists。
    """
    now = _to_beijing(now)
    yesterday = (now.date() - timedelta(days=1)).isoformat()
    lookup = artifact_lookup if artifact_lookup is not None else _completion_artifact_exists
    try:
        complete = bool(lookup(token, yesterday, now))
    except Exception as exc:
        print(f"昨天（{yesterday}）完成凭证查询失败，继续告警：{exc}")
        return False
    if complete:
        print(
            f"云端任务创建于今天 10:23–20:00，日期归属歧义；"
            f"昨天（{yesterday}）已有有效完成凭证，这条迟到任务不再按昨天补跑"
        )
    return complete


def resolve_ambiguous_cloud_target(token, now, artifact_lookup=None):
    """日期歧义的迟到云端任务如何收尾，返回 (目标日期, 说明) 或 None。

    - 昨天已有凭证：这条任务对昨天已无事可做，但今天可能还没有人补跑，
      因此转为检查今天，由后续恢复流程决定跳过或完整补跑。
    - 昨天无凭证或查询失败：日期仍不唯一，返回 None，调用方告警且不写入。
    """
    if not ambiguous_cloud_yesterday_complete(token, now, artifact_lookup):
        return None
    now = _to_beijing(now)
    return (
        now.date().isoformat(),
        "ambiguous-cloud-yesterday-complete-target-today",
    )


def dispatch_verification_alert(stage, exc):
    """可验证性失败必须可见；复用 notify.yml，但绝不改动账号数据。"""
    title = f"mimotion 已安全跳过（{stage}）"
    content = (
        f"北京时间 {format_now()} 的 {stage} 因查询/日期不唯一而安全跳过，未提交任何账号数据。"
        f"原因：{exc}。请检查 GITHUB_TOKEN/GITHUB_RUN_ID/GITHUB_REPOSITORY 或手动补刷。"
    )
    _dispatch_notify(title, content)


def notify_cloud_recovery(target_date, result):
    total, _, marker_path = result
    if marker_path:
        _dispatch_notify(
            f"mimotion 云端恢复完成（{target_date}）",
            f"20:00 云端兜底确认全部 {total} 个账号提交成功；完成凭证已生成并待工作流上传。",
        )


def notify_overnight_cloud_recovery(target_date, result, target_reason):
    total, _, marker_path = result
    if marker_path:
        _dispatch_notify(
            f"mimotion 前一日 20:00 跨夜恢复完成（{target_date}）",
            f"前一日 20:00 云端任务于次日到达；依据本次 run created_at（{target_reason}）"
            f"恢复 {target_date} 而非当天。全部 {total} 个账号提交成功；"
            f"完成凭证已生成并待工作流上传。",
        )


def notify_late_partial_recovery(target_date, result):
    total, _, marker_path = result
    if marker_path:
        _dispatch_notify(
            f"mimotion 延迟任务恢复完成（{target_date}）",
            f"10:23 后延迟的部分任务已按同日 run 创建时间确认，并完成全量恢复：全部 {total} 个账号提交成功；完成凭证已生成并待工作流上传。",
        )


def notify_manual_backfill(event, mac_recovery, target_date, result):
    total, success_count, marker_path = result
    if event == "workflow_dispatch" and not mac_recovery and marker_path and total > 0 and success_count == total:
        _dispatch_notify(
            f"mimotion 手动补跑完成（{target_date}）",
            f"目标日期：{target_date}（北京时间）。全部 {total} 个账号提交成功；完成凭证已生成，待工作流上传。",
        )


def check_previous_day_and_notify():
    """仅 schedule 触发时，以昨天完成 artifact 判断是否达标；缺失则触发提醒。"""
    if os.environ.get("GITHUB_EVENT_NAME", "").strip() != "schedule":
        print("跨天检查跳过：当前不是 schedule 触发")
        return
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not token or not repo:
        print("跨天检查跳过：缺少 GITHUB_TOKEN 或 GITHUB_REPOSITORY")
        return

    try:
        bj_tz = timezone(timedelta(hours=8))
        now = get_beijing_time()
        if now.tzinfo is None:
            now = now.replace(tzinfo=bj_tz)
        else:
            now = now.astimezone(bj_tz)
        today = now.date()
        yesterday = today - timedelta(days=1)

        api_root = f"https://api.github.com/repos/{repo}/actions/workflows"
        if _completion_artifact_exists(token, yesterday.isoformat(), now):
            print(f"跨天检查：昨天（{yesterday}）已找到有效完成 artifact，无需提醒")
            return

        # 防重复：只认今天仍在成功/排队状态的同标题 notify run，避免重复 dispatch。
        expected_title = f"mimotion 昨日达标未确认（{yesterday.isoformat()}）"
        notify_data = _github_api_request(
            f"{api_root}/notify.yml/runs?per_page=100", token, timeout=20
        )
        for run in notify_data.get("workflow_runs", []):
            created_at = _parse_github_time(run.get("created_at"))
            if created_at is None or created_at.astimezone(bj_tz).date() != today:
                continue
            title = str(run.get("display_title") or run.get("name") or "")
            status = str(run.get("status") or "").lower()
            conclusion = str(run.get("conclusion") or "").lower()
            if title != expected_title:
                continue
            if conclusion == "success" or status in {"queued", "in_progress", "in-progress", "waiting", "pending", "requested"}:
                print(f"跨天检查：今天（{today}）已有同标题提醒或待执行提醒，跳过")
                return

        content = (
            f"北京时间 {yesterday} 未找到有效完成 artifact（mimotion-complete-{yesterday.isoformat()}），"
            f"可能有账号失败、完整执行未发生或 artifact 已过期。请检查工作流并按需手动补刷。"
        )
        _github_api_request(
            f"{api_root}/notify.yml/dispatches",
            token,
            payload={"ref": "master", "inputs": {"title": expected_title, "content": content}},
            timeout=20,
        )
        print(f"跨天检查：昨天（{yesterday}）无有效完成 artifact，已触发提醒")
    except Exception as exc:
        print(f"跨天检查发生异常，已忽略：{exc}")


if __name__ == "__main__":
    # 北京时间与目标日期都在启动时固化，避免跨天时数据日期和完成标记不一致。
    time_bj = get_beijing_time()
    target_date = zeppHelper.resolve_target_date()
    print(f"本次运行身份：{get_scheduled_run_kind()}，事件 cron={get_scheduled_cron()!r}")
    event_name = os.environ.get("GITHUB_EVENT_NAME", "").strip()
    cloud_recovery = is_cloud_scheduled_run()
    mac_recovery = event_name == "workflow_dispatch" and os.environ.get("MIMOTION_RECOVERY") == "true"
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    final_scheduled_run = is_final_scheduled_run()
    late_partial_recovery = False
    cloud_target_reason = ""
    if cloud_recovery:
        try:
            inferred_date, cloud_target_reason = resolve_cloud_target_date(time_bj)
        except CloudTargetDateAmbiguousError as exc:
            # 仅 10:23–20:00 创建这一歧义条件：只读核对此前一日完成凭证。
            # 昨天有凭证则转为检查今天（有凭证跳过，无凭证完整补跑）；
            # 昨天无凭证或查询失败时日期仍不唯一，保持告警且不写入。
            ambiguous_target = resolve_ambiguous_cloud_target(token, time_bj)
            if ambiguous_target is None:
                print(f"云端任务日期无法唯一确认，安全跳过：{exc}")
                dispatch_verification_alert("20:00 云端任务", exc)
                raise SystemExit(0)
            target_date, cloud_target_reason = ambiguous_target
            os.environ["MIMOTION_DATE"] = target_date
            print(f"这条迟到任务转为检查今天（{target_date}）是否需要完整补跑")
            dispatch_verification_alert("20:00 云端任务", exc)
            raise SystemExit(0)
        except Exception as exc:
            print(f"云端任务日期无法唯一确认，安全跳过：{exc}")
            dispatch_verification_alert("20:00 云端任务", exc)
            raise SystemExit(0)
        if inferred_date != target_date:
            print(f"20:00 云端任务按 run created_at 修正目标日期：{inferred_date}，忽略输入 {target_date}")
            target_date = inferred_date
        os.environ["MIMOTION_DATE"] = target_date
        print(f"20:00 云端任务目标日期：{target_date}（{cloud_target_reason}）")
    else:
        os.environ["MIMOTION_DATE"] = target_date
    if final_scheduled_run and time_bj.time() < FINAL_START_BJ:
        print("完整定时任务已延迟到下一日，跳过，避免写入错误日期")
        check_previous_day_and_notify()
        raise SystemExit(0)
    if cloud_recovery or mac_recovery or final_scheduled_run:
        try:
            recovery_needed = recovery_is_needed(token, target_date, time_bj)
        except Exception as exc:
            print(f"完整任务完成凭证查询失败，安全跳过：{exc}")
            dispatch_verification_alert("完整任务完成凭证检查", exc)
            raise SystemExit(0)
        if not recovery_needed:
            print(f"目标日期 {target_date} 已有完成凭证，不重复执行完整提交")
            if not (cloud_recovery and target_date < time_bj.date().isoformat()):
                check_previous_day_and_notify()
            raise SystemExit(0)
    elif is_partial_scheduled_run():
        if time_bj.time() >= LATE_RECOVERY_START_BJ:
            try:
                promote, promote_reason = should_promote_late_partial(token, target_date, time_bj)
            except Exception as exc:
                print(f"延迟部分任务验证失败，安全跳过：{exc}")
                dispatch_verification_alert("延迟部分任务验证", exc)
                raise SystemExit(0)
            if promote:
                late_partial_recovery = True
                print(f"延迟部分任务升级为完整恢复：{promote_reason}")
            else:
                print(f"延迟部分任务不执行任何账号提交，原因：{promote_reason}")
                check_previous_day_and_notify()
                raise SystemExit(0)
        else:
            skip_partial, skip_reason = should_skip_partial_run(token, target_date, time_bj)
            if skip_partial:
                print(f"中间槽位跳过任何账号提交，原因：{skip_reason}")
                check_previous_day_and_notify()
                raise SystemExit(0)
    encrypt_support = False
    user_tokens = dict()
    if os.environ.__contains__("AES_KEY") is True:
        aes_key = os.environ.get("AES_KEY")
        if aes_key is not None:
            aes_key = aes_key.encode('utf-8')
            if len(aes_key) == 16:
                encrypt_support = True
        if encrypt_support:
            user_tokens = prepare_user_tokens()
        else:
            print("AES_KEY未设置或者无效 无法使用加密保存功能")
    if os.environ.__contains__("CONFIG") is False:
        print("未配置CONFIG变量，无法执行")
        exit(1)
    else:
        # region 初始化参数
        config = dict()
        try:
            config = dict(json.loads(os.environ.get("CONFIG")))
        except:
            print("CONFIG格式不正确，请检查Secret配置，请严格按照JSON格式：使用双引号包裹字段和值，逗号不能多也不能少")
            traceback.print_exc()
            exit(1)
        # 创建推送配置对象
        full_range_run = (event_name == "workflow_dispatch" or final_scheduled_run
                          or cloud_recovery or late_partial_recovery)
        if cloud_recovery:
            if target_date < time_bj.date().isoformat():
                print(f"前一日 20:00 云端任务跨夜到达：按 run created_at 恢复 {target_date}，执行完整范围")
            else:
                print("20:00 云端兜底：未找到完成凭证，执行完整范围")
        elif late_partial_recovery:
            print("延迟部分任务兜底：同日 run 创建时间已确认且无完成凭证，执行完整范围")
        push_config = push_util.PushConfig(
            push_plus_token=config.get('PUSH_PLUS_TOKEN'),
            push_plus_hour=config.get('PUSH_PLUS_HOUR'),
            push_plus_max=get_int_value_default(config, 'PUSH_PLUS_MAX', 30),
            push_wechat_webhook_key=config.get('PUSH_WECHAT_WEBHOOK_KEY'),
            telegram_bot_token=config.get('TELEGRAM_BOT_TOKEN'),
            telegram_chat_id=config.get('TELEGRAM_CHAT_ID'),
            is_final_run=final_scheduled_run
        )
        sleep_seconds = config.get('SLEEP_GAP')
        if sleep_seconds is None or sleep_seconds == '':
            sleep_seconds = 5
        sleep_seconds = float(sleep_seconds)
        users = config.get('USER')
        passwords = config.get('PWD')
        if users is None or passwords is None:
            print("未正确配置账号密码，无法执行")
            exit(1)
        min_step, max_step = get_min_max_for_run(full_range_run, final_scheduled_run)
        use_concurrent = config.get('USE_CONCURRENT')
        if use_concurrent is not None and use_concurrent == 'True':
            use_concurrent = True
        else:
            print(f"多账号执行间隔：{sleep_seconds}")
            use_concurrent = False
        # endregion
        result = execute(full_range_run)
        if cloud_recovery:
            if target_date < time_bj.date().isoformat():
                notify_overnight_cloud_recovery(target_date, result, cloud_target_reason)
            else:
                notify_cloud_recovery(target_date, result)
        elif late_partial_recovery:
            notify_late_partial_recovery(target_date, result)
        else:
            notify_manual_backfill(event_name, mac_recovery, target_date, result)

        # 跨天补漏检测（不能影响主刷步流程结果）；跨夜恢复的凭证要到后续 YAML
        # 步骤才上传，此时查询“昨天”必然缺失，不能发出误导性的昨日未达标提醒。
        if not (cloud_recovery and target_date < time_bj.date().isoformat()):
            try:
                check_previous_day_and_notify()
            except Exception as e:
                print(f"跨天补漏检测异常（已忽略）：{e}")
