"""What the proxy drops before it reaches the app, and proof that it drops nothing real."""
import ipaddress
import re
import shutil
import subprocess
from pathlib import Path

import pytest

import app

ROOT = Path(app.__file__).parent
CADDYFILE = ROOT / "deploy" / "ec2" / "Caddyfile"


def config_lines():
    return [line.strip() for line in CADDYFILE.read_text().splitlines() if line.strip() and not line.strip().startswith("#")]


def dropped_patterns():
    """Every path pattern whose matcher is handed to `abort`."""
    lines = config_lines()
    aborted = {line.split()[1] for line in lines if line.startswith("abort ")}
    patterns = []
    for line in lines:
        parts = line.split()
        if parts[0] in aborted and parts[1] == "path":
            patterns += parts[2:]
    return patterns


def matches(pattern: str, path: str) -> bool:
    """Caddy's path matcher for the forms used here: exact, prefix*, *suffix. Case does not matter."""
    pattern, path = pattern.lower(), path.lower()
    if pattern.startswith("*") and pattern.endswith("*"):
        return pattern[1:-1] in path
    if pattern.endswith("*"):
        return path.startswith(pattern[:-1])
    if pattern.startswith("*"):
        return path.endswith(pattern[1:])
    return path == pattern


def dropped(path: str) -> bool:
    return any(matches(pattern, path) for pattern in dropped_patterns())


def real_addresses():
    """Every address the app answers, with a plausible value in each variable part."""
    samples = {"int": "42", "path": "a/b", "string": "sample-value", "default": "sample-value"}
    found = set()
    for rule in app.web_app.url_map.iter_rules():
        path = re.sub(r"<(?:(\w+)(?:\([^)]*\))?:)?\w+>", lambda match: samples.get(match.group(1) or "default", "sample-value"), rule.rule)
        found.add(path)
        found.add(path.rstrip("/") + "/" if path != "/" else path)
    return sorted(found)


def test_the_proxy_has_patterns_to_drop_and_each_one_is_tied_to_abort():
    lines = config_lines()
    patterns = dropped_patterns()
    assert len(patterns) > 40
    matchers = [line.split()[0] for line in lines if line.startswith("@probe_")]
    assert matchers == ["@probe_files", "@probe_hidden", "@probe_panels"]
    assert [line for line in lines if line.startswith("abort ")] == [f"abort {name}" for name in matchers]
    # Only the simple forms this test understands are used, so the check below means what it says.
    for pattern in patterns:
        assert re.fullmatch(r"\*?[A-Za-z0-9_./-]+\*?", pattern) and "*" not in pattern.strip("*"), pattern
        assert pattern.startswith(("/", "*")), pattern
    # Compression and the app are still behind it.
    assert "encode zstd gzip" in lines and "reverse_proxy 127.0.0.1:8000 {" in lines and lines[-1] == "}"


def test_nothing_the_site_really_serves_is_dropped():
    addresses = real_addresses()
    assert len(addresses) > 300
    wrongly_dropped = [path for path in addresses if dropped(path)]
    assert wrongly_dropped == []
    static_files = ["/static/" + path.relative_to(ROOT / "static").as_posix() for path in (ROOT / "static").rglob("*") if path.is_file()]
    assert len(static_files) > 30 and [path for path in static_files if dropped(path)] == []


@pytest.mark.parametrize("path", [
    "/", "/health", "/robots.txt", "/sitemap.xml", "/favicon.ico", "/login", "/signup", "/admin", "/admin/billing", "/api/day-detail",
    "/customer", "/customer/data-export.zip", "/audit/export.csv", "/affiliates/qr.svg", "/r/some-partner", "/stripe/webhook",
    "/api/integrations/xcel/callback", "/api/integrations/xcel/notifications", "/imports/0123456789abcdef0123456789abcdef/status",
    "/static/app.js", "/static/hew-design.css", "/static/appliances.json", "/static/fonts/inter-latin-wght-normal.woff2",
    # Certificate renewal and passkey files live here, and it is left alone.
    "/.well-known/acme-challenge/token", "/.well-known/security.txt", "/.well-known/webauthn",
    # Real words that only look like a pattern.
    "/environment", "/pricing", "/press", "/owa", "/vendors", "/console",
])
def test_real_and_reasonable_addresses_pass(path):
    assert dropped(path) is False


