#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WorkDaddy / WorkBuddy 每日签到脚本（GitHub Actions 版）

与 TraeTools 的 checkin.py 并列，采用同一套「GitHub Actions 定时 + Secrets 存凭证」
模式，但对接 WorkDaddy 的官方签到协议（见 WorkDaddy/scripts/checkin-result.js
与 token-refresh.js）：
  1) POST {apiHost}/v2/plugin/auth/token/refresh 用 refreshToken 换 accessToken
  2) POST {apiHost}/[v2/]billing/meter/daily-checkin 用 Bearer accessToken 签到
  3) 仅 code=0 或 code=10001 且文案表明今日已签到时视为成功

环境变量：
  WORKBUDDY_ACCESS_TOKEN    账号 1 的 accessToken（选填；非空时优先直接签到，不刷新）
  WORKBUDDY_REFRESH_TOKEN   账号 1 的 refreshToken（与 ACCESS_TOKEN 至少填一个）
  WORKBUDDY_API_HOST        账号 1 的 API 域名，默认 https://www.workbuddy.cn
  WORKBUDDY_UID             账号 1 的 UID（对应 x-user-id 头，选填）
  WORKBUDDY_DOMAIN          账号 1 的 x-domain 头（选填，默认取 apiHost 主机名）
  ..._2 / _3 / _4           第 2~4 个账号（与 checkin.yml 的 Secret 映射一致）
  FEISHU_WEBHOOK            飞书机器人 webhook（选填，汇总推送）
  WORKBUDDY_TEST_MODE       仅离线测试时设为 1，允许把请求发往本地 mock 服务

