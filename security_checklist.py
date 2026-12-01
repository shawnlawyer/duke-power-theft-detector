"""Con Edison setup 840 evidence register; never a signed attestation."""
from datetime import date, datetime, timezone
import json
from flask import abort, flash, redirect, render_template, request, url_for

CONTROLS = [
    ('policy', 'Officer-approved information security policy', 'Implement an information security policy across the company with officer-level approval.', True),
    ('incident', 'Incident response and utility notification', 'Implement incident response, including utility notification within 48 hours of knowledge of a potential exposure or breach. The DSA requires immediate written notice with a 48-hour outer limit.', True),
    ('access', 'Need-to-know access', 'Restrict access to authorized users through role-based permissions and a need-to-know review.', True),
    ('mfa', 'Multi-factor authentication', 'Use MFA for all remote administrative access, including production environments.', True),
    ('patching', 'Maintenance and security patches', 'Maintain production systems, apply periodic security patches and address critical alerts as soon as practicable.', True),
    ('antivirus', 'Antivirus on servers and workstations', 'Install antivirus on every server and workstation and maintain current signatures.', True),
    ('transit', 'Encryption in transit', 'Encrypt confidential customer utility information in transit using industry best practices. The received form contains an email exception.', True),
    ('storage', 'Protection at rest', 'Secure or encrypt customer information at rest using industry best practices, or otherwise physically secure it.', True),
    ('devices', 'Encrypted portable storage', 'Prohibit customer information on laptops, phones, removable drives and other portable media unless the media or data is encrypted.', True),
    ('location', 'United States or Canada storage', 'Store customer information only in the United States or Canada, including cloud storage and data management services.', True),
    ('monitoring', 'Continuous security monitoring', 'Monitor the network and alert on anomalous cyber activity on a 24/7 basis.', True),
    ('training', 'Security awareness training', 'Provide security awareness training to everyone with access to customer information.', True),
    ('screening', 'Screening before access', 'Complete employee background screening before granting access to customer information.', True),
    ('assets', 'Company-controlled assets', 'Prohibit replication of customer information to noncompany assets, systems or locations.', True),
    ('offboarding', 'Remove unneeded access', 'Revoke access when no longer needed or when personnel leave the company or a third-party representative.', True),
    ('audit', 'Independent security audit report', 'An up-to-date SOC II Type 2 or other security controls audit report is requested but optional.', False),
]
STATUSES = {'unreviewed': 'Not reviewed', 'in_progress': 'In progress', 'not_met': 'Not met', 'met': 'Evidence reviewed'}

def register(app, connect, authorize, external_access, audit, monitoring_path=None):
    def guard():
        user = authorize()
        if not isinstance(user, dict):
            return user
        if external_access(int(user['id'])) is not None:
            abort(403)
        return user

    def connection():
        conn = connect()
        conn.execute('CREATE TABLE IF NOT EXISTS coned_security_controls (control_id TEXT PRIMARY KEY, payload TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL, updated_by INTEGER NOT NULL)')
        conn.commit()
        return conn

    def rows():
        conn = connection()
        try:
            saved = {r['control_id']: dict(r) for r in conn.execute('SELECT * FROM coned_security_controls').fetchall()}
        finally:
            conn.close()
        result = []
        for key, title, requirement, required in CONTROLS:
            item = {'id': key, 'title': title, 'requirement': requirement, 'required': required, 'status': 'unreviewed', 'owner': '', 'evidence': '', 'review_date': '', 'notes': '', 'revision': 0, 'updated_at': ''}
            if key in saved:
                item.update(json.loads(saved[key]['payload']))
                item.update(revision=saved[key]['revision'], updated_at=saved[key]['updated_at'])
            result.append(item)
        return result

    def monitoring():
        if monitoring_path is None:
            return None
        try:
            path = monitoring_path()
            if path.stat().st_size > 200000:
                return None
            data = json.loads(path.read_text())
            timestamp = datetime.fromisoformat(data['updated_at'])
            age = (datetime.now(timezone.utc) - timestamp).total_seconds()
            data['stale'] = age > 180 or age < -60
            return data
        except (OSError, ValueError, KeyError, TypeError):
            return None

    @app.get('/staff/security/coned')
    def coned_security_checklist():
        user = guard()
        if not isinstance(user, dict):
            return user
        return render_template('coned_security.html', controls=rows(), statuses=STATUSES, report=False, monitoring=monitoring(), page_title='Con Edison security requirements')

    @app.post('/staff/security/coned/<control_id>')
    def coned_security_save(control_id):
        user = guard()
        if not isinstance(user, dict):
            return user
        if control_id not in {c[0] for c in CONTROLS}:
            abort(404)
        payload = {k: request.form.get(k, '').strip() for k in ('status', 'owner', 'evidence', 'review_date', 'notes')}
        if payload['status'] not in STATUSES or any(len(v) > 6000 for v in payload.values()):
            abort(400)
        try:
            revision = int(request.form.get('revision', ''))
            if revision < 0:
                raise ValueError()
            if payload['review_date'] and date.fromisoformat(payload['review_date']) > date.today():
                raise ValueError()
        except ValueError:
            abort(400)
        if payload['status'] == 'met' and not all(payload[k] for k in ('owner', 'evidence', 'review_date')):
            flash('Add the reviewer, evidence and review date before marking evidence reviewed.')
            return redirect(url_for('coned_security_checklist'))
        now = datetime.now(timezone.utc).isoformat()
        conn = connection()
        try:
            conn.execute("INSERT INTO coned_security_controls (control_id,payload,revision,updated_at,updated_by) VALUES (?, '{}', 0, ?, ?) ON CONFLICT (control_id) DO NOTHING", (control_id, now, int(user['id'])))
            changed = conn.execute('UPDATE coned_security_controls SET payload=?, revision=revision+1, updated_at=?, updated_by=? WHERE control_id=? AND revision=?', (json.dumps(payload), now, int(user['id']), control_id, revision))
            if changed.rowcount != 1:
                conn.rollback()
                abort(409, 'This requirement was edited elsewhere. Reload before saving.')
            conn.commit()
        finally:
            conn.close()
        audit('security.coned_control_updated', actor_type='staff', actor_id=int(user['id']), target_type='coned_security_control', metadata={'control_id': control_id, 'status': payload['status'], 'revision': revision+1})
        flash('Requirement saved.')
        return redirect(url_for('coned_security_checklist') + '#' + control_id)

    @app.get('/staff/security/coned/report')
    def coned_security_report():
        user = guard()
        if not isinstance(user, dict):
            return user
        controls = rows()
        response = app.make_response(render_template('coned_security.html', controls=controls, statuses=STATUSES, report=True, generated_at=datetime.now(timezone.utc).isoformat(), completed=sum(c['required'] and c['status']=='met' for c in controls), page_title='Setup 840 security readiness report'))
        response.headers['Cache-Control'] = 'no-store'
        return response
