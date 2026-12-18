# GEPER on AWS (Mumbai, `ap-south-1`): one host, start to finish

This is the guide a developer follows to put GEPER on AWS for the **synthetic investor demo**, with every piece in India. It
stitches together what the repository already has (the clinical stack, the engine, the one-site proxy, the reviewed S3 policies,
the smoke checks) and the AWS-specific files added with it. Follow the steps in order; each one says what it needs from the step
before.

**Status, honestly.** The files here were validated with `docker compose config`, unit tests and CI's real-nginx proxy test. **None
of it has been run on a real AWS account, a real EC2 instance, a real S3 bucket or a real SMTP server** by the change that wrote it.
The first real run is yours, and step 11's smoke test is how you know it worked. Anything that fails there is a finding to report,
not something to work around.

**Synthetic data only.** This setup marks the deployment as `test` and the database as non-production. No patient data goes on it.
Moving to real patients is a different deployment (fresh database, `production`, the decisions in "Before real patients" below).

## What you are building

```
                      Internet (Security Group: 443/80 from the demo venue's address; SSH from yours, or SSM only)
                                         │
                   Elastic IP ── demo.geper.in (DNS A record)
                                         │
  EC2 instance (ap-south-1), encrypted EBS, instance role "geper-ec2-host"
  ┌──────────────────────────────────────┴───────────────────────────────────────────────────────────────┐
  │ staff-portal-proxy (nginx, TLS)  :443/:80 ── the ONLY public listener                                │
  │    /staff/*                 -> the pinned hospital portal release (static files)                     │
  │    /soma, /api, /static, /ext -> soma-web (only with Soma, docker-compose.aws.soma.yml)              │
  │    everything else          -> clinical-api :8000                                                    │
  │ clinical-api        127.0.0.1:8000   clinical-platform (operators + GEPER support) 127.0.0.1:8001    │
  │ clinical-db (PostgreSQL 16 + pgvector, no published port)                                            │
  │ processing-api 127.0.0.1:8100, processing-worker, processing-retry-worker  (the Bij AI engine)       │
  │ analysis-request-sender (staff analysis requests -> engine)                                          │
  │ [Soma: ollama, soma-stt, soma-tts, soma-web on the GPU, network geper-edge]                          │
  └──────────────────────────────────────────────────────────────────────────────────────────────────────┘
        │ instance role                         │ instance role (PUT only)          │ instance role (read)
  S3: report bucket (Object Lock, SSE-KMS)   S3: backup bucket               Secrets Manager: geper/demo/*
```

Everything runs as **one Compose project** (`deployment/aws/geper-compose.sh`), so the engine can reach the clinical database on
the same machine. That is the change `docker-compose.aws.yml` makes, with the other gaps it closes listed at the top of that file.

### Choices made, and why

| Question | Choice for the demo | Why, and when to change it |
|---|---|---|
| One host or several | **One EC2 instance** | Fastest to stand up in two days; the engine's submission store is a SQLite file and must be on one host anyway (docs/PROCESSING_DEPLOYMENT.md, "Limitations"). |
| Instance | **`g6.4xlarge`** (16 vCPU, 64 GB, one NVIDIA L4 24 GB) with Soma; **`m7i.4xlarge`** (16 vCPU, 64 GB) without Soma | The engine worker is allowed 24 GB and the database 4 GB; Soma's Gemma 4 26B plus voice needs a 24 GB GPU (soma-chatbot/docs/LAPTOP_AND_CLOUD_GPU.md). Check the price in the console before launching. A new account may need a **G-instance vCPU quota increase** (Service Quotas, "Running On-Demand G and VT instances", ask for 16) — ask today, it can take a day. |
| Disk | **300 GB gp3, encrypted** (default EBS encryption on) | Images (~12 GB), engine models and caches, Soma models (~25 GB), VCFs, database. |
| Database | **The bundled PostgreSQL container**, on the encrypted EBS volume, nightly dump to S3 | It is the path every test and rehearsal in this repository ran (`docker-compose.clinical.yml`, profile `with-db`). Amazon RDS for PostgreSQL 16 is the better home for real patients (managed backups, point-in-time recovery, Multi-AZ), but it has **never** been run with GEPER's role and migration model; `scripts/managed_pg_preflight.py` and `scripts/managed_pg_compat/check_managed_pg.py` exist to test that first. Not a two-day job. |
| Report store | **S3 with Object Lock, `GOVERNANCE`, SSE-KMS**, a bucket for the demo only | The service will not release a report without it (D-07). `COMPLIANCE` cannot be undone by anyone, so it is not for a throw-away demo bucket; the real bucket's mode and retention are founder/Legal decisions. |
| Secrets | **AWS Secrets Manager**, pulled to files at `/srv/geper/secrets` (mode 600) | The stack reads secrets as files only. Nothing secret is in git, in `.env.aws` or in an image. |
| Support console | **Not public**: the platform service on 127.0.0.1:8001 through an SSH tunnel | The platform plane must not sit behind the hospitals' public proxy (`docker-compose.clinical.yml`, `clinical-platform`). Give it its own host name and proxy later. |

