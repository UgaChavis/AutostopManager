#!/usr/bin/env bash
set -euo pipefail

SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BRANCH="AutostopManager"

usage() {
  printf 'usage: %s --account personal [revision]\n       %s --account work --no-start [revision]\n' "$0" "$0" >&2
  printf '%s\n' 'Work requires --no-start for compatibility. Deployment enables and starts the bridge.' \
    'Code-only work release on a shared MNG1 interpreter: add --reuse-runtime.' \
    'The bridge uses the existing inbound configuration.' >&2
}

if [[ $# -lt 2 || "$1" != "--account" ]]; then
  usage
  exit 2
fi
account="$2"
shift 2
no_start=0
reuse_runtime=0
revision=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --no-start)
      no_start=1
      ;;
    --reuse-runtime)
      reuse_runtime=1
      ;;
    --*)
      usage
      exit 2
      ;;
    *)
      if [[ -n "${revision}" ]]; then
        usage
        exit 2
      fi
      revision="$1"
      ;;
  esac
  shift
done

case "${account}" in
  personal)
    release_root="/opt/autostop-telegram-releases"
    unit_path="/etc/systemd/system/autostop-telegram.service"
    unit_relative_path="deploy/systemd/autostop-telegram.service"
    service_unit="autostop-telegram.service"
    service_user="autostop-telegram"
    venv_root="/opt/autostop-telegram-venv"
    ;;
  work)
    release_root="/opt/autostop-work-telegram-releases"
    unit_path="/etc/systemd/system/autostop-work-telegram.service"
    unit_relative_path="deploy/systemd/autostop-work-telegram.service"
    service_unit="autostop-work-telegram.service"
    service_user="autostop-work-telegram"
    venv_root="/opt/autostop-work-telegram-venv"
    work_python="${venv_root}/bin/python"
    work_runtime_root="/opt/autostop-work-telegram-runtimes"
    work_model_link="/opt/autostop-work-telegram-models/faster-whisper-small"
    media_wrapper_path="/usr/local/sbin/autostop-work-telegram-media"
    monitor_env="/etc/autostop-work-telegram/monitor.env"
    ;;
  *)
    echo "account_invalid=true" >&2
    exit 2
    ;;
esac

if [[ "${reuse_runtime}" -eq 1 && "${account}" != "work" ]]; then
  echo "ERROR: --reuse-runtime requires the work account" >&2
  exit 2
fi
if [[ "${no_start}" -eq 1 && "${account}" != "work" ]]; then
  echo "ERROR: --no-start is available only for the work account" >&2
  exit 2
fi
if [[ "${account}" == "work" && "${no_start}" -ne 1 ]]; then
  echo "ERROR: work runtime releases require --no-start as an explicit lifecycle guard" >&2
  exit 2
fi

if [[ "${EUID}" -ne 0 ]]; then
  echo "ERROR: run as root" >&2
  exit 1
fi

work_runtime_alias_target() {
  local link_path="$1" required="$2" target
  if [[ ! -e "${link_path}" && ! -L "${link_path}" ]]; then
    [[ "${required}" -eq 0 ]]
    return
  fi
  [[ -L "${link_path}" ]] || return 1
  target="$(readlink -e -- "${link_path}" 2>/dev/null)" || return 1
  [[ "${target}" == "${work_runtime_root}/"* && -d "${target}" && ! -L "${target}" ]] || return 1
  printf '%s\n' "${target}"
}

if [[ "${account}" == "work" ]]; then
  if [[ "${reuse_runtime}" -eq 0 && -e "${release_root}/current" ]] && ! work_runtime_alias_target "${venv_root}" 1 >/dev/null; then
    echo "ERROR: existing work Telegram release requires a valid previous runtime venv alias" >&2
    exit 1
  fi
  control_lock="/run/autostop-work-telegram-control.lock"
  exec 9>"${control_lock}"
  flock -x 9
fi

if ! git -C "${SOURCE_DIR}" fetch --quiet --prune origin "refs/heads/${BRANCH}:refs/remotes/origin/${BRANCH}"; then
  echo "ERROR: Telegram release Git fetch failed" >&2
  exit 1
fi
remote_revision="$(git -C "${SOURCE_DIR}" rev-parse "origin/${BRANCH}^{commit}")"
head_revision="$(git -C "${SOURCE_DIR}" rev-parse "HEAD^{commit}")"
live_remote_revision="$(
  git -C "${SOURCE_DIR}" ls-remote --heads origin "refs/heads/${BRANCH}" | awk 'NR == 1 { print $1 }'
)"
if [[ -z "${live_remote_revision}" || "${head_revision}" != "${remote_revision}" \
  || "${remote_revision}" != "${live_remote_revision}" ]]; then
  echo "ERROR: Telegram release checkout must match the fetched remote branch" >&2
  exit 1
fi
if ! git -C "${SOURCE_DIR}" diff --quiet --ignore-submodules \
  || ! git -C "${SOURCE_DIR}" diff --cached --quiet --ignore-submodules \
  || [[ -n "$(git -C "${SOURCE_DIR}" status --porcelain --untracked-files=all)" ]]; then
  echo "ERROR: Telegram release checkout must be clean" >&2
  exit 1
fi
if [[ -z "${revision}" ]]; then
  revision="${remote_revision}"
