"""
recurrente.py - Genera links de pago con la API de Recurrente
(https://docs.recurrente.com), sin dependencias externas.

Multi-tenant (3 cuentas independientes): cada tenant conecta su PROPIA
cuenta de Recurrente desde Settings (ya no una unica llave global en el
.env). Las credenciales se cifran en reposo con Fernet (cryptography),
usando una clave derivada de FLASK_SECRET -- nunca se guardan en texto
plano ni se devuelven completas en ninguna respuesta de la API.

Flujo:
  1. Kevin obtiene su llave secreta en Recurrente > Configuracion > Llaves API.
  2. Desde Settings > Recurrente > "Conectar con Recurrente", la pega ahi
     (queda cifrada en data/recurrente_credentials_<tenant_id>.json).
  3. Desde Payments/Invoice, boton "Generar link de pago" -> POST
     /api/payments/<id>/payment-link -> create_checkout() -> guarda
     payment_link_url en el payment y lo muestra como boton "Pagar ahora".
"""
import base64
import hashlib
import hmac
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from urllib import request as urlrequest
from urllib.parse import quote, urlsplit
from urllib.error import HTTPError, URLError

from .storage import store

API_URL = 'https://app.recurrente.com/api/checkouts'
CREDENTIALS_TABLE = 'recurrente_credentials'


def _fernet():
    """Fernet key derivada de FLASK_SECRET -- no hace falta pedirle a
    Kevin una env var nueva en Render, y sigue siendo especifica de este
    despliegue (si FLASK_SECRET cambia, las credenciales guardadas dejan
    de poder descifrarse, igual que pasaria con cualquier llave rotada)."""
    from cryptography.fernet import Fernet

    secret = os.environ.get('FLASK_SECRET', 'norkevin-crm-dev-secret-change-me')
    digest = hashlib.sha256(secret.encode('utf-8')).digest()
    key = base64.urlsafe_b64encode(digest)
    return Fernet(key)


def _encrypt(value: str) -> str:
    if not value:
        return ''
    return _fernet().encrypt(value.encode('utf-8')).decode('utf-8')


def _decrypt(value: str) -> str:
    if not value:
        return ''
    try:
        return _fernet().decrypt(value.encode('utf-8')).decode('utf-8')
    except Exception:
        return ''


def _mask(value: str) -> str:
    if not value:
        return ''
    return '*' * len(value) if len(value) <= 4 else ('*' * (len(value) - 4)) + value[-4:]


def get_credentials(tenant_id=None) -> dict:
    """Uso interno -- credenciales YA DESCIFRADAS. Nunca exponer el
    resultado de esto directamente en una respuesta JSON."""
    raw = store.get_tenant_dict(CREDENTIALS_TABLE, tenant_id=tenant_id)
    return {
        'secret_key': _decrypt(raw.get('secret_key_encrypted', '')),
        'secret_key_test': _decrypt(raw.get('secret_key_test_encrypted', '')),
        'mode': raw.get('mode', 'live'),
        'connected_at': raw.get('connected_at'),
        'last_test_ok': raw.get('last_test_ok'),
        'last_error': raw.get('last_error'),
    }


def save_credentials(secret_key='', secret_key_test='', mode='live', tenant_id=None):
    from datetime import datetime
    existing = store.get_tenant_dict(CREDENTIALS_TABLE, tenant_id=tenant_id)
    updated = dict(existing)
    if secret_key:
        updated['secret_key_encrypted'] = _encrypt(secret_key)
    if secret_key_test:
        updated['secret_key_test_encrypted'] = _encrypt(secret_key_test)
    updated['mode'] = mode if mode in ('live', 'test') else 'live'
    updated['connected_at'] = datetime.now().isoformat()
    updated.pop('last_error', None)
    store.save_tenant_dict(CREDENTIALS_TABLE, updated, tenant_id=tenant_id)


def disconnect(tenant_id=None):
    store.save_tenant_dict(CREDENTIALS_TABLE, {}, tenant_id=tenant_id)


def connection_status(tenant_id=None) -> dict:
    """'connected' | 'not_connected' | 'error' -- para el bloque de
    Settings. Nunca incluye la llave completa, solo los ultimos 4
    caracteres para que Kevin reconozca cual tiene puesta."""
    raw = store.get_tenant_dict(CREDENTIALS_TABLE, tenant_id=tenant_id)
    creds = get_credentials(tenant_id=tenant_id)
    active_key = creds['secret_key_test'] if creds['mode'] == 'test' else creds['secret_key']
    if not active_key:
        return {'status': 'not_connected', 'mode': creds['mode'], 'masked_key': ''}
    if raw.get('last_error'):
        return {'status': 'error', 'mode': creds['mode'], 'masked_key': _mask(active_key), 'error': raw['last_error']}
    return {'status': 'connected', 'mode': creds['mode'], 'masked_key': _mask(active_key), 'connected_at': raw.get('connected_at')}