## What only Kislay or the developer can supply

Nothing below can come from the repository. Gather it before step 1.

| # | Item | Who | Notes |
|---|---|---|---|
| 1 | AWS account with billing, MFA on the root user, an admin IAM role or SSO user for the developer | Kislay | Do the work in `ap-south-1` only. |
| 2 | Service Quotas: G-instance vCPUs (16) in `ap-south-1` | Developer | Only for Soma. Request early. |
| 3 | A host name, e.g. `demo.geper.in`, and access to the `geper.in` DNS zone to add one A record | Kislay | Let's Encrypt needs the record to point at the Elastic IP before step 7. |
| 4 | The demo venue's public IP address (or a small range) | Kislay | It goes in the Security Group and in `CLINICAL_STAFF_SETUP_NETWORKS`. |
| 5 | Amazon SES SMTP credentials for `ap-south-1`, with `geper.in` verified in SES and production access requested (section "Email through Amazon SES") | Kislay (DNS) + developer (SES) | Zoho's Forever Free plan has no SMTP, so GEPER sends through SES; replies still arrive in Zoho. Ask for production access on day one: AWS answers within 96 hours. Without the credentials mail stays off (sign-in codes and support emails are not sent; the demo still works with authenticator codes). |
| 6 | The NCBI API key (account for `dev@geper.in`) | Kislay | Optional; goes in `.env.aws` on the host only. |
| 7 | A tagged release of `Geper-Corporation/geper-hospital-portal`, and its line pasted into `deployment/staff-portal/PORTAL_RELEASE` (a reviewed GEPER change) | Kislay | **Blocker**: until the pin is set the proxy refuses to start (docs/STAFF_PORTAL_DEPLOYMENT.md). |
| 8 | Two people for the two MFA key shares (D-09) | Kislay + developer | Each keeps one share; see step 6. |
| 9 | The update-package signing key | Not needed for this deployment | Only for offline hospital packages (docs/OFFLINE_UPDATES.md); keep it in a hardware key or vault, never on this host. |
| 10 | Soma's voice | Already in the repository | `soma-chatbot/voice_services/voices/soma-male.wav` is the default. Remove it from git history before the repository is shared more widely. |

## Step 1. Network and instance

In the console (or CLI), region **Asia Pacific (Mumbai) `ap-south-1`**:

1. **Default EBS encryption on** (EC2 → Settings → EBS encryption).
2. **Security Group `geper-demo`**: inbound 443 and 80 from the demo venue's IP (item 4) and from your own; 80 must be open to
   `0.0.0.0/0` for the few minutes Let's Encrypt validates in step 7, then narrow it again. SSH 22 from your IP only, or no SSH at all
   and use Systems Manager Session Manager. Outbound: all (the engine downloads models and queries public annotation services).
3. **Launch** Ubuntu Server 24.04 LTS (for Soma: the "Deep Learning Base OSS Nvidia Driver GPU AMI (Ubuntu 24.04)", which has the
   driver and the NVIDIA container toolkit), the instance type from the table, 300 GB gp3 root volume, the Security Group, and
   **IMDSv2 required with hop limit 2**:

   ```bash
   aws ec2 modify-instance-metadata-options --region ap-south-1 --instance-id i-XXXX \
       --http-tokens required --http-put-response-hop-limit 2 --http-endpoint enabled
   ```

   The hop limit of 2 matters: the clinical API reaches S3 with the instance role from **inside a container**, and with the default
   hop limit of 1 a container gets no credentials and every report release fails with `final_artifact_store_unavailable`.
4. **Elastic IP**: allocate one and associate it with the instance. Add the DNS **A record** `demo.geper.in → <Elastic IP>` (item 3).

## Step 2. KMS key, buckets and the instance role (least privilege)

Run these from your laptop with your **admin** credentials (`export AWS_PROFILE=geper-admin AWS_REGION=ap-south-1`). The policies
are the reviewed ones in `docs/review/s3/`, filled in for your account by `deployment/aws/render_policies.py`; read
`docs/review/s3/README.md` for why each action is there.

