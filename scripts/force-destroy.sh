#!/bin/bash
# FORCE DESTROY of everything esc-s3-backup leaves behind, in both accounts. DATA LOSS: the backup is deleted for good.
# Run by the owner from a terminal, with an admin profile per side. The teardown workflow is the safe route; this is the last resort
# (README, "Force destroy"). Nothing here runs from GitHub Actions.
#
# Usage: force-destroy.sh --dst-profile <p> --dst-region <r> --src-profile <p> --src-region <r> [options]
#   dry run (default): lists what would be deleted and changes nothing.
#   --yes              act. Prints the plan, then asks you to type: force destroy esc-s3-backup
#   --side dest|source|both   which side (default both: ESC first, then commercial)
#   --remove-legal-holds      also switch off S3 legal holds so the locked versions can go (default: legal holds are left, and reported)
#   --kms-days N              KMS deletion window, 7 to 30 days (default 7)
# The profiles and regions can also come from SRC_PROFILE, SRC_REGION, DST_PROFILE, DST_REGION. There are no defaults.
#
# What it can and cannot do:
# - Object Lock GOVERNANCE versions are deleted with s3:BypassGovernanceRetention. The backup bucket policy and the key policies let
#   only the CloudFormation execution role and the break-glass role (README, "Break-glass") do that, so use a profile that is that
#   role on the ESC side. With any other profile the locked versions, the bucket and the KMS keys are reported as left.
# - It CANNOT bypass COMPLIANCE mode, and it does not touch legal holds unless you pass --remove-legal-holds.
# - It never deletes the break-glass role, and never deletes the role it is running as.
# Order per side: CloudFormation stack, buckets (backup data first, access logs last), log groups, ECR repositories, CDKToolkit-escbkp,
# IAM roles, IAM policies, OIDC providers, KMS keys (only when no data bucket is left). Idempotent. It goes on after an error and
# prints what is left. Exit code: 0 all gone (or dry run), 3 something is left, 1 or 2 bad confirmation or bad usage.
set -euo pipefail

CONFIRM_TEXT="force destroy esc-s3-backup"
PROJECT=esc-s3-backup
SIDE_SEL=both YES=0 LEGAL=0 WINDOW=7
SRC_PROFILE=${SRC_PROFILE:-} SRC_REGION=${SRC_REGION:-} DST_PROFILE=${DST_PROFILE:-} DST_REGION=${DST_REGION:-}

usage() { sed -n '2,/^set -euo/p' "$0" | sed '$d;s/^# \{0,1\}//' >&2; exit 2; }
while [ $# -gt 0 ]; do
  case "$1" in
    --src-profile) SRC_PROFILE=${2:?}; shift 2 ;;
    --src-region) SRC_REGION=${2:?}; shift 2 ;;
    --dst-profile) DST_PROFILE=${2:?}; shift 2 ;;
    --dst-region) DST_REGION=${2:?}; shift 2 ;;
    --side) SIDE_SEL=${2:?}; shift 2 ;;
    --kms-days) WINDOW=${2:?}; shift 2 ;;
    --yes) YES=1; shift ;;
    --remove-legal-holds) LEGAL=1; shift ;;
    -h|--help) usage ;;
    *) echo "unknown option: $1" >&2; usage ;;
  esac
done
case "$SIDE_SEL" in dest|source|both) ;; *) echo "--side must be dest, source or both" >&2; exit 2 ;; esac
case "$WINDOW" in ''|*[!0-9]*) echo "--kms-days must be a number from 7 to 30" >&2; exit 2 ;; esac
if [ "$WINDOW" -lt 7 ] || [ "$WINDOW" -gt 30 ]; then echo "--kms-days must be from 7 to 30" >&2; exit 2; fi
need() { # name value
  [ -n "$2" ] || { echo "missing $1 (flag or environment variable)" >&2; exit 2; }
}
if [ "$SIDE_SEL" != source ]; then need "--dst-profile" "$DST_PROFILE"; need "--dst-region" "$DST_REGION"; fi
if [ "$SIDE_SEL" != dest ]; then need "--src-profile" "$SRC_PROFILE"; need "--src-region" "$SRC_REGION"; fi

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
DRY=1 PLANNED=0 DONE=0
LEFT=()
PROFILE="" REGION="" SIDE="" ACCOUNT="" PARTITION="" CALLER_ROLE=""

