#!/usr/bin/env python3
"""Builds docs/architecture.svg (and the PNG when cairosvg is installed).

Icons are read from docs/icons/<name>.svg. They are not stored in the repo: download the
AWS Architecture Icons package from AWS, read its terms, and copy the files you need there.
docs/architecture.svg already has them inlined, so it needs no other file.
Usage: python3 docs/build_diagram.py
"""
import os, re
from xml.sax.saxutils import escape

D = os.path.dirname(os.path.abspath(__file__))
W, H = 1900, 1330
FONT = "font-family=\"Arial, Helvetica, 'DejaVu Sans', sans-serif\""
out = []
_ids = [0]


def icon(name, x, y, size):
    """Inline an official icon at (x, y); ids are made unique per use."""
    s = open(f"{D}/icons/{name}.svg").read()
    vb = re.search(r'viewBox="([^"]+)"', s).group(1)
    inner = s[s.index(">", s.index("<svg")) + 1:s.rindex("</svg>")]
    inner = re.sub(r"<title>.*?</title>", "", inner, flags=re.S)
    _ids[0] += 1
    inner = re.sub(r'id="([^"]+)"', lambda m: f'id="{m.group(1)}-{_ids[0]}"', inner)
    inner = re.sub(r'url\(#([^)]+)\)', lambda m: f'url(#{m.group(1)}-{_ids[0]})', inner)
    inner = re.sub(r'xlink:href="#([^"]+)"', lambda m: f'xlink:href="#{m.group(1)}-{_ids[0]}"', inner)
    out.append(f'<svg x="{x}" y="{y}" width="{size}" height="{size}" viewBox="{vb}">{inner}</svg>')


def text(x, y, lines, size=13, anchor="middle", weight="normal", fill="#16191f"):
    for i, l in enumerate(lines):
        out.append(f'<text x="{x}" y="{y + i * (size + 3)}" text-anchor="{anchor}" font-size="{size}" '
                   f'font-weight="{weight}" fill="{fill}" {FONT}>{escape(l)}</text>')