```bash
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
ADMIN_ARN=arn:aws:iam::$ACCOUNT:role/<your admin role>      # must already exist
BUCKET=geper-demo-reports-ap-south-1-$ACCOUNT
BACKUPS=geper-demo-backups-ap-south-1-$ACCOUNT

# 2a. The report key. Its policy does not name the key itself, so render once with a stand-in ARN just to get the key policy.
python3 -I deployment/aws/render_policies.py --out /tmp/geper-p0 --account-id $ACCOUNT --bucket $BUCKET --lock-mode GOVERNANCE \
    --kms-key-arn arn:aws:kms:ap-south-1:$ACCOUNT:key/stand-in --admin-principal-arn $ADMIN_ARN --backup-bucket $BACKUPS
aws iam create-role --role-name geper-ec2-host --assume-role-policy-document file:///tmp/geper-p0/host_role_trust.json
KEY_ARN=$(aws kms create-key --description "GEPER demo final reports" --policy file:///tmp/geper-p0/kms_key_policy.json \
    --query KeyMetadata.Arn --output text)
aws kms enable-key-rotation --key-id $KEY_ARN
aws kms create-alias --alias-name alias/geper-demo-reports --target-key-id $KEY_ARN

# 2b. Every policy, for real.
python3 -I deployment/aws/render_policies.py --out ./geper-policies --account-id $ACCOUNT --bucket $BUCKET --lock-mode GOVERNANCE \
    --kms-key-arn $KEY_ARN --admin-principal-arn $ADMIN_ARN --backup-bucket $BACKUPS --secrets-prefix geper/demo

# 2c. The report bucket: Object Lock can ONLY be enabled at creation.
aws s3api create-bucket --bucket $BUCKET --region ap-south-1 --create-bucket-configuration LocationConstraint=ap-south-1 \
    --object-lock-enabled-for-bucket
aws s3api put-public-access-block --bucket $BUCKET --public-access-block-configuration \
    BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
aws s3api put-bucket-ownership-controls --bucket $BUCKET --ownership-controls 'Rules=[{ObjectOwnership=BucketOwnerEnforced}]'
aws s3api put-bucket-encryption --bucket $BUCKET --server-side-encryption-configuration \
    "{\"Rules\":[{\"ApplyServerSideEncryptionByDefault\":{\"SSEAlgorithm\":\"aws:kms\",\"KMSMasterKeyID\":\"$KEY_ARN\"},\"BucketKeyEnabled\":true}]}"
aws s3api put-object-lock-configuration --bucket $BUCKET --object-lock-configuration \
    '{"ObjectLockEnabled":"Enabled","Rule":{"DefaultRetention":{"Mode":"GOVERNANCE","Days":1}}}'
aws s3api put-bucket-policy --bucket $BUCKET --policy file://geper-policies/bucket_policy.json
# No lifecycle expiration rule (docs/review/s3/README.md item 8). Account-level Block Public Access: S3 console -> "Block Public Access settings for this account" -> all on.

# 2d. The backup bucket: versioned, private, SSE-S3, old versions removed after 30 days.
aws s3api create-bucket --bucket $BACKUPS --region ap-south-1 --create-bucket-configuration LocationConstraint=ap-south-1
aws s3api put-public-access-block --bucket $BACKUPS --public-access-block-configuration \
    BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
aws s3api put-bucket-versioning --bucket $BACKUPS --versioning-configuration Status=Enabled
aws s3api put-bucket-encryption --bucket $BACKUPS --server-side-encryption-configuration \
    '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}'
aws s3api put-bucket-lifecycle-configuration --bucket $BACKUPS --lifecycle-configuration \
    '{"Rules":[{"ID":"expire-old","Status":"Enabled","Filter":{"Prefix":"db/"},"Expiration":{"Days":30},"NoncurrentVersionExpiration":{"NoncurrentDays":30},"AbortIncompleteMultipartUpload":{"DaysAfterInitiation":7}}]}'

# 2e. The host role: exactly the report store's calls, read-only secrets, put-only backups. Then attach it to the instance.
aws iam put-role-policy --role-name geper-ec2-host --policy-name geper-host --policy-document file://geper-policies/host_role_policy.json
aws iam attach-role-policy --role-name geper-ec2-host --policy-arn arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore   # Session Manager
aws iam create-instance-profile --instance-profile-name geper-ec2-host
aws iam add-role-to-instance-profile --instance-profile-name geper-ec2-host --role-name geper-ec2-host
aws ec2 associate-iam-instance-profile --instance-id i-XXXX --iam-instance-profile Name=geper-ec2-host

# 2f. Check the bucket against the reviewed checklist (read-only), with your admin credentials.
python3 -I scripts/run_artifact_store_contract.py doctor --bucket $BUCKET --region ap-south-1 --expect-lock-mode GOVERNANCE --staging-days 1
```

The doctor needs `boto3` on your laptop (`pip install boto3`). Expect a WARN for access logging; switch on CloudTrail S3 data
events for the report bucket if you want it to pass (docs/review/s3/README.md, item 9).

