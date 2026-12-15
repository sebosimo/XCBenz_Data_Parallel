#!/usr/bin/env bash
set -euo pipefail

log() {
  printf '[deploy-data] %s\n' "$*"
}

fail() {
  printf '[deploy-data] ERROR: %s\n' "$*" >&2
  exit 1
}

retry() {
  local label="$1"
  shift

  local max_attempts="${DEPLOY_RETRIES:-3}"
  local delay_seconds="${DEPLOY_RETRY_DELAY_SECONDS:-20}"
  local attempt=1
  local rc=0

  while true; do
    if "$@"; then
      return 0
    else
      rc=$?
    fi
    if (( attempt >= max_attempts )); then
      log "$label failed after $attempt attempt(s)"
      return "$rc"
    fi

    log "$label failed on attempt $attempt/$max_attempts with exit $rc; retrying in ${delay_seconds}s"
    sleep "$delay_seconds"
    attempt=$((attempt + 1))
  done
}

require_env() {
  local name="$1"
  if [[ -z "${!name:-}" ]]; then
    fail "missing required environment variable: $name"
  fi
}

require_env INFOMANIAK_HOST
require_env INFOMANIAK_USER
require_env INFOMANIAK_DATA_ROOT

INFOMANIAK_PORT="${INFOMANIAK_PORT:-22}"
DATA_HOST_BASE_URL="${DATA_HOST_BASE_URL:-https://data.xcbenz.com}"
WEB_EXPORT_DIR="${WEB_EXPORT_DIR:-web_exports}"
attempt_id="$$-$RANDOM-$RANDOM"
RELEASE_ID="${RELEASE_ID:-$(date -u +'%Y%m%dT%H%M%SZ')-$attempt_id}"
[[ "$RELEASE_ID" =~ ^[0-9A-Za-z._-]+$ ]] || fail "unsafe release identifier"
LOCK_ID="${LOCK_ID:-forecast-$RELEASE_ID-$attempt_id}"
[[ "$LOCK_ID" =~ ^[0-9A-Za-z._-]+$ ]] || fail "unsafe lock identifier"
candidate_owner="$LOCK_ID-$attempt_id"
PYTHON_BIN="${PYTHON_BIN:-python3}"

command -v "$PYTHON_BIN" >/dev/null 2>&1 \
  || fail "Python executable not found: $PYTHON_BIN"
command -v timeout >/dev/null 2>&1 || fail "timeout executable not found"

[[ -f "$WEB_EXPORT_DIR/manifest.json" ]] || fail "missing $WEB_EXPORT_DIR/manifest.json"

phase_start=$SECONDS
phase_done() {
  printf '[publish-time] %s %ds\n' "$1" "$((SECONDS-phase_start))"
  phase_start=$SECONDS
}

STAGE_HELPER="$(dirname "$0")/stage_immutable.py"
inventory="$("$PYTHON_BIN" "$STAGE_HELPER" inventory "$WEB_EXPORT_DIR")"
read -r local_bytes local_inodes <<< "$inventory"
phase_done inventory

KEY_FILE=""
cleanup_key=false
KNOWN_HOSTS_FILE=""
cleanup_known_hosts=false
lock_acquired=false
if [[ -n "${INFOMANIAK_SSH_KEY_PATH:-}" ]]; then
  KEY_FILE="$INFOMANIAK_SSH_KEY_PATH"
elif [[ -n "${INFOMANIAK_SSH_KEY:-}" ]]; then
  KEY_FILE="${RUNNER_TEMP:-/tmp}/infomaniak_data_deploy_key_$attempt_id"
  printf '%s\n' "$INFOMANIAK_SSH_KEY" > "$KEY_FILE"
  chmod 600 "$KEY_FILE"
  cleanup_key=true
else
  fail "set INFOMANIAK_SSH_KEY or INFOMANIAK_SSH_KEY_PATH"
fi

if [[ ! -f "$KEY_FILE" ]]; then
  fail "SSH key file not found: $KEY_FILE"
fi

if [[ -n "${INFOMANIAK_KNOWN_HOSTS_PATH:-}" ]]; then
  KNOWN_HOSTS_FILE="$INFOMANIAK_KNOWN_HOSTS_PATH"
