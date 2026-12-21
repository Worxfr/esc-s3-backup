#!/bin/bash
# One-time setup per account, run by an admin: GitHub OIDC -> IAM deploy role, own CDK bootstrap, repo secrets and variables.
# Usage: REPO=<you>/<repo> SIDE=source PROFILE=my-commercial-admin ./scripts/setup-oidc.sh   (commercial account)
#        REPO=<you>/<repo> SIDE=dest   PROFILE=my-esc-admin ./scripts/setup-oidc.sh   (ESC account)
# Needs: aws CLI v2, gh (logged in, admin of the repo), Node 22 and `cd infra && npm ci` done first (the script runs cdk bootstrap).
# Idempotent. Also creates the teardown role (see below). The deploy role can only assume this project's CDK bootstrap roles. No static AWS key is created.
# The shared hnb659fds bootstrap and any shared exec policy are never used or changed.
set -euo pipefail
SIDE=${SIDE:?set SIDE=source or SIDE=dest}
REPO=${REPO:-Worxfr/esc-s3-backup}
QUALIFIER=escbkp
PROFILE=${PROFILE:?set PROFILE to your AWS CLI profile for this side}
case "$SIDE" in
  source) REGION=${REGION:-eu-central-1};     VP=SRC ;;
  dest) REGION=${REGION:-eusc-de-east-1};   VP=DST ;;
  *) echo "SIDE must be source or dest" >&2; exit 2 ;;
esac
ROLE=esc-s3-backup-$SIDE-github-deploy
EXEC_POLICY=esc-s3-backup-$SIDE-cfn-exec
AWS="aws --profile $PROFILE --region $REGION"

ACCOUNT=$($AWS sts get-caller-identity --query Account --output text)
PARTITION=$($AWS sts get-caller-identity --query Arn --output text | cut -d: -f2)
PROVIDER=arn:$PARTITION:iam::$ACCOUNT:oidc-provider/token.actions.githubusercontent.com

if ! $AWS iam get-open-id-connect-provider --open-id-connect-provider-arn "$PROVIDER" >/dev/null 2>&1; then
  $AWS iam create-open-id-connect-provider --url https://token.actions.githubusercontent.com --client-id-list sts.amazonaws.com
fi

# Only a job of the `production` environment of this repo may deploy (the environment allows main only; a required reviewer is optional).
# GitHub may send the subject with immutable ids: trust both spellings.
OWNER_ID=$(gh api "repos/$REPO" --jq .owner.id); REPO_ID=$(gh api "repos/$REPO" --jq .id)
SUBS="[\"repo:$REPO:environment:production\",\"repo:${REPO%/*}@$OWNER_ID/${REPO#*/}@$REPO_ID:environment:production\"]"
TRUST="{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Principal\":{\"Federated\":\"$PROVIDER\"},\"Action\":\"sts:AssumeRoleWithWebIdentity\",\"Condition\":{\"StringEquals\":{\"token.actions.githubusercontent.com:aud\":\"sts.amazonaws.com\"},\"StringLike\":{\"token.actions.githubusercontent.com:sub\":$SUBS}}}]}"
POLICY="{\"Version\":\"2012-10-17\",\"Statement\":[{\"Sid\":\"CdkBootstrapRoles\",\"Effect\":\"Allow\",\"Action\":\"sts:AssumeRole\",\"Resource\":[\"arn:$PARTITION:iam::$ACCOUNT:role/cdk-$QUALIFIER-deploy-role-$ACCOUNT-$REGION\",\"arn:$PARTITION:iam::$ACCOUNT:role/cdk-$QUALIFIER-file-publishing-role-$ACCOUNT-$REGION\",\"arn:$PARTITION:iam::$ACCOUNT:role/cdk-$QUALIFIER-image-publishing-role-$ACCOUNT-$REGION\",\"arn:$PARTITION:iam::$ACCOUNT:role/cdk-$QUALIFIER-lookup-role-$ACCOUNT-$REGION\"]},{\"Sid\":\"Describe\",\"Effect\":\"Allow\",\"Action\":[\"cloudformation:DescribeStacks\"],\"Resource\":\"*\"}]}"

