"""
conftest.py - Fixtures compartidos para todo el test suite.

Reglas de seguridad de estos tests (no negociables):
  1. NUNCA tocan data/*.json real -- usan semillas versionadas y datos sintéticos en un directorio temporal;
     CRM_DATA_DIR se apunta ahi antes de que CUALQUIER modulo de la app se
     importe. Esto pasa en pytest_configure(), que corre antes de la
     coleccion de tests -- si se hiciera en un fixture normal, un archivo
     como test_full_route_sweep.py (que necesita "import app" para poder
     generar sus parametrize() a partir del url_map) lo importaria durante
     la coleccion, ANTES de que el fixture alcance a correr, y quedaria
     apuntando a los datos reales para el resto de la sesion (el store es
     un singleton de proceso).
  2. NUNCA mandan un correo real -- src.mail_tracker.send_email se
     reemplaza por un fake en cada test.
  3. NUNCA llaman a la API real de Recurrente -- las credenciales se vacian
     en el proceso de tests.
"""
import os
import shutil
import sys
import tempfile
import json
from copy import deepcopy
from pathlib import Path

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

_TMP_DATA_DIR = None


@pytest.fixture
def teams_clock(monkeypatch):
    """Use the same instant for the fixed November weddings and their invitations."""
    from datetime import datetime, timezone
    from src import teams, teams_calendar, teams_calendar_routes, teams_features, teams_mail, teams_portal

    class Clock(datetime):
        instant = datetime(2026, 10, 13, 16, tzinfo=timezone.utc)

        @classmethod
        def now(cls, tz=None):
            local = cls.instant.astimezone(tz)
            return local if tz is not None else local.replace(tzinfo=None)

    for module in (teams, teams_calendar, teams_calendar_routes, teams_features, teams_mail, teams_portal):
        monkeypatch.setattr(module, 'datetime', Clock)
    return Clock


def pytest_configure(config):
    """Corre antes de que pytest coleccione (importe) ningun archivo de
    test, garantizando que CRM_DATA_DIR ya apunta al directorio aislado sin
    importar el orden de coleccion ni lo que cada archivo haga a nivel de
    modulo (parametrize, etc)."""
    global _TMP_DATA_DIR
    tmp_dir = tempfile.mkdtemp(prefix='crm_test_data_')
    # Sólo configuración versionada: nunca depender de clientes locales.
    for table in ('packages', 'email_templates'):
        seed = Path(REPO_ROOT) / 'data' / 'seeds' / f'{table}.default.json'
        records = json.loads(seed.read_text())
        for record in records:
            record.setdefault('tenant_id', 'tenant-norkevin')
        (Path(tmp_dir) / f'{table}.json').write_text(json.dumps(records))

    os.environ['ENABLE_WORKFLOW_QUEUE'] = '0'
    # Legacy approval tests remain explicit; automatic delivery tests enable their brands.
    os.environ['WORKFLOW_AUTO_SEND_BRANDS'] = ''
    os.environ['CRM_DATA_DIR'] = tmp_dir
    os.environ['RECURRENTE_SECRET_KEY'] = ''
    os.environ['RECURRENTE_SECRET_KEY_TEST'] = ''
    os.environ.pop('RECURRENTE_MODE', None)
    os.environ.setdefault('FLASK_SECRET', 'test-secret-not-for-production')
    # Fail-closed real en produccion (ver app.py::_ADMIN_ONE_TIME_TOKEN):
    # sin esto, los tests de tests/test_admin_capabilities.py y afines que
    # pasan app_module._ADMIN_ONE_TIME_TOKEN de vuelta en la URL fallarian
    # con 404 (string vacio nunca matchea a proposito).
    os.environ.setdefault('ADMIN_ONE_TIME_TOKEN', 'test-admin-token-not-for-production')
    os.environ.setdefault('ALLOWED_LOGIN_EMAILS', 'norkevinfoto@gmail.com,astralweddingsgt@gmail.com')

    _TMP_DATA_DIR = tmp_dir


def pytest_unconfigure(config):
    if _TMP_DATA_DIR:
        shutil.rmtree(_TMP_DATA_DIR, ignore_errors=True)


