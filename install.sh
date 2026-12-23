#!/usr/bin/env bash
set -euo pipefail

REPO="${TGWATCH_REPO:-x1BF52/tgwatch}"
BRANCH="${TGWATCH_BRANCH:-main}"
GH_PROXY="${TGWATCH_GH_PROXY:-}"
PIP_INDEX="${TGWATCH_PIP_INDEX:-}"

REPO_EXPLICIT=0
BRANCH_EXPLICIT=0
[[ -n "${TGWATCH_REPO:-}" ]] && REPO_EXPLICIT=1
[[ -n "${TGWATCH_BRANCH:-}" ]] && BRANCH_EXPLICIT=1

if [[ "$(id -u)" -eq 0 ]]; then
  INSTALL_DIR="/opt/tgwatch"
  BIN_DIR="/usr/local/bin"
else
  INSTALL_DIR="$HOME/.local/share/tgwatch"
  BIN_DIR="$HOME/.local/bin"
fi

MODE="install"
LOCAL=0
ASSUME_YES=0
DIR_EXPLICIT=0
BIN_EXPLICIT=0
TMP_DIR=""
SRC_DIR=""
MARKER_FILE=".tgwatch-installed"

MANAGED_CODE_ENTRIES=(
  "tgwatch"
  "install.sh"
  "requirements.txt"
  "README.md"
  "deploy"
  "tgwatch_cli"
)

MANAGED_ALL_ENTRIES=(
  "tgwatch"
  "install.sh"
  "requirements.txt"
  "README.md"
  "deploy"
  "tgwatch_cli"
  "venv"
  "$MARKER_FILE"
)

cleanup() {
  if [[ -n "$TMP_DIR" && -d "$TMP_DIR" ]]; then
    rm -rf "$TMP_DIR"
  fi
}
trap cleanup EXIT

info() { printf '[信息] %s\n' "$*"; }
ok() { printf '\033[32m[成功] %s\033[0m\n' "$*"; }
warn() { printf '\033[33m[提示] %s\033[0m\n' "$*"; }
err() { printf '\033[31m[错误] %s\033[0m\n' "$*" >&2; }

usage() {
  cat <<'EOF'
tgwatch 安装 / 更新 / 卸载脚本（Debian / systemd）

用法:
  bash install.sh [选项]

选项:
  --dir <path>        指定安装目录（默认 root: /opt/tgwatch，非 root: ~/.local/share/tgwatch）
  --bin <path>        指定命令软链接目录（默认 root: /usr/local/bin，非 root: ~/.local/bin）
  --repo <owner/repo> GitHub 仓库（默认 x1BF52/tgwatch，也可用 TGWATCH_REPO）
  --branch <name>     GitHub 分支或标签（默认 main，也可用 TGWATCH_BRANCH）
  --gh-proxy <url>    GitHub 下载代理前缀（仅 HTTPS，也可用 TGWATCH_GH_PROXY）
  --pip-index <url>   pip 镜像源（也可用 TGWATCH_PIP_INDEX）
  --local             从当前脚本所在目录复制文件，不联网下载源码
  --update            更新已安装的 tgwatch（保留 data 目录，失败自动回滚）
  --uninstall         卸载 tgwatch
  --yes, -y           非交互自动确认
  -h, --help          显示帮助
EOF
}

