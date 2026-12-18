import datetime
import json
import unittest
from unittest import mock

from botocore.exceptions import ClientError

import copier


def err(code, op="Op"):
    return ClientError({"Error": {"Code": code}}, op)


class FakeDst:
    def __init__(self, existing=None):
        self.existing = existing or {}
        self.puts, self.parts, self.completed, self.aborted = [], [], [], []

    def head_object(self, Bucket, Key):
        if Key not in self.existing:
            raise err("404")
        etag, size = self.existing[Key]
        return {"Metadata": {"src-etag": etag}, "ContentLength": size}

    def put_object(self, **kw):
        self.puts.append(kw)

    def create_multipart_upload(self, **kw):
        self.created = kw
        return {"UploadId": "u1"}

    def upload_part(self, **kw):
        self.parts.append(kw)
        return {"ETag": f"e{kw['PartNumber']}", "ChecksumSHA256": f"c{kw['PartNumber']}"}

    def complete_multipart_upload(self, **kw):
        self.completed.append(kw)

    def abort_multipart_upload(self, **kw):
        self.aborted.append(kw)


class FakeS3:
    def __init__(self, data=b"", fail_on=None, head=None):
        self.data, self.ranges, self.fail_on, self.head = data, [], fail_on, head or {}

    def head_object(self, Bucket, Key):
        return {"ContentLength": len(self.data), **self.head}

    def get_object(self, Bucket, Key, Range, IfMatch):
        self.ranges.append((Range, IfMatch))
        a, b = Range[len("bytes="):].split("-")
        if self.fail_on == Range:
            raise err("PreconditionFailed")
        body = mock.Mock()
        body.read.return_value = self.data[int(a): int(b) + 1]
        return {"Body": body}


class FakeSource:
    def __init__(self, s3=None, sqs=None):
        self.s3, self.sqs = s3, sqs

    def get(self):
        return self


