#!/usr/bin/env python3
"""
恩山无线论坛（right.com.cn）每日自动登录脚本
访问论坛首页保持登录态并触发 Discuz 每日登录逻辑，支持独立 Job 换 IP 重试计数与 Telegram 推送。
"""

import logging
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from push import push_failure, push_success

logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
logger = logging.getLogger(__name__)

BASE_URL = os.environ.get("RIGHT_FORUM_URL", "https://www.right.com.cn/forum").rstrip("/")
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/143.0.0.0 Safari/537.36"
)


def _get_retry_count() -> int:
    raw = os.environ.get("RETRY_COUNT", "0").strip()
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


RETRY_COUNT = _get_retry_count()
IS_FINAL_ATTEMPT = os.environ.get("IS_FINAL_ATTEMPT", "true").strip().lower() == "true"


def decode_response(r: requests.Response) -> str:
    """智能解码响应编码。"""
    raw = r.content
    ct = r.headers.get("Content-Type", "")
    m = re.search(r"charset=([^\s;]+)", ct, re.I)
    if m:
        enc = m.group(1).lower()
        try:
            return raw.decode(enc)
        except (LookupError, UnicodeDecodeError):
            pass

    for enc in ("utf-8", "gb18030", "gbk"):
        try:
            text = raw.decode(enc)
            if "\ufffd" not in text[:500] or enc == "utf-8":
                return text
        except (UnicodeDecodeError, LookupError):
            continue

    return raw.decode("utf-8", errors="replace")


def detect_waf_or_captcha(r: requests.Response, body: str) -> str | None:
    """识别 WAF 403 拦截或阿里云 ESA 滑动人机验证页。"""
    tengine_err = (r.headers.get("X-Tengine-Error") or "").lower()
    if (
        "http_security_level_rule" in tengine_err
        or "AliyunCaptcha" in body
        or "aliyunCaptcha" in body
        or "请完成以下操作，验证您是真人" in body
    ):
        return "触发阿里云 ESA 滑动人机验证（需浏览器真人验证）"

    if r.status_code == 403 or "ip_access_rule" in tengine_err:
        return "HTTP 403 Forbidden（机房 IP 被 WAF 拦截）"

    return None


def build_session(cookie_str: str) -> requests.Session:
    """从 COOKIE_RIGHT_FORUM 构建带 Cookie 的 Session。"""
    s = requests.Session()
    s.headers.update({
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Accept-Encoding": "gzip, deflate, br",
        "Connection": "keep-alive",
        "Upgrade-Insecure-Requests": "1",
        "Cache-Control": "max-age=0",
    })

    retry = Retry(total=2, connect=1, read=2, backoff_factor=1.0, status_forcelist=[500, 502, 503, 504])
    s.mount("http://", HTTPAdapter(max_retries=retry))
    s.mount("https://", HTTPAdapter(max_retries=retry))

    parsed = urlparse(BASE_URL)
    base_domain = parsed.hostname or "www.right.com.cn"

    cookies_dict: dict[str, str] = {}
    for line in cookie_str.strip().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "\t" in line:
            parts = line.split("\t")
            if len(parts) >= 7:
                cookies_dict[parts[5].strip()] = parts[6].strip()
            continue
        for pair in line.split("; "):
            pair = pair.strip()
            if "=" in pair:
                name, _, value = pair.partition("=")
                name = name.strip()
                if name:
                    cookies_dict[name] = value.strip()

    if not cookies_dict:
        return s

    logger.info(f"Parsed {len(cookies_dict)} cookies")
    alt_domain = base_domain[4:] if base_domain.startswith("www.") else f"www.{base_domain}"
    for name, value in cookies_dict.items():
        s.cookies.set(name, value, domain=base_domain, path="/")
        s.cookies.set(name, value, domain=alt_domain, path="/")
        s.cookies.set(name, value, path="/")

    return s


def extract_credits_from_html(body: str) -> dict[str, str]:
    """从页面中尽量提取用户积分、恩山币与用户组信息（提取不到也不报错）。"""
    info: dict[str, str] = {}

    m_credit = re.search(r'id="extcreditmenu"[^>]*>[^<]*?积分[：:\s]*(\d+)', body)
    if not m_credit:
        m_credit = re.search(r"积分[：:\s]*(\d+)", body)
    if m_credit:
        info["credits"] = m_credit.group(1)

    m_coin = re.search(r"恩山币[：:\s]*(\d+)\s*(?:nb|币)?", body, re.I)
    if m_coin:
        info["coins"] = m_coin.group(1)

    m_group = re.search(r'id="g_upmine"[^>]*>[^<]*?用户组[：:\s]*([^<]+)<', body)
    if m_group:
        info["group"] = m_group.group(1).strip()

    return info