def test_connection(tenant_id=None) -> dict:
    """Valida la llave guardada contra la API real (GET a la misma base
    del endpoint de checkouts) sin crear ningun checkout de verdad."""
    from datetime import datetime
    creds = get_credentials(tenant_id=tenant_id)
    active_key = creds['secret_key_test'] if creds['mode'] == 'test' else creds['secret_key']
    if not active_key:
        return {'ok': False, 'error': 'No hay credenciales guardadas todavia'}

    req = urlrequest.Request(
        API_URL,
        method='GET',
        headers={'X-SECRET-KEY': active_key, 'Accept': 'application/json'},
    )
    raw = store.get_tenant_dict(CREDENTIALS_TABLE, tenant_id=tenant_id)
    try:
        with urlrequest.urlopen(req, timeout=10) as resp:
            if resp.status in (200, 201):
                raw.pop('last_error', None)
                raw['last_test_ok'] = datetime.now().isoformat()
                store.save_tenant_dict(CREDENTIALS_TABLE, raw, tenant_id=tenant_id)
                return {'ok': True}
    except HTTPError as e:
        if e.code == 401:
            msg = 'Llave invalida o revocada (401)'
        else:
            msg = f'Recurrente respondio HTTP {e.code}'
        raw['last_error'] = msg
        store.save_tenant_dict(CREDENTIALS_TABLE, raw, tenant_id=tenant_id)
        return {'ok': False, 'error': msg}
    except URLError as e:
        msg = f'No se pudo conectar con Recurrente: {e.reason}'
        raw['last_error'] = msg
        store.save_tenant_dict(CREDENTIALS_TABLE, raw, tenant_id=tenant_id)
        return {'ok': False, 'error': msg}
    except (TimeoutError, ValueError):
        msg = 'No se pudo confirmar la conexión con Recurrente. Vuelve a probar más tarde.'
        raw['last_error'] = msg
        store.save_tenant_dict(CREDENTIALS_TABLE, raw, tenant_id=tenant_id)
        return {'ok': False, 'error': msg}
    raw.pop('last_error', None)
    raw['last_test_ok'] = datetime.now().isoformat()
    store.save_tenant_dict(CREDENTIALS_TABLE, raw, tenant_id=tenant_id)
    return {'ok': True}


def is_test_mode(tenant_id=None) -> bool:
    return get_credentials(tenant_id=tenant_id)['mode'] == 'test'


def _secret_key(tenant_id=None) -> str:
    creds = get_credentials(tenant_id=tenant_id)
    return creds['secret_key_test'] if creds['mode'] == 'test' else creds['secret_key']


def is_configured(tenant_id=None) -> bool:
    return bool(_secret_key(tenant_id=tenant_id))


def _flow_billing_key():
    from .saas import is_staging

    key = os.environ.get('FLOW_RECURRENTE_SECRET_KEY', '').strip()
    if is_staging() and not key.startswith('sk_test_'):
        return ''
    return key


def flow_billing_ready():
    return bool(_flow_billing_key()
                and os.environ.get('FLOW_RECURRENTE_WEBHOOK_SECRET', '').strip().startswith('whsec_'))