A() { aws --profile "$PROFILE" --region "$REGION" "$@"; }
say() { echo "$*"; }
left() { LEFT+=("[$SIDE] $1"); }
plan() { echo "  would: $1"; PLANNED=$((PLANNED + 1)); }

# act <description> <aws args...>: runs the change, or only prints it in a dry run. Returns 1 when the call failed.
act() {
  local d=$1 out
  shift
  if [ "$DRY" = 1 ]; then plan "$d"; return 0; fi
  if out=$(A "$@" 2>&1); then
    echo "  done: $d"; DONE=$((DONE + 1)); return 0
  fi
  echo "  FAILED: $d" >&2
  head -n 3 <<<"$out" | sed 's/^/    /' >&2
  left "$d: failed"
  return 1
}

none() { sed '/^$/d;/^None$/d'; } # text output of an empty list is "None" or an empty line

delete_stack() { # name
  local st
  st=$(A cloudformation describe-stacks --stack-name "$1" --query 'Stacks[0].StackStatus' --output text 2>/dev/null || true)
  case "$st" in ""|None|DELETE_COMPLETE) return 0 ;; esac
  if act "delete CloudFormation stack $1 ($st)" cloudformation delete-stack --stack-name "$1" && [ "$DRY" = 0 ]; then
    A cloudformation wait stack-delete-complete --stack-name "$1" 2>/dev/null || left "stack $1: delete did not finish, read its events"
  fi
}

# ---------------------------------------------------------------- buckets
list_buckets() { # prefixes...
  local names p
  names=$(A s3api list-buckets --query 'Buckets[].Name' --output text 2>/dev/null | tr '\t' '\n' | none || true)
  for p in "$@"; do
    awk -v p="$p" 'index($0, p) == 1' <<<"$names"
  done
}

count_versions() { # dry run: object versions and delete markers of a bucket
  local b=$1 token="" page n total=0 args
  while :; do
    args=(--bucket "$b" --max-items 1000 --output json)
    [ -z "$token" ] || args+=(--starting-token "$token")
    page=$(A s3api list-object-versions "${args[@]}" 2>/dev/null) || { echo "unknown"; return 0; }
    page=${page:-'{}'}
    n=$(jq '((.Versions // []) | length) + ((.DeleteMarkers // []) | length)' <<<"$page")
    total=$((total + n))
    token=$(jq -r '.NextToken // empty' <<<"$page")
    [ -n "$token" ] || break
  done
  echo "$total"
}

abort_uploads() { # an unfinished multipart upload keeps a bucket from being deleted
  local b=$1 key uid
  while IFS=$'\t' read -r key uid; do
    [ -n "$uid" ] || continue
    A s3api abort-multipart-upload --bucket "$b" --key "$key" --upload-id "$uid" >/dev/null 2>&1 || true
  done < <(A s3api list-multipart-uploads --bucket "$b" --output json 2>/dev/null | jq -r '(.Uploads // [])[] | [.Key, .UploadId] | @tsv' || true)
}

# Switch off the legal hold of each version a bulk delete refused, then delete it again. Prints how many went.
# shortcut: keys with a tab or newline in them are not handled; delete markers carry no hold and are skipped.
fix_holds() { # bucket, delete-objects response
  local b=$1 res=$2 key vid ok=0
  while IFS=$'\t' read -r key vid; do
    [ -n "$vid" ] || continue
    if A s3api put-object-legal-hold --bucket "$b" --key "$key" --version-id "$vid" --legal-hold Status=OFF >/dev/null 2>&1 &&
      A s3api delete-object --bucket "$b" --key "$key" --version-id "$vid" --bypass-governance-retention >/dev/null 2>&1; then
      ok=$((ok + 1))
    fi
  done < <(jq -r '(.Errors // [])[] | [.Key, .VersionId // ""] | @tsv' <<<"$res")
  echo "$ok"
}

