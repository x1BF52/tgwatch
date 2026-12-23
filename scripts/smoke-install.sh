#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd -P "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TMP_BASE="$(mktemp -d)"
trap 'rm -rf "$TMP_BASE"' EXIT

export TGWATCH_SKIP_SYSTEMD=1

INST_DIR="$TMP_BASE/install"
BIN_DIR="$TMP_BASE/bin"

echo "==> 1. 隔离安装 (--local, 跳过 venv 联网下载，且隔离 systemd)"
TGWATCH_SKIP_VENV=1 bash "$REPO_DIR/install.sh" --local --dir "$INST_DIR" --bin "$BIN_DIR"
test -f "$INST_DIR/.tgwatch-installed"
test -L "$BIN_DIR/tgwatch"
"$BIN_DIR/tgwatch" -v
"$BIN_DIR/tgwatch" status --json >/dev/null

echo "==> 2. 验证目录权限 0700"
DATA_MODE="$(stat -c '%a' "$INST_DIR/data")"
test "$DATA_MODE" = "700"

echo "==> 3. 拒绝覆盖未标记且含冲突文件的非空目录"
CONFLICT_DIR="$TMP_BASE/conflict"
mkdir -p "$CONFLICT_DIR"
touch "$CONFLICT_DIR/README.md"
if TGWATCH_SKIP_VENV=1 bash "$REPO_DIR/install.sh" --local --dir "$CONFLICT_DIR" --bin "$BIN_DIR" 2>/dev/null; then
  echo "ERROR: 不应允许覆盖未标记且含冲突文件的目录" >&2
  exit 1
fi

echo "==> 4. 隔离更新 (--update --local)"
TGWATCH_SKIP_VENV=1 bash "$REPO_DIR/install.sh" --update --local --dir "$INST_DIR" --bin "$BIN_DIR"

echo "==> 5. 拒绝卸载含 .git 的源码目录"
FAKE_GIT="$TMP_BASE/fake-repo"
mkdir -p "$FAKE_GIT/.git"
printf 'MANAGED_BY=tgwatch\n' > "$FAKE_GIT/.tgwatch-installed"
if bash "$REPO_DIR/install.sh" --uninstall --dir "$FAKE_GIT" --yes 2>/dev/null; then
  echo "ERROR: 不应允许卸载含 .git 的目录" >&2
  exit 1
fi

echo "==> 6. 正常安全卸载 (默认保留 data)"
touch "$INST_DIR/data/keep.marker"
bash "$REPO_DIR/install.sh" --uninstall --dir "$INST_DIR" --bin "$BIN_DIR" --yes
test ! -e "$BIN_DIR/tgwatch"
test ! -e "$INST_DIR/tgwatch"
test -f "$INST_DIR/data/keep.marker"

echo "==> 7. 验证渲染后的 systemd unit 格式"
UNIT_OUT="$TMP_BASE/tgwatch.service"
python3 -c '
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from tgwatch_cli.service import render_service_unit
Path(sys.argv[2]).write_text(render_service_unit(Path("/opt/tgwatch"), Path("/opt/tgwatch/data"), False), encoding="utf-8")
' "$REPO_DIR" "$UNIT_OUT"
grep -Fq "# TGWATCH_INSTALL_DIR=/opt/tgwatch" "$UNIT_OUT"
! grep -Fq "WorkingDirectory=" "$UNIT_OUT"
if command -v systemd-analyze >/dev/null 2>&1; then
  systemd-analyze verify "$UNIT_OUT" 2>&1 | grep -v "not found\|does not exist" || true
fi

echo "==> Smoke install 测试全部通过"
