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
        for side in ("source", "dest"):  # the roles have fixed trusts: a deploy must not be able to retarget one
            allowed = {x for s in exec_statements(side) if s["Effect"] == "Allow" for x in acts(s)}
            self.assertNotIn("iam:UpdateAssumeRolePolicy", allowed, side)

    def test_boundaries_scope_every_action_that_supports_it(self):
        # Resource "*" is allowed only for these list/describe/token calls, which take no resource.
        no_resource = {"batch:ListJobs", "logs:DescribeLogGroups", "ecr:GetAuthorizationToken", "ec2:DescribeSecurityGroups", "sts:GetWebIdentityToken"}
        for side in ("source", "dest"):
            for s in load(f"{side}-boundary.json"):
                if s["Effect"] == "Allow" and s["Resource"] == "*":
                    self.assertLessEqual(acts(s), no_resource, (side, s["Sid"]))

    def test_dest_boundary_security_group_rules_are_limited_to_a_vpc(self):
        sg = [s for s in load("dest-boundary.json") if s["Effect"] == "Allow" and any(a.startswith("ec2:Authorize") for a in acts(s))]
        self.assertEqual(len(sg), 1)
        self.assertIn("ec2:Vpc", sg[0]["Condition"]["ArnLike"])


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
            # the roles have fixed trusts, so the trust update right is withheld on purpose (test above)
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


def synth(stack):
    f = os.path.join(ROOT, "infra", "cdk.out", f"{stack}.template.json")
    if not os.path.exists(f):
        raise unittest.SkipTest("run `npx cdk synth` in infra/ first")
    with open(f) as fh:
        return json.load(fh)["Resources"]


def deny_actions(statements):
    return {s["Sid"]: acts(s) for s in statements if s["Effect"] == "Deny" and s.get("Sid")}


class SynthesizedLocks(unittest.TestCase):
    """The deny statements that protect the backup must stay in the templates."""

    def test_backup_bucket_policy_denies_lock_and_policy_changes(self):
        res = synth("EscBackupDest")
        docs = [r["Properties"]["PolicyDocument"]["Statement"] for r in res.values() if r["Type"] == "AWS::S3::BucketPolicy"]
        denies = [deny_actions(d) for d in docs]
        lock = {"s3:BypassGovernanceRetention", "s3:PutObjectRetention", "s3:PutObjectLegalHold"}
        policy = {"s3:PutBucketPolicy", "s3:DeleteBucketPolicy", "s3:PutBucketObjectLockConfiguration"}
        for sid, wanted in (("OnlyBreakGlassTouchesTheLock", lock), ("OnlyBreakGlassTouchesThePolicy", policy)):
            for name in (sid, sid + "BreakGlassTag"):  # the plain deny and the tag check on the break-glass role
                self.assertTrue(any(d.get(name) == wanted for d in denies), name)

    def test_backup_bucket_policy_is_retained_on_stack_delete(self):
        res = synth("EscBackupDest")
        for r in res.values():
            if r["Type"] == "AWS::S3::BucketPolicy" and any(
                s.get("Sid") == "OnlyBreakGlassTouchesThePolicy" for s in r["Properties"]["PolicyDocument"]["Statement"]
            ):
                self.assertEqual(r.get("DeletionPolicy"), "Retain")
                return
        self.fail("backup bucket policy not found")

    def test_every_key_policy_denies_deletion_disable_and_policy_change(self):
        wanted = {"kms:ScheduleKeyDeletion", "kms:PutKeyPolicy", "kms:DisableKey"}
        for stack in ("EscBackupSource", "EscBackupDest"):
            keys = [r for r in synth(stack).values() if r["Type"] == "AWS::KMS::Key"]
            self.assertTrue(keys, stack)
            for k in keys:
                d = deny_actions(k["Properties"]["KeyPolicy"]["Statement"])
                self.assertEqual(d.get("ProtectKey"), wanted, stack)
                self.assertEqual(d.get("ProtectKeyBreakGlassTag"), wanted, stack)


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