# Deletes every version and delete marker S3 lets this caller delete. Prints the number it could not (or "unknown").
# Object keys are never printed. shortcut: one delete call per page of 500, fine up to a few million objects.
empty_bucket() {
  local b=$1 token="" page n res errs=0 e req args
  req=$TMP/req.json
  while :; do
    args=(--bucket "$b" --max-items 500 --output json)
    [ -z "$token" ] || args+=(--starting-token "$token")
    page=$(A s3api list-object-versions "${args[@]}" 2>/dev/null) || { echo "unknown"; return 0; }
    page=${page:-'{}'}
    jq -c '{Quiet: true, Objects: ([(.Versions // [])[], (.DeleteMarkers // [])[]] | map({Key, VersionId}))}' <<<"$page" >"$req"
    n=$(jq '.Objects | length' "$req")
    if [ "$n" -gt 0 ]; then
      if res=$(A s3api delete-objects --bucket "$b" --delete "file://$req" --bypass-governance-retention --output json 2>/dev/null); then
        res=${res:-'{}'} # Quiet: true prints nothing when every delete worked
        e=$(jq '(.Errors // []) | length' <<<"$res")
        if [ "$e" -gt 0 ] && [ "$LEGAL" = 1 ]; then e=$((e - $(fix_holds "$b" "$res"))); fi
        errs=$((errs + e))
      else
        errs=$((errs + n))
      fi
    fi
    token=$(jq -r '.NextToken // empty' <<<"$page")
    [ -n "$token" ] || break
  done
  echo "$errs"
}

# Empties and deletes one bucket. Returns 1 when the bucket is still there.
purge_bucket() {
  local b=$1 remaining
  if [ "$DRY" = 1 ]; then
    plan "empty bucket $b ($(count_versions "$b") versions and delete markers, governance lock bypassed) and delete it"
    return 0
  fi
  echo "  bucket $b: emptying"
  abort_uploads "$b"
  remaining=$(empty_bucket "$b")
  if [ "$remaining" != 0 ]; then
    left "bucket $b: $remaining versions could not be deleted (COMPLIANCE lock, a legal hold, or no s3:BypassGovernanceRetention: use the break-glass role, see README)"
    return 1
  fi
  act "delete bucket $b" s3api delete-bucket --bucket "$b" || return 1
}

purge_buckets() {
  local b data_left=0 prefixes
  if [ "$SIDE" = dest ]; then prefixes=(esc-backup-dst- escbackupdest-); else prefixes=(esc-backup-src- escbackupsource-); fi
  # data buckets first, then the bootstrap assets bucket, the access logs last: they are the audit trail of the data buckets
  while read -r b; do
    [ -n "$b" ] || continue
    case "$b" in *accesslogs*) continue ;; esac
    purge_bucket "$b" || data_left=1
  done < <(list_buckets "${prefixes[@]}")
  DATA_LEFT=$data_left
  b=cdk-escbkp-assets-$ACCOUNT-$REGION
  if A s3api head-bucket --bucket "$b" >/dev/null 2>&1; then purge_bucket "$b" || true; fi
  while read -r b; do
    [ -n "$b" ] || continue
    case "$b" in *accesslogs*) ;; *) continue ;; esac
    if [ "$data_left" = 1 ]; then
      left "bucket $b: kept, it logs a data bucket that is still there"
    else
      purge_bucket "$b" || true
    fi
  done < <(list_buckets "${prefixes[@]}")
}

# ---------------------------------------------------------------- the rest
delete_log_groups() {
  local p g
  for p in EscBackupDest- EscBackupSource- /aws/vpc/esc-backup- /aws/lambda/esc-backup- /aws/lambda/EscBackup; do
    for g in $(A logs describe-log-groups --log-group-name-prefix "$p" --query 'logGroups[].logGroupName' --output text 2>/dev/null | none || true); do
      act "delete log group $g" logs delete-log-group --log-group-name "$g" || true
    done
  done
}

delete_ecr() {
  local r
  for r in $(A ecr describe-repositories --query 'repositories[].repositoryName' --output text 2>/dev/null | tr '\t' '\n' | grep '^cdk-escbkp-container-assets-' || true); do
    act "delete ECR repository $r with its images" ecr delete-repository --repository-name "$r" --force || true
  done
}

