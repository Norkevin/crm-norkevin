"""Run Flow signup and a 100-account burst against local Gunicorn.

Run with .venv/bin/python tools/check_flow_signup.py. Uses scratch storage and
simulates provider responses at the outbound HTTP boundary.
"""
import argparse
import base64
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import hmac
from http.cookiejar import CookieJar
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import statistics
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier
import time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import build_opener, HTTPCookieProcessor, HTTPRedirectHandler, Request


ROOT = Path(__file__).resolve().parents[1]
WEBHOOK_KEY = b'local-flow-test-webhook-key'
PRIVATE_CANARY = 'PRIVADO_SOLO_ESTUDIO_INTERNO'
SERVER_MODULE = '''
import io
import json
from urllib.parse import parse_qs
from urllib.error import HTTPError

from src import google_login, recurrente

checkouts = {}
lookup_attempts = {}

def fake_provider(req, **kwargs):
    if req.full_url == google_login.TOKEN_URL:
        code = parse_qs(req.data.decode())['code'][0]
        payload = {'access_token': code}
    elif req.full_url == google_login.USERINFO_URL:
        code = req.get_header('Authorization').split()[-1]
        payload = {'email': code + '@example.test', 'verified_email': True, 'name': 'Persona QA'}
    elif req.full_url == recurrente.API_URL and req.get_method() == 'POST':
        body = json.loads(req.data)
        key = req.get_header('Idempotency-key')
        assert key and req.get_header('X-secret-key') == 'sk_test_flow_simulado'
        interval = body['metadata']['flow_interval']
        studio = body['metadata']['flow_plan'] == 'studio'
        amount = (20000 if studio else 10000) if interval == 'year' else (2500 if studio else 1500)
        code = body.get('discount_code')
        if code not in (None, 'FLOW27'):
            raise HTTPError(req.full_url, 422, 'Expired code', {}, None)
        discount = {'amount_in_cents': amount // 2, 'coupon': {'name': code, 'duration': 'once'}} if code else None
        assert body['items'] == [{
            'name': 'Flow Studio' if body['metadata']['flow_plan'] == 'studio' else 'Flow',
            'amount_in_cents': amount,
            'currency': 'USD', 'charge_type': 'recurring',
            'billing_interval': interval, 'billing_interval_count': 1,
        }]
        assert '/cuenta/plan?checkout=return' in body['success_url']
        checkout_id = 'ch_' + key[:16]
        checkout_data = {'subtotal_in_cents': amount, 'currency': 'USD', 'discount': discount,
                         'total_in_cents': amount - (amount // 2 if discount else 0)}
        checkouts.setdefault(checkout_id, {'checkout_data': checkout_data, 'expired': False})
        payload = {'id': checkout_id, 'checkout_url': 'https://app.recurrente.com/checkout-session/' + checkout_id,
                   **checkout_data}
    elif req.full_url.startswith(recurrente.API_URL + '/') and req.get_method() in ('GET', 'PATCH'):
        checkout_id = req.full_url.rsplit('/', 1)[1]
        record = checkouts[checkout_id]
        if req.get_method() == 'PATCH':
            assert json.loads(req.data)['items'] == [{'id': 'it_fixture', 'deleted': True}]
            record['expired'] = True
        lookup_attempts[checkout_id] = lookup_attempts.get(checkout_id, 0) + 1
        checkout_data = record['checkout_data']
        unpaid_lookups = 2 if checkout_data['discount'] else 1
        waiting = (record['expired'] or checkout_data['subtotal_in_cents'] == 10000
                   or lookup_attempts[checkout_id] <= unpaid_lookups)
        payload = {**checkout_data, 'id': checkout_id, 'status': 'unpaid' if waiting else 'paid',
                   'total_in_cents': 0 if record['expired'] else checkout_data['total_in_cents'],
                   'items': [] if record['expired'] else [{'id': 'it_fixture'}],
                   'checkout_url': 'https://app.recurrente.com/checkout-session/' + checkout_id,
                   'payment': {'paymentable': {'type': 'Subscription', 'id': 'su_' + checkout_id}}}
    else:
        raise AssertionError('Unexpected outbound HTTP call during Flow QA')
    return io.BytesIO(json.dumps(payload).encode())

google_login.urlrequest.urlopen = fake_provider
from wsgi import app
app.config['SESSION_COOKIE_SECURE'] = False  # The test uses loopback HTTP.
'''


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Session:
    def __init__(self, origin):
        self.origin = origin
        self.opener = build_opener(HTTPCookieProcessor(CookieJar()), NoRedirect())

    def send(self, path, *, status=200, form=None, body=None, headers=None):
        headers = dict(headers or {})
        if form is not None:
            body = urlencode(form).encode()
            headers['Content-Type'] = 'application/x-www-form-urlencoded'
        req = Request(self.origin + path, data=body, headers=headers)
        try:
            response = self.opener.open(req, timeout=25)
        except HTTPError as error:
            response = error
        with response:
            content = response.read().decode()
            assert response.code == status, (path, status, response.code, content[:240])
            return response.headers, content

    def start_signup(self, plan='starter'):
        _, page = self.send('/registro')
        headers, _ = self.send('/registro', status=302, form={
            'csrf_token': csrf(page), 'company_name': 'Estudio Lumen QA', 'plan': plan,
        })
        headers, _ = self.send(headers['Location'], status=302)
        query = parse_qs(urlsplit(headers['Location']).query)
        assert urlsplit(headers['Location']).hostname == 'accounts.google.com'
        return query['state'][0]

    def post_json(self, path, data, status=200):
        _, body = self.send(path, body=json.dumps(data).encode(), status=status,
                            headers={'Content-Type': 'application/json'})
        return json.loads(body)

    def finish_signup(self, code, state):
        path = '/auth/google/login/callback?' + urlencode({'code': code, 'state': state})
        headers, _ = self.send(path, status=302)
        assert headers['Location'] == '/onboarding', headers['Location']
        return self.send(headers['Location'])[1]


