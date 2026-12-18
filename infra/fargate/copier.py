"""Copy job (AWS Batch on Fargate): commercial S3 bucket -> ESC S3 bucket, with short-lived credentials only.

MODE=queue: drain the S3 event queue in the commercial account, copy the keys named there, delete a message only
            after its copy succeeded. Ends when the queue is empty.
MODE=full:  list the whole source bucket and copy what the backup does not have yet (the safety net).

The copy of one object is a sequence of ranged reads and multipart parts, so memory is one part and nothing
touches the disk. Nothing is ever deleted in the backup bucket. One JSON result line is logged per run.
"""
import json
import logging
import math
import os
import sys
import threading
import time
from urllib.parse import unquote_plus

import boto3
from botocore import UNSIGNED
from botocore.config import Config
from botocore.exceptions import ClientError

log = logging.getLogger("copier")
logging.basicConfig(level=logging.INFO, format="%(message)s")

SRC_BUCKET = os.environ.get("SRC_BUCKET", "")
SRC_REGION = os.environ.get("SRC_REGION", "")
SRC_ROLE_ARN = os.environ.get("SRC_ROLE_ARN", "")
DST_BUCKET = os.environ.get("DST_BUCKET", "")
DST_KMS_KEY_ARN = os.environ.get("DST_KMS_KEY_ARN", "")
AUDIENCE = os.environ.get("AUDIENCE", "")
QUEUE_URL = os.environ.get("QUEUE_URL", "")
MODE = os.environ.get("MODE", "queue")

MIB = 1024 * 1024
MIN_PART = 64 * MIB  # S3 allows 10,000 parts: the part grows for objects above 560 GB
MAX_PARTS = 9000
CRED_SECONDS = 3600
REFRESH_BEFORE = 600  # renew the source credentials when less than this is left
VISIBILITY = 900
PART_TRIES = 3


class Source:
    """Source credentials from the web-identity chain, renewed before they expire."""

    def __init__(self):
        self.expires = 0.0
        self.s3 = self.sqs = None

    def _renew(self):
        token = boto3.client("sts").get_web_identity_token(
            Audience=[AUDIENCE], SigningAlgorithm="ES384", DurationSeconds=300
        )["WebIdentityToken"]
        sts = boto3.client("sts", region_name=SRC_REGION, config=Config(signature_version=UNSIGNED))
        c = sts.assume_role_with_web_identity(
            RoleArn=SRC_ROLE_ARN, RoleSessionName="esc-backup-job", WebIdentityToken=token,
            DurationSeconds=CRED_SECONDS,
        )["Credentials"]
        kw = dict(region_name=SRC_REGION, aws_access_key_id=c["AccessKeyId"],
                  aws_secret_access_key=c["SecretAccessKey"], aws_session_token=c["SessionToken"])
        self.s3, self.sqs = boto3.client("s3", **kw), boto3.client("sqs", **kw)
        self.expires = c["Expiration"].timestamp()

    def get(self):
        if time.time() > self.expires - REFRESH_BEFORE:
            self._renew()
        return self


def needs_copy(dst, key, src_etag, src_size):
    """True when the backup has no copy of this exact content yet."""
    try:
        head = dst.head_object(Bucket=DST_BUCKET, Key=key)
    except ClientError as e:
        if e.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound"):
            return True
        raise
    return head.get("Metadata", {}).get("src-etag") != src_etag or head["ContentLength"] != src_size


def part_size(size):
    return max(MIN_PART, math.ceil(size / MAX_PARTS / MIB) * MIB)


def read_range(source, key, etag, start, end):
    """One ranged read. IfMatch makes the read fail when the object changed during the copy."""
    for attempt in range(PART_TRIES):
        try:
            return source.get().s3.get_object(
                Bucket=SRC_BUCKET, Key=key, Range=f"bytes={start}-{end}", IfMatch=f'"{etag}"'
            )["Body"].read()
        except ClientError as e:
            if e.response["Error"]["Code"] in ("PreconditionFailed", "NoSuchKey", "AccessDenied") or attempt == PART_TRIES - 1:
                raise
        except Exception:  # a broken connection in the middle of the body
            if attempt == PART_TRIES - 1:
                raise
        time.sleep(2 ** attempt)


def head_source(source, key):
    try:
        return source.get().s3.head_object(Bucket=SRC_BUCKET, Key=key)
    except ClientError as e:
        if e.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound"):
            return None
        raise


