from __future__ import annotations

import asyncio
import subprocess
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
    normalize_rule,
    update_config,
    validate_regex_patterns,
)
from .doctor import run_doctor
from .matcher import MessageContext, compile_rule, evaluate_rule, format_webhook_payload, utf16_len
from .notify import (
    check_webhook_auth_conflicts,
    send_webhook,
    validate_webhook_headers,
    validate_webhook_url,
)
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


def _print_header(cfg: dict[str, Any]) -> None:
    tg = cfg.get("telegram") or {}
    proxy = cfg.get("proxy") or {}
    wh = (cfg.get("notify") or {}).get("webhook") or {}
    tg_saved = (cfg.get("notify") or {}).get("tg_saved") or {}
    rt = cfg.get("runtime") or {}
    rules = cfg.get("rules") or []
    enabled_cnt = sum(1 for r in rules if r.get("enabled", True))
    svc = get_service_status()

    if session_exists() and int(tg.get("api_id") or 0) > 0:
        tg_status = ui.green("本地 Session 已就绪")
    elif int(tg.get("api_id") or 0) > 0:
        tg_status = ui.yellow("已填 API，未登录")
    else:
        tg_status = ui.yellow("未配置")

    if proxy.get("enabled"):
        proxy_status = ui.green(f"{proxy.get('scheme')}://{proxy.get('host')}:{proxy.get('port')}")
    else:
        proxy_status = ui.gray("未启用")

    notify_parts: list[str] = []
    if wh.get("enabled") and wh.get("url"):
        notify_parts.append(f"Webhook({rt.get('webhook_rate_per_min', 6)}/min)")
    if tg_saved.get("enabled"):
        notify_parts.append(f"TG纯文本({tg_saved.get('target') or 'me'})")
    notify_status = ui.green(" / ".join(notify_parts)) if notify_parts else ui.gray("未启用")

    if svc["active"] and svc["owned"]:
        svc_status = ui.green(f"运行中 (PID {svc['pid']})")
    elif svc["installed"] and svc["owned"]:
        svc_status = ui.yellow(f"未运行 ({svc['state']})")
    elif svc["installed"] and not svc["owned"]:
        svc_status = ui.yellow(f"已存在其他目录服务 ({svc['owner'] or '未知'})")
    elif svc["available"]:
        svc_status = ui.gray("未安装")
    else:
        svc_status = ui.gray("非 systemd 环境")

    ui.hr()
    print(ui.cyan(ui.bold("  tgwatch · Telegram 频道/群组监听与转发工具")))
    print(ui.gray(f"  版本 v{__version__} · 数据目录 {get_data_dir()}"))
    ui.hr()
    print(f"  TG 账号 : {tg_status}")
    print(f"  TG 代理 : {proxy_status}")
    print(f"  监控规则 : {ui.bold(str(enabled_cnt))} 启用 / 共 {len(rules)} 条")
    print(f"  推送渠道 : {notify_status}")
    print(f"  监听服务 : {svc_status}")
    ui.hr()


def print_rules(cfg: dict[str, Any]) -> None:
    rules = cfg.get("rules") or []
    if not rules:
        ui.warn("当前暂无监控规则")
        return
    for idx, r in enumerate(rules, 1):
        status = ui.green("启用") if r.get("enabled", True) else ui.gray("停用")
        print(f" [{idx}] {ui.bold(r['name'])} ({r['id']}) · {status}")
        chats_str = ", ".join(str(c) for c in (r.get("chats") or [])) or "未设置"
        print(f"     频道: {chats_str}")
        kw = r.get("keywords") or []
        rx = r.get("regex") or []
        ex = r.get("exclude") or []
        cond_parts: list[str] = []
        if kw:
            mode = "全部" if r.get("keywords_mode") == "all" else "任一"
            cond_parts.append(f"关键词[{mode}]: {', '.join(kw)}")
        if rx:
            cond_parts.append(f"正则: {', '.join(rx)}")
        if kw and rx:
            joiner = " AND " if r.get("match_mode", "all") == "all" else " OR "
            cond_str = joiner.join(cond_parts)
        elif cond_parts:
            cond_str = cond_parts[0]
        else:
            cond_str = "全部文字消息"
        if ex:
            cond_str += f" | 排除: {', '.join(ex)}"
        actions_str = ", ".join(r.get("actions") or ["webhook"])
        cd = int(r.get("cooldown_sec") or 0)
        print(f"     条件: {cond_str}")
        print(
            f"     动作: {actions_str} | 冷却: {cd}s | 隐藏链接匹配: {'开' if r.get('match_hidden_urls') else '关'}"
        )