@pytest.fixture(scope='session', autouse=True)
def _isolated_environment():
    """El aislamiento real ya se hizo en pytest_configure(); este fixture
    solo expone el directorio temporal a quien lo necesite (flask_app) y
    documenta la dependencia para autouse."""
    assert _TMP_DATA_DIR, 'pytest_configure() deberia haber corrido antes que cualquier test'
    assert os.environ.get('CRM_DATA_DIR') == _TMP_DATA_DIR, \
        'CRM_DATA_DIR no apunta al directorio aislado -- no continuar, podria tocar datos reales'
    yield _TMP_DATA_DIR


@pytest.fixture(scope='session')
def flask_app(_isolated_environment):
    import app as app_module
    assert app_module.store.data_dir == _isolated_environment, (
        f'store.data_dir ({app_module.store.data_dir}) no es el directorio aislado '
        f'({_isolated_environment}) -- algun modulo importo app.py antes de tiempo'
    )
    app_module.app.config.update(TESTING=True)
    return app_module.app


@pytest.fixture(autouse=True)
def _restore_tenants_table(_isolated_environment):
    """Restaura todos los datos temporales y el motor, no sólo las cuentas.

    Una prueba de colores, pagos o workflow no puede cambiar la siguiente.
    El nombre se conserva porque otros fixtures declaran esta dependencia.
    """
    import app as app_module
    directory = Path(_isolated_environment)
    snapshot = {p.name: p.read_bytes() for p in directory.glob('*.json')}
    engine = app_module.workflow_engine
    state = deepcopy((engine.instances, engine.history, engine.templates))
    workflow_tenant_token = app_module._workflow_tenant.set(None)
    for tenant in app_module._MULTI_TENANT_REAL_TENANTS:
        if app_module.store.get('tenants', tenant['id']) is None:
            app_module.store.upsert('tenants', dict(tenant))
    yield
    for path in directory.glob('*.json'):
        if path.name not in snapshot:
            path.unlink()
    for name, content in snapshot.items():
        (directory / name).write_bytes(content)
    app_module.store._cache.clear()
    engine.instances, engine.history, engine.templates = state
    app_module._workflow_tenant.reset(workflow_tenant_token)


class RealProviderCallBlocked(AssertionError):
    """Un test intento llegar a un proveedor de correo real (SMTP/Resend/
    Gmail). Esto NUNCA debe pasar en la suite de pytest, sin importar el
    kill switch (OUTBOUND_EMAIL_ENABLED/DISABLE_OUTBOUND_EMAIL) -- ese
    kill switch es la primera linea de defensa (src/email_delivery.py:
    send_email() lo revisa ANTES de mirar el proveedor), pero este guardia
    es la segunda: si un refactor futuro llegara a mover, saltarse o romper
    ese chequeo, este guardia sigue frenando la llamada real en vez de
    dejarla pasar en silencio."""


@pytest.fixture(scope='session', autouse=True)
def _block_real_email_providers():
    """Guardia de infraestructura (prioridad 6, cierre de brechas -- 'quiero
    una proteccion adicional en el runner/test environment... ninguna
    prueba debe depender de conexion externa'). Reemplaza las funciones de
    BAJO NIVEL que de verdad tocan red (smtplib, urlopen a Resend, la API
    de Gmail) por una que siempre explota -- para toda la sesion de
    pytest, sin importar que fixture use cada test. Los tests que SI
    quieren simular un envio exitoso siguen pudiendo parchar
    `src.mail_tracker.send_email` (una capa mas arriba, ver fixture
    `client`) con su propio fake; ese parche gana porque queda mas cerca
    de la llamada. Esto es ademas del kill switch de variables de entorno
    (OUTBOUND_EMAIL_ENABLED=0 / DISABLE_OUTBOUND_EMAIL=1, forzadas por
    pytest_configure arriba) -- doble candado, no un sustituto."""
    import src.email_delivery as email_delivery
    import src.gmail_delivery as gmail_delivery

    def _blocked(*args, **kwargs):
        raise RealProviderCallBlocked(
            'Un test intento invocar una funcion de entrega de correo REAL '
            '(SMTP/Resend/Gmail) durante la suite de pytest. Esto esta '
            'bloqueado a proposito -- ningun test debe depender de, ni '
            'poder alcanzar, un proveedor de correo real.'
        )

    # OJO: is_connected() NO se toca aca -- test_credential_isolation.py
    # verifica legitimamente su comportamiento real (guardar/borrar token,
    # aislamiento por tenant) sin que eso implique una llamada de red; solo
    # send_gmail() (la funcion que de verdad habla con la API de Gmail) se
    # bloquea. Si send_email() llegara a llamar a _send_gmail real porque
    # is_connected() dio True en algun test, este guardia la frena igual.
    for attr in ('_send_smtp', '_send_resend', '_send_gmail'):
        pytest.MonkeyPatch().setattr(email_delivery, attr, _blocked, raising=True)
    pytest.MonkeyPatch().setattr(gmail_delivery, 'send_gmail', _blocked, raising=True)
    yield


