#!/bin/sh
# provision_claude_account.sh LABEL [--dry-run]
#
# Make ~/.claude-LABEL (a second Claude login's CLAUDE_CONFIG_DIR, created and signed in to by the
# operator, see the enrolment text) carry the fleet's settings, so a seat that is ever
# switched there keeps the hooks, the status line, skills, agents, commands and CLAUDE.md.
# Each entry is a SYMLINK to the fleet's own (one copy, never drifts). profile_switcher's
# provision_gaps() checks exactly these names (FLEET_REQUIRED) before any switch.
#
# Never touches the login: .credentials.json and .claude.json are per account and are never
# read, linked, moved or removed. Never overwrites anything: an entry that exists and is not
# already the right link is reported and left alone (exit 3).
#
# FLEET_SRC (default ~/.claude) and HOME choose the dirs; tests point both at scratch dirs.
set -eu
LABEL=${1:-}
DRY=${2:-}
case "$LABEL" in '' | *[!A-Za-z0-9._-]* ) echo "usage: $0 LABEL [--dry-run]  (LABEL: letters, digits, . _ -)" >&2; exit 2 ;; esac
[ -z "$DRY" ] || [ "$DRY" = "--dry-run" ] || { echo "unknown option: $DRY" >&2; exit 2; }
SRC=${FLEET_SRC:-$HOME/.claude}
DST=$HOME/.claude-$LABEL
[ -d "$SRC" ] || { echo "no fleet dir $SRC" >&2; exit 2; }
[ -d "$DST" ] && [ ! -L "$DST" ] || { echo "refusing: $DST is not a real dir (the operator creates it: install -d -m 700 $DST)" >&2; exit 2; }
S_REAL=$(cd "$SRC" && pwd -P); D_REAL=$(cd "$DST" && pwd -P)
[ "$S_REAL" != "$D_REAL" ] || { echo "refusing: $DST is the fleet dir itself" >&2; exit 2; }

# REQUIRED = profile_switcher.FLEET_REQUIRED; OPTIONAL are linked when the fleet has them.
REQUIRED="settings.json hooks skills agents commands CLAUDE.md"
OPTIONAL="settings.local.json plugins"
rc=0
for name in $REQUIRED $OPTIONAL; do
  case "$name" in .credentials.json | .claude.json) echo "BUG: login file in the list" >&2; exit 9 ;; esac
  src="$S_REAL/$name"; dst="$DST/$name"
  [ -e "$src" ] || { echo "skip   $name (the fleet has none)"; continue; }
  if [ -L "$dst" ] && [ "$(readlink "$dst")" = "$src" ]; then echo "ok     $name"; continue; fi
  if [ -e "$dst" ] || [ -L "$dst" ]; then echo "EXISTS $name (not the fleet's link; left alone)"; rc=3; continue; fi
  if [ "$DRY" = "--dry-run" ]; then echo "would  ln -s $src $dst"; else ln -s "$src" "$dst" && echo "linked $name"; fi
done
# Never part of it: the login. Report only that it is there (metadata, never the contents).
for f in .credentials.json .claude.json; do
  [ -e "$DST/$f" ] && echo "login  $f present (untouched)" || echo "login  $f absent (the operator signs in)"
done
exit $rc
