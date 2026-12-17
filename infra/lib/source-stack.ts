import * as cdk from 'aws-cdk-lib';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as kms from 'aws-cdk-lib/aws-kms';
import * as s3 from 'aws-cdk-lib/aws-s3';
import * as sqs from 'aws-cdk-lib/aws-sqs';
import { Construct } from 'constructs';
import { NAMES } from './names';

export interface SourceProps extends cdk.StackProps {
  dstAccount: string;
  dstRegion: string;
  escIssuerHost: string;
}

/** Commercial partition: the bucket to back up, and a read-only role the ESC function reaches by web identity. */
export class SourceStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props: SourceProps) {
    super(scope, id, props);
    const { dstAccount, dstRegion, escIssuerHost } = props;

    const key = new kms.Key(this, 'Key', {
      alias: 'alias/esc-backup-src',
      enableKeyRotation: true,
      description: 'Encrypts the source bucket of the ESC backup',
      removalPolicy: cdk.RemovalPolicy.RETAIN,
    });

    const logs = new s3.Bucket(this, 'AccessLogs', {
      encryption: s3.BucketEncryption.S3_MANAGED, // server access logging cannot write to a KMS bucket
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      enforceSSL: true,
      lifecycleRules: [{ expiration: cdk.Duration.days(365) }],
      removalPolicy: cdk.RemovalPolicy.RETAIN,
    });

    const bucket = new s3.Bucket(this, 'Source', {
      bucketName: NAMES.srcBucket(this.account, this.region),
      encryption: s3.BucketEncryption.KMS,
      encryptionKey: key,
      bucketKeyEnabled: true,
      versioned: true,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      enforceSSL: true,
      objectOwnership: s3.ObjectOwnership.BUCKET_OWNER_ENFORCED,
      serverAccessLogsBucket: logs,
      serverAccessLogsPrefix: 'source/',
      lifecycleRules: [
        { noncurrentVersionExpiration: cdk.Duration.days(90), abortIncompleteMultipartUploadAfter: cdk.Duration.days(7) },
      ],
      removalPolicy: cdk.RemovalPolicy.RETAIN,
    });

    // New-file events: S3 -> SQS. The ESC dispatcher Lambda reads its depth every minute and starts a Batch job that drains it, with the reader role.
    const dlq = new sqs.Queue(this, 'EventsDlq', {
      queueName: `${NAMES.queue}-dlq`,
      encryption: sqs.QueueEncryption.SQS_MANAGED,
      enforceSSL: true,
      retentionPeriod: cdk.Duration.days(14),
    });
    const queue = new sqs.Queue(this, 'Events', {
      queueName: NAMES.queue,
      encryption: sqs.QueueEncryption.SQS_MANAGED,
      enforceSSL: true,
      retentionPeriod: cdk.Duration.days(4),
      visibilityTimeout: cdk.Duration.minutes(15), // as long as the copy function may run
      deadLetterQueue: { queue: dlq, maxReceiveCount: 5 },
    });
    queue.addToResourcePolicy(
      new iam.PolicyStatement({
        sid: 'S3SendsEvents',
        principals: [new iam.ServicePrincipal('s3.amazonaws.com')],
        actions: ['sqs:SendMessage'],
        resources: [queue.queueArn],
        conditions: {
          // built from the fixed name: bucket.bucketArn would make the bucket and the queue policy wait for each other
          ArnEquals: { 'aws:SourceArn': `arn:${this.partition}:s3:::${NAMES.srcBucket(this.account, this.region)}` },
          StringEquals: { 'aws:SourceAccount': this.account },
        },
      }),
    );
    // Plain property instead of bucket.addEventNotification: that one adds a helper Lambda and IAM role.
    const cfnBucket = bucket.node.defaultChild as s3.CfnBucket;
    cfnBucket.notificationConfiguration = {
      queueConfigurations: [{ event: 's3:ObjectCreated:*', queue: queue.queueArn }],
    };
    cfnBucket.node.addDependency(queue.node.findChild('Policy'));

    // The ESC account's STS issues the token; this provider tells commercial IAM to trust that issuer.
    const provider = new iam.OidcProviderNative(this, 'EscIssuer', {
      url: `https://${escIssuerHost}`,
      clientIds: [NAMES.audience],
    });

    // Two ESC roles may assume the reader: the dispatcher Lambda (reads the queue depth) and the Batch job role (copies).
    const trustedSubs = [NAMES.copyRole, NAMES.jobRole].map((r) => `arn:aws-eusc:iam::${dstAccount}:role/${r}`);
    const reader = new iam.Role(this, 'Reader', {
      roleName: NAMES.readerRole,
      description: 'Read-only on the source bucket, for the ESC copy function only',
      maxSessionDuration: cdk.Duration.hours(1),
      assumedBy: new iam.WebIdentityPrincipal(provider.oidcProviderArn, {
        StringEquals: {
          [`${escIssuerHost}:aud`]: NAMES.audience,
          [`${escIssuerHost}:sub`]: trustedSubs,
          [`${escIssuerHost}:source_region`]: dstRegion,
        },
      }),
    });
    bucket.grantRead(reader); // s3:GetObject*, GetBucket*, List*, plus kms:Decrypt on the key
    reader.addToPolicy(
      new iam.PolicyStatement({
        sid: 'DenyWrites',
        effect: iam.Effect.DENY,
        actions: ['s3:Put*', 's3:Delete*', 's3:Replicate*', 's3:Restore*'],
        resources: [bucket.bucketArn, bucket.arnForObjects('*')],
      }),
    );

    // Queue access only: no send, no purge, no change of the queue. ChangeMessageVisibility keeps a message hidden during a long copy.
    reader.addToPolicy(
      new iam.PolicyStatement({
        sid: 'ReadEventQueue',
        actions: ['sqs:ReceiveMessage', 'sqs:DeleteMessage', 'sqs:ChangeMessageVisibility', 'sqs:GetQueueAttributes'],
        resources: [queue.queueArn],
      }),
    );

    new cdk.CfnOutput(this, 'SourceBucket', { value: bucket.bucketName });
    new cdk.CfnOutput(this, 'ReaderRoleArn', { value: reader.roleArn });
  }
}
