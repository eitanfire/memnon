#!/bin/bash
# Update the production checkout of the voice pipeline.
#
# Production code runs from its own worktree (default ~/Sites/memnon-prod), detached at
# origin/main, so the LaunchAgent no longer runs whatever branch the dev checkout has out.
# A candidate worktree is checked before the live checkout is moved.
# Config and runtime data are NOT copied: the agent keeps pointing at the existing
# config.json via --config, and relative paths in it still resolve against that file's
# directory (see load_config in src/voice_pipeline.py).
#
# This script never touches launchd. It renders the plist and prints the
# launchctl commands; run them yourself.
#
# Usage: scripts/prod-update.sh [--ref origin/main]
# Env:   MEMNON_DEV     dev checkout that owns the worktrees   (default ~/Sites/memnon)
#        MEMNON_PROD    production worktree                    (default ~/Sites/memnon-prod)
#        MEMNON_CONFIG  config the agent runs with             (default $MEMNON_DEV/config.json)
#        MEMNON_PYTHON  interpreter used to create .venv       (default python3.12)
set -euo pipefail

DEV="${MEMNON_DEV:-$HOME/Sites/memnon}"
PROD="${MEMNON_PROD:-$HOME/Sites/memnon-prod}"
CONFIG="${MEMNON_CONFIG:-$DEV/config.json}"
PYTHON="${MEMNON_PYTHON:-python3.12}"
REF="origin/main"
LABEL="com.memnon.voice-pipeline"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --ref) REF="$2"; shift 2 ;;
    -h|--help) sed -n '2,17p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

step() { echo ""; echo "==> $*"; }
die()  { echo "error: $*" >&2; exit 1; }

[[ -d "$DEV/.git" || -f "$DEV/.git" ]] || die "dev checkout not found at $DEV"
[[ -f "$CONFIG" ]] || die "config not found at $CONFIG"

step "Fetching origin"
git -C "$DEV" fetch --quiet origin
TARGET="$(git -C "$DEV" rev-parse --verify "$REF^{commit}")" \
  || die "cannot resolve $REF to a commit"

step "Checking production worktree"
if [[ -e "$PROD" ]]; then
  git -C "$PROD" rev-parse --is-inside-work-tree >/dev/null 2>&1 \
    || die "$PROD exists but is not a git worktree"
  if [[ -n "$(git -C "$PROD" status --porcelain --untracked-files=no)" ]]; then
    die "$PROD has local changes to tracked files; production must stay clean"
  fi
  [[ "$(git -C "$PROD" rev-parse --show-toplevel)" == "$(cd "$PROD" && pwd -P)" ]] \
    || die "$PROD is inside another worktree"
else
  # Initial setup has no running production checkout to protect.
  git -C "$DEV" worktree add --quiet --detach "$PROD" "$TARGET"
fi

step "Staging $REF"
STAGE="$(mktemp -d "${TMPDIR:-/tmp}/memnon-prod-update.XXXXXX")"
rmdir "$STAGE"
cleanup() { git -C "$DEV" worktree remove --force "$STAGE" >/dev/null 2>&1 || true; }
trap cleanup EXIT
git -C "$DEV" worktree add --quiet --detach "$STAGE" "$TARGET"
echo "    $(git -C "$STAGE" log -1 --format='%h %s')"

step "Checking paths in $CONFIG"
# Every path-like string in the config, resolved the way load_config does (relative to
# the config's directory). Paths inside the dev checkout are fine when they are local
# data (gitignored); paths to tracked files there are code that still follows the dev
# branch, and should point at $PROD instead.
RUNTIME_DIR="$(python3 - "$CONFIG" "$DEV" <<'PY'
import json, os, subprocess, sys
from pathlib import Path

config_path = Path(sys.argv[1]).resolve()
dev = Path(sys.argv[2]).resolve()
base = config_path.parent
config = json.loads(config_path.read_text(encoding="utf-8"))
tracked = set(subprocess.run(["git", "-C", str(dev), "ls-files"], capture_output=True,
                             text=True, check=True).stdout.splitlines())