## Step 3. Prepare the host

Connect (`aws ssm start-session --target i-XXXX` or SSH), then:

```bash
# Docker Engine and the Compose plugin from Docker's own repository (https://docs.docker.com/engine/install/ubuntu/), the AWS CLI v2, git.
sudo apt-get update && sudo apt-get install -y ca-certificates curl git python3 unzip jq
# ... Docker's install steps from the page above, then:
sudo usermod -aG docker "$USER" && newgrp docker
curl -fsSL https://awscli.amazonaws.com/awscli-exe-linux-x86_64.zip -o /tmp/awscli.zip && unzip -q /tmp/awscli.zip -d /tmp && sudo /tmp/aws/install

sudo mkdir -p /srv/geper/{secrets,vcf,demo,letsencrypt} && sudo chown "$USER": /srv/geper /srv/geper/secrets /srv/geper/demo
chmod 700 /srv/geper/secrets /srv/geper/demo
sudo chown 10002:10002 /srv/geper/vcf && sudo chmod 755 /srv/geper/vcf

git clone git@github.com:Geper-Corporation/GEPER.git ~/GEPER && cd ~/GEPER   # private repository: read-only deploy key, below
cp .env.aws.example .env.aws && chmod 600 .env.aws     # then fill in every <placeholder> (CLINICAL_UID/GID: `id -u`, `id -g`)
```

GEPER is a private repository, so the host clones it with a read-only **deploy key**: on the host run
`ssh-keygen -t ed25519 -N '' -f ~/.ssh/geper_deploy -C geper-aws`, add `~/.ssh/geper_deploy.pub` under GEPER's Settings →
Deploy keys (leave "Allow write access" off), and point SSH at it with a `Host github.com` entry in `~/.ssh/config`
(`IdentityFile ~/.ssh/geper_deploy`, `IdentitiesOnly yes`). The key reads this one repository and nothing else.

For Soma on a GPU instance, `nvidia-smi` must show the L4, and `docker run --rm --gpus all ubuntu nvidia-smi` must too.

## Step 4. Build the images

```bash
cd ~/GEPER
docker build -f clinical/Dockerfile.slim --target runtime -t geper-clinical:slim .   # the clinical API image, a few minutes
docker build -t geper:latest .                                                        # the engine image: ~6 GB, about 10 minutes
```

## Step 5. The hospital portal release

```bash
GEPER_STAFF_PORTAL_TOKEN="$(cat /srv/geper/secrets/staff_portal_read_token)" \
  python3 -I shared/staff_portal_release.py fetch --out /srv/geper/staff-portal-release --replace
```

The portal repository is private, so the download needs a read-only token: a fine-grained GitHub token whose only access is
"Contents: read" on `Geper-Corporation/geper-hospital-portal`, kept in `/srv/geper/secrets/staff_portal_read_token` (mode 600)
and in Secrets Manager. The token is only sent to GitHub's API, never to the storage GitHub redirects the file to. Without a
token, copy the release file to the host and add `--from-file geper-hospital-portal-vX.Y.Z.tar.gz`; the same checks apply.

This refuses while `deployment/staff-portal/PORTAL_RELEASE` reads `unpinned` (item 7).

## Step 6. Secrets

All secrets are files in `/srv/geper/secrets`. Create them once, then keep a copy in Secrets Manager so a rebuilt host can get them back.

```bash
cd ~/GEPER
export CLINICAL_SECRETS_DIR=/srv/geper/secrets
scripts/clinical-secrets.sh                      # 14 files: database passwords and DSNs (host clinical-db); never prints a value
scripts/clinical-secrets.sh --check

# The MFA key, as two shares (D-09). Custodian A and custodian B each keep ONE share somewhere only they control afterwards.
docker run --rm -u "$(id -u):$(id -g)" -v /srv/geper/secrets:/out --entrypoint python geper-clinical:slim \
    -m clinical.key_custody split --generate --share-a /out/clinical_totp_key_share_a --share-b /out/clinical_totp_key_share_b
docker run --rm -u "$(id -u):$(id -g)" -v /srv/geper/secrets:/out:ro --entrypoint python geper-clinical:slim \
    -m clinical.key_custody verify --share-a /out/clinical_totp_key_share_a --share-b /out/clinical_totp_key_share_b

# The SES SMTP password (item 5, section "Email through Amazon SES"), without it appearing in shell history: `off` until you have it.
( umask 077; read -rs -p "SES SMTP password (or off): " p && printf '%s\n' "$p" > /srv/geper/secrets/clinical_smtp_password; echo )
# The engine keys file starts empty-but-valid; deployment/aws/demo-setup.sh fills it.
( umask 077; printf '\n' > /srv/geper/secrets/analysis_sender_api_keys )
# GEPER support's signing key for ticket files from hospitals on their own servers (64 random hex characters). Made ONCE: changing it
# later changes every hospital's key. It goes to Secrets Manager with the push below and is never copied anywhere else.
( umask 077; set -C; head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n' > /srv/geper/secrets/clinical_support_exchange_master_key; echo >> /srv/geper/secrets/clinical_support_exchange_master_key )
# The two files the engine's containers (uid 10002) read.
sudo chown 10002:10002 /srv/geper/secrets/clinical_worker_dsn /srv/geper/secrets/analysis_sender_api_keys
```

