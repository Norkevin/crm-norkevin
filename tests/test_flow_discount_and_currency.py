import base64
import contextlib
import hmac
import io
import json
import re
import time
from datetime import date

import pytest

from src import recurrente


@pytest.mark.parametrize(('plan', 'interval', 'price'), [('starter', 'month', 1500), ('studio', 'year', 20000)])
def test_launch_coupon_preserves_renewal_price(monkeypatch, plan, interval, price):
    monkeypatch.setenv('FLOW_RECURRENTE_SECRET_KEY', 'sk_test_flow_only')
    checkout = {
        'id': 'ch_launch', 'checkout_url': 'https://app.recurrente.com/checkout/ch_launch',
        'status': 'paid', 'currency': 'USD', 'subtotal_in_cents': price,
        'total_in_cents': price // 2,
        'discount': {'amount_in_cents': price // 2, 'coupon': {'name': 'FLOW27', 'duration': 'once'}},
        'payment': {'paymentable': {'type': 'Subscription', 'id': 'su_launch'}},
    }

    def provider(request, **kwargs):
        if request.get_method() == 'POST':
            payload = json.loads(request.data)
            assert payload['discount_code'] == 'FLOW27'
            assert payload['items'][0]['amount_in_cents'] == price
            assert payload['items'][0]['billing_interval'] == interval
        return io.BytesIO(json.dumps(checkout).encode())

    monkeypatch.setattr(recurrente.urlrequest, 'urlopen', provider)
    result = recurrente.create_flow_subscription_checkout(
        tenant_id='test-flow', email='test@example.test', plan=plan, interval=interval,
        discount_code='FLOW27', success_url='https://example.test', cancel_url='https://example.test',
    )
    assert result['ok'] and result['discount_cents'] == price // 2
    assert recurrente.get_flow_checkout_subscription(result['checkout_id'], price) == 'su_launch'
    checkout['discount']['amount_in_cents'] -= 1
    assert recurrente.get_flow_checkout_subscription(result['checkout_id'], price) is None


def test_quote_usd_payment_and_overview(auth_client, monkeypatch):
    import app

    tenant_id = 'tenant-norkevin'
    assert auth_client.post('/api/settings/company', json={'currency': 'GTQ', 'usd_rate': '7.80'}).status_code == 200
    app.store.upsert('leads', {
        'id': 'lead-usd-quote', 'nombre': 'Cliente de prueba', 'email': 'usd@example.test',
        'tenant_id': tenant_id, 'status': 'Nuevo', 'fecha_tentativa': f'{date.today().year}-12-30',
    })
    draft = auth_client.post('/api/quotes/draft', json={'lead_id': 'lead-usd-quote'}).get_json()['quote_id']
    assert app.store.get('quotes', draft)['currency'] == 'GTQ'
    editor = auth_client.get(f'/quotes/{draft}/edit').get_data(as_text=True)
    assert 'disabled' not in re.search(r'<select[^>]+id="quote-currency"[^>]*>', editor)[0]
    endpoint = f'/api/quotes/{draft}'
    assert auth_client.post(endpoint + '/currency', json={'currency': 'XXX'}).status_code == 400
    assert auth_client.post(endpoint + '/currency', json={'currency': 'USD'}).status_code == 200
    assert auth_client.post(endpoint + '/options', json={
        'name': 'Foto', 'precio_base': '1000', 'currency': 'GTQ',
    }).status_code == 409
    option = auth_client.post(endpoint + '/options', json={
        'name': 'Foto', 'precio_base': '1000', 'currency': 'USD',
    }).get_json()['options'][0]
    assert auth_client.post(endpoint + '/currency', json={'currency': 'GTQ'}).status_code == 409
    editor = auth_client.get(f'/quotes/{draft}/edit').get_data(as_text=True)
    assert 'disabled' in re.search(r'<select[^>]+id="quote-currency"[^>]*>', editor)[0]
    token = auth_client.post(endpoint + '/send', json={}).get_json()['quote_url'].rsplit('/q/', 1)[1]
    assert 'US$1,000.00' in auth_client.get(f'/q/{token}').get_data(as_text=True)
    status = auth_client.post(f'/q/{token}/accept', json={'option_id': option['id'], 'plan_pago': 1}).status_code
    assert status in (200, 302)
    quote = app.store.get('quotes', draft)
    payment = next(row for row in app.store.list('payments') if row.get('quote_id') == quote['id'])
    assert app.store.get('jobs', quote['job_id'])['currency'] == payment['currency'] == 'USD'
    assert payment['amount'] == 1000
    assert 'US$1,000.00' in auth_client.get(f"/invoices/{payment['id']}").get_data(as_text=True)
    assert auth_client.get(f"/invoices/{payment['id']}/pdf").data.startswith(b'%PDF')
    assert auth_client.get(f'/q/{token}/pdf').data.startswith(b'%PDF')

    monkeypatch.setattr(recurrente, 'is_configured', lambda **kwargs: True)

    def create_link(**kwargs):
        assert kwargs['amount_in_cents'] == 100000 and kwargs['currency'] == 'USD'
        return {'ok': True, 'checkout_url': 'https://app.recurrente.com/checkout/usd', 'id': 'ch_usd'}

    monkeypatch.setattr(recurrente, 'create_checkout', create_link)
    assert auth_client.post(f"/api/payments/{payment['id']}/payment-link").status_code == 200
    assert 'Q7,800.00' in auth_client.get('/payments?year=all').get_data(as_text=True)
    assert auth_client.post('/api/settings/company', json={'currency': 'EUR', 'usd_rate': '0.90'}).status_code == 200
    assert 'EUR 900.00' in auth_client.get('/payments?year=all').get_data(as_text=True)
    new_draft = auth_client.post('/api/quotes/draft', json={'lead_id': 'lead-usd-quote'}).get_json()['quote_id']
    assert app.store.get('quotes', new_draft)['currency'] == 'EUR'
    assert app.store.get('quotes', draft)['currency'] == 'USD'


def test_annual_price_keeps_existing_checkout_and_subscription(flask_app):
    from src import saas

    existing, _ = saas.register_trial('precio-anterior@example.test', 'Prueba de precio')
    tenant_id = existing['tenant_id']
    with contextlib.closing(saas._connect()) as connection:
        connection.execute('''
            UPDATE flow_accounts
            SET pending_plan = 'starter', pending_interval = 'year', checkout_attempt = 'old',
                checkout_id = 'ch_old'
            WHERE tenant_id = ?
        ''', (tenant_id,))

    pending = saas.reserve_checkout_plan(tenant_id, 'starter', 'year')
    assert pending['billing_price_cents'] == 15000
    assert saas.account_for_checkout('ch_old')['billing_price_cents'] == 15000
    saas.apply_webhook('evt_price_old', 'intent.succeeded', 'su_old', checkout_id='ch_old')
    assert saas.account_for_tenant(tenant_id)['billing_price_cents'] == 15000

    fresh, _ = saas.register_trial('precio-nuevo@example.test', 'Prueba de precio nuevo')
    pending = saas.reserve_checkout_plan(fresh['tenant_id'], 'starter', 'year', 'FLOW27')
    assert pending['billing_price_cents'] == 10000
    assert saas.set_pending_checkout(fresh['tenant_id'], pending['checkout_attempt'], 'ch_new', 5000)
    checkout = saas.account_for_checkout('ch_new')
    assert checkout['billing_price_cents'] - checkout['pending_discount_cents'] == 5000
    saas.apply_webhook('evt_price_new', 'intent.succeeded', 'su_new', checkout_id='ch_new')
    active = saas.account_for_tenant(fresh['tenant_id'])
    assert active['billing_price_cents'] == 10000 and active['pending_discount_cents'] is None


def test_annual_renewal_receipt_uses_the_confirmed_charge(flask_app, monkeypatch):
    from src import saas

    key = b'flow-receipt-test-key'
    monkeypatch.setenv('FLOW_RECURRENTE_WEBHOOK_SECRET', 'whsec_' + base64.b64encode(key).decode())
    account, _ = saas.register_trial('comprobantes@example.test', 'Prueba de comprobantes')
    tenant_id = account['tenant_id']
    pending = saas.reserve_checkout_plan(tenant_id, 'starter', 'year', 'FLOW27')
    assert saas.set_pending_checkout(tenant_id, pending['checkout_attempt'], 'ch_receipt', 5000)

    def verify_checkout(checkout_id, price):
        assert (checkout_id, price) == ('ch_receipt', 10000)
        return 'su_receipt'

    monkeypatch.setattr(recurrente, 'get_flow_checkout_subscription', verify_checkout)
    client = flask_app.test_client()

    def deliver(intent_id, amount, number, created_at, *, event_id=None, valid=True):
        raw = json.dumps({
            'id': intent_id, 'status': 'succeeded', 'type': 'payment',
            'event_type': 'intent.succeeded', 'currency': 'USD', 'amount_in_cents': amount,
            'receipt_number': number, 'created_at': created_at, 'subscription': {'id': 'su_receipt'},
            'checkout': {'id': 'ch_receipt', 'total_in_cents': 5000,
                         'discount': {'amount_in_cents': 5000, 'coupon': {'name': 'FLOW27'}}},
        }).encode()
        message = event_id or f'evt_{intent_id}'
        stamp = str(int(time.time()))
        signature = hmac.digest(key, f'{message}.{stamp}.'.encode() + raw, 'sha256')
        return client.post('/webhooks/recurrente', data=raw, headers={
            'Content-Type': 'application/json', 'svix-id': message, 'svix-timestamp': stamp,
            'svix-signature': 'v1,' + (base64.b64encode(signature).decode() if valid else 'invalid'),
        })

    assert deliver('in_receipt_initial', 5000, '5101-6773', '2026-12-04T09:00:00Z').status_code == 200
    assert saas.account_for_tenant(tenant_id)['status'] == 'active'
    assert deliver('in_receipt_renewal', 10000, '9991-4053', '2027-12-04T09:00:00Z', valid=False).status_code == 401
    assert deliver('in_receipt_renewal', 10000, '9991-4053', '2027-12-04T09:00:00Z').status_code == 200
    assert deliver('in_receipt_renewal', 5000, '9991-4053', '2027-12-04T09:00:00Z', event_id='evt_duplicate').status_code == 200

    def sign_in(owner):
        with client.session_transaction() as session:
            session.update(logged_in=True, tenant_id=owner['tenant_id'], user_email=owner['email'])

    renewal_url = '/cuenta/plan/comprobantes/in_receipt_renewal'
    assert client.get(renewal_url).status_code == 302
    sign_in(account)
    plan = client.get('/cuenta/plan').get_data(as_text=True)
    assert renewal_url in plan and renewal_url + '/pdf' in plan
    receipt = client.get(renewal_url)
    body = receipt.get_data(as_text=True)
    assert receipt.status_code == 200 and 'no-store' in receipt.headers['Cache-Control']
    assert all(label in body for label in ('US$100.00', '9991-4053', 'Flow · anual', '4 de diciembre de 2027'))
    assert 'FLOW27' not in body and 'US$50.00' not in body
    assert client.get(renewal_url + '/pdf').data.startswith(b'%PDF-')
    assert 'US$50.00' in client.get('/cuenta/plan/comprobantes/in_receipt_initial').get_data(as_text=True)

    other, _ = saas.register_trial('sin-comprobantes@example.test', 'Otro espacio')
    sign_in(other)
    assert client.get(renewal_url).status_code == 404
    assert client.get(renewal_url + '/pdf').status_code == 404


def test_demo_receipt_is_available_only_to_the_configured_trial(flask_app):
    from src import saas
    from src.storage import store

    owner, _ = saas.register_trial('recibo-demo@example.test', 'Prueba de Flow')
    other, _ = saas.register_trial('otra-prueba@example.test', 'Otro espacio')
    tenant_id = owner['tenant_id']
    store.save_tenant_dict('flow_billing_demo', {
        'amount_cents': 10000, 'plan': 'starter', 'billing_interval': 'year',
        'paid_at': '2026-12-04T13:16:03-06:00', 'receipt_number': '9991-4053',
    }, tenant_id=tenant_id)
    client = flask_app.test_client()
    url = '/cuenta/plan/comprobantes/prueba'
    assert client.get(url).status_code == 302
    assert client.get(url + '/pdf').status_code == 302

    for account, expected in ((other, 404), (owner, 200)):
        with client.session_transaction() as session:
            session.update(logged_in=True, tenant_id=account['tenant_id'], user_email=account['email'])
        plan = client.get('/cuenta/plan').get_data(as_text=True)
        assert ('Ver comprobante de prueba' in plan and url + '/pdf' in plan) == (expected == 200)
        response = client.get(url)
        assert response.status_code == expected
        pdf = client.get(url + '/pdf')
        assert pdf.status_code == expected

    receipt = response.get_data(as_text=True)
    assert all(value in receipt for value in ('US$100.00', '9991-4053', 'Renovación simulada sin cargo real'))
    assert 'FLOW27' not in receipt and 'Pago confirmado' not in receipt
    assert 'no-store' in response.headers['Cache-Control']
    assert pdf.mimetype == 'application/pdf' and pdf.data.startswith(b'%PDF-')
    assert 'attachment' in pdf.headers['Content-Disposition']
    assert 'private, no-store' == pdf.headers['Cache-Control']
    assert saas.billing_receipt(tenant_id) is None
    assert saas.account_for_tenant(tenant_id)['status'] == 'trialing'
