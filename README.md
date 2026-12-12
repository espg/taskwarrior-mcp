# taskwarrior-mcp

An MCP server that exposes one person's Taskwarrior list to Claude (or any MCP
client) over HTTPS, behind a single-user OAuth login. The server keeps its own
Taskwarrior replica and syncs it with the same S3 bucket the owner's Mac syncs
to, so the Mac, its Timewarrior hooks and this server all see one list.

Designed to run on AWS Lambda behind a Function URL at effectively zero cost,
with the function's IAM role reaching the bucket, so no S3 key is stored
anywhere. The same container runs locally with `podman run`.

## Tools

| tool | purpose |
|---|---|
| `tw_list` | tasks as JSON for a Taskwarrior filter, most urgent first |
| `tw_report` | text reports: `next`, `burndown.weekly`, `summary`, `projects`, `tags`, ... |
| `tw_add` | add a task with project, tags, due, scheduled, wait, priority, brainpower, estimate, depends |
| `tw_modify` | apply Taskwarrior modification words to tasks |
| `tw_done`, `tw_delete`, `tw_annotate`, `tw_start`, `tw_stop` | the usual |
| `tw_sync` | force a sync (reads and writes already sync) |
| `tw_time_summary` | Timewarrior `summary :ids` for a range (`:week`, `:month`, `2026-07-01 - 2026-08-01`) and optional tags, read-only |
| `tw_time_tags` | tags used in tracked time, optionally within a range |

Recurrence is disabled on the replica so only the Mac spawns recurring
instances. Hooks are disabled; Timewarrior tracking stays on the Mac.

## Timewarrior

The Mac tracks time with Timewarrior through Taskwarrior's stock
`on-modify.timewarrior` hook. Timewarrior has no sync of its own, so the Mac
mirrors `~/.timewarrior/data/*.data` (minus `undo.data`) through the
`timewarrior/` prefix of the same bucket with `deploy/mac/timew-s3-sync.sh`:
the `on-modify.timew-pull` hook pulls when a task is started or stopped (it
sorts just before the stock `on-modify.timewarrior` hook, so the pull lands
first) and the `on-exit.sync-background` hook pushes after writes (copies of
the hooks are in `deploy/mac/`). Plain `task` commands pay nothing for the
mirror. Every machine does the same, so `task start` on one laptop and
`task stop` on another close the same interval; the only rule is not to track
on two machines at the same moment, since Timewarrior cannot merge overlapping
edits and the last push wins. `deploy/linux/` holds the Linux equivalents and
setup steps. TaskChampion only ever lists the `v-` and `s-` prefixes and
reads `latest` and `salt`, so a foreign prefix in the bucket is ignored by
`task sync`; this was checked against the 3.2 source and against the live bucket.

