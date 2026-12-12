#!/bin/sh
# Mirror ~/.timewarrior/data/*.data with the timewarrior/ prefix of the Taskwarrior
# sync bucket, so every machine and the MCP server see the same Timewarrior data.
#   timew-s3-sync.sh push   local -> bucket (after a write; the default)
#   timew-s3-sync.sh pull   bucket -> local (before a command)
# Pull before every write and push after, like task sync, and this is correct for any
# number of machines used one at a time. Timewarrior cannot merge concurrent tracking.
# Credentials and bucket come from ~/.config/task/sync.rc (the taskwarrior-sync IAM
# user, bucket-only) and are passed to the aws CLI through the environment.
# undo.data is skipped: it is Timewarrior's local undo log, not report data.
set -eu
AWS=${AWS_BIN:-/opt/homebrew/bin/aws}
RC=${TW_SYNC_RC:-$HOME/.config/task/sync.rc}
DATA=${TIMEWARRIORDB:-$HOME/.timewarrior}/data
PREFIX=${TW_TIME_PREFIX:-timewarrior/}
DIR=${1:-push}; [ $# -gt 0 ] && shift
val() { sed -n "s/^$1=//p" "$RC" | tail -1; }
BUCKET=$(val sync.aws.bucket); REGION=$(val sync.aws.region)
AWS_ACCESS_KEY_ID=$(val sync.aws.access_key_id); AWS_SECRET_ACCESS_KEY=$(val sync.aws.secret_access_key)
export AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_PAGER=""
unset AWS_PROFILE AWS_SESSION_TOKEN
case "$DIR" in
  push) SRC=$DATA; DST="s3://$BUCKET/$PREFIX" ;;
  pull) SRC="s3://$BUCKET/$PREFIX"; DST=$DATA; mkdir -p "$DATA"
        # An empty prefix (fresh bucket) must never --delete a machine's local data.
        N=$("$AWS" s3api list-objects-v2 --bucket "$BUCKET" --prefix "$PREFIX" --max-keys 1 --region "$REGION" --query KeyCount --output text)
        [ "$N" != "0" ] || exit 0 ;;
  *) echo "usage: $0 [push|pull] [aws s3 sync flags]" >&2; exit 2 ;;
esac
exec "$AWS" s3 sync "$SRC" "$DST" --region "$REGION" --delete \
  --exclude '*' --include '*.data' --exclude 'undo.data' --only-show-errors "$@"
