#!/usr/bin/env python3
"""Host-only monitoring collector. No customer payloads are copied to the app."""
import json
import os
from pathlib import Path
import subprocess
from datetime import datetime, timezone

STATE = Path('/var/lib/home-energy-watch-security/state.json')
OUTPUT = Path('/opt/home-energy-watch/output/.security/monitoring.json')
EVE = Path('/var/log/suricata/eve.json')


def run(*args):
    return subprocess.run(args, capture_output=True, text=True, timeout=30).stdout.strip()


def atomic(path, value, mode):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value))
    temporary.chmod(mode)
    os.replace(temporary, path)


def main():
    now = datetime.now(timezone.utc)
    try:
        state = json.loads(STATE.read_text())
    except (FileNotFoundError, ValueError):
        state = {}
    alerts = state.get('alerts', [])
    pending = state.get('pending', [])
    seen = state.get('seen', {})

    def alert(key, message):
        # Repeat persistent issues at most once per day; retain a bounded history.
        if now.timestamp() - seen.get(key, 0) < 86400:
            return
        seen[key] = now.timestamp()
        item = {'time': now.isoformat(), 'message': message[:300]}
        alerts.insert(0, item)
        pending.append(item)

    statuses = {k: run('systemctl', 'is-active', v) for k, v in {
        'sensor': 'suricata', 'antivirus': 'clamav-daemon', 'signatures': 'clamav-freshclam'
    }.items()}
    for name, status in statuses.items():
        if status != 'active':
            alert('service:' + name, name + ' service is ' + status + '. Investigate monitoring coverage.')
    scan = dict(line.split('=', 1) for line in run('systemctl', 'show', 'home-energy-watch-antivirus', '-p', 'ActiveState', '-p', 'Result', '-p', 'ExecMainStatus').splitlines() if '=' in line)
    statuses['scan'] = 'Running' if scan.get('ActiveState') in ('active', 'activating') else scan.get('Result', 'unknown')
    if scan.get('ExecMainStatus') == '1':
        alert('malware', 'ClamAV reported a detection. Review the antivirus service journal; no files were automatically deleted.')
    elif scan.get('Result') != 'success':
        alert('scan-failure', 'The scheduled antivirus scan did not finish successfully. Review the service journal.')
    try:
        stat = EVE.stat()
        offset = state.get('offset', 0) if state.get('inode') == stat.st_ino else 0
        if offset > stat.st_size:
            offset = 0
        with EVE.open('rb') as stream:
            stream.seek(offset)
            # Bound work per minute, retaining position for the next run.
            for _ in range(10000):
                position = stream.tell()
                line = stream.readline()
                if not line or not line.endswith(b'\n'):
                    stream.seek(position)
                    break
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if event.get('event_type') == 'alert':
                    finding = event.get('alert', {})
                    alert('ids:' + str(finding.get('signature_id')), 'Network alert: ' + str(finding.get('signature', 'Review network sensor logs')))
            state.update(offset=stream.tell(), inode=stat.st_ino)
        if now.timestamp() - stat.st_mtime > 180:
            alert('sensor-stale', 'The network sensor has stopped writing events. Investigate monitoring coverage.')
    except FileNotFoundError:
        alert('sensor-missing', 'The network sensor event log is unavailable.')
    # Existing application mail backend; never log environment or credential values.
    email_status = state.get('email_status', 'No alerts sent yet')
    if pending:
        message = {'recipient': 'shawn@epistemiccognition.com', 'subject': 'Home Energy Watch security alert', 'text_body': '\n'.join(x['time'] + ': ' + x['message'] for x in pending[:30]) + '\n\nReview https://app.homeenergywatch.com/staff/security/coned'}
        result = subprocess.run(['docker', 'exec', '-i', 'home-energy-watch', 'python', '-c', 'import json,sys; from app import send_transactional_email; send_transactional_email(**json.load(sys.stdin))'], input=json.dumps(message), text=True, capture_output=True, timeout=60)
        if result.returncode == 0:
            email_status = 'Accepted by email service at ' + now.isoformat()
            pending = pending[30:]
        else:
            email_status = 'Delivery failed; retry pending. Review server logs and email configuration.'
    seen = {k: v for k, v in seen.items() if now.timestamp() - v < 172800}
    state.update(alerts=alerts[:50], pending=pending[-100:], seen=seen, email_status=email_status)
    atomic(STATE, state, 0o600)
    atomic(OUTPUT, dict(statuses, updated_at=now.isoformat(), alerts=alerts[:50], email_status=email_status), 0o644)


if __name__ == '__main__':
    main()
