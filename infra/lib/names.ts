import * as iam from 'aws-cdk-lib/aws-iam';

// Fixed names, so each stack can refer to the other account's resources without a cross-account reference.
export const NAMES = {
  project: 'esc-s3-backup',
  audience: 'esc-s3-backup',
  readerRole: 'esc-backup-reader', // commercial partition, assumed through web identity by the Batch job role (reads objects and the queue)
  dispatchReaderRole: 'esc-backup-dispatch-reader', // commercial partition, assumed by the dispatcher Lambda role: queue depth only
  breakGlassRole: 'esc-backup-break-glass', // both partitions, created by an admin by hand, never by CDK (see README)
  breakGlassPath: '/break-glass/', // the role lives under this path, so the stack roles (esc-backup-*) never match it
  breakGlassTag: { key: 'BreakGlass', value: 'esc-s3-backup' }, // the role must carry this tag to be exempt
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

/** ARN of the break-glass role: under a path, so a role named like it at the root of IAM is not exempt. */
export const breakGlassArn = (partition: string, account: string) =>
  `arn:${partition}:iam::${account}:role${NAMES.breakGlassPath}${NAMES.breakGlassRole}`;

/**
 * Two deny statements for the actions only the CloudFormation execution role and the break-glass role may do.
 * 1. Everyone else is denied. The role ARNs are plain strings, so the break-glass role need not exist yet.
 * 2. The break-glass role is denied too unless it carries the tag. Someone who only has iam:CreateRole (no iam:TagRole)
 *    cannot make a role that passes. An account admin still can: see "What an account admin can still do" in the README.
 */
export const lockedActions = (
  partition: string,
  account: string,
  region: string,
  sid: string,
  actions: string[],
  resources: string[],
): iam.PolicyStatement[] => [
  new iam.PolicyStatement({
    sid,
    effect: iam.Effect.DENY,
    principals: [new iam.AnyPrincipal()],
    actions,
    resources,
    conditions: {
      ArnNotLike: {
        'aws:PrincipalArn': [
          `arn:${partition}:iam::${account}:role/${NAMES.cfnExecRole(account, region)}`,
          breakGlassArn(partition, account),
        ],
      },
    },
  }),
  new iam.PolicyStatement({
    sid: `${sid}BreakGlassTag`,
    effect: iam.Effect.DENY,
    principals: [new iam.AnyPrincipal()],
    actions,
    resources,
    conditions: {
      ArnLike: { 'aws:PrincipalArn': breakGlassArn(partition, account) },
      StringNotEquals: { [`aws:PrincipalTag/${NAMES.breakGlassTag.key}`]: NAMES.breakGlassTag.value },
    },
  }),
];

/**
 * Key policy: nobody but the CloudFormation execution role and the break-glass role may schedule the key for deletion,
 * disable it or replace its policy.
 */
export const protectKey = (partition: string, account: string, region: string): iam.PolicyStatement[] =>
  lockedActions(partition, account, region, 'ProtectKey', ['kms:ScheduleKeyDeletion', 'kms:PutKeyPolicy', 'kms:DisableKey'], ['*']);
