#!/usr/bin/env bash
# Build the image with podman, push it to ECR and create or update the Lambda
# function, its role, the DynamoDB token table, the Function URL, a concurrency
# cap and a billing alarm. Idempotent: rerun after code changes.
#
# Required env:  MCP_LOGIN_PASSWORD_HASH   from `taskwarrior-mcp hash-password`
#                TW_SYNC_ENCRYPTION_SECRET the Taskwarrior passphrase
# Optional env:  ALARM_EMAIL (billing alarm recipient), AWS_PROFILE, REGION, NAME,
#                BUCKET, ALARM_USD (default 2), MEMORY_MB (512), CONCURRENCY (2)
set -euo pipefail

REGION=${REGION:-us-west-1}
NAME=${NAME:-taskwarrior-mcp}
BUCKET=${BUCKET:-rock-task-lus}
ALARM_USD=${ALARM_USD:-2}
MEMORY_MB=${MEMORY_MB:-512}
CONCURRENCY=${CONCURRENCY:-2}
export AWS_PAGER=""

: "${MCP_LOGIN_PASSWORD_HASH:?set MCP_LOGIN_PASSWORD_HASH}"
: "${TW_SYNC_ENCRYPTION_SECRET:?set TW_SYNC_ENCRYPTION_SECRET}"

ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
ECR="$ACCOUNT.dkr.ecr.$REGION.amazonaws.com"
IMAGE="$ECR/$NAME:latest"
ROLE="$NAME-role"
TABLE="$NAME-tokens"
cd "$(dirname "$0")/.."

echo "==> image"
podman build --platform linux/arm64 -t "$NAME:latest" .
aws ecr describe-repositories --repository-names "$NAME" --region "$REGION" >/dev/null 2>&1 \
  || aws ecr create-repository --repository-name "$NAME" --region "$REGION" --image-scanning-configuration scanOnPush=true >/dev/null
aws ecr get-login-password --region "$REGION" | podman login --username AWS --password-stdin "$ECR" >/dev/null
podman tag "$NAME:latest" "$IMAGE"
podman push "$IMAGE" >/dev/null
DIGEST=$(aws ecr describe-images --repository-name "$NAME" --image-ids imageTag=latest --region "$REGION" --query 'imageDetails[0].imageDigest' --output text)

echo "==> dynamodb table $TABLE"
if ! aws dynamodb describe-table --table-name "$TABLE" --region "$REGION" >/dev/null 2>&1; then
  aws dynamodb create-table --table-name "$TABLE" --region "$REGION" --billing-mode PAY_PER_REQUEST \
    --attribute-definitions AttributeName=pk,AttributeType=S --key-schema AttributeName=pk,KeyType=HASH >/dev/null
  aws dynamodb wait table-exists --table-name "$TABLE" --region "$REGION"
  aws dynamodb update-time-to-live --table-name "$TABLE" --region "$REGION" \
    --time-to-live-specification Enabled=true,AttributeName=ttl >/dev/null
fi

echo "==> iam role $ROLE"
TRUST='{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"lambda.amazonaws.com"},"Action":"sts:AssumeRole"}]}'
aws iam get-role --role-name "$ROLE" >/dev/null 2>&1 \
  || { aws iam create-role --role-name "$ROLE" --assume-role-policy-document "$TRUST" >/dev/null; sleep 10; }
cat > /tmp/$NAME-policy.json <<JSON
{"Version":"2012-10-17","Statement":[
 {"Effect":"Allow","Action":["logs:CreateLogGroup","logs:CreateLogStream","logs:PutLogEvents"],"Resource":"arn:aws:logs:$REGION:$ACCOUNT:*"},
 {"Effect":"Allow","Action":["s3:ListBucket","s3:GetBucketLocation"],"Resource":"arn:aws:s3:::$BUCKET"},
 {"Effect":"Allow","Action":["s3:GetObject","s3:PutObject","s3:DeleteObject"],"Resource":"arn:aws:s3:::$BUCKET/*"},
 {"Effect":"Allow","Action":["dynamodb:GetItem","dynamodb:PutItem","dynamodb:DeleteItem"],"Resource":"arn:aws:dynamodb:$REGION:$ACCOUNT:table/$TABLE"}
]}
JSON
aws iam put-role-policy --role-name "$ROLE" --policy-name "$NAME-access" --policy-document file:///tmp/$NAME-policy.json
rm -f /tmp/$NAME-policy.json