依赖：仅 Python 标准库。
"""

import datetime
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_API_HOST = "https://www.workbuddy.cn"
CHECKIN_PATHS = ("/billing/meter/daily-checkin", "/v2/billing/meter/daily-checkin")
ACTIVITY_PATHS = ("/v2/billing/meter/checkin-activity-status", "/billing/meter/checkin-activity-status")
REFRESH_PATH = "/v2/plugin/auth/token/refresh"
ALLOWED_HOSTS = {
    "www.workbuddy.cn",
    "www.codebuddy.cn",
    "www.workbuddy.ai",
    "www.codebuddy.ai",
}
INACTIVE_RE = re.compile(r"未开启|未开始|未开放|已过期|无.*活动|活动.*(?:结束|关闭|暂停)", re.I)
ALREADY_RE = re.compile(r"已签到|已领取|已经.*(?:签到|领取)|重复签到|already\s*(?:checked[- ]?in|claimed)|already", re.I)
WEB_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36")


def _post(url, headers, body="{}", timeout=20):
    req = urllib.request.Request(url, data=body.encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace"), True
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", errors="replace"), False
    except Exception as e:
        return -1, str(e), False


def _json_or_empty(text):
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def normalize_host(api_host):
    """规整 API 域名；非官方域仅在 WORKBUDDY_TEST_MODE=1 时放行（离线 mock 用）。"""
    raw = (api_host or DEFAULT_API_HOST).strip().rstrip("/")
    if "://" not in raw:
        raw = "https://" + raw
    host = urllib.parse.urlparse(raw).netloc.lower()
    if host in ALLOWED_HOSTS or os.environ.get("WORKBUDDY_TEST_MODE") == "1":
        return raw, host
    return None, host


def get_token(refresh_token, api_host, access_token=""):
    """用 refreshToken 换取新 accessToken。"""
    base, host = normalize_host(api_host)
    if not base:
        raise RuntimeError("不允许的 API 域名：" + host)
    headers = {
        "accept": "application/json",
        "content-type": "application/json",
        "X-Refresh-Token": refresh_token,
        "X-Domain": host,
        "X-Auth-Refresh-Source": "plugin",
        "User-Agent": WEB_UA,
    }
    if access_token:
        headers["Authorization"] = "Bearer " + access_token
    status, text, http_ok = _post(base + REFRESH_PATH, headers)
    data = _json_or_empty(text)
    payload = data.get("data") if isinstance(data.get("data"), dict) else data
    token = payload.get("accessToken") or payload.get("access_token")
    if http_ok and token:
        return token, payload.get("refreshToken") or payload.get("refresh_token") or ""
    raise RuntimeError("刷新令牌失败：HTTP %s" % status)


def classify(http_ok, code, message):
    """与 WorkDaddy checkin-result.js:25 一致的成功判定。"""
    text = str(message or "")
    inactive = bool(INACTIVE_RE.search(text))
    already = code == 10001 and not inactive and bool(ALREADY_RE.search(text))
    ok = not inactive and ((code == 0 and http_ok) or already)
    return ok, already, inactive


def checkin_once(access_token, api_host, uid, domain, path):
    base, host = normalize_host(api_host)
    if not base:
        return {"http": -1, "code": -1, "message": "不允许的 API 域名：" + host,
                "ok": False, "already": False, "inactive": False, "url": ""}
    origin = base
    headers = {
        "accept": "application/json, text/plain, */*",
        "content-type": "application/json",
        "x-client-platform": "web",
        "origin": origin,
        "referer": origin + "/profile/plans-usage",
        "authorization": "Bearer " + access_token,
        "x-user-id": str(uid or ""),
        "x-domain": domain or host,
        "user-agent": WEB_UA,
    }
    status, text, http_ok = _post(base + path, headers)
    body = _json_or_empty(text)
    code = body.get("code")
    if isinstance(code, str) and code.isdigit():
        code = int(code)
    message = body.get("msg") or body.get("message") or ("" if http_ok else "HTTP %s" % status)
    ok, already, inactive = classify(http_ok, code, message)
    return {
        "http": status,
        "code": code,
        "message": message,
        "ok": ok,
        "already": already,
        "inactive": inactive,
        "url": base + path,
    }


def get_activity_status(access_token, api_host, uid, domain):
    """查询每日签到活动状态（今日是否签到 / 今日签到积分 / 连续天数）。

    接口响应兼容 {data:{...}} 与双层 {data:{data:{...}}}；任何失败返回空字典，不影响签到结果。
    """
    base, host = normalize_host(api_host)
    if not base or not access_token:
        return {}
    headers = {
        "accept": "application/json, text/plain, */*",
        "content-type": "application/json",
        "x-client-platform": "web",
        "origin": base,
        "referer": base + "/profile/plans-usage",
        "authorization": "Bearer " + access_token,
        "x-user-id": str(uid or ""),
        "x-domain": domain or host,
        "user-agent": WEB_UA,
    }
    for path in ACTIVITY_PATHS:
        status, text, http_ok = _post(base + path, headers)
        if not http_ok:
            continue
        data = _json_or_empty(text)
        code = data.get("code")
        if isinstance(code, str) and code.isdigit():
            code = int(code)
        if code not in (0, 200):
            continue
        payload = data.get("data") if isinstance(data.get("data"), dict) else {}
        if isinstance(payload.get("data"), dict) and "today_checked_in" not in payload:
            payload = payload["data"]
        if isinstance(payload, dict) and payload:
            return payload
    return {}


def check_account(access_token, refresh_token, api_host, uid, domain):
    """单账号签到：优先用本机同步的 accessToken。

    令牌轮换统一由本机 WorkDaddy 引擎与「同步凭证」负责：云端不再在 accessToken
    401 后用 refreshToken 自行刷新，否则会轮换掉 Secret 里的 refreshToken，
    导致本机备份与云端 Secret 互相作废、第二天所有账号都签不到。
    """
    token = access_token or ""
    refreshed = False
    rotated = False
    if not token and refresh_token:
        token, rotated = get_token(refresh_token, api_host, "")
        refreshed = True
    if not token:
        return {"ok": False, "message": "缺少 accessToken 与 refreshToken", "refreshed": False, "rotated": False}

    hosts = [api_host or DEFAULT_API_HOST]
    first401 = None
    last_res = None
    for host in hosts:
        for path in CHECKIN_PATHS:
            res = checkin_once(token, host, uid, domain, path)
            if res["ok"]:
                res["refreshed"] = refreshed
                res["rotated"] = bool(rotated)
                res["_token"] = token
                return res
            last_res = res
            if res["http"] == 401:
                first401 = "登录身份过期"
                continue
            # 接口路径变更（404/405）、服务端异常或网络失败时继续尝试下一个候选路径，
            # 不把「接口不存在」误判成账号签到失败。
            if res["http"] <= 0 or res["http"] >= 400:
                continue
            res["refreshed"] = refreshed
            res["rotated"] = bool(rotated)
            return res

    if first401:
        return {"ok": False, "message": "登录身份过期（HTTP 401）：请在久蓉Tools 里重新登录该 Work Buddy 账号并点「同步凭证」",
                "refreshed": refreshed, "rotated": bool(rotated), "http": 401,
                "code": (last_res or {}).get("code"), "url": (last_res or {}).get("url", "")}
    message = (last_res and last_res.get("message")) or "签到失败"
    return {"ok": False, "message": message, "refreshed": refreshed, "rotated": bool(rotated),
            "http": (last_res or {}).get("http", -1), "code": (last_res or {}).get("code"),
            "url": (last_res or {}).get("url", "")}


def iter_accounts(limit=4):
    """按 1..limit 顺序产出账号配置；accessToken 与 refreshToken 都缺失即停止。"""
    for n in range(1, limit + 1):
        suffix = "" if n == 1 else "_%d" % n
        access = os.environ.get("WORKBUDDY_ACCESS_TOKEN" + suffix, "").strip()
        refresh = os.environ.get("WORKBUDDY_REFRESH_TOKEN" + suffix, "").strip()
        if not access and not refresh:
            continue
        api_host = os.environ.get("WORKBUDDY_API_HOST" + suffix, "").strip() or DEFAULT_API_HOST
        uid = os.environ.get("WORKBUDDY_UID" + suffix, "").strip()
        domain = os.environ.get("WORKBUDDY_DOMAIN" + suffix, "").strip() or urllib.parse.urlparse(
            api_host if "://" in api_host else "https://" + api_host).netloc
        yield n, access, refresh, api_host, uid, domain


def notify_feishu(webhook, text):
    if not webhook:
        return None
    payload = json.dumps({"msg_type": "text", "content": {"text": text}}).encode("utf-8")
    try:
        req = urllib.request.Request(webhook, data=payload,
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status
    except Exception:
        return None


def beijing_now_str():
    return (datetime.datetime.utcnow() + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")


def main():
    accounts = list(iter_accounts())
    if not accounts:
        # 统一工作流一次运行依次签到两平台；未部署 Work Buddy 账号时正常结束，
        # 避免把已成功的 Trae 步骤连带标成失败运行
        print("未部署 Work Buddy 账号，跳过 Work Buddy 签到")
        return

    delay = float(os.environ.get("WORKBUDDY_DELAY_SECONDS", "3"))
    webhook = os.environ.get("FEISHU_WEBHOOK", "").strip()
    ok_names, fail_names = [], []
    rotated_any = False
    all_ok = True

    for index, access, refresh, api_host, uid, domain in accounts:
        if index > 1 and delay > 0:
            time.sleep(delay + random.uniform(0, 3))
        name = "WorkDaddy 账号 %d" % index
        try:
            res = check_account(access, refresh, api_host, uid, domain)
            if res.get("rotated"):
                rotated_any = True
            if res.get("ok"):
                token_for_status = res.pop("_token", "")
                extra = "（今日已签到）" if res.get("already") else ""
                activity = get_activity_status(token_for_status, api_host, uid, domain) if token_for_status else {}
                today_credit = activity.get("today_credit") or 0
                streak = activity.get("streak_days") or 0
                detail = ""
                if today_credit:
                    detail += "，今日 +%s 积分" % today_credit
                if streak:
                    detail += "，连续 %s 天" % streak
                print("[%s] 签到成功%s%s：%s" % (name, extra, detail, res.get("message") or "OK"))
                ok_names.append(name + ("（今日 +%s 积分）" % today_credit if today_credit else ""))
            else:
                # 打印完整诊断（不含任何 token）：便于在 Actions 日志中直接定位是凭证、
                # 接口路径还是业务响应导致失败，而不必猜哪个账号出了问题
                detail = "HTTP %s，code=%s，url=%s" % (
                    res.get("http", "-"), res.get("code", "-"), res.get("url") or "-")
                if res.get("refreshed"):
                    detail += "，已用 refreshToken 刷新"
                print("[%s] 签到失败：%s（%s）" % (name, res.get("message") or "未知错误", detail))
                fail_names.append(name + "（" + (res.get("message") or "未知错误") + "）")
                all_ok = False
        except Exception as e:
            msg = str(e)
            if "刷新令牌失败" in msg or "401" in msg:
                print("[%s] 凭证已失效：%s。请在久蓉Tools 里重新登录该 Work Buddy 账号，然后点「云端签到 → 同步凭证」" % (name, msg))
            else:
                print("[%s] 签到异常：%s" % (name, msg))
            fail_names.append(name + "（" + msg + "）")
            all_ok = False

    if rotated_any:
        print("提示：云端刷新已轮换 refreshToken，请在 TraeTools「云端签到」页点「同步 WorkDaddy 凭证」更新 Secrets。")
    if webhook and (ok_names or fail_names):
        summary = ["WorkDaddy 云端签到结果", "时间：" + beijing_now_str()]
        if ok_names:
            summary.append("成功：" + "、".join(ok_names))
        if fail_names:
            summary.append("失败：" + "、".join(fail_names))
        notify_feishu(webhook, "\n".join(summary))

    if not all_ok:
        sys.exit(1)
    print("全部 WorkDaddy 账号签到完成")


if __name__ == "__main__":
    main()