Then, **from a session with your admin credentials** (not the instance role, which can only read):

```bash
GEPER_SECRETS_PREFIX=geper/demo deployment/aws/secrets-sync.sh push     # creates geper/demo/<file> for each file; prints names only
```

The two key shares are not pushed by default (each belongs to one custodian). On a rebuilt host: `deployment/aws/secrets-sync.sh pull`
(the instance role can do this), then the two custodians put their shares back.

## Step 7. TLS certificate

With the DNS record pointing at the Elastic IP and port 80 open (step 1):

```bash
deployment/aws/tls-certificate.sh issue dev@geper.in
( crontab -l 2>/dev/null; echo "17 3 * * 1 $HOME/GEPER/deployment/aws/tls-certificate.sh renew >> /srv/geper/tls.log 2>&1" ) | crontab -
```

The renewal stops the proxy for a few seconds once a week. Narrow port 80 in the Security Group again afterwards if you want; renewal
then needs it open for its minute.

## Step 8. Start the stack

```bash
deployment/aws/geper-compose.sh up -d          # database -> roles and migrations -> API, platform, engine, sender, proxy
deployment/aws/geper-compose.sh ps
curl -s http://127.0.0.1:8000/readyz           # {"status":"ready","database":"ok","schema":"ok"}
```

What happens on first start: `clinical-init` creates the database roles, applies every migration in order and verifies the schema;
`clinical-platform-init` gives the platform role its login; nothing else starts if either fails. A `/readyz` that is not ready names
its reason (for example `totp_key_custody_misconfigured`, `database_tls_not_enforced`, `staff_setup_networks_invalid`); fix that
setting and run `up -d` again. Logs: `deployment/aws/geper-compose.sh logs -f clinical-api` (bounded: five files of 10 MB per container).

**Migrations later.** A new GEPER version: `git pull`, rebuild the two images (step 4), `deployment/aws/geper-compose.sh up -d`.
`clinical-init` applies the new migrations before the API starts. Take a backup first (step 10).

## Step 9. Investor demo data

```bash
deployment/aws/demo-setup.sh dev@geper.in
```

It refuses unless `.env.aws` is the synthetic demo (`test`, the synthetic switch, data class `synthetic`), then: marks the database
non-production, creates the first platform operator, creates two hospitals named **"[SYNTHETIC DEMO] …"** with an Administrator,
Orderer, Lab technician, Interpreter, Approver and Auditor each (addresses end in `.invalid`), gives each hospital an engine key, and
puts the synthetic test VCF `geper/test_data/nuclear_test.vcf` in each hospital's folder as `/data/vcf/<hospital id>/demo-sample.vcf`.
Every demo login (email, password, authenticator secret) is in `/srv/geper/demo/demo_credentials.json` (mode 600): add the secrets to
an authenticator app on the demo laptop, and delete the file with the demo.

**The synthetic banner.** Synthetic data can be approved and shown only because all three conditions hold: `test` environment, the
switch, and the database marker this step sets (`clinical/deployment_environment.py`). Every report from it carries the synthetic
labelling; the hospital names carry `[SYNTHETIC DEMO]`. The staff portal's own banner is the portal release's job.

**The demo flow** (in the staff portal at `https://demo.geper.in/staff/`): Orderer places an order → Lab technician records the
sample and QC → Lab technician requests an analysis with the VCF path `/data/vcf/<hospital id>/demo-sample.vcf` → the sender hands it
to the engine (watch `deployment/aws/geper-compose.sh logs -f analysis-request-sender processing-worker`) → Interpreter reviews →
Approver signs off → the final report is written to the S3 report bucket under Object Lock. The engine's first run downloads its
models and is slow; do one complete run the day before the demo.

## Step 10. Backups and logs

```bash
( crontab -l 2>/dev/null; echo "30 2 * * * GEPER_BACKUP_BUCKET=geper-demo-backups-ap-south-1-ACCOUNT $HOME/GEPER/deployment/aws/backup.sh >> /srv/geper/backup.log 2>&1" ) | crontab -
GEPER_BACKUP_BUCKET=geper-demo-backups-ap-south-1-ACCOUNT deployment/aws/backup.sh    # once now, to see it work
```

