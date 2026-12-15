# Shared by history restoration and final promotion. Source after SSH configuration.
control_dir=""
lease_heartbeat_pid=""
REMOTE_LOCK_GUARD="$REMOTE_LOCK.guard"
DEPLOY_LOCK_WAIT_SECONDS="${DEPLOY_LOCK_WAIT_SECONDS:-300}"
DEPLOY_LOCK_POLL_SECONDS="${DEPLOY_LOCK_POLL_SECONDS:-5}"
DEPLOY_LOCK_LEASE_SECONDS="${DEPLOY_LOCK_LEASE_SECONDS:-900}"
DEPLOY_LOCK_HEARTBEAT_SECONDS="${DEPLOY_LOCK_HEARTBEAT_SECONDS:-30}"
DEPLOY_LOCK_RECOVERY_GRACE_SECONDS="${DEPLOY_LOCK_RECOVERY_GRACE_SECONDS:-60}"
DEPLOY_LOCK_RELEASE_TIMEOUT_SECONDS="${DEPLOY_LOCK_RELEASE_TIMEOUT_SECONDS:-30}"
DEPLOY_LOCK_RECOVERY_ENABLED="${DEPLOY_LOCK_RECOVERY_ENABLED:-true}"
# Keep abandoned candidates for no more than four days in normal operation:
# six hours before quarantine plus 90 hours in quarantine. The initial grace
# exceeds the expected duration of an active fallback workflow.
DEPLOY_CANDIDATE_QUARANTINE_AFTER_SECONDS="${DEPLOY_CANDIDATE_QUARANTINE_AFTER_SECONDS:-21600}"
DEPLOY_CANDIDATE_DELETE_AFTER_SECONDS="${DEPLOY_CANDIDATE_DELETE_AFTER_SECONDS:-324000}"
DEPLOY_CAPACITY_PROBE_MAX_BYTES="${DEPLOY_CAPACITY_PROBE_MAX_BYTES:-16777216}"
DEPLOY_ACCOUNT_QUOTA_BYTES="${DEPLOY_ACCOUNT_QUOTA_BYTES:-0}"
DEPLOY_ACCOUNT_QUOTA_RESERVE_BYTES="${DEPLOY_ACCOUNT_QUOTA_RESERVE_BYTES:-5368709120}"
DEPLOY_RSYNC_LINK_DEST="${DEPLOY_RSYNC_LINK_DEST:-true}"
DEPLOY_ACCOUNT_QUOTA_USAGE_ROOT="${DEPLOY_ACCOUNT_QUOTA_USAGE_ROOT:-.}"
DEPLOY_LOCK_PROTOCOL_VERSION=1
REMOTE_QUARANTINE_ROOT="$REMOTE_ROOT/.xcbenz_web_exports_publish.quarantine"
REMOTE_CANDIDATE_QUARANTINE_ROOT="$REMOTE_ROOT/.xcbenz_upload_candidate.quarantine"

for numeric_setting in \
  "$DEPLOY_LOCK_WAIT_SECONDS" \
  "$DEPLOY_LOCK_POLL_SECONDS" \
  "$DEPLOY_LOCK_LEASE_SECONDS" \
  "$DEPLOY_LOCK_HEARTBEAT_SECONDS" \
  "$DEPLOY_LOCK_RECOVERY_GRACE_SECONDS" \
  "$DEPLOY_LOCK_RELEASE_TIMEOUT_SECONDS" \
  "$DEPLOY_CANDIDATE_QUARANTINE_AFTER_SECONDS" \
  "$DEPLOY_CANDIDATE_DELETE_AFTER_SECONDS" \
  "$DEPLOY_CAPACITY_PROBE_MAX_BYTES" \
  "$DEPLOY_ACCOUNT_QUOTA_RESERVE_BYTES"; do
  [[ "$numeric_setting" =~ ^[0-9]+$ ]] || fail "publish lock timings must be integers"
  (( numeric_setting > 0 )) || fail "publish lock timings must be positive"
done
[[ "$DEPLOY_ACCOUNT_QUOTA_BYTES" =~ ^[0-9]+$ ]] \
  || fail "DEPLOY_ACCOUNT_QUOTA_BYTES must be a non-negative integer"
if (( DEPLOY_LOCK_HEARTBEAT_SECONDS * 2 >= DEPLOY_LOCK_LEASE_SECONDS )); then
  fail "publish lock lease must exceed two heartbeat intervals"
fi
if (( DEPLOY_LOCK_RELEASE_TIMEOUT_SECONDS >= DEPLOY_LOCK_LEASE_SECONDS )); then
  fail "publish lock release timeout must be shorter than the lease"
fi
if (( DEPLOY_CANDIDATE_DELETE_AFTER_SECONDS <= DEPLOY_CANDIDATE_QUARANTINE_AFTER_SECONDS )); then
  fail "candidate delete retention must exceed quarantine retention"
fi

