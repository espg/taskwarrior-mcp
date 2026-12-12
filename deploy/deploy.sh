#!/usr/bin/env bash
# Deploy with CloudFormation in three passes of one stack:
#   1. repository only          2. everything, with the image digest
#   3. same, plus the Function URL as MCP_PUBLIC_URL (needed by OAuth; CloudFormation
#      cannot feed a resource's URL back into that resource's own environment)
# Plus a separate billing-alarm stack in us-east-1 when ALARM_EMAIL is set.
# Tear down with deploy/teardown.sh.
#
# Required env:  MCP_LOGIN_PASSWORD_HASH, TW_SYNC_ENCRYPTION_SECRET
# Optional env:  ALARM_EMAIL, ALARM_USD (2), REGION (us-west-1), STACK (taskwarrior-mcp), BUCKET (rock-task-lus)
set -euo pipefail
REGION=${REGION:-us-west-1}; STACK=${STACK:-taskwarrior-mcp}; BUCKET=${BUCKET:-rock-task-lus}; ALARM_USD=${ALARM_USD:-2}
export AWS_PAGER=""
: "${MCP_LOGIN_PASSWORD_HASH:?set MCP_LOGIN_PASSWORD_HASH}"
: "${TW_SYNC_ENCRYPTION_SECRET:?set TW_SYNC_ENCRYPTION_SECRET}"
cd "$(dirname "$0")/.."

deploy_stack() {  # extra parameter overrides as KEY=VALUE args
  aws cloudformation deploy --region "$REGION" --stack-name "$STACK" --template-file deploy/stack.yaml \
    --capabilities CAPABILITY_NAMED_IAM --no-fail-on-empty-changeset \
    --parameter-overrides SyncBucket="$BUCKET" EncryptionSecret="$TW_SYNC_ENCRYPTION_SECRET" \
      LoginPasswordHash="$MCP_LOGIN_PASSWORD_HASH" "$@" >/dev/null
}
output() { aws cloudformation describe-stacks --region "$REGION" --stack-name "$STACK" --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text; }
current_param() { aws cloudformation describe-stacks --region "$REGION" --stack-name "$STACK" --query "Stacks[0].Parameters[?ParameterKey=='$1'].ParameterValue" --output text 2>/dev/null || true; }

echo "==> pass 1: repository"
deploy_stack ImageDigest="$(current_param ImageDigest)" PublicUrl="$(current_param PublicUrl)"
REPO=$(output RepositoryUri)

echo "==> image"
podman build --platform linux/arm64 -t "$STACK:latest" .
aws ecr get-login-password --region "$REGION" | podman login --username AWS --password-stdin "${REPO%%/*}" >/dev/null
podman tag "$STACK:latest" "$REPO:latest"
podman push "$REPO:latest" >/dev/null
DIGEST=$(aws ecr describe-images --region "$REGION" --repository-name "$STACK" --image-ids imageTag=latest --query 'imageDetails[0].imageDigest' --output text)

echo "==> pass 2: function"
deploy_stack ImageDigest="$DIGEST" PublicUrl="$(current_param PublicUrl)"
URL=$(output FunctionUrl); URL=${URL%/}

if [ "$(current_param PublicUrl)" != "$URL" ]; then
  echo "==> pass 3: public url into the function's environment"
  deploy_stack ImageDigest="$DIGEST" PublicUrl="$URL"
fi

if [ -n "${ALARM_EMAIL:-}" ]; then
  echo "==> billing alarm stack (us-east-1)"
  aws cloudformation deploy --region us-east-1 --stack-name "$STACK-billing" --template-file deploy/billing-alarm.yaml \
    --no-fail-on-empty-changeset --parameter-overrides Email="$ALARM_EMAIL" ThresholdUsd="$ALARM_USD" >/dev/null
  echo "    confirm the SNS subscription email once; billing alerts must be enabled in Billing preferences"
fi

echo; echo "MCP endpoint for the connector:  $URL/mcp"; echo "Health:                          $URL/health"
