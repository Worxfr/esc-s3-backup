# Security policy

This project is a demonstration (see the disclaimer in the [README](README.md)). It is maintained by one person, on a best-effort basis.

## Report a vulnerability

Use GitHub private vulnerability reporting: the **Security** tab of this repo, then **Report a vulnerability**. Do not open a public issue for a security problem, and do not put account ids, role ARNs or keys in a report.

Expected answer: within 7 days. There is no bug bounty.

## Supported versions

Only the latest commit of `main`.

## Scope

In scope: the CDK code, the IAM policies in `scripts/policies/`, the deploy and teardown workflows, `scripts/` (including `force-destroy.sh`), and the Batch job and dispatcher code.
Out of scope: what an administrator of the AWS account can do by design. The README section "What an account admin can still do" lists it.