def csrf(page):
    return re.search(r'name="csrf_token" value="([^"]+)"', page)[1]


def webhook(client, value, event_id, *, status=200, valid=True):
    raw = json.dumps(value).encode()
    timestamp = str(int(time.time()))
    signature = hmac.new(WEBHOOK_KEY, f'{event_id}.{timestamp}.'.encode() + raw, sha256).digest()
    client.send('/webhooks/recurrente', body=raw, status=status, headers={
        'Content-Type': 'application/json', 'svix-id': event_id, 'svix-timestamp': timestamp,
        'svix-signature': 'v1,' + (base64.b64encode(signature).decode() if valid else 'invalid'),
    })


def check_journey(origin, data):
    client = Session(origin)
    page = client.finish_signup('owner', client.start_signup())
    assert 'Estudio Lumen QA' in page
    headers, _ = client.send('/onboarding', status=302, form={
        'csrf_token': csrf(page), 'company_name': 'Lumen Fotografía',
        'email': 'contacto@example.test', 'phone': '55550000', 'currency': 'USD',
    })
    assert headers['Location'] == '/cuenta/plan'
    _, page = client.send('/cuenta/plan')
    assert '30 días' in page and 'US$15.00' in page and 'US$25.00' in page
    assert 'Activar un plan ahora' in page and 'Ir a mi espacio de trabajo' in page
    _, page = client.send('/cuenta/plan?activar=1')
    assert 'US$100 al año' in page and 'Ahorras US$80 al año' in page
    client.send('/cuenta/plan/checkout', status=400, form={'csrf_token': csrf(page), 'interval': 'day'})
    _, page = client.send('/cuenta/plan?activar=1')
    headers, _ = client.send('/cuenta/plan/checkout', status=303,
                             form={'csrf_token': csrf(page), 'interval': 'year'})
    first_checkout = headers['Location']
    _, page = client.send('/cuenta/plan')
    headers, _ = client.send('/cuenta/plan/checkout', status=303,
                             form={'csrf_token': csrf(page), 'interval': 'year'})
    assert headers['Location'] == first_checkout
    _, page = client.send('/cuenta/plan')
    client.send('/cuenta/plan/cambiar-checkout', status=302, form={'csrf_token': csrf(page)})
    assert '/cuenta/plan?error=teams_plan' in client.send('/teams', status=302)[0]['Location']
    client.send('/api/teams/summary', status=403)
    homepage = client.send('/dashboard')[1]
    assert 'Ver cliente de ejemplo' in homepage and 'href="/teams"' not in homepage
    sample = client.send('/clients/ejemplo')[1]
    assert all(v in sample for v in ('Andrea Ejemplo', 'andrea@example.com', 'Pagado', 'Pendiente'))
    assert 'Andrea Ejemplo' not in client.send('/api/clients/export.csv')[1]
    _, page = client.send('/settings/email-templates')
    assert 'Ejemplo · seguimiento' in page and PRIVATE_CANARY not in page
    assert 'Formulario Norkevin' not in page
    assert 'Kevin Lemus' not in client.send('/settings/email-template-sample/quote')[1]

    with sqlite3.connect(data / 'flow_accounts.sqlite3') as db:
        tenant_id, created, trial_end = db.execute(
            'SELECT tenant_id, created_at, trial_ends_at FROM flow_accounts WHERE email = ?',
            ('owner@example.test',),
        ).fetchone()
        assert datetime.fromisoformat(trial_end) - datetime.fromisoformat(created) == timedelta(days=30)
    settings = json.loads((data / f'settings_{tenant_id}.json').read_text())['company']
    assert settings['name'] == 'Lumen Fotografía' and settings['currency'] == 'USD'
    edited = client.post_json('/api/settings/email-templates', {
        'id': tenant_id + '-tpl-seguimiento', 'name': 'Seguimiento Lumen',
        'asunto': 'Tu evento', 'cuerpo': 'Hola {{nombre}}',
    })
    assert edited['ok']
    assert 'Seguimiento Lumen' in client.send('/settings/email-templates')[1]
    assert 'Tu plan de Flow' in client.send('/settings')[1]
    editor = client.send('/workflow-editor')[1]
    assert '¿Pudiste revisar nuestra propuesta?' not in editor  # owner edited this template
    assert 'Tu evento' in editor and 'Gracias por escribirnos' in editor
    assert '¿Dejamos en pausa la propuesta?' in editor and 'Levanta muertos' not in editor
    assert 'Sin plantilla vinculada' not in editor and PRIVATE_CANARY not in editor
    duplicate = Session(origin)
    duplicate.finish_signup('owner', duplicate.start_signup())
    assert 'Seguimiento Lumen' in duplicate.send('/settings/email-templates')[1]

    expire_trial(data, 'owner')
    assert client.send('/dashboard', status=302)[0]['Location'] == '/cuenta/plan'
    _, page = client.send('/cuenta/plan')
    headers, _ = client.send('/cuenta/plan/checkout', status=303, form={'csrf_token': csrf(page)})
    checkout_id = headers['Location'].rsplit('/', 1)[1]
    _, page = client.send('/cuenta/plan?checkout=return')
    assert 'esperando la confirmación' in page

    payment = {'event_type': 'intent.succeeded', 'status': 'succeeded', 'currency': 'USD',
               'amount_in_cents': 1500, 'checkout': {'id': checkout_id},
               'customer': {'email': 'billing@example.test'}}
    webhook(client, payment, 'msg_bad_signature', status=401, valid=False)
    webhook(client, {'event_type': 'subscription.create', 'id': 'su_unrelated',
                     'customer_email': 'owner@example.test'}, 'msg_unrelated')
    webhook(client, dict(payment, event_type='intent.failed', status='failed'), 'msg_declined')
    webhook(client, payment, 'msg_confirmed', status=503)
    assert 'Tu prueba terminó' in client.send('/cuenta/plan')[1], 'A payment must match the pending checkout'
    webhook(client, payment, 'msg_confirmed')
    webhook(client, payment, 'msg_confirmed')
    assert 'Tu suscripción está activa' in client.send('/cuenta/plan')[1]
    assert 'Lumen Fotografía' in client.send('/dashboard')[1]
    with sqlite3.connect(data / 'flow_accounts.sqlite3') as db:
        assert db.execute('SELECT subscription_id FROM flow_accounts WHERE tenant_id = ?', (tenant_id,)).fetchone() == ('su_' + checkout_id,)
        assert db.execute("SELECT COUNT(*) FROM flow_webhook_events WHERE event_id = 'msg_confirmed'").fetchone() == (1,)
    check_jobs(client, expected_limit=20)
    print('Recorrido OK: alta, configuración, plantilla editable, 30 días, vencimiento, checkout, firma y acceso reactivado.', flush=True)

    studio = Session(origin)
    studio.finish_signup('studio', studio.start_signup())
    assert 'Seguimiento Lumen' not in studio.send('/settings/email-templates')[1]
    page = studio.send('/cuenta/plan?activar=1')[1]
    studio.send('/cuenta/plan/seleccionar', status=302,
                form={'csrf_token': csrf(page), 'plan': 'studio'})
    page = studio.send('/cuenta/plan?activar=1')[1]
    assert 'Ahorras US$100 al año' in page and 'Aplicar cupón' in page
    _, page = studio.send('/cuenta/plan/checkout', status=422,
                          form={'csrf_token': csrf(page), 'interval': 'year',
                                'discount_code': 'VENCIDO', 'intent': 'apply_coupon'})
    assert 'No se pudo aplicar el código' in page and 'value="year" checked' in page
    headers, _ = studio.send('/cuenta/plan/checkout', status=303,
                             form={'csrf_token': csrf(page), 'interval': 'year',
                                   'discount_code': 'flow27', 'intent': 'apply_coupon'})
    assert headers['Location'] == '/cuenta/plan?activar=1'
    _, page = studio.send(headers['Location'])
    assert 'Cupón FLOW27 aplicado' in page and 'Total del primer cobro' in page and 'US$100.00' in page
    assert 'US$200.00 al año' in page and '>Continuar al pago<' in page
    headers, _ = studio.send('/cuenta/plan/checkout', status=303,
                             form={'csrf_token': csrf(page), 'interval': 'year'})
    studio_checkout = headers['Location'].rsplit('/', 1)[1]
    studio_payment = {'eventType': 'intent.succeeded', 'data': dict(payment, amount_in_cents=10000,
                                                                   checkout={'id': studio_checkout})}
    webhook(studio, studio_payment, 'msg_studio', status=503)
    webhook(studio, studio_payment, 'msg_studio')
    studio_plan = studio.send('/cuenta/plan')[1]
    assert 'Tu suscripción está activa en el plan Flow Studio' in studio_plan and 'US$200 al año' in studio_plan
    studio.send('/teams')
    studio.send('/api/teams/summary')
    check_jobs(studio, expected_limit=None)
    print('Planes OK: Flow bloqueó el trabajo activo 21 y aceptó otro al archivar uno. Flow Studio aceptó 21.', flush=True)