class Teardown(unittest.TestCase):
    """The teardown role deletes what the stacks retain. It must never get what the design keeps out of reach."""
    FORBIDDEN = {
        "s3:BypassGovernanceRetention", "s3:PutObjectRetention", "s3:PutObjectLegalHold", "s3:PutBucketObjectLockConfiguration",
        "s3:PutBucketPolicy", "s3:DeleteBucketPolicy", "kms:ScheduleKeyDeletion", "kms:DisableKey", "kms:PutKeyPolicy",
    }
    NO_RESOURCE = {"s3:ListAllMyBuckets", "logs:DescribeLogGroups", "cloudformation:DescribeStacks"}

    def test_policy_has_no_iam_no_lock_bypass_no_key_deletion(self):
        for side in ("source", "dest"):
            st = load(f"{side}-teardown.json")
            allowed = {x for s in st if s["Effect"] == "Allow" for x in acts(s)}
            denied = {x for s in st if s["Effect"] == "Deny" for x in acts(s)}
            self.assertFalse(allowed & self.FORBIDDEN, side)
            self.assertTrue(self.FORBIDDEN <= denied, side)
            self.assertIn("iam:*", denied)
            self.assertFalse({a for a in allowed if a.startswith("iam:") or a.endswith(":*")}, side)
            for s in st:
                if s["Effect"] == "Allow" and s["Resource"] == "*":
                    self.assertLessEqual(acts(s), self.NO_RESOURCE, (side, s["Sid"]))

    def test_deletes_are_scoped_to_project_names(self):
        for side in ("source", "dest"):
            for s in load(f"{side}-teardown.json"):
                if s["Effect"] == "Allow" and acts(s) & {"s3:DeleteBucket", "s3:DeleteObjectVersion", "logs:DeleteLogGroup", "ecr:BatchDeleteImage"}:
                    res = [s["Resource"]] if isinstance(s["Resource"], str) else s["Resource"]
                    for r in res:
                        self.assertRegex(r, r"(esc-?backup|EscBackup|cdk-escbkp)", (side, s["Sid"], r))

    def test_workflow_is_manual_confirmed_main_only_and_pinned(self):
        import re
        with open(os.path.join(ROOT, ".github", "workflows", "teardown.yml")) as f:
            text = f.read()
        on = text.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
        self.assertIn("workflow_dispatch:", on)
        for trigger in ("push:", "pull_request", "schedule:", "workflow_run", "workflow_call"):
            self.assertNotIn(trigger, on)
        self.assertIn('"destroy esc-s3-backup"', text)
        self.assertIn("refs/heads/main", text)
        self.assertEqual(text.count("environment: production"), 2)
        self.assertEqual(text.count("id-token: write"), 2)  # only the two AWS jobs
        for line in re.findall(r"uses: (\S+)", text):
            self.assertRegex(line, r"@[0-9a-f]{40}$", line)

    def test_trust_of_the_teardown_role_pins_the_workflow_file(self):
        with open(os.path.join(HERE, "setup-oidc.sh")) as f:
            text = f.read()
        self.assertIn("job_workflow_ref", text)
        self.assertIn("/.github/workflows/teardown.yml@refs/heads/main", text)

    def test_cleanup_survives_quiet_delete_with_no_output(self):
        """A quiet bulk delete prints nothing on success; the script must count 0 errors, not crash."""
        import subprocess
        import tempfile
        stub = """#!/bin/bash
case "$1 $2" in
  "s3api list-buckets") echo bucket-a ;;
  "s3api list-object-versions") echo '{"Versions":[{"Key":"k","VersionId":"v"}]}' ;;
  "sts get-caller-identity") echo 111111111111 ;;
  "ecr list-images") echo '[]' ;;
esac
"""
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "aws"), "w") as f:
                f.write(stub)
            os.chmod(os.path.join(d, "aws"), 0o755)
            env = dict(os.environ, PATH=d + os.pathsep + os.environ["PATH"], AWS_REGION="eu-west-1", RUNNER_TEMP=d)
            for side in ("source", "dest"):
                r = subprocess.run(["bash", os.path.join(HERE, "teardown-cleanup.sh"), "clean", side],
                                   env=env, capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, (side, r.stderr))
                self.assertIn("Bucket bucket-a: deleted", r.stdout)


