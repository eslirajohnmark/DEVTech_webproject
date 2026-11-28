"""Google / Facebook sign-in for customers. The providers are faked: no request leaves the test."""
import pytest

import app as app_module
from app import db, Customer, Technician, oauth


@pytest.fixture
def keys(monkeypatch):
    for name in ('GOOGLE', 'FACEBOOK'):
        monkeypatch.setenv(f'{name}_CLIENT_ID', f'{name.lower()}-id')
        monkeypatch.setenv(f'{name}_CLIENT_SECRET', f'{name.lower()}-secret')


class FakeResponse:
    def __init__(self, data):
        self.data = data

    def json(self):
        return self.data


def fake_google(monkeypatch, **info):
    profile = {'sub': 'g-123', 'email': 'ana.cruz@gmail.com', 'name': 'Ana Cruz', 'email_verified': True, **info}
    monkeypatch.setattr(oauth.create_client('google'), 'authorize_access_token',
                        lambda **kw: {'access_token': 't', 'userinfo': profile})


def fake_facebook(monkeypatch, **info):
    profile = {'id': 'fb-77', 'email': 'ben.reyes@yahoo.com', 'name': 'Ben Reyes', **info}
    client = oauth.create_client('facebook')
    monkeypatch.setattr(client, 'authorize_access_token', lambda **kw: {'access_token': 't'})
    monkeypatch.setattr(client, 'get', lambda *a, **kw: FakeResponse(profile))


def test_buttons_show_only_when_the_keys_are_set(client, monkeypatch):
    for name in ('GOOGLE', 'FACEBOOK'):
        monkeypatch.delenv(f'{name}_CLIENT_ID', raising=False)
        monkeypatch.delenv(f'{name}_CLIENT_SECRET', raising=False)
    page = client.get('/login').get_data(as_text=True)
    assert '/login/google' not in page and 'or continue with' not in page
    r = client.get('/login/google')
    assert r.status_code == 302 and r.headers['Location'].endswith('/login')
    assert client.get('/login/google/callback').status_code == 404

    monkeypatch.setenv('GOOGLE_CLIENT_ID', 'id')
    monkeypatch.setenv('GOOGLE_CLIENT_SECRET', 'secret')
    page = client.get('/login').get_data(as_text=True)
    assert 'href="/login/google"' in page and '/login/facebook' not in page   # only Google is set up
    assert client.get('/login/twitter').status_code == 404


def test_the_button_sends_the_person_to_google(client, keys, monkeypatch):
    monkeypatch.setattr(oauth.google, 'load_server_metadata',
                        lambda: {'authorization_endpoint': 'https://accounts.google.com/o/oauth2/v2/auth'})
    r = client.get('/login/google')
    assert r.status_code == 302 and r.headers['Location'].startswith('https://accounts.google.com/o/oauth2/v2/auth')
    assert 'redirect_uri=http%3A%2F%2Flocalhost%2Flogin%2Fgoogle%2Fcallback' in r.headers['Location']
    assert 'state=' in r.headers['Location']
    r = client.get('/login/facebook')
    assert r.headers['Location'].startswith('https://www.facebook.com/v23.0/dialog/oauth')


def test_google_creates_a_customer_and_asks_for_the_missing_details(client, keys, monkeypatch):
    fake_google(monkeypatch)
    r = client.get('/login/google/callback?code=abc&state=xyz')
    assert r.status_code == 302 and r.headers['Location'].endswith('/user/profile')
    user = Customer.query.one()
    assert (user.email, user.full_name, user.oauth_provider, user.oauth_id) == ('ana.cruz@gmail.com', 'Ana Cruz',
                                                                            'google', 'g-123')
    with client.session_transaction() as s:
        assert s['role'] == 'customer' and s['user_id'] == user.id
    # The next time: the same account, straight to the dashboard.
    client.get('/logout')
    r = client.get('/login/google/callback?code=abc&state=xyz')
    assert r.headers['Location'].endswith('/user/dashboard') and Customer.query.count() == 1


def test_google_joins_an_existing_account_with_the_same_verified_email(client, keys, monkeypatch, customer):
    fake_google(monkeypatch, email=customer.email.upper())
    r = client.get('/login/google/callback?code=abc')
    assert r.headers['Location'].endswith('/user/dashboard')
    assert Customer.query.count() == 1 and db.session.get(Customer, customer.id).oauth_id == 'g-123'


def test_an_unverified_google_email_never_takes_over_an_account(client, keys, monkeypatch, customer):
    fake_google(monkeypatch, email=customer.email, email_verified=False)
    r = client.get('/login/google/callback?code=abc', follow_redirects=True)
    assert 'already exists' in r.get_data(as_text=True)
    assert db.session.get(Customer, customer.id).oauth_id is None
    with client.session_transaction() as s:
        assert 'user_id' not in s


def test_facebook_signs_up_but_never_joins_a_password_account_by_email(client, keys, monkeypatch, customer):
    fake_facebook(monkeypatch)
    r = client.get('/login/facebook/callback?code=abc')
    assert r.headers['Location'].endswith('/user/profile')
    assert Customer.query.filter_by(oauth_provider='facebook', oauth_id='fb-77').one().email == 'ben.reyes@yahoo.com'

    client.get('/logout')
    fake_facebook(monkeypatch, id='fb-99', email=customer.email)
    page = client.get('/login/facebook/callback?code=abc', follow_redirects=True).get_data(as_text=True)
    assert 'already exists' in page and db.session.get(Customer, customer.id).oauth_id is None


def test_staff_emails_cancel_and_errors_get_a_plain_answer(client, keys, monkeypatch, technician):
    fake_google(monkeypatch, email=technician.email)
    page = client.get('/login/google/callback?code=abc', follow_redirects=True).get_data(as_text=True)
    assert 'Invalid email or password.' in page and Customer.query.count() == 0

    page = client.get('/login/google/callback?error=access_denied', follow_redirects=True).get_data(as_text=True)
    assert 'Google sign-in was cancelled.' in page

    def broken(**kw):
        raise RuntimeError('mismatching_state')
    monkeypatch.setattr(oauth.google, 'authorize_access_token', broken)
    page = client.get('/login/google/callback?code=abc&state=forged', follow_redirects=True).get_data(as_text=True)
    assert 'Google sign-in did not finish' in page and Customer.query.count() == 0

    fake_facebook(monkeypatch, email=None)
    page = client.get('/login/facebook/callback?code=abc', follow_redirects=True).get_data(as_text=True)
    assert 'did not share your email address' in page and Customer.query.count() == 0


def test_a_deactivated_account_stays_out(client, keys, monkeypatch, customer):
    customer.is_active = False
    customer.oauth_provider, customer.oauth_id = 'google', 'g-123'
    db.session.commit()
    fake_google(monkeypatch)
    page = client.get('/login/google/callback?code=abc', follow_redirects=True).get_data(as_text=True)
    assert 'deactivated' in page
    with client.session_transaction() as s:
        assert 'user_id' not in s


def test_the_privacy_page_is_public(client):
    r = client.get('/privacy')
    page = r.get_data(as_text=True)
    assert r.status_code == 200 and 'id="delete"' in page and 'Google or Facebook' in page
    assert 'href="/privacy"' in client.get('/login').get_data(as_text=True)