normalize_path() {
  local p="${1:-}"
  if [[ -z "$p" ]]; then
    err "路径不能为空"
    return 1
  fi
  if [[ "$p" == *$'\n'* || "$p" == *$'\r'* ]]; then
    err "路径不能包含换行符"
    return 1
  fi
  case "$p" in
    "~") p="$HOME" ;;
    "~/"*) p="$HOME/${p#~/}" ;;
    /*) ;;
    *) p="$PWD/$p" ;;
  esac
  if [[ -d "$p" ]]; then
    (cd -P "$p" && pwd)
    return 0
  fi
  local -a parts=() stack=()
  local IFS='/' seg=""
  read -r -a parts <<< "$p"
  for seg in "${parts[@]}"; do
    if [[ -z "$seg" || "$seg" == "." ]]; then
      continue
    elif [[ "$seg" == ".." ]]; then
      if [[ ${#stack[@]} -gt 0 ]]; then
        unset 'stack[${#stack[@]}-1]'
        stack=("${stack[@]+"${stack[@]}"}")
      fi
    else
      stack+=("$seg")
    fi
  done
  local joined=""
  if [[ ${#stack[@]} -eq 0 ]]; then
    joined="/"
  else
    for seg in "${stack[@]}"; do
      joined+="/$seg"
    done
  fi
  local dir base
  dir="$(dirname "$joined")"
  base="$(basename "$joined")"
  if [[ "$joined" != "/" && -d "$dir" ]]; then
    dir="$(cd -P "$dir" && pwd)"
    if [[ "$dir" == "/" ]]; then
      printf '/%s\n' "$base"
    else
      printf '%s/%s\n' "$dir" "$base"
    fi
    return 0
  fi
  printf '%s\n' "$joined"
}

is_unsafe_dir() {
  local d="${1:-}"
  local norm_home=""
  norm_home="$(normalize_path "${HOME:-/nonexistent}" 2>/dev/null || printf '%s' "${HOME:-}")"
  case "$d" in
    ""|"/"|"/opt"|"/usr"|"/usr/local"|"/etc"|"/var"|"/tmp"|"/root"|"/home"|"/bin"|"/sbin")
      return 0
      ;;
  esac
  if [[ -n "$norm_home" && "$d" == "$norm_home" ]]; then
    return 0
  fi
  return 1
}

has_install_marker() {
  local dir="$1"
  [[ -f "$dir/$MARKER_FILE" ]] && grep -qx 'MANAGED_BY=tgwatch' "$dir/$MARKER_FILE" 2>/dev/null
}

load_install_meta() {
  local dir="$1"
  local mf="$dir/$MARKER_FILE"
  has_install_marker "$dir" || return 0
  local k v
  while IFS='=' read -r k v; do
    case "$k" in
      BIN_DIR)
        if [[ "$BIN_EXPLICIT" -eq 0 && -n "$v" ]]; then
          BIN_DIR="$v"
        fi
        ;;
      REPO)
        if [[ "$REPO_EXPLICIT" -eq 0 && -n "$v" ]]; then
          REPO="$v"
        fi
        ;;
      BRANCH)
        if [[ "$BRANCH_EXPLICIT" -eq 0 && -n "$v" ]]; then
          BRANCH="$v"
        fi
        ;;
    esac
  done < "$mf"
}

write_install_meta() {
  local dir="$1"
  local tmp_m="$dir/.${MARKER_FILE}.tmp.$$"
  printf 'MANAGED_BY=tgwatch\nINSTALL_DIR=%s\nBIN_DIR=%s\nREPO=%s\nBRANCH=%s\n' \
    "$dir" "$BIN_DIR" "$REPO" "$BRANCH" > "$tmp_m"
  chmod 644 "$tmp_m" 2>/dev/null || true
  mv -f "$tmp_m" "$dir/$MARKER_FILE"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dir) INSTALL_DIR="${2:?--dir 需要路径}"; DIR_EXPLICIT=1; shift 2 ;;
    --dir=*) INSTALL_DIR="${1#*=}"; DIR_EXPLICIT=1; shift ;;
    --bin) BIN_DIR="${2:?--bin 需要路径}"; BIN_EXPLICIT=1; shift 2 ;;
    --bin=*) BIN_DIR="${1#*=}"; BIN_EXPLICIT=1; shift ;;
    --repo) REPO="${2:?--repo 需要仓库名}"; REPO_EXPLICIT=1; shift 2 ;;
    --repo=*) REPO="${1#*=}"; REPO_EXPLICIT=1; shift ;;
    --branch) BRANCH="${2:?--branch 需要分支名}"; BRANCH_EXPLICIT=1; shift 2 ;;
    --branch=*) BRANCH="${1#*=}"; BRANCH_EXPLICIT=1; shift ;;
    --gh-proxy) GH_PROXY="${2:?--gh-proxy 需要 URL}"; shift 2 ;;
    --gh-proxy=*) GH_PROXY="${1#*=}"; shift ;;
    --pip-index) PIP_INDEX="${2:?--pip-index 需要 URL}"; shift 2 ;;
    --pip-index=*) PIP_INDEX="${1#*=}"; shift ;;
    --local) LOCAL=1; shift ;;
    --update) MODE="update"; shift ;;
    --uninstall) MODE="uninstall"; shift ;;
    --yes|-y) ASSUME_YES=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) err "未知参数: $1"; usage; exit 2 ;;
  esac
done

SCRIPT_PATH="${BASH_SOURCE[0]:-}"
SCRIPT_DIR=""
if [[ -n "$SCRIPT_PATH" && -f "$SCRIPT_PATH" ]]; then
  SCRIPT_DIR="$(cd -P "$(dirname "$SCRIPT_PATH")" && pwd)"
fi

if [[ "$MODE" != "install" && "$DIR_EXPLICIT" -eq 0 && -n "$SCRIPT_DIR" ]]; then
  if has_install_marker "$SCRIPT_DIR"; then
    INSTALL_DIR="$SCRIPT_DIR"
  fi
fi

validate_meta_value() {
  local label="$1" val="$2"
  if [[ -z "$val" || "$val" == *$'\n'* || "$val" == *$'\r'* || "$val" == *"="* || "$val" =~ [[:space:]] ]]; then
    err "非法参数 $label: 不能包含空白、换行或等号"
    exit 1
  fi
}

INSTALL_DIR="$(normalize_path "$INSTALL_DIR")"
load_install_meta "$INSTALL_DIR"
BIN_DIR="$(normalize_path "$BIN_DIR")"
validate_meta_value "REPO" "$REPO"
validate_meta_value "BRANCH" "$BRANCH"

if [[ -n "$GH_PROXY" ]]; then
  if [[ "$GH_PROXY" != https://* ]]; then
    err "--gh-proxy 仅允许使用 https:// 协议"
    exit 1
  fi
  warn "已启用 GitHub 下载代理（$GH_PROXY），请仅使用你信任的代理"
fi

if is_unsafe_dir "$INSTALL_DIR"; then
  err "拒绝操作不安全的目标目录: $INSTALL_DIR"
  exit 1
fi

run_priv() {
  if [[ "$(id -u)" -eq 0 ]]; then
    "$@"
  elif command -v sudo >/dev/null 2>&1; then
    sudo "$@"
  else
    err "需要 root 权限或 sudo 以执行: $*"
    return 1
  fi
}

ensure_debian_deps() {
  local need_pkgs=()
  if ! command -v python3 >/dev/null 2>&1; then
    need_pkgs+=("python3")
  fi
  if ! python3 -c "import venv, ensurepip" >/dev/null 2>&1; then
    need_pkgs+=("python3-venv")
  fi
  if [[ "$LOCAL" -eq 0 ]] && ! command -v curl >/dev/null 2>&1; then
    need_pkgs+=("curl")
  fi
  if ! command -v tar >/dev/null 2>&1; then
    need_pkgs+=("tar")
  fi
  if [[ ! -d /etc/ssl/certs ]]; then
    need_pkgs+=("ca-certificates")
  fi

  if [[ ${#need_pkgs[@]} -eq 0 ]]; then
    return 0
  fi

  if command -v apt-get >/dev/null 2>&1; then
    info "安装缺失的 Debian 系统依赖（不装 gcc / python3-pip）: ${need_pkgs[*]}"
    run_priv env DEBIAN_FRONTEND=noninteractive apt-get update -qq
    run_priv env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "${need_pkgs[@]}"
  else
    warn "未检测到 apt-get，请自行确认已安装: ${need_pkgs[*]}"
  fi
}

check_python_version() {
  local py="${1:-python3}"
  "$py" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" 2>/dev/null
}

validate_source_dir() {
  local d="$1"
  [[ -f "$d/tgwatch" && -f "$d/requirements.txt" && -f "$d/tgwatch_cli/__init__.py" ]]
}

prepare_source() {
  if [[ "$LOCAL" -eq 1 ]]; then
    if [[ -z "$SCRIPT_DIR" ]] || ! validate_source_dir "$SCRIPT_DIR"; then
      err "--local 模式需要脚本位于完整 tgwatch 源码目录内"
      exit 1
    fi
    SRC_DIR="$SCRIPT_DIR"
    return 0
  fi

  TMP_DIR="$(mktemp -d)"
  local archive="$TMP_DIR/src.tar.gz"
  local urls=()
  local proxy_trimmed="${GH_PROXY%/}"
  local ref_paths=("archive/refs/heads/${BRANCH}.tar.gz" "archive/refs/tags/${BRANCH}.tar.gz")
  local rp=""
  for rp in "${ref_paths[@]}"; do
    local raw_url="https://github.com/${REPO}/${rp}"
    if [[ -n "$proxy_trimmed" ]]; then
      if [[ "$proxy_trimmed" == */gh ]]; then
        urls+=("${proxy_trimmed}/${REPO}/${rp}")
      else
        urls+=("${proxy_trimmed}/${raw_url}")
      fi
    else
      urls+=("$raw_url")
    fi
  done

  local downloaded=0
  local u=""
  for u in "${urls[@]}"; do
    info "下载源码包: $u"
    if curl -fsSL --proto '=https' --proto-redir '=https' --connect-timeout 15 --max-time 60 --retry 2 -o "$archive" "$u"; then
      downloaded=1
      break
    fi
  done
  if [[ "$downloaded" -ne 1 ]]; then
    err "下载源码失败，请检查网络或配置 --gh-proxy"
    exit 1
  fi

  mkdir -p "$TMP_DIR/extract"
  tar -xzf "$archive" -C "$TMP_DIR/extract"
  local extracted
  extracted="$(find "$TMP_DIR/extract" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
  if [[ -z "$extracted" ]] || ! validate_source_dir "$extracted"; then
    err "解压后的源码包校验失败"
    exit 1
  fi
  SRC_DIR="$extracted"
}

