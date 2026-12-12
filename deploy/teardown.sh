#!/usr/bin/env bash
# Remove everything the deploy created. The sync bucket is not part of the stack and is left alone.
set -euo pipefail
REGION=${REGION:-us-west-1}; STACK=${STACK:-taskwarrior-mcp}; export AWS_PAGER=""
aws cloudformation delete-stack --region "$REGION" --stack-name "$STACK"
aws cloudformation delete-stack --region us-east-1 --stack-name "$STACK-billing" 2>/dev/null || true
echo "waiting for $STACK to delete..."; aws cloudformation wait stack-delete-complete --region "$REGION" --stack-name "$STACK"
aws cloudformation wait stack-delete-complete --region us-east-1 --stack-name "$STACK-billing" 2>/dev/null || true
echo "done"
