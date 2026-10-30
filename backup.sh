#!/usr/bin/env bash
set -euo pipefail

TIMESTAMP=$(date +%Y-%m-%d_%H%M%S)
BACKUP_NAME="bob_backup_${TIMESTAMP}.zip"
# Write to data2 so backups never contend with (or fill) the root disk
BACKUP_DIR="/mnt/data2/bob-backups"
mountpoint -q /mnt/data2 || { echo "ERROR: /mnt/data2 is not mounted, aborting"; exit 1; }
mkdir -p "$BACKUP_DIR"
BACKUP_PATH="${BACKUP_DIR}/${BACKUP_NAME}"
CONFIG_DIR="$HOME/config"
DATA_DIR="$HOME/data"
WORKSPACE_DIR="$HOME/workspace"

# Collect files into a temp staging dir
# Stage on data2 too — /tmp sits on the root disk and fills it mid-backup
STAGE=$(mktemp -d "${BACKUP_DIR}/.staging.XXXXXX")
# chmod first: the persona bundle (workspace/self) is copied read-only and
# a bare rm -rf left every night's staging dir behind (~3G by 2026-10-29)
cleanup() { chmod -R u+w "$STAGE" 2>/dev/null; rm -rf "$STAGE"; }
trap cleanup EXIT

# bob.db via SQLite's online backup — consistent while the server writes
# (a plain cp of db + wal + shm can tear mid-checkpoint)
mkdir -p "$STAGE/data"
sqlite3 "$DATA_DIR/bob.db" ".backup '$STAGE/data/bob.db'"

for db in \
  "$DATA_DIR/whatsappbridge/.env"; do
  if [ -f "$db" ]; then
    dest="$STAGE/$(echo "$db" | sed "s|^$HOME/||")"
    mkdir -p "$(dirname "$dest")"
    cp "$db" "$dest"
  fi
done

# Config directory
if [ -d "$CONFIG_DIR" ]; then
  mkdir -p "$STAGE/config"
  cp -r "$CONFIG_DIR"/.env "$STAGE/config/" 2>/dev/null || true
  for f in "$CONFIG_DIR"/settings*.json; do
    [ -f "$f" ] || continue
    dest="$STAGE/$(echo "$f" | sed "s|^$HOME/||")"
    mkdir -p "$(dirname "$dest")"
    cp "$f" "$dest"
  done
fi

# Data directory (non-code runtime data)
if [ -d "$DATA_DIR" ]; then
  # bob.db* is the .backup above; bob.db.pre-* are one-off migration
  # snapshots (backups/ likewise) — none belong in every nightly
  rsync -a --exclude='*.log' --exclude='backups/' --exclude='bob.db' \
    --exclude='bob.db-wal' --exclude='bob.db-shm' --exclude='bob.db.pre-*' \
    "$DATA_DIR/" "$STAGE/data/"
fi

# Workspace directory
if [ -d "$WORKSPACE_DIR" ]; then
  # aus-legal: the public corpus + its search indexes are rebuildable
  # (scripts/rebuild_index.py) and were ~57G of every 43G zip from 22 Sep;
  # the crawled WA eCourts data is not, and stays in.
  # No cp fallback: a failed rsync (e.g. disk full) must fail the backup,
  # not re-copy the whole workspace on top of a partial one.
  rsync -a --exclude='*.log' \
    --exclude='skills/aus-legal/data/index/' \
    --exclude='skills/aus-legal/data/index_old/' \
    --exclude='skills/aus-legal/data/index_fresh/' \
    --exclude='skills/aus-legal/data/corpus.jsonl' \
    "$WORKSPACE_DIR/" "$STAGE/workspace/"
fi

# Project-level config files (not source code)
PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
for f in \
  "$PROJECT_DIR/.env" \
  "$PROJECT_DIR/.env.local" \
  "$PROJECT_DIR/pyproject.toml" \
  "$PROJECT_DIR/DOCS.yaml" \
  "$PROJECT_DIR/packages/bob-server/pyproject.toml"; do
  [ -f "$f" ] || continue
  dest="$STAGE/$(echo "$f" | sed "s|^$HOME/||")"
  mkdir -p "$(dirname "$dest")"
  cp "$f" "$dest"
done

# Zip it up
cd "$STAGE"
zip -r "$BACKUP_PATH" .
cd - > /dev/null

echo "Backup created: ${BACKUP_PATH}"
echo "Size: $(du -h "$BACKUP_PATH" | cut -f1)"

# Retention: last 7 dailies + the newest backup of each of the 4 most
# recent ISO weeks before those. Nothing pruned before 2026-10-29 — 75 zips
# filled /mnt/data2 and the nightly started failing.
mapfile -t ALL < <(ls -1 "$BACKUP_DIR"/bob_backup_*.zip | sort -r)
declare -A KEEP=() WEEKS=()
for i in "${!ALL[@]}"; do
  f="${ALL[$i]}"
  if (( i < 7 )); then KEEP["$f"]=1; continue; fi
  d=$(basename "$f" | sed -E 's/bob_backup_([0-9-]{10})_.*/\1/')
  wk=$(date -d "$d" +%G-%V)
  if [[ -z "${WEEKS[$wk]:-}" && ${#WEEKS[@]} -lt 4 ]]; then
    WEEKS["$wk"]=1; KEEP["$f"]=1
  fi
done
for f in "${ALL[@]}"; do
  [[ -n "${KEEP[$f]:-}" ]] || { echo "Pruned: $(basename "$f")"; rm -f "$f"; }
done
# staging dirs orphaned by killed runs (never the live one)
find "$BACKUP_DIR" -maxdepth 1 -name '.staging.*' -mmin +1440 ! -path "$STAGE" \
  -exec chmod -R u+w {} + -exec rm -rf {} + 2>/dev/null || true