def resolve(raw):
    p = Path(os.path.expandvars(os.path.expanduser(raw)))
    return p.resolve() if p.is_absolute() else (base / p).resolve()

def walk(node, key=""):
    if isinstance(node, dict):
        for k, v in node.items():
            yield from walk(v, f"{key}.{k}" if key else k)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from walk(v, f"{key}[{i}]")
    elif isinstance(node, str) and "{" not in node and "://" not in node and (
        node.startswith(("/", "~", "./", "../")) or "/" in node
    ):
        yield key, node

problems = 0
for key, raw in walk(config):
    path = resolve(raw)
    try:
        rel = path.relative_to(dev)
    except ValueError:
        rel = None
    is_code = rel is not None and (
        str(rel) in tracked
        or any(t.startswith(f"{rel}/") and not t.endswith("/.gitkeep") for t in tracked)
    )
    if is_code:
        problems += 1
        print(f"    CODE    {key}: {raw} -> tracked file in the dev checkout; point it at the prod checkout",
              file=sys.stderr)
    elif not path.exists():
        print(f"    MISSING {key}: {raw} -> {path}", file=sys.stderr)
    elif rel is not None:
        print(f"    ok      {key}: {raw} (local data in the dev checkout)", file=sys.stderr)
if problems:
    raise SystemExit(f"{problems} config path(s) run tracked code from the dev checkout")
print("    no config path runs code from the dev checkout", file=sys.stderr)

print(resolve(config.get("runtime_dir", "./runtime")))
PY
)"

step "Rendering the LaunchAgent plist"
RENDERED="$PROD/.local/$LABEL.plist"
mkdir -p "$PROD/.local"
sed -e "s#__PROD_ROOT__#$PROD#g" \
    -e "s#__CONFIG_PATH__#$CONFIG#g" \
    -e "s#__RUNTIME_DIR__#$RUNTIME_DIR#g" \
    "$STAGE/launchd/$LABEL.prod.plist" > "$RENDERED"
plutil -lint "$RENDERED" >/dev/null
echo "    $RENDERED"

step "Installing candidate requirements into $PROD/.venv"
# The live checkout is still on its previous commit while dependencies are
# installed and the candidate is checked. A failed install cannot switch code.
if [[ ! -x "$PROD/.venv/bin/python" ]]; then
  command -v "$PYTHON" >/dev/null || die "$PYTHON not found (set MEMNON_PYTHON)"
  "$PYTHON" -m venv "$PROD/.venv"
fi
"$PROD/.venv/bin/python" -m pip install --quiet --upgrade pip
"$PROD/.venv/bin/python" -m pip install --quiet -r "$STAGE/requirements-prod.txt"
echo "    $("$PROD/.venv/bin/python" --version)"

step "Smoke test (no processing)"
"$PROD/.venv/bin/python" "$STAGE/src/voice_pipeline.py" --help >/dev/null
echo "    voice_pipeline.py imports cleanly"

step "Switching production checkout to $REF"
PREVIOUS="$(git -C "$PROD" rev-parse HEAD)"
if ! git -C "$PROD" checkout --quiet --detach "$TARGET"; then
  git -C "$PROD" checkout --quiet --force --detach "$PREVIOUS" \
    || die "checkout failed and rollback to $PREVIOUS also failed"
  die "checkout failed; restored $PREVIOUS"
fi
echo "    $(git -C "$PROD" log -1 --format='%h %s')"

cat <<EOF

Not run. To restart the agent on the prod checkout:

  cp "$HOME/Library/LaunchAgents/$LABEL.plist" "$RUNTIME_DIR/$LABEL.plist.bak-\$(date +%Y%m%d)"
  launchctl bootout gui/\$(id -u)/$LABEL
  cp "$RENDERED" "$HOME/Library/LaunchAgents/$LABEL.plist"
  launchctl bootstrap gui/\$(id -u) "$HOME/Library/LaunchAgents/$LABEL.plist"
  launchctl print gui/\$(id -u)/$LABEL | grep -E 'state|program|working directory'

After the switch, later updates only need this script: the agent starts a fresh
--once process every 60 s, so new code is picked up without a restart. Re-run the
bootout/bootstrap pair only when the plist itself changes.
EOF
