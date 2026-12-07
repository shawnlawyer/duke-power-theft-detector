"""Coordinate the existing host Caddy and web service during a release.

Run as root. Backups contain only proxy/launcher files and the two non-secret
port settings. Certificate storage and all other environment settings stay put.
"""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import time


PORT_SETTING = re.compile(r"^\s*(?:export\s+)?(?:POWER_WEB_PORT|POWER_BIND_ADDRESS)=")


def run(*args):
    return subprocess.run(args, check=True, capture_output=True, text=True).stdout


def replace_ports(env_file, settings):
    original = env_file.read_text()
    remaining = [line for line in original.splitlines(keepends=True) if not PORT_SETTING.match(line)]
    text = "".join(remaining)
    if text and not text.endswith("\n"):
        text += "\n"
    text += "".join(line if line.endswith("\n") else line + "\n" for line in settings)
    info = env_file.stat()
    temporary = env_file.with_name(env_file.name + ".https-tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, info.st_mode & 0o777)
    try:
        os.fchmod(fd, info.st_mode & 0o777)
        with os.fdopen(fd, "w") as handle:
            handle.write(text)
        os.chown(temporary, info.st_uid, info.st_gid)
        os.replace(temporary, env_file)
    finally:
        temporary.unlink(missing_ok=True)


def prepare(root, backup, candidate, caddy):
    run("caddy", "validate", "--config", str(candidate), "--adapter", "caddyfile")
    ports = json.loads(run("docker", "inspect", "--format", "{{json .HostConfig.PortBindings}}", "home-energy-watch"))
    expected = [{"HostIp": "127.0.0.1", "HostPort": "8000"}]
    if ports.get("8000/tcp") != expected:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 8000))
    backup.mkdir(mode=0o700)
    shutil.copy2(caddy, backup / "Caddyfile")
    shutil.copy2(root / "deploy/ec2/home-energy-watch-direct.sh", backup / "launcher.sh")
    shutil.copy2(__file__, backup / "https_proxy.py")
    settings = [line for line in (root / "deploy/ec2/.env.production").read_text().splitlines(keepends=True) if PORT_SETTING.match(line)]
    (backup / "port-settings.json").write_text(json.dumps(settings))
    (backup / "image-id").write_text(run("docker", "inspect", "--format", "{{.Image}}", "home-energy-watch").strip() + "\n")
    print("Saved matching HTTP proxy/launcher rollback:", backup)


def activate(root, backup, candidate, caddy, service):
    # The preparation must precede source replacement and image promotion.
    if not (backup / "port-settings.json").is_file():
        raise RuntimeError("Missing HTTPS cutover backup")
    run("caddy", "validate", "--config", str(candidate), "--adapter", "caddyfile")
    replace_ports(root / "deploy/ec2/.env.production", ["POWER_WEB_PORT=8000\n", "POWER_BIND_ADDRESS=127.0.0.1\n"])
    started = time.time()
    print(f"HTTPS cutover start epoch: {started:.3f}", flush=True)
    run("systemctl", "restart", service)
    for attempt in range(30):
        try:
            run("curl", "--fail", "--silent", "--max-time", "2", "http://127.0.0.1:8000/health")
            break
        except subprocess.CalledProcessError:
            if attempt == 29:
                raise
            time.sleep(1)
    ports = json.loads(run("docker", "inspect", "--format", "{{json .HostConfig.PortBindings}}", "home-energy-watch"))
    if ports != {"8000/tcp": [{"HostIp": "127.0.0.1", "HostPort": "8000"}]}:
        raise RuntimeError("Backend publication does not match the loopback-only binding")
    # Port 80 is now free. Only now give it to Caddy and switch the HTTPS upstream.
    shutil.copyfile(candidate, caddy)
    run("systemctl", "reload", "caddy")
    run("systemctl", "is-active", "--quiet", service)
    print(f"HTTPS cutover completed in {time.time() - started:.3f} seconds", flush=True)


def restore(root, backup, caddy, service):
    # Release Caddy's HTTP listener BEFORE restoring a backend that may use 80.
    run("systemctl", "stop", service)
    shutil.copyfile(backup / "Caddyfile", caddy)
    run("systemctl", "reload", "caddy")
    replace_ports(root / "deploy/ec2/.env.production", json.loads((backup / "port-settings.json").read_text()))
    shutil.copy2(backup / "launcher.sh", root / "deploy/ec2/home-energy-watch-direct.sh")
    run("systemctl", "restart", service)
    run("systemctl", "is-active", "--quiet", service)
    print("Restored the matching proxy, port settings and launcher; previous HTTP exposure may be restored.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["prepare", "activate", "restore"])
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--backup", type=Path, required=True)
    parser.add_argument("--candidate", type=Path)
    parser.add_argument("--caddy", type=Path, default=Path("/etc/caddy/Caddyfile"))
    parser.add_argument("--service", default="home-energy-watch")
    args = parser.parse_args()
    if args.action == "prepare":
        prepare(args.root, args.backup, args.candidate, args.caddy)
    elif args.action == "activate":
        activate(args.root, args.backup, args.candidate, args.caddy, args.service)
    else:
        restore(args.root, args.backup, args.caddy, args.service)


if __name__ == "__main__":
    main()
