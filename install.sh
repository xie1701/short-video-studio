#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd "$(dirname "$0")" && pwd)"
install_py="${repo_root}/install_skill.py"

is_py310_plus() {
  local bin="$1"
  [ -n "${bin}" ] && [ -x "${bin}" ] || command -v "${bin}" >/dev/null 2>&1 || return 1
  "${bin}" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1
}

pick_python310() {
  local cand
  if [ -n "${SVS_PYTHON:-}" ] && is_py310_plus "${SVS_PYTHON}"; then
    printf '%s\n' "${SVS_PYTHON}"
    return 0
  fi
  if is_py310_plus "${HOME}/.short-video-studio/venv/bin/python"; then
    printf '%s\n' "${HOME}/.short-video-studio/venv/bin/python"
    return 0
  fi
  for cand in \
    python3.13 python3.12 python3.11 python3.10 \
    /opt/homebrew/bin/python3.13 /opt/homebrew/bin/python3.12 /opt/homebrew/bin/python3.11 /opt/homebrew/bin/python3.10 /opt/homebrew/bin/python3 \
    /usr/local/bin/python3.13 /usr/local/bin/python3.12 /usr/local/bin/python3.11 /usr/local/bin/python3.10 /usr/local/bin/python3 \
    "${HOME}/.pyenv/shims/python3" \
    python3
  do
    if is_py310_plus "${cand}"; then
      command -v "${cand}" 2>/dev/null || printf '%s\n' "${cand}"
      return 0
    fi
  done
  if [ -d "${HOME}/.pyenv/versions" ]; then
    for cand in "${HOME}"/.pyenv/versions/3.*/bin/python3; do
      if is_py310_plus "${cand}"; then
        printf '%s\n' "${cand}"
        return 0
      fi
    done
  fi
  return 1
}

if py_bin="$(pick_python310)"; then
  exec "${py_bin}" "${install_py}" "$@"
fi

uv_bin=""
for cand in uv "${HOME}/.local/bin/uv" /opt/homebrew/bin/uv /usr/local/bin/uv; do
  if command -v "${cand}" >/dev/null 2>&1; then
    uv_bin="$(command -v "${cand}")"
    break
  elif [ -x "${cand}" ]; then
    uv_bin="${cand}"
    break
  fi
done

if [ -n "${uv_bin}" ]; then
  echo "[install] 系统未发现 Python >= 3.10，尝试通过 uv 启动 Python 3.12..."
  exec "${uv_bin}" run --no-project --python 3.12 "${install_py}" "$@"
fi

echo "[ERROR] 未检测到 Python 3.10 或更高版本（老版本 macOS 自带 python3.9 不受支持）。" >&2
echo "请先安装 Python 3.10+ 后重试：" >&2
echo "  - macOS:  brew install python@3.12   （或先装 uv: curl -LsSf https://astral.sh/uv/install.sh | sh）" >&2
echo "  - Linux:  sudo apt-get install -y python3.12 python3.12-venv   （或使用 uv）" >&2
exit 1
