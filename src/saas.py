"""Public signup, account trials, plans, and billing state for Flow."""
import contextlib
import os
import re
import sqlite3
import unicodedata
import uuid
from datetime import datetime, timedelta, timezone

from .storage import store

PLANS = {
    'starter': {'name': 'Flow', 'price_cents': 1500, 'annual_price_cents': 10000, 'active_job_limit': 20, 'teams': False},
    'studio': {'name': 'Flow Studio', 'price_cents': 2500, 'annual_price_cents': 20000, 'active_job_limit': None, 'teams': True},
}
BILLING_INTERVALS = ('month', 'year')
PREVIOUS_ANNUAL_PRICE_CENTS = {'starter': 15000, 'studio': 25000}
DEFAULTS_VERSION = 2


def plan_price_cents(plan, interval):
    if interval not in BILLING_INTERVALS:
        raise ValueError('Intervalo de suscripción inválido.')
    return PLANS[plan]['annual_price_cents' if interval == 'year' else 'price_cents']


def is_staging():
    return os.environ.get('FLOW_STAGING') == '1'


def signup_enabled():
    return os.environ.get('FLOW_SIGNUP_ENABLED') == '1'


def signup_allowed(email):
    if not is_staging():
        return True
    allowed = os.environ.get('FLOW_SIGNUP_ALLOWED_EMAILS', '').lower().split(',')
    return (email or '').strip().lower() in {item.strip() for item in allowed if item.strip()}


def _db_path():
    return os.path.join(store.data_dir, 'flow_accounts.sqlite3')