@pytest.fixture()
def client(flask_app, monkeypatch):
    """Cliente HTTP de pruebas. El envio de correo esta parchado a un fake
    que NUNCA toca Gmail/SMTP real, sin importar que ruta se ejercite."""
    from src.email_delivery import DeliveryResult

    def _fake_send_email(to_email, subject, body='', **kwargs):
        return DeliveryResult(ok=True, provider='test', message_id='test-msg', mode='test')

    monkeypatch.setattr('src.mail_tracker.send_email', _fake_send_email)

    with flask_app.test_client() as c:
        yield c


@pytest.fixture()
def auth_client(client):
    """Cliente HTTP ya autenticado (simula haber pasado el login de Google)
    para la cuenta Astral Weddings/tenant-norkevin -- el tenant_id que ya
    usan practicamente todos los fixtures de datos de este repo. Para un
    segundo tenant sintetico en un test de aislamiento, usar
    login_as_tenant() en vez de este fixture."""
    with client.session_transaction() as sess:
        sess['logged_in'] = True
        sess['user_email'] = 'astralweddingsgt@gmail.com'
        sess['user_name'] = 'Test User'
        sess['tenant_id'] = 'tenant-norkevin'
    return client


@pytest.fixture()
def sample_business(client):
    """Registros sintéticos para pruebas que necesitan una boda existente."""
    import app as crm
    owner = {'tenant_id': 'tenant-norkevin'}
    customer = dict(owner, id='client-fixture', first_name='Cliente', last_name='Prueba', email='fixture@example.invalid')
    lead = dict(owner, id='lead-fixture', nombre='Boda de prueba', client_id=customer['id'], email=customer['email'], status='Nuevo')
    job = dict(owner, id='job-fixture', nombre='Boda de prueba', client_id=customer['id'], status='Confirmado', boda_date='2033-01-01')
    payment = dict(owner, id='payment-fixture', job_id=job['id'], client_id=customer['id'],
                   invoice_id='INV-FIXTURE', amount=100, original_amount=100, status='Pendiente', due_date='2033-01-01')
    for table, record in [('clients', customer), ('leads', lead), ('jobs', job), ('payments', payment)]:
        crm.store.upsert(table, record)
    return {'client': customer, 'lead': lead, 'job': job, 'payment': payment}


def login_as_tenant(client, tenant_id, email='test@example.com', name='Test User'):
    """Loguea el mismo test client como una cuenta/tenant distinta -- para
    tests de aislamiento que necesitan probar 2+ cuentas en el mismo test
    sin el overhead de pasar por el flujo real de Google OAuth.

    _require_login (app.py) valida que exista un registro en `tenants` cuyo
    login_email coincida con la sesion -- se hace upsert de uno sintetico
    aca para que los tenants de prueba (que no existen en tenants.json)
    sigan pasando esa guarda."""
    import app as app_module
    # Cerrar la petición anterior antes de cambiar de cuenta. La sesión
    # conservada por Flask no se actualiza con session_transaction().
    client._context_stack.close()
    app_module.store.upsert('tenants', {
        'id': tenant_id, 'name': tenant_id, 'login_email': email, 'active': True,
    })
    with client.session_transaction() as sess:
        sess['logged_in'] = True
        sess['user_email'] = email
        sess['user_name'] = name
        sess['tenant_id'] = tenant_id
    return client
