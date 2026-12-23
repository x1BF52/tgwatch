from __future__ import annotations

import asyncio
import datetime
import os
import random
import signal
import sys
import time
from typing import Any

from . import EXIT_CONFIG_OR_SESSION_FATAL
from .config import (
    ConfigError,
    append_log,
    async_file_lock,
    load_config,
    load_state,
    save_state,
)
from .dedup import DedupStore, TokenBucketRateLimiter
from .matcher import (
    CompiledRule,
    MessageContext,
    build_message_link,
    compile_rules,
    extract_telethon_extras,
    format_webhook_payload,
    match_message,
)
from .notify import send_tg_saved, send_webhook
from .tg_client import create_client, fetch_dialogs_summary, format_user, harden_session_files

FATAL_SESSION_ERRORS = {
    "AuthKeyUnregisteredError",
    "AuthKeyDuplicatedError",
    "SessionRevokedError",
    "UserDeactivatedError",
    "UserDeactivatedBanError",
    "UnauthorizedError",
}


def _is_fatal_session_error(exc: BaseException) -> bool:
    return any(cls.__name__ in FATAL_SESSION_ERRORS for cls in type(exc).__mro__)


def _flood_wait_seconds(exc: BaseException) -> int | None:
    if any(cls.__name__ == "FloodWaitError" for cls in type(exc).__mro__):
        secs = getattr(exc, "seconds", None)
        if isinstance(secs, (int, float)) and secs > 0:
            return int(secs)
        return 30
    return None


def _log(level: str, msg: str) -> None:
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    stream = sys.stderr if level.lower() in ("error", "warn") else sys.stdout
    print(f"[{ts}] [{level.upper()}] {msg}", file=stream, flush=True)
    try:
        append_log(level, msg)
    except Exception:
        pass


async def _build_context_from_event(event: Any) -> MessageContext | None:
    msg = getattr(event, "message", None)
    if msg is None:
        return None
    # 跳过所有服务消息（入群/改名/置顶等）
    if getattr(msg, "action", None) is not None:
        return None

    # 先快速检查是否有可见正文/caption，纯无字媒体直接跳过
    text = str(getattr(msg, "message", "") or getattr(msg, "raw_text", "") or "")
    if not text.strip():
        return None

    # 硬性安全边界：彻底拦截私聊（User / 官方通知 777000），仅放行广播频道与群组/超级群
    if bool(getattr(event, "is_private", False)):
        return None

    chat = getattr(event, "chat", None)
    if chat is None:
        try:
            chat = await event.get_chat()
        except Exception:
            chat = None

    chat_type_name = type(chat).__name__ if chat is not None else ""
    if chat_type_name == "User":
        return None

    is_broadcast = bool(getattr(chat, "broadcast", False)) or bool(getattr(msg, "post", False))
    is_megagroup = bool(getattr(chat, "megagroup", False))
    is_basic_group = chat_type_name == "Chat" or bool(getattr(event, "is_group", False))
    if not (is_broadcast or is_megagroup or is_basic_group):
        return None

    raw_chat_id = int(getattr(event, "chat_id", None) or getattr(chat, "id", 0) or 0)
    if raw_chat_id < 0:
        chat_id = raw_chat_id
    elif raw_chat_id > 0 and (is_broadcast or is_megagroup):
        chat_id = int(f"-100{raw_chat_id}")
    elif raw_chat_id > 0 and is_basic_group:
        chat_id = -raw_chat_id
    else:
        return None

    chat_title = str(getattr(chat, "title", "") or getattr(chat, "username", "") or "").strip()
    chat_username = str(getattr(chat, "username", "") or "").strip()
    msg_id = int(getattr(msg, "id", 0) or 0)
    entity_urls, buttons = extract_telethon_extras(msg)

    return MessageContext(
        chat_id=chat_id,
        chat_title=chat_title,
        chat_username=chat_username,
        msg_id=msg_id,
        text=text,
        is_channel_or_group=True,
        grouped_id=getattr(msg, "grouped_id", None),
        entity_urls=entity_urls,
        buttons=buttons,
        message_link=build_message_link(chat_id, chat_username, msg_id),
    )


