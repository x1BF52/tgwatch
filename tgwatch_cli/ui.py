from __future__ import annotations

import getpass
import os
import sys

from . import __version__


class UserCancelled(Exception):
    """用户在输入时按下 Ctrl+C 或 EOF。"""


def use_color() -> bool:
    try:
        is_tty = bool(sys.stdout.isatty())
    except Exception:
        is_tty = False
    return is_tty and "NO_COLOR" not in os.environ


def _wrap(code: str, text: object) -> str:
    value = str(text)
    if not use_color():
        return value
    return f"\033[{code}m{value}\033[0m"


def red(text: object) -> str:
    return _wrap("31", text)


def green(text: object) -> str:
    return _wrap("32", text)


def yellow(text: object) -> str:
    return _wrap("33", text)


def blue(text: object) -> str:
    return _wrap("34", text)


def cyan(text: object) -> str:
    return _wrap("36", text)


def gray(text: object) -> str:
    return _wrap("90", text)


def bold(text: object) -> str:
    return _wrap("1", text)


def info(message: object) -> None:
    print(cyan(f"[信息] {message}"))


def ok(message: object) -> None:
    print(green(f"[成功] {message}"))


def warn(message: object) -> None:
    print(yellow(f"[提示] {message}"))


def err(message: object) -> None:
    print(red(f"[错误] {message}"), file=sys.stderr)


def hr() -> None:
    print(gray("-" * 52))


def banner() -> None:
    print()
    print(cyan(bold("  tgwatch · Telegram 个人号频道监听与转发工具")))
    print(gray(f"  v{__version__}"))
    print()


def ask(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    try:
        value = input(cyan(f"{prompt}{suffix}: ")).strip()
    except (EOFError, KeyboardInterrupt) as exc:
        raise UserCancelled() from exc
    return value if value else default


def ask_int(
    prompt: str,
    default: int,
    min_val: int | None = None,
    max_val: int | None = None,
) -> int:
    while True:
        raw = ask(prompt, str(default))
        try:
            value = int(raw)
        except (TypeError, ValueError):
            warn("请输入有效整数")
            continue
        if min_val is not None and value < min_val:
            warn(f"数值不能小于 {min_val}")
            continue
        if max_val is not None and value > max_val:
            warn(f"数值不能大于 {max_val}")
            continue
        return value


def ask_secret(prompt: str, keep_existing: bool = False) -> str | None:
    hint = "（留空保持原值，输入不回显）" if keep_existing else "（输入不回显）"
    try:
        value = getpass.getpass(cyan(f"{prompt}{hint}: "))
    except (EOFError, KeyboardInterrupt) as exc:
        raise UserCancelled() from exc
    if value == "" and keep_existing:
        return None
    return value


def pause(message: str = "按回车继续...") -> None:
    try:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            return
        input(gray(f"\n{message}"))
    except (EOFError, KeyboardInterrupt):
        pass


def confirm(prompt: str, default: bool = False) -> bool:
    hint = "[Y/n]" if default else "[y/N]"
    while True:
        raw = ask(f"{prompt} {hint}", "").strip().lower()
        if raw == "":
            return default
        if raw in ("y", "yes", "是"):
            return True
        if raw in ("n", "no", "否"):
            return False
        warn("请输入 y 或 n")