The dump streams from the database container straight to S3 over TLS; nothing unencrypted stays on the disk. The host may only add
backups, never read or delete them. **Restore** (admin credentials): download the dump, then
`deployment/aws/geper-compose.sh exec -T clinical-db pg_restore -U postgres -d postgres --create --clean < file.dump` on a stack whose
roles exist (docs/CLINICAL_DEPLOYMENT.md, "Backup and restore", has the full, tested order). Also add a daily **EBS snapshot** policy
(EC2 → Lifecycle Manager), so the whole volume can come back too. For real patients use `python -m clinical.backup_tool` (encrypted
with a key the host does not hold) and a restore drill.

Container logs stay on the host, bounded. If you ship them, use CloudWatch Logs in `ap-south-1` only: the access log holds client
addresses and record identifiers (docs/CLINICAL_DEPLOYMENT.md, "Logs and privacy").

## Step 11. Smoke test

```bash
python3 -I scripts/aws_smoke_test.py --public-host demo.geper.in --credentials /srv/geper/demo/demo_credentials.json
# once, the first time: also send one test email, write throw-away locked objects to the demo bucket, and run the engine once
python3 -I scripts/aws_smoke_test.py --public-host demo.geper.in --credentials /srv/geper/demo/demo_credentials.json \
    --mail-to dev@geper.in --s3-write --analysis
```

| Check | What it proves |
|---|---|
| `site.*` | https works, `/healthz` and `/readyz` through the proxy, the four security headers, `/auth/me` is 401 unauthenticated, no API docs exposed, no server version leaked |
| `staff.portal` | the pinned portal is served at `/staff/` |
| `ready.*` | the clinical API (database and schema), the platform service and the engine API each report ready |
| `containers.*` | every long-running container is running and healthy |
| `signin.*` | the demo Administrator signs in with password and authenticator code, `/auth/me` answers, sign-out works |
| `mail` | the SMTP account connects, verifies TLS and logs in (no message unless `--mail-to`); WARN if mail is off |
| `support` | the platform service has GEPER support's signing key (not printed) and can write its inbox volume; WARN if the key file holds `off` |
| `s3` | the instance role can write, read back, extend retention and place/release a legal hold on the report bucket (the store contract, retention 1 day). **Writes undeletable objects until they expire**: demo bucket only |
| `analysis` | the engine runs to completion on the synthetic test VCF inside the worker container |

It exits 1 if any check FAILED. Each failing line names what to fix.

## Email through Amazon SES

GEPER's mail (support ticket emails, staff alerts, sign-in codes, staff password links and, once switched on, patient emails) leaves
through Amazon SES's SMTP interface in `ap-south-1`, as `support@geper.in`. The `geper.in` mailbox stays on Zoho Mail: the domain's MX
records are not touched, so replies to `support@geper.in` keep arriving in the Zoho inbox. The code needs nothing SES-specific; it
connects with STARTTLS on 587 like any SMTP server. Nothing here has been run against a real SES account by the change that wrote it.

Every step below is in the SES console, region **Asia Pacific (Mumbai)**. SES settings are per region: an identity, SMTP credentials
or production access in another region does nothing here.

1. **Verify the domain (Easy DKIM).** Configuration → Identities → Create identity → *Domain* → `geper.in`. Leave DKIM on *Easy DKIM*,
   RSA 2048-bit, signatures enabled. In the same form, turn on *Use a custom MAIL FROM domain* with `mail.geper.in` and *Behavior on MX
   failure* = *Use default MAIL FROM domain*. Create the identity.
2. **Add the DNS records at the `geper.in` DNS host** (the identity's Authentication tab → *Publish DNS records*, or *Download .csv
   record set*). Add them **alongside** Zoho's records; remove or edit none of Zoho's:

   | Name | Type | Value | Why |
   |---|---|---|---|
   | `<token1>._domainkey.geper.in` (three of these) | CNAME | `<token1>.dkim.<regional zone>.amazonses.com` (copy each exactly from the console) | Easy DKIM. A different selector from Zoho's DKIM record, so both stay valid. When SES sees all three, the domain shows *Verified*. |
   | `mail.geper.in` | MX | `10 feedback-smtp.ap-south-1.amazonses.com` | SES's bounce address (the custom MAIL FROM). Exactly one MX on this name. |
   | `mail.geper.in` | TXT | `"v=spf1 include:amazonses.com ~all"` | SPF for SES. |

   **SPF.** Do not add `include:amazonses.com` to the SPF record on `geper.in` itself. SES's SPF check is made against the MAIL FROM
   (envelope) domain, which is now `mail.geper.in`, so SES gets its own SPF record there and Zoho's SPF record on `geper.in` stays as
   it is. A domain may have only one SPF record, which is why SES's goes on the subdomain. `mail.geper.in` must not be used to send or
   receive mail itself.

   **DMARC.** If `geper.in` has a DMARC record, SES mail passes it through the SES DKIM signature on `geper.in`, and through SPF too,
   because `mail.geper.in` is a subdomain of the From domain (relaxed alignment, the default). If there is none yet, add one once both
   Zoho and SES mail show `dkim=pass`: start with `_dmarc.geper.in TXT "v=DMARC1; p=none; rua=mailto:support@geper.in"`.

   DNS can take up to 72 hours to be seen. SES emails the AWS account's address when the identity and the MAIL FROM state change.
