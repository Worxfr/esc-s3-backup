#!/bin/bash
# One-time setup per account, run by an admin: GitHub OIDC -> IAM deploy role, own CDK bootstrap, repo variables.
# Usage: SIDE=source PROFILE=my-commercial-admin ./scripts/setup-oidc.sh   (commercial account)
#        SIDE=dest   PROFILE=my-esc-admin ./scripts/setup-oidc.sh   (ESC account)
# Idempotent. The deploy role can only assume this project's CDK bootstrap roles. No static AWS key is created.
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

# Only the main branch of this repo may deploy. GitHub may send the subject with immutable ids: trust both spellings.
OWNER_ID=$(gh api "repos/$REPO" --jq .owner.id); REPO_ID=$(gh api "repos/$REPO" --jq .id)
SUBS="[\"repo:$REPO:ref:refs/heads/main\",\"repo:${REPO%/*}@$OWNER_ID/${REPO#*/}@$REPO_ID:ref:refs/heads/main\"]"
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

# Dedicated least-privilege CloudFormation execution policy for this side only.
EXEC_JSON=$(sed "s/\${PARTITION}/$PARTITION/g;s/\${ACCOUNT}/$ACCOUNT/g;s/\${REGION}/$REGION/g" "$(dirname "$0")/policies/$SIDE-cfn-exec.json")
EXEC_ARN=arn:$PARTITION:iam::$ACCOUNT:policy/$EXEC_POLICY
if $AWS iam get-policy --policy-arn "$EXEC_ARN" >/dev/null 2>&1; then
  if [ "$($AWS iam list-policy-versions --policy-arn "$EXEC_ARN" --query 'length(Versions)' --output text)" -ge 5 ]; then
    $AWS iam delete-policy-version --policy-arn "$EXEC_ARN" \
      --version-id "$($AWS iam list-policy-versions --policy-arn "$EXEC_ARN" --query 'Versions[?!IsDefaultVersion]|[-1].VersionId' --output text)"
  fi
  $AWS iam create-policy-version --policy-arn "$EXEC_ARN" --policy-document "$EXEC_JSON" --set-as-default >/dev/null
else
  $AWS iam create-policy --policy-name $EXEC_POLICY --policy-document "$EXEC_JSON" \
    --description "CloudFormation execution policy for the esc-s3-backup $SIDE stack only" --tags Key=Project,Value=esc-s3-backup >/dev/null
fi

# Own CDK bootstrap with that policy as the CloudFormation execution policy (idempotent).
# Dummy values: bootstrap only needs the app to exist, not to synthesize.
(cd "$(dirname "$0")/../infra" && SRC_ACCOUNT_ID=0 SRC_REGION=x DST_ACCOUNT_ID=0 DST_REGION=x ESC_ISSUER_HOST=x \
  npx cdk bootstrap "aws://$ACCOUNT/$REGION" --qualifier $QUALIFIER --toolkit-stack-name CDKToolkit-$QUALIFIER \
  --cloudformation-execution-policies "$EXEC_ARN" --profile "$PROFILE")

# Ids and ARN go in repo secrets (not credentials, but Actions masks secrets in logs); the region is a plain variable.
gh secret set ${VP}_AWS_ROLE_ARN --repo "$REPO" --body "$ROLE_ARN"
gh secret set ${VP}_ACCOUNT_ID   --repo "$REPO" --body "$ACCOUNT"
gh variable set ${VP}_REGION       --repo "$REPO" --body "$REGION"
echo "role=$ROLE_ARN"
