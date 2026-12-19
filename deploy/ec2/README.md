Home Energy Watch on one EC2 instance and one RDS Postgres database.

The live database replacement procedure is documented in `RDS_ENCRYPTED_MULTIAZ_CUTOVER.md`. It is approval-gated because it adds recurring cost and requires a maintenance window.
The current control status and remaining enterprise gates are tracked in `ENTERPRISE_READINESS.md`.

1. Create a small Linux EC2 instance with Docker installed.
2. Create a Postgres RDS instance in the same VPC and security group it so EC2 can reach port `5432`.
   - Keep it private.
   - Enable storage encryption, automated backups, and deletion protection.
   - Use Multi-AZ for a production service that cannot tolerate a single availability-zone outage.
3. Copy `.env.production.example` to `.env.production` and fill in:
   - `POWER_APP_SECRET`
   - `POWER_AUDIT_SIGNING_KEY`
   - `POWER_DATA_ENCRYPTION_KEY`
   - `POWER_DATABASE_URL`
   - `POWER_EMAIL_BACKEND=ses`
   - `POWER_EMAIL_FROM=support@homeenergywatch.com`
   - `POWER_EMAIL_REGION=us-east-1`
   - `POWER_STAFF_MFA_REQUIRED=true` (production requires an authenticator for team members and commission reviewers whatever this says; the setting only has an effect on other environments)
   - `POWER_DATA_DELETION_ENABLED=false` until a retention policy is approved
   - `POWER_DATA_DELETION_POLICY_VERSION` only when that approved policy is ready for use
   - `POWER_BILLING_ENABLED=false` until the Stripe price IDs are installed
   - `STRIPE_SECRET_KEY`
   - `STRIPE_WEBHOOK_SECRET`
   - `STRIPE_PRICE_HOME`
   - `STRIPE_PRICE_HOME_MONTHLY`
   - `STRIPE_PRICE_REVIEW`
4. Create the host folders and give them to the container user. The image runs as the unprivileged `app` user, uid/gid `10001`, so the bind-mounted host folders must be owned (or at least writable) by uid `10001`:

```bash
sudo mkdir -p /opt/home-energy-watch/input /opt/home-energy-watch/output
sudo chown -R 10001:10001 /opt/home-energy-watch/input /opt/home-energy-watch/output
```

   `scripts/deploy-production.sh deploy` re-applies this `chown` on every deploy before switching images, so files written by older root-run containers are fixed automatically. Run it by hand if you start the service without that script.
5. Install the production systemd units and launch production:

```bash
sudo install -m 0644 deploy/ec2/home-energy-watch.service /etc/systemd/system/home-energy-watch.service
sudo install -m 0644 deploy/ec2/home-energy-watch-utility-sync.service /etc/systemd/system/home-energy-watch-utility-sync.service
sudo install -m 0644 deploy/ec2/home-energy-watch-utility-sync.timer /etc/systemd/system/home-energy-watch-utility-sync.timer
sudo systemctl daemon-reload
sudo systemctl enable --now home-energy-watch
sudo systemctl enable --now home-energy-watch-utility-sync.timer
```

   On first start, if `home-energy-watch:current` does not exist yet, `home-energy-watch-direct.sh` builds it once from the checkout. Later service restarts reuse the existing image and never rebuild; new images come only from `scripts/deploy-production.sh deploy`.

6. Point your DNS at the EC2 public IP:
   - `homeenergywatch.com`
   - `app.homeenergywatch.com`
7. Host Caddy owns public ports 80 and 443. `deploy/ec2/Caddyfile` serves the three Home Energy Watch names and automatically upgrades HTTP to HTTPS. The backend binds only `127.0.0.1:8000`; the release helper aligns `POWER_BIND_ADDRESS` and `POWER_WEB_PORT` before restarting it, then reloads Caddy before checking public health. Internal container health checks stay on HTTP port 8000. The manual Compose fallback uses the same fixed loopback binding.
8. Set the public base URLs so billing and cross-host links stay on the right hostname:
   - `POWER_PUBLIC_BASE_URL=https://app.homeenergywatch.com`
   - `POWER_MARKETING_BASE_URL=https://homeenergywatch.com`

