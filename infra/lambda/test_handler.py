import unittest
from unittest import mock

import handler


class FakeSqs:
    def __init__(self, waiting):
        self.waiting = waiting

    def get_queue_attributes(self, QueueUrl, AttributeNames):
        return {"Attributes": {"ApproximateNumberOfMessages": str(self.waiting)}}


class FakeBatch:
    def __init__(self, active=()):
        self.active = list(active)  # job names of active jobs
        self.submitted = []

    def get_paginator(self, name):
        p = mock.Mock()
        p.paginate.side_effect = lambda jobQueue, jobStatus: [
            {"jobSummaryList": [{"jobName": n} for n in self.active] if jobStatus == "RUNNING" else []}
        ]
        return p

    def submit_job(self, **kw):
        self.submitted.append(kw)
        return {"jobId": "job-1"}


class Dispatch(unittest.TestCase):
    def run_handler(self, event, waiting=0, active=()):
        batch = FakeBatch(active)
        with mock.patch.object(handler, "source_sqs", return_value=FakeSqs(waiting)), \
             mock.patch.object(handler.boto3, "client", return_value=batch):
            return handler.lambda_handler(event, None), batch

    def test_empty_queue_submits_nothing(self):
        res, batch = self.run_handler({"mode": "dispatch"}, waiting=0)
        self.assertEqual(batch.submitted, [])
        self.assertIsNone(res["submitted"])

    def test_waiting_messages_submit_a_queue_job(self):
        res, batch = self.run_handler({"mode": "dispatch"}, waiting=3)
        self.assertEqual(res["submitted"], "job-1")
        self.assertEqual(batch.submitted[0]["containerOverrides"]["environment"], [{"name": "MODE", "value": "queue"}])
        self.assertTrue(batch.submitted[0]["jobName"].startswith("esc-backup-queue-"))

    def test_active_queue_job_blocks_a_second_one(self):
        res, batch = self.run_handler({"mode": "dispatch"}, waiting=3, active=["esc-backup-queue-1"])
        self.assertEqual(batch.submitted, [])
        self.assertEqual(res["reason"], "queue job active")

    def test_a_full_job_does_not_block_the_queue_job(self):
        _, batch = self.run_handler({"mode": "dispatch"}, waiting=1, active=["esc-backup-full-1"])
        self.assertEqual(len(batch.submitted), 1)

    def test_full_mode_submits_a_full_job(self):
        res, batch = self.run_handler({"mode": "full"})
        self.assertEqual(batch.submitted[0]["containerOverrides"]["environment"], [{"name": "MODE", "value": "full"}])

    def test_full_mode_skips_when_a_full_job_is_active(self):
        _, batch = self.run_handler({"mode": "full"}, active=["esc-backup-full-9"])
        self.assertEqual(batch.submitted, [])

    def test_unknown_mode_fails(self):
        with self.assertRaises(ValueError):
            self.run_handler({"mode": "nope"})


if __name__ == "__main__":
    unittest.main()
