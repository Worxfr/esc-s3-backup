# esc-s3-backup

[![deploy](https://github.com/Worxfr/esc-s3-backup/actions/workflows/deploy.yml/badge.svg?branch=main)](https://github.com/Worxfr/esc-s3-backup/actions/workflows/deploy.yml)

Backup of a commercial-partition S3 bucket into the AWS European Sovereign Cloud (ESC). New files are found through S3 events and SQS, and copied by AWS Batch jobs on Fargate. A daily full scan catches anything missed. No long-term key anywhere.

> [!WARNING]
> ## ⚠ Important Disclaimer
>
> **This project is for testing and demonstration purposes only.** It shows how to back up an S3 bucket from the AWS commercial partition into the AWS European Sovereign Cloud (ESC) with cross-partition STS federation.
>
> - The customer must check that this solution conforms to their requirements with their own compliance team before using it.
> - It may not follow all best practices or your organization's standards.
> - Object Lock is implemented in governance mode only (30 days). A stricter mode, such as compliance mode or a legal hold, can be used instead.
>
> The maintainers are not responsible for any issue caused by using this code in production.

## What this demo shows

- Copy of S3 objects from the commercial partition into the AWS European Sovereign Cloud with no long-term key. It uses STS cross-partition federation: `GetWebIdentityToken`, then `AssumeRoleWithWebIdentity`.
- Detection of new files in near real time: S3 events go to SQS.
- Copies of any size as AWS Batch jobs on Fargate, with retries.
- A private, KMS-encrypted, versioned backup bucket with Object Lock.
- Least-privilege IAM on each side, and a GitHub Actions deploy with OIDC only.
- Alarms on failures: a failed Batch job, a Lambda error, and a message in the dead-letter queue.
- A cost estimate ([`docs/cost.md`](docs/cost.md)).

What it does not do:

- Source deletes are not propagated. A file deleted in the source stays in the backup (the backup role cannot delete, and Object Lock holds it 30 days). A file overwritten in the source adds a new version in the backup.
- Copies run one queue job at a time (serial). A burst of files is a backlog that one job works through, not a parallel copy. A long copy delays the files behind it.
- Content type and user metadata are copied. Tags, ACLs and storage class are not.
- There is no restore tool. The backup is a normal S3 bucket: see [`docs/restore.md`](docs/restore.md).

## Going to production

A generic checklist. It is not complete.

- Validate the design with your compliance, legal and data-protection teams: residency, transfer, encryption, retention.
- Pick the Object Lock mode and the retention that fit your rules (compliance mode, legal hold).
- Design and test a restore procedure, with your RPO and RTO.
- Set up monitoring and alerting with on-call routing, dashboards and a log retention policy.
- Run scale and load tests: many objects, very large objects, the backlog after an outage.
- Use a multi-account setup with AWS Organizations, SCPs and RCPs (for example an allowlist of the trusted issuer), and CloudTrail in both partitions.
- Plan key management: KMS key policies, rotation, separation of duties.
- Control cost: budgets, storage classes, lifecycle rules.
- Harden CI/CD: branch protection, required reviews, environments with approval.
- Get an independent security review.

## Architecture

```
EventBridge -> dispatcher Lambda -> AWS Batch job queue -> Fargate job
Fargate job -> STS (ESC) GetWebIdentityToken -> STS (commercial) AssumeRoleWithWebIdentity
            -> read-only role -> SQS + s3 get (commercial) -> s3 put (ESC, KMS, Object Lock)
```

![Architecture of esc-s3-backup: an S3 bucket in the commercial partition is copied by AWS Batch jobs on Fargate in the AWS European Sovereign Cloud, using web identity federation instead of a long-term key](docs/architecture.png)

Source of truth: [`docs/architecture.svg`](docs/architecture.svg), built by `python3 docs/build_diagram.py` with the official [AWS Architecture Icons](https://aws.amazon.com/architecture/icons/) (not stored in the repo; the SVG has them inlined). GitHub has no AWS icon, so it is drawn as a plain box. The partition boxes are not an official AWS group, so they are dashed grey.

| Step | What happens |
|---|---|
| 1 | A new object in the source bucket raises an `ObjectCreated` event. S3 puts it in the SQS queue `esc-backup-events`. Failed messages go to the DLQ `esc-backup-events-dlq` after 5 tries. |
| 2 | EventBridge starts the dispatcher Lambda `esc-backup-copy`: every minute (rule `esc-backup-dispatch`) and daily at 02:00 UTC (rule `esc-backup-daily`, full scan). |
| 3 | The Lambda reads the number of waiting messages in the queue (it gets credentials with the same STS chain as the job, steps 5 to 7, with its own role). If messages wait and no queue job is active, it calls `batch:SubmitJob` on the job queue `esc-backup-queue`. The daily rule submits a `full` job instead. The Lambda copies nothing. |
| 4 | AWS Batch runs the job `esc-backup-copy-job` on Fargate (ARM64, 1 vCPU, 2 GB). The job role is `esc-backup-copy-job`. A failed job is tried again, 3 attempts in all. |
| 5 | The job calls STS in the ESC partition: `GetWebIdentityToken`. It gets a signed JWT. |
| 6 | The job calls STS in the commercial partition: `AssumeRoleWithWebIdentity`, with the JWT. No signature, no key. |
| 7 | STS returns temporary credentials for the read-only role `esc-backup-reader`. The job asks for new ones before they expire. |
| 8 | With these credentials: `ReceiveMessage` on the queue and `GetObject` (ranged reads) on the source bucket. |
| 9 | `PutObject`, or a multipart upload for big objects, into the ESC backup bucket (KMS, SHA-256 checksum, Object Lock governance 30 d). An object with the same ETag and size is skipped. |
| 10 | `DeleteMessage` on the queue, only after the copy worked. The queue job ends when the queue is empty. |
| ! | A Lambda error raises a CloudWatch alarm. A Batch job that ends `FAILED` raises an EventBridge rule. Both publish to the ESC SNS topic `esc-backup-alerts`. A message in the DLQ raises the commercial alarm `esc-backup-dlq-not-empty`, which publishes to the commercial SNS topic `esc-backup-src-alerts`. |
| D | Deploy: GitHub Actions gets a short-lived token by OIDC and assumes the deploy role of each account. CDK (qualifier `escbkp`) deploys through CloudFormation. |

## How new files are found

- Queue job, started by the dispatcher when messages wait (the Lambda runs every minute): the job reads the queue, copies the objects named in the messages, then deletes the messages. It only works on what changed. A new file waits for the next dispatcher run (up to a minute) and the job start (about 30 s to 1 minute measured, in one test).
- Full job, daily at 02:00 UTC: the job lists the whole source bucket and copies what is missing. This is the safety net for a lost event or a message that went to the DLQ.
- Any size: the job copies in parts of 64 MiB or more, one part in memory at a time, nothing on disk. The source credentials are renewed before they expire, and the queue message is kept hidden while a long copy runs. If the object changes during the copy, the copy fails and is tried again. The job timeout is 12 hours.

| Stack | Account | Content |
|---|---|---|
| `EscBackupSource` | commercial | KMS-encrypted versioned bucket, access-logs bucket, SQS queue `esc-backup-events` with DLQ `esc-backup-events-dlq` and its alarm, SNS topic `esc-backup-src-alerts`, OIDC provider for the ESC issuer, read-only roles `esc-backup-reader` (Batch job) and `esc-backup-dispatch-reader` (dispatcher Lambda, queue depth only) |
| `EscBackupDest` | ESC | KMS bucket with Object Lock (governance, 30 d), access-logs bucket, dedicated VPC (public subnets), AWS Batch (Fargate compute environment, job queue `esc-backup-queue`, job definition `esc-backup-copy-job`, job role `esc-backup-copy-job`), dispatcher Lambda `esc-backup-copy` (the name is historic: it only dispatches, and is not renamed because a rename replaces resources), rules `esc-backup-dispatch` (every minute) and `esc-backup-daily`, alarm + failed-job rule + SNS topic `esc-backup-alerts` |

Why not DataSync: it cannot read an S3 bucket of another partition without a long-term key.

## Security
- GitHub to AWS by OIDC only. The deploy roles trust one subject: the `production` environment of this repo. That environment allows `main` only. A required reviewer is optional: with one, a push to `main` waits in GitHub until the reviewer approves it. Installs (`npm ci --ignore-scripts`, `pip --require-hashes`) run in the `test` job, which has no `id-token` permission. The deploy jobs only unpack its artifact.
- A second role per side, `esc-s3-backup-<side>-github-teardown`, is used only by the `teardown` workflow. Its trust accepts the `production` environment and the file `teardown.yml` on `main`. Its policy can delete the project's buckets, log groups and job images, and denies IAM, Object Lock changes, bucket policy changes and key deletion. The deploy role has no delete rights.
- Own CDK bootstrap (qualifier `escbkp`) and own least-privilege CloudFormation execution policies. Shared roles are not touched.
- The CloudFormation execution role cannot make an admin role. It can create or change a role only if the role carries the permissions boundary `esc-s3-backup-<side>-boundary` (made by `scripts/setup-oidc.sh`). The boundary denies `iam:*`, and on the ESC side it denies deletes and Object Lock changes. CDK puts the boundary on every role. KMS, EC2 and Batch rights of that role are limited by the `Project` tag or the `esc-backup-*` name, and `iam:PassRole` is limited by `iam:PassedToService`.
- The reader role `esc-backup-reader` trusts only the ESC job role (`sub`), one audience and one source region. It is read-only, with an explicit deny on writes. The dispatcher Lambda role has its own commercial role, `esc-backup-dispatch-reader`, which can only read the queue depth. The trust is on the role ARN in the token `sub`: an ESC admin who recreates the job role could assume the reader. The token has no role id claim, so this is accepted here. Use an ESC service control policy in production.
- Only the job role writes the backup bucket. It only adds copies. An explicit deny blocks deletes, lock changes, retention changes and legal holds. The Lambda role cannot write any object.
- Object Lock stays in governance mode (30 days), so the demo can be cleaned up. The bucket policy denies `s3:BypassGovernanceRetention`, `s3:PutObjectRetention` and `s3:PutObjectLegalHold` on objects, and `s3:PutBucketPolicy`, `s3:DeleteBucketPolicy` and `s3:PutBucketObjectLockConfiguration` on the bucket, to everyone except the CloudFormation execution role and the break-glass role. The KMS key policies (backup key, log key, source key) deny `kms:ScheduleKeyDeletion`, `kms:PutKeyPolicy` and `kms:DisableKey` the same way. The CloudFormation execution role has no `kms:ScheduleKeyDeletion`, and on the ESC side it has no `iam:UpdateAssumeRolePolicy` (the roles have fixed service trusts). See Break-glass below.
- Logs: the log groups are KMS-encrypted. The ESC VPC has an S3 gateway endpoint and flow logs (30 days, encrypted). The default security group has no rules. The container has a read-only root file system, and its base image is pinned by digest.
- Network: the job runs in public subnets of its own VPC, with a public IPv4 address. There is no NAT gateway, because it costs money all day. The security group has no inbound rule and allows outbound 443 only. The trade-off: a public address per running job (billed per hour). Only S3 has a private path (the gateway endpoint). The public address stays for now. For production, use private subnets with interface endpoints (ECR, logs, STS, Batch) and restrict the egress.
- Buckets: the source and backup buckets have KMS, versioning, public access blocked, TLS only and access logs. The access-log buckets use S3-managed encryption (server access logging cannot write to a KMS bucket), expire logs after 365 days and are not versioned. Actions are pinned by SHA.
- Deploy model (one maintainer): the `main` branch needs a pull request and the checks `test` and `gitleaks`, with 0 approvals, and the repo admin can bypass this. The `production` environment has no required reviewer, by the owner's choice, so a merge to `main` deploys by itself. Whoever can merge to `main` can therefore change the infrastructure code and deploy it, within the limits of the boundary and the exec policies above. With several maintainers, ask for 1 or more approvals, remove the admin bypass, add a required reviewer on `production`, and keep [`CODEOWNERS`](.github/CODEOWNERS) on `infra/`, `scripts/` and `.github/`.

## Break-glass

One IAM role is exempt from the lock, bucket policy and key protections above: `esc-backup-break-glass`, under the path `/break-glass/` (ARN `arn:<partition>:iam::<account>:role/break-glass/esc-backup-break-glass`), and it must carry the tag `BreakGlass=esc-s3-backup`. A role with the same name at the root, or without the tag, is denied like everyone else. The path also keeps the role out of the `esc-backup-*` names that the deploy may touch. The code never creates the role, so nobody can use it by default. To use it, an admin of the account creates it (a trust to a named person, an MFA condition and a short session), does the one thing needed (for example `s3:PutObjectRetention` on an object, `s3:DeleteBucketPolicy`, or `kms:ScheduleKeyDeletion` to remove the demo), then deletes the role. Do this on the side that needs it (commercial for the source key, ESC for the backup bucket and keys). The policies match the role by ARN and tag, so it works although it does not exist while idle. Every use shows in CloudTrail. Normal changes go through the deploy, because the CloudFormation execution role is exempt too. [`scripts/force-destroy.sh`](scripts/force-destroy.sh) needs this role on the ESC side (see "Force destroy" in Cleanup).

### What an account admin can still do

The protections are in the account, so an admin of that account is not stopped, only slowed down and recorded.

- An admin who can create roles and tags can build the break-glass role (path and tag are in this README) and then change the bucket policy, bypass governance retention, or schedule a key for deletion. The path and tag stop a user with only `iam:CreateRole`, not an admin.
- The account root user can always delete a bucket policy, even one that denies everyone.
- An admin can edit or delete the deploy roles, the exec policies and the boundary, or remove the CloudFormation stack's protections by deploying other code.
- Governance mode can be bypassed by any principal that has `s3:BypassGovernanceRetention`, if the bucket policy does not deny it. That is why the bucket policy exists.
- Compliance mode is the strict option: nobody, root included, can shorten the retention or delete a locked version before it ends. Use it for a real backup (change `governance` to `compliance` in `infra/lib/dest-stack.ts`). It makes a demo bucket impossible to clean up for 30 days, and a mistake in the retention period cannot be undone.
- To block an admin of the account, use a service control policy from outside the account (Organizations), for example one that denies `iam:CreateRole` for the break-glass path and the bucket policy actions to all but one named role.

## Deploy it yourself

This builds its own empty source bucket and its own backup bucket. It does not touch a bucket you already have (see "Point it at an existing bucket").

**Prerequisites**

- Two AWS accounts: a commercial one and an ESC one, with an admin AWS CLI profile for each.
- AWS CLI v2 recent enough to have `aws iam get-outbound-web-identity-federation-info` (check with `aws iam help | grep outbound`).
- `gh` (GitHub CLI), logged in as an admin of your fork.
- Node.js 22 and `npm`. Docker is not needed on your machine: the deploy builds the image on the GitHub runner.

**Steps**

1. Fork this repo on GitHub, then clone your fork and install the CDK. The setup script runs `cdk bootstrap`, so this must come first:

   ```bash
   gh repo fork Worxfr/esc-s3-backup --clone && cd esc-s3-backup
   (cd infra && npm ci)
   export REPO=<you>/esc-s3-backup   # your fork. The script default is the original repo.
   ```

   Optionally set `OWNER=<you>` when you deploy (the `Owner` tag only, default `Worxfr`).

   GitHub turns Actions off on a new fork. Enable it before you go on: open the Actions tab of your fork and choose "I understand my workflows, go ahead and enable them" (or Settings, Actions, General, Allow all actions). Without this, no workflow runs, the deploy in step 6 never starts, and nothing says why.

2. Turn on outbound identity federation in the ESC account and read its issuer host:

   ```bash
   aws --profile my-esc-admin --region eusc-de-east-1 iam enable-outbound-web-identity-federation
   aws --profile my-esc-admin --region eusc-de-east-1 iam get-outbound-web-identity-federation-info \
     --query IssuerIdentifier --output text | sed 's#^https://##'
   ```

   The second command prints `<uuid>.tokens.sts.global.api.amazonwebservices.eu`. That is the value for `ESC_ISSUER_HOST`. `my-esc-admin` is a profile in `~/.aws/config` for the ESC account (SSO or an assumed role) with admin rights.

3. Create the `production` environment of your fork (Settings, Environments, New environment). Restrict deployment branches to `main`. A required reviewer is optional: add yourself if a push to `main` should wait for approval. Do this before step 4: the deploy roles trust only this environment.

4. Set up each account (once, idempotent):

   ```bash
   REPO=$REPO SIDE=source PROFILE=my-commercial-admin ./scripts/setup-oidc.sh
   REPO=$REPO SIDE=dest   PROFILE=my-esc-admin        ./scripts/setup-oidc.sh
   ```

   It creates the GitHub OIDC provider, the deploy role, the teardown role, the permissions boundary, the exec policies and the CDK bootstrap (qualifier `escbkp`). It sets the secrets `SRC_ACCOUNT_ID`, `SRC_AWS_ROLE_ARN`, `SRC_TEARDOWN_ROLE_ARN` and the `DST_` equivalents, and the variables `SRC_REGION` / `DST_REGION`, on your fork. Defaults: `eu-central-1` and `eusc-de-east-1`. Override with `REGION=` on each run.

5. Set the issuer host as a secret:

   ```bash
   gh secret set ESC_ISSUER_HOST --repo "$REPO" --body '<uuid>.tokens.sts.global.api.amazonwebservices.eu'
   ```

6. Deploy. Push to `main` of your fork, or run the `deploy` workflow by hand (Actions, deploy, Run workflow, branch `main`). Approve it if you added a reviewer. The deploy builds the job image (ARM64 through QEMU, a few minutes) and publishes it to the project's ECR repository. Two stacks come up: `EscBackupSource` (commercial), then `EscBackupDest` (ESC).

7. Subscribe to the alerts. Nobody is subscribed by default, so alarms go nowhere until you do. There is one topic per partition:

   ```bash
   aws --profile my-commercial-admin --region eu-central-1 sns subscribe \
     --topic-arn <AlertsTopicArn of EscBackupSource> --protocol email --notification-endpoint you@example.com
   aws --profile my-esc-admin --region eusc-de-east-1 sns subscribe \
     --topic-arn <AlertsTopicArn of EscBackupDest> --protocol email --notification-endpoint you@example.com
   ```

   The ARNs are in the stack outputs (`aws cloudformation describe-stacks --stack-name EscBackupSource --query 'Stacks[0].Outputs'`, same for `EscBackupDest`). Confirm the emails you get. The commercial topic gets the dead-letter queue alarm. The ESC topic gets the Lambda error alarm and failed Batch jobs.

## Try it live

The stack makes its own source bucket `esc-backup-src-<source account id>-<region>` (default region `eu-central-1`). Put a file in it:

```bash
aws --profile my-commercial-admin --region eu-central-1 s3api put-object \
  --bucket esc-backup-src-<source account id>-eu-central-1 --key hello/test.txt \
  --body ./test.txt --content-type text/plain --metadata owner=me
```

Wait about 1 to 3 minutes: the dispatcher runs every minute, then a Batch job starts (about 1 minute). Then look in the ESC bucket `esc-backup-dst-<ESC account id>-eusc-de-east-1-v2`. The `-v2` is a historic name, kept so the locked bucket is not replaced.

```bash
aws --profile my-esc-admin --region eusc-de-east-1 s3api head-object \
  --bucket esc-backup-dst-<ESC account id>-eusc-de-east-1-v2 --key hello/test.txt
```

You should see the same `ContentType`, `Metadata` with `owner` and `src-etag`, `ServerSideEncryption: aws:kms` and `ObjectLockMode: GOVERNANCE`. If nothing shows after 5 minutes, look at the Batch jobs of the queue `esc-backup-queue` and their CloudWatch logs in the ESC account, and at the queue `esc-backup-events-dlq` in the commercial account.

To run the full scan now, submit a job by hand (ESC profile and region): `aws batch submit-job --job-name esc-backup-full-manual --job-queue esc-backup-queue --job-definition esc-backup-copy-job --container-overrides 'environment=[{name=MODE,value=full}]'`.

### Point it at an existing bucket

The code only knows the bucket it makes. To back up a bucket you already have, change three things: the bucket name (`NAMES.srcBucket` in `infra/lib/names.ts`) and import the bucket in `infra/lib/source-stack.ts` instead of creating it; add the S3 event notification to the SQS queue `esc-backup-events` (its policy already allows that bucket name); and give the reader role `kms:Decrypt` on the bucket's key if the bucket uses KMS. This path is not tested. Existing files are copied by the daily full scan.

## Cleanup

The stacks keep data on purpose (`RETAIN`), and the backup is locked, so deleting the stacks does not remove everything. The `teardown` workflow does the safe part for you. It never runs by itself. When it cannot finish (a locked backup you decided to destroy, a leftover role), see "Force destroy" at the end of this section.

1. One time, before the first teardown: run `scripts/setup-oidc.sh` again for each side (same `SIDE`, `PROFILE`, `REPO` as for the deploy). It creates a second role per side, `esc-s3-backup-<side>-github-teardown`, with its own policy (`scripts/policies/<side>-teardown.json`), and sets the repo secrets `SRC_TEARDOWN_ROLE_ARN` and `DST_TEARDOWN_ROLE_ARN`. The deploy role gets no delete rights. The teardown role trusts only the `production` environment and only the file `teardown.yml` on `main`.
2. Run it: Actions, `teardown`, Run workflow, type `destroy esc-s3-backup`. Or `gh workflow run teardown.yml -f confirm='destroy esc-s3-backup'`. Any other text stops the run before it touches AWS. It runs on `main` only, in the `production` environment (so a required reviewer, if you set one, approves each side), and it shares the deploy concurrency groups, so it never runs next to a deploy.
3. What it does, ESC side first, then the commercial side: `cdk destroy` of the stack, then it empties and deletes the buckets that are not locked (the source bucket, the access-log buckets), deletes the log groups and the job images, and prints what is left.

   | Left after the run | Why | When it can go |
   |---|---|---|
   | Backup bucket and its access-log bucket | Object Lock (governance, 30 days) and the bucket policy deny. The role cannot bypass them. S3 refuses to delete a locked version. | Run the workflow again after the date it prints (the end of the newest lock). It then empties and deletes both buckets. The access logs wait on purpose: they are the audit trail of the locked bucket. |
   | The KMS keys (source, backup, log) | The key policy lets only the CloudFormation execution role and the break-glass role schedule deletion. | After the backup bucket is gone, or with `scripts/force-destroy.sh` (below), run with the break-glass role: `aws kms schedule-key-deletion --key-id <id> --pending-window-in-days 7`. The workflow prints the ids while the stack still exists. When the stack is already gone, find the keys by the tag `Project=esc-s3-backup` (`aws kms list-keys`, `aws kms list-resource-tags`). A key costs about EUR 1 a month until then. |
   | OIDC providers, deploy and teardown roles, policies, `CDKToolkit-escbkp`, the bootstrap bucket and repository | A workflow cannot delete the role it runs with. | Last step below. |

   If the workflow fails, read the failing step, fix it and run it again: every step can be repeated. Manual fallback for the stacks, one `cdk destroy` per side with its own profile and region (the CloudFormation console works too). Set the five variables the app needs first:

   | Variable | How to get it |
   |---|---|
   | `SRC_ACCOUNT_ID` | `aws --profile <commercial admin profile> sts get-caller-identity --query Account --output text` |
   | `SRC_REGION` | the region of the source stack (default `eu-central-1`) |
   | `DST_ACCOUNT_ID` | `aws --profile <ESC admin profile> sts get-caller-identity --query Account --output text` |
   | `DST_REGION` | the region of the ESC stack (default `eusc-de-east-1`) |
   | `ESC_ISSUER_HOST` | `aws --profile <ESC admin profile> --region <ESC region> iam get-outbound-web-identity-federation-info --query IssuerIdentifier --output text` and remove the leading `https://` |

   ```bash
   export SRC_ACCOUNT_ID=<commercial account id> SRC_REGION=eu-central-1
   export DST_ACCOUNT_ID=<ESC account id> DST_REGION=eusc-de-east-1
   export ESC_ISSUER_HOST=<uuid>.tokens.sts.global.api.amazonwebservices.eu
   cd infra
   AWS_PROFILE=<ESC admin profile> AWS_REGION=$DST_REGION npx cdk destroy EscBackupDest
   AWS_PROFILE=<commercial admin profile> AWS_REGION=$SRC_REGION npx cdk destroy EscBackupSource
   ```

4. Buckets that no stack owns (for example from a deploy that failed halfway) are found by the name prefixes `esc-backup-src-`, `esc-backup-dst-`, `escbackupsource-` and `escbackupdest-`, and the workflow removes the unlocked ones with the others. By hand: `aws s3 rb s3://<bucket> --force` (profile and region of that side).
5. Last, by you (leftovers of `setup-oidc.sh`). `scripts/force-destroy.sh` does this step too (below). By hand, run this once per side: `SIDE=source` with the commercial profile and region, then `SIDE=dest` with the ESC profile, region and `PARTITION=aws-eusc`.

   ```bash
   AWS="aws --profile <admin profile of this side> --region <region of this side>"
   SIDE=source; PARTITION=aws; REGION=<region of this side>
   ACCOUNT=$($AWS sts get-caller-identity --query Account --output text)
   # the job image repository, then the bootstrap stack (its CloudFormation execution role goes with it)
   $AWS ecr delete-repository --force --repository-name cdk-escbkp-container-assets-$ACCOUNT-$REGION
   $AWS cloudformation delete-stack --stack-name CDKToolkit-escbkp
   $AWS cloudformation wait stack-delete-complete --stack-name CDKToolkit-escbkp
   # the teardown role (detach its policy first), the deploy role, then the policies (extra policy versions must go first)
   $AWS iam detach-role-policy --role-name esc-s3-backup-$SIDE-github-teardown --policy-arn arn:$PARTITION:iam::$ACCOUNT:policy/esc-s3-backup-$SIDE-teardown
   $AWS iam delete-role --role-name esc-s3-backup-$SIDE-github-teardown
   $AWS iam delete-role-policy --role-name esc-s3-backup-$SIDE-github-deploy --policy-name deploy
   $AWS iam delete-role --role-name esc-s3-backup-$SIDE-github-deploy
   for p in $($AWS iam list-policies --scope Local --query "Policies[?starts_with(PolicyName,'esc-s3-backup-$SIDE-')].Arn" --output text); do
     for v in $($AWS iam list-policy-versions --policy-arn "$p" --query 'Versions[?!IsDefaultVersion].VersionId' --output text); do
       $AWS iam delete-policy-version --policy-arn "$p" --version-id "$v"
     done
     $AWS iam delete-policy --policy-arn "$p"
   done
   ```

   The bootstrap asset bucket `cdk-escbkp-assets-<account>-<region>` is versioned and stays after the stack is gone. Delete all its object versions (`aws s3api delete-objects`), then `$AWS s3 rb s3://cdk-escbkp-assets-$ACCOUNT-$REGION`. On both sides also remove the GitHub OIDC provider `arn:$PARTITION:iam::$ACCOUNT:oidc-provider/token.actions.githubusercontent.com` (`setup-oidc.sh` creates it on each side), if nothing else uses it. In GitHub: `gh secret delete <name>` and `gh variable delete <name>` for each one, and delete the `production` environment (Settings, Environments).
6. Orphan KMS keys (owned by no stack, for example from a deploy that failed halfway; tagged `Project=esc-s3-backup`). The stack's own keys have the aliases `alias/esc-backup-src`, `alias/esc-backup-dst` and `alias/esc-backup-logs`. Find the others with `aws kms list-keys`, `aws kms describe-key` and `aws kms list-resource-tags`, check against `aws cloudformation describe-stack-resources --stack-name <stack>`, then run this with the break-glass role of that side:

   ```bash
   aws kms schedule-key-deletion --key-id <key id> --pending-window-in-days 7
   ```

   A key scheduled for deletion costs nothing. A key left behind costs about EUR 1 a month.

### Force destroy

> [!CAUTION]
> **Data loss.** [`scripts/force-destroy.sh`](scripts/force-destroy.sh) deletes the backup objects, the buckets, the KMS keys and the IAM and OIDC setup of both accounts, so the backup cannot be read again. Only a KMS key can be recovered, and only during its 7 to 30 day deletion window (`aws kms cancel-key-deletion`). Use it only when the `teardown` workflow cannot finish the job, typically because the backup bucket is still under Object Lock and you decided to destroy the locked backup anyway.

The owner runs it from a terminal, never from a workflow. There are no default profiles or regions.

```bash
# 1. Dry run: lists everything, changes nothing.
scripts/force-destroy.sh --dst-profile <ESC profile> --dst-region <ESC region> --src-profile <commercial profile> --src-region <commercial region>
# 2. Act: the same command with --yes. It prints the plan, then asks you to type: force destroy esc-s3-backup
scripts/force-destroy.sh --dst-profile <ESC profile> --dst-region <ESC region> --src-profile <commercial profile> --src-region <commercial region> --yes
```

The profiles and regions can also come from `DST_PROFILE`, `DST_REGION`, `SRC_PROFILE` and `SRC_REGION`. `--side dest` or `--side source` runs one side. `--kms-days N` sets the key deletion window (7 to 30, default 7). The output holds account ids: do not paste it in public.

What it does, per side, in this order (ESC first): deletes the CloudFormation stack if it still exists; empties and deletes the project buckets (found by name prefix: `esc-backup-dst-`, `esc-backup-src-`, `escbackupdest-`, `escbackupsource-`, and `cdk-escbkp-assets-<account>-<region>`), the access-log buckets last; deletes the project log groups and the `cdk-escbkp-container-assets-*` ECR repositories; deletes `CDKToolkit-escbkp`; deletes the project IAM roles (`esc-s3-backup-<side>-github-*`, `esc-backup-*`, `EscBackup*`, `cdk-escbkp-*`) and policies (`esc-s3-backup-<side>-*`); deletes the OIDC provider of the ESC issuer, and the GitHub one unless another role still trusts it; schedules the KMS keys tagged `Project=esc-s3-backup` for deletion and removes their aliases. It is idempotent, goes on after an error and ends with a list of what is left. Exit code 0 means nothing is left, 3 means something is left.

What it does not do:

- It cannot bypass Object Lock COMPLIANCE mode. Nobody can, root included.
- Governance-locked versions are deleted with `--bypass-governance-retention`. Legal holds are left in place and reported, unless you add `--remove-legal-holds`.
- It keeps the KMS keys while a data bucket is still there, because the key is needed to read it. Run it again once the bucket is gone.
- It never deletes the break-glass role (delete it yourself afterwards), the role it runs as, a GitHub OIDC provider that another role trusts, or anything in GitHub (secrets, variables, the `production` environment).
- A stack stuck in `DELETE_FAILED`, and resources such a stack left behind other than the ones above, are reported at best. Fix the stack first, then run it again.
- Emptying lists every object version, so a bucket with tens of millions of versions takes long. Expire them with an S3 lifecycle rule first.

Permissions the profile needs:

| Side | Needed |
|---|---|
| ESC | The break-glass role of the account (see Break-glass). The bucket policy and the key policies let only that role and the CloudFormation execution role use `s3:BypassGovernanceRetention` and `kms:ScheduleKeyDeletion`. For the cleanup, give the role `s3:*` on the project buckets, `kms:ListKeys`, `kms:ListResourceTags`, `kms:DescribeKey`, `kms:ListAliases`, `kms:DeleteAlias`, `kms:ScheduleKeyDeletion`, and the rights in the last line. |
| Commercial | An admin profile. The source bucket has no Object Lock. The source key policy also lets only the break-glass role schedule deletion, so use that role here too if you want the key gone. |
| Both | `sts:GetCallerIdentity`; `cloudformation:DescribeStacks`, `DeleteStack`; `s3:ListAllMyBuckets`, `ListBucket`, `ListBucketVersions`, `ListBucketMultipartUploads`, `AbortMultipartUpload`, `DeleteObject`, `DeleteObjectVersion`, `DeleteBucket`; `s3:PutObjectLegalHold` (only with `--remove-legal-holds`); `logs:DescribeLogGroups`, `DeleteLogGroup`; `ecr:DescribeRepositories`, `DeleteRepository`; the IAM list, detach and delete actions for roles, policies, policy versions and OIDC providers. An account admin profile has all of them. |

After it ran, delete the break-glass role, the GitHub secrets and variables and the `production` environment by hand.

## Cost

About EUR 3.28 a month in the first year with an empty bucket (three KMS keys, the one-minute dispatcher Lambda, VPC flow logs). About EUR 10 a month for 100 new files a day, EUR 51 for 1,000 and EUR 148 for 10,000 (Fargate time, data transfer out, storage). The keys rotate, and KMS bills the first and second rotation of each key at one more key price, so the floor rises to about EUR 9.15 a month from the second year. Estimate only, not a quote.

Method, prices, scenarios and storage-class options: [`docs/cost.md`](docs/cost.md).

## Credits

The diagram uses icons from the [AWS Architecture Icons](https://aws.amazon.com/architecture/icons/). The icons, and the AWS service names and logos, are trademarks or copyrighted material of Amazon.com, Inc. or its affiliates. They are used here only to describe AWS services. This project is not affiliated with, endorsed by or sponsored by AWS. The icons are not covered by this project's MIT license. See [`docs/icons/NOTICE.md`](docs/icons/NOTICE.md).

## License

[MIT](https://opensource.org/license/mit), see [LICENSE](LICENSE).
