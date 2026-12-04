import contextlib
import io
import json
import re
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