fi
revision="$(git -C "${SOURCE_DIR}" rev-parse "${revision}^{commit}")"
if [[ "${revision}" != "${remote_revision}" ]]; then
  echo "ERROR: Telegram release revision must match origin/${BRANCH}" >&2
  exit 1
fi
if [[ "${account}" == "work" ]]; then
  automation_group_helper="${SOURCE_DIR}/scripts/ensure-automation-group.sh"
  if [[ ! -f "${automation_group_helper}" || -L "${automation_group_helper}" \
    || ! -x "${automation_group_helper}" ]]; then
    echo "ERROR: automation group helper is unavailable" >&2
    exit 1
  fi
  if ! "${automation_group_helper}" >/dev/null; then
    echo "ERROR: automation group is unavailable" >&2
    exit 1
  fi
fi

work_runtime_dir=""
candidate_work_venv=""
candidate_work_model=""
previous_work_venv=""
previous_work_model=""
work_runtime_switched=0
current_link="${release_root}/current"
previous_release="$(readlink -e "${current_link}" 2>/dev/null || true)"
work_service_was_active=0
work_inbound_expected=0
work_activation_published=0
work_activation_requested=0

if [[ "${account}" == "work" ]]; then
  work_activation_marker="${monitor_env%/*}/release-activation.pending"
  work_load_state="$(systemctl show --property=LoadState --value "${service_unit}" 2>/dev/null || true)"
  if [[ "${work_load_state}" == "not-found" ]]; then
    [[ -z "${previous_release}" && ! -e "${current_link}" && ! -L "${current_link}" ]] || {
      echo "ERROR: missing work Telegram service requires a clean first release" >&2
      exit 1
    }
  else
    [[ "${work_load_state}" == "loaded" ]] || {
      echo "ERROR: work Telegram service lifecycle must be recovered before release" >&2
      exit 1
    }
    work_active_state="$(systemctl show --property=ActiveState --value "${service_unit}")"
    work_unit_file_state="$(systemctl show --property=UnitFileState --value "${service_unit}")"
    if [[ "${work_active_state}" == "active" && "${work_unit_file_state}" == "enabled" ]]; then
      work_service_was_active=1
    elif [[ "${work_active_state}" != "inactive" \
      || ( "${work_unit_file_state}" != "disabled" && "${work_unit_file_state}" != "disabled-runtime" ) ]]; then
      echo "ERROR: work Telegram service lifecycle must be active-enabled or legacy inactive-disabled" >&2
      exit 1
    fi
  fi
  if [[ -e "${monitor_env}" || -L "${monitor_env}" ]]; then
    [[ -f "${monitor_env}" && ! -L "${monitor_env}" \
      && "$(stat -c '%U:%G:%a' "${monitor_env}")" == "root:root:644" ]] || {
      echo "ERROR: work Telegram inbound intent is invalid" >&2
      exit 1
    }
    work_inbound_expected=1
  fi
fi

release_id="$(date -u +%Y%m%dT%H%M%SZ)-${revision:0:12}"
release_dir="${release_root}/${release_id}"
staging_dir="${release_dir}.partial-$$"
initial_unit_backup=""
initial_media_wrapper_backup=""