VENV_BAK_DIR=""

restore_venv_backup() {
  local target_dir="$1"
  if [[ -n "$VENV_BAK_DIR" && -d "$VENV_BAK_DIR" ]]; then
    warn "正在回滚 Python 虚拟环境..."
    rm -rf "$target_dir/venv"
    mv "$VENV_BAK_DIR" "$target_dir/venv"
    VENV_BAK_DIR=""
  fi
}

cleanup_venv_backup() {
  if [[ -n "$VENV_BAK_DIR" && -d "$VENV_BAK_DIR" ]]; then
    rm -rf "$VENV_BAK_DIR"
    VENV_BAK_DIR=""
  fi
}

setup_or_update_venv() {
  local target_dir="$1"
  local venv_dir="$target_dir/venv"
  local pip_args=("--disable-pip-version-check" "--no-input")
  if [[ -n "$PIP_INDEX" ]]; then
    pip_args+=("-i" "$PIP_INDEX")
  fi

  if [[ "${TGWATCH_SKIP_VENV:-0}" == "1" ]]; then
    warn "已设置 TGWATCH_SKIP_VENV=1，跳过虚拟环境安装"
    return 0
  fi

  if ! check_python_version python3; then
    err "需要 Python 3.10 或更高版本"
    return 1
  fi

  local need_new_venv=0
  if [[ ! -x "$venv_dir/bin/python" ]] || ! check_python_version "$venv_dir/bin/python"; then
    need_new_venv=1
  fi

  if [[ "$need_new_venv" -eq 1 ]]; then
    local new_venv="$target_dir/venv.new.$$"
    rm -rf "$new_venv"
    info "创建 Python 虚拟环境..."
    if ! python3 -m venv "$new_venv"; then
      rm -rf "$new_venv"
      err "创建虚拟环境失败，现有程序未修改"
      return 1
    fi
    info "安装 Python 依赖..."
    if ! "$new_venv/bin/python" -m pip install "${pip_args[@]}" -r "$SRC_DIR/requirements.txt"; then
      rm -rf "$new_venv"
      err "Python 依赖安装失败，现有程序未修改"
      return 1
    fi
    if [[ -d "$venv_dir" ]]; then
      VENV_BAK_DIR="$target_dir/venv.old.$$"
      rm -rf "$VENV_BAK_DIR"
      mv "$venv_dir" "$VENV_BAK_DIR"
    fi
    mv "$new_venv" "$venv_dir"
  else
    # 更新模式下先备份旧 venv，若依赖更新或后续校验失败可完整回滚
    if [[ "$MODE" == "update" && -d "$venv_dir" ]]; then
      VENV_BAK_DIR="$target_dir/venv.old.$$"
      rm -rf "$VENV_BAK_DIR"
      cp -a "$venv_dir" "$VENV_BAK_DIR"
    fi
    info "更新虚拟环境依赖..."
    if ! "$venv_dir/bin/python" -m pip install "${pip_args[@]}" -r "$SRC_DIR/requirements.txt"; then
      restore_venv_backup "$target_dir"
      err "Python 依赖更新失败，已回滚虚拟环境"
      return 1
    fi
  fi
}