def create_flow_subscription_checkout(*, tenant_id, email, plan, success_url, cancel_url,
                                      interval='month', attempt=None, discount_code=None, price_cents=None):
    """Create a hosted Flow subscription using the platform account."""
    from .saas import BILLING_INTERVALS, PLANS, plan_price_cents

    secret_key = _flow_billing_key()
    if not secret_key:
        return {'ok': False, 'error': 'La facturación de Flow todavía no está configurada.'}
    details = PLANS.get(plan)
    if not details or not tenant_id or not email or interval not in BILLING_INTERVALS:
        return {'ok': False, 'error': 'Revisa la cuenta y el plan seleccionados.'}

    price = plan_price_cents(plan, interval) if price_cents is None else price_cents
    payload = {
        'items': [{
            'name': details['name'],
            'amount_in_cents': price,
            'currency': 'USD',
            'charge_type': 'recurring',
            'billing_interval': interval,
            'billing_interval_count': 1,
        }],
        'metadata': {'flow_tenant_id': tenant_id, 'flow_plan': plan, 'flow_email': email},
        'success_url': success_url,
        'cancel_url': cancel_url,
    }
    if discount_code:
        payload['discount_code'] = discount_code
    # Keeps the older monthly reservation resumable and isolates each new attempt.
    order = f'flow-subscription:{tenant_id}:{plan}'
    if attempt:
        order += f':{interval}:{attempt}'
        payload['metadata']['flow_interval'] = interval
    idempotency_key = hashlib.sha256(order.encode()).hexdigest()
    req = urlrequest.Request(
        API_URL,
        data=json.dumps(payload).encode('utf-8'),
        method='POST',
        headers={
            'X-SECRET-KEY': secret_key,
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'Idempotency-Key': idempotency_key,
        },
    )
    try:
        with urlrequest.urlopen(req, timeout=15) as response:
            result = json.loads(response.read().decode('utf-8'))
        if not flow_checkout_url(result) or not result.get('id'):
            return {'ok': False, 'error': 'No pudimos abrir el pago. Vuelve a intentarlo.'}
        discount_cents = None
        if discount_code:
            confirmed = result if _flow_checkout_discount(result, price, discount_code) else get_flow_checkout(result['id'])
            if confirmed is None:
                return {'ok': False, 'error': 'No se pudo verificar el descuento. Puedes reintentar.'}
            if not _flow_checkout_discount(confirmed, price, discount_code):
                return {'ok': False, 'rejected': True,
                        'error': 'No pudimos aplicar el código. Revísalo o déjalo vacío para continuar.'}
            discount_cents = confirmed['discount']['amount_in_cents']
        return {'ok': True, 'checkout_id': result['id'], 'checkout_url': result['checkout_url'],
                'discount_cents': discount_cents}
    except HTTPError as exc:
        if discount_code and exc.code in (400, 422):
            return {'ok': False, 'rejected': True,
                    'error': 'No se pudo aplicar el código. Revisa que esté vigente o déjalo vacío.'}
        return {'ok': False, 'rejected': exc.code in (400, 422),
                'error': 'No pudimos iniciar el pago. Vuelve a intentarlo.'}
    except (URLError, TimeoutError, ValueError, TypeError, KeyError) as exc:
        return {'ok': False, 'error': 'No se pudo confirmar el checkout. Puedes reintentar.'}


def verify_flow_webhook(raw_body, headers):
    secret = os.environ.get('FLOW_RECURRENTE_WEBHOOK_SECRET', '').strip()
    message_id = headers.get('svix-id', '')
    timestamp = headers.get('svix-timestamp', '')
    signatures = headers.get('svix-signature', '')
    if not secret.startswith('whsec_') or not message_id or not timestamp or not signatures:
        return False
    try:
        if abs(time.time() - int(timestamp)) > 300:
            return False
        key = base64.b64decode(secret.removeprefix('whsec_'), validate=True)
    except (ValueError, TypeError):
        return False
    signed = message_id.encode() + b'.' + timestamp.encode() + b'.' + raw_body
    expected = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
    return any(
        hmac.compare_digest(expected, signature[3:])
        for signature in signatures.split()
        if signature.startswith('v1,')
    )


def flow_receipt_from_intent(intent):
    # A renewal can include the discounted checkout from the first payment.
    # The actual charge and its receipt number belong to the intent itself.
    if (intent.get('type'), intent.get('status'), intent.get('currency')) != ('payment', 'succeeded', 'USD'):
        return None
    intent_id = intent.get('id')
    amount = intent.get('amount_in_cents')
    if (not isinstance(intent_id, str) or not re.fullmatch(r'in_[a-zA-Z0-9_]{1,64}', intent_id)
            or type(amount) is not int or not 0 < amount < 2**63):
        return None
    try:
        paid_at = datetime.fromisoformat(intent['created_at'])
    except (KeyError, TypeError, ValueError):
        return None
    if paid_at.tzinfo is None:
        return None
    number = str(intent.get('receipt_number') or '')
    return {
        'intent_id': intent_id,
        'amount_cents': amount,
        'paid_at': paid_at.astimezone(timezone.utc).isoformat(),
        'receipt_number': number if re.fullmatch(r'[0-9-]{1,40}', number) else intent_id,
    }


def flow_checkout_url(checkout):
    url = checkout.get('checkout_url') if isinstance(checkout, dict) else None
    if isinstance(url, str):
        location = urlsplit(url)
        if location.scheme == 'https' and location.hostname == 'app.recurrente.com':
            return url
    return None


def get_flow_checkout(checkout_id, *, remove_items=None):
    secret_key = _flow_billing_key()
    if not secret_key:
        return None
    headers = {'X-SECRET-KEY': secret_key, 'Accept': 'application/json'}
    body = None
    if remove_items is not None:
        headers['Content-Type'] = 'application/json'
        expires_at = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
        body = json.dumps({
            'expires_at': expires_at,
            'items': [{'id': item, 'deleted': True} for item in remove_items],
        }).encode('utf-8')
    req = urlrequest.Request(f'{API_URL}/{quote(checkout_id, safe="")}',
                             data=body, headers=headers, method='PATCH' if body else 'GET')
    try:
        with urlrequest.urlopen(req, timeout=10) as response:
            checkout = json.load(response)
        if isinstance(checkout, dict) and checkout.get('id') == checkout_id:
            return checkout
    except (URLError, TimeoutError, ValueError):
        pass
    return None