def _maybe_reload_service() -> None:
    if is_service_active():
        if ui.confirm("监听服务正在运行，是否立即热重载规则", default=True):
            ok_r, msg = service_action("reload")
            if ok_r:
                ui.ok("已发送热重载信号，请查看日志确认配置已生效")
            else:
                ui.warn(f"热重载失败: {msg}")


def _with_paused_service(action_fn, resume_after: bool = True) -> None:
    was_active = False
    if is_lock_held("session.lock"):
        if is_service_active():
            prompt = (
                "监听服务正在占用 Session，是否先暂停服务并在完成后自动恢复"
                if resume_after
                else "监听服务正在占用 Session，是否先停止服务再继续"
            )
            if not ui.confirm(prompt, default=True):
                ui.warn("已取消操作")
                return
            ok_s, msg = service_action("stop")
            if not ok_s:
                ui.err(f"停止服务失败: {msg}")
                return
            was_active = True
        else:
            ui.err("Session 正被其他 tgwatch 进程占用，请先结束该进程")
            return
    try:
        action_fn()
    finally:
        if was_active and resume_after:
            ok_r, msg = service_action("start")
            if ok_r:
                ui.ok("已自动恢复监听服务")
            else:
                ui.warn(f"恢复服务失败，请手动执行 tgwatch service start: {msg}")


def _split_csv(raw: str) -> list[str]:
    return [part.strip() for part in raw.replace("，", ",").split(",") if part.strip()]


def _menu_account() -> None:
    while True:
        cfg = load_config()
        tg = cfg.get("telegram") or {}
        ui.hr()
        print(ui.bold("账号与登录"))
        print(f"  API ID  : {tg.get('api_id') or '未设置'}")
        print(f"  API Hash: {'已设置' if tg.get('api_hash') else '未设置'}")
        print(f"  手机号   : {'已设置' if tg.get('phone') else '未设置'}")
        print(f"  Session : {'存在本地文件' if session_exists() else '未登录'}")
        ui.hr()
        print("  1. 配置 API 凭据")
        print("  2. 登录 Telegram")
        print("  3. 查看已加入频道/群组列表")
        print("  4. 退出登录")
        print("  0. 返回")
        choice = ui.ask("请输入序号", "").lower()
        if choice in ("0", "q", ""):
            return
        if choice == "1":
            api_id = ui.ask_int("请输入 api_id", int(tg.get("api_id") or 0), min_val=1)
            api_hash = ui.ask_secret("请输入 api_hash", keep_existing=bool(tg.get("api_hash")))
            phone = ui.ask("请输入手机号", str(tg.get("phone") or ""))

            def _mut(c: dict[str, Any]) -> None:
                c["telegram"]["api_id"] = api_id
                if api_hash is not None:
                    c["telegram"]["api_hash"] = api_hash.strip()
                c["telegram"]["phone"] = phone.strip()

            update_config(_mut)
            ui.ok("API 凭据已保存")
        elif choice == "2":
            def _do_login() -> None:
                cur = load_config()
                user_str = asyncio.run(login_interactive(cur))
                ui.ok(f"登录成功: {user_str}")

            try:
                _with_paused_service(_do_login, resume_after=True)
            except Exception as exc:
                ui.err(f"登录失败: {exc}")
        elif choice == "3":
            _show_or_refresh_chats()
        elif choice == "4":
            local_only = ui.confirm("是否仅删除本地 Session 而不联网通知远端", default=False)
            if not ui.confirm("确认退出当前 Telegram 登录", default=False):
                continue

            def _do_logout() -> None:
                res = asyncio.run(logout(load_config(), local_only=local_only))
                if res["remote_error"]:
                    ui.warn(f"远端登出提示: {res['remote_error']}")
                if res["local_error"]:
                    ui.err(f"本地清理失败: {res['local_error']}")
                else:
                    ui.ok("已退出登录并清理本地 Session（服务保持停止状态）")

            # 登出后绝不自动恢复监听服务
            _with_paused_service(_do_logout, resume_after=False)
        else:
            ui.warn("无效选项，请重新输入")
        ui.pause()


