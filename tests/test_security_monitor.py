import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace


def test_alert_retry_deduplication_and_payload_redaction(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location('security_monitor', Path(__file__).parents[1] / 'deploy/ec2/security-monitor.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for name in ('STATE', 'OUTPUT', 'EVE'):
        monkeypatch.setattr(module, name, tmp_path / name)
    module.EVE.write_text(json.dumps({'event_type': 'alert', 'payload': 'PRIVATE CUSTOMER DATA', 'alert': {'signature_id': 123, 'signature': 'Test detection'}}) + '\n')
    monkeypatch.setattr(module, 'run', lambda *args: 'ActiveState=inactive\nResult=success\nExecMainStatus=0' if 'show' in args else 'active')
    calls = []
    def send(*args, **kwargs):
        calls.append(kwargs['input'])
        return SimpleNamespace(returncode=1 if len(calls) == 1 else 0)
    monkeypatch.setattr(module.subprocess, 'run', send)
    module.main()
    assert 'Delivery failed' in json.loads(module.OUTPUT.read_text())['email_status']
    module.main()
    module.main()
    assert len(calls) == 2
    assert 'PRIVATE CUSTOMER DATA' not in ''.join(calls) + module.OUTPUT.read_text()
    assert len(json.loads(module.OUTPUT.read_text())['alerts']) == 1
    assert not json.loads(module.STATE.read_text())['pending']
    assert module.STATE.stat().st_mode & 0o777 == 0o600