acquire_remote_lock() {
  log "Acquiring remote publish lock $REMOTE_LOCK"
  retry "acquire remote publish lock" \
    ssh "${SSH_OPTS[@]}" "$SSH_TARGET" "
    set -eu
    command -v flock >/dev/null 2>&1 || { echo 'Remote host requires flock for publish fencing' >&2; exit 57; }
    mkdir -p '$REMOTE_ROOT'
    exec 9>'$REMOTE_LOCK_GUARD'
    acquired_here=0
    metadata_ready=0
    cleanup_partial_lease() {
      if [ \"\$acquired_here\" -eq 1 ] && [ \"\$metadata_ready\" -eq 0 ]; then
        partial_owner=\$(cat '$REMOTE_LOCK/owner' 2>/dev/null || true)
        if [ -z \"\$partial_owner\" ] || [ \"\$partial_owner\" = '$LOCK_ID' ]; then
          rm -rf '$REMOTE_LOCK'
        fi
      fi
    }
    trap cleanup_partial_lease 0
    trap 'cleanup_partial_lease; exit 51' HUP INT TERM
    deadline=\$((\$(date +%s) + $DEPLOY_LOCK_WAIT_SECONDS))
    while true; do
      now=\$(date +%s)
      flock -w '$DEPLOY_LOCK_RELEASE_TIMEOUT_SECONDS' 9 || { echo 'Timed out waiting for publish mutation guard' >&2; exit 52; }
      if mkdir '$REMOTE_LOCK' 2>/dev/null; then
        acquired_here=1
        break
      fi

      protocol=\$(cat '$REMOTE_LOCK/protocol_version' 2>/dev/null || true)
      observed_owner=\$(cat '$REMOTE_LOCK/owner' 2>/dev/null || true)
      heartbeat=\$(cat '$REMOTE_LOCK/heartbeat_at' 2>/dev/null || true)
      lease=\$(cat '$REMOTE_LOCK/lease_seconds' 2>/dev/null || true)
      expired=0
      if [ '$DEPLOY_LOCK_RECOVERY_ENABLED' = 'true' ] && [ \"\$protocol\" = '$DEPLOY_LOCK_PROTOCOL_VERSION' ]; then
        case \"\$heartbeat\" in ''|*[!0-9]*) ;; *)
          case \"\$lease\" in ''|*[!0-9]*) ;; *)
            if [ \"\$now\" -gt \$((heartbeat + lease + $DEPLOY_LOCK_RECOVERY_GRACE_SECONDS)) ]; then
              expired=1
            fi
          esac
        esac
      fi

      if [ \"\$expired\" -eq 1 ]; then
        previous_owner=\$(cat '$REMOTE_LOCK/owner' 2>/dev/null || true)
        current_protocol=\$(cat '$REMOTE_LOCK/protocol_version' 2>/dev/null || true)
        current_heartbeat=\$(cat '$REMOTE_LOCK/heartbeat_at' 2>/dev/null || true)
        current_lease=\$(cat '$REMOTE_LOCK/lease_seconds' 2>/dev/null || true)
        current_now=\$(date +%s)
        still_expired=0
        if [ \"\$current_protocol\" = '$DEPLOY_LOCK_PROTOCOL_VERSION' ]; then
          case \"\$current_heartbeat\" in ''|*[!0-9]*) ;; *)
            case \"\$current_lease\" in ''|*[!0-9]*) ;; *)
              if [ \"\$previous_owner\" = \"\$observed_owner\" ] && [ \"\$current_now\" -gt \$((current_heartbeat + current_lease + $DEPLOY_LOCK_RECOVERY_GRACE_SECONDS)) ]; then
                still_expired=1
              fi
            esac
          esac
        fi
        if [ \"\$still_expired\" -eq 1 ]; then
          mkdir -p '$REMOTE_QUARANTINE_ROOT'
          quarantine_path='$REMOTE_QUARANTINE_ROOT'/\$(date -u +%Y%m%dT%H%M%SZ)-\$\$
          if mv '$REMOTE_LOCK' \"\$quarantine_path\" 2>/dev/null; then
            echo \"Quarantined expired publish lease owner=\$previous_owner path=\$quarantine_path\" >&2
          fi
        fi
        flock -u 9
        continue
      fi

      if [ \"\$now\" -ge \"\$deadline\" ]; then
        flock -u 9
        echo 'Timed out waiting for $REMOTE_LOCK' >&2
        exit 42
      fi
      flock -u 9
      sleep '$DEPLOY_LOCK_POLL_SECONDS'
    done
    printf '%s\n' '$LOCK_ID' > '$REMOTE_LOCK/owner'
    printf '%s\n' '$DEPLOY_LOCK_PROTOCOL_VERSION' > '$REMOTE_LOCK/protocol_version'
    printf '%s\n' 'forecast' > '$REMOTE_LOCK/publisher'
    printf '%s\n' '$(hostname)' > '$REMOTE_LOCK/host'
    printf '%s\n' '$$' > '$REMOTE_LOCK/pid'
    printf '%s\n' '$DEPLOY_LOCK_LEASE_SECONDS' > '$REMOTE_LOCK/lease_seconds'
    acquired_at=\$(date +%s)
    printf '%s\n' \"\$acquired_at\" > '$REMOTE_LOCK/acquired_at_epoch'
    date -u +%Y-%m-%dT%H:%M:%SZ > '$REMOTE_LOCK/acquired_at'
    printf '%s\n' \"\$acquired_at\" > '$REMOTE_LOCK/heartbeat_at'
    touch '$REMOTE_LOCK'
    metadata_ready=1
    flock -u 9
    trap - 0 HUP INT TERM
  "
  lock_acquired=true
  start_lease_heartbeat
}

refresh_remote_lease() {
  timeout --signal=TERM "${DEPLOY_LOCK_RELEASE_TIMEOUT_SECONDS}s" \
    ssh "${SSH_OPTS[@]}" "$SSH_TARGET" "
      set -eu
      command -v flock >/dev/null 2>&1 || { echo 'Remote host requires flock for publish fencing' >&2; exit 57; }
      exec 9>'$REMOTE_LOCK_GUARD'
      flock -w '$DEPLOY_LOCK_RELEASE_TIMEOUT_SECONDS' 9 || { echo 'Timed out waiting for publish mutation guard' >&2; exit 52; }
      cd '$REMOTE_LOCK' 2>/dev/null || { echo 'Remote publish lease ownership lost' >&2; exit 49; }
      actual_owner=\$(cat owner 2>/dev/null || true)
      protocol=\$(cat protocol_version 2>/dev/null || true)
      if [ \"\$actual_owner\" != '$LOCK_ID' ] || [ \"\$protocol\" != '$DEPLOY_LOCK_PROTOCOL_VERSION' ]; then
        echo 'Remote publish lease ownership lost' >&2
        exit 49
      fi
      now=\$(date +%s)
      printf '%s\n' \"\$now\" > heartbeat_at.next
      mv heartbeat_at.next heartbeat_at
      touch .
      flock -u 9
    "
}

lease_heartbeat_loop() {
  local child=""
  trap 'if [[ -n "$child" ]]; then kill "$child" 2>/dev/null || true; wait "$child" 2>/dev/null || true; fi; exit 0' TERM INT
  while true; do
    sleep "$DEPLOY_LOCK_HEARTBEAT_SECONDS" </dev/null >/dev/null 2>&1 &
    child=$!
    wait "$child" || return 1
    child=""
    if ! refresh_remote_lease; then
      log "remote publish lease heartbeat failed"
      return 1
    fi
  done
}

start_lease_heartbeat() {
  lease_heartbeat_loop &
  lease_heartbeat_pid=$!
}

stop_lease_heartbeat() {
  if [[ -n "$lease_heartbeat_pid" ]]; then
    kill "$lease_heartbeat_pid" >/dev/null 2>&1 || true
    wait "$lease_heartbeat_pid" >/dev/null 2>&1 || true
    lease_heartbeat_pid=""
  fi
}

assert_remote_lease() {
  if [[ -z "$lease_heartbeat_pid" ]] || ! kill -0 "$lease_heartbeat_pid" >/dev/null 2>&1; then
    fail "remote publish lease heartbeat is not running"
  fi
  retry "verify remote publish lease" refresh_remote_lease
}

release_remote_lock() {
  if [[ "$lock_acquired" != "true" ]]; then
    return
  fi

  stop_lease_heartbeat
  retry "release remote publish lease" \
    timeout --signal=TERM "${DEPLOY_LOCK_RELEASE_TIMEOUT_SECONDS}s" \
    ssh "${SSH_OPTS[@]}" "$SSH_TARGET" "
      set -eu
      command -v flock >/dev/null 2>&1 || { echo 'Remote host requires flock for publish fencing' >&2; exit 57; }
      exec 9>'$REMOTE_LOCK_GUARD'
      flock -w '$DEPLOY_LOCK_RELEASE_TIMEOUT_SECONDS' 9 || { echo 'Timed out waiting for publish mutation guard' >&2; exit 52; }
      actual_owner=\$(cat '$REMOTE_LOCK/owner' 2>/dev/null || true)
      if [ -d '$REMOTE_LOCK' ] && [ \"\$actual_owner\" = '$LOCK_ID' ]; then
        rm -rf '$REMOTE_LOCK'
      fi
      flock -u 9
    "
  lock_acquired=false
}


open_publish_transport() {
  control_dir="$(mktemp -d /tmp/xc-pub.XXXXXXXX)"
  SSH_OPTS+=(-o ControlMaster=auto -o ControlPersist=15s -o "ControlPath=$control_dir/socket")
  RSYNC_SSH+=" -o ControlMaster=auto -o ControlPersist=15s -o ControlPath=$control_dir/socket"
}

close_publish_transport() {
  if [[ -n "${control_dir:-}" ]]; then
    if [[ -S "$control_dir/socket" ]]; then
      ssh "${SSH_OPTS[@]}" -O exit "$SSH_TARGET" >/dev/null 2>&1 || true
    fi
    rmdir -- "$control_dir" 2>/dev/null || true
  fi
}
