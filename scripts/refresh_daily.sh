#!/usr/bin/env bash
# Daily dataset refresh for the LTX catalogue repository.
#
# Runs unattended, never blocks, and always leaves a readable log.  Each
# stage is bounded; a failing stage logs the reason and the script exits
# non-zero instead of waiting for a human.
#
# Stages
#   0. refresh the upstream gate cookie (the site sits behind an app-level
#      Turnstile gate; without a valid cookie the API refuses to serve)
#   1. harvest the full catalogue from the upstream site
#   2. merge into the previous full CSV (append-only)
#   3. normalise + fill empty cells from the javdb cache
#   4. subset to the published columns, with redaction
#   5. de-duplicate by file identity (ed2k size+md4 / magnet btih)
#   6. fill the remaining gaps from the web
#   7. regenerate the README from the published CSV
#   8. validate
#   9. commit + push (only when the data actually changed)
#
# Env (all required — no local path is baked into the published repo)
#   LTX_WORK        working dir with the site harvester
#   LTX_REPO_DIR    the git working tree
#   LTX_REPO_URL    git remote
#   LTX_SSH_KEY     the deploy key used to push
#   LTX_LOG_DIR     where the run log goes (default $LTX_REPO_DIR/logs)
set -uo pipefail

# The working tree holds only the data and the scripts; every path that
# points at the machine running the job is read from the environment so no
# local layout leaks into the published repository.
WORK="${LTX_WORK:?LTX_WORK must point at the harvest workspace}"
REPO_DIR="${LTX_REPO_DIR:?LTX_REPO_DIR must point at the git working tree}"
REPO_URL="${LTX_REPO_URL:?LTX_REPO_URL must be set}"
SSH_KEY="${LTX_SSH_KEY:?LTX_SSH_KEY must point at the deploy key}"
COOKIE_FILE="${LTX_COOKIE_FILE:-/tmp/ltx_cookies.json}"
LOG_DIR="${LTX_LOG_DIR:-$REPO_DIR/logs}"
LOG="$LOG_DIR/refresh-$(date +%Y%m%d).log"

mkdir -p "$LOG_DIR"
exec >>"$LOG" 2>&1
echo "=================== $(date '+%F %T') refresh start ==================="

log() { printf '[%s] %s\n' "$(date '+%F %T')" "$*"; }
die() { log "ERROR: $*"; exit 1; }

export GIT_SSH_COMMAND="ssh -i $SSH_KEY -o StrictHostKeyChecking=no -o IdentitiesOnly=yes"

# ---- 0. gate cookie ------------------------------------------------------
# The app-level gate cookie (ltx_pass + cf_clearance) lives about 7 days from
# the moment it is solved.  A cookie that is still valid at the start of the
# run can expire MID-harvest: the handshake succeeds, 8000 items are paged in
# and then every further call answers 403 {"reason":"verify"}.  So age the jar
# explicitly and re-solve before touching the API when it is close to expiry.
COOKIE_AGE_LIMIT=$((6*24*3600))
if [ -s "$COOKIE_FILE" ]; then
  COOKIE_AGE=$(( $(date +%s) - $(stat -c %Y "$COOKIE_FILE") ))
else
  COOKIE_AGE=999999999
fi
if [ ! -s "$COOKIE_FILE" ]; then
  log "gate cookie missing -> solving via local Chrome"
  python3 "$WORK/solve_gate3.py" --out "$COOKIE_FILE" \
    || die "could not obtain the gate cookie (site will be skipped today)"
elif [ "$COOKIE_AGE" -ge "$COOKIE_AGE_LIMIT" ]; then
  log "gate cookie is $((COOKIE_AGE/86400))d old (limit 6d) -> re-solving before harvest"
  python3 "$WORK/solve_gate3.py" --out "$COOKIE_FILE" \
    || die "could not refresh the gate cookie"
else
  log "gate cookie present ($((COOKIE_AGE/3600))h old), verifying"
  ( cd "$WORK" && node probe2.mjs ) || {
    log "gate cookie stale -> re-solving"
    python3 "$WORK/solve_gate3.py" --out "$COOKIE_FILE" \
      || die "could not refresh the gate cookie"
  }
fi

# ---- 1. harvest ----------------------------------------------------------
log "harvesting the catalogue"
( cd "$WORK" && node dump_all2.mjs ) || die "harvest failed"
python3 -c "
import json
d=json.load(open('$WORK/raw_meta.json'))
print('site total:', d.get('total'), 'harvested:', d.get('harvested'))
" || die "site dump unreadable"

# ---- 2..8. pipeline ------------------------------------------------------
log "running the publish pipeline"
bash "$REPO_DIR/scripts/run_pipeline.sh" || die "pipeline failed"

# ---- 9. publish ----------------------------------------------------------
log "publishing"
bash "$REPO_DIR/scripts/publish.sh" "$REPO_URL" main || die "publish failed"

echo "=================== $(date '+%F %T') refresh done ==================="