Billing uses direct backend Stripe Checkout. Store `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET`, and the yearly `STRIPE_PRICE_HOME` ($99.99) and monthly `STRIPE_PRICE_HOME_MONTHLY` ($9.99) only in the ignored production env file or approved secret store. Each account is billed $9.99 per month or $99.99 per year, chosen at checkout. Checkout remains closed unless `POWER_BILLING_ENABLED=true`; do not enable it until both Stripe Price IDs have been installed for Home Energy Watch. Configure the Stripe webhook endpoint as `https://app.homeenergywatch.com/stripe/webhook`.

Set `POWER_ENV=production`, use a unique `POWER_APP_SECRET` of at least 32 characters, and generate a dedicated Fernet key for `POWER_DATA_ENCRYPTION_KEY`:

```bash
python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Generate a separate random value of at least 32 characters for `POWER_AUDIT_SIGNING_KEY`. Store all three values only in the ignored production env file or approved secret store. The app refuses to start in production when any value is missing or invalid. Keep the audit-signing key stable across deploys; changing it invalidates verification of existing audit records. Set `POWER_TRUST_PROXY=true` only when the container is behind the configured reverse proxy or load balancer.

The production Postgres URL must require TLS with `?sslmode=require` or a stricter certificate-verifying mode. Production startup fails when the URL points anywhere other than Postgres or does not require TLS. `sslmode=require` encrypts but does not authenticate the server; prefer `sslmode=verify-full` with the AWS RDS CA bundle. Because `.env.production` is read both by bash and by `docker --env-file`, avoid `&` in values: use `?sslmode=verify-full` in the URL and set `PGSSLROOTCERT=/srv/home-energy-watch/input/rds-global-bundle.pem` as its own line, with the bundle from `https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem` saved as `/opt/home-energy-watch/input/rds-global-bundle.pem` on the host.

Production email uses Amazon SES through the EC2 instance role. Verify `homeenergywatch.com` in SES, publish the SES DKIM records in DNS, and use a verified sender in `POWER_EMAIL_FROM`. `POWER_EMAIL_REPLY_TO` is optional. Production startup fails when SES delivery or the sender address is missing.

The app will create or update its tables on startup. Local file uploads and CSV exports stay on the EC2 host under `/opt/home-energy-watch`.

The same app service can answer both hostnames. The apex domain serves the public pages, and the `app.` subdomain serves the working app.

## Authorized deployment path

Production deployment is routed through AWS with the local AWS CLI profile `shawn-admin`. Use that profile to discover and access the live infrastructure, then deploy the current verified build to the live EC2 target. Keep credentials, keys, account numbers, and other secrets out of the repository and out of the command history.

Concise verification:

```bash
AWS_PROFILE=shawn-admin AWS_REGION=us-east-1 aws ec2 describe-instances --filters 'Name=tag:Name,Values=home-energy-watch*' 'Name=instance-state-name,Values=running'
curl -fsS https://app.homeenergywatch.com/health
```

## Releases, image tags, and rollback

`scripts/deploy-production.sh deploy --confirm-production` is the supported release path. It:

1. After local tests and packaging pass, optionally creates an RDS snapshot and waits until it is `available`. Set `HEW_RDS_INSTANCE_ID` (for example `home-energy-watch-pg`) in the operator shell to enable this; when unset the step is skipped with a notice.
2. Ships the clean merged commit to the host, backs up the current source tree, and replaces the application source.
3. Chowns the bind-mounted data folders to uid `10001`.
4. Builds the image once as `home-energy-watch:<git-sha>`. The running service is untouched until this succeeds.
5. Retags the running image as `home-energy-watch:previous`, tags the new image as `home-energy-watch:current` (and `:latest` for older runbooks), restarts `home-energy-watch`, and verifies `/health`.
6. If the restart or health check fails, it retags `:previous` as `:current`, restarts, re-verifies, and exits non-zero with a message saying whether the rollback restored health.

The web service and the utility-sync timer both run `home-energy-watch:current` (override with `HEW_IMAGE` in `.env.production` only for an emergency pin). The image defines a Docker `HEALTHCHECK` on `/health`; read it with `sudo docker inspect --format '{{.State.Health.Status}}' home-energy-watch`.

`scripts/deploy-production.sh rollback --confirm-production [--backup FILE]` restores a source backup, rebuilds it, tags it `:current`, and restarts. See `INCIDENT_RESPONSE.md` for the manual image rollback.

## Scheduled utility sync

The production timer runs the saved utility-connection sync every day at about 2:15 a.m. Eastern time. Install and verify it with:

```bash
sudo systemctl enable --now home-energy-watch-utility-sync.timer
systemctl list-timers home-energy-watch-utility-sync.timer
```

Run the saved utility-connection sync once from the EC2 checkout when an immediate operational check is needed:

```bash
sudo docker run --rm \
  --env-file deploy/ec2/.env.production \
  -v /opt/home-energy-watch/input:/srv/home-energy-watch/input \
  -v /opt/home-energy-watch/output:/srv/home-energy-watch/output \
  -e POWER_INPUT_DIR=/srv/home-energy-watch/input \
  -e POWER_OUTPUT_DIR=/srv/home-energy-watch/output \
  home-energy-watch:current python app.py --sync-utilities
