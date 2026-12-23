from __future__ import annotations

import unittest

from tgwatch_cli.config import normalize_rule
from tgwatch_cli.matcher import (
    MessageContext,
    build_message_link,
    compile_rules,
    extract_telethon_extras,
    format_webhook_payload,
    match_message,
    utf16_len,
)


class TestMatcher(unittest.TestCase):
    def test_rejects_private_chat_and_empty_media(self) -> None:
        rules = [normalize_rule({"id": "r_ch", "name": "频道", "chats": ["@vps_deals", -100111222333]})]
        compiled = compile_rules(rules)

        # 普通私聊 / 官方通知（非频道/群组）绝不能匹配
        private_ctx = MessageContext(
            chat_id=777000,
            chat_title="Telegram",
            chat_username="vps_deals",
            msg_id=1,
            text="Login code: 12345",
            is_channel_or_group=False,
        )
        self.assertEqual(match_message(private_ctx, compiled), [])

        # 无字纯媒体消息跳过
        empty_ctx = MessageContext(
            chat_id=-100111222333,
            chat_username="vps_deals",
            msg_id=2,
            text="   ",
            is_channel_or_group=True,
        )
        self.assertEqual(match_message(empty_ctx, compiled), [])

    def test_match_mode_all_and_any_and_hidden_urls(self) -> None:
        rule_and = normalize_rule(
            {
                "id": "r_and",
                "name": "香港年付",
                "chats": ["@vps_deals"],
                "keywords": ["香港"],
                "regex": [r"\$[1-9](\.\d+)?/年"],
                "match_mode": "all",
                "exclude": ["已售罄"],
                "match_hidden_urls": False,
            }
        )
        compiled = compile_rules([rule_and])

        # 同时满足关键词 + 正则才命中
        hit_ctx = MessageContext(
            chat_id=-100111222333,
            chat_username="vps_deals",
            msg_id=10,
            text="香港限量补货 $9.9/年",
            is_channel_or_group=True,
        )
        m = match_message(hit_ctx, compiled)
        self.assertEqual(len(m), 1)
        # 日志原因不泄露原文片段（如 $9.9/年）
        self.assertNotIn("$9.9/年", m[0].reason)

        # 仅满足正则、缺关键词 -> 不命中
        only_re = MessageContext(
            chat_id=-100111222333,
            chat_username="vps_deals",
            msg_id=11,
            text="美国特价 $5/年",
            is_channel_or_group=True,
        )
        self.assertEqual(match_message(only_re, compiled), [])

        # 仅满足关键词、缺正则 -> 不命中
        only_kw = MessageContext(
            chat_id=-100111222333,
            chat_username="vps_deals",
            msg_id=12,
            text="香港特价 $99/月",
            is_channel_or_group=True,
        )
        self.assertEqual(match_message(only_kw, compiled), [])

        # 隐藏链接默认不参与匹配（防止按钮 URL 误触发或误否决）
        btn_only = MessageContext(
            chat_id=-100111222333,
            chat_username="vps_deals",
            msg_id=13,
            text="香港促销活动",
            buttons=[("直达 $5/年", "https://promo.example/5")],
            is_channel_or_group=True,
        )
        self.assertEqual(match_message(btn_only, compiled), [])

        # 显式开启 match_hidden_urls 后可命中，但 QQ 推送载荷仍不展开外链
        rule_hidden = normalize_rule(
            {
                "id": "r_hid",
                "name": "含按钮匹配",
                "chats": ["@vps_deals"],
                "keywords": ["香港"],
                "regex": [r"\$[1-9]/年"],
                "match_hidden_urls": True,
            }
        )
        m_hid = match_message(btn_only, compile_rules([rule_hidden]))
        self.assertEqual(len(m_hid), 1)
        payload = format_webhook_payload(btn_only, rule_hidden, include_source_link=False)
        self.assertNotIn("https://promo.example/5", payload["body"])
        self.assertNotIn("https://t.me/", payload["body"])

    def test_utf16_truncation_with_emoji_and_body_priority(self) -> None:
        rule = normalize_rule({"id": "r1", "name": "公告", "chats": ["@chan_one"]})
        long_text = "🔥特价通知" * 900
        ctx = MessageContext(
            chat_id=-100123456789,
            chat_title="羊毛频道",
            chat_username="chan_one",
            msg_id=99,
            text=long_text,
            buttons=[("立即抢购", "https://example.com/buy")],
            is_channel_or_group=True,
        )
        payload = format_webhook_payload(ctx, rule, max_chars=3800, include_source_link=True)
        total_u16 = utf16_len(payload["title"]) + utf16_len(payload["body"])
        self.assertLessEqual(total_u16, 3800)
        self.assertIn("…（已截断）", payload["body"])
        # 按钮链接绝不自动展开进 QQ
        self.assertNotIn("https://example.com/buy", payload["body"])
        self.assertIn("https://t.me/chan_one/99", payload["body"])

    def test_build_message_link_and_extract_extras(self) -> None:
        self.assertEqual(build_message_link(-100555666777, "", 12), "https://t.me/c/555666777/12")
        self.assertEqual(build_message_link(-100555666777, "pub_chan", 12), "https://t.me/pub_chan/12")

        class _Ent:
            def __init__(self, url: str) -> None:
                self.url = url

        class _Btn:
            def __init__(self, text: str, url: str | None) -> None:
                self.text = text
                self.url = url

        class _Row:
            def __init__(self, buttons) -> None:
                self.buttons = buttons

        class _Markup:
            def __init__(self, rows) -> None:
                self.rows = rows

        class _Msg:
            entities = [_Ent("https://hidden.example/1")]
            reply_markup = _Markup([_Row([_Btn("点击直达", "https://btn.example/2"), _Btn("回调按钮", None)])])

        urls, btns = extract_telethon_extras(_Msg())
        self.assertEqual(urls, ["https://hidden.example/1"])
        self.assertEqual(btns, [("点击直达", "https://btn.example/2")])


if __name__ == "__main__":
    unittest.main()
