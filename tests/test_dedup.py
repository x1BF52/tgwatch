from __future__ import annotations

import unittest

from tgwatch_cli.config import normalize_rule
from tgwatch_cli.dedup import DedupStore, TokenBucketRateLimiter
from tgwatch_cli.matcher import MessageContext


class TestDedup(unittest.TestCase):
    def test_pending_commit_abort_and_multi_rule_dedup(self) -> None:
        store = DedupStore(window_sec=3600, max_entries=100)
        rule1 = normalize_rule({"id": "r1", "name": "规则1", "chats": ["@chan_one"], "dedup_content": True})
        rule2 = normalize_rule({"id": "r2", "name": "规则2", "chats": ["@chan_one"], "dedup_content": True})

        c1 = MessageContext(chat_id=-100111222, msg_id=10, text="活动 A", is_channel_or_group=True, grouped_id=555)
        tok1, _ = store.try_begin("webhook", rule1, c1, now=1000.0)
        self.assertIsNotNone(tok1)

        # 在途期间，第二条规则命中同一消息不应重复发往同一 webhook 出口
        tok_dup, reason = store.try_begin("webhook", rule2, c1, now=1000.5)
        self.assertIsNone(tok_dup)
        self.assertIn("在途", reason)

        # 若第一次发送失败并 abort，不永久标记，允许重试或同内容后续发送
        store.abort(tok1)  # type: ignore[arg-type]
        self.assertEqual(store.stats["pushed_err"], 1)

        tok_retry, _ = store.try_begin("webhook", rule1, c1, now=1005.0)
        self.assertIsNotNone(tok_retry)
        store.commit(tok_retry)  # type: ignore[arg-type]
        self.assertEqual(store.stats["pushed_ok"], 1)

        # 确认成功后，同消息与同媒体组均去重
        self.assertIsNone(store.try_begin("webhook", rule2, c1, now=1006.0)[0])
        c2_grp = MessageContext(chat_id=-100111222, msg_id=11, text="附注", is_channel_or_group=True, grouped_id=555)
        self.assertIsNone(store.try_begin("webhook", rule1, c2_grp, now=1007.0)[0])

    def test_same_channel_vs_cross_channel_content_dedup(self) -> None:
        store = DedupStore(window_sec=3600, max_entries=100)
        rule_local = normalize_rule({"id": "r1", "name": "同频道去重", "chats": ["@chan_one", "@chan_two"], "dedup_cross_chat": False})
        rule_cross = normalize_rule({"id": "r2", "name": "跨频道去重", "chats": ["@chan_one", "@chan_two"], "dedup_cross_chat": True})

        a = MessageContext(chat_id=-100111222, msg_id=1, text="系统维护完成", is_channel_or_group=True)
        b = MessageContext(chat_id=-100333444, msg_id=2, text="系统维护完成", is_channel_or_group=True)

        tok_a, _ = store.try_begin("webhook", rule_local, a, now=1000.0)
        self.assertIsNotNone(tok_a)
        store.commit(tok_a)  # type: ignore[arg-type]

        # 默认仅同频道去重：不同频道发“系统维护完成”不会被误吞
        tok_b, _ = store.try_begin("webhook", rule_local, b, now=1010.0)
        self.assertIsNotNone(tok_b)
        store.abort(tok_b)  # type: ignore[arg-type]

        # 显式开启跨频道去重时，不同频道同内容被抑制
        store2 = DedupStore(window_sec=3600, max_entries=100)
        t1, _ = store2.try_begin("webhook", rule_cross, a, now=1000.0)
        self.assertIsNotNone(t1)
        store2.commit(t1)  # type: ignore[arg-type]
        self.assertIsNone(store2.try_begin("webhook", rule_cross, b, now=1010.0)[0])

    def test_rate_limiter_and_state_roundtrip(self) -> None:
        limiter = TokenBucketRateLimiter(per_minute=6, burst=2)
        limiter.last_refill = 100.0
        self.assertTrue(limiter.allow(now=100.0))
        self.assertTrue(limiter.allow(now=100.0))
        self.assertFalse(limiter.allow(now=100.0))
        # 10 秒后恢复 1 个令牌（6/min = 0.1/s）
        self.assertTrue(limiter.allow(now=110.5))

        store = DedupStore(window_sec=3600, max_entries=100)
        rule = normalize_rule({"id": "r_cd", "name": "冷却", "chats": ["@chan_cd"], "cooldown_sec": 60})
        c1 = MessageContext(chat_id=-100999888, msg_id=1, text="消息1", is_channel_or_group=True)
        tok, _ = store.try_begin("webhook", rule, c1, now=2000.0)
        self.assertIsNotNone(tok)
        store.commit(tok)  # type: ignore[arg-type]

        saved = store.to_state_dict(now=2010.0)
        restored = DedupStore(window_sec=3600, max_entries=100)
        restored.load_from_state(saved, now=2010.0)
        self.assertIsNone(restored.try_begin("webhook", rule, c1, now=2020.0)[0])


if __name__ == "__main__":
    unittest.main()