class ForceDestroy(unittest.TestCase):
    """scripts/force-destroy.sh with a stubbed aws: a dry run changes nothing, and acting needs the typed confirmation."""
    STUB = r"""#!/bin/bash
echo "$*" >> "$STUB_LOG"
shift 4 # --profile P --region R
case "$1 $2" in
  "sts get-caller-identity") echo '{"Account":"111111111111","Arn":"arn:aws:sts::111111111111:assumed-role/esc-backup-admin/me"}' ;;
  "s3api list-buckets") printf 'esc-backup-dst-111111111111-eusc-de-east-1-v2\tescbackupdest-accesslogs-abc\tunrelated-bucket\n' ;;
  "s3api head-bucket") exit 255 ;;
  "s3api list-object-versions") echo '{"Versions":[{"Key":"k","VersionId":"v"}]}' ;;
  "cloudformation describe-stacks") case "$*" in *EscBackupDest*) echo CREATE_COMPLETE ;; *) exit 255 ;; esac ;;
  "logs describe-log-groups") case "$*" in *EscBackupDest-*) echo EscBackupDest-JobLogs ;; esac ;;
  "ecr describe-repositories") printf 'cdk-escbkp-container-assets-1-r\tother-repo\n' ;;
  "iam list-roles") echo '{"Roles":[
    {"RoleName":"esc-s3-backup-dest-github-deploy","Path":"/","AssumeRolePolicyDocument":{}},
    {"RoleName":"esc-backup-copy-job","Path":"/","AssumeRolePolicyDocument":{}},
    {"RoleName":"esc-backup-admin","Path":"/","AssumeRolePolicyDocument":{}},
    {"RoleName":"esc-backup-break-glass","Path":"/break-glass/","AssumeRolePolicyDocument":{}},
    {"RoleName":"other-ci","Path":"/","AssumeRolePolicyDocument":{"s":"arn:aws:iam::1:oidc-provider/token.actions.githubusercontent.com"}}]}' ;;
  "iam list-policies") echo arn:aws:iam::111111111111:policy/esc-s3-backup-dest-boundary ;;
  "iam list-open-id-connect-providers") echo arn:aws:iam::111111111111:oidc-provider/token.actions.githubusercontent.com ;;
  "kms list-keys") echo key1 ;;
  "kms list-resource-tags") echo 1 ;;
  "kms describe-key") echo Enabled ;;
  "kms list-aliases") echo alias/esc-backup-dst ;;
esac
exit 0
"""
    CONFIRM = "force destroy esc-s3-backup\n"

    def run_script(self, args, stdin=""):
        import subprocess
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "aws"), "w") as f:
                f.write(self.STUB)
            os.chmod(os.path.join(d, "aws"), 0o755)
            log = os.path.join(d, "calls.log")
            env = {k: v for k, v in os.environ.items() if not k.startswith(("SRC_", "DST_"))}
            env.update(PATH=d + os.pathsep + env["PATH"], STUB_LOG=log)
            r = subprocess.run(["bash", os.path.join(HERE, "force-destroy.sh"), *args],
                               env=env, input=stdin, capture_output=True, text=True)
            calls = []
            if os.path.exists(log):
                with open(log) as f:
                    calls = f.read().splitlines()
        return r, calls

    ARGS = ["--side", "dest", "--dst-profile", "p", "--dst-region", "r"]
    MUTATING = ("delete-", "schedule-", "abort-", "put-", "detach-", "cancel-", "remove-")

    def changes(self, calls):
        return [c for c in calls if c.split()[2].startswith(self.MUTATING)]

    def test_dry_run_changes_nothing(self):
        r, calls = self.run_script(self.ARGS)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.changes(calls), [])
        self.assertIn("would: schedule KMS key key1", r.stdout)
        self.assertIn("would: delete IAM role esc-s3-backup-dest-github-deploy", r.stdout)
        self.assertNotIn("unrelated-bucket", r.stdout)
        self.assertNotIn("break-glass", "".join(c for c in r.stdout.splitlines() if "would:" in c))

    def test_yes_needs_the_typed_confirmation(self):
        for typed in ("", "yes\n", "force destroy\n"):
            r, calls = self.run_script([*self.ARGS, "--yes"], typed)
            self.assertEqual(r.returncode, 1, typed)
            self.assertEqual(self.changes(calls), [], typed)

    def test_confirmed_run_bypasses_governance_and_spares_break_glass_and_caller(self):
        r, calls = self.run_script([*self.ARGS, "--yes"], self.CONFIRM)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)  # the GitHub provider stays: another role trusts it
        self.assertTrue(any("s3api delete-objects" in c and "--bypass-governance-retention" in c for c in calls))
        self.assertTrue(any("s3api delete-bucket --bucket esc-backup-dst-" in c for c in calls))
        self.assertTrue(any("kms schedule-key-deletion --key-id key1 --pending-window-in-days 7" in c for c in calls))
        self.assertTrue(any("iam delete-role --role-name esc-s3-backup-dest-github-deploy" in c for c in calls))
        self.assertFalse(any("esc-backup-break-glass" in c and "delete" in c for c in calls))
        self.assertFalse(any("delete-role --role-name esc-backup-admin" in c for c in calls))
        self.assertFalse(any("delete-open-id-connect-provider" in c for c in calls))
        self.assertIn("still trusted by other roles (other-ci)", r.stdout)
        self.assertFalse(any("legal-hold" in c for c in calls))

    def test_flags_are_required(self):
        r, calls = self.run_script(["--side", "dest"])
        self.assertEqual(r.returncode, 2)
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
