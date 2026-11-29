#!/usr/bin/env bash
set -euo pipefail

CHECKSUMS_ONLY=false
if [[ "${1:-}" == "--checksums-only" ]]; then
  CHECKSUMS_ONLY=true
  shift
fi

TARGET_DIR="${1:-dist}"
if [[ ! -d "${TARGET_DIR}" ]]; then
  echo "Target directory not found: ${TARGET_DIR}" >&2
  exit 1
fi

RAW_KEY="${GPG_PRIVATE_KEY:-${LAUNCHPAD_GPG_KEY:-}}"
PASSPHRASE="${GPG_PASSPHRASE:-${LAUNCHPAD_GPG_PASSPHRASE:-}}"
TEMP_DIR=""
PASS_FILE=""

cleanup() {
  if [[ -n "${TEMP_DIR}" && -d "${TEMP_DIR}" ]]; then
    rm -rf "${TEMP_DIR}"
  fi
}
trap cleanup EXIT

PASS_ARGS=()
if [[ -n "${PASSPHRASE}" ]]; then
  TEMP_DIR="$(umask 077 && mktemp -d)"
  PASS_FILE="${TEMP_DIR}/pass.txt"
  printf '%s' "${PASSPHRASE}" > "${PASS_FILE}"
  chmod 0600 "${PASS_FILE}"
  PASS_ARGS=(--pinentry-mode loopback --passphrase-file "${PASS_FILE}")
fi

if [[ -n "${RAW_KEY}" ]]; then
  if [[ -z "${TEMP_DIR}" ]]; then
    TEMP_DIR="$(umask 077 && mktemp -d)"
  fi
  export GNUPGHOME="${TEMP_DIR}/gnupg"
  mkdir -m 0700 -p "${GNUPGHOME}"
  printf 'allow-loopback-pinentry\n' > "${GNUPGHOME}/gpg-agent.conf"
  printf 'batch\npinentry-mode loopback\n' > "${GNUPGHOME}/gpg.conf"

  KEY_FILE="${TEMP_DIR}/signing.key"
  if printf '%s' "${RAW_KEY}" | grep -q 'BEGIN PGP'; then
    printf '%s\n' "${RAW_KEY}" > "${KEY_FILE}"
  else
    printf '%s' "${RAW_KEY}" | base64 -d > "${KEY_FILE}"
  fi
  chmod 0600 "${KEY_FILE}"

  gpg --batch ${PASS_ARGS[@]+"${PASS_ARGS[@]}"} --import "${KEY_FILE}"
  rm -f "${KEY_FILE}"
fi

KEY_FPR="${GPG_KEY_FPR:-$(gpg --list-secret-keys --with-colons 2>/dev/null | awk -F: '$1 == "fpr" {print $10; exit}')}"
if [[ -z "${KEY_FPR}" ]]; then
  echo "No GPG secret signing key available. Import a key or set GPG_PRIVATE_KEY." >&2
  exit 1
fi

gpg --batch --yes --armor --export "${KEY_FPR}" > "${TARGET_DIR}/KEYS.asc"

sign_detached() {
  local file="$1"
  gpg --batch --yes --armor --digest-algo SHA256 --local-user "${KEY_FPR}" \
    ${PASS_ARGS[@]+"${PASS_ARGS[@]}"} --detach-sign --output "${file}.asc" "${file}"
  gpg --batch --verify "${file}.asc" "${file}"
}

shopt -s nullglob

if [[ "${CHECKSUMS_ONLY}" == "false" ]] && command -v rpmsign >/dev/null 2>&1; then
  rpm_files=("${TARGET_DIR}"/*.rpm)
  if (( ${#rpm_files[@]} > 0 )); then
    GPG_BIN="$(command -v gpg)"
    RPM_PASS_OPT=""
    if [[ -n "${PASS_FILE}" ]]; then
      RPM_PASS_OPT="--pinentry-mode loopback --passphrase-file ${PASS_FILE}"
    fi
    RPM_DEFINES=(
      --define "_signature gpg"
      --define "_gpg_name ${KEY_FPR}"
      --define "_gpg_digest_algo sha256"
      --define "__gpg ${GPG_BIN}"
      --define "__gpg_sign_cmd %{__gpg} gpg --batch --yes --no-tty --no-verbose --no-armor ${RPM_PASS_OPT} --digest-algo %{_gpg_digest_algo} -u %{_gpg_name} -sbo %{__signature_filename} %{__plaintext_filename}"
    )
    if [[ -n "${GNUPGHOME:-}" ]]; then
      RPM_DEFINES+=(--define "_gpg_path ${GNUPGHOME}")
    fi
    for rpm_file in "${rpm_files[@]}"; do
      rpmsign "${RPM_DEFINES[@]}" --addsign "${rpm_file}"
    done
  fi
fi

signed_count=0
if [[ "${CHECKSUMS_ONLY}" == "true" ]]; then
  for artifact in "${TARGET_DIR}"/SHA256SUMS.txt; do
    [[ -f "${artifact}" ]] || continue
    sign_detached "${artifact}"
    signed_count=$((signed_count + 1))
  done
else
  for artifact in "${TARGET_DIR}"/*.deb "${TARGET_DIR}"/*.rpm "${TARGET_DIR}"/*.snap "${TARGET_DIR}"/*.whl "${TARGET_DIR}"/*.tar.gz "${TARGET_DIR}"/SHA256SUMS.txt; do
    [[ -f "${artifact}" ]] || continue
    sign_detached "${artifact}"
    signed_count=$((signed_count + 1))
  done
fi

if (( signed_count == 0 )); then
  echo "No signable Linux artifacts or SHA256SUMS.txt found in ${TARGET_DIR}" >&2
  exit 1
fi

echo "GPG signed and verified ${signed_count} file(s) with key ${KEY_FPR}."
