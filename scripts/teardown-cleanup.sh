#!/bin/bash
# Cleanup of what the stacks RETAIN, run by .github/workflows/teardown.yml with the teardown role of one side.
# Usage: teardown-cleanup.sh keys   <source|dest>   before `cdk destroy`: records the KMS key ids of the stack
#        teardown-cleanup.sh clean  <source|dest>   after `cdk destroy`: empties and deletes the unlocked buckets, deletes the log
#                                                    groups and the job images, then prints what is left and when it can go.
# Needs AWS_REGION and the credentials of the role in the environment. Always exits 0 for a resource it is not allowed to remove:
# Object Lock and the key policies are the design, so they are reported, not bypassed. Object keys are never printed.
set -euo pipefail

MODE=${1:?mode: keys or clean}
SIDE=${2:?side: source or dest}
REGION=${AWS_REGION:?set AWS_REGION}
STATE=${RUNNER_TEMP:-/tmp}/teardown-$SIDE
case "$SIDE" in
  source) STACK=EscBackupSource; PREFIXES=(esc-backup-src- escbackupsource-) ;;
  dest) STACK=EscBackupDest; PREFIXES=(esc-backup-dst- escbackupdest-) ;;
  *) echo "side must be source or dest" >&2; exit 2 ;;
esac
LEFT=()

note_left() { LEFT+=("$1"); }

# Buckets of this side (stack buckets and early-deploy orphans) by name prefix.
list_buckets() {
  local p
  for p in "${PREFIXES[@]}"; do
    aws s3api list-buckets --query "Buckets[?starts_with(Name, '$p')].Name" --output text | tr '\t' '\n'
  done | sed '/^$/d;/^None$/d'
}

# Deletes every version and delete marker S3 lets us delete. Prints the number it could not delete (locked versions).
# shortcut: one delete call per page of 500, fine up to a few million objects; use S3 lifecycle expiry beyond that.
empty_bucket() {
  local b=$1 token="" page n res errs=0 req
  req=$(mktemp)
  while :; do
    if [ -n "$token" ]; then
      page=$(aws s3api list-object-versions --bucket "$b" --max-items 500 --starting-token "$token" --output json)
    else
      page=$(aws s3api list-object-versions --bucket "$b" --max-items 500 --output json)
    fi
    jq -c '{Quiet: true, Objects: [(.Versions // [])[], (.DeleteMarkers // [])[]] | map({Key, VersionId})}' <<<"$page" >"$req"
    n=$(jq '.Objects | length' "$req")
    if [ "$n" -gt 0 ]; then
      res=$(aws s3api delete-objects --bucket "$b" --delete "file://$req" --output json)
      res=${res:-'{}'} # Quiet: true prints nothing when every delete worked
      errs=$((errs + $(jq '(.Errors // []) | length' <<<"$res")))
    fi
    token=$(jq -r '.NextToken // empty' <<<"$page")
    [ -n "$token" ] || break
  done
  rm -f "$req"
  echo "$errs"
}

# Newest object of a locked bucket: prints the date the lock on it ends (the latest end of all objects).
lock_end() {
  local b=$1 pick key vid until
  pick=$(aws s3api list-object-versions --bucket "$b" --output json |
    jq -c '[(.Versions // [])[]] | max_by(.LastModified) // empty | {k: .Key, v: .VersionId}')
  [ -n "$pick" ] || return 0
  key=$(jq -r .k <<<"$pick"); vid=$(jq -r .v <<<"$pick")
  until=$(aws s3api get-object-retention --bucket "$b" --key "$key" --version-id "$vid" --query Retention.RetainUntilDate --output text 2>/dev/null || true)
  echo "${until:-unknown}"
}

