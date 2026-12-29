#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Trae 每日签到脚本（GitHub Actions 版）

原理：
  使用同步的浏览器 Token；平台返回 HTTP 401 时，若有网页会话则换取新 Token。
  旧版纯会话凭证仍通过 GetUserToken 续期。

依赖：仅标准库，无第三方依赖。

环境变量：
  TRAE_SESSION        账号 1 的 X-Cloudide-Session Cookie（必填；后端兼容单账号部署）
  TRAE_DEVICE_ID      账号 1 的 x-device-id，16 位数字（选填，缺省随机）
  TRAE_SESSION_N      第 N(N≥2) 个账号的会话 Cookie；缺失即停止读取更多账号
  TRAE_DEVICE_ID_N    第 N 个账号的 x-device-id（选填，缺省随机）
  全部账号共享：       FEISHU_WEBHOOK（选填，签到后推送一条汇总）

用法：
  python checkin.py
"""

import datetime
import json
import os
import random
import sys
import time
import urllib.request

BASE = "https://api.trae.cn"


def _post(path, headers, body=""):
    """POST 请求。非 2xx 不抛 HTTPError，而是以 (status, body) 正常返回，便于上层判断原因。"""
    import urllib.error
    req = urllib.request.Request(BASE + path, data=body.encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", errors="replace")


def get_token(session: str) -> str:
    """用 X-Cloudide-Session Cookie 换取全新 JWT。"""
    headers = {
        "Cookie": "X-Cloudide-Session=" + session,
        "Referer": "https://www.trae.cn/",
        "Origin": "https://www.trae.cn",
        "User-Agent": "TraeCheckin/1.0",
        "Accept": "application/json, text/plain, */*",
    }
    status, text = _post("/cloudide/api/v3/common/GetUserToken", headers)
    if status == 401:
        raise RuntimeError(
            "账号会话已失效(HTTP 401)：X-Cloudide-Session 可能已过期(~14天有效期)。"
            "请在 TraeTools 重新登录该账号，再同步云端凭证。")
    data = json.loads(text)
    token = (data.get("Result") or {}).get("Token")
    if status != 200 or not token:
        raise RuntimeError("GetUserToken 失败: HTTP %s" % status)
    return token


def checkin(token: str, device_id: str, action="claim") -> dict:
    """领取签到积分或查询今日签到状态。"""
    headers = {
        "Authorization": "Cloud-IDE-JWT " + token,
        "X-User-Region": "cn",
        "x-device-id": device_id,
        "Content-Type": "application/json",
        "User-Agent": "TraeCheckin/1.0",
    }
    status, text = _post("/trae/api/v2/ug/checkin_credits/" + action, headers, "{}")
    try:
        decoded = json.loads(text)
        if action == "claim" and status == 200 and decoded.get("checked_in") is not True:
            return checkin(token, device_id, "status")
        return {"http": status, "body": decoded}
    except json.JSONDecodeError:
        return {"http": status, "body": {"raw": text}}


def notify_feishu(webhook, text):
    """向飞书机器人推送一条文本消息；webhook 为空则跳过。返回 HTTP 状态码，失败返回 None。"""
    if not webhook:
        return None
    try:
        payload = json.dumps({"msg_type": "text", "content": {"text": text}}).encode("utf-8")
        req = urllib.request.Request(webhook, data=payload, headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status
    except Exception:
        return None


def beijing_now_str():
    """返回北京时间字符串（GitHub Actions 运行在 UTC，需 +8 小时）。"""
    return (datetime.datetime.utcnow() + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")


def iter_sessions():
    """按顺序产出 (账号序号, session, device_id)。账号 1 读 TRAE_SESSION；
    之后依次读 TRAE_SESSION_2, TRAE_SESSION_3… 直到缺空为止。"""
    s = os.environ.get("TRAE_SESSION", "").strip()
    if s:
        yield 1, s, os.environ.get("TRAE_DEVICE_ID", "").strip()
    n = 2
    while True:
        s = os.environ.get("TRAE_SESSION_%d" % n, "").strip()
        if not s:
            break
        yield n, s, os.environ.get("TRAE_DEVICE_ID_%d" % n, "").strip()
        n += 1


def random_device_id():
    """随机生成 16 位数字风控设备号（仅在缺省时兜底）。"""
    return str(random.randint(10**15, 10**16 - 1))


def claim_with_credential(credential, device_id):
    """支持旧版会话和同一账号的浏览器 Token / 会话组合。"""
    if not credential.startswith("trae-v2:"):
        return checkin(get_token(credential), device_id)
    data = json.loads(credential[len("trae-v2:"):])
    result = checkin(data["token"], device_id)
    if result["http"] == 401 and data.get("session"):
        return checkin(get_token(data["session"]), device_id)
    return result


def main():
    accounts = list(iter_sessions())
    if not accounts:
        # 统一工作流一次运行依次签到两平台；未部署 Trae 账号时跳过，不阻断 Work Buddy 步骤
        print("未部署 Trae 账号，跳过 Trae 签到")
        return

    webhook = os.environ.get("FEISHU_WEBHOOK", "").strip()
    ok_names, fail_names = [], []
    all_ok = True

    for index, session, device_id in accounts:
        # 分账号依次执行。
        if index > 1:
            time.sleep(random.uniform(3, 6))
        name = "账号 %d" % index
        device_id = device_id or random_device_id()
        print("[%s] 开始签到" % name)
        try:
            result = claim_with_credential(session, device_id)
            body = result["body"]
            ok = result["http"] == 200 and str(body.get("code")) == "0" and body.get("checked_in") is True
            credits = body.get("credits", 0)
            if ok:
                print("[%s] 签到成功，本次获得：%s 积分" % (name, credits))
                ok_names.append(name)
            else:
                reason = body.get("message") or ("状态未确认（HTTP %s，code=%s）" % (result["http"], body.get("code")))
                print("[%s] 签到失败：%s" % (name, reason))
                fail_names.append(name)
                all_ok = False
        except Exception as e:
            print("[%s] 签到异常: %s" % (name, e))
            fail_names.append(name)
            all_ok = False

    # 汇总一条飞书推送（无论成功/失败都汇总，webhook 为空则跳过）
    summary = ["Trae 多账号签到结果", "时间：%s" % beijing_now_str()]
    if ok_names:
        summary.append("成功：" + "、".join(ok_names))
    if fail_names:
        summary.append("失败：" + "、".join(fail_names))
    if webhook and (ok_names or fail_names):
        notify_feishu(webhook, "\n".join(summary))

    if not all_ok:
        sys.exit(1)
    print("全部账号签到完成")


if __name__ == "__main__":
    main()
