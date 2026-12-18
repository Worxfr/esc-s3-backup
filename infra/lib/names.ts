import * as iam from 'aws-cdk-lib/aws-iam';

// Fixed names, so each stack can refer to the other account's resources without a cross-account reference.
export const NAMES = {
  project: 'esc-s3-backup',
  audience: 'esc-s3-backup',
  readerRole: 'esc-backup-reader', // commercial partition, assumed through web identity by the Batch job role (reads objects and the queue)
  dispatchReaderRole: 'esc-backup-dispatch-reader', // commercial partition, assumed by the dispatcher Lambda role: queue depth only
  breakGlassRole: 'esc-backup-break-glass', // both partitions, created by an admin by hand, never by CDK (see README)
  boundary: (side: 'source' | 'dest') => `esc-s3-backup-${side}-boundary`, // permissions boundary, created by scripts/setup-oidc.sh
  cfnExecRole: (account: string, region: string) => `cdk-escbkp-cfn-exec-role-${account}-${region}`, // from the escbkp bootstrap
  copyRole: 'esc-backup-copy', // ESC partition, the dispatcher Lambda execution role
  copyFunction: 'esc-backup-copy', // the dispatcher Lambda: it only starts Batch jobs
  jobRole: 'esc-backup-copy-job', // ESC partition, the Batch job role: it copies the objects
  jobDefinition: 'esc-backup-copy-job',
  jobQueue: 'esc-backup-queue', // AWS Batch job queue (ESC)
  queue: 'esc-backup-events', // commercial partition (SQS), S3 ObjectCreated notifications
  srcBucket: (account: string, region: string) => `esc-backup-src-${account}-${region}`,
  dstBucket: (account: string, region: string) => `esc-backup-dst-${account}-${region}-v2`,
};
export const queueUrl = (account: string, region: string) =>
  `https://sqs.${region}.amazonaws.com/${account}/${NAMES.queue}`;

/**
 * Key policy statement: nobody but the CloudFormation execution role and the break-glass role may schedule the key for
 * deletion, disable it or replace its policy. The role ARNs are plain strings, so the break-glass role need not exist yet.
 */
export const protectKey = (partition: string, account: string, region: string): iam.PolicyStatement =>
  new iam.PolicyStatement({
    sid: 'ProtectKey',
    effect: iam.Effect.DENY,
    principals: [new iam.AnyPrincipal()],
    actions: ['kms:ScheduleKeyDeletion', 'kms:PutKeyPolicy', 'kms:DisableKey'],
    resources: ['*'],
    conditions: {
      ArnNotLike: {
        'aws:PrincipalArn': [
          `arn:${partition}:iam::${account}:role/${NAMES.cfnExecRole(account, region)}`,
          `arn:${partition}:iam::${account}:role/${NAMES.breakGlassRole}`,
        ],
      },
    },
  });
