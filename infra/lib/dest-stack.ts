import * as path from 'path';
import * as cdk from 'aws-cdk-lib';
import * as batch from 'aws-cdk-lib/aws-batch';
import * as cw from 'aws-cdk-lib/aws-cloudwatch';
import * as cwActions from 'aws-cdk-lib/aws-cloudwatch-actions';
import * as ec2 from 'aws-cdk-lib/aws-ec2';
import * as ecrAssets from 'aws-cdk-lib/aws-ecr-assets';
import * as ecs from 'aws-cdk-lib/aws-ecs';
import * as events from 'aws-cdk-lib/aws-events';
import * as targets from 'aws-cdk-lib/aws-events-targets';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as kms from 'aws-cdk-lib/aws-kms';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as s3 from 'aws-cdk-lib/aws-s3';
import * as sns from 'aws-cdk-lib/aws-sns';
import { Construct } from 'constructs';
import { NAMES, lockedActions, protectKey, queueUrl } from './names';

export interface DestProps extends cdk.StackProps {
  srcAccount: string;
  srcRegion: string;
}

/** ESC partition: the backup bucket, the AWS Batch (Fargate) copy jobs and the Lambda that dispatches them. */
export class DestStack extends cdk.Stack {
  // Fixed zone names: the default getter asks the account (a context lookup that CI synth with placeholder ids cannot do).
  // shortcut: assumes the Region has zones a and b, true for eusc-de-east-1. Change it for another Region.
  get availabilityZones(): string[] {
    return [`${this.region}a`, `${this.region}b`];
  }