The server pulls that prefix into `TW_DATA_DIR/timewarrior/data` with boto3
before each report (throttled by `TW_SYNC_MIN_INTERVAL`, files compared by
ETag) and runs `timew` with `TIMEWARRIORDB` pointed there. Only `summary` and
`tags` are exposed; nothing starts, stops or edits intervals. `timew` comes
from the Debian package (1.4.3 in bookworm, the Mac's version). `TZ` in the
image sets day and week boundaries; keep it equal to the Mac's zone
(`TimeZone` stack parameter).

Changes made with `timew` directly on the Mac (not via `task start`/`stop`)
are caught by a launchd agent, `deploy/mac/com.rocktalus.timew-s3-sync.plist`,
whose `WatchPaths` entry on `~/.timewarrior/data` runs the same mirror script
(throttled to once per 10 s). Install it with:

```bash
cp deploy/mac/com.rocktalus.timew-s3-sync.plist ~/Library/LaunchAgents/
```

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.rocktalus.timew-s3-sync.plist
```

## Configuration (environment)

| variable | meaning |
|---|---|
| `TW_SYNC_BUCKET`, `TW_SYNC_REGION` | S3 sync target. Credentials come from the ambient AWS identity unless `TW_SYNC_AWS_ACCESS_KEY_ID` / `TW_SYNC_AWS_SECRET_ACCESS_KEY` are set |
| `TW_SYNC_LOCAL_DIR` | instead of a bucket: a local sync directory (tests, offline) |
| `TW_TIME_BUCKET`, `TW_TIME_PREFIX` | where the Timewarrior mirror lives (default: the sync bucket, `timewarrior/`) |
| `TW_TIME_LOCAL_DIR` | instead of the mirror: a local directory of `*.data` files (tests, offline) |
| `TZ` | time zone for Timewarrior day/week boundaries |
| `TW_SYNC_ENCRYPTION_SECRET` | the Taskwarrior sync passphrase, same as the Mac's |
| `TW_DATA_DIR` | where the replica lives (`/tmp/taskwarrior-mcp` in Lambda) |
| `MCP_PUBLIC_URL` | public base URL; turns OAuth on. Without it the server is unauthenticated and binds for local use only |
| `MCP_LOGIN_PASSWORD_HASH` | from `taskwarrior-mcp hash-password` |
| `MCP_TOKEN_TABLE` | DynamoDB table for OAuth state; unset means in-memory (local only) |
| `MCP_ALLOWED_HOSTS` | extra Host header values to accept, comma separated |

`taskwarrior_mcp/shared.taskrc` carries the UDAs, reports and contexts the
replica shares with the Mac. Regenerate it from the Mac's `~/.taskrc` when
those change (drop colors, theme includes, sync and news lines).

## Local run

```bash
uv sync
TW_SYNC_LOCAL_DIR=/tmp/twsync TW_SYNC_ENCRYPTION_SECRET=dev uv run taskwarrior-mcp serve
```

Then point an MCP client at `http://127.0.0.1:8080/mcp`. Tests need the `task`
and `timew` binaries on PATH: `uv run pytest`.

## Deploy to Lambda

```bash
export MCP_LOGIN_PASSWORD_HASH="$(uv run taskwarrior-mcp hash-password)"
export TW_SYNC_ENCRYPTION_SECRET="$(grep '^sync.encryption_secret=' ~/.config/task/sync.rc | cut -d= -f2-)"
ALARM_EMAIL=you@example.com deploy/deploy.sh
```

Everything is a CloudFormation stack (`deploy/stack.yaml`), so teardown is
`deploy/teardown.sh`. The script runs the stack in three passes: the ECR
repository alone, then the function once the image is pushed, then once more
to put the Function URL into the function's own environment (OAuth needs its
public URL, and CloudFormation cannot reference a resource from inside itself).
The image is built with podman; Taskwarrior 3.6 is compiled from source since
no Linux binaries are published, and Timewarrior comes from the Debian package.

The stack holds: ECR repository, DynamoDB token table with TTL, log group with
14-day retention, an IAM role limited to the sync bucket, the table and that log
group, the Lambda function (arm64, 512 MB, reserved concurrency 2 so a flood
cannot scale the bill), a public Function URL and its two invoke permissions.
With `ALARM_EMAIL` set, a second stack in us-east-1 adds a $2 estimated-charges
alarm. Billing metrics only exist in that region.

The sync bucket is deliberately outside the stack: it holds the data.

Rerun `deploy/deploy.sh` after code changes.

## Connecting Claude

Add a custom connector with the printed `.../mcp` URL. Claude discovers the
OAuth metadata, registers itself, and opens the sign-in page; enter the
password once. Tokens last an hour and refresh for 90 days.

## Adding another machine

1. Install Taskwarrior 3.6 or newer.
2. Copy `~/.taskrc` (no secrets in it) and create `~/.config/task/sync.rc`
   (mode 600) with `sync.aws.bucket`, `sync.aws.region`,
   `sync.aws.access_key_id`, `sync.aws.secret_access_key` and
   `sync.encryption_secret`. Mint a separate bucket-only IAM key per machine.
3. Run `task sync` once: the whole list comes down from the bucket.
4. Optionally copy the `on-launch.sync` and `on-exit.sync-background` hooks.
   Set `recurrence=0` on all but one machine, or recurring tasks duplicate.

## Security notes

- Everything under `/mcp` requires a bearer token. Only `/health`, the OAuth
  endpoints and `/login` are public.
- Eight wrong passwords from one address lock sign-in for 15 minutes.
- Authorization codes are single use and bound to the client with PKCE;
  refresh tokens rotate on use.
- Timewarrior data in the bucket is plain text (Timewarrior has no encryption);
  the bucket is private and the same IAM identities already read the task data.
- The passphrase and password hash live in the Lambda configuration, readable
  by anyone with Lambda read access in the AWS account. Rotate the passphrase
  by changing it on the Mac, emptying the bucket, re-syncing, and redeploying.
