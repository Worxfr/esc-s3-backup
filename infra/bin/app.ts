#!/usr/bin/env node
import * as cdk from 'aws-cdk-lib';
import { SourceStack } from '../lib/source-stack';
import { DestStack } from '../lib/dest-stack';
import { NAMES } from '../lib/names';

const need = (k: string): string => {
  const v = process.env[k];
  if (!v) throw new Error(`missing env ${k}`);
  return v;
};

const app = new cdk.App();
const srcAccount = need('SRC_ACCOUNT_ID');
const srcRegion = need('SRC_REGION');
const dstAccount = need('DST_ACCOUNT_ID');
const dstRegion = need('DST_REGION');
const escIssuerHost = need('ESC_ISSUER_HOST'); // <uuid>.tokens.sts.global.api.amazonwebservices.eu

const synthesizer = () => new cdk.DefaultStackSynthesizer({ qualifier: 'escbkp' });

new SourceStack(app, 'EscBackupSource', {
  env: { account: srcAccount, region: srcRegion },
  synthesizer: synthesizer(),
  description: 'Commercial partition: source bucket and the read-only role trusted by the ESC copy function',
  dstAccount, dstRegion, escIssuerHost,
});
new DestStack(app, 'EscBackupDest', {
  env: { account: dstAccount, region: dstRegion },
  synthesizer: synthesizer(),
  description: 'ESC partition: backup bucket (Object Lock), the AWS Batch copy jobs on Fargate and the dispatcher Lambda',
  srcAccount, srcRegion,
});

cdk.Tags.of(app).add('Project', NAMES.project);
cdk.Tags.of(app).add('Owner', process.env.OWNER ?? 'Worxfr'); // a tag only: set OWNER when you fork
cdk.Tags.of(app).add('ManagedBy', 'cdk');
