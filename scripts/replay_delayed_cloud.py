#!/usr/bin/env python3
"""独立回放：迟到的 20:00 云端任务，在“昨天已完成、今天未完成”时是否真的补跑今天。

它执行 main.py 的真实分支逻辑，只把联网、账号提交和通知替换成记录器，
所以不会发出任何请求。用法：
    python3 scripts/replay_delayed_cloud.py            # 今天未完成
    python3 scripts/replay_delayed_cloud.py --done     # 今天已完成
"""

import ast
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))


def install_stubs():
    """与 selftest 相同的离线替身，避免依赖真实第三方库。"""
    import types
    if "pytz" not in sys.modules:
        pytz = types.ModuleType("pytz")
        pytz.timezone = lambda _n: timezone(timedelta(hours=8))
        sys.modules["pytz"] = pytz
    if "requests" not in sys.modules:
        requests = types.ModuleType("requests")
        requests.exceptions = types.SimpleNamespace(RequestException=Exception)
        sys.modules["requests"] = requests
    if "Crypto" not in sys.modules:
        crypto = types.ModuleType("Crypto")
        cipher = types.ModuleType("Crypto.Cipher")
        rnd = types.ModuleType("Crypto.Random")
        cipher.AES = types.SimpleNamespace(block_size=16, new=lambda *a, **k: None)
        rnd.get_random_bytes = lambda n: b"\x00" * n
        sys.modules["Crypto"] = crypto
        sys.modules["Crypto.Cipher"] = cipher
        sys.modules["Crypto.Random"] = rnd
    if sys.version_info < (3, 10):
        fake = types.ModuleType("util.aes_help")
        fake.encrypt_data = lambda plain, key, iv=None: plain
        fake.decrypt_data = lambda text, key, iv=None: text
        fake.HM_AES_KEY = b"xeNtBVqzDc6tuNTh"
        fake.HM_AES_IV = b"MAAAYAAAAAAAAABg"
        sys.modules["util.aes_help"] = fake


REPLACED = {"_github_api_request", "execute", "_dispatch_notify", "check_previous_day_and_notify",
            "get_beijing_time", "resolve_target_date"}
PRELUDE = '''def _github_api_request(url, token, payload=None, timeout=None):
    return _FAKE_API(url, token)
def execute(full_range_run=False):
    _RECORDED["executed"] += 1
    _RECORDED["env_date"] = os.environ.get("MIMOTION_DATE")
    _RECORDED["full_range"] = full_range_run
    return (3, 3, "marker")
def _dispatch_notify(*a, **k):
    _RECORDED["notify"].append(str(a[0]))
def check_previous_day_and_notify():
    return None
def get_beijing_time():
    return _REPLAY_NOW
def resolve_target_date():
    return "2026-12-16"
'''


def run(today_complete):
    """返回记录；today_complete 表示今天是否已有完成凭证。"""
    install_stubs()
    # 2026-12-16 真实事件：run 创建于 13:23:40（北京时间），落在 10:23–20:00 歧义窗口。
    replay_now = datetime(2026, 12, 16, 13, 23, 40, tzinfo=timezone(timedelta(hours=8)))
    recorded = {"executed": 0, "notify": [], "artifact_dates": [], "env_date": None, "full_range": None}

    def fake_api(url, token, payload=None, timeout=None):
        if "/actions/runs/" in url:
            return {"created_at": "2026-12-16T05:23:40Z"}
        match = re.search(r"mimotion-complete-(\d{4}-\d{2}-\d{2})", url)
        if match and "/actions/artifacts" in url:
            day = match.group(1)
            recorded["artifact_dates"].append(day)
            exists = day == "2026-12-15" or (day == "2026-12-16" and today_complete)
            item = {"name": f"mimotion-complete-{day}", "expired": False, "deleted_at": None,
                    "expires_at": "2026-12-30T04:00:00Z"}
            return {"artifacts": [item] if exists else []}
        raise AssertionError(f"unexpected API call: {url}")

    source = (ROOT / "main.py").read_text(encoding="utf8")
    tree = ast.parse(source)
    lines = source.splitlines(keepends=True)
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in REPLACED]
    for node in sorted(nodes, key=lambda n: n.lineno, reverse=True):
        lines[node.lineno - 1:node.end_lineno] = [""]
    # zeppHelper.resolve_target_date 是模块属性，需在 main.py 导入后替换。
    body = "".join(lines).replace(
        "if __name__ == \"__main__\":",
        PRELUDE + "zeppHelper.resolve_target_date = resolve_target_date\n"
        "if __name__ == \"__main__\":", 1)

    keys = ("GITHUB_EVENT_NAME", "GITHUB_EVENT_SCHEDULE", "GITHUB_TOKEN", "GITHUB_REPOSITORY", "GITHUB_RUN_ID",
            "MIMOTION_DATE", "MIMOTION_RECOVERY", "AES_KEY", "CONFIG")
    old = {k: os.environ.get(k) for k in keys}
    try:
        os.environ.update({
            "GITHUB_EVENT_NAME": "schedule", "GITHUB_EVENT_SCHEDULE": "0 12 * * *",
            "GITHUB_TOKEN": "test-token", "GITHUB_REPOSITORY": "owner/repo", "GITHUB_RUN_ID": "123456",
            "CONFIG": json.dumps({"USER": "u", "PWD": "p"}),
        })
        for key in ("MIMOTION_DATE", "MIMOTION_RECOVERY", "AES_KEY"):
            os.environ.pop(key, None)
        namespace = {"__name__": "__main__", "__file__": str(ROOT / "main.py"),
                     "_FAKE_API": fake_api, "_RECORDED": recorded, "_REPLAY_NOW": replay_now}
        try:
            exec(compile(body, str(ROOT / "main.py"), "exec"), namespace)
        except SystemExit as exc:
            recorded["exit"] = exc.code
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    return recorded


def main():
    today_complete = "--done" in sys.argv
    recorded = run(today_complete)
    print(json.dumps(recorded, ensure_ascii=False))
    if today_complete:
        ok = recorded["executed"] == 0 and not recorded["notify"]
    else:
        ok = (recorded["executed"] == 1 and recorded["env_date"] == "2026-12-16"
              and recorded["full_range"] is True
              and not any("已安全跳过" in n for n in recorded["notify"]))
    print("RESULT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
