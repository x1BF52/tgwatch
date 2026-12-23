from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from . import __version__

DEFAULT_USER_AGENT = f"tgwatch/{__version__}"
DEFAULT_WEBHOOK_TIMEOUT = 20
MAX_HTTP_RESPONSE_BYTES = 64 * 1024
MAX_RETRY_AFTER_SEC = 10

_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_RESERVED_WEBHOOK_HEADERS = {
    "host",
    "content-length",
    "transfer-encoding",
    "connection",
    "te",
    "upgrade",
    "proxy-authorization",
}


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """禁止任何 3xx 重定向，避免凭据泄露或 SSRF 跳转。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"redirect blocked ({code})",
            headers,
            fp,
        )


def _direct_opener() -> urllib.request.OpenerDirector:
    """构造强制直连（忽略 HTTP_PROXY/HTTPS_PROXY）且禁用重定向的 opener。"""
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirectHandler(),
    )


def validate_webhook_url(url: str) -> tuple[bool, str]:
    raw = (url or "").strip()
    if not raw:
        return False, "Webhook URL 不能为空"
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        return False, "Webhook URL 不能包含空白或控制字符"
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError as exc:
        return False, f"Webhook URL 格式无效: {exc}"
    if parsed.scheme.lower() not in ("http", "https"):
        return False, "Webhook URL 仅支持 http 或 https"
    if not parsed.hostname:
        return False, "Webhook URL 缺少主机名"
    if parsed.username is not None or parsed.password is not None:
        return False, "Webhook URL 不允许包含 userinfo"
    try:
        _ = parsed.port
    except ValueError:
        return False, "Webhook URL 端口无效"
    return True, ""


def validate_webhook_headers(raw_headers: Any) -> tuple[dict[str, str], str]:
    if raw_headers is None or raw_headers == "":
        return {}, ""
    if isinstance(raw_headers, str):
        try:
            parsed = json.loads(raw_headers)
        except Exception as exc:
            return {}, f"headers JSON 解析失败: {exc}"
    elif isinstance(raw_headers, dict):
        parsed = raw_headers
    else:
        return {}, "headers 必须是 JSON 对象"

    if not isinstance(parsed, dict):
        return {}, "headers 必须是 JSON 对象"

    cleaned: dict[str, str] = {}
    for k, v in parsed.items():
        name = str(k).strip()
        if not name or not _HEADER_NAME_RE.match(name):
            return {}, f"非法 HTTP 头名称: {name!r}"
        if name.lower() in _RESERVED_WEBHOOK_HEADERS:
            return {}, f"不允许覆盖保留请求头: {name}"
        val = str(v)
        if not val.strip():
            return {}, f"请求头 {name} 值不能为空"
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in val):
            return {}, f"请求头 {name} 包含非法控制字符"
        if val != val.strip():
            return {}, f"请求头 {name} 首尾不能包含空白"
        cleaned[name] = val
    return cleaned, ""


def check_webhook_auth_conflicts(
    url: str,
    bearer_token: str,
    headers: dict[str, str] | None = None,
) -> str:
    """
    校验 qqbot-push 鉴权互斥约束：
    1. /hook/<url_token> 不能同时携带 Authorization 或 X-Push-Token；
    2. Authorization（含 bearer_token）与 X-Push-Token 不能同时出现。
    """
    hdrs = headers or {}
    lower_keys = {k.lower(): str(v).strip() for k, v in hdrs.items()}
    has_bearer = bool((bearer_token or "").strip()) or bool(lower_keys.get("authorization"))
    has_x_token = bool(lower_keys.get("x-push-token"))

    if has_bearer and has_x_token:
        return "不能同时配置 Bearer/Authorization 与 X-Push-Token（qqbot-push 会返回 401）"

    try:
        path = urllib.parse.urlsplit((url or "").strip()).path or ""
    except ValueError:
        path = ""
    if path.startswith("/hook/") and (has_bearer or has_x_token):
        return "检测到 /hook/<url_token> 路径同时配置了鉴权头（qqbot-push 会返回 401），请清空 bearer_token 与鉴权请求头"
    return ""


# 保持向后兼容的函数别名
check_webhook_hook_conflict = check_webhook_auth_conflicts


def _read_body_limited(resp: Any, limit: int = MAX_HTTP_RESPONSE_BYTES) -> tuple[bytes, bool]:
    data = resp.read(limit + 1)
    if len(data) > limit:
        return data[:limit], True
    return data, False


def _short_err(msg: str, limit: int = 200) -> str:
    cleaned = " ".join(str(msg).split())
    return cleaned[:limit]


def _parse_retry_after(headers: Any) -> float:
    if headers is None:
        return 2.0
    raw = headers.get("Retry-After")
    if not raw:
        return 2.0
    try:
        val = float(str(raw).strip())
        return max(1.0, min(val, float(MAX_RETRY_AFTER_SEC)))
    except ValueError:
        return 2.0


def send_webhook(
    url: str,
    title: str,
    body: str,
    event: str = "rule_match",
    bearer_token: str = "",
    headers: dict[str, str] | None = None,
    timeout: int = DEFAULT_WEBHOOK_TIMEOUT,
    max_retries: int = 1,
    sleep_fn=time.sleep,
) -> dict[str, Any]:
    ok_url, url_err = validate_webhook_url(url)
    if not ok_url:
        return {"channel": "webhook", "ok": False, "error": _short_err(url_err), "status": 0, "request_id": ""}

    clean_headers, hdr_err = validate_webhook_headers(headers or {})
    if hdr_err:
        return {"channel": "webhook", "ok": False, "error": _short_err(hdr_err), "status": 0, "request_id": ""}

    conflict = check_webhook_auth_conflicts(url, bearer_token, clean_headers)
    if conflict:
        return {"channel": "webhook", "ok": False, "error": _short_err(conflict), "status": 0, "request_id": ""}

    req_headers: dict[str, str] = {
        "Content-Type": "application/json; charset=utf-8",
        "Accept": "application/json",
        "User-Agent": DEFAULT_USER_AGENT,
    }
    lower_map = {k.lower(): k for k in req_headers}
    for k, v in clean_headers.items():
        lk = k.lower()
        if lk in lower_map:
            req_headers.pop(lower_map[lk], None)
        req_headers[k] = v
        lower_map[lk] = k

    token = (bearer_token or "").strip()
    if token and "authorization" not in lower_map:
        req_headers["Authorization"] = f"Bearer {token}"

    payload = json.dumps(
        {"title": title, "body": body, "event": event},
        ensure_ascii=False,
    ).encode("utf-8")

    opener = _direct_opener()
    timeout_val = max(3, min(int(timeout or DEFAULT_WEBHOOK_TIMEOUT), 60))
    attempts = max(1, int(max_retries) + 1)

    last_error = "unknown error"
    last_status = 0
    last_req_id = ""
    for attempt in range(attempts):
        req = urllib.request.Request(
            url.strip(),
            data=payload,
            headers=req_headers,
            method="POST",
        )
        try:
            with opener.open(req, timeout=timeout_val) as resp:
                status = getattr(resp, "status", resp.getcode())
                last_status = int(status)
                last_req_id = str(resp.headers.get("X-Request-Id") or "").strip()
                raw_body, truncated = _read_body_limited(resp)
                if 200 <= status < 300:
                    ctype = str(resp.headers.get("Content-Type") or "").lower()
                    if "json" in ctype and raw_body and not truncated:
                        try:
                            parsed = json.loads(raw_body.decode("utf-8", errors="replace"))
                            if isinstance(parsed, dict) and parsed.get("ok") is False:
                                err_msg = parsed.get("error") or "webhook returned ok=false"
                                return {
                                    "channel": "webhook",
                                    "ok": False,
                                    "error": _short_err(err_msg),
                                    "status": last_status,
                                    "request_id": last_req_id,
                                }
                        except Exception as exc:
                            return {
                                "channel": "webhook",
                                "ok": False,
                                "error": _short_err(f"invalid json response: {exc}"),
                                "status": last_status,
                                "request_id": last_req_id,
                            }
                    return {
                        "channel": "webhook",
                        "ok": True,
                        "error": "",
                        "status": last_status,
                        "request_id": last_req_id,
                    }
                last_error = f"HTTP {status}"
        except urllib.error.HTTPError as exc:
            code = int(exc.code)
            last_status = code
            headers_exc = exc.headers
            last_req_id = str(headers_exc.get("X-Request-Id") or "").strip() if headers_exc else ""
            detail = ""
            try:
                raw_err, _ = _read_body_limited(exc, 4096)
                detail = raw_err.decode("utf-8", errors="replace").strip()
            except Exception:
                detail = str(exc.reason or "")
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
            last_error = f"HTTP {code}: {detail}" if detail else f"HTTP {code}"
            if code in (429, 503) and attempt + 1 < attempts:
                wait_sec = _parse_retry_after(headers_exc) if code == 429 else min(2.0 * (attempt + 1), 6.0)
                sleep_fn(wait_sec)
                continue
            return {
                "channel": "webhook",
                "ok": False,
                "error": _short_err(last_error),
                "status": last_status,
                "request_id": last_req_id,
            }
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = f"网络异常: {exc}"
            if attempt + 1 < attempts:
                sleep_fn(min(2.0 * (attempt + 1), 5.0))
                continue
            return {
                "channel": "webhook",
                "ok": False,
                "error": _short_err(last_error),
                "status": 0,
                "request_id": "",
            }
        except Exception as exc:
            return {
                "channel": "webhook",
                "ok": False,
                "error": _short_err(f"未知错误: {exc}"),
                "status": 0,
                "request_id": "",
            }

    return {
        "channel": "webhook",
        "ok": False,
        "error": _short_err(last_error),
        "status": last_status,
        "request_id": last_req_id,
    }


async def send_tg_saved(
    client: Any,
    text: str,
    target: str = "me",
) -> dict[str, Any]:
    """仅以纯文本（parse_mode=None）发送到 TG 收藏夹或指定私有目标，不转发原附件。"""
    from .tg_client import resolve_chat_entity

    dest = (target or "me").strip() or "me"
    try:
        entity = "me" if dest.lower() == "me" else await resolve_chat_entity(client, dest)
        await client.send_message(entity, text, link_preview=False, parse_mode=None)
        return {"channel": "tg_saved", "ok": True, "error": "", "flood_wait": 0}
    except Exception as exc:
        flood = 0
        if any(cls.__name__ == "FloodWaitError" for cls in type(exc).__mro__):
            secs = getattr(exc, "seconds", 30)
            flood = int(secs) if isinstance(secs, (int, float)) and secs > 0 else 30
        return {
            "channel": "tg_saved",
            "ok": False,
            "error": _short_err(f"{type(exc).__name__}: {exc}"),
            "flood_wait": flood,
        }