def copy_one(source, dst, key, etag, size):
    """Copy one object. Returns the bytes copied, or None when the backup already has this content."""
    if not needs_copy(dst, key, etag, size):
        return None
    common = dict(
        Bucket=DST_BUCKET, Key=key, ServerSideEncryption="aws:kms", SSEKMSKeyId=DST_KMS_KEY_ARN,
        ChecksumAlgorithm="SHA256",
    )
    head = head_source(source, key)
    if head is None:
        return None  # deleted at the source since the listing: nothing to copy
    # Keep the content type and the user metadata of the source. src-etag is ours and wins on a name clash.
    common["Metadata"] = {**head.get("Metadata", {}), "src-etag": etag}
    if head.get("ContentType"):
        common["ContentType"] = head["ContentType"]
    ps = part_size(size)
    if size <= ps:
        body = read_range(source, key, etag, 0, size - 1) if size else b""
        dst.put_object(Body=body, **common)
        return size
    upload = dst.create_multipart_upload(**common)
    parts = []
    try:
        for n, start in enumerate(range(0, size, ps), 1):
            body = read_range(source, key, etag, start, min(start + ps, size) - 1)
            r = dst.upload_part(Bucket=DST_BUCKET, Key=key, UploadId=upload["UploadId"], PartNumber=n,
                                Body=body, ChecksumAlgorithm="SHA256")
            parts.append({"PartNumber": n, "ETag": r["ETag"], "ChecksumSHA256": r["ChecksumSHA256"]})
        dst.complete_multipart_upload(Bucket=DST_BUCKET, Key=key, UploadId=upload["UploadId"],
                                      MultipartUpload={"Parts": parts})
    except BaseException:
        dst.abort_multipart_upload(Bucket=DST_BUCKET, Key=key, UploadId=upload["UploadId"])
        raise
    return size


def keys_in(body):
    """Object keys named by one SQS message body (an S3 notification). [] for the S3 test event."""
    doc = json.loads(body)
    return [
        unquote_plus(r["s3"]["object"]["key"])
        for r in doc.get("Records", [])
        if r.get("s3", {}).get("bucket", {}).get("name") == SRC_BUCKET
        and r.get("eventName", "").startswith("ObjectCreated:")
    ]


class Heartbeat:
    """Keeps one message invisible while a long copy runs."""

    def __init__(self, source, handle):
        self.source, self.handle, self.stop = source, handle, threading.Event()
        self.t = threading.Thread(target=self.run, daemon=True)

    def run(self):
        while not self.stop.wait(VISIBILITY / 3):
            try:
                self.source.get().sqs.change_message_visibility(
                    QueueUrl=QUEUE_URL, ReceiptHandle=self.handle, VisibilityTimeout=VISIBILITY)
            except Exception as e:  # the copy goes on, the message may reappear
                log.warning("visibility not extended: %s", e)

    def __enter__(self):
        self.t.start()
        return self

    def __exit__(self, *a):
        self.stop.set()


def queue_mode(source, dst):
    stats = dict(mode="queue", copied=0, skipped=0, gone=0, failed=0, messages_deleted=0, bytes_copied=0)
    while True:
        resp = source.get().sqs.receive_message(
            QueueUrl=QUEUE_URL, MaxNumberOfMessages=1, WaitTimeSeconds=10, VisibilityTimeout=VISIBILITY)
        msgs = resp.get("Messages", [])
        if not msgs:
            return stats
        m = msgs[0]
        try:
            with Heartbeat(source, m["ReceiptHandle"]):
                for key in keys_in(m["Body"]):
                    head = head_source(source, key)
                    if head is None:
                        stats["gone"] += 1  # deleted at the source already, nothing to copy
                        continue
                    n = copy_one(source, dst, key, head["ETag"].strip('"'), head["ContentLength"])
                    if n is None:
                        stats["skipped"] += 1
                    else:
                        stats["copied"] += 1
                        stats["bytes_copied"] += n
        except Exception as e:  # leave the message: it returns after the visibility timeout, then the DLQ
            stats["failed"] += 1
            log.error("queue message failed: %s", e)
            continue
        source.get().sqs.delete_message(QueueUrl=QUEUE_URL, ReceiptHandle=m["ReceiptHandle"])
        stats["messages_deleted"] += 1


def full_mode(source, dst):
    stats = dict(mode="full", copied=0, skipped=0, failed=0, bytes_copied=0)
    token = None
    while True:
        kw = dict(Bucket=SRC_BUCKET)
        if token:
            kw["ContinuationToken"] = token
        page = source.get().s3.list_objects_v2(**kw)
        for obj in page.get("Contents", []):
            key, etag, size = obj["Key"], obj["ETag"].strip('"'), obj["Size"]
            if key.endswith("/") and size == 0:
                continue
            try:
                n = copy_one(source, dst, key, etag, size)
                if n is None:
                    stats["skipped"] += 1
                else:
                    stats["copied"] += 1
                    stats["bytes_copied"] += n
            except Exception as e:  # keep going, report at the end
                log.error("copy failed for %s: %s", key, e)
                stats["failed"] += 1
        if not page.get("IsTruncated"):
            return stats
        token = page["NextContinuationToken"]


def main():
    started = time.time()
    source, dst = Source(), boto3.client("s3")
    stats = {"queue": queue_mode, "full": full_mode}[MODE](source, dst)
    stats["seconds"] = round(time.time() - started, 1)
    print(json.dumps(stats), flush=True)
    return 1 if stats["failed"] else 0


if __name__ == "__main__":
    if MODE not in ("queue", "full"):
        sys.exit(f"MODE must be queue or full, got {MODE!r}")
    sys.exit(main())