def flow_checkout_closed(checkout):
    return (checkout.get('status') == 'expired'
            or (checkout.get('status') == 'unpaid' and checkout.get('items') == []
                and checkout.get('total_in_cents') == 0))


def _flow_checkout_discount(checkout, price_cents, code=None):
    discount = checkout.get('discount')
    if not isinstance(discount, dict):
        return False
    coupon = discount.get('coupon')
    amount = discount.get('amount_in_cents')
    return (isinstance(coupon, dict) and isinstance(coupon.get('name'), str)
            and (not code or coupon['name'].upper() == code)
            and type(amount) is int and 0 < amount < price_cents
            and checkout.get('currency') == 'USD'
            and checkout.get('subtotal_in_cents') == price_cents
            and checkout.get('total_in_cents') == price_cents - amount)


def get_flow_checkout_subscription(checkout_id, price_cents):
    """Confirm the initial payment with the platform account before unlocking Flow."""
    checkout = get_flow_checkout(checkout_id) or {}
    if checkout.get('status') != 'paid' or checkout.get('currency') != 'USD':
        return None
    if checkout.get('total_in_cents') != price_cents and not _flow_checkout_discount(checkout, price_cents):
        return None
    payment = checkout.get('payment') or {}
    paymentable = payment.get('paymentable') if isinstance(payment, dict) else None
    if isinstance(paymentable, dict) and paymentable.get('type') == 'Subscription':
        subscription_id = paymentable.get('id')
        if isinstance(subscription_id, str) and subscription_id.startswith('su_'):
            return subscription_id
    return None


def create_checkout(*, name: str, amount_in_cents: int, currency: str = 'GTQ',
                     success_url: str = None, cancel_url: str = None, tenant_id=None) -> dict:
    """Crea un checkout en Recurrente usando la llave DE LA CUENTA tenant_id
    (nunca una global) y devuelve {'ok': True, 'checkout_url': ..., 'id': ...}
    o {'ok': False, 'error': ...} si algo falla."""
    secret_key = _secret_key(tenant_id=tenant_id)
    if not secret_key:
        return {'ok': False, 'error': 'Recurrente no esta conectado para esta cuenta. Conectalo en Settings.'}

    if currency not in ('GTQ', 'USD'):
        return {'ok': False, 'error': 'Recurrente cobra en GTQ y USD. Registra este pago en Flow por el medio que acuerdes con el cliente.'}
    if type(amount_in_cents) is not int:
        return {'ok': False, 'error': 'Revisa el monto en centavos antes de generar el pago.'}
    min_cents = 500 if currency == 'GTQ' else 100
    if amount_in_cents < min_cents:
        return {'ok': False, 'error': f'El monto minimo para {currency} es {min_cents} centavos'}

    payload = {
        'items': [{
            'name': name[:200],
            'amount_in_cents': amount_in_cents,
            'currency': currency,
            'quantity': 1,
        }],
    }
    if success_url:
        payload['success_url'] = success_url
    if cancel_url:
        payload['cancel_url'] = cancel_url

    body = json.dumps(payload).encode('utf-8')
    req = urlrequest.Request(
        API_URL,
        data=body,
        method='POST',
        headers={
            'X-SECRET-KEY': secret_key,
            'Content-Type': 'application/json',
            'Accept': 'application/json',
        },
    )
    try:
        with urlrequest.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode('utf-8'))
            checkout_url = data.get('checkout_url') if isinstance(data, dict) else None
            parsed = urlsplit(checkout_url or '')
            if parsed.scheme != 'https' or not parsed.hostname or parsed.username or not data.get('id'):
                return {'ok': False, 'error': 'Recurrente no devolvió un enlace de pago válido. No se guardó ningún link.'}
            return {'ok': True, 'checkout_url': checkout_url, 'id': data['id']}
    except HTTPError as e:
        try:
            err_body = json.loads(e.read().decode('utf-8'))
            msg = err_body.get('error') or str(err_body)
        except Exception:
            msg = f'HTTP {e.code}'
        return {'ok': False, 'error': f'Recurrente: {msg}'}
    except URLError as e:
        return {'ok': False, 'error': f'No se pudo conectar con Recurrente: {e.reason}'}
    except (TimeoutError, ValueError, TypeError, KeyError):
        return {'ok': False, 'error': 'No se pudo confirmar la respuesta de Recurrente. Revisa la conexión antes de reintentar.'}
