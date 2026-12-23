from __future__ import annotations

import datetime
import hashlib
import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

from .matcher import MessageContext

_WHITESPACE_RE = re.compile(r"\s+")
GROUP_DEDUP_WINDOW_SEC = 120


def content_fingerprint(ctx: MessageContext) -> str:
    """仅对可见正文做归一化指纹。"""
    raw = (ctx.text or "").strip().lower()
    if not raw:
        return ""
    norm = _WHITESPACE_RE.sub(" ", raw)
    return hashlib.sha256(norm.encode("utf-8", errors="replace")).hexdigest()[:16]


@dataclass(frozen=True)
class DeliveryToken:
    """一次待投递事务的去重键集合：先 pending 占槽，投递成功后再 commit 持久化。"""

    msg_key: str
    group_key: str
    hash_key: str
    cd_key: str
    cooldown_sec: int
    ts: float


class TokenBucketRateLimiter:
    """轻量级全局出口速率限制器（令牌桶）。"""

    def __init__(self, per_minute: int = 6, burst: int = 2) -> None:
        self.per_minute = max(1, int(per_minute))
        self.burst = max(1, int(burst))
        self.tokens = float(self.burst)
        self.last_refill = time.monotonic()

    def update(self, per_minute: int, burst: int) -> None:
        self.per_minute = max(1, int(per_minute))
        self.burst = max(1, int(burst))
        self.tokens = min(self.tokens, float(self.burst))

    def allow(self, now: float | None = None) -> bool:
        ts = time.monotonic() if now is None else float(now)
        elapsed = max(0.0, ts - self.last_refill)
        self.last_refill = ts
        self.tokens = min(float(self.burst), self.tokens + elapsed * (self.per_minute / 60.0))
        if self.tokens >= 1.0:
            self.tokens -= 1.0
            return True
        return False