# shellcheck disable=SC2016  # a jq program: $side is a jq variable, not a shell one
# Role names of this project. The break-glass role is never one of them, and neither is the role this script runs as.
OURS='(.Path != "/break-glass/" and .RoleName != "esc-backup-break-glass" and (.RoleName | test("^(esc-s3-backup-" + $side + "-github-|esc-backup-|EscBackup|cdk-escbkp-)")))'

delete_roles() {
  local r x
  for r in $(A iam list-roles --output json | jq -r --arg side "$SIDE" ".Roles[] | select($OURS) | .RoleName"); do
    if [ "$r" = "$CALLER_ROLE" ]; then left "role $r: not deleted, this script runs as it"; continue; fi
    if [ "$DRY" = 1 ]; then plan "delete IAM role $r (policies detached first)"; continue; fi
    for x in $(A iam list-attached-role-policies --role-name "$r" --query 'AttachedPolicies[].PolicyArn' --output text 2>/dev/null | none || true); do
      act "detach $x from role $r" iam detach-role-policy --role-name "$r" --policy-arn "$x" || true
    done
    for x in $(A iam list-role-policies --role-name "$r" --query 'PolicyNames' --output text 2>/dev/null | none || true); do
      act "delete inline policy $x of role $r" iam delete-role-policy --role-name "$r" --policy-name "$x" || true
    done
    act "delete IAM role $r" iam delete-role --role-name "$r" || true
  done
}

delete_policies() {
  local arn v r
  for arn in $(A iam list-policies --scope Local --query "Policies[?starts_with(PolicyName,'esc-s3-backup-$SIDE-')].Arn" --output text 2>/dev/null | none || true); do
    if [ "$DRY" = 1 ]; then plan "delete IAM policy $arn (detached and old versions removed first)"; continue; fi
    for r in $(A iam list-entities-for-policy --policy-arn "$arn" --query 'PolicyRoles[].RoleName' --output text 2>/dev/null | none || true); do
      act "detach $arn from role $r" iam detach-role-policy --role-name "$r" --policy-arn "$arn" || true
    done
    for v in $(A iam list-policy-versions --policy-arn "$arn" --query 'Versions[?!IsDefaultVersion].VersionId' --output text 2>/dev/null | none || true); do
      act "delete version $v of $arn" iam delete-policy-version --policy-arn "$arn" --version-id "$v" || true
    done
    act "delete IAM policy $arn" iam delete-policy --policy-arn "$arn" || true
  done
}

delete_oidc() {
  local arn others clients
  for arn in $(A iam list-open-id-connect-providers --query 'OpenIDConnectProviderList[].Arn' --output text 2>/dev/null | tr '\t' '\n' | none || true); do
    case "$arn" in
      *oidc-provider/token.actions.githubusercontent.com)
        # shared by every GitHub repo of the account: keep it while another role still trusts it
        if ! others=$(A iam list-roles --output json | jq -r --arg side "$SIDE" \
          ".Roles[] | select($OURS | not) | select(.AssumeRolePolicyDocument | tostring | contains(\"oidc-provider/token.actions.githubusercontent.com\")) | .RoleName" | paste -sd, -); then
          left "GitHub OIDC provider: kept, the roles could not be listed"
        elif [ -n "$others" ]; then
          left "GitHub OIDC provider: kept, still trusted by other roles ($others)"
        else
          act "delete GitHub OIDC provider" iam delete-open-id-connect-provider --open-id-connect-provider-arn "$arn" || true
        fi
        ;;
      *tokens.sts.global.api.amazonwebservices.eu*)
        clients=$(A iam get-open-id-connect-provider --open-id-connect-provider-arn "$arn" --query 'ClientIDList' --output text 2>/dev/null || true)
        case " $clients " in *"$PROJECT"*) act "delete ESC issuer OIDC provider $arn" iam delete-open-id-connect-provider --open-id-connect-provider-arn "$arn" || true ;; esac
        ;;
    esac
  done
}

