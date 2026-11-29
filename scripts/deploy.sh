#!/bin/bash
# Deploy origin/main to Firebase (functions api, daily_feed_worker, worker + hosting),
# then check the live site. Stops at the first failure.
#
#   1. clean temporary worktree at origin/main (never deploys a dirty or local branch)
#   2. full test suite with functions/venv
#   3. firebase deploy
#   4. live checks: /setup, /connect, /eap/st-vrain-valley return 200; a bad capture
#      token gets 401 on POST /api/workflows/captures
#
# Usage: scripts/deploy.sh [--ref origin/main] [--dry-run] [--checks-only]
#   --dry-run      steps 1-2 only, print the deploy command instead of running it
#   --checks-only  step 4 only, against the live site
# Env:   MEMNON_DEV       dev checkout that owns functions/venv (default ~/Sites/memnon)
#        MEMNON_BASE_URL  site to check                         (default https://memnon.app)
set -euo pipefail

DEV="${MEMNON_DEV:-$HOME/Sites/memnon}"
BASE_URL="${MEMNON_BASE_URL:-https://memnon.app}"
REF="origin/main"
DRY_RUN=0
CHECKS_ONLY=0
TARGETS="functions:api,functions:daily_feed_worker,functions:worker,hosting"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --ref) REF="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    --checks-only) CHECKS_ONLY=1; shift ;;
    -h|--help) sed -n '2,16p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

step() { echo ""; echo "==> $*"; }
die()  { echo "FAILED: $*" >&2; exit 1; }

expect_status() {
  local want="$1" got="$2" what="$3"
  [[ "$got" == "$want" ]] || die "$what returned $got, expected $want"
  echo "    $want  $what"
}

live_checks() {
  step "Live checks against $BASE_URL"
  local path
  for path in /setup /connect /eap/st-vrain-valley; do
    expect_status 200 "$(curl -sS -o /dev/null -w '%{http_code}' --max-time 20 "$BASE_URL$path")" "GET $path"
  done
  # A malformed token is rejected before any capture work happens; nothing is created.
  expect_status 401 "$(curl -sS -o /dev/null -w '%{http_code}' --max-time 20 -X POST \
    -H "Authorization: Bearer mcap_deploy-check-invalid" \
    "$BASE_URL/api/workflows/captures")" "POST /api/workflows/captures (bad capture token)"
}

if [[ "$CHECKS_ONLY" == 1 ]]; then
  live_checks
  echo ""; echo "Live checks passed."
  exit 0
fi

[[ -x "$DEV/functions/venv/bin/python" ]] || die "no functions/venv in $DEV (see README: Python Versions)"
if [[ "$DRY_RUN" == 0 ]]; then
  command -v firebase >/dev/null || die "firebase CLI not found"
fi

step "Clean worktree at $REF"
git -C "$DEV" fetch --quiet origin
WT="$(mktemp -d "${TMPDIR:-/tmp}/memnon-deploy.XXXXXX")"
cleanup() { git -C "$DEV" worktree remove --force "$WT" >/dev/null 2>&1 || rm -rf "$WT"; }
trap cleanup EXIT
git -C "$DEV" worktree add --quiet --detach "$WT" "$REF"
# firebase deploy discovers functions by running functions/venv; reuse the dev one
# (gitignored, and excluded from the upload by firebase.json).
ln -s "$DEV/functions/venv" "$WT/functions/venv"
echo "    $(git -C "$WT" log -1 --format='%h %s')"

step "Tests"
(cd "$WT" && functions/venv/bin/python -m pytest -q tests) || die "tests"

step "firebase deploy --only $TARGETS"
if [[ "$DRY_RUN" == 1 ]]; then
  echo "    dry run, not deploying: (cd <worktree> && firebase deploy --only $TARGETS)"
  exit 0
fi
(cd "$WT" && firebase deploy --only "$TARGETS") || die "firebase deploy"

live_checks
echo ""; echo "Deployed $(git -C "$WT" rev-parse --short HEAD) and live checks passed."