elif [[ -n "${INFOMANIAK_KNOWN_HOSTS:-}" ]]; then
  KNOWN_HOSTS_FILE="${RUNNER_TEMP:-/tmp}/infomaniak_data_known_hosts_$attempt_id"
  printf '%s\n' "$INFOMANIAK_KNOWN_HOSTS" > "$KNOWN_HOSTS_FILE"
  chmod 600 "$KNOWN_HOSTS_FILE"
  cleanup_known_hosts=true
else
  fail "set INFOMANIAK_KNOWN_HOSTS or INFOMANIAK_KNOWN_HOSTS_PATH"
fi
[[ -s "$KNOWN_HOSTS_FILE" ]] || fail "pinned SSH known-hosts file not found or empty: $KNOWN_HOSTS_FILE"

SSH_TARGET="${INFOMANIAK_USER}@${INFOMANIAK_HOST}"
SSH_OPTS=(
  -i "$KEY_FILE"
  -p "$INFOMANIAK_PORT"
  -o BatchMode=yes
  -o StrictHostKeyChecking=yes
  -o "UserKnownHostsFile=$KNOWN_HOSTS_FILE"
  -o ConnectTimeout=10
  -o ServerAliveInterval=15
  -o ServerAliveCountMax=3
)
RSYNC_SSH="ssh -i $KEY_FILE -p $INFOMANIAK_PORT -o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile=$KNOWN_HOSTS_FILE -o ConnectTimeout=10 -o ServerAliveInterval=15 -o ServerAliveCountMax=3"

REMOTE_ROOT="${INFOMANIAK_DATA_ROOT%/}"
REMOTE_TMP="$REMOTE_ROOT/_upload_tmp_$RELEASE_ID"
REMOTE_CURRENT="$REMOTE_ROOT/web_exports"
REMOTE_PREVIOUS="$REMOTE_ROOT/_previous_web_exports"
REMOTE_RETIRED="$REMOTE_ROOT/.xcbenz_retired_forecast"
GC_GUARD="$REMOTE_ROOT/.xcbenz_retired_forecast.guard"
REMOTE_LOCK="$REMOTE_ROOT/.xcbenz_web_exports_publish.lock"
CURRENT_MANIFEST_DIR="${RUNNER_TEMP:-/tmp}/xcbenz_current_manifests_${RELEASE_ID}_$attempt_id"
source "$(dirname "$0")/publication_lease.sh"

