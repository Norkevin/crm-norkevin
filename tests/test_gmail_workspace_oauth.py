import json
import stat
from urllib.parse import parse_qs, urlsplit

import pytest

from src import email_delivery, gmail_delivery, saas


@pytest.mark.parametrize('google_email,verified,has_send,has_refresh', [
    ('own', True, True, True),
    ('other', True, True, True),
    ('own', False, True, True),
    ('own', True, False, True),
    ('own', True, True, False),
])
def test_gmail_oauth_binds_the_verified_mailbox_and_send_grant_to_the_workspace(
        flask_app, monkeypatch, tmp_path, google_email, verified, has_send, has_refresh):
    from app import _active_tenant_id

    owner_email = f'gmail-{google_email}-{verified}-{has_send}-{has_refresh}@example.test'.lower()
    owner, _ = saas.register_trial(owner_email, 'Gmail prueba')
    tenant_id = owner['tenant_id']
    monkeypatch.setenv('GOOGLE_CLIENT_ID', 'synthetic-client-id')
    monkeypatch.setenv('GOOGLE_CLIENT_SECRET', 'synthetic-client-secret')
    monkeypatch.setattr(gmail_delivery, 'tenant_resolver', _active_tenant_id)
    monkeypatch.setattr(gmail_delivery, '_token_path', lambda tenant_id=None: tmp_path / f'{tenant_id}.json')
    original = dict(email=owner_email, refresh_token='existing-refresh-token')
    gmail_delivery.save_token(original, tenant_id=tenant_id)

    client = flask_app.test_client()
    with client.session_transaction() as session:
        session.update(logged_in=True, tenant_id=tenant_id, user_email=owner_email)
    authorization = client.get('/auth/google/start')
    params = parse_qs(urlsplit(authorization.headers['Location']).query)
    assert params['login_hint'] == [owner_email]
    assert set(params['scope'][0].split()) == {gmail_delivery.SCOPE, 'openid', 'email'}

    class IdentityResponse:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return json.dumps({
                'email': owner_email.upper() if google_email == 'own' else 'other-workspace@example.test',
                'verified_email': verified,
            }).encode()

    def google_identity(request, **kwargs):
        assert request.full_url == 'https://www.googleapis.com/oauth2/v2/userinfo'
        return IdentityResponse()

    monkeypatch.setattr(gmail_delivery.urlrequest, 'urlopen', google_identity)
    monkeypatch.setattr(gmail_delivery, '_post_form', lambda *_: {
        'access_token': 'oauth-access-token',
        'refresh_token': 'oauth-refresh-token' if has_refresh else '',
        'scope': f'openid email {gmail_delivery.SCOPE}' if has_send else 'openid email',
    })
    response = client.get('/auth/google/callback', query_string={'state': params['state'][0], 'code': 'fake'})
    token = gmail_delivery.load_token(tenant_id)
    if google_email == 'own' and verified and has_send and has_refresh:
        assert 'google_status=connected' in response.headers['Location']
        assert token['refresh_token'] == 'oauth-refresh-token'
        assert gmail_delivery.connected_email(tenant_id).casefold() == owner_email
        assert gmail_delivery.is_connected(tenant_id)
        assert stat.S_IMODE((tmp_path / f'{tenant_id}.json').stat().st_mode) == 0o600

        def deliver_gmail(to, subject, body, *, metadata, **kwargs):
            assert metadata['tenant_id'] == tenant_id
            return email_delivery.DeliveryResult(ok=True, provider='gmail', message_id='synthetic-email')

        monkeypatch.setenv('DISABLE_OUTBOUND_EMAIL', '0')
        monkeypatch.setenv('OUTBOUND_EMAIL_ENABLED', '1')
        monkeypatch.setattr(email_delivery, '_send_gmail', deliver_gmail)
        delivered = email_delivery.send_email('recipient@example.test', 'Prueba', 'Prueba de entrega',
                                              metadata={'tenant_id': tenant_id})
        assert delivered.ok and delivered.provider == 'gmail'

        gmail_delivery.save_token(dict(token, email='other-workspace@example.test'), tenant_id=tenant_id)
        assert not gmail_delivery.is_connected(tenant_id)
        assert not gmail_delivery.connected_email(tenant_id)
    else:
        assert 'google_status=error' in response.headers['Location']
        assert token == original
