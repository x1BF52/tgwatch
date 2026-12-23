from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
from typing import Any

from . import __version__, ui
from .config import (
    ConfigError,
    app_log_path,
    build_install_command,
    find_rule,
    get_data_dir,
    is_lock_held,
    load_chats_cache,
    load_config,
    load_state,
    normalize_rule,
    redact_config,
    update_config,
)
from .doctor import run_doctor
from .menu import print_rules, run_menu, run_rule_test
from .notify import send_webhook
from .service import (
    get_service_status,
    install_service,
    is_service_active,
    service_action,
    show_journal_logs,
    signal_service_refresh_chats,
    uninstall_service,
)
from .tg_client import fetch_dialogs_summary, login_interactive, logout, open_client, session_exists
from .watcher import run_watcher


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tgwatch",
        description="轻量级 Telegram 广播频道实时监听与转发工具",
    )
    parser.add_argument("-v", "--version", action="version", version=f"tgwatch {__version__}")

    sub = parser.add_subparsers(dest="command")

    sub.add_parser("login", help="交互登录 Telegram 个人号")
    p_logout = sub.add_parser("logout", help="退出 Telegram 登录")
    p_logout.add_argument("--local-only", action="store_true", help="仅删除本地 Session 文件")

    p_chats = sub.add_parser("chats", help="列出已加入的广播频道")
    p_chats.add_argument("--refresh", action="store_true", help="刷新本地频道缓存")
    p_chats.add_argument("--limit", type=int, default=300, help="最多拉取数量")
    p_chats.add_argument("--json", action="store_true", help="输出 JSON 格式")

    p_rules = sub.add_parser("rules", aliases=["ls"], help="查看监控规则列表")
    p_rules.add_argument("--json", action="store_true", help="输出 JSON 格式")

    p_add = sub.add_parser("add", help="新增一条监控规则")
    p_add.add_argument("--name", required=True, help="规则名称")
    p_add.add_argument("--chat", dest="chats", action="append", required=True, help="广播频道 @用户名、-100... ID 或 t.me 链接")
    p_add.add_argument("--keyword", dest="keywords", action="append", default=[], help="关键词（可重复传入）")
    p_add.add_argument("--keywords-mode", choices=["any", "all"], default="any", help="多关键词匹配模式")
    p_add.add_argument("--match-mode", choices=["all", "any"], default="all", help="关键词与正则同时配置时的组合模式")
    p_add.add_argument("--regex", dest="regex", action="append", default=[], help="正则表达式（可重复传入）")
    p_add.add_argument("--exclude", dest="exclude", action="append", default=[], help="排除词（可重复传入）")
    p_add.add_argument("--match-hidden-urls", action="store_true", help="将隐藏链接与按钮纳入正则匹配")
    p_add.add_argument("--cooldown", type=int, default=0, help="冷却秒数（默认 0）")
    p_add.add_argument("--no-dedup-content", action="store_true", help="关闭内容指纹去重")
    p_add.add_argument("--dedup-cross-chat", action="store_true", help="开启跨频道重复内容去重")
    p_add.add_argument("--action", dest="actions", action="append", default=[], help="动作 webhook / tg_saved")

    p_rm = sub.add_parser("rm", help="删除指定规则")
    p_rm.add_argument("key", help="规则 ID、序号或名称")

    p_en = sub.add_parser("enable", help="启用指定规则")
    p_en.add_argument("key", help="规则 ID、序号或名称")

    p_dis = sub.add_parser("disable", help="停用指定规则")
    p_dis.add_argument("key", help="规则 ID、序号或名称")

    p_test = sub.add_parser("test-rule", help="离线测试规则匹配与截断效果")
    p_test.add_argument("key", help="规则 ID、序号、名称，或 all")
    p_test.add_argument("text", help="待测试的消息正文")
    p_test.add_argument("--chat", default="", help="模拟来源频道")

    p_notify = sub.add_parser("notify", help="推送测试")
    notify_sub = p_notify.add_subparsers(dest="notify_cmd")
    notify_sub.add_parser("test", help="发送 Webhook 测试消息")

    sub.add_parser("run", help="前台运行常驻监听服务")

    p_svc = sub.add_parser("service", help="管理 Debian systemd 服务")
    p_svc.add_argument(
        "action",
        choices=["install", "uninstall", "start", "stop", "restart", "reload", "status"],
        help="服务管理操作",
    )

    p_status = sub.add_parser("status", help="查看当前配置、服务与统计状态")
    p_status.add_argument("--json", action="store_true", help="输出脱敏 JSON 状态")

    p_log = sub.add_parser("log", help="查看运行日志")
    p_log.add_argument("--lines", "-n", type=int, default=50, help="显示行数")
    p_log.add_argument("-f", "--follow", action="store_true", help="持续跟踪日志")

    p_doc = sub.add_parser("doctor", help="环境与配置自检")
    p_doc.add_argument("--online", action="store_true", help="同时测试 Telegram 与 Webhook 连通性")

    sub.add_parser("update", help="更新 tgwatch")
    p_uninst = sub.add_parser("uninstall", help="卸载 tgwatch")
    p_uninst.add_argument("--yes", "-y", action="store_true", help="非交互确认")

    return parser