clean_buckets() {
  local b left backup_gone=1 deferred=()
  while read -r b; do
    [ -n "$b" ] || continue
    case "$b" in *accesslogs*) deferred+=("$b"); continue ;; esac
    echo "Bucket $b: emptying"
    left=$(empty_bucket "$b")
    if [ "$left" -eq 0 ]; then
      aws s3api delete-bucket --bucket "$b" && echo "Bucket $b: deleted"
    else
      backup_gone=0
      note_left "bucket $b: $left object versions are under Object Lock, newest lock ends $(lock_end "$b"). Run this workflow again after that date."
    fi
  done < <(list_buckets)
  # The access logs are the audit trail of the retained bucket: they go only after it is gone.
  for b in "${deferred[@]}"; do
    if [ "$backup_gone" -eq 0 ] && [ "$SIDE" = dest ]; then
      note_left "bucket $b: kept on purpose, it logs the locked backup bucket. It goes with the next run after the lock ends."
      continue
    fi
    echo "Bucket $b: emptying"
    left=$(empty_bucket "$b")
    if [ "$left" -eq 0 ]; then
      aws s3api delete-bucket --bucket "$b" && echo "Bucket $b: deleted"
    else
      note_left "bucket $b: $left versions could not be deleted"
    fi
  done
}

clean_log_groups() {
  local p g
  [ "$SIDE" = dest ] || return 0
  for p in EscBackupDest- /aws/vpc/esc-backup- /aws/lambda/esc-backup- /aws/lambda/EscBackupDest-; do
    for g in $(aws logs describe-log-groups --log-group-name-prefix "$p" --query 'logGroups[].logGroupName' --output text); do
      aws logs delete-log-group --log-group-name "$g" && echo "Log group $g: deleted"
    done
  done
}

# The bootstrap repository stays (the owner removes it last, see README); its images go.
clean_images() {
  local repo ids
  repo="cdk-escbkp-container-assets-$(aws sts get-caller-identity --query Account --output text)-$REGION"
  ids=$(aws ecr list-images --repository-name "$repo" --query 'imageIds' --output json 2>/dev/null || echo '[]')
  if [ "$(jq length <<<"$ids")" -gt 0 ]; then
    aws ecr batch-delete-image --repository-name "$repo" --image-ids "$ids" --query 'failures' --output json
    echo "Images of the bootstrap repository: deleted"
  fi
}

report_keys() {
  local id state when
  [ -s "$STATE.keys" ] || { note_left "KMS keys: no key list was recorded (stack already gone). Find them with the Project=esc-s3-backup tag, see README."; return 0; }
  while read -r id; do
    state=$(aws kms describe-key --key-id "$id" --query 'KeyMetadata.KeyState' --output text 2>/dev/null || echo unknown)
    when=$(aws kms describe-key --key-id "$id" --query 'KeyMetadata.DeletionDate' --output text 2>/dev/null || echo None)
    case "$state" in
      PendingDeletion) echo "Key $id: already scheduled for deletion ($when)" ;;
      *) note_left "KMS key $id ($state): its key policy lets only the break-glass role schedule deletion: aws kms schedule-key-deletion --key-id $id --pending-window-in-days 7" ;;
    esac
  done <"$STATE.keys"
}

case "$MODE" in
  keys)
    aws cloudformation describe-stack-resources --stack-name "$STACK" \
      --query "StackResources[?ResourceType=='AWS::KMS::Key'].PhysicalResourceId" --output text 2>/dev/null |
      tr '\t' '\n' | sed '/^$/d' >"$STATE.keys" || true
    echo "Recorded $(wc -l <"$STATE.keys") KMS keys of $STACK"
    ;;
  clean)
    clean_buckets
    clean_log_groups
    clean_images
    report_keys
    echo
    echo "=== $SIDE side: what is left ==="
    if [ "${#LEFT[@]}" -eq 0 ]; then echo "nothing left in the stack's scope"; fi
    for l in "${LEFT[@]}"; do echo "- $l"; done
    echo "- Not removed by this workflow (README, Cleanup, last step): OIDC provider, deploy and teardown roles, policies, CDKToolkit-escbkp, bootstrap bucket and repository."
    ;;
  *) echo "mode must be keys or clean" >&2; exit 2 ;;
esac