cleanup() {
  [[ "${staging_dir}" == "${release_root}"/*.partial-* ]] || return 1
  [[ -d "${staging_dir}" && ! -L "${staging_dir}" ]] || return 0
  find -P "${staging_dir}" -mindepth 1 -delete
  rmdir -- "${staging_dir}"
}
trap cleanup EXIT

install -d -o root -g root -m 0755 "${release_root}"
if [[ -e "${current_link}" || -L "${current_link}" ]] \
  && { [[ ! -L "${current_link}" ]] || [[ -z "${previous_release}" ]] || [[ ! -d "${previous_release}" ]]; }; then
  echo "ERROR: existing Telegram current release link is invalid" >&2
  exit 1
fi
if [[ -e "${release_dir}" || -L "${release_dir}" ]]; then
  echo "ERROR: release already exists" >&2
  exit 1
fi

shared_work_python() {
  local bridge_python wake_python runtime
  bridge_python="$(bash "${SOURCE_DIR}/scripts/work-telegram-python.sh" bridge)" || return 1
  wake_python="$(bash "${SOURCE_DIR}/scripts/work-telegram-python.sh" wake)" || return 1
  [[ "${bridge_python}" == "${wake_python}" && -f "${bridge_python}" && -x "${bridge_python}" ]] || return 1
  [[ "${bridge_python}" =~ ^/opt/autostop-manager-cold-releases/[0-9a-f]{40}/venv/bin/python(3\.12)?$ ]] || return 1
  runtime="${bridge_python%/bin/*}"
  [[ "$(readlink -e -- "${runtime}")" == "${runtime}" ]] || return 1
  printf '%s\n' "${bridge_python}"
}

check_shared_work_runtime() {
  local python
  python="$(shared_work_python)" || return 1
  [[ "${python}" == "${work_python}" ]] || return 1
  sudo -u "${service_user}" /usr/bin/timeout 25s "${python}" -I -B - "${staging_dir}" <<'PYTHON'
import sys
from importlib.metadata import version
from pathlib import Path
from telethon.network.mtprotosender import MTProtoSender

sys.path.insert(0, sys.argv[1])
from autostop_manager import telegram_bridge as bridge
from autostop_manager import telegram_wake

if (
    Path(bridge.__file__).resolve().parents[1] != Path(sys.argv[1])
    or Path(telegram_wake.__file__).resolve().parents[1] != Path(sys.argv[1])
    or not bridge._supported_reconnect_tracking()
    or not callable(getattr(MTProtoSender, "_start_reconnect", None))
    or version("websockets") != "15.0.1"
):
    raise SystemExit(1)
PYTHON
}

prepare_work_runtime_candidate() {
  local candidate_manifest require_previous_venv=0
  [[ "${account}" == "work" ]] || return 0
  if [[ "${reuse_runtime}" -eq 1 ]]; then
    [[ -n "${previous_release}" && -f "${unit_path}" && ! -L "${unit_path}" ]] || return 1
    # Use the exact ExecStart path. The unversioned alias need not start the same interpreter.
    work_python="$(shared_work_python)" || return 1
    venv_root="${work_python%/bin/*}"
    return 0
  fi
  work_runtime_dir="${work_runtime_root}/${revision}"
  candidate_work_venv="${work_runtime_dir}/venv"
  candidate_work_model="${work_runtime_dir}/model"
  candidate_manifest="${work_runtime_dir}/faster-whisper-small.sha256"
  [[ -d "${work_runtime_dir}" && ! -L "${work_runtime_dir}" \
    && -d "${candidate_work_venv}" && ! -L "${candidate_work_venv}" \
    && -x "${candidate_work_venv}/bin/python" \
    && -d "${candidate_work_model}" && ! -L "${candidate_work_model}" \
    && -f "${work_runtime_dir}/.dependencies-ready" && ! -L "${work_runtime_dir}/.dependencies-ready" \
    && "$(stat -c '%U:%G:%a' "${work_runtime_dir}/.dependencies-ready")" == "root:root:600" \
    && -f "${work_runtime_dir}/.model-ready" && ! -L "${work_runtime_dir}/.model-ready" \
    && "$(stat -c '%U:%G:%a' "${work_runtime_dir}/.model-ready")" == "root:root:600" \
    && -f "${candidate_manifest}" && ! -L "${candidate_manifest}" \
    && "$(stat -c '%U:%G:%a' "${candidate_manifest}")" == "root:root:600" ]] || return 1
  git -C "${SOURCE_DIR}" show "${revision}:deploy/telegram/faster-whisper-small.sha256" \
    | cmp -s - "${candidate_manifest}" || return 1
  if [[ -n "${previous_release}" ]]; then
    require_previous_venv=1
  fi
  previous_work_venv="$(work_runtime_alias_target "${venv_root}" "${require_previous_venv}")" || return 1
  previous_work_model="$(work_runtime_alias_target "${work_model_link}" 0)" || return 1
}

switch_work_runtime_link() {
  local link_path="$1" target_path="$2" next_link
  [[ "${target_path}" == "${work_runtime_root}/"* && -d "${target_path}" && ! -L "${target_path}" ]] || return 1
  [[ -L "${link_path}" || ! -e "${link_path}" ]] || return 1
  next_link="${link_path}.next-${release_id}"
  [[ ! -e "${next_link}" && ! -L "${next_link}" ]] || return 1
  ln -s "${target_path}" "${next_link}" || return 1
  if ! mv -Tf -- "${next_link}" "${link_path}"; then
    unlink -- "${next_link}" 2>/dev/null || true
    return 1
  fi
}

restore_work_runtime_link() {
  local link_path="$1" target_path="$2"
  [[ -L "${link_path}" || ! -e "${link_path}" ]] || return 1
  if [[ -n "${target_path}" ]]; then
    switch_work_runtime_link "${link_path}" "${target_path}"
  elif [[ -L "${link_path}" ]]; then
    unlink -- "${link_path}"
  fi
}

activate_work_runtime() {
  [[ "${account}" == "work" && "${reuse_runtime}" -eq 0 ]] || return 0
  switch_work_runtime_link "${venv_root}" "${candidate_work_venv}" || return 1
  work_runtime_switched=1
  if ! switch_work_runtime_link "${work_model_link}" "${candidate_work_model}"; then
    restore_work_runtime || return 1
    return 1
  fi
}

restore_work_runtime() {
  [[ "${account}" == "work" && "${work_runtime_switched}" -eq 1 ]] || return 0
  restore_work_runtime_link "${work_model_link}" "${previous_work_model}" || return 1
  restore_work_runtime_link "${venv_root}" "${previous_work_venv}" || return 1
  work_runtime_switched=0
}

if ! prepare_work_runtime_candidate; then
  echo "ERROR: work Telegram runtime candidate is missing or invalid for this revision" >&2
  exit 1
fi

backup_initial_release_assets() {
  if [[ -n "${previous_release}" ]]; then
    return 0
  fi
  if [[ -e "${unit_path}" || -L "${unit_path}" ]]; then
    [[ -f "${unit_path}" && ! -L "${unit_path}" ]] || return 1
    initial_unit_backup="${release_root}/.unit-before-${release_id}"
    cp --no-dereference -- "${unit_path}" "${initial_unit_backup}" || return 1
  fi
  if [[ "${account}" == "work" && ( -e "${media_wrapper_path}" || -L "${media_wrapper_path}" ) ]]; then
    [[ -f "${media_wrapper_path}" && ! -L "${media_wrapper_path}" ]] || return 1
    initial_media_wrapper_backup="${release_root}/.media-before-${release_id}"
    cp --no-dereference -- "${media_wrapper_path}" "${initial_media_wrapper_backup}" || return 1
  fi
}

cleanup_initial_release_backups() {
  if [[ -n "${initial_unit_backup}" && -f "${initial_unit_backup}" && ! -L "${initial_unit_backup}" ]]; then
    unlink -- "${initial_unit_backup}"
  fi
  if [[ -n "${initial_media_wrapper_backup}" && -f "${initial_media_wrapper_backup}" \
    && ! -L "${initial_media_wrapper_backup}" ]]; then
    unlink -- "${initial_media_wrapper_backup}"
  fi
}

install -d -o root -g root -m 0755 "${staging_dir}"
git -C "${SOURCE_DIR}" archive --format=tar "${revision}" | tar -xf - -C "${staging_dir}"
if [[ "${account}" == "work" ]]; then
  if [[ -e "${staging_dir}/REVISION" || -L "${staging_dir}/REVISION" \
    || -e "${staging_dir}/MANIFEST.sha256" || -L "${staging_dir}/MANIFEST.sha256" ]] \
    || ! invalid_entry="$(find -P "${staging_dir}" -mindepth 1 ! -type d ! -type f -print -quit)" \
    || [[ -n "${invalid_entry}" ]]; then
    echo "ERROR: work Telegram archive contains invalid entries" >&2
    exit 1
  fi
fi
printf '%s\n' "${revision}" > "${staging_dir}/REVISION"
chown -R root:root "${staging_dir}"
find "${staging_dir}" -type d -exec chmod 0755 {} +
if [[ "${account}" == "work" ]]; then
  find "${staging_dir}" -type f -exec chmod u=rwX,go=rX {} +
  duty_controller_source="${staging_dir}/scripts/set-work-telegram-duty.sh"
  wake_installer_source="${staging_dir}/scripts/install-codex-wake.sh"
  media_wrapper_source="${staging_dir}/scripts/run-work-telegram-media.sh"
  monitor_voice_wrapper_source="${staging_dir}/scripts/run-work-telegram-monitor-voice.sh"
  if [[ ! -f "${duty_controller_source}" || -L "${duty_controller_source}" ]]; then
    echo "ERROR: work Telegram duty controller missing from release" >&2
    exit 1
  fi
  if [[ ! -f "${wake_installer_source}" || -L "${wake_installer_source}" ]]; then
    echo "ERROR: work Telegram wake installer missing from release" >&2
    exit 1
  fi
  if [[ ! -f "${media_wrapper_source}" || -L "${media_wrapper_source}" ]]; then
    echo "ERROR: work media sandbox wrapper missing from release" >&2
    exit 1
  fi
  if [[ ! -f "${monitor_voice_wrapper_source}" || -L "${monitor_voice_wrapper_source}" ]]; then
    echo "ERROR: work monitored-voice wrapper missing from release" >&2
    exit 1
  fi
  chmod 0755 \
    "${duty_controller_source}" \
    "${wake_installer_source}" \
    "${media_wrapper_source}" \
    "${monitor_voice_wrapper_source}"
  if ! /usr/bin/python3 -I -B - "${staging_dir}" <<'PY'
import hashlib
from pathlib import Path
import sys

root = Path(sys.argv[1])
names = sorted(path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file())
manifest = root / "MANIFEST.sha256"
with manifest.open("x", encoding="utf-8", newline="\n") as output:
    for name in names:
        if "\\" in name or name.splitlines() != [name]:
            raise SystemExit("work_telegram_manifest_path_invalid=true")
        with (root / name).open("rb") as source:
            digest = hashlib.file_digest(source, "sha256").hexdigest()
        output.write(f"{digest}  {name}\n")
manifest.chmod(0o644)
PY
  then
    echo "ERROR: work Telegram release manifest could not be written" >&2
    exit 1
  fi
  if ! (cd -- "${staging_dir}" && sha256sum --strict --quiet --check MANIFEST.sha256); then
    echo "ERROR: work Telegram release manifest verification failed" >&2
    exit 1
  fi
else
  find "${staging_dir}" -type f -exec chmod 0644 {} +
fi

work_bridge_status() {
  sudo -u "${service_user}" env PYTHONSAFEPATH=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="${current_link}" \
    "$@" "${work_python}" -m autostop_manager.telegram_bridge --account work status
}

work_bridge_ready_from_status() {
  local status="$1"
  grep -Eq '"authorized":[[:space:]]*true' <<<"${status}" \
    && grep -Eq '"transport_ready":[[:space:]]*true' <<<"${status}" \
    && grep -Eq "\"inbound_enabled\":[[:space:]]*$([[ "${work_inbound_expected}" -eq 1 ]] && echo true || echo false)" \
      <<<"${status}"
}

bridge_ready() {
  local status
  systemctl is-active --quiet "${service_unit}" || return 1
  if [[ "${account}" != "work" ]]; then
    sudo -u "${service_user}" env PYTHONPATH="${current_link}" \
      "${venv_root}/bin/python" -m autostop_manager.telegram_bridge --account "${account}" probe \
      | grep -Eq '"authorized":[[:space:]]*true'
    return
  fi
  status="$(work_bridge_status)" || return 1
  work_bridge_ready_from_status "${status}"
}

work_inbound_receipt() {
  local status expected=false
  if [[ "${work_inbound_expected}" -eq 1 ]]; then
    expected=true
  fi
  printf 'inbound_expected=%s\n' "${expected}"
  status="$(work_bridge_status /usr/bin/timeout --kill-after=1s 5s)" || status='{}'
  if ! /usr/bin/python3 -I -c '
import json
import sys

try:
    status = json.load(sys.stdin)
except (ValueError, RecursionError):
    status = None

state = "unknown"
if isinstance(status, dict) and all(
    status.get(key) is True for key in ("ok", "authorized", "transport_ready", "inbound_enabled")
):
    reconciliation = status.get("intake_reconciliation")
    health = status.get("intake_health")
    if reconciliation in ("held", "in_progress"):
        state = reconciliation
    elif reconciliation == "complete" and health == {"state": "ready", "error_code": None}:
        state = "complete"

restored = sys.argv[1] == "true" and state == "complete"
print(f"inbound_restored={str(restored).lower()}")
print(f"intake_reconciliation={state}")
' "${expected}" <<<"${status}"; then
    printf 'inbound_restored=false\nintake_reconciliation=unknown\n'
  fi
}

start_work_bridge() {
  systemctl enable --now "${service_unit}" || return 1
  for _attempt in $(seq 1 15); do
    if bridge_ready; then
      return 0
    fi
    sleep 1
  done
  return 1
}

publish_work_release_activation() {
  local marker_dir="${work_activation_marker%/*}" temporary
  [[ -d "${marker_dir}" && ! -L "${marker_dir}" ]] || return 1
  temporary="$(mktemp "${marker_dir}/.release-activation.XXXXXX")" || return 1
  if ! {
    printf '%s\n' "${release_dir}" > "${temporary}" \
      && chown root:root "${temporary}" && chmod 0644 "${temporary}" \
      && sync -- "${temporary}" \
      && ln -T -- "${temporary}" "${work_activation_marker}"
  }; then
    unlink -- "${temporary}" || true
    return 1
  fi
  work_activation_published=1
  unlink -- "${temporary}" || return 1
  sync -- "${marker_dir}"
}

prepare_work_release_activation() {
  local database="/var/lib/autostop-work-telegram/inbound.sqlite3" binding=unbound
  if [[ -e "${database}" || -L "${database}" ]]; then
    binding="$(sudo -u "${service_user}" /usr/bin/python3 -I - "${database}" <<'PY'
from pathlib import Path
import sqlite3
import sys

try:
    database = Path(sys.argv[1])
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1) as connection:
        row = connection.execute("SELECT 1 FROM metadata WHERE key='work_account_peer_id'").fetchone()
except (OSError, sqlite3.Error):
    raise SystemExit(1) from None
print("bound" if row else "unbound")
PY
)" || return 1
  fi
  if [[ "${binding}" == "unbound" ]]; then publish_work_release_activation; fi
}

clear_work_release_activation() {
  local marker_release="${1:-${release_dir}}"
  [[ "${work_activation_published}" -eq 1 ]] || return 0
  if [[ -e "${work_activation_marker}" || -L "${work_activation_marker}" ]]; then
    [[ -f "${work_activation_marker}" && ! -L "${work_activation_marker}" \
      && "$(stat -c '%U:%G:%a' "${work_activation_marker}")" == "root:root:644" ]] || return 1
    printf '%s\n' "${marker_release}" | cmp -s - "${work_activation_marker}" || return 1
    unlink -- "${work_activation_marker}" || return 1
  fi
  sync -- "${work_activation_marker%/*}" || return 1
  work_activation_published=0
}

sync_work_release_selection() {
  local path
  local -a paths=("${release_root}")
  for path in "${unit_path}" "${media_wrapper_path}"; do
    if [[ -f "${path}" ]]; then paths+=("${path}"); fi
  done
  for path in "${unit_path%/*}" "${venv_root%/*}" "${work_model_link%/*}" "${media_wrapper_path%/*}"; do
    if [[ -d "${path}" ]]; then paths+=("${path}"); fi
  done
  sync -- "${paths[@]}"
}

work_bridge_prepared() {
  /usr/bin/python3 -I -c '
import json
import sys

try:
    status = json.load(sys.stdin)
except (ValueError, RecursionError):
    raise SystemExit(1) from None
sys.exit(not (
    isinstance(status, dict)
    and status.get("ok") is True
    and status.get("authorized") is True
    and status.get("release_prepared_for") == sys.argv[1]
    and status.get("release_transport_ready") is True
    and status.get("release_inbound_enabled") is (sys.argv[2] == "1")
))
' "${release_dir}" "${work_inbound_expected}" <<<"$1"
}

candidate_owns_work_bridge() {
  local pid expected_release="${1:-${release_dir}}"
  pid="$(systemctl show --property=MainPID --value "${service_unit}")" || return 1
  [[ "${pid}" =~ ^[1-9][0-9]*$ && "$(readlink -e -- "/proc/${pid}/cwd")" == "${expected_release}" ]]
}

work_bridge_activated_for() {
  /usr/bin/python3 -I -c '
import json
import sys

try:
    status = json.load(sys.stdin)
except (ValueError, RecursionError):
    raise SystemExit(1) from None
sys.exit(not (isinstance(status, dict) and status.get("ok") is True and status.get("release_activated_for") == sys.argv[1]))
' "$2" <<<"$1"
}

recover_work_release_activation() {
  local status
  [[ -e "${work_activation_marker}" || -L "${work_activation_marker}" ]] || return 0
  [[ -n "${previous_release}" && "${work_service_was_active}" -eq 1 ]] || return 1
  status="$(work_bridge_status /usr/bin/timeout --kill-after=1s 5s)" || return 1
  work_bridge_ready_from_status "${status}" && candidate_owns_work_bridge "${previous_release}" || return 1
  work_bridge_activated_for "${status}" "${previous_release}" || return 1
  sync_work_release_selection || return 1
  work_activation_published=1
  clear_work_release_activation "${previous_release}"
}

candidate_work_bridge_ready() {
  work_bridge_ready_from_status "$1" && candidate_owns_work_bridge || return 1
  [[ "${work_activation_published}" -eq 0 ]] || work_bridge_activated_for "$1" "${release_dir}"
}

start_candidate_work_bridge() {
  local status
  systemctl enable --now "${service_unit}" || return 1
  for _attempt in $(seq 1 15); do
    if systemctl is-active --quiet "${service_unit}" \
      && status="$(work_bridge_status /usr/bin/timeout --kill-after=1s 5s)"; then
      if candidate_work_bridge_ready "${status}"; then
        return 0
      fi
      if work_bridge_prepared "${status}" && candidate_owns_work_bridge; then
        # A lost activation response cannot authorize a second write.
        work_activation_requested=1
        /usr/bin/timeout --kill-after=1s 8s env PYTHONSAFEPATH=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="${release_dir}" \
          "${work_python}" -m autostop_manager.telegram_bridge --account work \
          release-activate --release-dir "${release_dir}" >/dev/null || true
        for _activation_attempt in $(seq 1 15); do
          if systemctl is-active --quiet "${service_unit}" \
            && status="$(work_bridge_status /usr/bin/timeout --kill-after=1s 5s)" \
            && candidate_work_bridge_ready "${status}"; then
            return 0
          fi
          sleep 1
        done
        return 1
      fi
    fi
    sleep 1
  done
  return 1
}

restore_media_wrapper() {
  local previous_media_wrapper
  if [[ "${account}" != "work" ]]; then
    return 0
  fi
  previous_media_wrapper="${previous_release}/scripts/run-work-telegram-media.sh"
  if [[ -f "${previous_media_wrapper}" && ! -L "${previous_media_wrapper}" ]]; then
    install -o root -g root -m 0755 "${previous_media_wrapper}" "${media_wrapper_path}"
  elif [[ -e "${media_wrapper_path}" || -L "${media_wrapper_path}" ]]; then
    unlink -- "${media_wrapper_path}"
  fi
}

durable_inbox_compatible() {
  local candidate="${1}" required_schema_from="${2:-}" marker
  for marker in "${monitor_env}.off.d/"*; do
    [[ -e "${marker}" || -L "${marker}" ]] || continue
    # An older bridge can open the database while silently ignoring pending
    # OFF boundaries. Keep the capable release until those are reconciled.
    if ! grep -q '^WORK_DUTY_CUTOFF_DIRECTORY_SUFFIX = "\.off\.d"$' \
      "${candidate}/autostop_manager/telegram_bridge.py" 2>/dev/null; then
      echo "work_telegram_duty_cutoffs_pending=true" >&2
      return 1
    fi
    break
  done
  if [[ ! -e /var/lib/autostop-work-telegram/inbound.sqlite3 && -z "${required_schema_from}" ]]; then return 0; fi
  /usr/bin/python3 -I - "${candidate}" /var/lib/autostop-work-telegram/inbound.sqlite3 "${required_schema_from}" <<'PY'
import ast
from pathlib import Path
import sqlite3
import sys

try:
    package = Path(sys.argv[1]) / "autostop_manager"
    source = package / "telegram_inbox.py"
    versions = None
    for node in ast.parse(source.read_text()).body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "SUPPORTED_INBOX_SCHEMA_VERSIONS"
            for target in node.targets
        ):
            versions = ast.literal_eval(node.value)
    if (
        not isinstance(versions, tuple)
        or not versions
        or any(type(version) is not int or version < 1 for version in versions)
    ):
        raise ValueError("unsupported_inbox_contract")
    if sys.argv[3]:
        candidate_inbox = Path(sys.argv[3]) / "autostop_manager/telegram_inbox.py"
        target_schema = next((
            ast.literal_eval(node.value)
            for node in ast.parse(candidate_inbox.read_text()).body
            if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == "INBOX_SCHEMA_VERSION" for target in node.targets)
        ), None)
        if type(target_schema) is not int or target_schema not in versions:
            raise ValueError("unsupported_candidate_inbox_schema")
    database = Path(sys.argv[2])
    if not database.exists():
        raise SystemExit(0)
    connection = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1)
    try:
        metadata = dict(connection.execute(
            "SELECT key,value FROM metadata WHERE key IN ('schema_version','work_account_peer_id','transport_receipts_v1')"
        ))
    finally:
        connection.close()
    if metadata.get("schema_version") not in {str(version) for version in versions}:
        raise ValueError("unsupported_inbox_contract")
    if "transport_receipts_v1" in metadata:
        if not (package.parent / "scripts/migrate-work-telegram-receipts.py").is_file():
            raise ValueError("unsupported_receipt_storage")
    if "work_account_peer_id" in metadata:
        bridge = ast.parse((package / "telegram_bridge.py").read_text())
        starts_bound_account = any(
            isinstance(node, ast.AsyncFunctionDef)
            and node.name == "_start_durable_account"
            and any(
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Attribute)
                and child.func.attr == "bind_work_account"
                for child in ast.walk(node)
            )
            for node in bridge.body
        )
        if not starts_bound_account:
            print("work_telegram_account_binding_unsupported=true", file=sys.stderr)
            raise SystemExit(1)
except (OSError, ValueError, TypeError, SyntaxError, sqlite3.Error):
    raise SystemExit(1) from None
PY
}

restore_previous_release_assets() {
  local rollback_link current_target
  # The durable schema also fences execution policy and its IPC contract.
  # Keep the registry and current pair when the rollback cannot read it safely.
  if [[ "${account}" == "work" && -n "${previous_release}" ]] \
    && ! durable_inbox_compatible "${previous_release}"; then
    echo "durable_inbox_rollback_incompatible=true" >&2
    return 1
  fi
  restore_work_runtime || return 1
  if [[ -z "${previous_release}" ]]; then
    current_target="$(readlink -f "${current_link}" 2>/dev/null || true)"
    if [[ "${current_target}" == "${release_dir}" ]]; then
      unlink -- "${current_link}" || return 1
    fi
    if [[ -n "${initial_unit_backup}" ]]; then
      install -o root -g root -m 0644 "${initial_unit_backup}" "${unit_path}" || return 1
    elif [[ -e "${unit_path}" || -L "${unit_path}" ]]; then
      unlink -- "${unit_path}" || return 1
    fi
    if [[ "${account}" == "work" ]]; then
      if [[ -n "${initial_media_wrapper_backup}" ]]; then
        install -o root -g root -m 0755 "${initial_media_wrapper_backup}" "${media_wrapper_path}" || return 1
      elif [[ -e "${media_wrapper_path}" || -L "${media_wrapper_path}" ]]; then
        unlink -- "${media_wrapper_path}" || return 1
      fi
    fi
    systemctl daemon-reload || return 1
    cleanup_initial_release_backups
    return 0
  fi
  if [[ ! -d "${previous_release}" || ! -f "${previous_release}/${unit_relative_path}" ]]; then
    return 1
  fi
  rollback_link="${release_root}/.rollback-${release_id}"
  ln -s "${previous_release}" "${rollback_link}" || return 1
  mv -Tf -- "${rollback_link}" "${current_link}" || return 1
  if [[ "${reuse_runtime}" -eq 0 ]] && ! install -o root -g root -m 0644 "${previous_release}/${unit_relative_path}" "${unit_path}"; then
    return 1
  fi
  restore_media_wrapper || return 1
  systemctl daemon-reload || return 1
}

activate_new_release_assets() {
  local next_link
  if [[ "${reuse_runtime}" -eq 0 ]] && ! install -o root -g root -m 0644 "${release_dir}/${unit_relative_path}" "${unit_path}"; then
    return 1
  fi
  if ! systemctl daemon-reload; then
    return 1
  fi
  if [[ "${reuse_runtime}" -eq 1 && "$(shared_work_python)" != "${work_python}" ]]; then
    return 1
  fi
  activate_work_runtime || return 1
  next_link="${release_root}/.current-${release_id}"
  if ! ln -s "${release_dir}" "${next_link}"; then
    return 1
  fi
  if ! mv -Tf -- "${next_link}" "${current_link}"; then
    unlink -- "${next_link}" 2>/dev/null || true
    return 1
  fi
}

rollback() {
  if [[ "${account}" == "work" ]]; then
    if [[ -z "${previous_release}" && "${work_activation_requested:-0}" -eq 1 ]]; then
      # With no previous release, preserve the candidate that may own the pin.
      echo "work_telegram_release_activation_unverified=true" >&2
      return 1
    fi
    if [[ -n "${previous_release}" ]] && ! durable_inbox_compatible "${previous_release}"; then
      echo "durable_inbox_rollback_incompatible=true" >&2
      return 1
    fi
    systemctl stop "${service_unit}" || return 1
    if [[ "${work_activation_published:-0}" -eq 1 ]]; then
      # A lost activation reply may commit between the first check and stop.
      if [[ -n "${previous_release}" ]] && ! durable_inbox_compatible "${previous_release}"; then
        echo "durable_inbox_rollback_incompatible=true" >&2
        systemctl start "${service_unit}" || true
        return 1
      fi
    fi
    if [[ "${work_service_was_active:-1}" -eq 0 ]]; then
      systemctl disable "${service_unit}" || return 1
      sync -f -- "${unit_path%/*}" || return 1
    fi
  fi
  restore_previous_release_assets || return 1
  if [[ "${account}" == "work" && -n "${work_service_was_active+x}" ]]; then
    sync_work_release_selection && clear_work_release_activation || return 1
    [[ "${work_service_was_active}" -eq 1 ]] || return 0
  fi
  if ! systemctl enable --now "${service_unit}"; then
    return 1
  fi
  for _rollback_attempt in $(seq 1 15); do
    if bridge_ready; then
      return 0
    fi
    sleep 1
  done
  return 1
}

install_current_media_wrapper() {
  if [[ "${account}" != "work" ]]; then
    return 0
  fi
  media_wrapper_source="${release_dir}/scripts/run-work-telegram-media.sh"
  [[ -f "${media_wrapper_source}" && ! -L "${media_wrapper_source}" ]] || return 1
  install -o root -g root -m 0755 "${media_wrapper_source}" "${media_wrapper_path}"
}

transcription_runtime_ready() {
  if [[ "${account}" == "work" ]]; then
    "${media_wrapper_path}" self-check || return 1
    "${current_link}/scripts/run-work-telegram-monitor-voice.sh" --self-check >/dev/null || return 1
    return
  fi
  sudo -u "${service_user}" env PYTHONPATH="${current_link}" HF_HUB_OFFLINE=1 \
    /usr/bin/timeout --signal=TERM --kill-after=10s 120s \
    "${venv_root}/bin/python" -m autostop_manager.telegram_transcribe --account personal --self-check
}

if [[ "${account}" == "work" ]]; then
  if ! recover_work_release_activation; then
    echo "work_telegram_release_activation_marker_exists=true" >&2
    exit 1
  fi
  if ! durable_inbox_compatible "${staging_dir}"; then
    echo "durable_inbox_candidate_incompatible=true" >&2
    exit 1
  fi
  if [[ -n "${previous_release}" ]] && ! durable_inbox_compatible "${previous_release}" "${staging_dir}"; then
    echo "durable_inbox_rollback_preflight_incompatible=true" >&2
    exit 1
  fi
fi
if [[ "${reuse_runtime}" -eq 1 ]] && ! check_shared_work_runtime; then
  echo "work_telegram_shared_runtime_incompatible=true" >&2
  exit 1
fi
if ! backup_initial_release_assets; then
  echo "ERROR: existing Telegram release assets cannot be safely backed up" >&2
  exit 1
fi
mv -- "${staging_dir}" "${release_dir}"

if [[ "${account}" == "work" && "$(readlink -e -- "${release_dir}")" != "${release_dir}" ]]; then
  echo "work_telegram_release_path_not_physical=true" >&2
  exit 1
fi
if [[ "${account}" == "work" ]] && ! sync -f -- "${release_dir}"; then
  echo "work_telegram_release_files_sync_failed=true" >&2
  exit 1
fi

if [[ "${account}" == "work" && "${work_service_was_active}" -eq 1 ]]; then
  if ! systemctl stop "${service_unit}"; then
    echo "ERROR: work Telegram transport did not enter the bounded release stop" >&2
    exit 1
  fi
fi

prestart_error=""
if [[ "${account}" == "work" ]] && ! prepare_work_release_activation; then
  prestart_error="work Telegram activation marker preparation failed"
elif ! activate_new_release_assets; then
  prestart_error="Telegram release activation failed"
elif ! install_current_media_wrapper; then
  prestart_error="work media sandbox wrapper install failed"
elif [[ "${account}" == "work" ]] && ! transcription_runtime_ready; then
  prestart_error="local Telegram transcription runtime failed"
elif [[ "${account}" == "work" ]] && ! sync_work_release_selection; then
  prestart_error="work Telegram release selection sync failed"
fi
if [[ -n "${prestart_error}" ]]; then
  restore_succeeded=0
  if restore_previous_release_assets \
    && { [[ "${account}" != "work" ]] || sync_work_release_selection; } \
    && clear_work_release_activation; then
    restore_succeeded=1
  fi
  if [[ "${restore_succeeded}" -eq 1 && "${account}" == "work" && "${work_service_was_active}" -eq 1 ]]; then
    start_work_bridge || restore_succeeded=0
  fi
  if [[ "${restore_succeeded}" -eq 1 ]]; then
    echo "ERROR: ${prestart_error}; previous release assets restored" >&2
  else
    echo "ERROR: ${prestart_error}; previous runtime was not fully restored" >&2
  fi
  exit 1
fi

if [[ "${account}" == "work" ]]; then
  if ! start_candidate_work_bridge; then
    if rollback; then
      echo "ERROR: work Telegram bridge readiness failed; previous release restored" >&2
    else
      echo "ERROR: work Telegram bridge readiness failed; automatic rollback did not restore service" >&2
    fi
    exit 1
  fi
  if ! clear_work_release_activation; then
    echo "work_telegram_release_activation_cleanup_failed=true" >&2
    exit 1
  fi
  echo "telegram_bridge_deployed=true"
  echo "account=work"
  echo "outbound=ready"
  work_inbound_receipt
  cleanup_initial_release_backups
  exit 0
fi

if ! systemctl restart "${service_unit}"; then
  if rollback; then
    echo "ERROR: Telegram service restart failed; previous release restored" >&2
  else
    echo "ERROR: Telegram service restart failed; no previous Telegram release exists" >&2
  fi
  exit 1
fi
ready=0
for _attempt in $(seq 1 15); do
  if bridge_ready; then
    ready=1
    break
  fi
  sleep 1
done
if [[ "${ready}" -ne 1 ]]; then
  if rollback; then
    echo "ERROR: Telegram bridge readiness failed; previous release restored" >&2
  else
    echo "ERROR: Telegram bridge readiness failed; no previous Telegram release exists" >&2
  fi
  exit 1
fi
if ! transcription_runtime_ready; then
  if rollback; then
    echo "ERROR: local Telegram transcription runtime failed; previous release restored" >&2
  else
    echo "ERROR: local Telegram transcription runtime failed; no previous Telegram release exists" >&2
  fi
  exit 1
fi

cleanup_initial_release_backups
echo "telegram_bridge_deployed=true"
echo "account=${account}"
echo "revision=${revision}"