def _notify_reload_after_change() -> None:
    if is_service_active():
        ok_r, msg = service_action("reload")
        if ok_r:
            ui.info("已自动通知运行中服务热重载规则")
        else:
            ui.warn(f"自动热重载失败（{msg}），请手动执行: tgwatch service reload")
    elif is_lock_held("session.lock"):
        ui.warn("检测到前台监听进程正在运行，请向其发送 SIGHUP 或重启使其加载新规则")


def _cmd_chats(args: argparse.Namespace) -> int:
    cache = load_chats_cache()
    chats = cache.get("chats") or []
    if args.refresh or not chats:
        if is_lock_held("session.lock"):
            ok_sig, msg = signal_service_refresh_chats()
            if ok_sig:
                ui.info(msg)
                ui.info("缓存已触发后台刷新，稍后再次执行 tgwatch chats 查看")
                return 0
            ui.err(f"Session 被占用且无法通知服务刷新: {msg}")
            return 1
        cfg = load_config()

        async def _pull() -> list[dict[str, Any]]:
            async with open_client(cfg, non_blocking=True) as client:
                if not await client.is_user_authorized():
                    raise RuntimeError("尚未登录 Telegram，请先运行 tgwatch login")
                return await fetch_dialogs_summary(client, limit=args.limit)

        chats = asyncio.run(_pull())

    if args.json:
        print(json.dumps(chats, ensure_ascii=False, indent=2))
        return 0
    if not chats:
        ui.warn("未找到广播频道")
        return 0
    for i, item in enumerate(chats, 1):
        tag = "频道" if item.get("type") == "channel" else "群组"
        uname = f"@{item['username']}" if item.get("username") else "-"
        print(f"[{i:>2}] [{tag}] {item.get('title') or '(无标题)'} | {uname} | {item.get('id')}")
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    cfg = load_config()
    st = load_state()
    svc = get_service_status()
    summary = {
        "version": __version__,
        "data_dir": str(get_data_dir()),
        "has_local_session": session_exists(),
        "service": svc,
        "stats": st.get("stats") or {},
        "config": redact_config(cfg),
    }
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    ui.hr()
    print(f"版本     : v{__version__}")
    print(f"数据目录 : {summary['data_dir']}")
    print(f"本地会话 : {'存在 Session 文件（可用 doctor --online 校验）' if summary['has_local_session'] else '未登录'}")
    print(f"监听服务 : {svc['state']}" + (f" (PID {svc['pid']})" if svc["pid"] else ""))
    rules = cfg.get("rules") or []
    print(f"监控规则 : {sum(1 for r in rules if r.get('enabled', True))} 启用 / 共 {len(rules)} 条")
    stats = summary["stats"]
    print(
        f"累计统计 : 命中 {stats.get('matched', 0)}"
        f" | 推送成功 {stats.get('pushed_ok', 0)}"
        f" | 失败 {stats.get('pushed_err', 0)}"
        f" | 限流跳过 {stats.get('rate_limited', 0)}"
    )
    if stats.get("last_match_at"):
        print(f"最近命中 : {stats['last_match_at']}")
    ui.hr()
    return 0