3. **Request production access the same day.** Account dashboard → *View Get set up page* → *Request production access*: mail type
   *Transactional*, website `https://geper.in`, a contact address (`dev@geper.in`), and the acknowledgement that mail only goes to people
   who asked for it and bounces and complaints are handled. AWS Support answers within 96 hours. Until then the account is in the
   **sandbox**: mail goes only to addresses or domains verified in SES, at most 200 messages a day and 1 a second. For the demo you can
   verify the few addresses that must receive mail (Identities → Create identity → *Email address*).
4. **Create SMTP credentials.** SMTP settings (note the endpoint, `email-smtp.ap-south-1.amazonaws.com`) → *Create SMTP credentials* →
   keep or change the IAM user name → *Create user* → copy the SMTP user name and *Show* the SMTP password. They are shown once only. The
   user name is a 20-character IAM access key id, not an email address; the password is not the IAM secret key. The IAM user gets only
   `ses:SendRawEmail` (policy `AmazonSesSendingAccess`). To change the password later, delete that IAM user and create new credentials.
   Never derive them from temporary credentials or from the instance role.
5. **Store them.** On the host, put the SMTP password in the secret file (step 6) and push it to Secrets Manager:

   ```bash
   ( umask 077; read -rs -p "SES SMTP password: " p && printf '%s\n' "$p" > /srv/geper/secrets/clinical_smtp_password; echo )
   GEPER_SECRETS_PREFIX=geper/demo deployment/aws/secrets-sync.sh push     # from your admin session: updates geper/demo/clinical_smtp_password
   ```

   and in `.env.aws` (never the password):

   ```bash
   CLINICAL_SMTP_HOST=email-smtp.ap-south-1.amazonaws.com
   CLINICAL_SMTP_PORT=587
   CLINICAL_SMTP_USER=<the SES SMTP user name>
   CLINICAL_SMTP_FROM=support@geper.in
   CLINICAL_SUPPORT_MAIL_FROM=support@geper.in
   ```

   **From and replies.** Every email goes out as `support@geper.in`, an address on the verified domain. No Reply-To is set, so a reply
   goes to the From address, and `geper.in`'s MX records send it to Zoho. If `CLINICAL_SMTP_FROM` is left empty the service still uses
   `support@geper.in` (never the SMTP user name, which SES would refuse). The Security Group needs no change: outbound traffic is open,
   and port 587 is not throttled on EC2 the way port 25 is.
6. **Restart and send a test email.**

   ```bash
   deployment/aws/geper-compose.sh up -d
   deployment/aws/geper-compose.sh run --rm --no-deps --entrypoint docker-entrypoint.sh clinical-api python -m clinical.smtp_check
   deployment/aws/geper-compose.sh run --rm --no-deps --entrypoint docker-entrypoint.sh clinical-api \
       python -m clinical.smtp_check --send-to dev@geper.in
   ```

   The first command connects, checks the TLS certificate and logs in, and sends nothing; the second sends one message (in the sandbox,
   `dev@geper.in` must be verified first, or the domain). Check that it arrives, and in the message source (Zoho: *Show original*) that
   it says `dkim=pass` for `geper.in` and `spf=pass` for `mail.geper.in`. The smoke test (step 11, `--mail-to`) does the same check.

## Soma (optional, GPU instance)

```bash
docker network create --subnet 172.30.90.0/24 geper-edge
cd ~/GEPER/soma-chatbot
deploy/prepare-model.sh --auto                     # Gemma 4 26B (or E4B if the GPU is too small) into /srv/soma/ollama
sudo deploy/fetch-voice-models.sh                  # faster-whisper large-v3 and Chatterbox Multilingual, pinned, into /srv/soma/models
SOMA_GEPER_URL=https://demo.geper.in SOMA_PUBLIC_HOST=demo.geper.in docker compose -f deploy/docker-compose.hospital.yml up -d --build
cd ~/GEPER
sed -i 's/^GEPER_WITH_SOMA=.*/GEPER_WITH_SOMA=1/' .env.aws
# Add 172.30.90.0/24 to CLINICAL_STAFF_SETUP_NETWORKS in .env.aws (Soma calls GEPER on the staff member's behalf from there).
deployment/aws/geper-compose.sh up -d staff-portal-proxy clinical-api
```