if $AWS iam get-role --role-name $ROLE >/dev/null 2>&1; then
  $AWS iam update-assume-role-policy --role-name $ROLE --policy-document "$TRUST"
else
  $AWS iam create-role --role-name $ROLE --assume-role-policy-document "$TRUST" --max-session-duration 3600 \
    --description "GitHub Actions deploy for $REPO ($SIDE)" --tags Key=Project,Value=esc-s3-backup >/dev/null
fi
$AWS iam put-role-policy --role-name $ROLE --policy-name deploy --policy-document "$POLICY"
ROLE_ARN=$($AWS iam get-role --role-name $ROLE --query Role.Arn --output text)

# The dest boundary lets a role change security group rules only inside the project VPC (condition ec2:Vpc). The VPC id is
# looked up by its Project tag. shortcut: before the first deploy no VPC exists, so the id is a wildcard (any VPC of the account
# in this region). Run this script again after the first deploy, and after any replacement of the VPC, to pin it.
VPC_ID='vpc-*'
if [ "$SIDE" = dest ]; then
  found=$($AWS ec2 describe-vpcs --filters Name=tag:Project,Values=esc-s3-backup --query 'Vpcs[0].VpcId' --output text 2>/dev/null || true)
  case "$found" in vpc-*) VPC_ID=$found ;; esac
fi

# Create or update a managed policy from a JSON file (keeps at most 5 versions).
put_policy() { # name file description
  local arn=arn:$PARTITION:iam::$ACCOUNT:policy/$1 json
  json=$(sed "s/\${PARTITION}/$PARTITION/g;s/\${ACCOUNT}/$ACCOUNT/g;s/\${REGION}/$REGION/g;s/\${VPC_ID}/$VPC_ID/g" "$2")
  if $AWS iam get-policy --policy-arn "$arn" >/dev/null 2>&1; then
    if [ "$($AWS iam list-policy-versions --policy-arn "$arn" --query 'length(Versions)' --output text)" -ge 5 ]; then
      $AWS iam delete-policy-version --policy-arn "$arn" \
        --version-id "$($AWS iam list-policy-versions --policy-arn "$arn" --query 'Versions[?!IsDefaultVersion]|[-1].VersionId' --output text)"
    fi
    $AWS iam create-policy-version --policy-arn "$arn" --policy-document "$json" --set-as-default >/dev/null
  else
    $AWS iam create-policy --policy-name "$1" --policy-document "$json" --description "$3" --tags Key=Project,Value=esc-s3-backup >/dev/null
  fi
}
POLICIES="$(dirname "$0")/policies"

# Permissions boundary: every role CDK creates for this project must carry it, and the exec role below can create roles
# only with it. A role of this project can therefore never get IAM, Organizations or Object Lock bypass rights.
BOUNDARY=esc-s3-backup-$SIDE-boundary
BOUNDARY_ARN=arn:$PARTITION:iam::$ACCOUNT:policy/$BOUNDARY
put_policy $BOUNDARY "$POLICIES/$SIDE-boundary.json" "Permissions boundary for the esc-s3-backup $SIDE roles"

