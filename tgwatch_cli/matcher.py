from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

MAX_MATCH_CORPUS_CHARS = 8000


def utf16_len(text: str) -> int:
    """按 UTF-16 码元计数，与 JavaScript String.length / qqbot-push 保持一致。"""
    return len(text.encode("utf-16-le")) // 2


def truncate_utf16(text: str, max_units: int, suffix: str = "\n…（已截断）") -> str:
    if max_units <= 0:
        return ""
    if utf16_len(text) <= max_units:
        return text
    suffix_units = utf16_len(suffix)
    if max_units <= suffix_units:
        out_chars: list[str] = []
        used = 0
        for ch in text:
            w = utf16_len(ch)
            if used + w > max_units:
                break
            out_chars.append(ch)
            used += w
        return "".join(out_chars)

    budget = max_units - suffix_units
    out: list[str] = []
    used = 0
    for ch in text:
        w = utf16_len(ch)
        if used + w > budget:
            break
        out.append(ch)
        used += w
    return "".join(out).rstrip() + suffix


def build_message_link(chat_id: int, chat_username: str | None, msg_id: int | None) -> str:
    if not msg_id or msg_id <= 0:
        return ""
    uname = (chat_username or "").strip().lstrip("@")
    if uname:
        return f"https://t.me/{uname}/{msg_id}"
    s = str(chat_id)
    if s.startswith("-100") and len(s) >= 10:
        return f"https://t.me/c/{s[4:]}/{msg_id}"
    return ""


@dataclass
class MessageContext:
    chat_id: int
    chat_title: str = ""
    chat_username: str = ""
    msg_id: int = 0
    text: str = ""
    is_channel_or_group: bool = False
    grouped_id: int | None = None
    entity_urls: list[str] = field(default_factory=list)
    buttons: list[tuple[str, str]] = field(default_factory=list)
    message_link: str = ""

    def build_search_corpus(self, include_hidden: bool = False) -> str:
        parts: list[str] = []
        if self.text:
            parts.append(self.text)
        if include_hidden:
            for url in self.entity_urls:
                if url and url not in self.text:
                    parts.append(url)
            for label, url in self.buttons:
                if label:
                    parts.append(label)
                if url:
                    parts.append(url)
        joined = "\n".join(parts)
        return joined[:MAX_MATCH_CORPUS_CHARS]


@dataclass
class CompiledRule:
    rule: dict[str, Any]
    chat_ids: set[int]
    chat_usernames: set[str]
    keywords_lower: list[str]
    keywords_mode: str
    match_mode: str
    regexes: list[tuple[int, str, re.Pattern[str]]]
    excludes_lower: list[str]
    match_hidden_urls: bool


@dataclass
class MatchResult:
    rule: dict[str, Any]
    reason: str


def compile_rule(rule: dict[str, Any]) -> CompiledRule:
    chat_ids: set[int] = set()
    chat_usernames: set[str] = set()
    for item in rule.get("chats") or []:
        if isinstance(item, int):
            if item < 0:
                chat_ids.add(item)
        else:
            s = str(item).strip()
            if re.fullmatch(r"-\d+", s):
                chat_ids.add(int(s))
            elif s and s != "*":
                chat_usernames.add(s.lstrip("@").lower())

    regexes: list[tuple[int, str, re.Pattern[str]]] = []
    for idx, pat in enumerate(rule.get("regex") or [], 1):
        regexes.append((idx, pat, re.compile(pat, re.IGNORECASE)))

    return CompiledRule(
        rule=rule,
        chat_ids=chat_ids,
        chat_usernames=chat_usernames,
        keywords_lower=[k.lower() for k in (rule.get("keywords") or []) if k],
        keywords_mode=str(rule.get("keywords_mode") or "any").lower(),
        match_mode=str(rule.get("match_mode") or "all").lower(),
        regexes=regexes,
        excludes_lower=[e.lower() for e in (rule.get("exclude") or []) if e],
        match_hidden_urls=bool(rule.get("match_hidden_urls", False)),
    )


def compile_rules(rules: list[dict[str, Any]]) -> list[CompiledRule]:
    return [compile_rule(r) for r in rules if r.get("enabled", True)]


def _chat_matches(compiled: CompiledRule, ctx: MessageContext) -> bool:
    if not compiled.chat_ids and not compiled.chat_usernames:
        return False
    # 硬性安全边界：仅接受频道或群组（chat_id 必须为负），彻底拒绝私聊与 Telegram 官方通知
    if not ctx.is_channel_or_group or ctx.chat_id >= 0:
        return False
    if ctx.chat_id in compiled.chat_ids:
        return True
    uname = (ctx.chat_username or "").strip().lstrip("@").lower()
    if uname and uname in compiled.chat_usernames:
        return True
    return False