def _cmd_log(args: argparse.Namespace) -> int:
    line_count = max(1, int(args.lines))
    svc = get_service_status()
    if svc["available"] and svc["installed"] and svc["owned"]:
        rc = show_journal_logs(lines=line_count, follow=args.follow)
        if rc == 0:
            return 0
    path = app_log_path()
    if not path.exists():
        ui.warn(f"日志文件不存在: {path}")
        return 1
    if args.follow:
        proc = subprocess.run(["tail", "-n", str(line_count), "-f", str(path)], check=False)
        return proc.returncode
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    for line in lines[-line_count:]:
        print(line)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        if not args.command:
            if sys.stdin.isatty() and sys.stdout.isatty():
                return run_menu()
            parser.print_help()
            return 2

        cmd = args.command
        if cmd == "login":
            cfg = load_config()
            user_str = asyncio.run(login_interactive(cfg))
            ui.ok(f"登录成功: {user_str}")
            return 0

        if cmd == "logout":
            res = asyncio.run(logout(load_config(), local_only=args.local_only))
            if res["remote_error"]:
                ui.warn(f"远端登出提示: {res['remote_error']}")
            if res["local_error"]:
                ui.err(f"本地清理失败: {res['local_error']}")
                return 1
            ui.ok("已退出登录")
            return 0

        if cmd == "chats":
            return _cmd_chats(args)

        if cmd in ("rules", "ls"):
            cfg = load_config()
            if args.json:
                print(json.dumps(redact_config(cfg).get("rules") or [], ensure_ascii=False, indent=2))
                return 0
            print_rules(cfg)
            return 0

        if cmd == "add":
            raw_rule = {
                "name": args.name,
                "enabled": True,
                "chats": args.chats,
                "keywords": args.keywords,
                "keywords_mode": args.keywords_mode,
                "match_mode": args.match_mode,
                "regex": args.regex,
                "exclude": args.exclude,
                "match_hidden_urls": args.match_hidden_urls,
                "dedup_content": not args.no_dedup_content,
                "dedup_cross_chat": args.dedup_cross_chat,
                "cooldown_sec": args.cooldown,
                "actions": args.actions or ["webhook"],
            }

            def _add(c: dict[str, Any]) -> None:
                existing_ids = {r["id"] for r in c.get("rules") or []}
                c.setdefault("rules", []).append(normalize_rule(raw_rule, existing_ids))

            saved = update_config(_add)
            created = saved["rules"][-1]
            ui.ok(f"已新增规则: {created['name']} ({created['id']})")
            _notify_reload_after_change()
            return 0

        if cmd == "rm":
            removed_rule: dict[str, Any] = {}

            def _rm(c: dict[str, Any]) -> None:
                found = find_rule(c, args.key)
                if not found:
                    raise ConfigError(f"未找到规则: {args.key}")
                idx, r = found
                removed_rule.update(r)
                c["rules"].pop(idx)

            update_config(_rm)
            ui.ok(f"已删除规则: {removed_rule['name']} ({removed_rule['id']})")
            _notify_reload_after_change()
            return 0

        if cmd in ("enable", "disable"):
            flag = cmd == "enable"
            target_rule: dict[str, Any] = {}

            def _set_enabled(c: dict[str, Any]) -> None:
                found = find_rule(c, args.key)
                if not found:
                    raise ConfigError(f"未找到规则: {args.key}")
                idx, r = found
                c["rules"][idx]["enabled"] = flag
                target_rule.update(r)

            update_config(_set_enabled)
            ui.ok(f"规则 [{target_rule['name']}] 已{'启用' if flag else '停用'}")
            _notify_reload_after_change()
            return 0

        if cmd == "test-rule":
            return run_rule_test(load_config(), args.key, args.text, chat_ref=args.chat)

        if cmd == "notify":
            if args.notify_cmd != "test":
                ui.err("用法: tgwatch notify test")
                return 2
            cfg = load_config()
            wh = (cfg.get("notify") or {}).get("webhook") or {}
            if not wh.get("enabled"):
                ui.err("全局 Webhook 推送已停用，请先启用后再测试")
                return 1
            if not wh.get("url"):
                ui.err("尚未配置 Webhook URL")
                return 1
            res = send_webhook(
                url=wh["url"],
                title="[tgwatch] 推送测试",
                body="这是一条来自 tgwatch notify test 的测试消息。",
                event="test",
                bearer_token=wh.get("bearer_token", ""),
                headers=wh.get("headers") or {},
                timeout=int(wh.get("timeout") or 20),
                max_retries=0,
            )
            if res["ok"]:
                ui.ok("Webhook 测试发送成功")
                return 0
            ui.err(f"Webhook 发送失败: {res['error']}")
            return 2

        if cmd == "run":
            return asyncio.run(run_watcher())

        if cmd == "service":
            act = args.action
            if act == "install":
                ok_i, msg = install_service(enable=True, start=True)
                (ui.ok if ok_i else ui.err)(msg)
                return 0 if ok_i else 1
            if act == "uninstall":
                ok_u, msg = uninstall_service()
                (ui.ok if ok_u else ui.err)(msg)
                return 0 if ok_u else 1
            ok_a, msg = service_action(act)
            if msg:
                (ui.ok if ok_a else ui.err)(msg)
            return 0 if ok_a else 1

        if cmd == "status":
            return _cmd_status(args)

        if cmd == "log":
            return _cmd_log(args)

        if cmd == "doctor":
            return asyncio.run(run_doctor(online=args.online))

        if cmd == "update":
            proc = subprocess.run(build_install_command("update"), check=False)
            return proc.returncode

        if cmd == "uninstall":
            proc = subprocess.run(build_install_command("uninstall", yes=args.yes), check=False)
            return proc.returncode

        parser.print_help()
        return 2
    except ui.UserCancelled:
        print()
        ui.warn("已取消")
        return 130
    except KeyboardInterrupt:
        print()
        return 130
    except ConfigError as exc:
        ui.err(str(exc))
        return 1
    except Exception as exc:
        ui.err(f"{exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