def _show_or_refresh_chats(force_refresh: bool = False) -> list[dict[str, Any]]:
    cache = load_chats_cache()
    chats = cache.get("chats") or []
    if not chats or force_refresh:
        if is_lock_held("session.lock"):
            ok_sig, msg = signal_service_refresh_chats()
            if ok_sig:
                ui.info(msg)
                ui.info("请等待 2 秒后再次查看缓存")
            else:
                ui.warn(f"当前无法直接刷新频道列表: {msg}")
        else:
            try:
                cfg = load_config()

                async def _pull() -> list[dict[str, Any]]:
                    async with open_client(cfg, non_blocking=True) as client:
                        if not await client.is_user_authorized():
                            raise RuntimeError("尚未登录 Telegram")
                        return await fetch_dialogs_summary(client, limit=300)

                chats = asyncio.run(_pull())
                ui.ok(f"已刷新广播频道列表，共 {len(chats)} 个")
            except Exception as exc:
                ui.err(f"拉取频道列表失败: {exc}")
                return chats

    if not chats:
        ui.warn("暂无频道缓存，请先登录或运行 tgwatch chats --refresh")
        return []
    ui.hr()
    for i, item in enumerate(chats[:80], 1):
        tag = "频道" if item.get("type") == "channel" else "群组"
        uname = f"@{item['username']}" if item.get("username") else "-"
        print(f" [{i:>2}] [{tag}] {item.get('title') or '(无标题)'} | {uname} | {item.get('id')}")
    if len(chats) > 80:
        print(ui.gray(f"  ... 共 {len(chats)} 个，仅展示前 80 个"))
    ui.hr()
    return chats


def _menu_proxy() -> None:
    cfg = load_config()
    proxy = cfg.get("proxy") or {}
    ui.hr()
    print(ui.bold("Telegram 代理设置"))
    ui.info("代理仅用于连接 Telegram，Webhook 推送始终直连")
    enabled = ui.confirm("是否启用代理", default=bool(proxy.get("enabled")))
    if not enabled:
        update_config(lambda c: c["proxy"].update({"enabled": False}))
        ui.ok("已关闭代理")
        return
    scheme = ui.ask("协议 (socks5 / socks4 / http)", str(proxy.get("scheme") or "socks5")).lower()
    if scheme not in ("socks5", "socks4", "http"):
        ui.err("协议仅支持 socks5、socks4 或 http")
        return
    host = ui.ask("代理主机地址", str(proxy.get("host") or "127.0.0.1"))
    port = ui.ask_int("代理端口", int(proxy.get("port") or 1080), min_val=1, max_val=65535)
    username = ui.ask("用户名，无则留空", str(proxy.get("username") or ""))
    password = ui.ask_secret("密码，无则直接回车", keep_existing=bool(proxy.get("password")))

    def _mut(c: dict[str, Any]) -> None:
        c["proxy"]["enabled"] = True
        c["proxy"]["scheme"] = scheme
        c["proxy"]["host"] = host.strip()
        c["proxy"]["port"] = port
        c["proxy"]["username"] = username.strip()
        if password is not None:
            c["proxy"]["password"] = password

    update_config(_mut)
    ui.ok("代理设置已保存")
    if is_service_active():
        ui.warn("修改代理后请重启监听服务生效：tgwatch service restart")


def _prompt_regex_list(existing: list[str] | None = None, is_edit: bool = False) -> list[str]:
    current = list(existing or [])
    if is_edit:
        if current:
            ui.info(f"当前正则 ({len(current)} 条): {', '.join(current)}")
        else:
            ui.info("当前未配置正则")
        # 编辑模式下默认不改动原正则，避免一路回车误清空
        if not ui.confirm("是否修改正则表达式", default=False):
            return current
        if current and ui.confirm("是否清空全部现有正则", default=False):
            return []

    patterns: list[str] = []
    if current and ui.confirm("是否在现有正则基础上追加", default=True):
        patterns.extend(current)

    ui.info("逐条输入正则表达式，直接回车结束")
    while True:
        pat = ui.ask(f"正则 #{len(patterns) + 1}，留空结束", "")
        if not pat:
            break
        try:
            validate_regex_patterns(patterns + [pat])
        except ConfigError as exc:
            ui.err(str(exc))
            continue
        patterns.append(pat)
    if is_edit and current and not patterns:
        ui.warn("未输入新正则，已保留原有正则（如需清空请选择清空选项）")
        return current
    return patterns


