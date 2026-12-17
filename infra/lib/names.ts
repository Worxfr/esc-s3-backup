// Fixed names, so each stack can refer to the other account's resources without a cross-account reference.
export const NAMES = {
  project: 'esc-s3-backup',
  audience: 'esc-s3-backup',
  readerRole: 'esc-backup-reader', // commercial partition, assumed through web identity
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
