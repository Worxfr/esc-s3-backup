"""Guards for the IAM hardening. Run from the repo root: python3 -m unittest scripts/test_policies.py
After `cdk synth`, it also checks that every synthesized role carries the permissions boundary."""
import fnmatch
import glob
import json
import os
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
GATED = {"iam:CreateRole", "iam:PutRolePolicy", "iam:AttachRolePolicy", "iam:PutRolePermissionsBoundary"}


def load(name):
    with open(os.path.join(HERE, "policies", name)) as f:
        return json.load(f)["Statement"]


def exec_statements(side):
    out = []
    for f in sorted(glob.glob(os.path.join(HERE, "policies", f"{side}-cfn-exec*.json"))):
        out += load(os.path.basename(f))
        size = len(json.dumps(load(os.path.basename(f)), separators=(",", ":")))
        assert size < 5800, f"{f}: {size} characters, the IAM limit is 6144 after the ids are filled in"
    return out


def acts(s):
    a = s["Action"]
    return {a} if isinstance(a, str) else set(a)


class ExecPolicies(unittest.TestCase):
    def test_roles_need_the_boundary_and_pass_role_needs_a_service(self):
        for side in ("source", "dest"):
            boundary = f"policy/esc-s3-backup-{side}-boundary"
            for s in exec_statements(side):
                if s["Effect"] != "Allow":
                    continue
                a = acts(s)
                if a & GATED:
                    cond = s.get("Condition", {}).get("StringEquals", {})
                    self.assertTrue(cond.get("iam:PermissionsBoundary", "").endswith(boundary), (side, s["Sid"]))
                    self.assertFalse(a - GATED, (side, s["Sid"], "mix of gated and plain actions"))
                if "iam:PassRole" in a:
                    self.assertIn("iam:PassedToService", s.get("Condition", {}).get("StringEquals", {}), (side, s["Sid"]))
                self.assertNotIn("iam:*", a)

    def test_kms_and_ec2_writes_are_scoped_by_tag(self):
        for side in ("source", "dest"):
            for s in exec_statements(side):
                if s["Effect"] != "Allow":
                    continue
                a = acts(s)
                if a & {"kms:PutKeyPolicy", "kms:ScheduleKeyDeletion"} or s["Sid"] == "KmsCreate":
                    self.assertIn("Project", json.dumps(s["Condition"]), (side, s["Sid"]))
                if s["Sid"] == "Ec2ChangeProjectResources":
                    self.assertIn("aws:ResourceTag/Project", json.dumps(s["Condition"]))

    def test_boundaries_deny_iam_and_the_lock(self):
        for side in ("source", "dest"):
            deny = {x for s in load(f"{side}-boundary.json") if s["Effect"] == "Deny" for x in acts(s)}
            self.assertIn("iam:*", deny)
        deny = {x for s in load("dest-boundary.json") if s["Effect"] == "Deny" for x in acts(s)}
        self.assertTrue({"s3:BypassGovernanceRetention", "s3:PutObjectRetention", "s3:PutObjectLegalHold"} <= deny)


class NarrowedRights(unittest.TestCase):
    def test_exec_roles_cannot_schedule_key_deletion_and_dest_cannot_rewrite_trust(self):
        for side in ("source", "dest"):
            allowed = {x for s in exec_statements(side) if s["Effect"] == "Allow" for x in acts(s)}
            self.assertNotIn("kms:ScheduleKeyDeletion", allowed, side)  # every key is RETAIN: only the break-glass role deletes
        allowed = {x for s in exec_statements("dest") if s["Effect"] == "Allow" for x in acts(s)}
        self.assertNotIn("iam:UpdateAssumeRolePolicy", allowed)  # the dest roles have fixed service trusts

    def test_dest_boundary_has_no_wildcard_s3_or_kms(self):
        for s in load("dest-boundary.json"):
            if s["Effect"] != "Allow":
                continue
            a = acts(s)
            if any(x.startswith(("s3:", "kms:")) for x in a):
                self.assertNotEqual(s["Resource"], "*", s["Sid"])


class SynthesizedTemplates(unittest.TestCase):
    def test_every_role_has_the_boundary(self):
        files = glob.glob(os.path.join(ROOT, "infra", "cdk.out", "*.template.json"))
        if not files:
            self.skipTest("run `npx cdk synth` in infra/ first")
        for f in files:
            with open(f) as fh:
                resources = json.load(fh)["Resources"]
            for name, r in resources.items():
                if r["Type"] == "AWS::IAM::Role":
                    self.assertIn("PermissionsBoundary", r["Properties"], f"{os.path.basename(f)}: {name}")


# CloudFormation property -> IAM action it needs on update. Add a line when a new property shows up in a template.
NEEDS = {
    "AWS::IAM::Role": {
        "Description": "iam:UpdateRoleDescription",
        "MaxSessionDuration": "iam:UpdateRole",
        "AssumeRolePolicyDocument": "iam:UpdateAssumeRolePolicy",
        "Policies": "iam:PutRolePolicy",
        "ManagedPolicyArns": "iam:AttachRolePolicy",
        "PermissionsBoundary": "iam:PutRolePermissionsBoundary",
        "Tags": "iam:TagRole",
    },
    "AWS::KMS::Key": {
        "Description": "kms:UpdateKeyDescription",
        "EnableKeyRotation": "kms:EnableKeyRotation",
        "KeyPolicy": "kms:PutKeyPolicy",
        "Tags": "kms:TagResource",
    },
}


class ExecPolicyCoversTemplates(unittest.TestCase):
    def test_every_property_has_its_action(self):
        names = {"EscBackupSource": "source", "EscBackupDest": "dest"}
        found = False
        for stack, side in names.items():
            f = os.path.join(ROOT, "infra", "cdk.out", f"{stack}.template.json")
            if not os.path.exists(f):
                continue
            found = True
            allowed = [x for s in exec_statements(side) if s["Effect"] == "Allow" for x in acts(s)]
            if side == "dest":  # its roles have fixed service trusts, so the trust update right is withheld on purpose
                allowed.append("iam:UpdateAssumeRolePolicy")
            with open(f) as fh:
                resources = json.load(fh)["Resources"]
            for name, r in resources.items():
                for prop, action in NEEDS.get(r["Type"], {}).items():
                    if prop in r.get("Properties", {}):
                        self.assertTrue(
                            any(fnmatch.fnmatch(action, a) for a in allowed), f"{stack}/{name}: {prop} needs {action}"
                        )
        if not found:
            self.skipTest("run `npx cdk synth` in infra/ first")


class LogGroupKeys(unittest.TestCase):
    def test_a_key_used_by_a_log_group_lets_cloudwatch_logs_use_it(self):
        files = glob.glob(os.path.join(ROOT, "infra", "cdk.out", "*.template.json"))
        if not files:
            self.skipTest("run `npx cdk synth` in infra/ first")
        for f in files:
            with open(f) as fh:
                resources = json.load(fh)["Resources"]
            for name, r in resources.items():
                key = r["Properties"].get("KmsKeyId") if r["Type"] == "AWS::Logs::LogGroup" else None
                if not key:
                    continue
                policy = json.dumps(resources[key["Fn::GetAtt"][0]]["Properties"]["KeyPolicy"])
                self.assertIn('"Service": "logs.', policy, f"{os.path.basename(f)}: {name}")


if __name__ == "__main__":
    unittest.main()
