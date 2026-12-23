from __future__ import annotations

import os
import re
from contextlib import asynccontextmanager
from typing import Any

from . import ui
from .config import (
    async_file_lock,
    ensure_data_dir,
    harden_file,
    save_chats_cache,
    session_base_path,
    session_related_paths,
)


def _load_telethon():
    try:
        from telethon import TelegramClient
    except ImportError as exc:
        raise RuntimeError("缺少 telethon 依赖，请运行: pip install -r requirements.txt") from exc
    return TelegramClient


def _load_proxy_type():
    try:
        from python_socks import ProxyType
    except ImportError as exc:
        raise RuntimeError("缺少 python-socks 依赖，请运行: pip install -r requirements.txt") from exc
    return ProxyType


def build_proxy_arg(proxy_cfg: dict[str, Any] | None):
    """构造仅用于 Telethon 的代理参数元组；未启用返回 None。"""
    if not isinstance(proxy_cfg, dict) or not proxy_cfg.get("enabled"):
        return None
    host = str(proxy_cfg.get("host") or "").strip()
    if not host:
        raise ValueError("已启用代理，但代理地址（host）不能为空")

    raw_port = proxy_cfg.get("port", 1080)
    if isinstance(raw_port, bool) or isinstance(raw_port, float):
        raise ValueError(f"无效的代理端口: {raw_port!r}")
    try:
        port = int(raw_port)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"无效的代理端口: {raw_port!r}") from exc
    if port < 1 or port > 65535:
        raise ValueError(f"代理端口必须在 1~65535 之间，收到: {port}")

    scheme = str(proxy_cfg.get("scheme") or "socks5").strip().lower()
    ProxyType = _load_proxy_type()
    scheme_map = {
        "socks5": ProxyType.SOCKS5,
        "socks4": ProxyType.SOCKS4,
        "http": ProxyType.HTTP,
    }
    if scheme not in scheme_map:
        raise ValueError(f"不支持的代理协议: {scheme!r}（可选: socks5 / socks4 / http）")

    username = str(proxy_cfg.get("username") or "").strip() or None
    password = str(proxy_cfg.get("password") or "") or None
    return (scheme_map[scheme], host, port, True, username, password)


def harden_session_files() -> None:
    for p in session_related_paths():
        harden_file(p, 0o600)


def session_exists() -> bool:
    return session_related_paths()[0].exists()


def create_client(cfg: dict[str, Any]):
    tg = cfg.get("telegram") or {}
    try:
        api_id = int(tg.get("api_id") or 0)
    except (TypeError, ValueError) as exc:
        raise ValueError("telegram.api_id 必须为正整数") from exc
    api_hash = str(tg.get("api_hash") or "").strip()
    if api_id <= 0 or not api_hash:
        raise ValueError("请先配置有效的 Telegram api_id 和 api_hash")

    proxy = build_proxy_arg(cfg.get("proxy"))
    TelegramClient = _load_telethon()
    ensure_data_dir()
    old_umask = os.umask(0o077)
    try:
        client = TelegramClient(
            str(session_base_path()),
            api_id,
            api_hash,
            proxy=proxy,
        )
    finally:
        os.umask(old_umask)
        harden_session_files()
    return client


def format_user(me: Any) -> str:
    first = str(getattr(me, "first_name", "") or "").strip()
    last = str(getattr(me, "last_name", "") or "").strip()
    name = " ".join(p for p in (first, last) if p) or "Unknown"
    username = getattr(me, "username", None)
    if username:
        return f"{name} (@{username})"
    uid = getattr(me, "id", "")
    return f"{name} ({uid})"


@asynccontextmanager
async def open_client(cfg: dict[str, Any], non_blocking: bool = True):
    """获取 session.lock 后连接 Telethon 客户端，全程以 umask 077 保护附属文件权限。"""
    async with async_file_lock("session.lock", non_blocking=non_blocking) as acquired:
        if not acquired:
            raise RuntimeError("Session 正在被常驻监听服务占用，请先停止服务（tgwatch service stop）后再执行此操作")
        old_umask = os.umask(0o077)
        client = None
        try:
            client = create_client(cfg)
            await client.connect()
            harden_session_files()
            yield client
        finally:
            try:
                if client is not None:
                    await client.disconnect()
            finally:
                os.umask(old_umask)
                harden_session_files()


