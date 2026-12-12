#!/bin/sh
# Mirror ~/.timewarrior/data/*.data to the timewarrior/ prefix of the Taskwarrior
# sync bucket, so the MCP server can run read-only Timewarrior reports.
# Credentials and bucket come from ~/.config/task/sync.rc (the taskwarrior-sync
# IAM user, bucket-only) and are passed to the aws CLI through the environment.
# undo.data is skipped: it is Timewarrior's local undo log, not report data.
#
# Called in the background by ~/.task/hooks/on-exit.sync-background after a
# write, and usable by hand:  deploy/mac/timew-s3-sync.sh
set -eu
RC=${TW_SYNC_RC:-$HOME/.config/task/sync.rc}
DATA=${TIMEWARRIORDB:-$HOME/.timewarrior}/data
PREFIX=${TW_TIME_PREFIX:-timewarrior/}
val() { sed -n "s/^$1=//p" "$RC" | tail -1; }
BUCKET=$(val sync.aws.bucket); REGION=$(val sync.aws.region)
AWS_ACCESS_KEY_ID=$(val sync.aws.access_key_id); AWS_SECRET_ACCESS_KEY=$(val sync.aws.secret_access_key)
export AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_PAGER=""
unset AWS_PROFILE AWS_SESSION_TOKEN
exec /opt/homebrew/bin/aws s3 sync "$DATA" "s3://$BUCKET/$PREFIX" --region "$REGION" --delete \
  --exclude '*' --include '*.data' --exclude 'undo.data' --only-show-errors "$@"