@pytest.mark.parametrize("path", [
    "/.env", "/.env.production", "/.ENV", "/app/.env", "/config/secrets.env", "/.git/config", "/.git/HEAD", "/.aws/credentials", "/.ssh/id_rsa",
    "/.vscode/sftp.json", "/.DS_Store", "/.htpasswd",
    "/wp-login.php", "/wp-admin/", "/wp-content/plugins/x/readme.txt", "/wordpress/wp-admin/setup-config.php", "/xmlrpc.php",
    "/index.php", "/admin.php", "/login.asp", "/Default.aspx", "/shell.jsp", "/cgi-bin/luci/;stok=/locale", "/test.cgi",
    "/phpmyadmin/index.php", "/phpMyAdmin/", "/pma/", "/vendor/phpunit/phpunit/src/Util/PHP/eval-stdin.php",
    "/actuator/env", "/solr/admin/info/system", "/HNAP1/", "/boaform/admin/formLogin", "/owa/auth/logon.aspx", "/autodiscover/autodiscover.xml",
    "/ecp/Current/exporttool/x.application", "/telescope/requests", "/_ignition/execute-solution", "/server-status",
    "/backup.sql", "/db.sql", "/dump.SQL", "/site.bak", "/config.ini", "/id_rsa.pem", "/private.key", "/index.php.old", "/.index.php.swp",
])
def test_what_only_a_scanner_asks_for_is_dropped(path):
    assert dropped(path) is True


# ---------------------------------------------------------------------------------------------
# Cloudflare in front: whose word is taken for the visitor's address.
# ---------------------------------------------------------------------------------------------

# Cloudflare's published ranges (https://www.cloudflare.com/ips/), as copied on December 18, 2026.
CLOUDFLARE = (
    "173.245.48.0/20 103.21.244.0/22 103.22.200.0/22 103.31.4.0/22 141.101.64.0/18 108.162.192.0/18 190.93.240.0/20 "
    "188.114.96.0/20 197.234.240.0/22 198.41.128.0/17 162.158.0.0/15 104.16.0.0/13 104.24.0.0/14 172.64.0.0/13 131.0.72.0/22 "
    "2400:cb00::/32 2606:4700::/32 2803:f800::/32 2405:b500::/32 2405:8100::/32 2a06:98c0::/29 2c0f:f248::/32"
).split()


def block(opening: str) -> list[str]:
    """The lines inside the block that starts with the given line."""
    lines = config_lines()
    start = lines.index(opening)
    depth, inside = 1, []
    for line in lines[start + 1:]:
        depth += line.endswith("{") - (line == "}")
        if depth == 0:
            return inside
        inside.append(line)
    raise AssertionError(f"{opening} is never closed")


def test_only_cloudflare_is_believed_about_who_the_visitor_is():
    servers = block("servers {")
    trusted = [line for line in servers if line.startswith("trusted_proxies")]
    assert len(trusted) == 1 and trusted[0].split()[:2] == ["trusted_proxies", "static"]
    ranges = trusted[0].split()[2:]
    assert ranges == CLOUDFLARE
    networks = [ipaddress.ip_network(value) for value in ranges]
    assert sum(network.version == 4 for network in networks) == 15 and sum(network.version == 6 for network in networks) == 7
    for outsider in ("127.0.0.1", "10.0.0.5", "172.31.20.9", "192.168.1.10", "203.0.113.9", "8.8.8.8", "::1"):
        assert not any(ipaddress.ip_address(outsider) in network for network in networks), outsider
    # The visitor is named by the header Cloudflare always sets itself, never by one a visitor can fill in.
    assert "client_ip_headers CF-Connecting-IP" in servers
    assert not any("X-Forwarded-For" in line for line in servers)