maintain_remote_candidates() {
  retry "maintain abandoned remote upload candidates" \
    timeout --signal=TERM "${DEPLOY_LOCK_RELEASE_TIMEOUT_SECONDS}s" \
    ssh "${SSH_OPTS[@]}" "$SSH_TARGET" "
      set -eu
      actual_owner=\$(cat '$REMOTE_LOCK/owner' 2>/dev/null || true)
      protocol=\$(cat '$REMOTE_LOCK/protocol_version' 2>/dev/null || true)
      if [ \"\$actual_owner\" != '$LOCK_ID' ] || [ \"\$protocol\" != '$DEPLOY_LOCK_PROTOCOL_VERSION' ]; then
        echo 'Remote publish lease ownership lost before candidate maintenance' >&2
        exit 49
      fi
      now=\$(date +%s)
      mkdir -p '$REMOTE_CANDIDATE_QUARANTINE_ROOT'
      for candidate in '$REMOTE_ROOT'/_upload_tmp_*; do
        [ -d \"\$candidate\" ] || continue
        [ \"\$candidate\" != '$REMOTE_TMP' ] || continue
        candidate_mtime=\$(stat -c %Y \"\$candidate\" 2>/dev/null || echo 0)
        candidate_age=\$((now - candidate_mtime))
        if [ \"\$candidate_mtime\" -gt 0 ] && [ \"\$candidate_age\" -ge '$DEPLOY_CANDIDATE_QUARANTINE_AFTER_SECONDS' ]; then
          candidate_name=\${candidate##*/}
          quarantine_path='$REMOTE_CANDIDATE_QUARANTINE_ROOT'/\${candidate_name}-\${now}-\$\$
          if mv \"\$candidate\" \"\$quarantine_path\" 2>/dev/null; then
            touch \"\$quarantine_path\"
            echo \"Quarantined abandoned upload candidate path=\$quarantine_path\" >&2
          fi
        fi
      done
      for quarantined in '$REMOTE_CANDIDATE_QUARANTINE_ROOT'/*; do
        [ -d \"\$quarantined\" ] || continue
        quarantine_mtime=\$(stat -c %Y \"\$quarantined\" 2>/dev/null || echo 0)
        quarantine_age=\$((now - quarantine_mtime))
        if [ \"\$quarantine_mtime\" -gt 0 ] && [ \"\$quarantine_age\" -ge '$DEPLOY_CANDIDATE_DELETE_AFTER_SECONDS' ]; then
          rm -rf \"\$quarantined\"
        fi
      done
    "
}

# Also drain at rotation in case another publisher committed after our
# preflight. Never wait for cleanup while holding the lease heartbeat guard.
drain_retired="
    exec 8>'$GC_GUARD'
    flock -w 120 8 || exit 45
    if [ -e '$REMOTE_RETIRED' ] || [ -L '$REMOTE_RETIRED' ]; then
      nice -n 19 rm -r -- '$REMOTE_RETIRED'
    fi
"

preflight_remote_capacity() {
  log "Preflighting remote capacity for ${local_bytes} bytes and ${local_inodes} files"
  if (( DEPLOY_ACCOUNT_QUOTA_BYTES == 0 )); then
    log "Account quota ceiling is not configured; relying on the allocation probe"
  fi
  retry "preflight remote account capacity" \
    ssh "${SSH_OPTS[@]}" "$SSH_TARGET" "
      set -eu
      mkdir -p '$REMOTE_ROOT'
      # Bound retired storage to one generation. Finish interrupted cleanup
      # before accounting for free space, without touching either rollback slot.
      $drain_retired
      flock -u 8
      probe='$REMOTE_ROOT/.xcbenz_capacity_probe_$attempt_id'
      cleanup_probe() { rm -f \"\$probe\"; }
      trap cleanup_probe 0 HUP INT TERM
      probe_bytes='$DEPLOY_CAPACITY_PROBE_MAX_BYTES'
      probe_mebibytes=\$(((probe_bytes + 1048575) / 1048576))
      dd if=/dev/zero of=\"\$probe\" bs=1048576 count=\"\$probe_mebibytes\" conv=fsync 2>/dev/null
      rm -f \"\$probe\"
      trap - 0 HUP INT TERM
      if [ '$DEPLOY_ACCOUNT_QUOTA_BYTES' -gt 0 ]; then
        usage=\$(du -sxk '$DEPLOY_ACCOUNT_QUOTA_USAGE_ROOT')
        usage_kib=\$(printf '%s' \"\$usage\" | awk '{print \$1}')
        usage_bytes=\$((usage_kib * 1024))
        live_kib=0
        for subtree in live_stations webcams radar_maps airspace fai_records satellite_cloud_maps w_forecast; do
          if [ -d '$REMOTE_CURRENT'/\"\$subtree\" ]; then
            subtree_usage=\$(du -sk '$REMOTE_CURRENT'/\"\$subtree\")
            subtree_kib=\$(printf '%s' \"\$subtree_usage\" | awk '{print \$1}')
            live_kib=\$((live_kib + subtree_kib))
          fi
        done
        preserved_live_bytes=\$((live_kib * 1024))
        projected=\$((usage_bytes + $local_bytes + preserved_live_bytes + $DEPLOY_ACCOUNT_QUOTA_RESERVE_BYTES))
        if [ \"\$projected\" -gt '$DEPLOY_ACCOUNT_QUOTA_BYTES' ]; then
          echo \"Account quota preflight failed: usage=\$usage_bytes upload=$local_bytes preserved_live=\$preserved_live_bytes reserve=$DEPLOY_ACCOUNT_QUOTA_RESERVE_BYTES quota=$DEPLOY_ACCOUNT_QUOTA_BYTES\" >&2
          exit 56
        fi
      fi
      df -Pk '$REMOTE_ROOT' >&2
      df -Pik '$REMOTE_ROOT' >&2
    "
}

probe_current_manifest() {
  # Only an explicit empty-site reply can bypass the downgrade check.
  manifest_state="$(ssh "${SSH_OPTS[@]}" "$SSH_TARGET" "
    set -e
    cd '$REMOTE_ROOT'
    if [ -f web_exports/manifest.json ]; then
      echo present
    elif [ ! -e web_exports ] || { [ -x web_exports ] && [ ! -e web_exports/manifest.json ]; }; then
      echo missing
    else
      exit 46
    fi
  ")" || return $?
  [[ "$manifest_state" == present || "$manifest_state" == missing ]]
}

check_publish_freshness() {
  local manifest_state
  retry "check current production manifest" probe_current_manifest
  if [[ "$manifest_state" == present ]]; then
    rm -rf "$CURRENT_MANIFEST_DIR"
    mkdir -p "$CURRENT_MANIFEST_DIR"
    retry "download current production manifests" \
      rsync -az --no-owner --no-group --delete --prune-empty-dirs -e "$RSYNC_SSH" \
        --include='/manifest.json' \
        --include='/wind_maps/' --include='/wind_maps/manifest.json' \
        --include='/sunshine_maps/' --include='/sunshine_maps/manifest.json' \
        --include='/rain_maps/' --include='/rain_maps/manifest.json' \
        --include='/sunrain_maps/' --include='/sunrain_maps/manifest.json' \
        --include='/cloud_maps/' --include='/cloud_maps/manifest.json' \
        --include='/value_tiles/' --include='/value_tiles/v1/' \
        --include='/value_tiles/v1/manifest.json' \
        --exclude='*' \
        "$SSH_TARGET:$REMOTE_CURRENT/" "$CURRENT_MANIFEST_DIR/"
    guard_args=(
      --candidate-root "$WEB_EXPORT_DIR"
      --current-root "$CURRENT_MANIFEST_DIR"
      --require-products wind,sunshine,rain,sunrain,cloud
    )
    if [[ "${ENABLE_VALUE_TILES:-false}" == "true" ]]; then
      guard_args+=(--require-value-tiles)
    fi
    "$PYTHON_BIN" scripts/guard_publish_freshness.py "${guard_args[@]}"
  else
    log "No current production manifest found; freshness guard has nothing to compare"
  fi
}

cleanup_remote_upload_candidate() {
  retry "remove failed remote upload candidate" \
    timeout --signal=TERM "${DEPLOY_LOCK_RELEASE_TIMEOUT_SECONDS}s" \
    ssh "${SSH_OPTS[@]}" "$SSH_TARGET" "
      set -eu
      case '$REMOTE_TMP' in
        '$REMOTE_ROOT'/_upload_tmp_*) ;;
        *) echo 'Refusing to remove unexpected remote upload path' >&2; exit 58 ;;
      esac
      if [ ! -L '$REMOTE_TMP' ] && [ \"\$(cat '$REMOTE_TMP/.owner' 2>/dev/null || true)\" = '$candidate_owner' ]; then
        rm -r -- '$REMOTE_TMP'
      fi
    "
}

cleanup() {
  local exit_code=$?
  stop_lease_heartbeat
  if [[ "$lock_acquired" == "true" ]]; then
    release_remote_lock || log "remote publish lease release failed during cleanup"
  fi
  if (( exit_code != 0 )) && [[ "$candidate_pending" == true ]]; then
    cleanup_remote_upload_candidate \
      || log "failed remote upload candidate cleanup will be handled by retention maintenance"
  fi
  rm -rf "$CURRENT_MANIFEST_DIR"
  close_publish_transport
  if [[ "$cleanup_key" == "true" ]]; then
    rm -f "$KEY_FILE"
  fi
  if [[ "$cleanup_known_hosts" == "true" ]]; then
    rm -f "$KNOWN_HOSTS_FILE"
  fi
  return "$exit_code"
}
candidate_pending=false
trap cleanup EXIT
open_publish_transport

preflight_remote_capacity
phase_done capacity

log "Preparing remote upload directory $REMOTE_TMP"
# Cleanup can run even if every creation reply is lost. The attempt token
# prevents a colliding release ID from reusing or deleting another upload.
candidate_pending=true
retry "prepare remote upload directory" \
  ssh "${SSH_OPTS[@]}" "$SSH_TARGET" "
    set -eu
    if mkdir '$REMOTE_TMP' 2>/dev/null; then
      printf '%s\\n' '$candidate_owner' > '$REMOTE_TMP/.owner'
    fi
    test ! -L '$REMOTE_TMP' || exit 58
    test \"\$(cat '$REMOTE_TMP/.owner' 2>/dev/null || true)\" = '$candidate_owner' || exit 58
    mkdir -p '$REMOTE_TMP/web_exports'
  "

if [[ -f "deploy/infomaniak-data.htaccess" ]]; then
  log "Uploading data host .htaccess"
  retry "upload data host .htaccess" \
    rsync -az -e "$RSYNC_SSH" "deploy/infomaniak-data.htaccess" "$SSH_TARGET:$REMOTE_ROOT/.htaccess"
fi

phase_done setup
UPLOAD_RSYNC_ARGS=(
  -az
  --whole-file
  --no-owner
  --no-group
  --delete
  --exclude=/web_exports_staging/
  --exclude='*.nc'
  --exclude=/live_stations/ --exclude=/webcams/ --exclude=/radar_maps/
  --exclude=/airspace/ --exclude=/fai_records/ --exclude=/satellite_cloud_maps/
  --exclude=/w_forecast/
  --skip-compress=br/gz/tgz/zip/z/rpm/deb/iso/bz2/tbz/xz/txz/zst/7z/xvt/png/jpg/jpeg/webp/gif/mp4/webm
)
if [[ "$DEPLOY_RSYNC_LINK_DEST" == "true" ]]; then
  # Relative to destination ($REMOTE_TMP/web_exports) -> $REMOTE_ROOT/web_exports.
  # Unchanged retained/reused files are hardlinked server-side instead of re-uploaded;
  # modified files are transferred whole (--whole-file avoids rsync 3.2.7->3.2.3
  # delta-transfer checksum verification failures against --link-dest basis files)
  # and written to new inodes without touching $REMOTE_CURRENT.
  UPLOAD_RSYNC_ARGS+=(--link-dest=../../web_exports)
fi

# Freeze complete immutable revisions before the upload. Protect those exact
# directories on both sides of rsync, including retries with --delete.
if [[ "$DEPLOY_RSYNC_LINK_DEST" == true && "${DEPLOY_REUSE_REVISIONS:-true}" == true &&
      "${PRECOMPRESS_VALUE_TILES:-false}" == false && -f "$WEB_EXPORT_DIR/value_tiles/v1/manifest.json" ]]; then
  plan="$("$PYTHON_BIN" "$STAGE_HELPER" plan "$WEB_EXPORT_DIR")"
  linked="$(ssh "${SSH_OPTS[@]}" "$SSH_TARGET" \
    "python3 - stage '$REMOTE_CURRENT' '$REMOTE_TMP/web_exports' '$plan'" < "$STAGE_HELPER")"
  while IFS= read -r directory; do
    [[ -n "$directory" ]] || continue
    [[ "$directory" =~ ^value_tiles/v1/icon-ch[12]/[0-9]{8}_[0-9]{4}/[0-9a-f]{12}$ ]] || fail "invalid staged directory"
    log "Reused immutable revision $directory"
    UPLOAD_RSYNC_ARGS+=("--exclude=/$directory/")
  done <<< "$linked"
fi
phase_done stage

log "Uploading $WEB_EXPORT_DIR to $REMOTE_TMP/web_exports"
retry "upload $WEB_EXPORT_DIR" \
  rsync "${UPLOAD_RSYNC_ARGS[@]}" -e "$RSYNC_SSH" "$WEB_EXPORT_DIR/" "$SSH_TARGET:$REMOTE_TMP/web_exports/"

phase_done upload
acquire_remote_lock
phase_done lock
assert_remote_lease
maintain_remote_candidates
assert_remote_lease
check_publish_freshness
phase_done freshness

log "Preserving live-owned folders in forecast upload"
preserve_live() {
  ssh "${SSH_OPTS[@]}" "$SSH_TARGET" "
  set -e
  current='$REMOTE_CURRENT'
  target='$REMOTE_TMP/web_exports'
  python3 - preserve \"\$current\" \"\$target\" '$DEPLOY_RSYNC_LINK_DEST'
" < "$STAGE_HELPER"
}
retry "preserve live-owned folders" preserve_live
phase_done preserve

log "Switching remote web_exports directory"
assert_remote_lease
retry "switch remote web_exports directory" \
  ssh "${SSH_OPTS[@]}" "$SSH_TARGET" "
    set -e
    command -v flock >/dev/null 2>&1 || { echo 'Remote host requires flock for publish fencing' >&2; exit 57; }
    $drain_retired
    exec 9>'$REMOTE_LOCK_GUARD'
    flock -w '$DEPLOY_LOCK_RELEASE_TIMEOUT_SECONDS' 9 || { echo 'Timed out waiting for publish mutation guard' >&2; exit 52; }
    (
      cd '$REMOTE_LOCK' 2>/dev/null || { echo 'Remote publish lease ownership lost before commit' >&2; exit 49; }
      actual_owner=\$(cat owner 2>/dev/null || true)
      protocol=\$(cat protocol_version 2>/dev/null || true)
      if [ \"\$actual_owner\" != '$LOCK_ID' ] || [ \"\$protocol\" != '$DEPLOY_LOCK_PROTOCOL_VERSION' ]; then
        echo 'Remote publish lease ownership lost before commit' >&2
        exit 49
      fi
      now=\$(date +%s)
      printf '%s\n' \"\$now\" > heartbeat_at.next
      mv heartbeat_at.next heartbeat_at
      touch .
    )
    # Fence the entire rotation. A lost SSH reply must never rotate a
    # second time after the candidate has already been consumed.
    test -f '$REMOTE_TMP/web_exports/manifest.json' || exit 44
    test \"\$(cat '$REMOTE_TMP/.owner' 2>/dev/null || true)\" = '$candidate_owner' || exit 58
    if [ -d '$REMOTE_PREVIOUS' ]; then
      mv -T '$REMOTE_PREVIOUS' '$REMOTE_RETIRED'
    fi
    if [ -d '$REMOTE_CURRENT' ] && ! mv '$REMOTE_CURRENT' '$REMOTE_PREVIOUS'; then
      if [ -d '$REMOTE_RETIRED' ]; then mv '$REMOTE_RETIRED' '$REMOTE_PREVIOUS'; fi
      exit 44
    fi
    if ! mv '$REMOTE_TMP/web_exports' '$REMOTE_CURRENT'; then
      # Restore both the public tree and the preceding rollback generation.
      if [ -d '$REMOTE_PREVIOUS' ]; then mv '$REMOTE_PREVIOUS' '$REMOTE_CURRENT'; fi
      if [ -d '$REMOTE_RETIRED' ]; then mv '$REMOTE_RETIRED' '$REMOTE_PREVIOUS'; fi
      exit 44
    fi
    flock -u 9
    flock -u 8
    rm -- '$REMOTE_TMP/.owner' || true
    rmdir '$REMOTE_TMP' 2>/dev/null || true
"
phase_done switch
assert_remote_lease
release_remote_lock
phase_done release

# The new rollback tree stays intact. Only retire its predecessor, outside
# the publication lease, with no inherited streams keeping SSH alive.
ssh "${SSH_OPTS[@]}" "$SSH_TARGET" "
  if [ -d '$REMOTE_RETIRED' ]; then
    nohup nice -n 19 flock -n '$GC_GUARD' rm -r -- '$REMOTE_RETIRED' </dev/null >/dev/null 2>&1 &
  fi
" || log "Retired generation cleanup deferred to next preflight"
phase_done cleanup

log "Published $WEB_EXPORT_DIR to $DATA_HOST_BASE_URL/web_exports/"
