from __future__ import annotations

import asyncio
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from tgwatch_cli import __main__ as cli_main
from tgwatch_cli import config, menu, service
from tgwatch_cli.watcher import WatcherService, _is_fatal_session_error


class _FakeChat:
    def __init__(self, cid: int, title: str, username: str, broadcast: bool = True, megagroup: bool = False) -> None:
        self.id = cid
        self.title = title
        self.username = username
        self.broadcast = broadcast
        self.megagroup = megagroup


class _FakeMsg:
    def __init__(self, mid: int, text: str, post: bool = True, action=None, grouped_id=None) -> None:
        self.id = mid
        self.message = text
        self.raw_text = text
        self.post = post
        self.action = action
        self.grouped_id = grouped_id
        self.entities = []
        self.reply_markup = None


class _FakeEvent:
    def __init__(self, chat: _FakeChat, msg: _FakeMsg, is_private: bool = False) -> None:
        self.chat = chat
        self.chat_id = chat.id
        self.message = msg
        self.is_private = is_private

    async def get_chat(self):
        return self.chat


class TestCliAndWatcher(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.old_env = os.environ.get("TGWATCH_HOME")
        self.old_skip_sd = os.environ.get("TGWATCH_SKIP_SYSTEMD")
        os.environ["TGWATCH_HOME"] = str(Path(self.tmp.name) / "data")
        os.environ["TGWATCH_SKIP_SYSTEMD"] = "1"

    def tearDown(self) -> None:
        if self.old_env is None:
            os.environ.pop("TGWATCH_HOME", None)
        else:
            os.environ["TGWATCH_HOME"] = self.old_env
        if self.old_skip_sd is None:
            os.environ.pop("TGWATCH_SKIP_SYSTEMD", None)
        else:
            os.environ["TGWATCH_SKIP_SYSTEMD"] = self.old_skip_sd
        self.tmp.cleanup()

    def test_cli_rule_lifecycle_and_and_match_mode(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main.main(
                [
                    "add",
                    "--name",
                    "羊毛频道",
                    "--chat",
                    "@deals_chan",
                    "--keyword",
                    "香港",
                    "--regex",
                    r"\$\d+/年",
                    "--exclude",
                    "广告",
                ]
            )
        self.assertEqual(rc, 0)

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main.main(["rules", "--json"])
        self.assertEqual(rc, 0)
        rules = json.loads(buf.getvalue())
        self.assertEqual(len(rules), 1)
        rid = rules[0]["id"]

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc_hit = cli_main.main(["test-rule", rid, "香港限量年付 $5/年 开抢"])
        self.assertEqual(rc_hit, 0)
        self.assertIn("命中规则", buf.getvalue())

        # 只有正则、缺关键词 -> 默认 match_mode=all 不命中
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc_miss = cli_main.main(["test-rule", rid, "美国年付 $5/年 开抢"])
        self.assertEqual(rc_miss, 1)

        self.assertEqual(cli_main.main(["disable", rid]), 0)
        self.assertEqual(cli_main.main(["enable", rid]), 0)
        self.assertEqual(cli_main.main(["rm", rid]), 0)

    def test_watcher_blocks_private_skips_empty_album_and_dedups_multi_rule(self) -> None:
        cfg = config.default_config()
        cfg["notify"]["webhook"]["enabled"] = True
        cfg["notify"]["webhook"]["url"] = "https://push.example.com/hook/token123"
        cfg["runtime"]["webhook_rate_per_min"] = 6
        cfg["runtime"]["webhook_burst"] = 2
        cfg["rules"] = [
            config.normalize_rule({"id": "r1", "name": "规则A", "chats": ["@ann_chan"], "regex": [r"补货"]}),
            config.normalize_rule({"id": "r2", "name": "规则B", "chats": ["@ann_chan"], "keywords": ["香港"]}),
        ]
        config.save_config(cfg)

        sent: list[dict] = []

        def _fake_webhook(**kwargs):
            sent.append(kwargs)
            return {"channel": "webhook", "ok": True, "error": "", "status": 200, "request_id": "abcd1234"}

        async def _run() -> None:
            svc = WatcherService(cfg)
            channel = _FakeChat(-100123456789, "官方公告", "ann_chan", broadcast=True)
            private_dm = _FakeChat(777000, "Telegram", "ann_chan", broadcast=False)

            with patch("tgwatch_cli.watcher.send_webhook", side_effect=_fake_webhook):
                # 1. 私聊/官方通知必须被彻底忽略
                await svc.handle_event(_FakeEvent(private_dm, _FakeMsg(1, "香港补货验证码 12345", post=False), is_private=True))

                # 2. 相册中无字图片先到、带字说明后到：无字图跳过，有字说明正常推送
                await svc.handle_event(_FakeEvent(channel, _FakeMsg(10, "", post=True, grouped_id=999)))
                await svc.handle_event(_FakeEvent(channel, _FakeMsg(11, "香港节点补货啦", post=True, grouped_id=999)))
                if svc.in_flight:
                    await asyncio.gather(*list(svc.in_flight))

                # 3. 突发超过 burst=2 时触发全局限流
                await svc.handle_event(_FakeEvent(channel, _FakeMsg(12, "香港二期补货", post=True)))
                await svc.handle_event(_FakeEvent(channel, _FakeMsg(13, "香港三期补货", post=True)))
                if svc.in_flight:
                    await asyncio.gather(*list(svc.in_flight))

        asyncio.run(_run())
        # 第 11 条同时命中 r1 和 r2，但对同一个 webhook 出口只推 1 次；
        # 第 12 条用完第 2 个 burst 令牌；第 13 条被全局限流拦截 -> 总计 2 次！
        self.assertEqual(len(sent), 2)
        self.assertIn("香港节点补货啦", sent[0]["body"])
        self.assertIn("香港二期补货", sent[1]["body"])

    def test_watcher_supports_whitelisted_megagroup_album_caption(self) -> None:
        cfg = config.default_config()
        cfg["notify"]["webhook"]["enabled"] = True
        cfg["notify"]["webhook"]["url"] = "https://push.example.com/hook/token123"
        cfg["rules"] = [
            config.normalize_rule(
                {
                    "id": "r_mega",
                    "name": "超级群监控",
                    "chats": [-100999111222],
                    "regex": [r"#cos"],
                }
            )
        ]
        config.save_config(cfg)

        sent: list[dict] = []

        def _fake_webhook(**kwargs):
            sent.append(kwargs)
            return {"channel": "webhook", "ok": True, "error": "", "status": 200, "request_id": "mega0001"}

        async def _run() -> None:
            svc = WatcherService(cfg)
            megagroup = _FakeChat(-100999111222, "禁言超级群", "", broadcast=False, megagroup=True)
            with patch("tgwatch_cli.watcher.send_webhook", side_effect=_fake_webhook):
                # 模拟 9 图相册：8 张无字图 + 1 张带文字说明
                for mid in range(3680, 3688):
                    await svc.handle_event(_FakeEvent(megagroup, _FakeMsg(mid, "", post=False, grouped_id=777)))
                await svc.handle_event(
                    _FakeEvent(megagroup, _FakeMsg(3688, "#示例标签\n75P\n#cos", post=False, grouped_id=777))
                )
                if svc.in_flight:
                    await asyncio.gather(*list(svc.in_flight))

        asyncio.run(_run())
        self.assertEqual(len(sent), 1)
        self.assertIn("#cos", sent[0]["body"])
        self.assertIn("禁言超级群", sent[0]["title"])

    def test_service_unit_render_and_ownership_protection(self) -> None:
        inst = Path(self.tmp.name) / "opt_tgwatch"
        data = inst / "data"
        rendered = service.render_service_unit(install_dir=inst, data_dir=data, user_mode=False)
        self.assertIn(f"# TGWATCH_INSTALL_DIR={inst.resolve()}", rendered)
        self.assertNotIn("WorkingDirectory=", rendered)
        self.assertIn("TimeoutStopSec=30", rendered)

        # 模拟宿主机上已存在归属于另一个目录的 tgwatch.service
        fake_unit = Path(self.tmp.name) / "tgwatch.service"
        fake_unit.write_text("# TGWATCH_INSTALL_DIR=/opt/prod-tgwatch\n[Unit]\n", encoding="utf-8")
        with patch("tgwatch_cli.service.service_unit_path", return_value=fake_unit):
            self.assertFalse(service.is_unit_owned_by_current(fake_unit))
            ok_u, msg = service.uninstall_service()
            self.assertTrue(ok_u)
            self.assertIn("跳过卸载", msg)
            # 绝不能删除其他安装目录的 unit！
            self.assertTrue(fake_unit.exists())

    def test_menu_rejects_empty_actions_and_preserves_regex_on_edit(self) -> None:
        # 1. 编辑模式下默认一路回车（确认修改正则=False）必须原样保留正则
        with patch("tgwatch_cli.ui.confirm", return_value=False):
            kept = menu._prompt_regex_list([r"\$\d+/年"], is_edit=True)
        self.assertEqual(kept, [r"\$\d+/年"])

        # 2. 新增规则时两个推送渠道都拒绝 -> 取消创建，不落盘
        answers_ask = iter(["测试规则", "@deals_chan", "香港", "", "", ""])
        answers_confirm = iter([False, True, False, False])  # hidden=F, dedup=T, webhook=F, tg_saved=F
        with (
            patch("tgwatch_cli.ui.ask", side_effect=lambda *a, **kw: next(answers_ask)),
            patch("tgwatch_cli.ui.ask_int", return_value=0),
            patch("tgwatch_cli.ui.confirm", side_effect=lambda *a, **kw: next(answers_confirm)),
        ):
            menu._interactive_add_rule()
        self.assertEqual(config.load_config()["rules"], [])

    def test_fatal_session_error_detection(self) -> None:
        class AuthKeyUnregisteredError(Exception):
            pass

        self.assertTrue(_is_fatal_session_error(AuthKeyUnregisteredError("revoked")))
        self.assertFalse(_is_fatal_session_error(ConnectionResetError("reset")))


if __name__ == "__main__":
    unittest.main()