def _pick_chats_interactive(existing: list[str | int] | None = None) -> list[str | int]:
    cache = load_chats_cache()
    chats = cache.get("chats") or []
    if chats:
        print(ui.gray("已缓存的部分频道/群组，可输入编号、@用户名或 -100... ID，多个用逗号分隔:"))
        for i, item in enumerate(chats[:30], 1):
            tag = "频道" if item.get("type") == "channel" else "群组"
            uname = f"@{item['username']}" if item.get("username") else str(item.get("id"))
            print(f"  {i:>2}. [{tag}] {item.get('title') or '(无标题)'} ({uname})")
    default_str = ", ".join(str(x) for x in (existing or []))
    raw = ui.ask("监控频道（支持编号、@用户名、-100... ID 或 t.me 链接）", default_str)
    tokens = _split_csv(raw)
    result: list[str | int] = []
    for tok in tokens:
        if tok.isdecimal() and 1 <= int(tok) <= len(chats):
            picked = chats[int(tok) - 1]
            # 优先使用稳定数字 ID，避免频道改用户名失效
            result.append(int(picked["id"]))
        else:
            result.append(tok)
    return result


def _interactive_add_rule() -> None:
    name = ui.ask("规则名称", "频道监控")
    chats = _pick_chats_interactive()
    if not chats:
        ui.warn("未填写任何监控频道，已取消")
        return
    kw_raw = ui.ask("关键词，多个逗号分隔，留空不按关键词过滤", "")
    keywords = _split_csv(kw_raw)
    kw_mode = "any"
    if len(keywords) > 1:
        kw_mode = ui.ask("多关键词模式 (any=任一 / all=全部)", "any").lower()
        if kw_mode not in ("any", "all"):
            kw_mode = "any"
    regex_list = _prompt_regex_list(existing=None, is_edit=False)
    match_mode = "all"
    if keywords and regex_list:
        match_mode = ui.ask("关键词与正则组合关系 (all=同时满足 / any=满足其一)", "all").lower()
        if match_mode not in ("all", "any"):
            match_mode = "all"

    if not keywords and not regex_list:
        if not ui.confirm("未填写关键词和正则，将转发该频道全部文字消息，确认继续", default=False):
            ui.warn("已取消创建")
            return

    exclude = _split_csv(ui.ask("排除词，多个逗号分隔，留空不排除", ""))
    match_hidden_urls = ui.confirm("是否将隐藏超链接与底部按钮纳入正则匹配（不展开到 QQ）", default=False)
    dedup_content = ui.confirm("是否开启窗口内重复内容去重", default=True)
    cooldown_sec = ui.ask_int("冷却秒数（0 表示不限流）", 0, min_val=0, max_val=86400)

    actions: list[str] = []
    if ui.confirm("命中后推送到 Webhook", default=True):
        actions.append("webhook")
    if ui.confirm("命中后纯文本备份到 TG 收藏夹/私有群", default=False):
        actions.append("tg_saved")
    if not actions:
        ui.warn("未选择任何推送动作，已取消创建规则")
        return

    rule_raw = {
        "name": name,
        "enabled": True,
        "chats": chats,
        "keywords": keywords,
        "keywords_mode": kw_mode,
        "match_mode": match_mode,
        "regex": regex_list,
        "exclude": exclude,
        "match_hidden_urls": match_hidden_urls,
        "dedup_content": dedup_content,
        "cooldown_sec": cooldown_sec,
        "actions": actions,
    }

    def _mut(c: dict[str, Any]) -> None:
        existing_ids = {r["id"] for r in c.get("rules") or []}
        c.setdefault("rules", []).append(normalize_rule(rule_raw, existing_ids))

    saved = update_config(_mut)
    created = saved["rules"][-1]
    ui.ok(f"已新增规则: {created['name']} ({created['id']})")
    _maybe_reload_service()


