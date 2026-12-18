# Restore

The backup is a normal S3 bucket in the ESC (`esc-backup-dst-<ESC account id>-eusc-de-east-1-v2`, KMS-encrypted, versioned). There is no restore tool: you read objects with the S3 API. The copy keeps the key, the content type and the user metadata of the source. It does not keep tags, ACLs or the storage class.

You need an ESC profile that may read the bucket and use its KMS key (an admin profile does). The backup roles of this project cannot do it on purpose: the copy job only writes.

The commands below use `my-esc-admin` for the ESC profile and `my-commercial-admin` for the commercial profile. Replace them.

## One object

```bash
BUCKET=esc-backup-dst-<ESC account id>-eusc-de-east-1-v2

# What is there (all keys under a prefix)
aws --profile my-esc-admin --region eusc-de-east-1 s3api list-objects-v2 --bucket "$BUCKET" --prefix hello/

# Download the latest version
aws --profile my-esc-admin --region eusc-de-east-1 s3api get-object --bucket "$BUCKET" --key hello/test.txt ./restored-test.txt
```

The output shows the `ContentType` and the `Metadata` the source object had. `src-etag` is added by the copy job: it is the ETag of the source object.

## An older version

Each overwrite in the source adds a version in the backup. List them and pick one:

```bash
aws --profile my-esc-admin --region eusc-de-east-1 s3api list-object-versions --bucket "$BUCKET" --prefix hello/test.txt \
  --query 'Versions[].[VersionId,LastModified,Size]' --output table
aws --profile my-esc-admin --region eusc-de-east-1 s3api get-object --bucket "$BUCKET" --key hello/test.txt \
  --version-id <VersionId> ./restored-old.txt
```

## Everything under a prefix, or the whole bucket

```bash
mkdir restore && aws --profile my-esc-admin --region eusc-de-east-1 s3 sync "s3://$BUCKET/" ./restore/
```

This reads the latest version of each key. Data leaves the ESC (data transfer out is billed, see [`cost.md`](cost.md)).

## Put it back in the commercial bucket

The two partitions cannot copy to each other directly, so go through a local disk (or a machine with both profiles):

```bash
aws --profile my-commercial-admin --region eu-central-1 s3api put-object \
  --bucket <commercial bucket> --key hello/test.txt --body ./restored-test.txt \
  --content-type text/plain --metadata owner=me
```

Use the `ContentType` and `Metadata` printed by `get-object` (leave out `src-etag`). For many files use `aws s3 sync ./restore/ s3://<commercial bucket>/` from the commercial profile: it sets the content type from the file extension, not from the backup.

Putting a file back in the stack's own source bucket starts the backup again for that key (a new event). The job sees the same content and skips it.

## Notes

- A file deleted in the source is still in the backup, because deletes are not propagated.
- Object Lock only blocks deleting backup objects. It does not block reading.
- The restore time is the download time. This repo does not measure it. Test a full restore with your own data size before you rely on the backup (see "Going to production" in the [README](../README.md)).
