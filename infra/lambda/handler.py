"""Dispatcher: starts AWS Batch copy jobs. It copies nothing itself.

Event {"mode": "dispatch"} (every minute): read the depth of the S3 event queue in the commercial account with
short-lived credentials (sts:GetWebIdentityToken in the ESC partition, then AssumeRoleWithWebIdentity, no key).
When messages wait and no queue job is active, submit one job with MODE=queue. That job drains the queue.
Event {"mode": "full"} (daily): submit one job with MODE=full, the safety net, unless one is active.
"""
import json
import logging
import os
import time

import boto3
from botocore import UNSIGNED
from botocore.config import Config

log = logging.getLogger()
log.setLevel(logging.INFO)

SRC_REGION = os.environ.get("SRC_REGION", "")
SRC_ROLE_ARN = os.environ.get("SRC_ROLE_ARN", "")
AUDIENCE = os.environ.get("AUDIENCE", "")
QUEUE_URL = os.environ.get("QUEUE_URL", "")
JOB_QUEUE = os.environ.get("JOB_QUEUE", "")
JOB_DEFINITION = os.environ.get("JOB_DEFINITION", "")
ACTIVE = ("SUBMITTED", "PENDING", "RUNNABLE", "STARTING", "RUNNING")


def source_sqs():
    token = boto3.client("sts").get_web_identity_token(
        Audience=[AUDIENCE], SigningAlgorithm="ES384", DurationSeconds=300
    )["WebIdentityToken"]
    sts = boto3.client("sts", region_name=SRC_REGION, config=Config(signature_version=UNSIGNED))
    c = sts.assume_role_with_web_identity(
        RoleArn=SRC_ROLE_ARN,
        RoleSessionName="esc-backup-dispatch",
        WebIdentityToken=token,
        DurationSeconds=900,
    )["Credentials"]
    return boto3.client(
        "sqs", region_name=SRC_REGION, aws_access_key_id=c["AccessKeyId"],
        aws_secret_access_key=c["SecretAccessKey"], aws_session_token=c["SessionToken"],
    )


def job_name(mode):
    return f"esc-backup-{mode}-{int(time.time())}"


def active_job(batch, mode):
    """True when a job of this mode is already waiting or running in the queue."""
    prefix = f"esc-backup-{mode}-"
    for status in ACTIVE:
        for page in batch.get_paginator("list_jobs").paginate(jobQueue=JOB_QUEUE, jobStatus=status):
            if any(j["jobName"].startswith(prefix) for j in page["jobSummaryList"]):
                return True
    return False


def submit(batch, mode):
    r = batch.submit_job(
        jobName=job_name(mode),
        jobQueue=JOB_QUEUE,
        jobDefinition=JOB_DEFINITION,
        containerOverrides={"environment": [{"name": "MODE", "value": mode}]},
    )
    log.info(json.dumps({"submitted": mode, "jobId": r["jobId"]}))
    return r["jobId"]


def lambda_handler(event, context):
    mode = event.get("mode", "dispatch") if isinstance(event, dict) else "dispatch"
    batch = boto3.client("batch")
    if mode == "full":
        if active_job(batch, "full"):
            return {"submitted": None, "reason": "full job active"}
        return {"submitted": submit(batch, "full")}
    if mode != "dispatch":
        raise ValueError(f"unknown mode {mode!r}")
    attrs = source_sqs().get_queue_attributes(
        QueueUrl=QUEUE_URL, AttributeNames=["ApproximateNumberOfMessages"]
    )["Attributes"]
    waiting = int(attrs["ApproximateNumberOfMessages"])
    if waiting == 0:
        return {"submitted": None, "waiting": 0}
    if active_job(batch, "queue"):
        return {"submitted": None, "waiting": waiting, "reason": "queue job active"}
    return {"submitted": submit(batch, "queue"), "waiting": waiting}