snapshot_code_backup() {
  local dir="$1"
  local bak_dir="$TMP_DIR/code-backup"
  mkdir -p "$bak_dir"
  local entry=""
  for entry in "${MANAGED_CODE_ENTRIES[@]}"; do
    if [[ -e "$dir/$entry" ]]; then
      cp -a "$dir/$entry" "$bak_dir/$entry"
    fi
  done
}

restore_code_backup() {
  local dir="$1"
  local bak_dir="$TMP_DIR/code-backup"
  [[ -d "$bak_dir" ]] || return 0
  warn "正在回滚到更新前的代码版本..."
  local entry=""
  for entry in "${MANAGED_CODE_ENTRIES[@]}"; do
    rm -rf "$dir/$entry"
    if [[ -e "$bak_dir/$entry" ]]; then
      cp -a "$bak_dir/$entry" "$dir/$entry"
    fi
  done
}

install_code_from_dir() {
  local src="$1"
  local dst="$2"
  mkdir -p "$dst"
  if [[ "$src" == "$dst" ]]; then
    chmod +x "$dst/tgwatch" "$dst/install.sh"
    return 0
  fi

  local stage="$dst/.tgwatch_stage.$$"
  rm -rf "$stage"
  mkdir -p "$stage"
  local entry=""
  for entry in "${MANAGED_CODE_ENTRIES[@]}"; do
    if [[ -e "$src/$entry" ]]; then
      cp -a "$src/$entry" "$stage/$entry"
    fi
  done
  find "$stage" -type d -name '__pycache__' -exec rm -rf {} + 2>/dev/null || true
  find "$stage" -type f -name '*.pyc' -delete 2>/dev/null || true

  for entry in "${MANAGED_CODE_ENTRIES[@]}"; do
    if [[ -e "$stage/$entry" ]]; then
      rm -rf "$dst/$entry"
      mv "$stage/$entry" "$dst/$entry"
    fi
  done
  rm -rf "$stage"
  chmod +x "$dst/tgwatch" "$dst/install.sh"
}