def expire_trial(data, username):
    expired = datetime.now(timezone.utc) - timedelta(seconds=1)
    with sqlite3.connect(data / 'flow_accounts.sqlite3') as db:
        db.execute('UPDATE flow_accounts SET trial_ends_at = ? WHERE email = ?',
                   (expired.isoformat(), username + '@example.test'))


def expire_staging_trial(email):
    data_dir = os.environ.get('CRM_DATA_DIR')
    if os.environ.get('FLOW_STAGING') != '1' or data_dir != '/var/data':
        raise SystemExit('Este comando requiere el shell del servicio de pruebas.')
    email = email.strip().lower()
    allowed = os.environ.get('FLOW_SIGNUP_ALLOWED_EMAILS', '').lower().split(',')
    if not email or email not in {item.strip() for item in allowed}:
        raise SystemExit('El correo tiene que estar autorizado en el entorno de pruebas.')
    database = Path(data_dir) / 'flow_accounts.sqlite3'
    if not database.is_file():
        raise SystemExit('Primero completa el registro con Google.')
    with sqlite3.connect(database) as db:
        updated = db.execute('''
            UPDATE flow_accounts SET trial_ends_at = ?
            WHERE email = ? AND status = 'trialing' AND pending_plan IS NULL
        ''', (datetime.now(timezone.utc).isoformat(), email))
        if updated.rowcount != 1:
            raise SystemExit('La cuenta de prueba no existe o ya inició un checkout.')
    print('Prueba gratuita vencida para la cuenta seleccionada.')


