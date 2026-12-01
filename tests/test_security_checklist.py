from test_app import configure_tmp_paths, sign_in
import app


def test_checklist_access_save_conflict_and_report(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    monkeypatch.setitem(app.web_app.config, "TESTING", True)
    client = app.web_app.test_client()
    assert client.get('/staff/security/coned').status_code == 302
    sign_in(client)
    assert client.get('/staff/security/coned').status_code == 200
    data = {'revision':'0','status':'met','owner':'Shawn','review_date':'2026-01-01','evidence':'Evidence <script>alert(1)</script>','notes':'PRIVATE NOTE'}
    assert client.post('/staff/security/coned/policy', data=data).status_code == 302
    assert client.post('/staff/security/coned/policy', data=data).status_code == 409
    report = client.get('/staff/security/coned/report')
    assert report.status_code == 200
    assert b'1 of 15' in report.data
    assert b'PRIVATE NOTE' not in report.data
    assert b'&lt;script&gt;' in report.data
    assert 'no-store' in report.headers['Cache-Control']


def test_checklist_requires_evidence(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    monkeypatch.setitem(app.web_app.config, "TESTING", True)
    client=app.web_app.test_client()
    sign_in(client)
    assert client.post('/staff/security/coned/mfa', data={'revision':'0','status':'met'}).status_code==302
    assert b'0 of 15' in client.get('/staff/security/coned/report').data
    assert client.post('/staff/security/coned/mfa', data={'revision':'0','status':'invalid'}).status_code==400


def test_external_reviewers_cannot_read_or_change_checklist():
    from flask import Flask
    from security_checklist import register
    test_app = Flask(__name__)
    register(test_app, lambda: None, lambda: {'id': 1}, lambda _: {'organization_id': 2}, lambda *a, **kw: None)
    client = test_app.test_client()
    assert client.get('/staff/security/coned').status_code == 403
    assert client.get('/staff/security/coned/report').status_code == 403
    assert client.post('/staff/security/coned/policy').status_code == 403


def test_monitoring_stale_and_private(tmp_path, monkeypatch):
    import json
    configure_tmp_paths(tmp_path, monkeypatch)
    monkeypatch.setitem(app.web_app.config, "TESTING", True)
    client = app.web_app.test_client()
    sign_in(client)
    folder = app.OUTPUT_DIR / '.security'
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'monitoring.json').write_text(json.dumps({'updated_at': '2020-01-01T00:00:00+00:00', 'sensor': 'active', 'antivirus': 'active', 'signatures': 'active', 'scan': 'Running', 'email_status': 'Pending', 'alerts': [{'time': 'Today', 'message': '<script>bad()</script>'}]}))
    response = client.get('/staff/security/coned')
    assert b'updates are overdue' in response.data
    assert b'&lt;script&gt;bad()' in response.data
    assert b'bad()' not in client.get('/staff/security/coned/report').data
