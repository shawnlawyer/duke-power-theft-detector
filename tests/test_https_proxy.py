"""Exercise the HTTPS handoff and rollback without touching a real service."""
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("https_proxy", ROOT / "deploy/ec2/https_proxy.py")
proxy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(proxy)


class HTTPSProxyTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        deploy = self.root / "deploy/ec2"
        deploy.mkdir(parents=True)
        self.env = deploy / ".env.production"
        self.unrelated = 'POWER_APP_SECRET="test-only value"\n# retain comment\nPOWER_PUBLIC_BASE_URL=https://app.homeenergywatch.com\n'
        self.env.write_text(self.unrelated + "export POWER_WEB_PORT=80\nPOWER_BIND_ADDRESS=\n")
        self.env.chmod(0o640)
        self.launcher = deploy / "home-energy-watch-direct.sh"
        self.launcher.write_text("old launcher\n")
        self.caddy = self.root / "host-Caddyfile"
        self.caddy.write_text("old proxy\n")
        self.candidate = deploy / "Caddyfile"
        self.candidate.write_text((ROOT / "deploy/ec2/Caddyfile").read_text())
        self.backup = self.root / "backup"
        self.calls = []

    def command(self, *args):
        self.calls.append(args)
        if args[:2] == ("docker", "inspect"):
            return json.dumps({"8000/tcp": [{"HostIp": "127.0.0.1", "HostPort": "8000"}]})
        return ""

    def prepare(self):
        with patch.object(proxy, "run", side_effect=self.command):
            proxy.prepare(self.root, self.backup, self.candidate, self.caddy)

    def test_prepare_validates_before_writing_and_keeps_only_nonsecret_settings(self):
        self.prepare()
        self.assertEqual(self.calls[0][:2], ("caddy", "validate"))
        self.assertEqual(self.backup.stat().st_mode & 0o777, 0o700)
        saved = (self.backup / "port-settings.json").read_text()
        self.assertNotIn("test-only value", saved)
        self.assertEqual(json.loads(saved), ["export POWER_WEB_PORT=80\n", "POWER_BIND_ADDRESS=\n"])
        self.assertEqual(self.caddy.read_text(), "old proxy\n")

    def test_invalid_candidate_cannot_change_production_files(self):
        with patch.object(proxy, "run", side_effect=subprocess.CalledProcessError(1, ["caddy", "validate"])):
            with self.assertRaises(subprocess.CalledProcessError):
                proxy.prepare(self.root, self.backup, self.candidate, self.caddy)
        self.assertFalse(self.backup.exists())
        self.assertEqual(self.caddy.read_text(), "old proxy\n")

    def test_occupied_destination_port_aborts_preparation(self):
        with patch.object(proxy, "run", return_value='{"8000/tcp":[{"HostIp":"","HostPort":"80"}]}'), patch.object(proxy.socket, "socket") as sock:
            sock.return_value.__enter__.return_value.bind.side_effect = OSError("port in use")
            with self.assertRaises(OSError):
                proxy.prepare(self.root, self.backup, self.candidate, self.caddy)
        self.assertFalse(self.backup.exists())

    def test_handoff_frees_port_80_before_proxy_reload_and_preserves_environment(self):
        self.prepare()
        self.calls.clear()
        with patch.object(proxy, "run", side_effect=self.command):
            proxy.activate(self.root, self.backup, self.candidate, self.caddy, "home-energy-watch")
        restart = self.calls.index(("systemctl", "restart", "home-energy-watch"))
        reload = self.calls.index(("systemctl", "reload", "caddy"))
        health = next(i for i, c in enumerate(self.calls) if c[0] == "curl")
        self.assertLess(restart, health)
        self.assertLess(health, reload)
        self.assertEqual(self.env.read_text(), self.unrelated + "POWER_WEB_PORT=8000\nPOWER_BIND_ADDRESS=127.0.0.1\n")
        self.assertEqual(self.env.stat().st_mode & 0o777, 0o640)
        self.assertEqual(self.caddy.read_text(), self.candidate.read_text())

    def test_failed_backend_never_reloads_caddy_and_matching_rollback_restores_binding(self):
        self.prepare()
        self.launcher.write_text("new launcher\n")
        def fail_health(*args):
            if args[0] == "curl":
                raise subprocess.CalledProcessError(22, args)
            return self.command(*args)
        self.calls.clear()
        with patch.object(proxy, "run", side_effect=fail_health), patch.object(proxy.time, "sleep"):
            with self.assertRaises(subprocess.CalledProcessError):
                proxy.activate(self.root, self.backup, self.candidate, self.caddy, "home-energy-watch")
        self.assertNotIn(("systemctl", "reload", "caddy"), self.calls)
        self.calls.clear()
        with patch.object(proxy, "run", side_effect=self.command):
            proxy.restore(self.root, self.backup, self.caddy, "home-energy-watch")
        self.assertLess(self.calls.index(("systemctl", "reload", "caddy")), self.calls.index(("systemctl", "restart", "home-energy-watch")))
        self.assertEqual(self.env.read_text(), self.unrelated + "export POWER_WEB_PORT=80\nPOWER_BIND_ADDRESS=\n")
        self.assertEqual(self.launcher.read_text(), "old launcher\n")
        self.assertEqual(self.caddy.read_text(), "old proxy\n")

    def test_unexpected_public_binding_cannot_activate_proxy(self):
        self.prepare()
        def public_binding(*args):
            if args[:2] == ("docker", "inspect"):
                return '{"8000/tcp":[{"HostIp":"0.0.0.0","HostPort":"8000"}]}'
            return self.command(*args)
        self.calls.clear()
        with patch.object(proxy, "run", side_effect=public_binding):
            with self.assertRaises(RuntimeError):
                proxy.activate(self.root, self.backup, self.candidate, self.caddy, "home-energy-watch")
        self.assertNotIn(("systemctl", "reload", "caddy"), self.calls)


if __name__ == "__main__":
    unittest.main()


class CompressionConfig(unittest.TestCase):
    """What the proxy is told to compress on the way out."""

    def setUp(self):
        self.lines = [line.strip() for line in (ROOT / "deploy/ec2/Caddyfile").read_text().splitlines() if line.strip() and not line.strip().startswith("#")]

    def test_pages_data_and_static_text_are_all_compressed(self):
        # One encode line with no matcher: it applies to every reply the proxy judges worth compressing.
        self.assertEqual([line for line in self.lines if line.startswith("encode")], ["encode zstd gzip"])
        self.assertFalse([line for line in self.lines if line.startswith("@static")])

    def test_the_site_block_still_proxies_the_three_names_to_the_app(self):
        self.assertIn("homeenergywatch.com, www.homeenergywatch.com, app.homeenergywatch.com {", self.lines)
        proxied = [line for line in self.lines if line.startswith("reverse_proxy")]
        self.assertEqual(proxied, ["reverse_proxy @uploads 127.0.0.1:8000 {", "reverse_proxy 127.0.0.1:8000 {"])
        self.assertEqual(self.lines[-1], "}")