def test_the_app_is_told_exactly_one_address_for_the_visitor():
    for opening in ("reverse_proxy @uploads 127.0.0.1:8000 {", "reverse_proxy 127.0.0.1:8000 {"):
        assert "header_up X-Forwarded-For {client_ip}" in block(opening), opening
    assert len([line for line in config_lines() if line.startswith("reverse_proxy")]) == 2


def test_the_app_uses_the_address_the_proxy_gives_it(tmp_path, monkeypatch):
    """Sign-in limits are counted per visitor address. Behind the proxy that is the one address it passes on."""
    import flask
    from test_app import configure_tmp_paths
    configure_tmp_paths(tmp_path, monkeypatch)
    monkeypatch.setenv("POWER_TRUST_PROXY", "true")
    served = app.create_web_app()
    seen = []

    @served.before_request
    def note_the_address():
        seen.append(flask.request.remote_addr)

    client = served.test_client()
    client.get("/health", headers={"X-Forwarded-For": "203.0.113.9"}, environ_base={"REMOTE_ADDR": "127.0.0.1"})
    client.get("/health", headers={"X-Forwarded-For": "2001:db8::77"}, environ_base={"REMOTE_ADDR": "127.0.0.1"})
    assert seen == ["203.0.113.9", "2001:db8::77"]


# ---------------------------------------------------------------------------------------------
# Uploads: taken in whole by the proxy, up to a little more than the app allows.
# ---------------------------------------------------------------------------------------------


def megabytes(text: str) -> int:
    assert text.endswith("MB")
    return int(text[:-2]) * 1000 * 1000                      # Caddy reads "MB" as millions of bytes.


def test_every_upload_address_is_taken_in_whole_and_nothing_else_is():
    matcher = block("@uploads {")
    assert "method POST" in matcher
    paths = next(line for line in matcher if line.startswith("path ")).split()[1:]
    # The addresses that accept a file, found from the app itself.
    source = (ROOT / "app.py").read_text()
    accepting = set()
    for rule in app.web_app.url_map.iter_rules():
        if "POST" not in rule.methods:
            continue
        view = app.web_app.view_functions[rule.endpoint]
        code = view.__code__
        body = "\n".join(source.splitlines()[code.co_firstlineno - 1: code.co_firstlineno + 140])
        if "request.files" in body.split("\n    @app.", 1)[0] or rule.endpoint in ("start_import", "analyze"):
            accepting.add(rule.rule)
    assert accepting == set(paths) == {"/imports", "/analyze", "/api/analyze", "/compare"}


def test_the_proxy_allows_a_little_more_than_the_app_so_the_apps_message_is_the_one_shown():
    limit = megabytes(block("request_body @uploads {")[0].split()[1])
    held = megabytes(next(line for line in block("reverse_proxy @uploads 127.0.0.1:8000 {") if line.startswith("request_buffers")).split()[1])
    assert block("request_body @uploads {")[0].split()[0] == "max_size"
    assert limit == held                                           # All of an allowed upload is held, not part of it.
    assert app.MAX_UPLOAD_BYTES < limit <= app.MAX_UPLOAD_BYTES * 1.1
    # A request that stalls does not keep its memory for ever.
    assert block("timeouts {") == ["read_body 15m"]


CADDY = shutil.which("caddy")


@pytest.mark.skipif(CADDY is None, reason="Caddy is not installed here; the release script validates the file on the server.")
def test_caddy_itself_accepts_the_file():
    result = subprocess.run([CADDY, "validate", "--config", str(CADDYFILE), "--adapter", "caddyfile"], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr[-600:]