smoke_check_install() {
  local dst="$1"
  "$dst/tgwatch" -v >/dev/null
  local py="python3"
  if [[ -x "$dst/venv/bin/python" ]]; then
    py="$dst/venv/bin/python"
  fi
  "$py" -c 'import sys; sys.path.insert(0, sys.argv[1]); import tgwatch_cli, tgwatch_cli.__main__, tgwatch_cli.watcher, tgwatch_cli.notify, tgwatch_cli.matcher' "$dst"
  if [[ "${TGWATCH_SMOKE_SKIP_DEPS:-0}" != "1" && "${TGWATCH_SKIP_VENV:-0}" != "1" ]]; then
    "$py" -c 'import telethon, python_socks'
  fi
}

install_symlink() {
  mkdir -p "$BIN_DIR"
  local link="$BIN_DIR/tgwatch"
  if [[ -e "$link" && ! -L "$link" ]]; then
    warn "$link 已存在且不是软链接，跳过覆盖"
    return 0
  fi
  ln -sfn "$INSTALL_DIR/tgwatch" "$link"
  ok "已创建命令链接: $link -> $INSTALL_DIR/tgwatch"
}

remove_symlink_if_ours() {
  local link="$BIN_DIR/tgwatch"
  if [[ ! -L "$link" ]]; then
    return 0
  fi
  local raw_target real_target expected
  raw_target="$(readlink "$link" || true)"
  real_target="$(readlink -f "$link" 2>/dev/null || true)"
  expected="$INSTALL_DIR/tgwatch"
  if [[ "$raw_target" == "$expected" || "$real_target" == "$expected" ]]; then
    rm -f "$link"
    ok "已移除命令链接: $link"
  fi
}