class Copy(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(copier, "MIN_PART", 4)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(copier, "MIB", 1)  # part_size rounds to this unit: keep tiny parts in tests
        p.start()
        self.addCleanup(p.stop)

    def test_small_object_is_one_put_with_kms_checksum_and_etag(self):
        dst = FakeDst()
        n = copier.copy_one(FakeSource(FakeS3(b"abc")), dst, "k", "e1", 3)
        self.assertEqual(n, 3)
        put = dst.puts[0]
        self.assertEqual((put["Body"], put["ServerSideEncryption"], put["ChecksumAlgorithm"]), (b"abc", "aws:kms", "SHA256"))
        self.assertEqual(put["Metadata"], {"src-etag": "e1"})

    def test_content_type_and_user_metadata_are_kept(self):
        head = {"ContentType": "image/png", "Metadata": {"owner": "me", "src-etag": "spoof"}}
        dst = FakeDst()
        copier.copy_one(FakeSource(FakeS3(b"abc", head=head)), dst, "k", "e1", 3)
        self.assertEqual(dst.puts[0]["ContentType"], "image/png")
        self.assertEqual(dst.puts[0]["Metadata"], {"owner": "me", "src-etag": "e1"})

    def test_content_type_and_metadata_are_kept_in_multipart(self):
        head = {"ContentType": "text/csv", "Metadata": {"a": "b"}}
        dst = FakeDst()
        copier.copy_one(FakeSource(FakeS3(b"0123456789", head=head)), dst, "k", "e", 10)
        self.assertEqual((dst.created["ContentType"], dst.created["Metadata"]), ("text/csv", {"a": "b", "src-etag": "e"}))

    def test_object_deleted_at_the_source_is_not_copied(self):
        s3 = FakeS3(b"abc")
        s3.head_object = mock.Mock(side_effect=err("404"))
        dst = FakeDst()
        self.assertIsNone(copier.copy_one(FakeSource(s3), dst, "k", "e1", 3))
        self.assertEqual(dst.puts, [])

    def test_zero_byte_object(self):
        dst = FakeDst()
        self.assertEqual(copier.copy_one(FakeSource(FakeS3()), dst, "k", "e", 0), 0)
        self.assertEqual(dst.puts[0]["Body"], b"")

    def test_same_etag_and_size_is_skipped(self):
        dst = FakeDst({"k": ("e1", 3)})
        self.assertIsNone(copier.copy_one(FakeSource(FakeS3(b"abc")), dst, "k", "e1", 3))
        self.assertEqual(dst.puts, [])

    def test_changed_etag_is_copied_again(self):
        dst = FakeDst({"k": ("old", 3)})
        self.assertEqual(copier.copy_one(FakeSource(FakeS3(b"abc")), dst, "k", "new", 3), 3)

    def test_large_object_is_multipart_in_ranges(self):
        data = b"0123456789"
        s3, dst = FakeS3(data), FakeDst()
        self.assertEqual(copier.copy_one(FakeSource(s3), dst, "k", "e", 10), 10)
        self.assertEqual([r[0] for r in s3.ranges], ["bytes=0-3", "bytes=4-7", "bytes=8-9"])
        self.assertEqual(s3.ranges[0][1], '"e"')
        self.assertEqual(b"".join(p["Body"] for p in dst.parts), data)
        self.assertEqual(dst.completed[0]["MultipartUpload"]["Parts"][2], {"PartNumber": 3, "ETag": "e3", "ChecksumSHA256": "c3"})
        self.assertEqual(dst.created["ServerSideEncryption"], "aws:kms")
        self.assertEqual(dst.aborted, [])

    def test_failed_multipart_is_aborted(self):
        s3, dst = FakeS3(b"0123456789", fail_on="bytes=4-7"), FakeDst()
        with self.assertRaises(ClientError):
            copier.copy_one(FakeSource(s3), dst, "k", "e", 10)
        self.assertEqual(len(dst.aborted), 1)
        self.assertEqual(dst.completed, [])

    def test_part_size_grows_for_huge_objects(self):
        with mock.patch.object(copier, "MIB", 1024 * 1024), mock.patch.object(copier, "MIN_PART", 64 * 1024 * 1024):
            self.assertEqual(copier.part_size(1024**3), 64 * 1024 * 1024)
            ps = copier.part_size(5 * 1024**4)
            self.assertLessEqual(5 * 1024**4 / ps, 10000)


class Creds(unittest.TestCase):
    def test_credentials_are_renewed_before_they_expire(self):
        src = copier.Source()
        calls = []
        src._renew = lambda: calls.append(1) or setattr(src, "expires", copier.time.time() + 3600)
        src.get(); src.get()
        self.assertEqual(len(calls), 1)
        src.expires = copier.time.time() + 100  # less than REFRESH_BEFORE left
        src.get()
        self.assertEqual(len(calls), 2)


class Queue(unittest.TestCase):
    def message(self, key, handle="h"):
        body = json.dumps({"Records": [{"eventName": "ObjectCreated:Put", "s3": {"bucket": {"name": "src"}, "object": {"key": key}}}]})
        return {"Body": body, "ReceiptHandle": handle}

    def setUp(self):
        p = mock.patch.object(copier, "SRC_BUCKET", "src")
        p.start()
        self.addCleanup(p.stop)

    def run_queue(self, msgs, copy_side_effect):
        sqs = mock.Mock()
        sqs.receive_message.side_effect = [{"Messages": [m]} for m in msgs] + [{}]
        s3 = mock.Mock()
        s3.head_object.return_value = {"ETag": '"e"', "ContentLength": 1}
        with mock.patch.object(copier, "copy_one", side_effect=copy_side_effect):
            stats = copier.queue_mode(FakeSource(s3, sqs), FakeDst())
        return stats, sqs

    def test_message_is_deleted_after_a_successful_copy(self):
        stats, sqs = self.run_queue([self.message("a")], [1])
        self.assertEqual((stats["copied"], stats["messages_deleted"], stats["failed"]), (1, 1, 0))
        sqs.delete_message.assert_called_once()

    def test_failed_copy_keeps_the_message(self):
        stats, sqs = self.run_queue([self.message("a"), self.message("b", "h2")], [RuntimeError("boom"), 1])
        self.assertEqual((stats["failed"], stats["copied"], stats["messages_deleted"]), (1, 1, 1))
        sqs.delete_message.assert_called_once_with(QueueUrl=copier.QUEUE_URL, ReceiptHandle="h2")

    def test_unchanged_object_counts_as_skipped_and_message_is_deleted(self):
        stats, _ = self.run_queue([self.message("a")], [None])
        self.assertEqual((stats["skipped"], stats["messages_deleted"]), (1, 1))

    def test_empty_queue_ends_the_run(self):
        stats, sqs = self.run_queue([], [])
        self.assertEqual(stats["messages_deleted"], 0)
        sqs.delete_message.assert_not_called()

    def test_other_bucket_and_test_event_name_no_keys(self):
        self.assertEqual(copier.keys_in(json.dumps({"Event": "s3:TestEvent"})), [])


class Full(unittest.TestCase):
    def test_scan_copies_missing_and_reports_failures(self):
        s3 = mock.Mock()
        s3.list_objects_v2.side_effect = [
            {"Contents": [{"Key": "a", "ETag": '"1"', "Size": 1}, {"Key": "d/", "ETag": '"0"', "Size": 0}],
             "IsTruncated": True, "NextContinuationToken": "t"},
            {"Contents": [{"Key": "b", "ETag": '"2"', "Size": 2}, {"Key": "c", "ETag": '"3"', "Size": 3}]},
        ]
        with mock.patch.object(copier, "copy_one", side_effect=[1, None, RuntimeError("x")]):
            stats = copier.full_mode(FakeSource(s3), FakeDst())
        self.assertEqual((stats["copied"], stats["skipped"], stats["failed"]), (1, 1, 1))


if __name__ == "__main__":
    unittest.main()
