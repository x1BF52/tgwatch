from __future__ import annotations

import os
import shutil
import signal
import subprocess
from pathlib import Path
from typing import Any

from .config import get_data_dir, get_install_dir, read_lock_pid

SERVICE_NAME = "tgwatch.service"
OWNER_MARKER_PREFIX = "# TGWATCH_INSTALL_DIR="


def _systemd_escape(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("%", "%%")
        .replace("$", "$$")
    )


def is_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0


def has_systemd() -> bool:
    if os.environ.get("TGWATCH_SKIP_SYSTEMD") == "1":
        return False
    if shutil.which("systemctl") is None:
        return False
    return Path("/run/systemd/system").is_dir()


def _systemctl_base() -> list[str]:
    return ["systemctl"] if is_root() else ["systemctl", "--user"]


def service_unit_path() -> Path:
    if is_root():
        return Path("/etc/systemd/system") / SERVICE_NAME
    return Path.home() / ".config" / "systemd" / "user" / SERVICE_NAME


def read_unit_owner(unit: Path | None = None) -> str:
    path = unit or service_unit_path()
    if not path.is_file():
        return ""
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith(OWNER_MARKER_PREFIX):
                return line[len(OWNER_MARKER_PREFIX):].strip()
    except OSError:
        pass
    return ""


def is_unit_owned_by_current(unit: Path | None = None) -> bool:
    owner = read_unit_owner(unit)
    if not owner:
        return False
    try:
        return Path(owner).resolve() == get_install_dir().resolve()
    except OSError:
        return owner == str(get_install_dir().resolve())


def render_service_unit(
    install_dir: Path | None = None,
    data_dir: Path | None = None,
    user_mode: bool | None = None,
) -> str:
    inst = (install_dir or get_install_dir()).resolve()
    data = (data_dir or get_data_dir()).resolve()
    is_user = (not is_root()) if user_mode is None else user_mode

    template_path = inst / "deploy" / SERVICE_NAME
    if template_path.is_file():
        content = template_path.read_text(encoding="utf-8")
    else:
        content = (
            "# TGWATCH_INSTALL_DIR=__RAW_INSTALL_DIR__\n"
            "[Unit]\n"
            "Description=tgwatch - Telegram 频道实时监听与转发服务\n"
            "After=network-online.target\n"
            "Wants=network-online.target\n\n"
            "[Service]\n"
            "Type=simple\n"
            "Environment=TGWATCH_HOME=__DATA_DIR__\n"
            "Environment=PYTHONUNBUFFERED=1\n"
            "ExecStart=__INSTALL_DIR__/tgwatch run\n"
            "ExecReload=/bin/kill -HUP $MAINPID\n"
            "Restart=on-failure\n"
            "RestartSec=5\n"
            "RestartPreventExitStatus=78\n"
            "TimeoutStopSec=30\n"
            "UMask=0077\n"
            "NoNewPrivileges=true\n"
            "PrivateTmp=true\n\n"
            "[Install]\n"
            "WantedBy=__WANTED_BY__\n"
        )

    wanted_by = "default.target" if is_user else "multi-user.target"
    inst_esc = _systemd_escape(str(inst))
    data_esc = _systemd_escape(str(data))
    rendered = (
        content.replace("__RAW_INSTALL_DIR__", str(inst))
        .replace("ExecStart=__INSTALL_DIR__/tgwatch run", f'ExecStart="{inst_esc}/tgwatch" run')
        .replace("Environment=TGWATCH_HOME=__DATA_DIR__", f'Environment="TGWATCH_HOME={data_esc}"')
        .replace("__INSTALL_DIR__", inst_esc)
        .replace("__DATA_DIR__", data_esc)
        .replace("__WANTED_BY__", wanted_by)
    )
    if OWNER_MARKER_PREFIX not in rendered:
        rendered = f"{OWNER_MARKER_PREFIX}{inst}\n{rendered}"
    return rendered


def _run(cmd: list[str], capture: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        check=False,
        text=True,
        capture_output=capture,
    )


def get_service_status() -> dict[str, Any]:
    unit = service_unit_path()
    installed = unit.is_file()
    owner = read_unit_owner(unit) if installed else ""
    owned = is_unit_owned_by_current(unit) if installed else False
    if not has_systemd():
        return {
            "available": False,
            "installed": installed,
            "owned": owned,
            "owner": owner,
            "active": False,
            "enabled": False,
            "state": "no-systemd",
            "pid": 0,
            "unit_path": str(unit),
        }

    base = _systemctl_base()
    active_proc = _run([*base, "is-active", SERVICE_NAME])
    state = (active_proc.stdout or active_proc.stderr or "unknown").strip()
    active = active_proc.returncode == 0 and state == "active"

    enabled_proc = _run([*base, "is-enabled", SERVICE_NAME])
    enabled = enabled_proc.returncode == 0

    pid = 0
    if active:
        pid_proc = _run([*base, "show", "-p", "MainPID", "--value", SERVICE_NAME])
        raw_pid = (pid_proc.stdout or "").strip()
        if raw_pid.isdecimal():
            pid = int(raw_pid)

    return {
        "available": True,
        "installed": installed,
        "owned": owned,
        "owner": owner,
        "active": active,
        "enabled": enabled,
        "state": state,
        "pid": pid,
        "unit_path": str(unit),
    }


