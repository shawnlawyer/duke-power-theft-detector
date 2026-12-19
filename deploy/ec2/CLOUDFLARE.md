# Putting Cloudflare in front of Home Energy Watch

Shawn decided on December 18, 2026 to put Cloudflare (or similar) in front of the server to absorb
bot floods. This is the plan for Cloudflare's free plan. AWS WAF was the alternative; it needs a load
balancer or CloudFront in front of the instance and is paid, so it is not what is described here.

Nothing in this file has been done. The server side is ready (see "What the server already does").
The Cloudflare account, the DNS records and the nameserver change are steps for Shawn and Codex.

## What Cloudflare will and will not do

- It hides the server's address and answers floods from its own network before they reach the server.
- It does not replace anything on the server. Sign-in limits, the dropped scanner addresses and the
  security policy stay as they are.
- On the free plan it gives one rate limiting rule (per address, counted over 10 seconds, blocking
  for 10 seconds), five custom rules, and "Under Attack Mode" as an emergency switch.

## What the server already does

`deploy/ec2/Caddyfile`:

- Connections from Cloudflare's published ranges are believed when they name the visitor in
  `CF-Connecting-IP`. Nobody else is. The app is passed exactly one address for the visitor, so
  sign-in limits keep counting per real visitor instead of per Cloudflare server.
- This needs Caddy 2.7 or later (`client_ip_headers` and `{client_ip}`). It was validated with 2.8.4.
  **Check `caddy version` on the server before releasing.** The release script validates the file
  with the server's own Caddy and rolls back if it is refused.
- With Cloudflare not in front, none of this has any effect.

Checked with a real Caddy 2.8.4 running this file against a stand-in app:

| Connection | Headers sent | Address the app was told |
|---|---|---|
| Direct | none | the connecting address |
| Direct | forged `CF-Connecting-IP` and `X-Forwarded-For` | the connecting address |
| From a trusted range | `CF-Connecting-IP: 203.0.113.9`, forged `X-Forwarded-For` | 203.0.113.9 |
| From a trusted range | `CF-Connecting-IP: 2001:db8::77` | 2001:db8::77 |
| From a trusted range | no `CF-Connecting-IP` | the connecting address |

## Steps

### 1. Record what DNS looks like now (Codex)

Export every record for homeenergywatch.com from wherever DNS is hosted today, and note the registrar.
This is the reference for step 3 and for rolling back.

### 2. Create the account and add the site (Shawn)

Create a Cloudflare account with a password only Shawn holds and two-step sign-in turned on. Add
`homeenergywatch.com` on the Free plan. Do not change nameservers yet.

### 3. Check the DNS records Cloudflare imported (Codex, with Shawn signed in)

Cloudflare copies the records it can find. Compare against step 1, record by record.

- `homeenergywatch.com`, `www`, `app`: **Proxied**.
- Everything email depends on: **DNS only**, and present. That is the MX records, the SPF text record,
  the three Amazon SES DKIM records (`…._domainkey`), the DMARC record, and the custom MAIL FROM
  subdomain's records if one is set up. Sign-in is by emailed link and emailed code. A missing DKIM
  or SPF record sends those emails to spam or bounces them, and nobody can sign in.
- Any verification records (Stripe, Google, utilities): present, DNS only.

### 4. Settings to choose before switching (Shawn, in the Cloudflare dashboard)

| Setting | Choose | Why |
|---|---|---|
| SSL/TLS encryption mode | **Full (strict)** | The server has a real certificate. "Flexible" would send traffic to the server unencrypted and can loop redirects. |
| Bot Fight Mode | **Off** | Cloudflare's documentation says it cannot be skipped or adjusted with rules and "may challenge API or mobile app traffic". Stripe and Xcel Energy call this site server to server and cannot answer a challenge. |
| Rocket Loader, Web Analytics, Email Address Obfuscation | **Off** | They add scripts to pages. The site's security policy only runs the site's own scripts. |
| Caching | Leave as it is. No "cache everything" rule. | Signed-in pages are sent as `no-store, private`. Only images and fonts are marked cacheable. |

