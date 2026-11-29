#!/usr/bin/env bash
# Shared by feocco repos (eng-gates). Create a Python virtualenv that still
# works on Cursor cloud VMs, where `python3 -m venv` fails because ensurepip
# is not packaged (the python3-venv apt package is missing).
#
# Usage (from scripts/verify):
#   source "${ROOT}/scripts/verify-venv.sh"
#   verify_create_venv DEST [PYTHON]
# DEST/bin/python then has pip. The destination is replaced.

# Pinned past the 7-day release-age window. Used only when `python -m venv`
# fails and `uv` is not already on PATH.
VERIFY_UV_VERSION="0.13.9"

verify_find_uv() {
  local bindir downloaded
  if command -v uv >/dev/null 2>&1; then
    command -v uv
    return 0
  fi
  bindir="${XDG_CACHE_HOME:-${HOME}/.cache}/eng-gates/bin"
  if [[ -x "${bindir}/uv" ]]; then
    printf '%s\n' "${bindir}/uv"
    return 0
  fi
  if ! command -v curl >/dev/null 2>&1; then
    echo "verify-venv: python -m venv failed (ensurepip missing) and curl is not available to install uv ${VERIFY_UV_VERSION}. Install the python3-venv package or uv, then retry." >&2
    return 1
  fi
  echo "verify-venv: installing uv ${VERIFY_UV_VERSION} into ${bindir}" >&2
  mkdir -p "${bindir}"
  downloaded="$(mktemp)"
  if ! curl -LsSf "https://astral.sh/uv/${VERIFY_UV_VERSION}/install.sh" -o "${downloaded}"; then
    rm -f "${downloaded}"
    echo "verify-venv: failed to download the uv ${VERIFY_UV_VERSION} installer" >&2
    return 1
  fi
  if ! env UV_INSTALL_DIR="${bindir}" UV_NO_MODIFY_PATH=1 INSTALLER_NO_MODIFY_PATH=1 sh "${downloaded}" >&2; then
    rm -f "${downloaded}"
    echo "verify-venv: uv ${VERIFY_UV_VERSION} installer failed" >&2
    return 1
  fi
  rm -f "${downloaded}"
  if [[ ! -x "${bindir}/uv" ]]; then
    echo "verify-venv: uv installer did not write ${bindir}/uv" >&2
    return 1
  fi
  printf '%s\n' "${bindir}/uv"
}

verify_create_venv() {
  local dest="${1:?verify_create_venv DEST [PYTHON]}"
  local python="${2:-python3}"
  local log uv
  if ! command -v "${python}" >/dev/null 2>&1 && [[ ! -x "${python}" ]]; then
    echo "verify-venv: python interpreter not found: ${python}" >&2
    return 1
  fi
  mkdir -p "$(dirname "${dest}")"
  rm -rf "${dest}"
  if log="$("${python}" -m venv "${dest}" 2>&1)"; then
    return 0
  fi
  echo "verify-venv: ${python} -m venv failed (${log%%$'\n'*}); trying uv" >&2
  rm -rf "${dest}"
  uv="$(verify_find_uv)" || return 1
  if ! "${uv}" venv --seed --python "${python}" "${dest}"; then
    echo "verify-venv: uv venv --seed failed for ${python} at ${dest}" >&2
    return 1
  fi
}