def is_service_active() -> bool:
    st = get_service_status()
    return bool(st.get("active") and st.get("owned"))


def install_service(enable: bool = True, start: bool = False) -> tuple[bool, str]:
    if not has_systemd():
        return False, "当前环境未检测到运行中的 systemd，可直接使用 tgwatch run 前台运行"
    unit = service_unit_path()
    if unit.is_file() and not is_unit_owned_by_current(unit):
        other = read_unit_owner(unit) or "未知目录"
        return False, f"检测到已有 {SERVICE_NAME} 归属于其他安装目录 ({other})，拒绝覆盖；请先从原目录卸载服务"

    unit.parent.mkdir(parents=True, exist_ok=True)
    content = render_service_unit()
    unit.write_text(content, encoding="utf-8")
    try:
        os.chmod(unit, 0o644)
    except OSError:
        pass

    base = _systemctl_base()
    r_reload = _run([*base, "daemon-reload"])
    if r_reload.returncode != 0:
        return False, f"systemctl daemon-reload 失败: {(r_reload.stderr or r_reload.stdout).strip()}"

    if enable:
        r_en = _run([*base, "enable", SERVICE_NAME])
        if r_en.returncode != 0:
            return False, f"设置开机自启失败: {(r_en.stderr or r_en.stdout).strip()}"

    if start:
        r_st = _run([*base, "restart", SERVICE_NAME])
        if r_st.returncode != 0:
            return False, f"启动服务失败: {(r_st.stderr or r_st.stdout).strip()}"

    return True, f"已安装 systemd 服务: {unit}"


def uninstall_service() -> tuple[bool, str]:
    unit = service_unit_path()
    if not unit.exists():
        return True, "未发现已安装的 systemd 服务单元"
    if not is_unit_owned_by_current(unit):
        other = read_unit_owner(unit) or "未知目录"
        return True, f"跳过卸载 {SERVICE_NAME}（该服务归属于其他安装目录: {other}）"

    if has_systemd():
        base = _systemctl_base()
        _run([*base, "stop", SERVICE_NAME])
        _run([*base, "disable", SERVICE_NAME])
    try:
        unit.unlink()
    except OSError as exc:
        return False, f"删除服务单元失败: {exc}"
    if has_systemd():
        _run([*_systemctl_base(), "daemon-reload"])
    return True, "已卸载当前实例对应的 systemd 服务"


def service_action(action: str) -> tuple[bool, str]:
    if action not in ("start", "stop", "restart", "reload", "status"):
        return False, f"不支持的服务动作: {action}"
    if not has_systemd():
        return False, "当前环境未检测到运行中的 systemd"
    unit = service_unit_path()
    if action != "status":
        if not unit.is_file():
            return False, "尚未安装 systemd 服务，请先运行: tgwatch service install"
        if not is_unit_owned_by_current(unit):
            other = read_unit_owner(unit) or "未知目录"
            return False, f"当前 {SERVICE_NAME} 归属于其他目录 ({other})，拒绝从本目录操作"

    base = _systemctl_base()
    if action == "status":
        proc = _run([*base, "status", "--no-pager", SERVICE_NAME], capture=False)
        return proc.returncode == 0, ""

    proc = _run([*base, action, SERVICE_NAME])
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        return False, detail or f"systemctl {action} 失败（exit={proc.returncode}）"
    return True, f"已执行: systemctl {action} {SERVICE_NAME}"


def signal_service_refresh_chats() -> tuple[bool, str]:
    st = get_service_status()
    pid = int(st["pid"]) if (st["active"] and st["owned"] and st["pid"]) else 0
    if pid <= 0:
        pid = read_lock_pid("session.lock") or 0
    if pid <= 0:
        return False, "未找到运行中的监听进程 PID"
    try:
        os.kill(pid, signal.SIGUSR1)
        return True, f"已通知运行中监听进程（PID {pid}）刷新频道缓存"
    except OSError as exc:
        return False, f"发送刷新信号失败: {exc}"


def show_journal_logs(lines: int = 50, follow: bool = False) -> int:
    if not has_systemd() or shutil.which("journalctl") is None:
        return 1
    cmd = ["journalctl"]
    if not is_root():
        cmd.append("--user")
    cmd.extend(["-u", SERVICE_NAME, "-n", str(max(1, int(lines))), "--no-pager"])
    if follow:
        cmd.append("-f")
    proc = subprocess.run(cmd, check=False)
    return proc.returncode
