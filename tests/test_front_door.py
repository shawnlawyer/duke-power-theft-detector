"""What the proxy drops before it reaches the app, and proof that it drops nothing real."""
import re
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
    assert "encode @static zstd gzip" in lines and "reverse_proxy 127.0.0.1:8000" in lines and lines[-1] == "}"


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