Staff open `https://demo.geper.in/soma` after signing in to the staff portal. Then, from the soma-web container,
`python scripts/check_model.py --url http://ollama:11434` must pass before anyone uses it. Soma has never had a real GPU run: treat
the first one as the test (soma-chatbot/docs/LAPTOP_AND_CLOUD_GPU.md). Without the voice models, chat still works and voice does not.

## Support console

The GEPER support console is the platform service. It is never on the public proxy. From your laptop:

```bash
ssh -L 8001:127.0.0.1:8001 ubuntu@<Elastic IP>      # or: aws ssm start-session --target i-XXXX --document-name AWS-StartPortForwardingSession --parameters '{"portNumber":["8001"],"localPortNumber":["8001"]}'
```

and use `http://localhost:8001` (its cookie is `Secure`, which browsers allow on localhost) for the API. The support console's screens
(Relay) live in their own repository, `Geper-Corporation/geper-support-console`, and are served from the same host as `/platform/`: give it its
own host name (`support.geper.in`) and its own TLS proxy, restricted to GEPER's addresses (that repository's `deploy/nginx-support.conf`
is a complete example).

What the support backend has on this host: the support emails (the `CLINICAL_SMTP_*` settings and `clinical_smtp_password`, item 5),
the signing key for hospitals' ticket files (`clinical_support_exchange_master_key`, step 6) and the inbox volume
`clinical-support-link`. A hospital on its own servers gets its own key from it, on this host:
`deployment/aws/geper-compose.sh exec clinical-platform python -m clinical.support_exchange hospital-key <hospital id>`; hand that
key to the hospital's installer over a channel you would trust with a password, never by plain email. The support link
(`CLINICAL_SUPPORT_LINK_ORGS`) stays empty until the platform service has its own public host name; until then those hospitals email
their ticket files to support@geper.in.

## Before real patients

This deployment is a demo. These stay open and are not settled by anything here:

* A **fresh** deployment: `CLINICAL_DEPLOYMENT_ENVIRONMENT=production`, the synthetic switch empty, data class `patient`, a new,
  unmarked database. Never convert the demo database.
* The report bucket's lock mode and retention (founder + Legal), a separate production bucket and KMS key, the four separate
  administrative roles instead of one admin (`render_policies.py --breakglass-role-arn ...`).
* RDS (or a reasoned decision to keep the container), proven with the managed-PostgreSQL preflight; encrypted backups with
  `clinical.backup_tool` and a restore drill; the retention purge scheduled.
* The engine's public annotation lookups (gnomAD, ClinGen, UniProt and others) send variant identifiers to services outside India;
  whether that is a transfer under the DPDP Act needs Indian counsel (docs/india_readiness/16_INDIA_HOSTING_PLAN.md, addendum).
* The patient portal ("My GE File", repository `patient-geper`) is not deployed by this guide; its backend routes are in the API.
* Image vulnerability scanning and hash-verified dependencies (docs/CLINICAL_DEPLOYMENT.md, "Not production-ready").
* Remove the founder's voice recording from git history.

## Files

| File | Purpose |
|---|---|
| `docker-compose.aws.yml` | The one-host overlay: engine workers on the database network, the analysis sender, mail and environment settings, GEPER support's signing key and inbox volume |
| `docker-compose.clinical.support-onsite.yml` | Not used here: the overlay for a hospital's own servers (its ticket mode and its own signing key) |
| `docker-compose.aws.soma.yml`, `deployment/aws/nginx-soma/` | Soma's routes on GEPER's host name |
| `.env.aws.example` | Every non-secret setting, with placeholders |
| `deployment/aws/geper-compose.sh` | The one Compose command line |
| `deployment/aws/render_policies.py` | The reviewed IAM, bucket and key policies, filled in for one account |
| `deployment/aws/secrets-sync.sh` | Secret files to and from Secrets Manager |
| `deployment/aws/tls-certificate.sh` | Let's Encrypt certificate for the proxy, and its renewal |
| `deployment/aws/backup.sh` | Nightly database dump to the backup bucket |
| `deployment/aws/demo-setup.sh` | The synthetic investor demo data |
| `scripts/aws_smoke_test.py` | The post-deploy smoke test |
| `clinical/smtp_check.py` | The dry mail check (and one test message with `--send-to`) |
| `soma-chatbot/deploy/fetch-voice-models.sh` | Soma's speech and voice models, pinned |
