import * as cdk from 'aws-cdk-lib';
import * as cw from 'aws-cdk-lib/aws-cloudwatch';
import * as cwActions from 'aws-cdk-lib/aws-cloudwatch-actions';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as kms from 'aws-cdk-lib/aws-kms';
import * as s3 from 'aws-cdk-lib/aws-s3';
import * as sns from 'aws-cdk-lib/aws-sns';
import * as sqs from 'aws-cdk-lib/aws-sqs';
import { Construct } from 'constructs';
import { NAMES, protectKey } from './names';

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

    // The key cannot be scheduled for deletion, disabled or re-policied, except by the CloudFormation execution role
    // (it needs this to deploy) and the break-glass role. See "Break-glass" in the README.
    protectKey(this.partition, this.account, this.region).forEach((st) => key.addToResourcePolicy(st));
    iam.PermissionsBoundary.of(this).apply(
      iam.ManagedPolicy.fromManagedPolicyName(this, 'Boundary', NAMES.boundary('source')),
    );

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

    // New-file events: S3 -> SQS. The ESC dispatcher Lambda reads its depth every minute (role esc-backup-dispatch-reader) and starts a Batch job.
    // The job drains the queue with the reader role.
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
      visibilityTimeout: cdk.Duration.minutes(15), // longer than the 15 minutes the Batch job asks for per message (copier.py VISIBILITY, extended while it copies)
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
    // A message that failed 5 times lands in the DLQ. The ESC topic cannot be used from here (another partition), so this
    // account has its own topic. Subscribe to it: see "Deploy it yourself" in the README.
    const alerts = new sns.Topic(this, 'Alerts', { topicName: 'esc-backup-src-alerts', enforceSSL: true });
    new cw.Alarm(this, 'DlqNotEmpty', {
      alarmName: 'esc-backup-dlq-not-empty',
      alarmDescription: 'A new-file event failed 5 times. The daily full scan still copies the file. Look at the Batch job logs.',
      metric: dlq.metricApproximateNumberOfMessagesVisible({ period: cdk.Duration.minutes(5), statistic: 'Maximum' }),
      threshold: 1,
      evaluationPeriods: 1,
      comparisonOperator: cw.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      treatMissingData: cw.TreatMissingData.NOT_BREACHING,
    }).addAlarmAction(new cwActions.SnsAction(alerts));
    new cdk.CfnOutput(this, 'AlertsTopicArn', { value: alerts.topicArn });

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

    // Each ESC role has its own commercial role. The Batch job role (copies) reads the bucket and the queue; the dispatcher
    // Lambda role only reads the queue depth.
    // shortcut: trust is on the token subject (the ESC role ARN). An ESC admin who recreates that role could assume the reader;
    // the token has no role unique id claim. Accepted as admin-equivalent, tighten with an ESC SCP in production.
    const webIdentity = (role: string) =>
      new iam.WebIdentityPrincipal(provider.oidcProviderArn, {
        StringEquals: {
          [`${escIssuerHost}:aud`]: NAMES.audience,
          [`${escIssuerHost}:sub`]: `arn:aws-eusc:iam::${dstAccount}:role/${role}`,
          [`${escIssuerHost}:source_region`]: dstRegion,
        },
      });
    const reader = new iam.Role(this, 'Reader', {
      roleName: NAMES.readerRole,
      description: 'Read-only on the source bucket, for the ESC Batch job role only',
      maxSessionDuration: cdk.Duration.hours(1),
      assumedBy: webIdentity(NAMES.jobRole),
    });
    const dispatchReader = new iam.Role(this, 'DispatchReader', {
      roleName: NAMES.dispatchReaderRole,
      description: 'Reads the queue depth only, for the ESC dispatcher Lambda role only',
      maxSessionDuration: cdk.Duration.hours(1),
      assumedBy: webIdentity(NAMES.copyRole),
    });
    dispatchReader.addToPolicy(
      new iam.PolicyStatement({ sid: 'QueueDepth', actions: ['sqs:GetQueueAttributes'], resources: [queue.queueArn] }),
    );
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
    new cdk.CfnOutput(this, 'DispatchReaderRoleArn', { value: dispatchReader.roleArn });
    new cdk.CfnOutput(this, 'ReaderRoleArn', { value: reader.roleArn });
  }
}