schedule_keys() {
  local id st n skipped=0 al
  if [ "$DATA_LEFT" = 1 ]; then
    left "KMS keys: kept, a data bucket is still there and needs its key. Run again when the bucket is gone."
    return 0
  fi
  for id in $(A kms list-keys --query 'Keys[].KeyId' --output text 2>/dev/null | tr '\t' '\n' | none || true); do
    if ! n=$(A kms list-resource-tags --key-id "$id" --query "Tags[?TagKey=='Project'&&TagValue=='$PROJECT'] | length(@)" --output text 2>/dev/null); then
      skipped=$((skipped + 1)); continue
    fi
    [ "$n" = 1 ] || continue
    st=$(A kms describe-key --key-id "$id" --query 'KeyMetadata.KeyState' --output text 2>/dev/null || echo unknown)
    case "$st" in PendingDeletion|PendingReplicaDeletion) echo "  key $id: already scheduled for deletion"; continue ;; esac
    for al in $(A kms list-aliases --key-id "$id" --query 'Aliases[].AliasName' --output text 2>/dev/null | none || true); do
      act "delete alias $al" kms delete-alias --alias-name "$al" || true
    done
    act "schedule KMS key $id for deletion in $WINDOW days (undo: kms cancel-key-deletion)" kms schedule-key-deletion --key-id "$id" --pending-window-in-days "$WINDOW" || true
  done
  if [ "$skipped" -gt 0 ]; then left "KMS: $skipped keys could not be read (tags), check them by hand"; fi
}

destroy_side() { # dest | source
  SIDE=$1
  if [ "$SIDE" = dest ]; then PROFILE=$DST_PROFILE REGION=$DST_REGION STACK=EscBackupDest; else PROFILE=$SRC_PROFILE REGION=$SRC_REGION STACK=EscBackupSource; fi
  local ident arn
  ident=$(A sts get-caller-identity --output json) || { echo "[$SIDE] cannot read the caller identity: sign in to the profile first" >&2; left "side not processed: no credentials"; return 0; }
  ACCOUNT=$(jq -r .Account <<<"$ident"); arn=$(jq -r .Arn <<<"$ident")
  PARTITION=$(cut -d: -f2 <<<"$arn")
  CALLER_ROLE=$(sed -n 's#^arn:[^:]*:sts::[0-9]*:assumed-role/\([^/]*\)/.*#\1#p' <<<"$arn")
  DATA_LEFT=0
  echo
  echo "=== $SIDE side: account $ACCOUNT, region $REGION, partition $PARTITION, caller $arn ==="
  delete_stack "$STACK"
  purge_buckets
  delete_log_groups
  delete_ecr
  delete_stack CDKToolkit-escbkp
  delete_roles
  delete_policies
  delete_oidc
  schedule_keys
}

run_all() {
  PLANNED=0 DONE=0 LEFT=()
  if [ "$SIDE_SEL" != source ]; then destroy_side dest; fi
  if [ "$SIDE_SEL" != dest ]; then destroy_side source; fi
  echo
  if [ "$DRY" = 1 ]; then echo "=== DRY RUN: $PLANNED changes planned, nothing was changed ==="; else echo "=== $DONE changes made ==="; fi
  if [ "${#LEFT[@]}" -gt 0 ]; then
    echo "What is left or was not done:"
    printf -- '- %s\n' "${LEFT[@]}"
  else
    echo "Nothing is left in the scope of this script."
  fi
  echo "Never touched: the break-glass role, the role this script runs as, the GitHub repo (secrets, variables, environment)."
}

cat >&2 <<EOF
FORCE DESTROY of esc-s3-backup. This deletes the backup data and the keys for good.
It cannot bypass COMPLIANCE-mode locks. Legal holds are removed only with --remove-legal-holds (now: $([ "$LEGAL" = 1 ] && echo on || echo off)).
EOF
DRY=1
run_all
if [ "$YES" != 1 ]; then
  echo
  echo "This was a dry run. To act, run it again with --yes."
  exit 0
fi

echo >&2
printf 'Type "%s" to go on: ' "$CONFIRM_TEXT" >&2
typed=""
IFS= read -r typed || true
if [ "$typed" != "$CONFIRM_TEXT" ]; then
  echo "The confirmation does not match. Nothing was changed." >&2
  exit 1
fi
DRY=0
run_all
[ "${#LEFT[@]}" -eq 0 ] || exit 3
