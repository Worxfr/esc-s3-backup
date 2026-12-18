# esc-s3-backup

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
- Alarms on failures.
- A cost estimate.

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

```
EventBridge -> dispatcher Lambda -> AWS Batch job queue -> Fargate job
Fargate job -> STS (ESC) GetWebIdentityToken -> STS (commercial) AssumeRoleWithWebIdentity
            -> read-only role -> SQS + s3 get (commercial) -> s3 put (ESC, KMS, Object Lock)
```

## Architecture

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
| ! | A Lambda error raises a CloudWatch alarm. A Batch job that ends `FAILED` raises an EventBridge rule. Both publish to the SNS topic `esc-backup-alerts`. |
| D | Deploy: GitHub Actions gets a short-lived token by OIDC and assumes the deploy role of each account. CDK (qualifier `escbkp`) deploys through CloudFormation. |

## How new files are found

- Queue job, started by the dispatcher when messages wait (the Lambda runs every minute): the job reads the queue, copies the objects named in the messages, then deletes the messages. It only works on what changed. A new file waits for the next dispatcher run (up to a minute) and the job start (about 30 s to 1 minute measured, in one test).
- Full job, daily at 02:00 UTC: the job lists the whole source bucket and copies what is missing. This is the safety net for a lost event or a message that went to the DLQ.
- Any size: the job copies in parts of 64 MiB or more, one part in memory at a time, nothing on disk. The source credentials are renewed before they expire, and the queue message is kept hidden while a long copy runs. If the object changes during the copy, the copy fails and is tried again. The job timeout is 12 hours.

| Stack | Account | Content |
|---|---|---|
| `EscBackupSource` | commercial | KMS-encrypted versioned bucket, access-logs bucket, SQS queue `esc-backup-events` with DLQ `esc-backup-events-dlq`, OIDC provider for the ESC issuer, read-only role `esc-backup-reader` |
| `EscBackupDest` | ESC | KMS bucket with Object Lock (governance, 30 d), access-logs bucket, dedicated VPC (public subnets), AWS Batch (Fargate compute environment, job queue `esc-backup-queue`, job definition `esc-backup-copy-job`, job role `esc-backup-copy-job`), dispatcher Lambda `esc-backup-copy`, rules `esc-backup-dispatch` (every minute) and `esc-backup-daily`, alarm + failed-job rule + SNS topic `esc-backup-alerts` |

Why not DataSync: it cannot read an S3 bucket of another partition without a long-term key.

## Security
- GitHub to AWS by OIDC only. The deploy roles trust one subject: the `production` environment of this repo. That environment needs a reviewer's approval and allows `main` only, so a push to `main` waits in GitHub until the owner approves it. Installs (`npm ci --ignore-scripts`, `pip --require-hashes`) run in the `test` job, which has no `id-token` permission. The deploy jobs only unpack its artifact.
- Own CDK bootstrap (qualifier `escbkp`) and own least-privilege CloudFormation execution policies. Shared roles are not touched.
- The CloudFormation execution role cannot make an admin role. It can create or change a role only if the role carries the permissions boundary `esc-s3-backup-<side>-boundary` (made by `scripts/setup-oidc.sh`). The boundary denies `iam:*`, and on the ESC side it denies deletes and Object Lock changes. CDK puts the boundary on every role. KMS, EC2 and Batch rights of that role are limited by the `Project` tag or the `esc-backup-*` name, and `iam:PassRole` is limited by `iam:PassedToService`.
- The reader role `esc-backup-reader` trusts only the ESC job role (`sub`), one audience and one source region. It is read-only, with an explicit deny on writes. The dispatcher Lambda role has its own commercial role, `esc-backup-dispatch-reader`, which can only read the queue depth. The trust is on the role ARN in the token `sub`: an ESC admin who recreates the job role could assume the reader. The token has no role id claim, so this is accepted here. Use an ESC service control policy in production.
- Only the job role writes the backup bucket. It only adds copies. An explicit deny blocks deletes, lock changes, retention changes and legal holds. The Lambda role cannot write any object.
- Object Lock stays in governance mode (30 days), so the demo can be cleaned up. The bucket policy denies `s3:BypassGovernanceRetention`, `s3:PutObjectRetention` and `s3:PutObjectLegalHold` to everyone except the break-glass role. The KMS key policies (backup key, log key, source key) deny `kms:ScheduleKeyDeletion`, `kms:PutKeyPolicy` and `kms:DisableKey` to everyone except the CloudFormation execution role and the break-glass role. See Break-glass below.
- Logs: the log groups are KMS-encrypted. The ESC VPC has an S3 gateway endpoint and flow logs (30 days, encrypted). The default security group has no rules. The container has a read-only root file system, and its base image is pinned by digest.
- Network: the job runs in public subnets of its own VPC, with a public IPv4 address. There is no NAT gateway, because it costs money all day. The security group has no inbound rule and allows outbound 443 only. The trade-off: a public address per running job (billed per hour). Only S3 has a private path (the gateway endpoint). The public address stays for now. For production, use private subnets with interface endpoints (ECR, logs, STS, Batch) and restrict the egress.
- Buckets: KMS, versioning, public access blocked, TLS only, access logs. Actions are pinned by SHA.