def _menu_rules() -> None:
    while True:
        cfg = load_config()
        ui.hr()
        print(ui.bold("监控规则管理"))
        print_rules(cfg)
        ui.hr()
        print("  1. 新增规则")
        print("  2. 启用 / 停用规则")
        print("  3. 编辑规则")
        print("  4. 删除规则")
        print("  5. 刷新广播频道缓存")
        print("  0. 返回")
        choice = ui.ask("请输入序号", "").lower()
        if choice in ("0", "q", ""):
            return
        if choice == "1":
            _interactive_add_rule()
        elif choice == "2":
            key = ui.ask("请输入规则序号、ID 或名称", "")
            found = find_rule(cfg, key)
            if not found:
                ui.err("未找到该规则")
            else:
                _, rule = found
                target_id = rule["id"]
                new_state = not bool(rule.get("enabled", True))

                def _toggle(c: dict[str, Any]) -> None:
                    for item in c.get("rules") or []:
                        if item.get("id") == target_id:
                            item["enabled"] = new_state
                            return
                    raise ConfigError(f"规则已不存在: {target_id}")

                update_config(_toggle)
                ui.ok(f"规则 [{rule['name']}] 已{'启用' if new_state else '停用'}")
                _maybe_reload_service()
        elif choice == "3":
            key = ui.ask("请输入规则序号、ID 或名称", "")
            found = find_rule(cfg, key)
            if not found:
                ui.err("未找到该规则")
            else:
                _, rule = found
                target_id = rule["id"]
                chats = _pick_chats_interactive(rule.get("chats"))
                kw_default = ", ".join(rule.get("keywords") or [])
                keywords = _split_csv(ui.ask("关键词，逗号分隔，输入 - 清空", kw_default))
                if keywords == ["-"]:
                    keywords = []
                regex_list = _prompt_regex_list(rule.get("regex"), is_edit=True)

                if not keywords and not regex_list:
                    if not ui.confirm("关键词与正则均为空，将变为全量转发该频道文字消息，确认保存", default=False):
                        ui.warn("已取消修改")
                        ui.pause()
                        continue

                ex_default = ", ".join(rule.get("exclude") or [])
                exclude = _split_csv(ui.ask("排除词，逗号分隔，输入 - 清空", ex_default))
                if exclude == ["-"]:
                    exclude = []
                cooldown = ui.ask_int("冷却秒数", int(rule.get("cooldown_sec") or 0), min_val=0, max_val=86400)

                def _edit(c: dict[str, Any]) -> None:
                    for r in c.get("rules") or []:
                        if r.get("id") == target_id:
                            if chats:
                                r["chats"] = chats
                            r["keywords"] = keywords
                            r["regex"] = regex_list
                            r["exclude"] = exclude
                            r["cooldown_sec"] = cooldown
                            return
                    raise ConfigError(f"规则已不存在: {target_id}")

                update_config(_edit)
                ui.ok(f"规则 [{rule['name']}] 已更新")
                _maybe_reload_service()
        elif choice == "4":
            key = ui.ask("请输入要删除的规则序号、ID 或名称", "")
            found = find_rule(cfg, key)
            if not found:
                ui.err("未找到该规则")
            else:
                _, rule = found
                target_id = rule["id"]
                if ui.confirm(f"确认删除规则 [{rule['name']}] ({rule['id']})", default=False):
                    def _rm(c: dict[str, Any]) -> None:
                        rules_list = c.get("rules") or []
                        for i, item in enumerate(rules_list):
                            if item.get("id") == target_id:
                                rules_list.pop(i)
                                return
                        raise ConfigError(f"规则已不存在: {target_id}")

                    update_config(_rm)
                    ui.ok("已删除规则")
                    _maybe_reload_service()
        elif choice == "5":
            _show_or_refresh_chats(force_refresh=True)
        else:
            ui.warn("无效选项，请重新输入")
        ui.pause()