def evaluate_rule(compiled: CompiledRule, ctx: MessageContext) -> MatchResult | None:
    if not compiled.rule.get("enabled", True):
        return None
    if not _chat_matches(compiled, ctx):
        return None

    # 跳过无可见文字/caption 的纯媒体消息，防止空推及相册吞字
    if not (ctx.text or "").strip():
        return None

    corpus = ctx.build_search_corpus(include_hidden=compiled.match_hidden_urls)
    corpus_lower = corpus.lower()

    for ex in compiled.excludes_lower:
        if ex in corpus_lower:
            return None

    has_kw = bool(compiled.keywords_lower)
    has_re = bool(compiled.regexes)

    if not has_kw and not has_re:
        return MatchResult(rule=compiled.rule, reason="全部消息")

    kw_ok = False
    kw_reason = ""
    if has_kw:
        if compiled.keywords_mode == "all":
            if all(k in corpus_lower for k in compiled.keywords_lower):
                kw_ok = True
                kw_reason = "关键词(全部)"
        else:
            for orig, low in zip(compiled.rule.get("keywords") or [], compiled.keywords_lower):
                if low in corpus_lower:
                    kw_ok = True
                    kw_reason = f"关键词:{orig}"
                    break

    re_ok = False
    re_reason = ""
    if has_re:
        for idx, pat, regex in compiled.regexes:
            if regex.search(corpus):
                re_ok = True
                # 日志不记录匹配到的具体原文内容（防止泄露兑换码等敏感片段）
                re_reason = f"正则#{idx}"
                break

    if has_kw and has_re:
        if compiled.match_mode == "all":
            if kw_ok and re_ok:
                return MatchResult(rule=compiled.rule, reason=f"{kw_reason} + {re_reason}")
            return None
        if kw_ok:
            return MatchResult(rule=compiled.rule, reason=kw_reason)
        if re_ok:
            return MatchResult(rule=compiled.rule, reason=re_reason)
        return None

    if has_kw and kw_ok:
        return MatchResult(rule=compiled.rule, reason=kw_reason)
    if has_re and re_ok:
        return MatchResult(rule=compiled.rule, reason=re_reason)
    return None


def match_message(
    ctx: MessageContext,
    compiled_rules: list[CompiledRule],
) -> list[MatchResult]:
    if not ctx.is_channel_or_group or ctx.chat_id >= 0:
        return []
    if not (ctx.text or "").strip():
        return []

    results: list[MatchResult] = []
    for compiled in compiled_rules:
        res = evaluate_rule(compiled, ctx)
        if res is not None:
            results.append(res)
    return results


def format_webhook_payload(
    ctx: MessageContext,
    rule: dict[str, Any],
    max_chars: int = 3800,
    include_source_link: bool = False,
) -> dict[str, str]:
    """
    构造兼容 qqbot-push（title+body 总长按 UTF-16 控制）的纯文本原文载荷。
    - 默认仅发送可见正文 + 简短来源标识，不自动展开隐藏 URL/按钮链接到 QQ。
    - 优先保证正文长度，不被尾部信息挤占。
    """
    source_name = ctx.chat_title or (f"@{ctx.chat_username}" if ctx.chat_username else str(ctx.chat_id))
    rule_name = rule.get("name") or rule.get("id") or "tgwatch"
    title = f"[{rule_name}] {source_name}"
    if utf16_len(title) > 120:
        title = truncate_utf16(title, 120, suffix="…")

    main_text = (ctx.text or "").strip()

    footer_parts: list[str] = []
    if ctx.msg_id > 0:
        footer_parts.append(f"来源: {source_name} · #{ctx.msg_id}")
    if include_source_link:
        link = ctx.message_link or build_message_link(ctx.chat_id, ctx.chat_username, ctx.msg_id)
        if link:
            footer_parts.append(f"原文: {link}")
    footer = "\n".join(footer_parts)

    limit = max(200, min(int(max_chars), 4000))
    budget = max(100, limit - utf16_len(title))

    if footer:
        footer_block = "\n\n" + footer
        footer_units = utf16_len(footer_block)
        # 尾部不得挤占正文超过一半预算
        if footer_units <= budget // 2:
            body = truncate_utf16(main_text, budget - footer_units) + footer_block
        else:
            body = truncate_utf16(main_text, budget)
    else:
        body = truncate_utf16(main_text, budget)

    return {
        "title": title,
        "body": body,
        "event": "rule_match",
    }


def extract_telethon_extras(message: Any) -> tuple[list[str], list[tuple[str, str]]]:
    """只读提取 Telethon Message 中的隐藏链接与底部 URL 按钮（仅在规则显式开启时用于匹配）。"""
    entity_urls: list[str] = []
    seen_urls: set[str] = set()
    for ent in getattr(message, "entities", None) or []:
        url = getattr(ent, "url", None)
        if isinstance(url, str) and url.strip():
            u = url.strip()
            if u not in seen_urls:
                seen_urls.add(u)
                entity_urls.append(u)

    buttons: list[tuple[str, str]] = []
    seen_btn: set[tuple[str, str]] = set()
    reply_markup = getattr(message, "reply_markup", None)
    for row in getattr(reply_markup, "rows", None) or []:
        for btn in getattr(row, "buttons", None) or []:
            url = getattr(btn, "url", None)
            if isinstance(url, str) and url.strip():
                label = str(getattr(btn, "text", "") or "").strip()
                item = (label, url.strip())
                if item not in seen_btn:
                    seen_btn.add(item)
                    buttons.append(item)

    return entity_urls, buttons