echo "==> lambda $NAME"
ROLE_ARN="arn:aws:iam::$ACCOUNT:role/$ROLE"
if aws lambda get-function --function-name "$NAME" --region "$REGION" >/dev/null 2>&1; then
  aws lambda update-function-code --function-name "$NAME" --region "$REGION" --image-uri "$ECR/$NAME@$DIGEST" >/dev/null
  aws lambda wait function-updated --function-name "$NAME" --region "$REGION"
else
  aws lambda create-function --function-name "$NAME" --region "$REGION" --package-type Image \
    --code ImageUri="$ECR/$NAME@$DIGEST" --role "$ROLE_ARN" --architectures arm64 \
    --memory-size "$MEMORY_MB" --timeout 60 --ephemeral-storage Size=512 >/dev/null
  aws lambda wait function-active --function-name "$NAME" --region "$REGION"
fi

echo "==> function url"
URL=$(aws lambda get-function-url-config --function-name "$NAME" --region "$REGION" --query FunctionUrl --output text 2>/dev/null \
  || aws lambda create-function-url-config --function-name "$NAME" --region "$REGION" --auth-type NONE --query FunctionUrl --output text)
aws lambda add-permission --function-name "$NAME" --region "$REGION" --statement-id public-url \
  --action lambda:InvokeFunctionUrl --principal '*' --function-url-auth-type NONE >/dev/null 2>&1 || true
URL=${URL%/}

echo "==> configuration"
ENVVARS="TW_SYNC_BUCKET=$BUCKET,TW_SYNC_REGION=$REGION,TW_SYNC_ENCRYPTION_SECRET=$TW_SYNC_ENCRYPTION_SECRET"
ENVVARS="$ENVVARS,MCP_PUBLIC_URL=$URL,MCP_LOGIN_PASSWORD_HASH=$MCP_LOGIN_PASSWORD_HASH,MCP_TOKEN_TABLE=$TABLE"
ENVVARS="$ENVVARS,AWS_LWA_READINESS_CHECK_PATH=/health,TW_DATA_DIR=/tmp/taskwarrior-mcp"
aws lambda update-function-configuration --function-name "$NAME" --region "$REGION" \
  --environment "Variables={$ENVVARS}" >/dev/null
aws lambda wait function-updated --function-name "$NAME" --region "$REGION"
aws lambda put-function-concurrency --function-name "$NAME" --region "$REGION" --reserved-concurrent-executions "$CONCURRENCY" >/dev/null

if [ -n "${ALARM_EMAIL:-}" ]; then
  echo "==> billing alarm at \$$ALARM_USD (us-east-1)"
  TOPIC=$(aws sns create-topic --name "$NAME-billing" --region us-east-1 --query TopicArn --output text)
  aws sns subscribe --topic-arn "$TOPIC" --protocol email --notification-endpoint "$ALARM_EMAIL" --region us-east-1 >/dev/null
  aws cloudwatch put-metric-alarm --region us-east-1 --alarm-name "$NAME-billing-$ALARM_USD-usd" \
    --namespace AWS/Billing --metric-name EstimatedCharges --dimensions Name=Currency,Value=USD \
    --statistic Maximum --period 21600 --evaluation-periods 1 --threshold "$ALARM_USD" \
    --comparison-operator GreaterThanThreshold --alarm-actions "$TOPIC" --treat-missing-data notBreaching
  echo "    confirm the SNS subscription email; billing alerts must be enabled once in Billing preferences"
fi

echo
echo "MCP endpoint for the connector:  $URL/mcp"
echo "Health:                          $URL/health"