def _menu_notify() -> None:
    while True:
        cfg = load_config()
        wh = (cfg.get("notify") or {}).get("webhook") or {}
        tg_saved = (cfg.get("notify") or {}).get("tg_saved") or {}
        rt = cfg.get("runtime") or {}
        ui.hr()
        print(ui.bold("推送设置"))
        print(
            f"  Webhook  : {'启用' if wh.get('enabled') else '停用'}"
            f" | URL: {'已配置' if wh.get('url') else '未配置'}"
            f" | 字数上限: {wh.get('max_chars', 3800)}"
            f" | 附原文链接: {'开' if wh.get('include_source_link') else '关'}"
        )
        print(f"  出口限流 : {rt.get('webhook_rate_per_min', 6)} 条/分钟，突发 {rt.get('webhook_burst', 2)} 条")
        print(f"  TG 纯文本 : {'启用' if tg_saved.get('enabled') else '停用'} | 目标: {tg_saved.get('target') or 'me'}")
        ui.hr()
        print("  1. 配置 Webhook")
        print("  2. 配置 QQ 出口总限流")
        print("  3. 配置 TG 收藏夹/私有群纯文本备份")
        print("  4. 发送 Webhook 测试消息")
        print("  0. 返回")
        choice = ui.ask("请输入序号", "").lower()
        if choice in ("0", "q", ""):
            return
        if choice == "1":
            enabled = ui.confirm("是否启用 Webhook 推送", default=bool(wh.get("enabled")))
            if not enabled:
                update_config(lambda c: c["notify"]["webhook"].update({"enabled": False}))
                ui.ok("已停用全局 Webhook 推送")
                _maybe_reload_service()
                continue
            has_old_url = bool(wh.get("url"))
            url_in = ui.ask_secret("请输入 Webhook URL（支持 /push 或 /hook/<token>）", keep_existing=has_old_url)
            final_url = str(wh.get("url") or "") if url_in is None else url_in.strip()
            ok_u, u_err = validate_webhook_url(final_url)
            if not ok_u:
                ui.err(u_err)
                ui.pause()
                continue
            token = ui.ask_secret("Bearer Token（使用 /hook/ 路径请直接留空）", keep_existing=bool(wh.get("bearer_token")))
            final_token = str(wh.get("bearer_token") or "") if token is None else token.strip()
            if final_token and ui.confirm("是否清空已有 Bearer Token", default=False):
                final_token = ""

            clean_hdrs = dict(wh.get("headers") or {})
            if ui.confirm("是否修改自定义 Headers", default=False):
                hdr_raw = ui.ask_secret("输入自定义 Headers JSON，留空清空", keep_existing=False) or "{}"
                clean_hdrs, h_err = validate_webhook_headers(hdr_raw)
                if h_err:
                    ui.err(h_err)
                    ui.pause()
                    continue

            conflict = check_webhook_auth_conflicts(final_url, final_token, clean_hdrs)
            if conflict:
                ui.err(conflict)
                ui.pause()
                continue

            timeout = ui.ask_int("请求超时秒数", int(wh.get("timeout") or 20), min_val=3, max_val=60)
            max_chars = ui.ask_int("单条消息最大 UTF-16 字符数", int(wh.get("max_chars") or 3800), min_val=200, max_val=4000)
            include_link = ui.confirm("推送末尾是否附带 t.me 原文链接", default=bool(wh.get("include_source_link", False)))

            def _mut(c: dict[str, Any]) -> None:
                w = c["notify"]["webhook"]
                w["enabled"] = True
                w["url"] = final_url
                w["bearer_token"] = final_token
                w["headers"] = clean_hdrs
                w["timeout"] = timeout
                w["max_chars"] = max_chars
                w["include_source_link"] = include_link

            update_config(_mut)
            ui.ok("Webhook 配置已保存")
            _maybe_reload_service()
        elif choice == "2":
            rpm = ui.ask_int("每分钟最大推送条数", int(rt.get("webhook_rate_per_min") or 6), min_val=1, max_val=60)
            burst = ui.ask_int("允许突发条数", int(rt.get("webhook_burst") or 2), min_val=1, max_val=10)

            def _mut_rt(c: dict[str, Any]) -> None:
                c["runtime"]["webhook_rate_per_min"] = rpm
                c["runtime"]["webhook_burst"] = burst

            update_config(_mut_rt)
            ui.ok("出口限流参数已保存")
            _maybe_reload_service()
        elif choice == "3":
            enabled = ui.confirm("是否启用 TG 纯文本备份", default=bool(tg_saved.get("enabled")))
            target = ui.ask("目标（me 表示收藏夹，或私有群 ID）", str(tg_saved.get("target") or "me"))

            def _mut_tg(c: dict[str, Any]) -> None:
                c["notify"]["tg_saved"]["enabled"] = enabled
                c["notify"]["tg_saved"]["target"] = target.strip() or "me"

            update_config(_mut_tg)
            ui.ok("TG 纯文本备份配置已保存")
            _maybe_reload_service()
        elif choice == "4":
            if not wh.get("enabled"):
                ui.warn("全局 Webhook 推送已停用，请先启用后再发送测试消息")
            elif not wh.get("url"):
                ui.err("请先配置 Webhook URL")
            else:
                res = send_webhook(
                    url=wh["url"],
                    title="[tgwatch] 推送测试",
                    body="这是一条测试消息，说明 tgwatch 到 Webhook 的直连通道正常。",
                    event="test",
                    bearer_token=wh.get("bearer_token", ""),
                    headers=wh.get("headers") or {},
                    timeout=int(wh.get("timeout") or 20),
                    max_retries=0,
                )
                if res["ok"]:
                    ui.ok("Webhook 测试消息发送成功")
                else:
                    ui.err(f"发送失败: {res['error']}")
        else:
            ui.warn("无效选项，请重新输入")
        ui.pause()


