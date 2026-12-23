from __future__ import annotations

import os
import stat
import sys
from pathlib import Path
from typing import Any

from . import ui
from .config import (
    ConfigError,
    config_path,
    get_data_dir,
    is_lock_held,
    load_config,
    session_related_paths,
)
from .matcher import compile_rules
from .notify import (
    check_webhook_auth_conflicts,
    send_webhook,
    validate_webhook_headers,
    validate_webhook_url,
)
from .service import get_service_status
from .tg_client import build_proxy_arg, format_user, open_client, session_exists


def _check_mode(path: Path, expected: int) -> tuple[bool, str]:
    if not path.exists():
        return True, "不存在"
    mode = stat.S_IMODE(os.stat(path).st_mode)
    if mode & 0o077:
        return False, f"权限过宽 ({oct(mode)}，建议 {oct(expected)})"
    return True, oct(mode)


async def run_doctor(online: bool = False) -> int:
    issues = 0
    ui.hr()
    ui.info(f"Python 版本: {sys.version.split()[0]}")
    if sys.version_info < (3, 10):
        ui.err("需要 Python 3.10 或更高版本")
        issues += 1

    # 依赖检查
    for mod in ("telethon", "python_socks"):
        try:
            __import__(mod)
            ui.ok(f"依赖正常: {mod}")
        except ImportError:
            ui.err(f"缺少依赖: {mod}（请运行 pip install -r requirements.txt）")
            issues += 1

    # 目录与文件权限检查
    data_dir = get_data_dir()
    ui.info(f"数据目录: {data_dir}")
    if data_dir.exists():
        ok_m, desc = _check_mode(data_dir, 0o700)
        if ok_m:
            ui.ok(f"数据目录权限: {desc}")
        else:
            ui.warn(f"数据目录{desc}")
    else:
        ui.warn("数据目录尚未初始化")

    cfg_file = config_path()
    cfg: dict[str, Any] | None = None
    if cfg_file.exists():
        ok_m, desc = _check_mode(cfg_file, 0o600)
        if not ok_m:
            ui.warn(f"config.json {desc}")
        try:
            cfg = load_config(allow_missing=False)
            ui.ok("配置文件结构与正则校验通过")
        except ConfigError as exc:
            ui.err(f"配置错误: {exc}")
            issues += 1
    else:
        ui.warn("尚未创建 config.json（可运行 tgwatch 进入菜单配置）")

    # Session 检查
    sess_file = session_related_paths()[0]
    if session_exists():
        ok_m, desc = _check_mode(sess_file, 0o600)
        if ok_m:
            ui.ok(f"Telegram Session 已存在（权限 {desc}）")
        else:
            ui.warn(f"Session 文件{desc}")
    else:
        ui.warn("尚未登录 Telegram（请运行 tgwatch login）")

    # 配置细节检查
    if cfg is not None:
        tg = cfg.get("telegram") or {}
        if int(tg.get("api_id") or 0) > 0 and str(tg.get("api_hash") or "").strip():
            ui.ok("Telegram api_id / api_hash 已配置")
        else:
            ui.warn("尚未配置 Telegram api_id / api_hash")

        proxy = cfg.get("proxy") or {}
        if proxy.get("enabled"):
            try:
                build_proxy_arg(proxy)
                ui.ok(f"Telegram 代理配置有效: {proxy.get('scheme')}://{proxy.get('host')}:{proxy.get('port')}")
            except Exception as exc:
                ui.err(f"代理配置无效: {exc}")
                issues += 1
        else:
            ui.info("Telegram 代理: 未启用")

        wh = (cfg.get("notify") or {}).get("webhook") or {}
        if wh.get("enabled"):
            ok_u, u_err = validate_webhook_url(wh.get("url", ""))
            _, h_err = validate_webhook_headers(wh.get("headers") or {})
            conflict = check_webhook_auth_conflicts(wh.get("url", ""), wh.get("bearer_token", ""), wh.get("headers") or {})
            if ok_u and not h_err and not conflict:
                ui.ok("Webhook 推送配置有效（直连，不走代理）")
            else:
                ui.err(f"Webhook 配置问题: {u_err or h_err or conflict}")
                issues += 1
        else:
            ui.info("Webhook 推送: 未启用")

        rt = cfg.get("runtime") or {}
        ui.info(f"QQ 出口总限流: {rt.get('webhook_rate_per_min', 6)} 条/分钟，突发 {rt.get('webhook_burst', 2)} 条")

        rules = cfg.get("rules") or []
        enabled_rules = compile_rules(rules)
        ui.info(f"监控规则: 共 {len(rules)} 条（启用 {len(enabled_rules)} 条）")
        for r in rules:
            if r.get("enabled") and not r.get("chats"):
                ui.warn(f"规则 [{r['name']}] 未配置监控频道，不会命中任何消息")

    # systemd 服务状态
    svc = get_service_status()
    if svc["available"]:
        if svc["active"]:
            ui.ok(f"systemd 服务运行中（PID {svc['pid']}）")
        elif svc["installed"]:
            ui.warn(f"systemd 服务已安装但未运行（状态: {svc['state']}）")
        else:
            ui.info("systemd 服务尚未安装（可运行 tgwatch service install）")
    else:
        ui.info("未检测到运行中的 systemd（可直接前台运行 tgwatch run）")

    # 在线检查
    if online and cfg is not None:
        ui.hr()
        ui.info("开始在线连通性检查...")
        if is_lock_held("session.lock"):
            ui.warn("Session 正被常驻服务占用，跳过 Telegram 在线握手检查（服务运行中表示连接由守护进程维护）")
        elif int((cfg.get("telegram") or {}).get("api_id") or 0) > 0:
            try:
                async with open_client(cfg, non_blocking=True) as client:
                    if await client.is_user_authorized():
                        me = await client.get_me()
                        ui.ok(f"Telegram 在线连通正常: {format_user(me)}")
                    else:
                        ui.warn("Telegram 连接正常，但尚未登录")
            except Exception as exc:
                ui.err(f"Telegram 连接失败: {type(exc).__name__}: {exc}")
                issues += 1

        wh = (cfg.get("notify") or {}).get("webhook") or {}
        if wh.get("enabled") and wh.get("url"):
            res = send_webhook(
                url=wh["url"],
                title="[tgwatch] 在线自检测试",
                body="这是一条来自 tgwatch doctor --online 的连通性测试消息。",
                event="test",
                bearer_token=wh.get("bearer_token", ""),
                headers=wh.get("headers") or {},
                timeout=int(wh.get("timeout", 20)),
                max_retries=0,
            )
            if res["ok"]:
                ui.ok("Webhook 在线测试发送成功")
            else:
                ui.err(f"Webhook 在线测试失败: {res['error']}")
                issues += 1

    ui.hr()
    if issues == 0:
        ui.ok("自检完成，未发现阻塞性错误")
        return 0
    ui.err(f"自检发现 {issues} 项错误，请按上述提示修复")
    return 1