def perform_daily_login(session: requests.Session) -> tuple[bool, str, str, dict[str, str]]:
    """
    访问恩山论坛首页完成每日登录检查，并尝试读取当前积分信息。
    返回: (成功, 消息, 用户名, 积分信息)
    """
    logger.info(f"Visiting {BASE_URL}/forum.php ...")
    try:
        r = session.get(f"{BASE_URL}/forum.php", timeout=(10, 20), allow_redirects=True)
        body = decode_response(r)
    except Exception as exc:
        logger.error(f"Request failed: {exc}")
        return False, f"网络请求异常: {exc}", "", {}

    logger.info(f"Response status: {r.status_code}, length: {len(body)} chars, URL: {r.url}")

    waf_reason = detect_waf_or_captcha(r, body)
    if waf_reason:
        logger.warning(f"Blocked on forum.php: {waf_reason}")
        return False, waf_reason, "", {}

    has_logout = bool(
        re.search(r"action=logout", body, re.I)
        or re.search(r'class="[^"]*\bvwmy\b[^"]*"', body)
        or "退出</a>" in body
        or "注销</a>" in body
    )
    if not has_logout:
        logger.warning("No valid Discuz login markers found on forum.php")
        return False, "Cookie 已失效或未登录（请重新获取 COOKIE_RIGHT_FORUM）", "", {}

    invalid_names = {"登录", "立即登录", "注册", "立即注册", "退出", "注销"}
    username = "unknown"
    patterns = [
        r'<strong[^>]*class="[^"]*\bvwmy\b[^"]*"[^>]*>\s*<a[^>]*>([^<]+)</a>',
        r'<a[^>]*class="[^"]*\bvwmy\b[^"]*"[^>]*>([^<]+)</a>',
        r'title="访问我的空间"[^>]*>([^<]+)</a>',
        r'<a[^>]*href="[^"]*space-uid-\d+[^"]*"[^>]*title="访问我的空间"[^>]*>([^<]+)</a>',
        r'<a[^>]*id="umenu"[^>]*>([^<]+)</a>',
        r'welcomemessage[^>]*>([^<]+)<',
    ]
    for pat in patterns:
        m = re.search(pat, body)
        if m:
            candidate = m.group(1).strip()
            if candidate and candidate not in invalid_names:
                username = candidate
                break

    logger.info(f"Logged in successfully as: {username}")
    info = extract_credits_from_html(body)

    # 尽力查询积分页以获取更完整的恩山币数值（若被风控拦截则静默跳过，不影响登录成功判定）
    if "coins" not in info:
        try:
            rc = session.get(
                f"{BASE_URL}/home.php?mod=spacecp&ac=credit",
                headers={"Referer": f"{BASE_URL}/forum.php"},
                timeout=(8, 12),
                allow_redirects=True,
            )
            cbody = decode_response(rc)
            if rc.status_code == 200 and not detect_waf_or_captcha(rc, cbody):
                more = extract_credits_from_html(cbody)
                for k, v in more.items():
                    info.setdefault(k, v)
            else:
                logger.info(f"Credit page skipped (status={rc.status_code})")
        except Exception as exc:
            logger.info(f"Credit page optional fetch skipped: {exc}")

    return True, "登录成功", username, info


def notify(result: bool, message: str, username: str = "", info: dict[str, str] | None = None) -> None:
    """输出日志并推送 Telegram 通知。"""
    info = info or {}
    cst = timezone(timedelta(hours=8))
    now = datetime.now(cst)
    now_str = now.strftime("%Y-%m-%d %H:%M")

    print("")
    print("=" * 50)
    print(f"Time:  {now.strftime('%Y-%m-%d %H:%M:%S')} (CST)")
    print(f"Retry: {RETRY_COUNT}次")
    print(f"State: {'✅' if result else '❌'} {message}")
    if username:
        print(f"User:  {username}")
    if info:
        print(f"Info:  {info}")
    print("=" * 50)

    if result:
        user_line = username if username and username != "unknown" else "未知用户"
        detail_parts = []
        if info.get("credits"):
            detail_parts.append(f"积分: {info['credits']}")
        if info.get("coins"):
            detail_parts.append(f"恩山币: {info['coins']}")
        if info.get("group"):
            detail_parts.append(f"用户组: {info['group']}")

        summary = (
            f"✅ 恩山登录成功\n\n"
            f"登录时间: {now_str}\n"
            f"重试次数：{RETRY_COUNT}次\n"
            f"备注: 来自GitHub\n\n"
            f"账号: {user_line}\n"
            f"✅ {message}"
        )
        if detail_parts:
            summary += f"\n📊 {' | '.join(detail_parts)}"
        push_success(summary)
    else:
        summary = (
            f"❌ 恩山登录失败\n\n"
            f"登录时间: {now_str}\n"
            f"重试次数：{RETRY_COUNT}次\n"
            f"备注: 来自GitHub\n\n"
            f"原因: {message}\n"
            f"URL: {BASE_URL}/forum.php"
        )
        if IS_FINAL_ATTEMPT:
            push_failure(summary)
        else:
            logger.info(
                f"本次每日登录失败（当前重试次数：{RETRY_COUNT}次），暂不推送失败通知，交由下一个独立 Job 换 IP 重试"
            )


def main() -> None:
    print("=" * 50)
    print("right-forum daily auto login")
    print(f"URL: {BASE_URL}/forum.php")
    print(f"RETRY_COUNT: {RETRY_COUNT}")
    print("=" * 50)

    cookie_str = os.environ.get("COOKIE_RIGHT_FORUM", "").strip()
    if not cookie_str:
        notify(False, "COOKIE_RIGHT_FORUM 环境变量未设置")
        sys.exit(1)

    session = build_session(cookie_str)
    if not len(session.cookies):
        notify(False, "COOKIE_RIGHT_FORUM 格式无效，未解析出 Cookie")
        sys.exit(1)

    ok, msg, username, info = perform_daily_login(session)
    notify(ok, msg, username, info)
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