```

To limit the job to one account:

```bash
sudo docker run --rm \
  --env-file deploy/ec2/.env.production \
  -v /opt/home-energy-watch/input:/srv/home-energy-watch/input \
  -v /opt/home-energy-watch/output:/srv/home-energy-watch/output \
  -e POWER_INPUT_DIR=/srv/home-energy-watch/input \
  -e POWER_OUTPUT_DIR=/srv/home-energy-watch/output \
  home-energy-watch:current python app.py --sync-utilities --account-number primary
```

The command exits `0` when all saved connections sync and exits `1` when any connection fails. The app still records per-connection status, last attempt time, last successful sync time, and the latest error so the account page shows what happened after the timer run. Use `journalctl -u home-energy-watch-utility-sync.service` for the job log; do not print environment values while troubleshooting.

## Operational logging

The app writes redacted request logs that include the request ID, route template, response status, elapsed time, and a coarse actor label. Unexpected failures are logged server-side with a traceback and the same request ID so you can match browser symptoms to the server event.

Set these production env vars in the ignored secret file or approved secret store:

- `POWER_LOG_LEVEL=INFO`
- `POWER_LOG_FORMAT=json`

See `INCIDENT_RESPONSE.md` for the recovery checklist and the evidence to capture before making changes.

## Monthly affiliate statements (optional timer)

Partners with activity get one statement email per month. Admins can send them from Admin > Affiliates
("Email last month's statements"); the timer below does the same on the 2nd of each month. Running it
twice is safe: each partner's last statement month is recorded.

```bash
sudo install -m 0644 deploy/ec2/home-energy-watch-affiliate-statements.service /etc/systemd/system/home-energy-watch-affiliate-statements.service
sudo install -m 0644 deploy/ec2/home-energy-watch-affiliate-statements.timer /etc/systemd/system/home-energy-watch-affiliate-statements.timer
sudo systemctl daemon-reload
sudo systemctl enable --now home-energy-watch-affiliate-statements.timer
```

## What the proxy does besides HTTPS

`deploy/ec2/Caddyfile` also: drops addresses only scanners ask for; compresses pages, data and static text; takes usage-file uploads in whole (up to 110 MB, and within 15 minutes) before handing them to the app, so a slow connection does not hold one of the two web workers; and tells the app one address for each visitor. It needs Caddy 2.7 or later. Putting Cloudflare in front is described in [CLOUDFLARE.md](CLOUDFLARE.md).

## Coordinated HTTPS release and rollback

The existing `scripts/deploy-production.sh deploy --confirm-production` workflow validates the candidate Caddyfile and checks that port 8000 is free (or already belongs to the loopback-only web container). Before replacing source, it saves the current Caddyfile, launcher and only the two non-secret port settings in a root-only `https-<timestamp>-<release-sha>` directory alongside source backups. A `<source-backup>.https` link associates the matching proxy rollback. Certificates and `/var/lib/caddy` are never replaced.

After building the release image, the helper promotes it, sets the backend to loopback, restarts the existing service, verifies internal health, then reloads Caddy. This prevents a port-80 collision and makes the new HTTPS upstream active before the public health check. A short handoff interruption is expected.

On failed restart or public health verification, automatic rollback restores the previous image, the matching port settings and launcher, and the old Caddyfile. Caddy releases port 80 before a legacy backend can reclaim it. Source rollback through the existing `rollback --confirm-production --backup ...` command uses the associated proxy backup when present. Restoring a pre-HTTPS configuration also restores its plaintext HTTP exposure; that is an emergency rollback, not a completed fix. No database, customer or billing data is modified by the HTTPS helper.
