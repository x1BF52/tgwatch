from __future__ import annotations

import asyncio
import copy
import datetime
import hashlib
import json
import os
import re
import secrets
import shutil
import sys
import tempfile
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any, Callable

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

REDACTED = "***REDACTED***"
INSTALL_MARKER_NAME = ".tgwatch-installed"
LOG_MAX_BYTES = 2 * 1024 * 1024

RULE_ID_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,31}$")
RESERVED_RULE_IDS = {"all"}
VALID_KEYWORDS_MODES = ("any", "all")
VALID_MATCH_MODES = ("all", "any")
VALID_ACTIONS = ("webhook", "tg_saved")
VALID_PROXY_SCHEMES = ("socks5", "socks4", "http")
MAX_REGEX_COUNT = 20
MAX_REGEX_LEN = 256


class ConfigError(RuntimeError):
    """配置文件损坏或结构非法。"""


class StateError(RuntimeError):
    """状态文件损坏或结构非法。"""


def get_install_dir() -> Path:
    return Path(__file__).resolve().parent.parent


def get_data_dir() -> Path:
    env = os.environ.get("TGWATCH_HOME", "").strip()
    if env:
        return Path(env).expanduser().resolve()
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg:
        return (Path(xdg).expanduser() / "tgwatch").resolve()
    return (Path.home() / ".config" / "tgwatch").resolve()


def config_path() -> Path:
    return get_data_dir() / "config.json"


def state_path() -> Path:
    return get_data_dir() / "state.json"


def chats_cache_path() -> Path:
    return get_data_dir() / "chats_cache.json"


def log_dir() -> Path:
    return get_data_dir() / "logs"


def app_log_path() -> Path:
    return log_dir() / "tgwatch.log"


def session_base_path() -> Path:
    return get_data_dir() / "tgwatch"


def session_related_paths() -> list[Path]:
    base = str(session_base_path())
    return [
        Path(f"{base}.session"),
        Path(f"{base}.session-journal"),
        Path(f"{base}.session-wal"),
        Path(f"{base}.session-shm"),
    ]


def ensure_data_dir() -> Path:
    data = get_data_dir()
    logs = log_dir()
    data.mkdir(parents=True, exist_ok=True)
    logs.mkdir(parents=True, exist_ok=True)
    for d in (data, logs):
        try:
            os.chmod(d, 0o700)
        except OSError:
            pass
    return data


def harden_file(path: Path, mode: int = 0o600) -> None:
    try:
        if path.exists():
            os.chmod(path, mode)
    except OSError:
        pass


def default_config() -> dict[str, Any]:
    return {
        "version": 1,
        "telegram": {
            "api_id": 0,
            "api_hash": "",
            "phone": "",
        },
        "proxy": {
            "enabled": False,
            "scheme": "socks5",
            "host": "127.0.0.1",
            "port": 1080,
            "username": "",
            "password": "",
        },
        "notify": {
            "webhook": {
                "enabled": False,
                "url": "",
                "bearer_token": "",
                "headers": {},
                "timeout": 20,
                "max_chars": 3800,
                "include_source_link": False,
            },
            "tg_saved": {
                "enabled": False,
                "target": "me",
            },
        },
        "runtime": {
            "dedup_window_sec": 3600,
            "dedup_max_entries": 2000,
            "webhook_rate_per_min": 6,
            "webhook_burst": 2,
            "max_in_flight": 16,
            "reconnect_min_sec": 3,
            "reconnect_max_sec": 60,
        },
        "rules": [],
    }


def default_state() -> dict[str, Any]:
    return {
        "version": 1,
        "seen_msgs": {},
        "seen_hashes": {},
        "seen_groups": {},
        "cooldowns": {},
        "stats": {
            "matched": 0,
            "pushed_ok": 0,
            "pushed_err": 0,
            "rate_limited": 0,
            "last_match_at": "",
        },
    }