# Dedicated least-privilege CloudFormation execution policies for this side only (one policy holds 6144 characters at most,
# so a side may have several files: <side>-cfn-exec.json, <side>-cfn-exec-2.json, ...).
EXEC_ARNS=""
for file in "$POLICIES/$SIDE-cfn-exec.json" "$POLICIES"/$SIDE-cfn-exec-[0-9].json; do
  [ -f "$file" ] || continue
  suffix=$(basename "$file" .json); suffix=${suffix#$SIDE-cfn-exec}
  put_policy "$EXEC_POLICY$suffix" "$file" "CloudFormation execution policy for the esc-s3-backup $SIDE stack only"
  EXEC_ARNS="${EXEC_ARNS:+$EXEC_ARNS,}arn:$PARTITION:iam::$ACCOUNT:policy/$EXEC_POLICY$suffix"
done

# Teardown role, used only by .github/workflows/teardown.yml (manual, typed confirmation). It is a second role so the deploy role
# never gets delete rights: the trust accepts the production environment AND that workflow file on main (job_workflow_ref).
# It can run `cdk destroy` (same bootstrap roles as the deploy role) and clean what the stacks retain, but its policy denies IAM,
# the Object Lock bypass, bucket policy changes and key deletion. See "Cleanup" in the README.
TD_ROLE=esc-s3-backup-$SIDE-github-teardown
TD_POLICY=esc-s3-backup-$SIDE-teardown
put_policy $TD_POLICY "$POLICIES/$SIDE-teardown.json" "Teardown rights of the esc-s3-backup $SIDE side (no IAM, no lock bypass)"
WF="${REPO}/.github/workflows/teardown.yml@refs/heads/main"
WF_IDS="${REPO%/*}@$OWNER_ID/${REPO#*/}@$REPO_ID/.github/workflows/teardown.yml@refs/heads/main"
TD_TRUST="{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Principal\":{\"Federated\":\"$PROVIDER\"},\"Action\":\"sts:AssumeRoleWithWebIdentity\",\"Condition\":{\"StringEquals\":{\"token.actions.githubusercontent.com:aud\":\"sts.amazonaws.com\"},\"StringLike\":{\"token.actions.githubusercontent.com:sub\":$SUBS,\"token.actions.githubusercontent.com:job_workflow_ref\":[\"$WF\",\"$WF_IDS\"]}}}]}"
if $AWS iam get-role --role-name $TD_ROLE >/dev/null 2>&1; then
  $AWS iam update-assume-role-policy --role-name $TD_ROLE --policy-document "$TD_TRUST"
else
  $AWS iam create-role --role-name $TD_ROLE --assume-role-policy-document "$TD_TRUST" --max-session-duration 3600 \
    --description "GitHub Actions teardown for $REPO ($SIDE)" --tags Key=Project,Value=esc-s3-backup >/dev/null
fi
$AWS iam attach-role-policy --role-name $TD_ROLE --policy-arn "arn:$PARTITION:iam::$ACCOUNT:policy/$TD_POLICY"
TD_ROLE_ARN=$($AWS iam get-role --role-name $TD_ROLE --query Role.Arn --output text)

# Roles that already exist (from an earlier deploy) get the boundary now: the exec role may only update bounded roles.
for r in $($AWS iam list-roles --query "Roles[?starts_with(RoleName,'esc-backup-')||starts_with(RoleName,'EscBackup')].RoleName" --output text); do
  $AWS iam put-role-permissions-boundary --role-name "$r" --permissions-boundary "$BOUNDARY_ARN"
done

# Own CDK bootstrap with that policy as the CloudFormation execution policy (idempotent).
# Dummy values: bootstrap only needs the app to exist, not to synthesize.
(cd "$(dirname "$0")/../infra" && SRC_ACCOUNT_ID=0 SRC_REGION=x DST_ACCOUNT_ID=0 DST_REGION=x ESC_ISSUER_HOST=x \
  npx cdk bootstrap "aws://$ACCOUNT/$REGION" --qualifier $QUALIFIER --toolkit-stack-name CDKToolkit-$QUALIFIER \
  --cloudformation-execution-policies "$EXEC_ARNS" --profile "$PROFILE")

# Scan the container images on push (the bootstrap template of older CLI versions leaves it off). Absent on the first run.
$AWS ecr put-image-scanning-configuration --repository-name "cdk-$QUALIFIER-container-assets-$ACCOUNT-$REGION" \
  --image-scanning-configuration scanOnPush=true >/dev/null 2>&1 || true

# Ids and ARN go in repo secrets (not credentials, but Actions masks secrets in logs); the region is a plain variable.
gh secret set ${VP}_AWS_ROLE_ARN --repo "$REPO" --body "$ROLE_ARN"
gh secret set ${VP}_TEARDOWN_ROLE_ARN --repo "$REPO" --body "$TD_ROLE_ARN"
gh secret set ${VP}_ACCOUNT_ID   --repo "$REPO" --body "$ACCOUNT"
gh variable set ${VP}_REGION       --repo "$REPO" --body "$REGION"
echo "role=$ROLE_ARN"
echo "teardown role=$TD_ROLE_ARN"