class DedupStore:
    """
    轻量级内存 LRU 去重 + 目标级防重 + 冷却节流。
    区分 pending（在途占槽）与 delivered（确认成功后才登记并持久化），
    防止单次网络失败把同条羊毛在其他频道的转载永久吞掉。
    """

    def __init__(self, window_sec: int = 3600, max_entries: int = 2000) -> None:
        self.window_sec = max(60, int(window_sec))
        self.max_entries = max(100, int(max_entries))
        self.seen_msgs: OrderedDict[str, float] = OrderedDict()
        self.seen_hashes: OrderedDict[str, float] = OrderedDict()
        self.seen_groups: OrderedDict[str, float] = OrderedDict()
        self.cooldowns: dict[str, float] = {}
        self.pending_keys: set[str] = set()
        self.stats: dict[str, Any] = {
            "matched": 0,
            "pushed_ok": 0,
            "pushed_err": 0,
            "rate_limited": 0,
            "last_match_at": "",
        }
        self._dirty = False

    @property
    def dirty(self) -> bool:
        return self._dirty

    def update_limits(self, window_sec: int, max_entries: int) -> None:
        self.window_sec = max(60, int(window_sec))
        self.max_entries = max(100, int(max_entries))
        self._prune(time.time())

    def load_from_state(self, state: dict[str, Any], now: float | None = None) -> None:
        ts_now = time.time() if now is None else float(now)
        self.seen_msgs.clear()
        for k, ts in sorted((state.get("seen_msgs") or {}).items(), key=lambda x: float(x[1])):
            if isinstance(ts, (int, float)) and (ts_now - float(ts)) <= self.window_sec * 24:
                self.seen_msgs[str(k)] = float(ts)
        self.seen_hashes.clear()
        for k, ts in sorted((state.get("seen_hashes") or {}).items(), key=lambda x: float(x[1])):
            if isinstance(ts, (int, float)) and (ts_now - float(ts)) <= self.window_sec:
                self.seen_hashes[str(k)] = float(ts)
        self.seen_groups.clear()
        for k, ts in sorted((state.get("seen_groups") or {}).items(), key=lambda x: float(x[1])):
            if isinstance(ts, (int, float)) and (ts_now - float(ts)) <= GROUP_DEDUP_WINDOW_SEC:
                self.seen_groups[str(k)] = float(ts)
        self.cooldowns = {
            str(k): float(v)
            for k, v in (state.get("cooldowns") or {}).items()
            if isinstance(v, (int, float)) and (ts_now - float(v)) <= 86400
        }
        raw_stats = state.get("stats") or {}
        self.stats = {
            "matched": int(raw_stats.get("matched", 0) or 0),
            "pushed_ok": int(raw_stats.get("pushed_ok", 0) or 0),
            "pushed_err": int(raw_stats.get("pushed_err", 0) or 0),
            "rate_limited": int(raw_stats.get("rate_limited", 0) or 0),
            "last_match_at": str(raw_stats.get("last_match_at") or ""),
        }
        self._prune(ts_now)
        self._dirty = False

    def to_state_dict(self, now: float | None = None) -> dict[str, Any]:
        ts_now = time.time() if now is None else float(now)
        self._prune(ts_now)
        return {
            "version": 1,
            "seen_msgs": dict(self.seen_msgs),
            "seen_hashes": dict(self.seen_hashes),
            "seen_groups": dict(self.seen_groups),
            "cooldowns": dict(self.cooldowns),
            "stats": dict(self.stats),
        }

    def mark_saved(self) -> None:
        self._dirty = False

    def _prune(self, now: float) -> None:
        msg_ttl = max(self.window_sec * 6, 21600)
        while self.seen_msgs:
            _, first_ts = next(iter(self.seen_msgs.items()))
            if len(self.seen_msgs) > self.max_entries or (now - first_ts) > msg_ttl:
                self.seen_msgs.popitem(last=False)
            else:
                break

        while self.seen_hashes:
            _, first_ts = next(iter(self.seen_hashes.items()))
            if len(self.seen_hashes) > self.max_entries or (now - first_ts) > self.window_sec:
                self.seen_hashes.popitem(last=False)
            else:
                break

        while self.seen_groups:
            _, first_ts = next(iter(self.seen_groups.items()))
            if len(self.seen_groups) > 500 or (now - first_ts) > GROUP_DEDUP_WINDOW_SEC:
                self.seen_groups.popitem(last=False)
            else:
                break

        stale_cd = [k for k, ts in self.cooldowns.items() if (now - ts) > 86400]
        for k in stale_cd:
            del self.cooldowns[k]

    def try_begin(
        self,
        action: str,
        rule: dict[str, Any],
        ctx: MessageContext,
        now: float | None = None,
    ) -> tuple[DeliveryToken | None, str]:
        """
        检查同一目标（action）是否重复或在冷却中。
        注意：msg_key 与 group_key 按 (action, chat_id, msg_id) 维度去重，
        因此即使多条规则同时命中同一消息，也不会往同一个 QQ 出口重复推两条！
        """
        ts = time.time() if now is None else float(now)
        self._prune(ts)
        rid = str(rule.get("id") or "")

        msg_key = f"{action}:{ctx.chat_id}:{ctx.msg_id}" if ctx.msg_id > 0 else ""
        if msg_key:
            if msg_key in self.pending_keys or msg_key in self.seen_msgs:
                return None, "已推送或在途"

        group_key = f"{action}:{ctx.chat_id}:{ctx.grouped_id}" if ctx.grouped_id else ""
        if group_key:
            if group_key in self.pending_keys:
                return None, "同媒体组在途"
            prev_g = self.seen_groups.get(group_key)
            if prev_g is not None and (ts - prev_g) <= GROUP_DEDUP_WINDOW_SEC:
                return None, "同媒体组已推送"

        hash_key = ""
        if rule.get("dedup_content", True):
            fp = content_fingerprint(ctx)
            if fp:
                # 默认限定同频道去重，显式开启 dedup_cross_chat 才跨频道合并
                if rule.get("dedup_cross_chat", False):
                    hash_key = f"{action}:*:{fp}"
                else:
                    hash_key = f"{action}:{ctx.chat_id}:{fp}"
                if hash_key in self.pending_keys:
                    return None, "相同内容在途"
                prev_h = self.seen_hashes.get(hash_key)
                if prev_h is not None and (ts - prev_h) <= self.window_sec:
                    return None, "窗口内重复内容"

        cooldown_sec = int(rule.get("cooldown_sec", 0) or 0)
        cd_key = f"{action}:{rid}:{ctx.chat_id}" if cooldown_sec > 0 else ""
        if cooldown_sec > 0:
            if cd_key in self.pending_keys:
                return None, "冷却占位中（同规则在途）"
            last_cd = self.cooldowns.get(cd_key)
            if last_cd is not None and (ts - last_cd) < cooldown_sec:
                remain = int(cooldown_sec - (ts - last_cd))
                return None, f"冷却中（剩余 {max(1, remain)}s）"

        # 登记 pending 占槽，避免并发重入与冷却竞态
        for k in (msg_key, group_key, hash_key, cd_key):
            if k:
                self.pending_keys.add(k)

        return (
            DeliveryToken(
                msg_key=msg_key,
                group_key=group_key,
                hash_key=hash_key,
                cd_key=cd_key,
                cooldown_sec=cooldown_sec,
                ts=ts,
            ),
            "",
        )

    def commit(self, token: DeliveryToken) -> None:
        for k in (token.msg_key, token.group_key, token.hash_key, token.cd_key):
            if k:
                self.pending_keys.discard(k)
        if token.msg_key:
            self.seen_msgs[token.msg_key] = token.ts
            self.seen_msgs.move_to_end(token.msg_key)
        if token.group_key:
            self.seen_groups[token.group_key] = token.ts
            self.seen_groups.move_to_end(token.group_key)
        if token.hash_key:
            self.seen_hashes[token.hash_key] = token.ts
            self.seen_hashes.move_to_end(token.hash_key)
        if token.cooldown_sec > 0:
            self.cooldowns[token.cd_key] = token.ts

        self.stats["matched"] = int(self.stats.get("matched", 0)) + 1
        self.stats["pushed_ok"] = int(self.stats.get("pushed_ok", 0)) + 1
        self.stats["last_match_at"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self._dirty = True
        self._prune(token.ts)

    def abort(self, token: DeliveryToken, rate_limited: bool = False) -> None:
        for k in (token.msg_key, token.group_key, token.hash_key, token.cd_key):
            if k:
                self.pending_keys.discard(k)
        if rate_limited:
            self.stats["rate_limited"] = int(self.stats.get("rate_limited", 0)) + 1
        else:
            self.stats["pushed_err"] = int(self.stats.get("pushed_err", 0)) + 1
        self._dirty = True