Addresses that other companies' servers call, which must never be challenged or blocked:

- `POST /stripe/webhook`
- `POST /stripe/connect-webhook`
- `POST /api/integrations/xcel/notifications`

Limits that come with the free plan:

- Uploads up to 100 MB. The app's own limit is 100 MB, so they match. A larger file gets Cloudflare's
  error page (status 413); the upload page already explains a 413.
- A request that takes the server longer than 100 seconds to answer gets a Cloudflare error (524).
  The app's own limit is 120 seconds. Uploads are answered at once and added in the background, so
  they are not affected.

### 5. Switch the nameservers (Shawn, at the registrar)

Replace the nameservers with the two Cloudflare gives. Cloudflare shows the site as Active when the
change has spread, usually within an hour and sometimes up to a day. Until then visitors reach the
server directly, as now.

### 6. Check it (Codex)

- `/health` answers on all three names, and replies carry a `cf-ray` header.
- `/.env` and `/wp-login.php` still get no reply from the server. Through Cloudflare that shows as
  Cloudflare's own error page for an empty reply (most likely status 520), not a page from this site.
- Ask for a sign-in link, then confirm the audit record for it shows the visitor's own address and not
  one from Cloudflare's ranges.
- A sign-in email arrives, and its headers show SPF and DKIM passing.
- Upload a usage file.
- With Shawn's go-ahead, send a test event from the Stripe dashboard to each webhook and see it
  accepted. Do not create charges, payouts or transfers to test this.

### 7. Rules worth adding once it is running (Shawn decides)

- The one rate limiting rule: sign-in addresses (`/login`, `/login/token`, `/affiliates/sign-in`,
  `/affiliates/sign-in/code`), more than about 20 requests in 10 seconds from one address, block for
  10 seconds. The app's own limits are tighter and longer; this only takes the edge off a burst.
- A custom rule that challenges traffic Cloudflare scores as a likely bot, **excluding** the three
  server-to-server addresses above.
- During a flood: Under Attack Mode. It puts a short check in front of every visitor, and Stripe and
  Xcel cannot pass it, so turn it off when the flood ends. Stripe retries failed webhooks.

### 8. Close the side door (Codex, after a few quiet days)

Until this step, anyone who knows the server's address can still reach it directly. In the instance's
security group, allow ports 80 and 443 only from Cloudflare's ranges (the same list as in the
Caddyfile, from https://www.cloudflare.com/ips/).

Decide the certificate question first. Caddy renews its certificate by answering a check from Let's
Encrypt. Once only Cloudflare can reach the server, that check has to arrive through Cloudflare. That
is expected to work for the HTTP check and has **not** been tested here. The alternative that does
not depend on it is a Cloudflare Origin CA certificate installed in Caddy. Any check that reaches the
server by its address (monitoring, the release script's direct health check if it uses one) will
also stop working and has to go through the public names.

## Going back

In Cloudflare, switch the three records from Proxied to DNS only. Visitors go straight to the server
again within a few minutes. Nothing on the server or in this repository needs to change.

## Keeping the ranges current

Cloudflare publishes its ranges at https://www.cloudflare.com/ips/ and changes them rarely. The copy in
the Caddyfile is from December 18, 2026. `tests/test_front_door.py` holds the same list, so the two
are changed together. If Cloudflare adds a range and it is missing here, visitors arriving through it
are all counted as one address by the sign-in limits; nothing else breaks.

## Not verified

- Anything with a real Cloudflare account: none exists yet.
- Certificate renewal through Cloudflare once the side door is closed (step 8).
- Whether Cloudflare delivers an upload to the server only once it has all of it. The server does not
  depend on that: Caddy takes uploads in whole itself before handing them to the app.