def _menu_service() -> None:
    while True:
        svc = get_service_status()
        ui.hr()
        print(ui.bold("监听服务管理"))
        print(f"  systemd 可用 : {'是' if svc['available'] else '否'}")
        print(f"  单元已安装   : {'是' if svc['installed'] else '否'} ({svc['unit_path']})")
        if svc["installed"]:
            print(f"  归属本实例   : {'是' if svc['owned'] else '否 (' + (svc['owner'] or '未知') + ')'}")
        print(f"  当前状态     : {svc['state']}" + (f" (PID {svc['pid']})" if svc["pid"] else ""))
        ui.hr()
        print("  1. 安装并启动 systemd 服务")
        print("  2. 启动服务")
        print("  3. 停止服务")
        print("  4. 重启服务")
        print("  5. 热重载规则")
        print("  6. 查看服务详细状态")
        print("  7. 卸载 systemd 服务")
        print("  0. 返回")
        choice = ui.ask("请输入序号", "").lower()
        if choice in ("0", "q", ""):
            return
        if choice == "1":
            ok_i, msg = install_service(enable=True, start=True)
            (ui.ok if ok_i else ui.err)(msg)
        elif choice in ("2", "3", "4", "5", "6"):
            act_map = {"2": "start", "3": "stop", "4": "restart", "5": "reload", "6": "status"}
            ok_a, msg = service_action(act_map[choice])
            if msg:
                (ui.ok if ok_a else ui.err)(msg)
        elif choice == "7":
            if ui.confirm("确认卸载当前实例的 tgwatch.service", default=False):
                ok_u, msg = uninstall_service()
                (ui.ok if ok_u else ui.err)(msg)
        else:
            ui.warn("无效选项，请重新输入")
        ui.pause()


def _menu_test_rule() -> None:
    cfg = load_config()
    rules = cfg.get("rules") or []
    if not rules:
        ui.warn("暂无规则可测试")
        return
    print_rules(cfg)
    key = ui.ask("输入规则序号/ID，或留空测试全部启用规则", "")
    text = ui.ask("输入要模拟测试的公告正文", "")
    if not text:
        ui.warn("正文不能为空")
        return
    chat_ref = ui.ask("模拟来源频道，留空使用规则首个频道", "")
    run_rule_test(cfg, key or "all", text, chat_ref=chat_ref)


