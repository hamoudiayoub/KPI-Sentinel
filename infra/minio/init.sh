#!/bin/sh
# Creates the lakehouse buckets and the service account of Spark and Trino, whose policy
# only reaches those buckets. Runs at every start of the lake profile: each step is
# idempotent. The image has no grep, hence the `case` on the command output.
set -eu

policy=lakehouse-readwrite

mc alias set local http://minio:9000 "$MINIO_ROOT_USER" "$MINIO_ROOT_PASSWORD" >/dev/null
mc mb --ignore-existing local/lakehouse local/checkpoints
mc admin policy create local "$policy" /init/lakehouse-policy.json
# On an existing user, `user add` only sets the secret again, to the value of .env.
mc admin user add local "$LAKEHOUSE_S3_ACCESS_KEY" "$LAKEHOUSE_S3_SECRET_KEY"

attached=$(mc admin policy entities local --user "$LAKEHOUSE_S3_ACCESS_KEY")
case "$attached" in
  *"$policy"*) echo "Policy $policy already attached to $LAKEHOUSE_S3_ACCESS_KEY" ;;
  *) mc admin policy attach local "$policy" --user "$LAKEHOUSE_S3_ACCESS_KEY" ;;
esac
