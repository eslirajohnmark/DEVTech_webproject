"""A new email sign-up confirms its address before it can sign in (Chapter 3). No real email is sent."""
import re

import pytest

import app as app_module
from app import db, Customer
from services import email_service

FORM = {'fullName': 'Rica Dela Cruz', 'email': 'rica@example.com', 'phone': '09171234567',
        'password': 'Strong#Pass1', 'rePassword': 'Strong#Pass1'}


@pytest.fixture
def outbox(app, monkeypatch):
    """Email switched on, and everything that would be sent captured."""
    sent = []
    monkeypatch.setenv('RESEND_API_KEY', 're_test_key')
    app.config['EMAIL_IN_TESTS'] = True
    monkeypatch.setattr(email_service, 'queue_email',
                        lambda to, subject, html_body, text_body, app=None: sent.append(
                            {'to': to, 'subject': subject, 'text': text_body}) or True)
    yield sent
    app.config['EMAIL_IN_TESTS'] = False


def _link(outbox):
    mail = [m for m in outbox if m['subject'].startswith('Confirm your')][-1]
    return re.search(r'http://localhost(/confirm-email/[^\s"<]+)', mail['text']).group(1)


def _sign_in(client, email='rica@example.com', password='Strong#Pass1'):
    return client.post('/login', data={'email': email, 'password': password}, follow_redirects=True)


def _signed_in(client):
    with client.session_transaction() as s:
        return s.get('role') == 'customer' and 'user_id' in s


def test_a_new_sign_up_confirms_its_email_before_signing_in(client, outbox):
    page = client.post('/register', data=FORM, follow_redirects=True).get_data(as_text=True)
    assert 'We sent a confirmation link to rica@example.com' in page
    user = Customer.query.filter_by(email='rica@example.com').one()
    assert user.email_confirm_pending is True
    assert any(m['to'] == 'rica@example.com' and m['subject'].startswith('Confirm your') for m in outbox)

    page = _sign_in(client).get_data(as_text=True)                    # right password, not confirmed yet
    assert 'Please confirm your email first' in page and 'Send a new confirmation link' in page
    assert not _signed_in(client)

    page = client.get(_link(outbox), follow_redirects=True).get_data(as_text=True)
    assert 'Email confirmed. You can sign in now.' in page
    assert db.session.get(Customer, user.id).email_confirm_pending is False
    _sign_in(client)
    assert _signed_in(client)


def test_a_wrong_password_says_nothing_about_confirmation(client, outbox):
    client.post('/register', data=FORM)
    page = _sign_in(client, password='Wrong#Pass1').get_data(as_text=True)
    assert 'Invalid email or password' in page and 'confirm your email' not in page


def test_resend_gives_the_same_answer_for_any_email(client, outbox):
    client.post('/register', data=FORM)
    outbox.clear()
    page = client.post('/confirm-email/resend', data={'email': 'rica@example.com'},
                       follow_redirects=True).get_data(as_text=True)
    assert 'a new link is on its way' in page and len(outbox) == 1
    outbox.clear()
    page = client.post('/confirm-email/resend', data={'email': 'nobody@example.com'},
                       follow_redirects=True).get_data(as_text=True)
    assert 'a new link is on its way' in page and outbox == []


def test_bad_expired_or_outdated_links_are_refused(client, outbox, monkeypatch):
    client.post('/register', data=FORM)
    link = _link(outbox)
    page = client.get('/confirm-email/not-a-real-token', follow_redirects=True).get_data(as_text=True)
    assert 'invalid or has expired' in page
    monkeypatch.setattr(app_module, 'CONFIRM_TOKEN_MAX_AGE', -1)
    assert 'invalid or has expired' in client.get(link, follow_redirects=True).get_data(as_text=True)
    monkeypatch.setattr(app_module, 'CONFIRM_TOKEN_MAX_AGE', 3600)
    user = Customer.query.filter_by(email='rica@example.com').one()
    user.email = 'rica.new@example.com'                               # the link was for the old address
    db.session.commit()
    assert 'invalid or has expired' in client.get(link, follow_redirects=True).get_data(as_text=True)
    assert db.session.get(Customer, user.id).email_confirm_pending is True


def test_if_the_email_cannot_be_sent_the_account_still_works(client, app, monkeypatch):
    monkeypatch.setenv('RESEND_API_KEY', 're_test_key')
    app.config['EMAIL_IN_TESTS'] = True
    monkeypatch.setattr(email_service, 'queue_email', lambda *a, **k: False)
    try:
        page = client.post('/register', data=FORM, follow_redirects=True).get_data(as_text=True)
    finally:
        app.config['EMAIL_IN_TESTS'] = False
    assert 'Registration successful' in page
    assert Customer.query.filter_by(email='rica@example.com').one().email_confirm_pending is False


def test_without_email_set_up_sign_up_works_at_once(client):
    client.post('/register', data=FORM)
    assert not Customer.query.filter_by(email='rica@example.com').one().email_confirm_pending
    _sign_in(client)
    assert _signed_in(client)


def test_older_accounts_and_password_resets_count_as_confirmed(client, outbox):
    old = Customer(username='old', email='old@example.com', full_name='Old Account', is_active=True)
    old.set_password('Strong#Pass1')
    db.session.add(old)
    db.session.commit()
    assert old.email_confirm_pending in (None, False)
    _sign_in(client, 'old@example.com')
    assert _signed_in(client)                                          # accounts made before the rule

    client.get('/logout')
    client.post('/register', data=FORM)
    client.post('/forgot-password', data={'email': 'rica@example.com'})
    mail = [m for m in outbox if 'Reset your' in m['subject']][-1]
    reset = re.search(r'http://localhost(/reset-password/[^\s"<]+)', mail['text']).group(1)
    client.post(reset, data={'password': 'Another#Pass2', 'confirm': 'Another#Pass2'})
    assert Customer.query.filter_by(email='rica@example.com').one().email_confirm_pending is False