## Break-glass

One IAM role name, `esc-backup-break-glass`, is exempt from the lock and key protections above. The code never creates it, so nobody can use it by default. To use it, an admin of the account creates a role with that exact name (for example with a trust to a named person, an MFA condition and a short session), does the one thing needed (for example `s3:PutObjectRetention` on an object, or `kms:ScheduleKeyDeletion` to remove the demo), then deletes the role. Do this on the side that needs it (commercial for the source key, ESC for the backup bucket and keys). The policies match the role only by its ARN, so it works even though it does not exist while idle. Every use shows in CloudTrail. Normal changes to the keys go through the deploy, because the CloudFormation execution role is exempt too.

## Setup (once, by an admin)

1. Enable outbound federation in the ESC account: `aws iam enable-outbound-web-identity-federation`.
2. Run `SIDE=source PROFILE=my-commercial-admin ./scripts/setup-oidc.sh` and `SIDE=dest PROFILE=my-esc-admin ./scripts/setup-oidc.sh` (`PROFILE` is your AWS CLI admin profile for that side. It is required.).
3. Set the repo secret `ESC_ISSUER_HOST` by hand (`gh secret set ESC_ISSUER_HOST`) (the issuer host of your ESC account). The script in step 2 sets the other values (`SRC_*`, `DST_*`: account id and role ARN as secrets, region as a variable) for its side, so run it for both sides.
4. Create the GitHub environment `production` (required reviewer, deployment branch `main` only). `setup-oidc.sh` trusts only that environment, so re-run it for both sides after you change the subject.
5. Push to `main`, then approve the deployment in GitHub. The deploy builds the job image (Docker, ARM64 through QEMU on the runner) and publishes it to the project's own ECR repository from the `escbkp` bootstrap.

## Cost estimate

Prices read on 2026-12-17. Estimate only, not a quote. Taxes are not included. Free tiers are not applied.

- ESC prices are in EUR, as published for "AWS European Sovereign Cloud (Germany)". They are higher than the commercial ones for some items.
- Commercial prices (Frankfurt, `eu-central-1`) are published in USD. They are converted at 1 EUR = 1.0711 USD (ECB reference rate, 2026-12-17).
- STS calls are free. EventBridge scheduled rules are free (the ESC price list shows EUR 0 for the first 14 million scheduled invocations a month).
- Data transfer into the ESC is free. The data that leaves the commercial partition is billed as data transfer out to the internet.

### Cost drivers