def _connect():
    connection = sqlite3.connect(_db_path(), timeout=30, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute('PRAGMA busy_timeout = 30000')
    connection.execute('''
        CREATE TABLE IF NOT EXISTS flow_accounts (
            email TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL UNIQUE,
            slug TEXT NOT NULL UNIQUE,
            plan TEXT NOT NULL,
            status TEXT NOT NULL,
            trial_ends_at TEXT NOT NULL,
            billing_interval TEXT NOT NULL DEFAULT 'month',
            pending_plan TEXT,
            pending_interval TEXT,
            checkout_attempt TEXT,
            pending_discount_code TEXT,
            pending_discount_cents INTEGER,
            billing_price_cents INTEGER,
            checkout_id TEXT,
            subscription_id TEXT UNIQUE,
            defaults_seeded INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    ''')
    billing_columns = {
        'billing_interval': "TEXT NOT NULL DEFAULT 'month'",
        'pending_interval': 'TEXT',
        'checkout_attempt': 'TEXT',
        'pending_discount_code': 'TEXT',
        'pending_discount_cents': 'INTEGER',
        'billing_price_cents': 'INTEGER',
    }
    columns = {row['name'] for row in connection.execute('PRAGMA table_info(flow_accounts)')}
    if billing_columns.keys() - columns:
        with connection:
            connection.execute('BEGIN IMMEDIATE')
            columns = {row['name'] for row in connection.execute('PRAGMA table_info(flow_accounts)')}
            for name, definition in billing_columns.items():
                if name not in columns:
                    connection.execute(f'ALTER TABLE flow_accounts ADD COLUMN {name} {definition}')
    connection.execute('''
        CREATE TABLE IF NOT EXISTS flow_webhook_events (
            event_id TEXT PRIMARY KEY,
            received_at TEXT NOT NULL
        )
    ''')
    connection.execute('''
        CREATE TABLE IF NOT EXISTS flow_billing_receipts (
            intent_id TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL,
            plan TEXT NOT NULL,
            billing_interval TEXT NOT NULL,
            amount_cents INTEGER NOT NULL,
            paid_at TEXT NOT NULL,
            receipt_number TEXT NOT NULL
        )
    ''')
    connection.execute('''
        CREATE INDEX IF NOT EXISTS flow_billing_receipts_tenant_date
        ON flow_billing_receipts (tenant_id, paid_at DESC, intent_id DESC)
    ''')
    return connection


def _now():
    return datetime.now(timezone.utc)


def _slug(value):
    value = unicodedata.normalize('NFKD', value).encode('ascii', 'ignore').decode()
    value = re.sub(r'[^a-zA-Z0-9]+', '-', value.lower()).strip('-')
    return value[:48] or 'mi-estudio'


def _account(row):
    if row is None:
        return None
    account = dict(row)
    if account['billing_price_cents'] is None and (account['pending_plan'] or account['subscription_id']):
        # Older reservations and subscriptions already agreed to the previous tariffs.
        plan = account['pending_plan'] or account['plan']
        interval = (account['pending_interval'] or 'month') if account['pending_plan'] else account['billing_interval']
        account['billing_price_cents'] = (PREVIOUS_ANNUAL_PRICE_CENTS[plan]
                                          if interval == 'year' else plan_price_cents(plan, 'month'))
    return account


def account_for_email(email):
    email = (email or '').strip().lower()
    if not email:
        return None
    with contextlib.closing(_connect()) as connection:
        return _account(connection.execute(
            'SELECT * FROM flow_accounts WHERE email = ?', (email,)
        ).fetchone())


def account_for_tenant(tenant_id):
    if not tenant_id:
        return None
    with contextlib.closing(_connect()) as connection:
        return _account(connection.execute(
            'SELECT * FROM flow_accounts WHERE tenant_id = ?', (tenant_id,)
        ).fetchone())


def teams_available(tenant, *, account=None):
    if not tenant or tenant.get('active') is False:
        return False
    if not tenant.get('saas_managed'):
        return True
    account = account or account_for_tenant(tenant['id'])
    return bool(account and PLANS.get(account['plan'], {}).get('teams')
                and account['status'] in ('trialing', 'active', 'past_due')
                and not trial_expired(account))


def account_for_checkout(checkout_id):
    if not isinstance(checkout_id, str) or not checkout_id:
        return None
    with contextlib.closing(_connect()) as connection:
        return _account(connection.execute('''
            SELECT * FROM flow_accounts WHERE checkout_id = ? AND pending_plan IS NOT NULL
        ''', (checkout_id,)).fetchone())


def register_trial(email, company_name, plan='starter'):
    email = (email or '').strip().lower()
    company_name = (company_name or '').strip()[:80] or 'Mi estudio'
    if plan not in PLANS:
        plan = 'starter'
    if not email or len(email) > 254 or '@' not in email:
        raise ValueError('Google no devolvió un correo válido.')

    now = _now()
    tenant_id = 'flow-' + uuid.uuid4().hex
    base_slug = _slug(company_name)
    with contextlib.closing(_connect()) as connection:
        connection.execute('BEGIN IMMEDIATE')
        try:
            existing = connection.execute(
                'SELECT * FROM flow_accounts WHERE email = ?', (email,)
            ).fetchone()
            if existing:
                connection.commit()
                return _account(existing), False

            slug = base_slug
            taken_slugs = {item.get('slug') for item in store.list('tenants')}
            while slug in taken_slugs or connection.execute(
                'SELECT 1 FROM flow_accounts WHERE slug = ?', (slug,)
            ).fetchone():
                slug = f'{base_slug}-{uuid.uuid4().hex[:5]}'

            trial_ends_at = (now + timedelta(days=30)).isoformat()
            connection.execute('''
                INSERT INTO flow_accounts
                    (email, tenant_id, slug, plan, status, trial_ends_at, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'trialing', ?, ?, ?)
            ''', (email, tenant_id, slug, plan, trial_ends_at, now.isoformat(), now.isoformat()))

            store.upsert('tenants', {
                'id': tenant_id,
                'slug': slug,
                'name': company_name,
                'logo_letter': company_name[0].upper(),
                'color': '#2F7D73',
                'active': True,
                'currency': 'GTQ',
                'language': 'es',
                'login_email': email,
                'saas_managed': True,
                'owner_user_email': email,
            })
            connection.commit()
        except Exception:
            connection.rollback()
            raise
    return account_for_email(email), True


def ensure_account_defaults(tenant_id, company_name, email, *, new_account=True):
    from json import load

    if new_account:
        settings = store.get_tenant_dict('settings', tenant_id=tenant_id)
        company = settings.setdefault('company', {})
        company.setdefault('name', company_name or 'Mi negocio')
        company.setdefault('email', email)
        company.setdefault('currency', 'GTQ')
        store.save_tenant_dict('settings', settings, tenant_id=tenant_id)

    seed_path = os.path.join(os.path.dirname(os.path.dirname(__file__)),
                             'data', 'seeds', 'email_templates.customer.json')
    with open(seed_path, 'r', encoding='utf-8') as seed_file:
        templates = load(seed_file)
    for template in templates:
        template['id'] = f'{tenant_id}-{template["id"]}'
        template['tenant_id'] = tenant_id
    with store.locked_tables('email_templates'):
        existing = {item['id'] for item in store.list('email_templates', include_archived=True)}
        store.upsert_many('email_templates', [template for template in templates if template['id'] not in existing])


def reserve_checkout_plan(tenant_id, plan, interval, discount_code=None):
    with contextlib.closing(_connect()) as connection:
        return _account(connection.execute('''
            UPDATE flow_accounts
            SET checkout_attempt = CASE WHEN pending_plan IS NULL THEN ? ELSE checkout_attempt END,
                billing_price_cents = CASE WHEN pending_plan IS NULL THEN ? ELSE billing_price_cents END,
                pending_plan = ?, pending_interval = ?, pending_discount_code = ?, updated_at = ?
            WHERE tenant_id = ? AND status = 'trialing' AND plan = ?
                AND subscription_id IS NULL
                AND (pending_plan IS NULL OR (pending_plan = ? AND COALESCE(pending_interval, 'month') = ?
                    AND pending_discount_code IS ?))
            RETURNING *
        ''', (uuid.uuid4().hex, plan_price_cents(plan, interval), plan, interval, discount_code, _now().isoformat(),
              tenant_id, plan, plan, interval, discount_code)).fetchone())


def set_pending_checkout(tenant_id, attempt, checkout_id, discount_cents=None):
    with contextlib.closing(_connect()) as connection:
        result = connection.execute('''
            UPDATE flow_accounts
            SET checkout_id = ?, pending_discount_cents = ?, updated_at = ?
            WHERE tenant_id = ? AND status = 'trialing' AND pending_plan IS NOT NULL
                AND checkout_attempt IS ?
                AND (checkout_id IS NULL OR checkout_id = ?)
        ''', (checkout_id, discount_cents, _now().isoformat(), tenant_id, attempt, checkout_id))
        return result.rowcount == 1


def release_checkout(tenant_id, attempt, checkout_id):
    with contextlib.closing(_connect()) as connection:
        result = connection.execute('''
            UPDATE flow_accounts
            SET pending_plan = NULL, pending_interval = NULL, pending_discount_code = NULL,
                pending_discount_cents = NULL, billing_price_cents = NULL, checkout_attempt = NULL, checkout_id = NULL, updated_at = ?
            WHERE tenant_id = ? AND status = 'trialing' AND pending_plan IS NOT NULL
                AND checkout_attempt IS ? AND checkout_id IS ? AND subscription_id IS NULL
        ''', (_now().isoformat(), tenant_id, attempt, checkout_id))
        return result.rowcount == 1


def select_trial_plan(tenant_id, plan):
    if plan not in PLANS:
        return None
    with contextlib.closing(_connect()) as connection:
        connection.execute('''
            UPDATE flow_accounts SET plan = ?, updated_at = ?
            WHERE tenant_id = ? AND status IN ('trialing', 'expired')
                AND subscription_id IS NULL AND pending_plan IS NULL
        ''', (plan, _now().isoformat(), tenant_id))
        return _account(connection.execute(
            'SELECT * FROM flow_accounts WHERE tenant_id = ?', (tenant_id,)
        ).fetchone())


def mark_defaults_seeded(tenant_id):
    with contextlib.closing(_connect()) as connection:
        connection.execute(
            'UPDATE flow_accounts SET defaults_seeded = ? WHERE tenant_id = ?',
            (DEFAULTS_VERSION, tenant_id),
        )


def billing_receipt(tenant_id, intent_id=None):
    with contextlib.closing(_connect()) as connection:
        if intent_id is None:
            row = connection.execute('''
                SELECT * FROM flow_billing_receipts WHERE tenant_id = ?
                ORDER BY paid_at DESC, intent_id DESC LIMIT 1
            ''', (tenant_id,)).fetchone()
        else:
            row = connection.execute('''
                SELECT * FROM flow_billing_receipts WHERE tenant_id = ? AND intent_id = ?
            ''', (tenant_id, intent_id)).fetchone()
    return dict(row) if row else None


def demo_billing_receipt(account):
    if not account or account['status'] != 'trialing' or account['subscription_id']:
        return None
    # Provisioned separately from receipts for actual payments.
    return store.get_tenant_dict('flow_billing_demo', tenant_id=account['tenant_id']) or None


def apply_webhook(event_id, event_type, subscription_id, *, checkout_id=None, receipt=None):
    now = _now().isoformat()

    with contextlib.closing(_connect()) as connection:
        connection.execute('BEGIN IMMEDIATE')
        if connection.execute(
            'SELECT 1 FROM flow_webhook_events WHERE event_id = ?', (event_id,)
        ).fetchone():
            connection.commit()
            return False
        connection.execute(
            'INSERT INTO flow_webhook_events (event_id, received_at) VALUES (?, ?)',
            (event_id, now),
        )

        if event_type == 'intent.succeeded' and checkout_id:
            connection.execute('''
                UPDATE flow_accounts
                SET plan = pending_plan, billing_interval = COALESCE(pending_interval, 'month'),
                    status = 'active', subscription_id = ?, pending_plan = NULL, pending_interval = NULL,
                    pending_discount_code = NULL, pending_discount_cents = NULL,
                    checkout_attempt = NULL, checkout_id = NULL, updated_at = ?
                WHERE checkout_id = ? AND pending_plan IS NOT NULL AND status = 'trialing'
            ''', (subscription_id, now, checkout_id))
        elif event_type in ('subscription.past_due', 'subscription.pause',
                             'subscription.cancel') and subscription_id:
            status = {
                'subscription.past_due': 'past_due',
                'subscription.pause': 'paused',
                'subscription.cancel': 'cancelled',
            }[event_type]
            connection.execute('''
                UPDATE flow_accounts SET status = ?, updated_at = ?
                WHERE subscription_id = ?
            ''', (status, now, subscription_id))
        elif event_type in ('subscription.unpause', 'subscription.reactivate') and subscription_id:
            connection.execute('''
                UPDATE flow_accounts SET status = 'active', updated_at = ?
                WHERE subscription_id = ?
            ''', (now, subscription_id))
        if event_type == 'intent.succeeded' and receipt:
            saved = connection.execute('''
                INSERT INTO flow_billing_receipts (
                    intent_id, tenant_id, plan, billing_interval, amount_cents, paid_at, receipt_number
                )
                SELECT :intent_id, tenant_id, plan, billing_interval, :amount_cents, :paid_at, :receipt_number
                FROM flow_accounts WHERE subscription_id = :subscription_id
                ON CONFLICT (intent_id) DO NOTHING
            ''', {**receipt, 'subscription_id': subscription_id})
            if not saved.rowcount and not checkout_id:
                # Leave unrelated payments unstamped so a delayed activation can still be replayed.
                connection.rollback()
                return False
        connection.commit()
    return True


def trial_expired(account):
    if not account or account.get('status') != 'trialing':
        return False
    try:
        end = datetime.fromisoformat(account['trial_ends_at'])
    except (KeyError, TypeError, ValueError):
        return True
    return _now() >= end