class WatcherService:
    def __init__(self, cfg: dict[str, Any]) -> None:
        self.cfg = cfg
        rt = cfg.get("runtime") or {}
        self.compiled_rules: list[CompiledRule] = compile_rules(cfg.get("rules") or [])
        self.dedup = DedupStore(
            window_sec=int(rt.get("dedup_window_sec", 3600)),
            max_entries=int(rt.get("dedup_max_entries", 2000)),
        )
        self.rate_limiter = TokenBucketRateLimiter(
            per_minute=int(rt.get("webhook_rate_per_min", 6)),
            burst=int(rt.get("webhook_burst", 2)),
        )
        self.max_in_flight = int(rt.get("max_in_flight", 16))

        try:
            self.dedup.load_from_state(load_state())
        except Exception as exc:
            _log("warn", f"加载历史状态失败，将从空白状态启动: {exc}")

        self.stop_event = asyncio.Event()
        self.webhook_sem = asyncio.Semaphore(4)
        self.tg_saved_lock = asyncio.Lock()
        self._last_tg_send_at = 0.0
        self._tg_flood_until = 0.0
        self.in_flight: set[asyncio.Task[Any]] = set()
        self._client: Any = None
        self._alert_sent = False

    def _track_task(self, coro) -> bool:
        if len(self.in_flight) >= self.max_in_flight:
            coro.close()
            return False
        task = asyncio.create_task(coro)
        self.in_flight.add(task)

        def _done(t: asyncio.Task[Any]) -> None:
            self.in_flight.discard(t)
            if t.cancelled():
                return
            try:
                exc = t.exception()
            except Exception:
                return
            if exc is not None:
                _log("error", f"后台任务未捕获异常: {type(exc).__name__}: {exc}")

        task.add_done_callback(_done)
        return True

    def reload_config(self) -> None:
        try:
            new_cfg = load_config(allow_missing=False)
            new_compiled = compile_rules(new_cfg.get("rules") or [])
            rt = new_cfg.get("runtime") or {}
            new_win = int(rt.get("dedup_window_sec", 3600))
            new_max = int(rt.get("dedup_max_entries", 2000))
            new_rate = int(rt.get("webhook_rate_per_min", 6))
            new_burst = int(rt.get("webhook_burst", 2))
            new_in_flight = int(rt.get("max_in_flight", 16))
        except Exception as exc:
            _log("error", f"热重载配置失败，继续沿用旧配置: {exc}")
            return
        old_tg = self.cfg.get("telegram")
        old_proxy = self.cfg.get("proxy")
        self.cfg = new_cfg
        self.compiled_rules = new_compiled
        self.dedup.update_limits(window_sec=new_win, max_entries=new_max)
        self.rate_limiter.update(per_minute=new_rate, burst=new_burst)
        self.max_in_flight = new_in_flight
        _log("info", f"已热重载配置，当前启用规则 {len(self.compiled_rules)} 条")
        if new_cfg.get("telegram") != old_tg or new_cfg.get("proxy") != old_proxy:
            _log("warn", "检测到 Telegram 账号或代理配置变化，请重启服务使其立即生效")

    async def refresh_chats_cache(self) -> None:
        client = self._client
        if client is None:
            return
        try:
            chats = await fetch_dialogs_summary(client, limit=300)
            _log("info", f"已刷新本地广播频道缓存（共 {len(chats)} 个）")
        except Exception as exc:
            _log("warn", f"刷新频道缓存失败: {exc}")

    async def _send_fatal_alert(self, reason: str) -> None:
        if self._alert_sent:
            return
        wh = (self.cfg.get("notify") or {}).get("webhook") or {}
        if not wh.get("enabled") or not wh.get("url"):
            return
        self._alert_sent = True
        try:
            await asyncio.to_thread(
                send_webhook,
                url=wh["url"],
                title="[tgwatch] 监听服务异常停机",
                body=f"常驻监听服务检测到不可自动恢复的错误，已主动停止。\n\n原因: {reason}\n处理: 请检查配置或运行 tgwatch login 后重启服务。",
                event="service_alert",
                bearer_token=wh.get("bearer_token", ""),
                headers=wh.get("headers") or {},
                timeout=int(wh.get("timeout", 20)),
                max_retries=0,
            )
        except Exception:
            pass

    async def _deliver_webhook(
        self,
        rule: dict[str, Any],
        reason: str,
        ctx: MessageContext,
        token,
    ) -> None:
        wh = (self.cfg.get("notify") or {}).get("webhook") or {}
        if not wh.get("enabled") or not (wh.get("url") or "").strip():
            self.dedup.abort(token)
            _log("warn", f"规则 [{rule['name']}] 命中但全局 Webhook 未启用或无 URL，已跳过")
            return

        if not self.rate_limiter.allow():
            self.dedup.abort(token, rate_limited=True)
            _log(
                "warn",
                f"出口速率超限，已跳过推送 [webhook] rule={rule['id']} chat={ctx.chat_id} msg={ctx.msg_id}",
            )
            return

        try:
            payload = format_webhook_payload(
                ctx,
                rule,
                max_chars=int(wh.get("max_chars", 3800)),
                include_source_link=bool(wh.get("include_source_link", False)),
            )
            async with self.webhook_sem:
                res = await asyncio.to_thread(
                    send_webhook,
                    url=wh["url"],
                    title=payload["title"],
                    body=payload["body"],
                    event=payload["event"],
                    bearer_token=wh.get("bearer_token", ""),
                    headers=wh.get("headers") or {},
                    timeout=int(wh.get("timeout", 20)),
                    max_retries=1,
                )
            if res["ok"]:
                self.dedup.commit(token)
                req_part = f" req_id={res['request_id']}" if res.get("request_id") else ""
                _log(
                    "info",
                    f"推送成功 [webhook] rule={rule['id']}({rule['name']}) chat={ctx.chat_id} msg={ctx.msg_id} ({reason}){req_part}",
                )
            else:
                self.dedup.abort(token)
                req_part = f" req_id={res['request_id']}" if res.get("request_id") else ""
                _log(
                    "error",
                    f"推送失败 [webhook] rule={rule['id']} chat={ctx.chat_id} msg={ctx.msg_id} status={res.get('status', 0)}{req_part}: {res['error']}",
                )
        except Exception as exc:
            self.dedup.abort(token)
            _log("error", f"推送异常 [webhook] rule={rule['id']} chat={ctx.chat_id} msg={ctx.msg_id}: {type(exc).__name__}: {exc}")

    async def _deliver_tg_saved(
        self,
        rule: dict[str, Any],
        reason: str,
        ctx: MessageContext,
        token,
    ) -> None:
        tg_cfg = (self.cfg.get("notify") or {}).get("tg_saved") or {}
        if not tg_cfg.get("enabled"):
            self.dedup.abort(token)
            return
        client = self._client
        if client is None:
            self.dedup.abort(token)
            return
        try:
            wh = (self.cfg.get("notify") or {}).get("webhook") or {}
            payload = format_webhook_payload(
                ctx,
                rule,
                max_chars=int(wh.get("max_chars", 3800)),
                include_source_link=True,
            )
            text = f"{payload['title']}\n\n{payload['body']}"
            target = str(tg_cfg.get("target") or "me")

            async with self.tg_saved_lock:
                now_m = time.monotonic()
                if now_m < self._tg_flood_until:
                    self.dedup.abort(token, rate_limited=True)
                    _log("warn", f"TG 处于 FloodWait 冷却中，跳过转发 rule={rule['id']} msg={ctx.msg_id}")
                    return
                gap = now_m - self._last_tg_send_at
                if gap < 1.5:
                    await asyncio.sleep(1.5 - gap)
                res = await send_tg_saved(client, text=text, target=target)
                self._last_tg_send_at = time.monotonic()
                if res.get("flood_wait"):
                    self._tg_flood_until = time.monotonic() + float(res["flood_wait"]) + 2.0

            if res["ok"]:
                self.dedup.commit(token)
                _log("info", f"转发成功 [tg_saved->{target}] rule={rule['id']} chat={ctx.chat_id} msg={ctx.msg_id} ({reason})")
            else:
                self.dedup.abort(token)
                _log("error", f"转发失败 [tg_saved->{target}] rule={rule['id']} msg={ctx.msg_id}: {res['error']}")
        except Exception as exc:
            self.dedup.abort(token)
            _log("error", f"转发异常 [tg_saved] rule={rule['id']} msg={ctx.msg_id}: {type(exc).__name__}: {exc}")

    async def handle_event(self, event: Any) -> None:
        if self.stop_event.is_set() or not self.compiled_rules:
            return
        try:
            ctx = await _build_context_from_event(event)
            if ctx is None:
                return
            matches = match_message(ctx, self.compiled_rules)
            if not matches:
                return

            notify_cfg = self.cfg.get("notify") or {}
            wh_enabled = bool((notify_cfg.get("webhook") or {}).get("enabled"))
            tg_enabled = bool((notify_cfg.get("tg_saved") or {}).get("enabled"))

            for m in matches:
                rule = m.rule
                for act in rule.get("actions") or []:
                    if act == "webhook" and not wh_enabled:
                        continue
                    if act == "tg_saved" and not tg_enabled:
                        continue
                    token, skip_reason = self.dedup.try_begin(act, rule, ctx)
                    if token is None:
                        _log("info", f"跳过推送 [{act}] rule={rule['id']} chat={ctx.chat_id} msg={ctx.msg_id} ({skip_reason})")
                        continue
                    coro = (
                        self._deliver_webhook(rule, m.reason, ctx, token)
                        if act == "webhook"
                        else self._deliver_tg_saved(rule, m.reason, ctx, token)
                    )
                    if not self._track_task(coro):
                        self.dedup.abort(token, rate_limited=True)
                        _log("warn", f"在途任务已达上限({self.max_in_flight})，丢弃推送 [{act}] rule={rule['id']} msg={ctx.msg_id}")
        except Exception as exc:
            _log("error", f"处理消息事件异常: {type(exc).__name__}: {exc}")

    async def _periodic_state_flush(self) -> None:
        while not self.stop_event.is_set():
            try:
                await asyncio.wait_for(self.stop_event.wait(), timeout=60.0)
                break
            except asyncio.TimeoutError:
                pass
            if self.dedup.dirty:
                try:
                    save_state(self.dedup.to_state_dict())
                    self.dedup.mark_saved()
                except Exception as exc:
                    _log("warn", f"状态定期写盘失败: {exc}")

    async def _drain_in_flight(self, timeout: float = 10.0) -> None:
        if not self.in_flight:
            return
        _log("info", f"等待 {len(self.in_flight)} 个在途任务排空...")
        _, pending = await asyncio.wait(list(self.in_flight), timeout=timeout)
        if pending:
            _log("warn", f"{len(pending)} 个在途任务超时未完成，正在取消...")
            for t in pending:
                t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    async def _sleep_cancelable(self, seconds: float) -> None:
        if seconds <= 0:
            return
        try:
            await asyncio.wait_for(self.stop_event.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    async def run(self) -> int:
        from telethon import events

        loop = asyncio.get_running_loop()

        def _on_stop() -> None:
            _log("info", "收到退出信号，准备优雅停止...")
            self.stop_event.set()

        def _on_reload() -> None:
            _log("info", "收到 SIGHUP，开始热重载配置...")
            self.reload_config()

        def _on_refresh_chats() -> None:
            _log("info", "收到 SIGUSR1，开始后台刷新频道缓存...")
            self._track_task(self.refresh_chats_cache())

        for sig, fn in (
            (signal.SIGTERM, _on_stop),
            (signal.SIGINT, _on_stop),
            (signal.SIGHUP, _on_reload),
            (signal.SIGUSR1, _on_refresh_chats),
        ):
            try:
                loop.add_signal_handler(sig, fn)
            except (NotImplementedError, RuntimeError):
                pass

        flush_task = asyncio.create_task(self._periodic_state_flush())
        backoff = float((self.cfg.get("runtime") or {}).get("reconnect_min_sec", 3) or 3)
        exit_code = 0

        try:
            while not self.stop_event.is_set():
                rt = self.cfg.get("runtime") or {}
                min_delay = max(1.0, float(rt.get("reconnect_min_sec", 3) or 3))
                max_delay = max(min_delay, float(rt.get("reconnect_max_sec", 60) or 60))
                connected_at = 0.0
                client = None
                try:
                    try:
                        client = create_client(self.cfg)
                    except ValueError as cfg_exc:
                        _log("error", f"Telegram 账号或代理配置不完整，停止启动: {cfg_exc}")
                        exit_code = EXIT_CONFIG_OR_SESSION_FATAL
                        self.stop_event.set()
                        break

                    self._client = client

                    # 连接前先注册事件处理器，彻底消除启动接收空窗
                    async def _on_new(ev) -> None:
                        await self.handle_event(ev)

                    client.add_event_handler(_on_new, events.NewMessage())

                    _log("info", "正在连接 Telegram...")
                    await client.connect()
                    harden_session_files()

                    if not await client.is_user_authorized():
                        msg = "当前会话未登录或已失效，请先运行 tgwatch login"
                        _log("error", msg)
                        await self._send_fatal_alert(msg)
                        exit_code = EXIT_CONFIG_OR_SESSION_FATAL
                        self.stop_event.set()
                        break

                    me = await client.get_me()
                    _log("info", f"已登录 Telegram: {format_user(me)}，启用规则 {len(self.compiled_rules)} 条")
                    connected_at = time.monotonic()

                    # 异步后台刷新本地频道缓存，不阻塞消息监听
                    self._track_task(self.refresh_chats_cache())

                    disconn_task = asyncio.create_task(client.run_until_disconnected())
                    stop_task = asyncio.create_task(self.stop_event.wait())
                    done, pending = await asyncio.wait(
                        {disconn_task, stop_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for p in pending:
                        p.cancel()
                        try:
                            await p
                        except asyncio.CancelledError:
                            pass
                    if disconn_task in done:
                        exc = disconn_task.exception()
                        if exc is not None:
                            raise exc
                        if not self.stop_event.is_set():
                            raise ConnectionError("Telegram 连接已断开")

                except Exception as exc:
                    if _is_fatal_session_error(exc):
                        reason = f"{type(exc).__name__}: {exc}"
                        _log("error", f"致命会话错误，停止重连: {reason}")
                        await self._send_fatal_alert(reason)
                        exit_code = EXIT_CONFIG_OR_SESSION_FATAL
                        self.stop_event.set()
                        break

                    flood_sec = _flood_wait_seconds(exc)
                    if flood_sec is not None:
                        wait_s = flood_sec + random.uniform(1.0, 3.0)
                        _log("warn", f"触发 Telegram 限流（FloodWait），休眠 {wait_s:.1f}s 后重试")
                        await self._sleep_cancelable(wait_s)
                        continue

                    if connected_at and (time.monotonic() - connected_at) > 60:
                        backoff = min_delay
                    jitter = random.uniform(0.0, min(3.0, backoff * 0.25))
                    wait_s = min(max_delay, backoff) + jitter
                    _log("warn", f"连接中断 ({type(exc).__name__}: {exc})，{wait_s:.1f}s 后重连...")
                    await self._sleep_cancelable(wait_s)
                    backoff = min(max_delay, backoff * 2.0)
                finally:
                    if self.stop_event.is_set():
                        await self._drain_in_flight(timeout=10.0)
                    self._client = None
                    if client is not None:
                        try:
                            await client.disconnect()
                        except Exception:
                            pass
                        harden_session_files()
        finally:
            self.stop_event.set()
            flush_task.cancel()
            try:
                await flush_task
            except asyncio.CancelledError:
                pass
            await self._drain_in_flight(timeout=5.0)
            try:
                save_state(self.dedup.to_state_dict())
                self.dedup.mark_saved()
            except Exception as exc:
                _log("warn", f"退出写盘状态失败: {exc}")
            _log("info", f"tgwatch 监听服务已停止（exit={exit_code}）")

        return exit_code


async def run_watcher() -> int:
    for sig in (signal.SIGHUP, signal.SIGUSR1):
        try:
            signal.signal(sig, signal.SIG_IGN)
        except (AttributeError, OSError, ValueError):
            pass

    try:
        cfg = load_config(allow_missing=False)
    except ConfigError as exc:
        _log("error", f"配置错误，停止启动（不再自动重试）: {exc}")
        return EXIT_CONFIG_OR_SESSION_FATAL

    old_umask = os.umask(0o077)
    try:
        async with async_file_lock("session.lock", non_blocking=True, write_pid=True) as acquired:
            if not acquired:
                _log("error", "已有另一个 tgwatch 实例正在运行（session.lock 被占用），已拒绝重复启动")
                return EXIT_CONFIG_OR_SESSION_FATAL
            service = WatcherService(cfg)
            return await service.run()
    finally:
        os.umask(old_umask)