def node(name, cx, cy, lines, size=48):
    icon(name, cx - size // 2, cy - size // 2, size)
    text(cx, cy + size // 2 + 16, lines)


def group(x, y, w, h, color, label, gicon=None, dash=None, fill="none"):
    d = f' stroke-dasharray="{dash}"' if dash else ""
    out.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" fill="{fill}" stroke="{color}" stroke-width="1.5"{d}/>')
    tx = x + 8
    if gicon:
        icon(gicon, x, y, 36)
        tx = x + 44
    text(tx, y + 23, [label], size=14, anchor="start", weight="bold", fill="#16191f")


def badge(x, y, n):
    out.append(f'<circle cx="{x}" cy="{y}" r="12" fill="#c7511f" stroke="#fff" stroke-width="1.5"/>')
    out.append(f'<text x="{x}" y="{y + 5}" text-anchor="middle" font-size="14" font-weight="bold" fill="#fff" {FONT}>{n}</text>')


def arrow(pts, dashed=False, color="#232f3e", marker="a"):
    d = "M" + " L".join(f"{x},{y}" for x, y in pts)
    ds = ' stroke-dasharray="6 4"' if dashed else ""
    out.append(f'<path d="{d}" fill="none" stroke="{color}" stroke-width="2"{ds} marker-end="url(#{marker})"/>')


out.append(f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" width="{W}" height="{H}" viewBox="0 0 {W} {H}" role="img">')
out.append('<title>esc-s3-backup architecture: commercial S3 to AWS European Sovereign Cloud</title>')
out.append('<defs><marker id="a" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="8" markerHeight="8" orient="auto"><path d="M0,0 L10,5 L0,10 z" fill="#232f3e"/></marker>'
           '<marker id="e" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="8" markerHeight="8" orient="auto"><path d="M0,0 L10,5 L0,10 z" fill="#d13212"/></marker></defs>')
out.append(f'<rect width="{W}" height="{H}" fill="#fff"/>')
text(W // 2, 34, ["esc-s3-backup: S3 (commercial) to AWS European Sovereign Cloud, no long-term key"], size=22, weight="bold")

# ---- partition boxes -------------------------------------------------
GREY = "#7d8998"
group(20, 60, 780, 830, GREY, "Partition aws (commercial)", dash="8 5")
group(1000, 60, 880, 830, GREY, "Partition aws-eusc (European Sovereign Cloud)", dash="8 5")
group(40, 96, 740, 774, "#232f3e", "AWS Cloud", "g-cloud")
group(1020, 96, 840, 774, "#232f3e", "AWS Cloud", "g-cloud")
group(60, 140, 700, 710, "#00a4a6", "Region eu-central-1", "g-region", dash="6 4")
group(1040, 140, 800, 710, "#00a4a6", "Region eusc-de-east-1", "g-region", dash="6 4")
group(80, 184, 660, 646, "#e7157b", "Commercial account", "g-account")
group(1060, 184, 760, 646, "#e7157b", "ESC account", "g-account")

# ---- commercial nodes -------------------------------------------------
SQS, S3S, STSC, ROLE = (650, 270), (650, 470), (650, 650), (440, 650)
node("sqs", *SQS, ["SQS queue", "esc-backup-events"])
node("sqs", 440, 270, ["SQS dead-letter queue", "esc-backup-events-dlq"])
node("s3", *S3S, ["S3 source bucket", "esc-backup-src-*"])
node("kms", 440, 470, ["KMS key", "bucket encryption"])
node("s3", 230, 470, ["S3 access-logs", "bucket"])
node("sts", *STSC, ["STS (commercial)", "AssumeRoleWithWebIdentity"])
node("role", *ROLE, ["IAM role", "esc-backup-reader"])
node("iam", 230, 650, ["IAM OIDC provider", "ESC issuer"])
text(230, 770, ["Source bucket: versioning,", "private, TLS only"], size=12, fill="#545b64")
text(440, 770, ["Reader role: read-only,", "trust = the ESC job role (sub) +", "audience + source region"], size=12, fill="#545b64")
arrow([(S3S[0], S3S[1] - 28), (SQS[0], SQS[1] + 58)])           # 1
badge(S3S[0] + 22, 390, 1)
text(S3S[0] - 14, 385, ["ObjectCreated", "event"], size=11, anchor="end", fill="#545b64")
arrow([(SQS[0] - 28, SQS[1]), (440 + 28, 270)], dashed=True)    # redrive
text(545, 260, ["redrive"], size=11, fill="#545b64")
arrow([(S3S[0] - 28, 470), (440 + 28, 470)], dashed=True)       # kms
arrow([(STSC[0] - 28, 650), (ROLE[0] + 28, 650)])               # STS -> role
text(545, 640, ["assumes"], size=11, fill="#545b64")
arrow([(ROLE[0] - 28, 650), (230 + 28, 650)], dashed=True)      # role -> oidc trust
text(335, 640, ["trusts"], size=11, fill="#545b64")

# ---- ESC nodes --------------------------------------------------------
EB1, EB2, LAM, BAT, JOB = (1130, 250), (1290, 250), (1210, 380), (1450, 380), (1450, 540)
STSE, JROLE, JLOG, S3B = (1250, 670), (1590, 670), (1430, 670), (1750, 540)
node("rule", *EB1, ["EventBridge rule", "every 1 min (dispatch)"])
node("rule", *EB2, ["EventBridge rule", "daily 02:00 UTC (full scan)"])
node("lambda", *LAM, ["Dispatcher Lambda", "esc-backup-copy"], size=56)
node("batch", *BAT, ["AWS Batch job queue", "esc-backup-queue"])
node("fargate", *JOB, ["Fargate job (ARM64)", "esc-backup-copy-job"], size=56)
node("role", *JROLE, ["Job role", "esc-backup-copy-job"])
node("sts", *STSE, ["STS (ESC)", "GetWebIdentityToken"])
node("cloudwatch", *JLOG, ["CloudWatch Logs", "job + flow logs"])
node("s3", *S3B, ["S3 backup bucket", "esc-backup-dst-*", "versioning, private"])
node("kms", 1750, 380, ["KMS key", "bucket encryption"])
node("objectlock", 1610, 380, ["Object Lock", "governance, 30 d"])
node("s3", 1750, 670, ["S3 access-logs", "bucket"])
node("alarm", 1150, 765, ["CloudWatch alarm", "Lambda errors"])
node("sns", 1450, 765, ["SNS topic", "esc-backup-alerts"])
node("rule", 1750, 765, ["EventBridge rule", "Batch job FAILED"])

arrow([(EB1[0] + 10, EB1[1] + 62), (LAM[0] - 14, LAM[1] - 34)])      # 2
arrow([(EB2[0] - 10, EB2[1] + 62), (LAM[0] + 14, LAM[1] - 34)])
badge(1215, 330, 2)
arrow([(LAM[0] + 30, LAM[1]), (BAT[0] - 30, BAT[1])])                 # 3 submit
badge(1330, 380, 3)
text(1330, 362, ["SubmitJob"], size=11, fill="#545b64")
arrow([(BAT[0], BAT[1] + 70), (JOB[0], JOB[1] - 32)])                 # 4 runs
badge(1475, 475, 4)
arrow([(JOB[0] + 32, JOB[1] - 8), (S3B[0] - 30, JOB[1] - 8)])         # 9 put
badge(1560, JOB[1] - 8, 9)
text(1620, JOB[1] + 24, ["multipart PutObject", "(KMS, Object Lock)"], size=11)
arrow([(S3B[0], S3B[1] - 28), (S3B[0], 380 + 58)], dashed=True)
arrow([(S3B[0], S3B[1] + 88), (S3B[0], 670 - 28)], dashed=True)
arrow([(1640, 380 + 70), (S3B[0] - 40, S3B[1] - 30)], dashed=True)
arrow([(JOB[0] + 24, JOB[1] + 72), (JROLE[0] - 20, JROLE[1] - 28)], dashed=True)
text(1560, 625, ["runs as"], size=11, anchor="start", fill="#545b64")
arrow([(JOB[0] - 10, JOB[1] + 72), (JLOG[0], JLOG[1] - 28)], dashed=True)
text(JOB[0] - 50, 655, ["job logs +", "VPC flow logs"], size=11, anchor="end", fill="#545b64")
arrow([(JOB[0] - 40, JOB[1] + 72), (STSE[0] + 24, STSE[1] - 28)])     # 5 token
badge(1345, 630, 5)
arrow([(1150 + 28, 765), (1450 - 28, 765)], marker="e", color="#d13212")
arrow([(1750 - 28, 765), (1450 + 28, 765)], marker="e", color="#d13212")
badge(1300, 747, "!")
badge(1600, 747, "!")

# ---- cross-partition arrows ------------------------------------------
LX = JOB[0] - 30  # Fargate job left edge
def cross(n, gapx, yl, target, dashed=False, rev=False, start=None):
    sx = start if start is not None else LX
    pts = [(sx, yl), (gapx, yl), (gapx, target[1]), target]
    if rev:
        pts = [target, (gapx, target[1]), (gapx, yl), (sx, yl)]
    arrow(pts, dashed=dashed)
    badge(gapx, (yl + target[1]) // 2 if abs(yl - target[1]) > 60 else yl, n)

cross(3, 1040, LAM[1], (SQS[0] + 28, SQS[1] - 16), start=LAM[0] - 30)  # dispatcher reads the queue depth
cross(8, 1000, JOB[1] - 36, (SQS[0] + 28, SQS[1]))                     # ReceiveMessage
cross(10, 960, JOB[1] - 24, (SQS[0] + 28, SQS[1] + 16))                # DeleteMessage
cross(8, 920, JOB[1] - 12, (S3S[0] + 28, S3S[1]))                      # GetObject (ranged)
cross(6, 880, JOB[1], (STSC[0] + 28, STSC[1] - 8))                     # AssumeRoleWithWebIdentity
cross(7, 840, JOB[1] + 12, (STSC[0] + 28, STSC[1] + 8), dashed=True, rev=True)  # temporary credentials

# ---- VPC of the Batch job: plain shapes (there is no icon for them in the package we use) -------------
VX, VY, VW, VH = 1380, 490, 175, 148
out.append(f'<rect x="{VX}" y="{VY}" width="{VW}" height="{VH}" fill="none" stroke="#8c4fff" stroke-width="1.5"/>')
text(JOB[0] + 8, VY + 13, ["VPC 10.77.0.0/24"], size=10, anchor="start", fill="#8c4fff")
out.append(f'<rect x="1490" y="{JOB[1] - 22}" width="58" height="30" fill="#fff" stroke="#8c4fff" stroke-width="1.5"/>')
text(1519, JOB[1] - 9, ["S3 gateway", "endpoint"], size=9, fill="#16191f")

# ---- deploy strip -----------------------------------------------------
group(20, 920, 1860, 290, GREY, "Deploy path: GitHub Actions with OIDC, no stored keys", dash="8 5")
YD = 1060
node("iam", 950, YD, ["GitHub Actions", "branch main only"])
# GitHub has no official AWS icon: neutral box instead of the AWS icon
out.append(f'<rect x="926" y="{YD - 24}" width="48" height="48" fill="#232f3e"/>')
text(950, YD + 6, ["GH"], size=18, weight="bold", fill="#fff")
group(60, 960, 700, 220, "#e7157b", "Commercial account", "g-account")
group(1140, 960, 700, 220, "#e7157b", "ESC account", "g-account")
node("role", 600, YD, ["IAM deploy role", "(commercial)"])
node("cloudformation", 440, YD, ["CloudFormation", "EscBackupSource"])
node("cdk", 280, YD, ["AWS CDK", "qualifier escbkp"])
node("role", 1300, YD, ["IAM deploy role", "(ESC)"])
node("cloudformation", 1460, YD, ["CloudFormation", "EscBackupDest"])
node("cdk", 1620, YD, ["AWS CDK", "qualifier escbkp"])
arrow([(926, YD), (600 + 28, YD)])
arrow([(974, YD), (1300 - 28, YD)])
text(805, YD - 12, ["OIDC"], size=12, weight="bold")
text(1115, YD - 12, ["OIDC"], size=12, weight="bold")
arrow([(600 - 28, YD), (440 + 28, YD)])
arrow([(1300 + 28, YD), (1460 - 28, YD)])

# ---- legend -----------------------------------------------------------
group(20, 1230, 1860, 80, GREY, "Legend", dash=None)
badge(60, 1280, "1")
text(80, 1285, ["Numbered step (see table in README)"], size=12, anchor="start")
arrow([(400, 1280), (460, 1280)])
text(470, 1285, ["Request or data flow"], size=12, anchor="start")
arrow([(660, 1280), (720, 1280)], dashed=True)
text(730, 1285, ["Credentials, response or relation"], size=12, anchor="start")
arrow([(1000, 1280), (1060, 1280)], marker="e", color="#d13212")
text(1070, 1285, ["Error path"], size=12, anchor="start")
text(1860, 1285, ["Icons: AWS Architecture Icons (AWS trademarks, see docs/icons/NOTICE.md)"], size=12, anchor="end", fill="#545b64")
out.append("</svg>")

svg = "\n".join(o for o in out if o)
open(f"{D}/architecture.svg", "w").write(svg)
try:
    import cairosvg
    cairosvg.svg2png(bytestring=svg.encode(), write_to=f"{D}/architecture.png", output_width=2400)
except ImportError:
    print("cairosvg missing: PNG not rendered")