def _require_bool(value: Any, label: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{label} 必须是布尔值 (true / false)")
    return value


def _validate_int_field(parent: dict[str, Any], key: str, min_val: int, max_val: int, label: str) -> None:
    raw = parent.get(key)
    if isinstance(raw, bool) or isinstance(raw, float):
        raise ConfigError(f"{label} 必须是整数")
    try:
        val = int(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{label} 必须是整数") from exc
    if val < min_val or val > max_val:
        raise ConfigError(f"{label} 必须在 {min_val}~{max_val} 之间")
    parent[key] = val


def generate_rule_id(existing_ids: set[str] | None = None, seed: str = "") -> str:
    used = existing_ids or set()
    if seed:
        digest = hashlib.sha256(seed.encode("utf-8", errors="replace")).hexdigest()[:6]
        cand = f"r{digest}"
        if cand not in used and cand not in RESERVED_RULE_IDS:
            return cand
    for _ in range(32):
        rid = f"r{secrets.token_hex(3)}"
        if rid not in used and rid not in RESERVED_RULE_IDS:
            return rid
    return f"r{secrets.token_hex(6)}"


def normalize_chat_ref(value: Any) -> str | int:
    if isinstance(value, bool):
        raise ConfigError("频道标识不能为布尔值")
    if isinstance(value, int):
        if value >= 0:
            raise ConfigError(f"频道数字 ID 必须为负数（如 -100...），收到: {value}")
        return value
    s = str(value).strip()
    if not s:
        raise ConfigError("频道标识不能为空")
    if s == "*":
        raise ConfigError("出于安全边界考虑，不支持 '*' 通配全部会话，请明确指定频道 @用户名 或 -100... ID")
    m_priv = re.match(r"^https?://(?:t\.me|telegram\.me)/c/(\d+)(?:/.*)?$", s, re.IGNORECASE)
    if m_priv:
        return int(f"-100{m_priv.group(1)}")
    m = re.match(r"^https?://(?:t\.me|telegram\.me)/([A-Za-z0-9_]{3,})(?:/.*)?$", s, re.IGNORECASE)
    if m and m.group(1).lower() != "c":
        return f"@{m.group(1)}"
    if re.fullmatch(r"-?\d+", s):
        num = int(s)
        if num >= 0:
            raise ConfigError(f"频道数字 ID 必须为负数（如 -100...），收到: {s}")
        return num
    if s.startswith("@") and re.fullmatch(r"@[A-Za-z][A-Za-z0-9_]{2,}", s):
        return s
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{2,}", s):
        return f"@{s}"
    raise ConfigError(f"无效的频道标识: {s!r}（请使用 @username、-100... ID 或 t.me 链接）")


def normalize_str_list(items: Any, field_name: str) -> list[str]:
    if items is None:
        return []
    if not isinstance(items, list):
        raise ConfigError(f"{field_name} 必须是数组")
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        s = str(item).strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def validate_regex_patterns(patterns: list[str]) -> list[str]:
    if len(patterns) > MAX_REGEX_COUNT:
        raise ConfigError(f"单条规则最多支持 {MAX_REGEX_COUNT} 个正则表达式")
    for pat in patterns:
        if len(pat) > MAX_REGEX_LEN:
            raise ConfigError(f"单个正则表达式长度不能超过 {MAX_REGEX_LEN} 字符")
        try:
            re.compile(pat, re.IGNORECASE)
        except re.error as exc:
            raise ConfigError(f"正则表达式语法错误 ({pat!r}): {exc}") from exc
    return patterns


def normalize_rule(raw: dict[str, Any], existing_ids: set[str] | None = None) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ConfigError("规则项必须是 JSON 对象")

    name = str(raw.get("name") or "").strip()

    raw_chats = raw.get("chats")
    if raw_chats is None:
        chats: list[str | int] = []
    elif isinstance(raw_chats, list):
        chats = []
        seen_chats: set[str] = set()
        for c in raw_chats:
            norm = normalize_chat_ref(c)
            key = str(norm).lower()
            if key not in seen_chats:
                seen_chats.add(key)
                chats.append(norm)
    else:
        raise ConfigError("规则 chats 必须是数组")

    rid = str(raw.get("id") or "").strip()
    if not rid:
        seed = f"{name}|{','.join(str(c) for c in chats)}"
        rid = generate_rule_id(existing_ids, seed=seed)
    if rid.lower() in RESERVED_RULE_IDS or not RULE_ID_RE.match(rid):
        raise ConfigError(f"非法规则 ID: {rid!r}")

    if not name:
        name = rid
    enabled = _require_bool(raw.get("enabled", True), f"规则[{rid}].enabled")

    keywords = normalize_str_list(raw.get("keywords"), "keywords")
    keywords_mode = str(raw.get("keywords_mode") or "any").strip().lower()
    if keywords_mode not in VALID_KEYWORDS_MODES:
        raise ConfigError(f"keywords_mode 必须是 any 或 all，收到: {keywords_mode!r}")

    match_mode = str(raw.get("match_mode") or "all").strip().lower()
    if match_mode not in VALID_MATCH_MODES:
        raise ConfigError(f"match_mode 必须是 all 或 any，收到: {match_mode!r}")

    regex_list = validate_regex_patterns(normalize_str_list(raw.get("regex"), "regex"))
    exclude = normalize_str_list(raw.get("exclude"), "exclude")

    match_hidden_urls = _require_bool(raw.get("match_hidden_urls", False), f"规则[{rid}].match_hidden_urls")
    dedup_content = _require_bool(raw.get("dedup_content", True), f"规则[{rid}].dedup_content")
    dedup_cross_chat = _require_bool(raw.get("dedup_cross_chat", False), f"规则[{rid}].dedup_cross_chat")

    cooldown_raw = raw.get("cooldown_sec", 0)
    if isinstance(cooldown_raw, bool) or isinstance(cooldown_raw, float):
        raise ConfigError("cooldown_sec 必须是整数")
    try:
        cooldown_sec = int(cooldown_raw)
    except (TypeError, ValueError) as exc:
        raise ConfigError("cooldown_sec 必须是整数") from exc
    if cooldown_sec < 0 or cooldown_sec > 86400:
        raise ConfigError("cooldown_sec 必须在 0~86400 之间")

    raw_actions = raw.get("actions")
    if raw_actions is None:
        actions = ["webhook"]
    elif isinstance(raw_actions, list):
        actions = []
        for act in raw_actions:
            s = str(act).strip().lower()
            if s in ("tg", "tg_forward"):
                s = "tg_saved"
            if s not in VALID_ACTIONS:
                raise ConfigError(f"不支持的动作类型: {act!r}（可选: {', '.join(VALID_ACTIONS)}）")
            if s not in actions:
                actions.append(s)
        if not actions:
            raise ConfigError(f"规则[{rid}].actions 不能为空，请至少选择一个推送动作")
    else:
        raise ConfigError("规则 actions 必须是数组")

    return {
        "id": rid,
        "name": name,
        "enabled": enabled,
        "chats": chats,
        "keywords": keywords,
        "keywords_mode": keywords_mode,
        "match_mode": match_mode,
        "regex": regex_list,
        "exclude": exclude,
        "match_hidden_urls": match_hidden_urls,
        "dedup_content": dedup_content,
        "dedup_cross_chat": dedup_cross_chat,
        "cooldown_sec": cooldown_sec,
        "actions": actions,
    }


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(result.get(k), dict):
            result[k] = _deep_merge(result[k], v)
        else:
            result[k] = copy.deepcopy(v)
    return result


def _validate_config_schema(cfg: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(cfg, dict):
        raise ConfigError("配置文件根节点必须是 JSON 对象")
    for sec in ("telegram", "proxy", "notify", "runtime"):
        if sec in cfg and not isinstance(cfg[sec], dict):
            raise ConfigError(f"配置段 {sec} 必须是 JSON 对象")
    merged = _deep_merge(default_config(), cfg)

    notify = merged["notify"]
    # 兼容 v0.1.0 字段 notify.tg_forward -> notify.tg_saved
    if "tg_forward" in notify and isinstance(notify["tg_forward"], dict):
        legacy = notify.pop("tg_forward")
        if "tg_saved" not in cfg.get("notify", {}):
            notify["tg_saved"]["enabled"] = bool(legacy.get("enabled", False))
            notify["tg_saved"]["target"] = str(legacy.get("target") or "me")

    for sub in ("webhook", "tg_saved"):
        if not isinstance(notify.get(sub), dict):
            raise ConfigError(f"配置段 notify.{sub} 必须是 JSON 对象")

    wh = notify["webhook"]
    wh["enabled"] = _require_bool(wh.get("enabled", False), "notify.webhook.enabled")
    wh["include_source_link"] = _require_bool(wh.get("include_source_link", False), "notify.webhook.include_source_link")
    if not isinstance(wh.get("headers"), dict):
        raise ConfigError("notify.webhook.headers 必须是 JSON 对象")
    _validate_int_field(wh, "timeout", 3, 60, "notify.webhook.timeout")
    _validate_int_field(wh, "max_chars", 200, 4000, "notify.webhook.max_chars")

    tgs = notify["tg_saved"]
    tgs["enabled"] = _require_bool(tgs.get("enabled", False), "notify.tg_saved.enabled")
    tgs["target"] = str(tgs.get("target") or "me").strip() or "me"

    rt = merged["runtime"]
    _validate_int_field(rt, "dedup_window_sec", 60, 86400 * 7, "runtime.dedup_window_sec")
    _validate_int_field(rt, "dedup_max_entries", 100, 50000, "runtime.dedup_max_entries")
    _validate_int_field(rt, "webhook_rate_per_min", 1, 60, "runtime.webhook_rate_per_min")
    _validate_int_field(rt, "webhook_burst", 1, 10, "runtime.webhook_burst")
    _validate_int_field(rt, "max_in_flight", 1, 64, "runtime.max_in_flight")
    _validate_int_field(rt, "reconnect_min_sec", 1, 300, "runtime.reconnect_min_sec")
    _validate_int_field(rt, "reconnect_max_sec", 1, 3600, "runtime.reconnect_max_sec")
    if rt["reconnect_max_sec"] < rt["reconnect_min_sec"]:
        rt["reconnect_max_sec"] = rt["reconnect_min_sec"]

    proxy = merged["proxy"]
    proxy["enabled"] = _require_bool(proxy.get("enabled", False), "proxy.enabled")
    scheme = str(proxy.get("scheme") or "socks5").strip().lower()
    if scheme not in VALID_PROXY_SCHEMES:
        raise ConfigError(f"不支持的代理协议: {scheme!r}")
    proxy["scheme"] = scheme
    _validate_int_field(proxy, "port", 1, 65535, "proxy.port")

    raw_rules = merged.get("rules")
    if not isinstance(raw_rules, list):
        raise ConfigError("配置项 rules 必须是数组")

    seen_ids: set[str] = set()
    normalized_rules: list[dict[str, Any]] = []
    for item in raw_rules:
        rule = normalize_rule(item, seen_ids)
        if rule["id"] in seen_ids:
            raise ConfigError(f"存在重复的规则 ID: {rule['id']}")
        seen_ids.add(rule["id"])
        normalized_rules.append(rule)
    merged["rules"] = normalized_rules
    return merged


def _backup_corrupt_file(path: Path) -> Path | None:
    if not path.exists():
        return None
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    bak = path.with_name(f"{path.name}.bak.{ts}")
    try:
        shutil.copy2(path, bak)
        harden_file(bak, 0o600)
        print(f"[提示] 已备份异常文件至: {bak}", file=sys.stderr)
        return bak
    except OSError:
        return None


def atomic_write_json(path: Path, data: Any, mode: int = 0o600) -> None:
    ensure_data_dir()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            try:
                os.fchmod(fh.fileno(), mode)
            except OSError:
                pass
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        harden_file(path, mode)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


@contextmanager
def file_lock(name: str, non_blocking: bool = False):
    ensure_data_dir()
    lock_file = get_data_dir() / name
    fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o600)
    harden_file(lock_file, 0o600)
    acquired = False
    try:
        if fcntl is not None:
            flags = fcntl.LOCK_EX | (fcntl.LOCK_NB if non_blocking else 0)
            try:
                fcntl.flock(fd, flags)
                acquired = True
            except BlockingIOError:
                acquired = False
        else:
            acquired = True
        yield acquired
    finally:
        try:
            if acquired and fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def read_lock_pid(name: str) -> int | None:
    path = get_data_dir() / name
    if not path.exists():
        return None
    try:
        raw = path.read_text(encoding="utf-8", errors="replace").strip()
        if raw.isdecimal():
            pid = int(raw)
            return pid if pid > 0 else None
    except OSError:
        pass
    return None


@asynccontextmanager
async def async_file_lock(name: str, non_blocking: bool = False, write_pid: bool = False):
    ensure_data_dir()
    lock_file = get_data_dir() / name
    fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o600)
    harden_file(lock_file, 0o600)
    acquired = False
    try:
        if fcntl is not None:
            flags = fcntl.LOCK_EX | (fcntl.LOCK_NB if non_blocking else 0)
            try:
                await asyncio.to_thread(fcntl.flock, fd, flags)
                acquired = True
            except BlockingIOError:
                acquired = False
        else:
            acquired = True
        if acquired and write_pid:
            try:
                os.ftruncate(fd, 0)
                os.lseek(fd, 0, os.SEEK_SET)
                os.write(fd, f"{os.getpid()}\n".encode("ascii"))
            except OSError:
                pass
        yield acquired
    finally:
        try:
            if acquired and write_pid:
                try:
                    os.ftruncate(fd, 0)
                except OSError:
                    pass
            if acquired and fcntl is not None:
                await asyncio.to_thread(fcntl.flock, fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def is_lock_held(name: str) -> bool:
    with file_lock(name, non_blocking=True) as acquired:
        return not acquired


def load_config(allow_missing: bool = True) -> dict[str, Any]:
    path = config_path()
    if not path.exists():
        if allow_missing:
            return default_config()
        raise ConfigError(f"配置文件不存在: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        _backup_corrupt_file(path)
        raise ConfigError(f"配置文件解析失败 ({path}): {exc}") from exc
    return _validate_config_schema(raw)


def save_config(cfg: dict[str, Any]) -> dict[str, Any]:
    validated = _validate_config_schema(cfg)
    atomic_write_json(config_path(), validated, mode=0o600)
    return validated


def update_config(mutator: Callable[[dict[str, Any]], Any]) -> dict[str, Any]:
    with file_lock("config.lock"):
        cfg = load_config(allow_missing=True)
        mutator(cfg)
        return save_config(cfg)


def load_state() -> dict[str, Any]:
    path = state_path()
    if not path.exists():
        return default_state()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("root must be object")
        for key in ("seen_msgs", "seen_hashes", "seen_groups", "cooldowns", "stats"):
            if key in raw and not isinstance(raw[key], dict):
                raise ValueError(f"{key} must be object")
        return _deep_merge(default_state(), raw)
    except Exception as exc:
        _backup_corrupt_file(path)
        raise StateError(f"状态文件解析失败 ({path}): {exc}") from exc


def save_state(state: dict[str, Any]) -> None:
    with file_lock("state.lock"):
        atomic_write_json(state_path(), state, mode=0o600)


def load_chats_cache() -> dict[str, Any]:
    path = chats_cache_path()
    if not path.exists():
        return {"updated_at": "", "chats": []}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("chats"), list):
            return raw
    except Exception:
        pass
    return {"updated_at": "", "chats": []}


def save_chats_cache(chats: list[dict[str, Any]]) -> None:
    payload = {
        "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "chats": chats,
    }
    with file_lock("chats_cache.lock"):
        atomic_write_json(chats_cache_path(), payload, mode=0o600)


def redact_config(cfg: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(cfg)
    tg = out.get("telegram")
    if isinstance(tg, dict):
        for key in ("api_hash", "phone"):
            if tg.get(key):
                tg[key] = REDACTED
    proxy = out.get("proxy")
    if isinstance(proxy, dict) and proxy.get("password"):
        proxy["password"] = REDACTED
    wh = out.get("notify", {}).get("webhook")
    if isinstance(wh, dict):
        for key in ("url", "bearer_token"):
            if wh.get(key):
                wh[key] = REDACTED
        headers = wh.get("headers")
        if isinstance(headers, dict):
            wh["headers"] = {k: (REDACTED if v else v) for k, v in headers.items()}
    return out


def find_rule(cfg: dict[str, Any], key: str) -> tuple[int, dict[str, Any]] | None:
    rules = cfg.get("rules") or []
    needle = str(key).strip()
    if not needle:
        return None
    for idx, r in enumerate(rules):
        if r.get("id") == needle:
            return idx, r
    if needle.isdecimal():
        pos = int(needle) - 1
        if 0 <= pos < len(rules):
            return pos, rules[pos]
    for idx, r in enumerate(rules):
        if r.get("name") == needle:
            return idx, r
    return None


def append_log(level: str, message: str) -> None:
    ensure_data_dir()
    path = app_log_path()
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] [{level.upper()}] {message}\n"
    with file_lock("log.lock"):
        try:
            if path.exists() and path.stat().st_size >= LOG_MAX_BYTES:
                rotated = path.with_name(f"{path.name}.1")
                os.replace(path, rotated)
                harden_file(rotated, 0o600)
        except OSError:
            pass
        fd = os.open(str(path), os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
        try:
            os.write(fd, line.encode("utf-8", errors="replace"))
        finally:
            os.close(fd)
        harden_file(path, 0o600)


def read_install_meta(install_dir: Path | None = None) -> dict[str, str]:
    base = install_dir or get_install_dir()
    marker = base / INSTALL_MARKER_NAME
    meta: dict[str, str] = {}
    if not marker.is_file():
        return meta
    try:
        for line in marker.read_text(encoding="utf-8").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                meta[k.strip()] = v.strip()
    except OSError:
        pass
    return meta


def find_bin_dir(install_dir: Path | None = None) -> Path | None:
    base = (install_dir or get_install_dir()).resolve()
    meta = read_install_meta(base)
    if meta.get("BIN_DIR"):
        return Path(meta["BIN_DIR"]).expanduser()
    for candidate in (Path("/usr/local/bin/tgwatch"), Path.home() / ".local" / "bin" / "tgwatch"):
        try:
            if candidate.is_symlink() and candidate.resolve() == (base / "tgwatch").resolve():
                return candidate.parent
        except OSError:
            continue
    return None


def build_install_command(action: str, yes: bool = False) -> list[str]:
    install_dir = get_install_dir().resolve()
    script = install_dir / "install.sh"
    cmd = ["bash", str(script), f"--{action}", "--dir", str(install_dir)]
    bin_dir = find_bin_dir(install_dir)
    if bin_dir is not None:
        cmd.extend(["--bin", str(bin_dir)])
    if yes:
        cmd.append("--yes")
    return cmd