def run_rule_test(cfg: dict[str, Any], rule_key: str, text: str, chat_ref: str = "") -> int:
    rules = cfg.get("rules") or []
    if rule_key.lower() == "all":
        targets = [r for r in rules if r.get("enabled", True)]
    else:
        found = find_rule(cfg, rule_key)
        if not found:
            ui.err(f"未找到规则: {rule_key}")
            return 1
        targets = [found[1]]

    if not targets:
        ui.warn("没有可测试的规则")
        return 1

    wh = (cfg.get("notify") or {}).get("webhook") or {}
    max_chars = int(wh.get("max_chars", 3800) or 3800)
    include_link = bool(wh.get("include_source_link", False))

    matched_any = False
    for r in targets:
        sample_chat = chat_ref or (str(r["chats"][0]) if r.get("chats") else "@demo_channel")
        if sample_chat.startswith("-") and sample_chat[1:].isdecimal():
            chat_id = int(sample_chat)
            chat_uname = ""
        else:
            chat_id = -1001000000001
            chat_uname = sample_chat.lstrip("@")
        ctx = MessageContext(
            chat_id=chat_id,
            chat_title=sample_chat,
            chat_username=chat_uname,
            msg_id=1001,
            text=text,
            is_channel_or_group=True,
        )
        res = evaluate_rule(compile_rule(r), ctx)
        if res is None:
            print(ui.gray(f"[未命中] {r['name']} ({r['id']})"))
            continue
        matched_any = True
        payload = format_webhook_payload(ctx, r, max_chars=max_chars, include_source_link=include_link)
        total_u16 = utf16_len(payload["title"]) + utf16_len(payload["body"])
        ui.ok(f"命中规则 [{r['name']}] ({r['id']}) · 原因: {res.reason} · 总长: {total_u16} UTF-16")
        ui.hr()
        print(ui.bold(payload["title"]))
        print(payload["body"])
        ui.hr()

    return 0 if matched_any else 1


def _menu_logs() -> None:
    lines = ui.ask_int("显示最近多少行日志", 50, min_val=5, max_val=1000)
    svc = get_service_status()
    if svc["available"] and svc["installed"] and svc["owned"]:
        rc = show_journal_logs(lines=lines, follow=False)
        if rc == 0:
            return
    path = app_log_path()
    if not path.exists():
        ui.warn(f"日志文件不存在: {path}")
        return
    content = path.read_text(encoding="utf-8", errors="replace").splitlines()
    for line in content[-lines:]:
        print(line)


def _run_installer_action(action: str) -> None:
    cmd = build_install_command(action, yes=False)
    ui.info(f"执行: {' '.join(cmd)}")
    proc = subprocess.run(cmd, check=False)
    if proc.returncode != 0:
        ui.err(f"命令执行失败（exit={proc.returncode}）")


def run_menu() -> int:
    while True:
        try:
            cfg = load_config()
        except ConfigError as exc:
            ui.err(str(exc))
            return 1
        _print_header(cfg)
        print("  1. 账号与登录")
        print("  2. 代理设置")
        print("  3. 监控规则")
        print("  4. 推送设置")
        print("  5. 服务管理")
        print("  6. 规则测试")
        print("  7. 查看日志")
        print("  8. 环境自检")
        print("  9. 更新 tgwatch")
        print(ui.yellow("  0. 卸载"))
        print(ui.gray("  q. 退出"))
        try:
            choice = ui.ask("请输入序号", "").lower()
            if choice in ("q", "quit", "exit"):
                return 0
            if choice == "":
                continue
            if choice == "1":
                _menu_account()
            elif choice == "2":
                _menu_proxy()
                ui.pause()
            elif choice == "3":
                _menu_rules()
            elif choice == "4":
                _menu_notify()
            elif choice == "5":
                _menu_service()
            elif choice == "6":
                _menu_test_rule()
                ui.pause()
            elif choice == "7":
                _menu_logs()
                ui.pause()
            elif choice == "8":
                online = ui.confirm("是否同时执行在线连通性检查", default=False)
                asyncio.run(run_doctor(online=online))
                ui.pause()
            elif choice == "9":
                _run_installer_action("update")
                ui.pause()
            elif choice == "0":
                _run_installer_action("uninstall")
                return 0
            else:
                ui.warn("无效选项，请重新输入")
        except ui.UserCancelled:
            print()
            ui.info("已返回上一级")
        except Exception as exc:
            ui.err(f"操作失败: {exc}")
            ui.pause()