unit_owned_by_install_dir() {
  local dir="$1"
  local unit_file=""
  if [[ "$(id -u)" -eq 0 ]]; then
    unit_file="/etc/systemd/system/tgwatch.service"
  else
    unit_file="$HOME/.config/systemd/user/tgwatch.service"
  fi
  [[ -f "$unit_file" ]] && grep -Fqx "# TGWATCH_INSTALL_DIR=$dir" "$unit_file" 2>/dev/null
}

do_install_or_update() {
  if [[ "$MODE" == "update" ]]; then
    if [[ -e "$INSTALL_DIR/.git" ]]; then
      err "检测到源码仓库（存在 .git），请直接使用 git pull 更新而非 install.sh --update"
      exit 1
    fi
    if ! has_install_marker "$INSTALL_DIR"; then
      err "目录 $INSTALL_DIR 缺少归属标记 $MARKER_FILE，拒绝覆盖更新"
      exit 1
    fi
  else
    if [[ -e "$INSTALL_DIR/.git" && "$LOCAL" -eq 0 ]]; then
      err "目标目录 $INSTALL_DIR 是 git 仓库，拒绝直接覆盖"
      exit 1
    fi
    if [[ -d "$INSTALL_DIR" && ! -e "$INSTALL_DIR/.git" ]] && ! has_install_marker "$INSTALL_DIR"; then
      local conflict_entry=""
      for conflict_entry in "${MANAGED_CODE_ENTRIES[@]}"; do
        if [[ -e "$INSTALL_DIR/$conflict_entry" && "$INSTALL_DIR" != "$SCRIPT_DIR" ]]; then
          err "目标目录 $INSTALL_DIR 未包含归属标记且已存在同名文件 ($conflict_entry)，拒绝覆盖"
          exit 1
        fi
      done
    fi
  fi

  ensure_debian_deps
  prepare_source

  if [[ -z "$TMP_DIR" ]]; then
    TMP_DIR="$(mktemp -d)"
  fi

  local svc_was_active=0
  if [[ "$MODE" == "update" && "${TGWATCH_SKIP_SYSTEMD:-0}" != "1" ]] && unit_owned_by_install_dir "$INSTALL_DIR"; then
    if command -v systemctl >/dev/null 2>&1 && [[ -d /run/systemd/system ]]; then
      if [[ "$(id -u)" -eq 0 ]] && systemctl is-active --quiet tgwatch.service 2>/dev/null; then
        svc_was_active=1
      elif [[ "$(id -u)" -ne 0 ]] && systemctl --user is-active --quiet tgwatch.service 2>/dev/null; then
        svc_was_active=1
      fi
    fi
  fi
  if [[ "$MODE" == "update" ]]; then
    snapshot_code_backup "$INSTALL_DIR"
  fi

  mkdir -p "$INSTALL_DIR/data" "$INSTALL_DIR/data/logs"
  chmod 700 "$INSTALL_DIR/data" "$INSTALL_DIR/data/logs"

  if ! setup_or_update_venv "$INSTALL_DIR"; then
    exit 1
  fi

  if ! (install_code_from_dir "$SRC_DIR" "$INSTALL_DIR" && smoke_check_install "$INSTALL_DIR" && write_install_meta "$INSTALL_DIR"); then
    if [[ "$MODE" == "update" ]]; then
      restore_code_backup "$INSTALL_DIR"
      restore_venv_backup "$INSTALL_DIR"
      err "更新校验失败，已自动回滚到旧版本"
    else
      restore_venv_backup "$INSTALL_DIR"
      err "安装校验失败"
    fi
    exit 1
  fi
  cleanup_venv_backup

  install_symlink

  if [[ "$MODE" == "update" && "$svc_was_active" -eq 1 ]]; then
    info "检测到更新前监听服务正在运行，正在重启服务..."
    "$INSTALL_DIR/tgwatch" service restart || warn "自动重启服务失败，请手动执行 tgwatch service restart"
  fi

  if [[ "$MODE" == "update" ]]; then
    ok "tgwatch 更新完成"
  else
    ok "tgwatch 安装完成"
    info "运行 tgwatch 进入中文菜单，配置完成后运行 tgwatch service install 开启常驻服务"
  fi
}