def _is_password_needed_error(exc: Exception) -> bool:
    return any(cls.__name__ == "SessionPasswordNeededError" for cls in type(exc).__mro__)


async def login_interactive(cfg: dict[str, Any]) -> str:
    phone = str((cfg.get("telegram") or {}).get("phone") or "").strip()
    async with open_client(cfg, non_blocking=True) as client:
        if await client.is_user_authorized():
            me = await client.get_me()
            return format_user(me)
        if not phone:
            phone = ui.ask("请输入手机号（含国际区号，如 +8613800138000）")
        if not phone:
            raise RuntimeError("手机号不能为空")

        ui.info("正在请求 Telegram 登录验证码...")
        await client.send_code_request(phone)
        code = ui.ask("请输入收到的验证码")
        if not code:
            raise RuntimeError("验证码不能为空")
        try:
            await client.sign_in(phone=phone, code=code)
        except Exception as exc:
            if not _is_password_needed_error(exc):
                raise
            pwd = ui.ask_secret("检测到两步验证，请输入 2FA 密码")
            if not pwd:
                raise RuntimeError("2FA 密码不能为空")
            await client.sign_in(password=pwd)

        me = await client.get_me()
        harden_session_files()
        return format_user(me)


async def logout(cfg: dict[str, Any], local_only: bool = False) -> dict[str, Any]:
    result = {
        "remote_ok": False,
        "remote_error": "",
        "local_removed": [],
        "local_error": "",
    }
    async with async_file_lock("session.lock", non_blocking=True) as acquired:
        if not acquired:
            raise RuntimeError("Session 正在被常驻监听服务占用，请先停止服务后再退出登录")
        if not local_only:
            old_umask = os.umask(0o077)
            client = None
            try:
                client = create_client(cfg)
                await client.connect()
                harden_session_files()
                if await client.is_user_authorized():
                    ok_remote = await client.log_out()
                    result["remote_ok"] = bool(ok_remote)
                    if not ok_remote:
                        result["remote_error"] = "远端登出未返回确认"
                else:
                    result["remote_ok"] = True
            except Exception as exc:
                result["remote_error"] = f"{type(exc).__name__}: {exc}"
            finally:
                try:
                    if client is not None:
                        await client.disconnect()
                except Exception:
                    pass
                os.umask(old_umask)

        removed: list[str] = []
        errors: list[str] = []
        for p in session_related_paths():
            if p.exists():
                try:
                    p.unlink()
                    removed.append(p.name)
                except OSError as exc:
                    errors.append(f"{p.name}: {exc}")
        result["local_removed"] = removed
        result["local_error"] = "; ".join(errors)
    return result


async def fetch_dialogs_summary(client: Any, limit: int = 300) -> list[dict[str, Any]]:
    """拉取已加入的频道和群组摘要（排除私聊）并写入本地缓存 chats_cache.json。"""
    chats: list[dict[str, Any]] = []
    async for dialog in client.iter_dialogs(limit=limit):
        entity = dialog.entity
        is_channel = bool(getattr(dialog, "is_channel", False))
        is_group = bool(getattr(dialog, "is_group", False))
        if not (is_channel or is_group):
            continue
        chat_type = "channel" if bool(getattr(entity, "broadcast", False)) else "group"
        chats.append(
            {
                "id": int(dialog.id),
                "title": str(dialog.name or ""),
                "username": str(getattr(entity, "username", "") or ""),
                "type": chat_type,
            }
        )
    save_chats_cache(chats)
    return chats


async def resolve_chat_entity(client: Any, chat_ref: str | int):
    target: str | int = chat_ref
    if isinstance(chat_ref, str) and re.fullmatch(r"-?\d+", chat_ref.strip()):
        target = int(chat_ref.strip())
    try:
        return await client.get_input_entity(target)
    except Exception:
        await client.get_dialogs(limit=200)
        try:
            return await client.get_input_entity(target)
        except Exception:
            return await client.get_entity(target)
