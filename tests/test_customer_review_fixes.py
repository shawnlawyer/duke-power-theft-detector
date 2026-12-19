"""Customer review fixes: note ownership/ranges, displayed dates and account context."""
import pytest
from lxml import html
import app
import customer_notes
import commission_review
from test_app import configure_tmp_paths, customer_sign_in, authorize_account
from test_access_control import nc_account, sc_account, commission_sign_in


@pytest.fixture
def site(tmp_path, monkeypatch):
    configure_tmp_paths(tmp_path, monkeypatch)
    app.web_app.config['TESTING'] = True
    monkeypatch.setattr(app.weather_noaa, 'locate', lambda *args, **kwargs: None)
    nc_account('north', email='owner@example.com')
    sc_account('south', email='owner@example.com')
    client = app.web_app.test_client()
    customer_sign_in(client)
    return client


def post_note(client, **fields):
    return client.post('/account/notes', data={'account_number':'north', 'body':'Test note', **fields})


def test_note_list_detail_edit_and_optional_ranges(site):
    for start, end in [('', ''), ('2026-10-05', ''), ('2026-10-05', '2026-10-07')]:
        response = post_note(site, note_date=start, note_end_date=end)
        assert response.status_code == 302
        detail = site.get(response.location)
        assert detail.status_code == 200
        text = detail.get_data(as_text=True)
        assert 'Edit note' in text and 'Delete note' in text
        assert 'Your note' not in text and 'Who can change' not in text
        if start:
            assert 'October 5th, 2026' in text
        if end:
            assert 'October 7th, 2026' in text
    notes = app.list_account_notes('north')
    ranged = next(n for n in notes if n['note_end_date'])
    index = app.build_note_date_index([ranged])
    assert bool(index) and len(index.get('2026-10-06', [])) == 1
    assert index.get('2026-10-04', []) == [] and index.get('2026-10-08', []) == []
    result = site.post(f'/account/notes/{ranged["id"]}/edit', data={'account_number':'north','body':'Updated','note_date':'','note_end_date':''})
    assert result.status_code == 302
    saved = customer_notes.get(app, 'north', ranged['id'])
    assert saved['body'] == 'Updated' and saved['note_date'] == '' and saved['note_end_date'] is None
    listing = html.fromstring(site.get('/customer/notes?account_number=north').data)
    assert len(listing.xpath('//a[contains(@class,"note-link")]')) == 3
    assert not listing.xpath('//textarea')
    assert 'Created ' in listing.text_content()


def test_invalid_ranges_preserve_draft_and_do_not_save(site):
    for fields in ({'note_end_date':'2026-10-07'}, {'note_date':'2026-10-08','note_end_date':'2026-10-07'}, {'note_date':'2026-02-30'}):
        response = post_note(site, body='Keep my draft', **fields)
        assert response.status_code == 400
        assert b'Keep my draft' in response.data
    assert app.list_account_notes('north') == []


def test_commission_own_notes_only_with_current_jurisdiction_and_approval(site):
    post_note(site, body='Customer original')
    original = app.list_account_notes('north')[0]
    reviewer = app.web_app.test_client()
    user = commission_sign_in(reviewer)
    created = post_note(reviewer, body='Reviewer comment', note_date='2026-10-05')
    assert created.status_code == 302
    note = next(n for n in app.list_account_notes('north') if n['author_kind'] == 'commission')
    assert note['staff_user_id'] == user['id'] and note['customer_user_id'] is None
    assert b'Reviewer comment' in site.get('/customer/notes?account_number=north').data
    assert b'Commission' in site.get(f'/customer/notes/{note["id"]}?account_number=north').data
    assert reviewer.post(f'/account/notes/{original["id"]}/edit', data={'account_number':'north','body':'Wrong'}).status_code == 403
    reviewer.post(f'/account/notes/{original["id"]}/delete', data={'account_number':'north'})
    assert customer_notes.get(app, 'north', original['id'])['body'] == 'Customer original'
    assert site.post(f'/account/notes/{note["id"]}/edit', data={'account_number':'north','body':'Wrong'}).status_code == 403
    assert reviewer.get(f'/notes/{note["id"]}?account_number=south').status_code == 403
    assert post_note(reviewer, account_number='south').status_code == 403
    assert reviewer.post(f'/account/notes/{note["id"]}/edit', data={'account_number':'north','body':'Reviewer revised'}).status_code == 302
    events = app.list_audit_events(action='account.note_updated')['events']
    assert any(e['actor_type']=='commission' and e['target_id']==str(note['id']) for e in events)
    commission_review.withdraw(app, user['id'])
    assert post_note(reviewer).status_code == 403
    assert reviewer.get(f'/notes/{note["id"]}?account_number=north').status_code == 403


def test_note_id_is_scoped_to_home_and_viewers_cannot_write(site):
    post_note(site)
    note = app.list_account_notes('north')[0]
    assert site.get(f'/customer/notes/{note["id"]}?account_number=south').status_code == 404
    assert site.post(f'/account/notes/{note["id"]}/edit', data={'account_number':'south','body':'Wrong'}).status_code == 404
    app.add_account_access_email('north', 'viewer@example.com', access_level='Viewer')
    viewer = app.web_app.test_client()
    customer_sign_in(viewer, email='viewer@example.com')
    assert post_note(viewer).status_code == 403
    assert viewer.get('/customer/notes/new?account_number=north').status_code == 403


def test_privacy_preserves_selected_home_and_signup_fields(site):
    site.get('/customer?account_number=south')
    document = html.fromstring(site.get('/customer/data-requests').data)
    assert 'No home yet' not in document.text_content()
    assert document.xpath('//nav[@aria-label="Main menu"]//a[contains(@href,"account_number=south")]')
    signup = html.fromstring(site.get('/signup').data)
    text = signup.text_content()
    assert 'Meter ID (optional)' in text and 'Matched electric company' not in text and 'Meter value' not in text
    assert signup.xpath('//details[@data-utility-choice and not(@open)]')


def test_date_formats_preserve_machine_values(site):
    post_note(site, note_date='2026-10-05')
    for value, expected in [('2026-10-05','October 5th, 2026'), ('2026-11-11','November 11th, 2026'), ('2026-12-23','December 23rd, 2026')]:
        assert app.long_date(value) == expected
    note = app.list_account_notes('north')[0]
    document = html.fromstring(site.get(f'/customer/notes/{note["id"]}?account_number=north&edit=1').data)
    assert document.xpath('//input[@name="note_date"]/@value') == ['2026-10-05']