| Driver | Where | Formula | Unit price | Source |
|---|---|---|---|---|
| S3 storage (source, with noncurrent versions for 90 d) | commercial | GB-month x price | USD 0.0245 per GB-month (EUR 0.02287) | [S3 pricing](https://aws.amazon.com/s3/pricing/) |
| S3 storage (backup, all versions, no expiry) | ESC | GB-month x price | EUR 0.0241780 per GB-month | [ESC S3 pricing](https://www.aws.eu/s3/pricing/) |
| S3 requests, source: 1 HEAD + 1 GET per changed object, LIST in the daily scan | commercial | requests x price | GET USD 0.43 per million. LIST USD 5.40 per million | [S3 pricing](https://aws.amazon.com/s3/pricing/) |
| S3 requests, backup: 1 PUT per changed object, 1 HEAD per changed object and 1 HEAD per object in the daily scan | ESC | requests x price | PUT EUR 5.329 per million. HEAD EUR 0.4243 per million | [ESC S3 pricing](https://www.aws.eu/s3/pricing/) |
| Data transfer out of the commercial bucket | commercial | GB changed x price | USD 0.09 per GB (EUR 0.0840). The first 100 GB a month are free for the account (not applied) | [S3 pricing, data transfer](https://aws.amazon.com/s3/pricing/) |
| Data transfer in | ESC | GB x price | EUR 0 | [ESC S3 pricing](https://www.aws.eu/s3/pricing/) |
| Dispatcher Lambda duration (arm64, 256 MB = 0.25 GB) | ESC | GB-seconds x price | EUR 0.0000131582 per GB-second | [ESC Lambda pricing](https://www.aws.eu/lambda/pricing/) |
| Dispatcher Lambda requests | ESC | invocations x price | EUR 0.1974 per million | [ESC Lambda pricing](https://www.aws.eu/lambda/pricing/) |
| Fargate vCPU (ARM64, Linux) | ESC | vCPU-seconds x price | EUR 0.00001021 per vCPU-second (EUR 0.036756 per vCPU-hour) | [ESC Fargate pricing](https://www.aws.eu/fargate/pricing/) |
| Fargate memory (ARM64, Linux) | ESC | GB-seconds x price | EUR 0.00000112 per GB-second (EUR 0.004032 per GB-hour) | same |
| Public IPv4 address of a running job | ESC | hours x price | EUR 0.004934 per hour | [ESC VPC pricing](https://www.aws.eu/vpc/pricing/) |
| AWS Batch, VPC without NAT gateway, ECR image (a few MB) | ESC | none | no charge for Batch itself. No NAT gateway, no idle address. Image storage is not priced here | |
| KMS keys (one per side) | both | keys x price | USD 1.00 (EUR 0.93) commercial. EUR 1.00 ESC per month | [KMS pricing](https://aws.amazon.com/kms/pricing/), [ESC KMS pricing](https://www.aws.eu/kms/pricing/) |
| KMS requests | both | requests x price | USD 0.03 per 10,000 commercial. EUR 0.03 per 10,000 ESC | same |
| SQS requests (queue and DLQ, standard): 1 send, 1 receive, 1 delete per message, one empty receive per job, and a queue-depth read every minute | commercial | requests x price | USD 0.40 per million (first tier) | [SQS pricing](https://aws.amazon.com/sqs/pricing/) |
| CloudWatch Logs ingestion | ESC | GB x price | EUR 0.6217 per GB | [ESC CloudWatch pricing](https://www.aws.eu/cloudwatch/pricing/) |
| CloudWatch Logs storage (retention 1 year) | ESC | GB-month x price | EUR 0.0320 per GB-month | same |
| CloudWatch alarm (1 standard alarm) | ESC | EUR per alarm-month | EUR 0.0987 | same |
| SNS email notifications | ESC | emails x price | EUR 19.74 per million. The alarm sends none in a normal month | [ESC SNS pricing](https://www.aws.eu/sns/pricing/) |
| EventBridge scheduled rules (2 rules) and the failed-job rule | ESC | invocations x price | EUR 0 | [ESC EventBridge pricing](https://www.aws.eu/eventbridge/pricing/) |
| Access-log buckets (365 d) | both | GB-month x S3 Standard price | as the S3 storage lines | as the S3 lines |

Price file dates: S3 commercial 2026-12-14, S3 ESC 2026-11-19, Lambda ESC 2026-10-13, CloudWatch ESC 2026-09-22, KMS, EventBridge and SNS ESC 2026-09-11, SQS commercial 2026-12-10, Fargate and VPC ESC 2026-12-17. The Fargate price page shows its prices in the examples: the ARM memory price EUR 0.00000112 is the one in the text. The example calculation next to it uses another number (0.0000009889), so check the page before you rely on this.

### Fixed floor: an empty bucket

The EventBridge rule starts the dispatcher Lambda every minute: 60 x 24 x 30 = 43,200 invocations a month, even when the queue is empty. Each run gets the STS credentials and reads the queue depth. We assume 1 s per run at 256 MB. No Batch job runs while the queue is empty, except the daily full job. For the floor we assume 120 s for it (image pull, start, the chain, an empty list).

| Item | Calculation | EUR per month |
|---|---|---|
| Dispatcher Lambda duration | 43,200 x 1 s x 0.25 GB = 10,800 GB-s x 0.0000131582 | 0.14 |
| Dispatcher Lambda requests | 43,200 x 0.1974 per million | 0.01 |
| Daily full job (empty bucket) | 30 x 120 s x EUR 0.0000138206 per job-second (1 vCPU + 2 GB + 1 IPv4) | 0.05 |
| KMS keys | 0.93 + 1.00 | 1.93 |
| SQS | 43,200 queue-depth requests x USD 0.40 per million | 0.02 |
| CloudWatch | 1 alarm + about 0.04 GB of logs | 0.12 |
| Storage, transfer, SNS, EventBridge, VPC, Batch | empty bucket, no alarm | 0.00 |
| **Floor** | | **about 2.27** |

The job second price is EUR 0.00001021 (vCPU) + 2 x 0.00000112 (GB) + 0.004934 / 3600 (public IPv4) = EUR 0.0000138206, so EUR 0.0497 per job-hour. Fargate bills per second, with a minimum of one minute: one job costs at least EUR 0.00083.

The floor was about EUR 8.34 when the Lambda did the copy. The one-minute rule now costs about EUR 0.15 instead of EUR 6.26, because the Lambda no longer waits on the queue.

### Three scenarios (per month)

Assumptions:
- Average object size is 1 MB. "New objects per day" are new keys. They add 3 GB, 30 GB and 300 GB a month.
- 10 % of the stored objects are overwritten each month. Each overwrite keeps a noncurrent version for 90 d at the source (about 3 months of them are stored) and creates a new version in the ESC.
- The initial copy is done. The ESC bucket has no expiry rule in this code, so every version stays. The Object Lock 30 d only blocks deletes. The "ESC storage" line is for month 1. It grows by the changed data each month.
- A queue job runs 120 s (image pull, start, chain, the last empty poll of 10 s) plus 1 s per copied object. We assume that no two files arrive close together, so each file starts its own job: job-seconds a day = new objects a day x 121. A job cannot run more than 86,400 s a day (one queue job at a time), so that is the cap. Measured once on 2026-12-17 in the ESC: a queue job for one empty file took 64 s from submit to end (34 s running), and a full job on a 3-object bucket took 61 s. So 120 s is a cautious assumption. Check it on your account.
- The daily full job sends one HEAD to the ESC per object, 15 ms each, plus 120 s. It has no object limit of its own: the 12 hour job timeout allows about 2.8 million objects at that speed.
- KMS: 1 request per object read and 1 per object written (no Bucket Key saving assumed). SQS: 1 send, 1 receive and 1 delete per message, one empty receive per message as an upper bound, and 43,200 queue-depth reads. Logs: 1 KB per invocation. Access logs: 0.4 KB per request, 12 months kept.

| | 10 GB, 100 new/day | 100 GB, 1,000 new/day | 1 TB, 10,000 new/day |
|---|---|---|---|
| Changed data per month (new + overwritten) | 3.9 GB, 4,024 objects | 39.3 GB, 40,240 objects | 395 GB, 404,857 objects |
| Storage, commercial (Frankfurt) | €0.33 | €3.31 | €33.80 |
| Storage, ESC (month 1) | €0.29 | €2.89 | €29.54 |
| Data transfer out, commercial | €0.33 | €3.30 | €33.22 |
| S3 requests (both sides) | €0.20 | €0.96 | €3.35 |
| Dispatcher Lambda (floor part: €0.15) | €0.15 | €0.15 | €0.15 |
| Queue jobs on Fargate (job-seconds a day: 12,100 / 86,400 / 86,400) | €5.02 | €35.82 | €35.82 |
| Daily full job (10,000 / 100,000 / 1,000,000 objects) | €0.11 | €0.67 | €6.27 |
| KMS (floor part: €1.93) | €1.96 | €2.17 | €4.28 |
| SQS | €0.02 | €0.06 | €0.46 |
| CloudWatch | €0.14 | €0.14 | €0.14 |
| SNS | €0.00 | €0.00 | €0.00 |
| Access-log buckets | €0.05 | €0.20 | €0.35 |
| **Total per month** | **€8.60** | **€49.68** | **€147.39** |
| Same total at month 12 (ESC storage grows) | €9.65 | €60.13 | €252.54 |
| One-off initial copy (transfer + requests + 1 s of Fargate per object) | €1.07 | €10.65 | €108.70 |

Reading the table:
- At 100 new files a day the jobs are the largest item (about 58 %). The fixed floor is about EUR 2.27.
- From about 700 new files a day, a queue job is running all day. Then the Fargate line stays at EUR 35.82 a month (1 vCPU, 2 GB, one public IPv4 address, 30 days). Fewer, larger copies cost less per object.
- At 1 TB the data transfer out, the storage on both sides and the daily scan matter most.
- The 100 GB of free transfer a month is not applied. With it, the 100 GB and 1 TB cases are cheaper by up to EUR 8.40.
- A very large copy costs Fargate time only: for example a 100 GB object at 100 MB/s runs about 17 minutes, about EUR 0.02 (17 x 60 s x EUR 0.0000138206). The speed is an assumption, not a measurement.
- Charges that are not in the model: user traffic on the source bucket, source versions of the data other than overwrites, ECR image storage, a retried job (each attempt is billed), and KMS key rotation fees.

## Optimising the cost with S3 storage classes

Storage classes can be tuned on both sides. This task is documentation only: no lifecycle rule or code change is added.

| Class | Storage per GB-month, commercial Frankfurt | Storage per GB-month, ESC | Minimum duration | Retrieval fee, commercial / ESC | Best for |
|---|---|---|---|---|---|
| S3 Standard | USD 0.0245 (EUR 0.0229) | EUR 0.0241780 | none | none | hot data |
| S3 Intelligent-Tiering (frequent / infrequent / archive instant) | USD 0.0245 / 0.0135 / 0.0050 | EUR 0.0241780 / 0.0133226 / 0.0049343 | none | none. Monitoring fee per object (USD 0.0000025 / EUR 0.0000021) | unknown access pattern |
| S3 Standard-IA | USD 0.0135 (EUR 0.0126) | EUR 0.0133226 | 30 d | USD 0.01 / EUR 0.0085814 per GB | cold data that is still read now and then |
| S3 Glacier Instant Retrieval | USD 0.0050 (EUR 0.0047) | EUR 0.0049343 | 90 d | USD 0.03 / EUR 0.0257441 per GB | cold data, millisecond reads |
| S3 Glacier Flexible Retrieval | USD 0.00405 (EUR 0.0038) | EUR 0.0039968 | 90 d | restore: USD 0.012 / EUR 0.0118423 per GB standard, bulk free | backups, restore within hours |
| S3 Glacier Deep Archive | USD 0.0018 (EUR 0.0017) | EUR 0.0017763 | 180 d | restore: USD 0.024 / EUR 0.0236846 per GB standard, bulk USD 0.005 / EUR 0.0049343 | long retention, restore within a day |

Sources: [S3 pricing](https://aws.amazon.com/s3/pricing/) and [ESC S3 pricing](https://www.aws.eu/s3/pricing/), read on 2026-12-17. The ESC S3 pricing page lists all of these classes (and One Zone-IA) for the ESC (Germany) Region. I did not test them on a live ESC bucket, so test the class you pick before you rely on it. Glacier Flexible Retrieval and Deep Archive add 40 KB of metadata per object (8 KB billed at Standard price).

### Commercial source bucket

- Move cold data with a lifecycle rule to Intelligent-Tiering, Standard-IA or Glacier Instant Retrieval. The 90 d expiry of noncurrent versions already exists.
- The copy job reads an object once, right after it is created (queue job). The daily scan only lists keys and reads an object only when the backup lacks it. So retrieval fees on IA and Glacier Instant Retrieval apply only if a cold object has to be copied again (a lost event). Minimum duration and the 128 KB minimum billable size apply too.
- Limit: objects in Glacier Flexible Retrieval or Deep Archive must be restored before they can be read. The job does not restore them. A `GetObject` on such an object fails with `InvalidObjectState`, so the copy fails. In a queue job the message returns to the queue and ends in the DLQ after 5 tries. In the daily scan the object is reported as failed, and the job ends with an error. Do not move data to these two classes at the source, unless it is already in the backup.
- Saving, computed with the table: if 70 % of the data is cold and moves to Standard-IA, the commercial storage line falls by about 14 % (net of the transition fee). With Glacier Instant Retrieval it falls by about 23 %. That is EUR 0.05, EUR 0.46 and EUR 4.7 a month in the three scenarios (Standard-IA), so it is small next to the transfer and the floor.

### ESC backup bucket

The backup is written once and rarely read, so it fits a cold class. The job only sends HEAD requests to this bucket for objects it skips. HEAD works on archived objects without a restore.

- Two ways: a lifecycle rule (transition fee per object, objects first sit in Standard), or `StorageClass` in the `put_object` and `create_multipart_upload` calls of `infra/fargate/copier.py` (no transition fee, the object is cold from the first byte). Both need a change that this task does not make.
- Object Lock and lifecycle: transitions to other classes are allowed on locked objects. An expiry rule cannot delete an object before its 30 d governance retention ends. The minimum durations (IA 30 d, Glacier Instant Retrieval and Flexible 90 d, Deep Archive 180 d) are billed on early delete or transition.
- Watch the HEAD price. On Glacier Instant Retrieval a HEAD costs EUR 8.58 per million, 20 times Standard (EUR 0.42). The daily scan sends one HEAD per object, so this class can cost more than Standard for a small bucket. Standard-IA costs EUR 0.86 per million. Flexible and Deep Archive keep the Standard price for HEAD.
- A restore from Flexible or Deep Archive takes hours and is billed (table above). Test a full restore first.

Monthly ESC cost for storage, PUT and HEAD, computed with the assumptions above:

| ESC class | 10 GB case, month 12 | 100 GB case, month 12 | 1 TB case, month 12 | 1 TB case, month 1 |
|---|---|---|---|---|
| S3 Standard | €1.53 | €14.26 | €137.71 | €32.55 |
| Standard-IA | €1.11 (-27 %) | €9.12 (-36 %) | €79.43 (-42 %) | €21.49 (-34 %) |
| Glacier Instant Retrieval | €3.78 (+148 %) | €17.66 (+24 %) | €51.81 (-62 %) | €30.35 (-7 %) |
| Glacier Flexible Retrieval | €0.53 (-65 %) | €4.34 (-70 %) | €37.51 (-73 %) | €20.13 (-38 %) |
| Glacier Deep Archive | €0.51 (-67 %) | €4.07 (-72 %) | €34.73 (-75 %) | €27.00 (-17 %) |

Recommendation per scenario (writing directly in the cold class):

| Scenario | Recommendation | Estimated saving on the ESC lines |
|---|---|---|
| 10 GB, 100 new/day | Keep Standard. The saving is about EUR 1 a month at month 12. If you want one, use Standard-IA. | up to 27 % (Standard-IA) |
| 100 GB, 1,000 new/day | Glacier Flexible Retrieval | about 70 % at month 12 (EUR 14.26 to 4.34) |
| 1 TB, 10,000 new/day | Glacier Flexible Retrieval. Deep Archive is 2 points better at month 12 but worse in month 1 (PUT price) and has a 180 d minimum and a longer restore. | about 38 % in month 1, about 73 % at month 12 |

These savings apply to the ESC storage, PUT and HEAD lines only, not to the total of the first table.

*These figures are an estimate based on the public AWS prices read on 2026-12-17. Check the pricing pages and the AWS Pricing Calculator before you decide.*

## Credits

The diagram uses icons from the [AWS Architecture Icons](https://aws.amazon.com/architecture/icons/). The icons, and the AWS service names and logos, are trademarks or copyrighted material of Amazon.com, Inc. or its affiliates. They are used here only to describe AWS services. This project is not affiliated with, endorsed by or sponsored by AWS. The icons are not covered by this project's MIT license. See [`docs/icons/NOTICE.md`](docs/icons/NOTICE.md).

## License

[MIT](https://opensource.org/license/mit), see [LICENSE](LICENSE).