do_uninstall() {
  if [[ -e "$INSTALL_DIR/.git" ]]; then
    err "拒绝卸载源码目录（存在 .git）: $INSTALL_DIR"
    exit 1
  fi
  if ! has_install_marker "$INSTALL_DIR"; then
    err "目录 $INSTALL_DIR 缺少归属标记 $MARKER_FILE，拒绝卸载"
    exit 1
  fi

  local keep_data=1
  if [[ "$ASSUME_YES" -eq 0 ]]; then
    read -r -p "确认卸载 $INSTALL_DIR 中的 tgwatch? [y/N]: " ans
    case "${ans,,}" in
      y|yes|是) ;;
      *) info "已取消卸载"; exit 0 ;;
    esac
    read -r -p "是否保留数据目录 data（含配置与 Session）? [Y/n]: " keep_ans
    case "${keep_ans,,}" in
      n|no|否) keep_data=0 ;;
      *) keep_data=1 ;;
    esac
  fi

  if [[ "${TGWATCH_SKIP_SYSTEMD:-0}" != "1" ]]; then
    if [[ -x "$INSTALL_DIR/tgwatch" ]]; then
      "$INSTALL_DIR/tgwatch" service uninstall >/dev/null 2>&1 || true
    elif unit_owned_by_install_dir "$INSTALL_DIR"; then
      local unit_file=""
      if [[ "$(id -u)" -eq 0 ]]; then
        unit_file="/etc/systemd/system/tgwatch.service"
        if command -v systemctl >/dev/null 2>&1 && [[ -d /run/systemd/system ]]; then
          systemctl stop tgwatch.service >/dev/null 2>&1 || true
          systemctl disable tgwatch.service >/dev/null 2>&1 || true
        fi
      else
        unit_file="$HOME/.config/systemd/user/tgwatch.service"
        if command -v systemctl >/dev/null 2>&1 && [[ -d /run/systemd/system ]]; then
          systemctl --user stop tgwatch.service >/dev/null 2>&1 || true
          systemctl --user disable tgwatch.service >/dev/null 2>&1 || true
        fi
      fi
      if [[ -f "$unit_file" ]]; then
        rm -f "$unit_file"
        if command -v systemctl >/dev/null 2>&1 && [[ -d /run/systemd/system ]]; then
          if [[ "$(id -u)" -eq 0 ]]; then
            systemctl daemon-reload >/dev/null 2>&1 || true
          else
            systemctl --user daemon-reload >/dev/null 2>&1 || true
          fi
        fi
      fi
    fi
  fi
  remove_symlink_if_ours

  local entry=""
  for entry in "${MANAGED_ALL_ENTRIES[@]}"; do
    rm -rf "$INSTALL_DIR/$entry"
  done
  if [[ "$keep_data" -eq 0 ]]; then
    rm -rf "$INSTALL_DIR/data"
    ok "已删除数据目录"
  else
    info "已保留数据目录: $INSTALL_DIR/data"
  fi

  rmdir "$INSTALL_DIR" 2>/dev/null || true
  ok "tgwatch 卸载完成"
}

case "$MODE" in
  install|update) do_install_or_update ;;
  uninstall) do_uninstall ;;
esac
