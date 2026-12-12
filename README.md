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

Recurrence is disabled on the replica so only the Mac spawns recurring
instances. Hooks are disabled; Timewarrior tracking stays on the Mac.

## Configuration (environment)

| variable | meaning |
|---|---|
| `TW_SYNC_BUCKET`, `TW_SYNC_REGION` | S3 sync target. Credentials come from the ambient AWS identity unless `TW_SYNC_AWS_ACCESS_KEY_ID` / `TW_SYNC_AWS_SECRET_ACCESS_KEY` are set |
| `TW_SYNC_LOCAL_DIR` | instead of a bucket: a local sync directory (tests, offline) |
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
binary on PATH: `uv run pytest`.

## Deploy to Lambda

```bash
export MCP_LOGIN_PASSWORD_HASH="$(uv run taskwarrior-mcp hash-password)"
export TW_SYNC_ENCRYPTION_SECRET="$(grep '^sync.encryption_secret=' ~/.config/task/sync.rc | cut -d= -f2-)"
ALARM_EMAIL=you@example.com deploy/deploy.sh
```

The script builds the image with podman (Taskwarrior 3.6 is compiled from
source, since no Linux binaries are published), pushes it to ECR, and creates
or updates: a DynamoDB table with TTL, an IAM role limited to the bucket, the
table and CloudWatch logs, the Lambda function (arm64, 512 MB), a public
Function URL, a reserved concurrency of 2 so a flood can't scale the bill, and
a $2 billing alarm. It prints the connector URL at the end.

Rerun it after code changes; only the image and configuration are updated.

## Connecting Claude

Add a custom connector with the printed `.../mcp` URL. Claude discovers the
OAuth metadata, registers itself, and opens the sign-in page; enter the
password once. Tokens last an hour and refresh for 90 days.

## Security notes

- Everything under `/mcp` requires a bearer token. Only `/health`, the OAuth
  endpoints and `/login` are public.
- Eight wrong passwords from one address lock sign-in for 15 minutes.
- Authorization codes are single use and bound to the client with PKCE;
  refresh tokens rotate on use.
- The passphrase and password hash live in the Lambda configuration, readable
  by anyone with Lambda read access in the AWS account. Rotate the passphrase
  by changing it on the Mac, emptying the bucket, re-syncing, and redeploying.
