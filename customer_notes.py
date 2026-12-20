"""Account-scoped notes, optional date coverage, and author-only changes."""
from datetime import date
import re


def ensure_columns(api, conn):
    columns = api.table_columns(conn, 'account_notes')
    if columns and 'note_end_date' not in columns:
        conn.execute('ALTER TABLE account_notes ADD COLUMN note_end_date TEXT')


def dates(start, end):
    start, end = str(start or '').strip(), str(end or '').strip()
    try:
        for value in (start, end):
            if value:
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                    raise ValueError("Invalid date")
                date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError('Choose a valid note date.') from exc
    if end and not start:
        raise ValueError('Choose the first date as well as the last date.')
    if end and end < start:
        raise ValueError('The last date must be on or after the first date.')
    return start, end if end != start else ''


def can_write(actor):
    if not actor:
        return False
    if actor.get('kind') == 'commission':
        return bool(actor.get('commission', {}).get('approved_at')) and not actor.get('commission', {}).get('preview')
    return actor.get('kind') == 'customer' and actor.get('account_access', {}).get('access_level') == 'Manager'


def owns(note, actor):
    if not actor or note['author_kind'] != actor.get('kind'):
        return False
    field = 'customer_user_id' if actor['kind'] == 'customer' else 'staff_user_id'
    return note.get(field) is not None and int(note[field]) == int(actor['user']['id'])


def get(api, number, note_id):
    with api.get_db_connection() as conn:
        row = conn.execute('''SELECT n.* FROM account_notes n JOIN accounts a ON a.id = n.account_id
                              WHERE a.account_number = ? AND n.id = ?''', (str(number), int(note_id))).fetchone()
    if row is None:
        raise LookupError('That note could not be found.')
    return api.serialize_account_note_row(row)


def save(api, number, actor, start, end, body, note_id=None):
    start, end = dates(start, end)
    body = api.clean_note_body(body)
    user = actor['user']
    kind = actor['kind']
    if kind not in {'customer', 'commission'}:
        raise PermissionError('Only the author can change this note.')
    timestamp = api.timestamp_now()
    with api.get_db_connection() as conn:
        account = conn.execute('SELECT id FROM accounts WHERE account_number = ?', (str(number),)).fetchone()
        if account is None:
            raise LookupError('That account could not be found.')
        if note_id is None:
            # Never expose a commission reviewer's sign-in email to customers.
            label = str(user.get('full_name') or ('Commission reviewer' if kind == 'commission' else user.get('email') or 'Homeowner'))
            row = conn.execute('''INSERT INTO account_notes
                (account_id, note_date, note_end_date, body, author_kind, author_label,
                 customer_user_id, staff_user_id, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id''',
                (account['id'], start, end or None, body, kind, label,
                 user['id'] if kind == 'customer' else None, user['id'] if kind == 'commission' else None,
                 timestamp, timestamp)).fetchone()
            note_id = row['id']
        else:
            old = conn.execute('SELECT * FROM account_notes WHERE account_id = ? AND id = ?',
                               (account['id'], note_id)).fetchone()
            if old is None:
                raise LookupError('That note could not be found.')
            if not owns(dict(old), actor):
                raise PermissionError('Only the author can change this note.')
            conn.execute('UPDATE account_notes SET note_date = ?, note_end_date = ?, body = ?, updated_at = ? WHERE id = ?',
                         (start, end or None, body, timestamp, note_id))
        conn.commit()
    return get(api, number, note_id)


def delete(api, number, actor, note_id):
    with api.get_db_connection() as conn:
        row = conn.execute('''SELECT n.* FROM account_notes n JOIN accounts a ON a.id = n.account_id
                              WHERE a.account_number = ? AND n.id = ?''', (str(number), int(note_id))).fetchone()
        if row is None:
            raise LookupError('That note could not be found.')
        if not owns(dict(row), actor):
            raise PermissionError('You can only delete notes you created.')
        conn.execute('DELETE FROM account_notes WHERE id = ?', (int(note_id),))
        conn.commit()
    return api.serialize_account_note_row(row)


class DateIndex(dict):
    """Match ranges lazily, so even a centuries-long note never allocates one row per day."""
    def __init__(self, notes):
        super().__init__()
        self.ranges = []
        for note in notes:
            start = note.get('note_date') or ''
            end = note.get('note_end_date') or start
            if not start:
                continue
            if start == end:
                self.setdefault(start, []).append(note)
            else:
                self.ranges.append((start, end, note))

    def __bool__(self):
        return bool(len(self) or self.ranges)

    def get(self, key, default=None):
        found = super().get(key, []) + [note for start, end, note in self.ranges if start <= key <= end]
        return found if found else default