  constructor(scope: Construct, id: string, props: DestProps) {
    super(scope, id, props);
    const { srcAccount, srcRegion } = props;

    const key = new kms.Key(this, 'Key', {
      alias: 'alias/esc-backup-dst',
      enableKeyRotation: true,
      description: 'Encrypts the ESC backup bucket',
      removalPolicy: cdk.RemovalPolicy.RETAIN,
    });

    // Nobody but the CloudFormation execution role and the break-glass role may schedule this key for deletion, disable it
    // or replace its policy. See "Break-glass" in the README.
    protectKey(this.partition, this.account, this.region).forEach((st) => key.addToResourcePolicy(st));
    // A second key for the log groups, so the CloudWatch Logs service never gets access to the backup key.
    const logKey = new kms.Key(this, 'LogKey', {
      alias: 'alias/esc-backup-logs',
      enableKeyRotation: true,
      description: 'Encrypts the log groups of the ESC backup',
      removalPolicy: cdk.RemovalPolicy.RETAIN,
    });
    protectKey(this.partition, this.account, this.region).forEach((st) => logKey.addToResourcePolicy(st));
    // CloudWatch Logs encrypts with the key on behalf of this account's log groups only. A LogGroup with encryptionKey
    // does not add this grant, and without it the log group update fails ("KMS key ... not allowed").
    logKey.addToResourcePolicy(
      new iam.PolicyStatement({
        sid: 'CloudWatchLogsUse',
        principals: [new iam.ServicePrincipal(`logs.${this.region}.amazonaws.com`)],
        actions: ['kms:Encrypt*', 'kms:Decrypt*', 'kms:ReEncrypt*', 'kms:GenerateDataKey*', 'kms:Describe*'],
        resources: ['*'],
        conditions: {
          ArnLike: {
            'kms:EncryptionContext:aws:logs:arn': `arn:${this.partition}:logs:${this.region}:${this.account}:log-group:*`,
          },
        },
      }),
    );
    // Every role this stack creates carries the boundary (created by scripts/setup-oidc.sh): no role of this stack can ever
    // gain IAM, Organizations or Object Lock bypass rights, whatever its policy says.
    iam.PermissionsBoundary.of(this).apply(iam.ManagedPolicy.fromManagedPolicyName(this, 'Boundary', NAMES.boundary('dest')));

    const accessLogs = new s3.Bucket(this, 'AccessLogs', {
      encryption: s3.BucketEncryption.S3_MANAGED,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      enforceSSL: true,
      lifecycleRules: [{ expiration: cdk.Duration.days(365) }],
      removalPolicy: cdk.RemovalPolicy.RETAIN,
    });

    // Object Lock (governance, 30 days): a copy cannot be deleted or overwritten in place during that time.
    const backup = new s3.Bucket(this, 'Backup', {
      bucketName: NAMES.dstBucket(this.account, this.region),
      encryption: s3.BucketEncryption.KMS,
      encryptionKey: key,
      bucketKeyEnabled: true,
      versioned: true,
      objectLockEnabled: true,
      objectLockDefaultRetention: s3.ObjectLockRetention.governance(cdk.Duration.days(30)),
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      enforceSSL: true,
      objectOwnership: s3.ObjectOwnership.BUCKET_OWNER_ENFORCED,
      serverAccessLogsBucket: accessLogs,
      serverAccessLogsPrefix: 'backup/',
      lifecycleRules: [{ abortIncompleteMultipartUploadAfter: cdk.Duration.days(7) }],
      removalPolicy: cdk.RemovalPolicy.RETAIN,
    });

    // Governance mode stays (compliance mode would block cleaning up the demo). Only the CloudFormation execution role and
    // the break-glass role may shorten or bypass the lock, change retention, place a legal hold, or change the bucket policy
    // (without that last rule, an admin could remove these denies first).
    lockedActions(this.partition, this.account, this.region, 'OnlyBreakGlassTouchesTheLock', [
      's3:BypassGovernanceRetention', 's3:PutObjectRetention', 's3:PutObjectLegalHold',
    ], [backup.arnForObjects('*')]).forEach((st) => backup.addToResourcePolicy(st));
    lockedActions(this.partition, this.account, this.region, 'OnlyBreakGlassTouchesThePolicy', [
      's3:PutBucketPolicy', 's3:DeleteBucketPolicy', 's3:PutBucketObjectLockConfiguration',
    ], [backup.bucketArn]).forEach((st) => backup.addToResourcePolicy(st));
    // Deleting the stack must keep the bucket policy: it holds the lock denies and the TLS-only rule of the retained bucket.
    backup.policy?.applyRemovalPolicy(cdk.RemovalPolicy.RETAIN);

    const stsToken = (r: iam.Role) =>
      r.addToPolicy(
        new iam.PolicyStatement({
          sid: 'TokenForTheCommercialRoleOnly',
          actions: ['sts:GetWebIdentityToken'],
          resources: ['*'],
          conditions: {
            'ForAllValues:StringEquals': { 'sts:IdentityTokenAudience': [NAMES.audience] },
            Null: { 'sts:IdentityTokenAudience': 'false' }, // ForAllValues is also true when the key is absent
            NumericLessThanEquals: { 'sts:DurationSeconds': 300 },
            StringEquals: { 'sts:SigningAlgorithm': 'ES384' },
          },
        }),
      );

    // ---- The Batch job: copies the objects. The only identity that writes the backup bucket. ----
    const jobRole = new iam.Role(this, 'JobRole', {
      roleName: NAMES.jobRole,
      assumedBy: new iam.ServicePrincipal('ecs-tasks.amazonaws.com'),
      description: 'ESC backup Batch job: writes the backup bucket, asks STS for a token to read the commercial bucket',
    });
    stsToken(jobRole);
    backup.grantReadWrite(jobRole); // plus kms encrypt/decrypt on the key
    // The job only adds copies. It never deletes, and it cannot change the lock.
    jobRole.addToPolicy(
      new iam.PolicyStatement({
        sid: 'NoDelete',
        effect: iam.Effect.DENY,
        actions: [
          's3:DeleteObject*',
          's3:PutBucketObjectLockConfiguration',
          's3:BypassGovernanceRetention',
          's3:PutObjectRetention',
          's3:PutObjectLegalHold',
          's3:PutBucket*',
        ],
        resources: [backup.bucketArn, backup.arnForObjects('*')],
      }),
    );

    // Public subnets, no NAT gateway (it costs money all day). The job gets a public IPv4 address, the security group
    // has no inbound rule and allows outbound 443 only. Trade-off: a public address per running job (billed per hour).
    const vpc = new ec2.Vpc(this, 'Vpc', {
      ipAddresses: ec2.IpAddresses.cidr('10.77.0.0/24'),
      maxAzs: 2,
      natGateways: 0,
      subnetConfiguration: [{ name: 'public', subnetType: ec2.SubnetType.PUBLIC, cidrMask: 26 }],
      restrictDefaultSecurityGroup: true, // removes every rule of the default security group (a small custom resource does it)
    });
    const jobSg = new ec2.SecurityGroup(this, 'JobSg', {
      vpc,
      description: 'Backup job: no inbound, outbound 443 only',
      allowAllOutbound: false,
    });
    jobSg.addEgressRule(ec2.Peer.anyIpv4(), ec2.Port.tcp(443), 'HTTPS to STS, SQS, S3, KMS, ECR and logs');

    // Free S3 gateway endpoint: S3 traffic of the jobs stays on the AWS network.
    vpc.addGatewayEndpoint('S3', { service: ec2.GatewayVpcEndpointAwsService.S3 });
    // Flow logs: who talked to what, kept 30 days, encrypted.
    const flowLogs = new logs.LogGroup(this, 'FlowLogs', {
      logGroupName: '/aws/vpc/esc-backup-flow',
      retention: logs.RetentionDays.ONE_MONTH,
      encryptionKey: logKey,
      removalPolicy: cdk.RemovalPolicy.RETAIN,
    });
    vpc.addFlowLog('Flow', { destination: ec2.FlowLogDestination.toCloudWatchLogs(flowLogs), trafficType: ec2.FlowLogTrafficType.ALL });

    const jobLogs = new logs.LogGroup(this, 'JobLogs', {
      encryptionKey: logKey,
      retention: logs.RetentionDays.ONE_YEAR,
      removalPolicy: cdk.RemovalPolicy.RETAIN,
    });
    const container = new batch.EcsFargateContainerDefinition(this, 'JobContainer', {
      image: ecs.ContainerImage.fromAsset(path.join(__dirname, '..', 'fargate'), {
        platform: ecrAssets.Platform.LINUX_ARM64,
      }),
      cpu: 1,
      memory: cdk.Size.gibibytes(2),
      assignPublicIp: true,
      readonlyRootFilesystem: true,
      jobRole,
      logging: ecs.LogDriver.awsLogs({ streamPrefix: 'job', logGroup: jobLogs }),
      environment: {
        MODE: 'queue', // the dispatcher overrides it per job
        SRC_BUCKET: NAMES.srcBucket(srcAccount, srcRegion),
        SRC_REGION: srcRegion,
        SRC_ROLE_ARN: `arn:aws:iam::${srcAccount}:role/${NAMES.readerRole}`,
        DST_BUCKET: backup.bucketName,
        DST_KMS_KEY_ARN: key.keyArn,
        AUDIENCE: NAMES.audience,
        QUEUE_URL: queueUrl(srcAccount, srcRegion),
      },
    });
    const jobDef = new batch.EcsJobDefinition(this, 'JobDef', {
      jobDefinitionName: NAMES.jobDefinition,
      container,
      timeout: cdk.Duration.hours(12),
      retryAttempts: 3,
      retryStrategies: [batch.RetryStrategy.of(batch.Action.RETRY, batch.Reason.NON_ZERO_EXIT_CODE)],
    });
    // The L2 construct has no CPU architecture option: ARM64 (Graviton) is cheaper per vCPU-hour.
    (jobDef.node.defaultChild as batch.CfnJobDefinition).addPropertyOverride('ContainerProperties.RuntimePlatform', {
      CpuArchitecture: 'ARM64',
      OperatingSystemFamily: 'LINUX',
    });

    const computeEnv = new batch.FargateComputeEnvironment(this, 'JobEnv', {
      computeEnvironmentName: 'esc-backup-env',
      vpc,
      vpcSubnets: { subnetType: ec2.SubnetType.PUBLIC },
      securityGroups: [jobSg],
      maxvCpus: 4, // at most four 1-vCPU jobs at once
    });
    const jobQueue = new batch.JobQueue(this, 'JobQueue', { jobQueueName: NAMES.jobQueue, priority: 1 });
    jobQueue.addComputeEnvironment(computeEnv, 1);

    // ---- The dispatcher Lambda: reads the commercial queue depth and submits Batch jobs. It copies nothing. ----
    const role = new iam.Role(this, 'CopyRole', {
      roleName: NAMES.copyRole,
      assumedBy: new iam.ServicePrincipal('lambda.amazonaws.com'),
      description: 'ESC backup dispatcher: asks STS for a token to read the queue depth, submits Batch jobs',
    });
    stsToken(role);
    role.addToPolicy(
      new iam.PolicyStatement({
        sid: 'SubmitCopyJobs',
        actions: ['batch:SubmitJob'],
        resources: [
          jobQueue.jobQueueArn,
          `arn:${this.partition}:batch:${this.region}:${this.account}:job-definition/${NAMES.jobDefinition}`,
          `arn:${this.partition}:batch:${this.region}:${this.account}:job-definition/${NAMES.jobDefinition}:*`,
        ],
      }),
    );
    // ListJobs has no resource-level permission.
    role.addToPolicy(new iam.PolicyStatement({ sid: 'ListJobs', actions: ['batch:ListJobs'], resources: ['*'] }));

    const logGroup = new logs.LogGroup(this, 'Logs', {
      encryptionKey: logKey,
      retention: logs.RetentionDays.ONE_YEAR,
      removalPolicy: cdk.RemovalPolicy.RETAIN,
    });
    logGroup.grantWrite(role); // a custom role gets no basic-execution policy: without this the function logs nothing
    const fn = new lambda.Function(this, 'Copy', {
      functionName: NAMES.copyFunction,
      runtime: lambda.Runtime.PYTHON_3_13,
      architecture: lambda.Architecture.ARM_64,
      handler: 'handler.lambda_handler',
      // CI installs a recent boto3 next to handler.py (the Lambda built-in one may not know GetWebIdentityToken).
      code: lambda.Code.fromAsset(path.join(__dirname, '..', 'lambda', 'package')),
      role,
      logGroup,
      timeout: cdk.Duration.seconds(30),
      memorySize: 256,
      reservedConcurrentExecutions: 1,
      environment: {
        SRC_REGION: srcRegion,
        SRC_ROLE_ARN: `arn:aws:iam::${srcAccount}:role/${NAMES.dispatchReaderRole}`, // queue depth only
        AUDIENCE: NAMES.audience,
        QUEUE_URL: queueUrl(srcAccount, srcRegion),
        JOB_QUEUE: jobQueue.jobQueueArn,
        JOB_DEFINITION: NAMES.jobDefinition,
      },
    });

    // Every minute: look at the S3 event queue and start a job when messages wait.
    new events.Rule(this, 'Dispatch', {
      ruleName: 'esc-backup-dispatch',
      schedule: events.Schedule.rate(cdk.Duration.minutes(1)),
      targets: [
        new targets.LambdaFunction(fn, { retryAttempts: 0, event: events.RuleTargetInput.fromObject({ mode: 'dispatch' }) }),
      ],
    });
    // Daily full scan: the safety net for a lost event or a message that went to the DLQ.
    new events.Rule(this, 'Daily', {
      ruleName: 'esc-backup-daily',
      schedule: events.Schedule.cron({ minute: '0', hour: '2' }),
      targets: [
        new targets.LambdaFunction(fn, { retryAttempts: 2, event: events.RuleTargetInput.fromObject({ mode: 'full' }) }),
      ],
    });

    const topic = new sns.Topic(this, 'Alerts', { topicName: 'esc-backup-alerts', enforceSSL: true });
    const alarm = new cw.Alarm(this, 'Errors', {
      alarmName: 'esc-backup-errors',
      metric: fn.metricErrors({ period: cdk.Duration.hours(1), statistic: 'Sum' }),
      threshold: 1,
      evaluationPeriods: 1,
      treatMissingData: cw.TreatMissingData.NOT_BREACHING,
    });
    alarm.addAlarmAction(new cwActions.SnsAction(topic));

    // A Batch job that ends FAILED (all attempts used) publishes to the same topic.
    new events.Rule(this, 'JobFailed', {
      ruleName: 'esc-backup-job-failed',
      eventPattern: {
        source: ['aws.batch'],
        detailType: ['Batch Job State Change'],
        detail: { status: ['FAILED'], jobQueue: [jobQueue.jobQueueArn] },
      },
      targets: [new targets.SnsTopic(topic)],
    });

    new cdk.CfnOutput(this, 'BackupBucket', { value: backup.bucketName });
    new cdk.CfnOutput(this, 'FunctionName', { value: fn.functionName });
    new cdk.CfnOutput(this, 'JobQueueName', { value: NAMES.jobQueue });
    new cdk.CfnOutput(this, 'JobDefinitionName', { value: NAMES.jobDefinition });
    new cdk.CfnOutput(this, 'AlertsTopicArn', { value: topic.topicArn });
  }
}