def check_jobs(client, expected_limit):
    new_client = client.post_json('/api/clients/new', {'first_name': 'Cliente', 'last_name': 'QA'})
    client_id = new_client['client_id']
    job_ids = []
    for index in range(expected_limit or 21):
        job = client.post_json('/api/jobs/new', {'nombre': f'Trabajo {index + 1}', 'client_id': client_id})
        job_ids.append(job['job_id'])
    if expected_limit:
        payload = {'nombre': 'Trabajo después del límite', 'client_id': client_id}
        assert not client.post_json('/api/jobs/new', payload, status=402)['ok']
        client.post_json(f'/api/jobs/{job_ids[0]}/status', {'status': 'Archivado'})
        assert client.post_json('/api/jobs/new', payload)['ok']


def check_burst(origin, data, count=100):
    start = None

    def mark_start():
        nonlocal start
        start = time.perf_counter()

    gate = Barrier(count + 1, action=mark_start, timeout=25)

    def signup(index):
        client = Session(origin)
        try:
            state = client.start_signup()
            gate.wait()
            request_start = time.perf_counter()
            assert 'Estudio Lumen QA' in client.finish_signup(f'burst-{index}', state)
            return time.perf_counter() - request_start
        except Exception:
            gate.abort()
            raise

    with ThreadPoolExecutor(max_workers=count) as workers:
        requests = [workers.submit(signup, index) for index in range(count)]
        gate.wait()
        times = sorted(request.result() for request in requests)
        total = time.perf_counter() - start

    with sqlite3.connect(data / 'flow_accounts.sqlite3') as db:
        tenants = db.execute("SELECT tenant_id, slug, status, defaults_seeded FROM flow_accounts WHERE email LIKE 'burst-%'").fetchall()
    assert len(tenants) == len({row[0] for row in tenants}) == len({row[1] for row in tenants}) == count
    template_counts = Counter(template.get('tenant_id') for template in json.loads((data / 'email_templates.json').read_text()))
    for tenant_id, _, state, seeded in tenants:
        assert state == 'trialing' and seeded == 2 and template_counts[tenant_id] == 8
        settings_path = data / f'settings_{tenant_id}.json'
        assert json.loads(settings_path.read_text())['company']['name'] == 'Estudio Lumen QA'
    print(f'Carga OK: {count}/{count} cuentas, {count * 8} plantillas, 0 errores. '
          f'Total {total:.3f}s, mediana {statistics.median(times):.3f}s, '
          f'p95 {times[(count * 95 + 99) // 100 - 1]:.3f}s, máximo {max(times):.3f}s.', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    options = parser.add_mutually_exclusive_group()
    options.add_argument('--load-only', action='store_true', help='Run the burst with synthetic identities.')
    options.add_argument('--expire-trial', metavar='EMAIL', help='Expire an invited trial in Render staging.')
    args = parser.parse_args()
    if args.expire_trial:
        expire_staging_trial(args.expire_trial)
        return

    disk = os.environ.get('CRM_DATA_DIR') if os.environ.get('FLOW_STAGING') == '1' else None
    with TemporaryDirectory(prefix='flow-signup-qa-', dir=disk) as directory:
        data = Path(directory)
        (data / 'flow_qa_server.py').write_text(SERVER_MODULE)
        (data / 'gunicorn_qa.py').write_text('control_socket_disable = True\n')
        (data / 'email_templates.json').write_text(json.dumps([
            {'id': 'tpl-paquetes', 'tenant_id': 'internal-fixture', 'name': PRIVATE_CANARY},
        ]))
        with socket.socket() as address:
            address.bind(('127.0.0.1', 0))
            port = address.getsockname()[1]
        origin = f'http://127.0.0.1:{port}'
        emails = [f'{name}@example.test' for name in ('owner', 'studio', *(f'burst-{i}' for i in range(100)))]
        environment = dict(os.environ, CRM_DATA_DIR=directory, PYTHON_DOTENV_DISABLED='1',
                           RENDER_EXTERNAL_URL='',
                           PYTHONPATH=os.pathsep.join((directory, str(ROOT))),
                           FLASK_SECRET='local-flow-qa-secret-not-for-production',
                           GOOGLE_CLIENT_ID='flow-qa.apps.googleusercontent.com', GOOGLE_CLIENT_SECRET='fake',
                           FLOW_RECURRENTE_SECRET_KEY='sk_test_flow_simulado',
                           FLOW_RECURRENTE_WEBHOOK_SECRET='whsec_' + base64.b64encode(WEBHOOK_KEY).decode(),
                           FLOW_STAGING='1', FLOW_SIGNUP_ENABLED='1', FLOW_SIGNUP_ALLOWED_EMAILS=','.join(emails),
                           ENABLE_REMINDER_SCHEDULER='0', ENABLE_WORKFLOW_QUEUE='0', OUTBOUND_EMAIL_ENABLED='0',
                           DISABLE_OUTBOUND_EMAIL='1', FLOW_MOBILE_ENABLED='1', FLOW_MOBILE_PUSH_ENABLED='0',
                           FLOW_TEAMS_ENABLED='1')
        with (data / 'gunicorn.log').open('w+') as log:
            server = subprocess.Popen([
                sys.executable, '-m', 'gunicorn', '--config', str(data / 'gunicorn_qa.py'),
                '--worker-class', 'gthread', '--workers', '1',
                '--threads', '8', '--timeout', '90', '--bind', f'127.0.0.1:{port}', 'flow_qa_server:app',
            ], cwd=ROOT, env=environment, stdout=log, stderr=log)
            try:
                for _ in range(50):
                    try:
                        Session(origin).send('/registro')
                        break
                    except URLError:
                        if server.poll() is not None:
                            break
                        time.sleep(0.1)
                check_burst(origin, data)
                if not args.load_only:
                    outsider = Session(origin)
                    query = urlencode({'code': 'outsider', 'state': outsider.start_signup()})
                    headers, _ = outsider.send('/auth/google/login/callback?' + query, status=302)
                    assert 'cuenta_no_autorizada' in headers['Location']
                    check_journey(origin, data)
            except Exception:
                log.seek(0)
                print(''.join(log.readlines()[-35:]), file=sys.stderr)
                raise
            finally:
                server.terminate()
                server.wait(timeout=10)


if __name__ == '__main__':
    main()
