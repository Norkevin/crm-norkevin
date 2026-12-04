"""Private collaborator portal with independent, scoped member authentication."""
import base64
import calendar
from contextlib import contextmanager
import hashlib
import json
import os
import re
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
import secrets

from itsdangerous import URLSafeSerializer, BadData

from flask import Blueprint, abort, g, jsonify, redirect, render_template, request, send_file, session, url_for

from src.teams import LOCAL_ZONE, MONTHS_ES, TeamsError, now, text, teams_zone, payment_deadline, assignment_trip, teams_date
from src.teams_features import VISIBLE_ASSIGNMENTS, advance_balance, cost_amount, document_visible, file_fields, MAX_FILE_BYTES
from src.teams_shared import peers, shared_brands


def wedding_name(name):
    """Remove intake-source labels only in the portal's presentation."""
    return re.sub(r'\s*\(FORMULARIO DE CONTACTO[^)]*\)', '', name or '', flags=re.IGNORECASE).strip() or 'Boda sin nombre'


def wedding_agenda(weddings, today, args):
    view = args.get('view', 'list')
    period = args.get('period', 'all')
    query = args.get('q', '').strip()[:200]
    if view not in ('list', 'calendar') or period not in ('all', 'upcoming', 'past'):
        abort(400)
    month = args.get('month') or today[:7]
    try:
        first = date.fromisoformat(month + '-01')
        if not re.fullmatch(r'\d{4}-\d{2}', month) or not 1901 <= first.year <= 9998:
            raise ValueError
        selected = date.fromisoformat(args['day']) if args.get('day') else None
        if selected and selected.isoformat()[:7] != month:
            raise ValueError
    except (ValueError, TypeError):
        abort(400)
    upcoming = [j for j in weddings if j['reserved'] and j['last_day'] >= today]
    past = [j for j in weddings if j['day'] and j['last_day'] < today]
    filtered = upcoming if period == 'upcoming' else past if period == 'past' else weddings
    filtered = [j for j in filtered if query.casefold() in ' '.join([j['display_name'], j['location'], *j['roles']]).casefold()]
    # Calendar dates include the member's required travel, separately labeled below.
    weeks = []
    month_weeks = calendar.Calendar(firstweekday=0).monthdatescalendar(first.year, first.month)
    while len(month_weeks) < 6:
        month_weeks.append([month_weeks[-1][-1] + timedelta(days=i) for i in range(1, 8)])
    for week in month_weeks:
        cells = []
        for day in week:
            iso = day.isoformat()
            events = [dict(j, travel=not (j['day'] <= iso <= j['event_end'])) for j in filtered
                      if j['reserved'] and any(start <= iso <= end for start, end in j['reserved_ranges'])]
            cells.append(dict(day=iso, number=day.day, in_month=day.month == first.month, events=events))
        weeks.append(cells)
    month_events = [cell for week in weeks for cell in week if cell['in_month'] and cell['events']]
    if selected is None:
        selected_day = next((cell['day'] for cell in month_events if cell['day'] >= today),
                            month_events[0]['day'] if month_events else first.isoformat())
    else:
        selected_day = selected.isoformat()
    selected_events = next(cell['events'] for week in weeks for cell in week if cell['day'] == selected_day)
    return dict(view=view, period=period, query=query, weddings=filtered, upcoming_count=len(upcoming),
                month=month, month_label=f'{MONTHS_ES[first.month - 1].capitalize()} {first.year}',
                previous_month=(first - timedelta(days=1)).isoformat()[:7],
                next_month=(first + timedelta(days=32)).replace(day=1).isoformat()[:7],
                today=today, today_month=today[:7], weeks=weeks, selected_day=selected_day,
                selected_events=selected_events, month_count=len({(j.get('brand'), j['id']) for cell in month_events for j in cell['events']}),
                next_wedding=upcoming[0] if upcoming else None)


def calendar_text(assignments, jobs):
    def escape(value):
        return str(value).replace('\\', '\\\\').replace('\n', '\\n').replace(';', '\\;').replace(',', '\\,').replace('\r', '')
    lines = ['BEGIN:VCALENDAR', 'VERSION:2.0', 'PRODID:-//Flow CRM//Teams Local//ES', 'CALSCALE:GREGORIAN']
    for a in assignments:
        job = jobs[a['job_id']]
        trip = a.get('trip')
        start_line = 'DTSTART:' + datetime.fromisoformat(a['start']).astimezone(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        end_line = 'DTEND:' + datetime.fromisoformat(a['end']).astimezone(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        description = 'Consulta las condiciones vigentes en tu portal privado de Flow Teams.'
        coverage = f"Cobertura: {teams_date(a['start'])} a {teams_date(a['end'])}."
        if a.get('schedule_pending'):
            coverage = 'Horario pendiente. La hora de llegada y salida se confirmará más adelante.'
            if not trip:
                description += ' ' + coverage
            start_line = 'DTSTART;VALUE=DATE:' + a['start'][:10].replace('-', '')
            end_line = 'DTEND;VALUE=DATE:' + (datetime.fromisoformat(a['end']) + timedelta(days=1)).strftime('%Y%m%d')
        if trip:
            description += f" Viaje: {teams_date(trip['departure'])} a {teams_date(trip['return_date'])}. {coverage}"
            if trip['response'] != 'wedding_only':
                start_line = 'DTSTART;VALUE=DATE:' + trip['departure'].replace('-', '')
                end_line = 'DTEND;VALUE=DATE:' + (datetime.fromisoformat(trip['return_date']) + timedelta(days=1)).strftime('%Y%m%d')
        lines.extend(['BEGIN:VEVENT', f"UID:{a['id']}@flow-teams.local", f"SEQUENCE:{a.get('version', a['terms_version'])}",
                      'DTSTAMP:' + datetime.now(LOCAL_ZONE).astimezone(timezone.utc).strftime('%Y%m%dT%H%M%SZ'),
                      start_line, end_line,
                      'SUMMARY:' + escape(f"{job['nombre']} · {a['role']}" + (' · Horario pendiente' if a.get('schedule_pending') else '')), 'LOCATION:' + escape(job.get('location', '')),
                      'DESCRIPTION:' + escape(description),
                      'CLASS:PRIVATE', 'STATUS:' + ('CONFIRMED' if a['status'] in ('aceptada','realizada') else 'TENTATIVE'), 'END:VEVENT'])
    lines.append('END:VCALENDAR')
    # RFC 5545 lines fold at 75 octets without splitting a UTF-8 character.
    folded = []
    for line in lines:
        part, size = '', 0
        for character in line:
            length = len(character.encode())
            if size + length > 75:
                folded.append(part)
                part, size = ' ', 1
            part += character
            size += length
        folded.append(part)
    return '\r\n'.join(folded) + '\r\n'


def register_portal(app, owner_blueprint, store, crm_store, owner_job_reader):
    from src.saas import teams_available
    app.jinja_env.filters['teams_wedding_name'] = wedding_name
    portal = Blueprint('teams_portal', __name__, url_prefix='/teams-portal')
    entry = Blueprint('teams_entry', __name__)
    original_resolver = crm_store.tenant_resolver
    crm_store.tenant_resolver = lambda: getattr(g, 'teams_portal_tenant', None) or original_resolver()

    # Only the enabled member portal bypasses CRM-owner login; it authenticates independently below.
    hooks = app.before_request_funcs.get(None, [])
    for index, hook in enumerate(hooks):
        if hook.__name__ == '_require_login':
            def local_portal_login_gate(original=hook):
                if (app.config.get('FLOW_TEAMS_LOCAL') or app.config.get('FLOW_TEAMS_ENABLED')) and (request.path == '/teams-portal' or request.path.startswith('/teams-portal/') or request.endpoint == 'teams_entry.enter'):
                    return None
                return original()
            hooks[index] = local_portal_login_gate

    @entry.before_request
    def check_enabled():
        local = app.config.get('FLOW_TEAMS_LOCAL')
        if not (local or app.config.get('FLOW_TEAMS_ENABLED')) or (local and request.remote_addr not in ('127.0.0.1', '::1')):
            abort(404)
        limit = MAX_FILE_BYTES + 1024*1024 if request.endpoint == 'teams_portal.expense_upload' else 65536
        if request.content_length and request.content_length > limit:
            abort(413)

    @portal.before_request
    def member_only():
        check_enabled()
        if request.endpoint in ('teams_portal.login','teams_portal.calendar_document'):
            return
        tenant, member_id = session.get('teams_member_tenant'), session.get('teams_member_id')
        if not tenant or not member_id:
            if request.method == 'POST' or request.path.endswith('/summary'):
                return jsonify(ok=False, error='Inicia sesión en el portal del equipo.'), 401
            return redirect(url_for('teams_portal.login'))
        if not teams_available(crm_store.get('tenants', tenant)):
            abort(403)
        with store.transaction() as db:
            member = store.get(db, tenant, 'member', member_id)
        if not member['active'] or member.get('access_version', 1) != session.get('teams_member_access_version'):
            abort(403)
        if session.get('teams_member_preview'):
            owner = crm_store.get('tenants', tenant)
            if (not session.get('logged_in') or session.get('tenant_id') != tenant or not owner
                    or session.get('user_email') != owner.get('login_email')):
                abort(403)
        brands = shared_brands(crm_store)
        choices = [(tenant, brands.get(tenant), member)]
        grants = dict(session.get('teams_member_brands', {}))
        with store.transaction() as db:
            for other, brand, person in peers(store, db, tenant, member, portal=True):
                grant = dict(id=person['id'], access=person.get('access_version', 1))
                if other not in grants:
                    grants[other] = grant
                if grants[other] == grant:
                    choices.append((other, brand, person))
        session['teams_member_brands'] = grants
        g.teams_portal_brands = [dict(key=b.brand_key if b else 'current',
            name='Norkevin Foto' if b and b.brand_key == 'norkevin' else 'Astral Films' if b else 'Mi equipo',
            tenant=t, member_id=p['id']) for t, b, p in choices]
        selected = request.args.get('brand')
        overview = (request.endpoint in ('teams_portal.page', 'teams_portal.summary', 'teams_portal.member_calendar')
                    and not request.args.get('job_id'))
        if selected == 'all' and not overview:
            abort(400)
        g.portal_combined = overview and len(choices) > 1 and selected in (None, '', 'all')
        g.portal_members = {t: person for t, _, person in choices}
        if selected and selected != 'all':
            target = next((c for c in g.teams_portal_brands if c['key'] == selected), None)
            if not target:
                abort(403)
            tenant, _, member = next(c for c in choices if c[0] == target['tenant'])
        g.teams_portal_brand = next(c['key'] for c in g.teams_portal_brands if c['tenant'] == tenant)
        g.teams_portal_tenant, g.teams_member = tenant, member
        if request.method == 'POST':
            if session.get('teams_member_preview') and request.endpoint != 'teams_portal.logout':
                raise TeamsError('La vista previa es de consulta. El miembro responde desde su acceso individual.', 403)
            token = session.get('teams_portal_csrf')
            if not token or not secrets.compare_digest(request.headers.get('X-Teams-CSRF', ''), token):
                abort(403)

    @app.url_defaults
    def portal_brand_urls(endpoint, values):
        if (endpoint.startswith('teams_portal.') and endpoint not in ('teams_portal.login', 'teams_portal.calendar_document')
                and getattr(g, 'teams_portal_brand', 'current') != 'current'):
            default = 'all' if (getattr(g, 'portal_combined', False) and
                                endpoint in ('teams_portal.page', 'teams_portal.summary', 'teams_portal.member_calendar')) else g.teams_portal_brand
            values.setdefault('brand', default)

    @entry.after_request
    @portal.after_request
    def private(response):
        response.headers.update({'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff',
                                 'Referrer-Policy': 'no-referrer', 'X-Frame-Options': 'DENY'})
        return response

    @entry.errorhandler(TeamsError)
    @portal.errorhandler(TeamsError)
    def invalid(error):
        return jsonify(ok=False, error=error.message), error.status

    def bind_member(tenant, member, preview=False, db=None):
        grants = {}
        if not preview:
            if db is None:
                raise RuntimeError('Member authentication requires its existing transaction')
            # Only a fresh, validated link for this brand restores its shared portal access.
            if member.get('shared_portal_blocked'):
                member['shared_portal_blocked'] = False
                store.save(db, tenant, 'member', member)
            grants = {t: dict(id=p['id'], access=p.get('access_version', 1))
                      for t, _, p in peers(store, db, tenant, member, portal=True)}
        session.update(teams_member_tenant=tenant, teams_member_id=member['id'],
                       teams_member_access_version=member.get('access_version', 1), teams_member_preview=preview,
                       teams_member_brands=grants,
                       teams_portal_csrf=secrets.token_urlsafe(32))

    @owner_blueprint.route('/teams/preview/<member_id>')
    def preview(member_id):
        with store.transaction() as db:
            member = store.get(db, session['tenant_id'], 'member', member_id)
            if not member['active']:
                abort(403)
            store.create(db, session['tenant_id'], 'audit', action='portal_preview', actor=session['user_email'],
                         created_at=now(), before=None, after=dict(id=member_id))
        bind_member(session['tenant_id'], member, True)
        return redirect(url_for('teams_portal.page'))

    @owner_blueprint.route('/api/teams/access', methods=['POST'])
    def issue_access():
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise TeamsError('Selecciona un miembro.')
        from src.teams_mail import issue_code
        with store.transaction() as db:
            member = store.get(db, session['tenant_id'], 'member', text(data, 'member_id'))
        token = issue_code(store, session['tenant_id'], member, session['user_email'])
        # The raw code is returned once; owner copies and persisted access records omit it.
        return jsonify(ok=True, code=token, login_url=url_for('teams_entry.enter', token=token, _external=True),
                       message='Enlace personal listo para compartir. Se puede volver a abrir desde cualquier dispositivo.')

    @owner_blueprint.route('/api/teams/access/email', methods=['POST'])
    def email_access():
        from src.teams_mail import send_portal_email
        if app.config.get('FLOW_TEAMS_LOCAL'):
            raise TeamsError('El entorno de pruebas no envía correos.')
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise TeamsError('Selecciona un trabajador.')
        tenant = session['tenant_id']
        job_id = text(data, 'job_id', required=False, maximum=200) or None
        key = text(data, 'key', maximum=100)
        identifier = hashlib.sha256((tenant + ':' + key).encode()).hexdigest()
        with store.transaction() as db:
            member = store.get(db, tenant, 'member', text(data, 'member_id'))
            if job_id:
                owner_job_reader(job_id)
                if not any(a['job_id']==job_id and a['member_id']==member['id'] for a in store.records(db,tenant,'assignment')):
                    abort(404)
            previous = next((r for r in store.records(db, tenant, 'portal_delivery') if r['id'] == identifier), None)
            if previous:
                if previous['member_id'] != member['id'] or previous.get('job_id') != job_id:
                    raise TeamsError('La solicitud pertenece a otro trabajador.', 409)
                if previous['status'] == 'sent':
                    return jsonify(ok=True, warnings=['El acceso ya se envió por correo.'])
                raise TeamsError('Este envío no está confirmado. Revisa el correo y recarga antes de generar uno nuevo.', 409)
            delivery = store.save(db, tenant, 'portal_delivery', dict(id=identifier, member_id=member['id'], job_id=job_id, status='sending', created_at=now()))
        try:
            message_id = send_portal_email(store, tenant, member,
                os.environ.get('APP_BASE_URL', 'https://flowingcrm.com'), session['user_email'], job_id=job_id)
        except TeamsError as error:
            with store.transaction() as db:
                delivery.update(status='failed', error=error.message)
                store.save(db, tenant, 'portal_delivery', delivery)
            raise
        with store.transaction() as db:
            delivery.update(status='sent', message_id=message_id, sent_at=now())
            store.save(db, tenant, 'portal_delivery', delivery)
        return jsonify(ok=True, warnings=['Acceso personal enviado a ' + member['email'] + '.'])

    def calendar_identity(db, invitation):
        tenant = invitation['tenant']
        if not teams_available(crm_store.get('tenants', tenant)):
            return None
        person = store.get(db, tenant, 'member', invitation['member'])
        coverage = store.get(db, tenant, 'assignment', invitation['assignment'])
        g.teams_portal_tenant = tenant
        try:
            from src.linked_coverages import resolve_job
            job = resolve_job(crm_store, coverage['job_id'])
        finally:
            g.pop('teams_portal_tenant', None)
        valid = (person['active'] and invitation['access'] == person.get('access_version', 1)
                 and invitation['email'] == person.get('email')
                 and coverage['member_id'] == person['id'] and coverage['status'] in VISIBLE_ASSIGNMENTS
                 and invitation['expires'] > datetime.now(timezone.utc).timestamp()
                 and job and job.get('status') not in ('Cancelado', 'Archivado'))
        return (tenant, person, coverage) if valid else None

    def personal_access(db, identifier):
        row = db.execute("SELECT tenant,payload FROM entities WHERE kind='access' AND id=?", (identifier,)).fetchone()
        if row:
            access = json.loads(row['payload'])
            tenant = row['tenant']
            if not teams_available(crm_store.get('tenants', tenant)):
                return None
            try:
                person = store.get(db, tenant, 'member', access['member_id'])
            except TeamsError as error:
                if error.status == 404:
                    return None
                raise
            if person['active'] and person.get('access_version', 1) == access['access_version']:
                return tenant, person, access
        return None

    def usable(access):
        if access['used']:
            return False
        if 'expires' in access:
            return access['expires'] > now()
        return access.get('reusable') is True

    def can_renew(person, access):
        from src.teams_calendar import valid_invitation_email
        return (not access.get('reusable') and not usable(access)
                and not app.config.get('FLOW_TEAMS_LOCAL') and valid_invitation_email(person.get('email', '')))

    def renew_personal_link(identifier):
        from src.teams_mail import send_portal_email
        csrf = session.get('teams_login_csrf')
        if not csrf or not secrets.compare_digest(csrf.encode(), request.form.get('csrf', '').encode()):
            abort(403)
        with store.transaction() as db:
            identity = personal_access(db, identifier)
            if not identity:
                abort(404)
            tenant, person, access = identity
            if not can_renew(person, access):
                abort(404)
            moment = datetime.now(LOCAL_ZONE)
            # Reserve before sending so concurrent clicks on any old link generate only one email.
            row = db.execute("SELECT payload FROM entities WHERE kind='portal_renewal' AND tenant=? AND id=?",
                             (tenant, person['id'])).fetchone()
            if row and json.loads(row['payload'])['retry_after'] > moment.isoformat():
                return render_template('teams_portal.html', login=True, notice='Ya solicitaste un enlace. Revisa tu correo o vuelve a intentarlo en unos minutos.')
            store.save(db, tenant, 'portal_renewal', dict(id=person['id'], retry_after=(moment + timedelta(minutes=5)).isoformat()))
        try:
            send_portal_email(store, tenant, person, os.environ.get('APP_BASE_URL', 'https://flowingcrm.com'), 'portal')
        except TeamsError:
            return render_template('teams_portal.html', login=True, error='No se pudo confirmar el envío. Revisa tu correo o solicita un enlace al responsable.'), 502
        return render_template('teams_portal.html', login=True, notice='Revisa tu correo. Te enviamos un enlace personal que puedes volver a abrir.')

    @entry.route('/p/<token>', methods=['GET', 'POST'])
    def enter(token):
        if len(token) not in (22, 43):
            abort(404)
        identifier = hashlib.sha256(token.encode()).hexdigest()
        if request.method == 'POST':
            return renew_personal_link(identifier)
        session.setdefault('teams_login_csrf', secrets.token_urlsafe(32))
        with store.transaction() as db:
            row = db.execute("SELECT tenant,payload FROM entities WHERE kind='calendar_access' AND id=?", (identifier,)).fetchone()
            if row:
                try:
                    identity = calendar_identity(db, json.loads(row['payload']))
                    if identity:
                        tenant, person, coverage = identity
                        bind_member(tenant, person, db=db)
                        return redirect(url_for('teams_portal.page', job_id=coverage['job_id']))
                except (TeamsError, KeyError, TypeError, ValueError):
                    pass
            else:
                identity = personal_access(db, identifier)
                if identity:
                    tenant, person, access = identity
                    if usable(access):
                        if access.get('reusable'):
                            bind_member(tenant, person, db=db)
                            return redirect(url_for('teams_portal.page'))
                        return render_template('teams_portal.html', login=True, csrf=session['teams_login_csrf'], auto_code=token)
                    if (session.get('teams_member_id') == person['id'] and session.get('teams_member_tenant') == tenant
                            and session.get('teams_member_access_version') == person.get('access_version', 1)
                            and not session.get('teams_member_preview')):
                        return redirect(url_for('teams_portal.page'))
                    if can_renew(person, access):
                        return render_template('teams_portal.html', login=True, csrf=session['teams_login_csrf'], renew_token=token)
        return render_template('teams_portal.html', login=True, csrf=session['teams_login_csrf'],
                               error='Enlace inválido o caducado. Solicita un nuevo acceso al responsable.')

    @portal.route('/login', methods=['GET', 'POST'])
    def login():
        session.setdefault('teams_login_csrf', secrets.token_urlsafe(32))
        error = None
        if request.method == 'POST':
            if not secrets.compare_digest(request.form.get('csrf', ''), session['teams_login_csrf']):
                abort(403)
            token = request.form.get('code', '')
            if len(token) > 2048:
                abort(400)
            token_hash = hashlib.sha256(token.encode()).hexdigest()
            with store.transaction() as db:
                attempt_id = hashlib.sha256((request.remote_addr or 'unknown').encode()).hexdigest()
                attempts = db.execute("SELECT payload FROM entities WHERE kind='login_attempt' AND id=?", (attempt_id,)).fetchone()
                count = json.loads(attempts['payload']) if attempts else dict(id=attempt_id, count=0, until=now())
                if count['until'] > now() and count['count'] >= 5:
                    return render_template('teams_portal.html', login=True, csrf=session['teams_login_csrf'], error='Demasiados intentos. Espera un minuto.'), 429
                # Calendar links are reusable while the member and coverage remain authorized.
                try:
                    calendar_row = db.execute("SELECT payload FROM entities WHERE kind='calendar_access' AND id=?", (token_hash,)).fetchone()
                    invitation = json.loads(calendar_row['payload']) if calendar_row else URLSafeSerializer(app.secret_key, salt='teams-calendar-portal').loads(token)
                    identity = calendar_identity(db, invitation)
                    if identity:
                        tenant, person, coverage = identity
                        bind_member(tenant, person, db=db)
                        count['count'] = 0
                        store.save(db, '_local', 'login_attempt', count)
                        return redirect(url_for('teams_portal.page', job_id=coverage['job_id']))
                except (BadData, TeamsError, KeyError, TypeError, ValueError):
                    pass
                identity = personal_access(db, token_hash)
                if identity:
                    tenant, member, access = identity
                    if usable(access):
                        if not access.get('reusable'):
                            access['used'] = True
                            store.save(db, tenant, 'access', access)
                        bind_member(tenant, member, db=db)
                        count['count'] = 0
                        store.save(db, '_local', 'login_attempt', count)
                        return redirect(url_for('teams_portal.page'))
                    if can_renew(member, access):
                        return redirect(url_for('teams_entry.enter', token=token))
                count.update(count=count['count']+1 if count['until'] > now() else 1,
                             until=(datetime.now(LOCAL_ZONE)+timedelta(minutes=1)).isoformat())
                store.save(db, '_local', 'login_attempt', count)
                error = 'Enlace inválido o caducado. Solicita un nuevo acceso al responsable.'
        return render_template('teams_portal.html', login=True, csrf=session['teams_login_csrf'], error=error)

    def read_job(identifier):
        from src.linked_coverages import resolve_job
        job = resolve_job(crm_store, identifier)
        if not job:
            raise TeamsError('Cobertura no disponible.', 404)
        return job

    def state(calendar_only=False):
        tenant, member = g.teams_portal_tenant, g.teams_member
        with store.transaction() as db:
            all_assignments = store.records(db, tenant, 'assignment')
            assignments = [a for a in all_assignments if a['member_id'] == member['id'] and a['status'] in VISIBLE_ASSIGNMENTS]
            job_ids = {a['job_id'] for a in assignments}
            jobs = {}
            for identifier in job_ids:
                job = read_job(identifier)
                jobs[identifier] = {k: job.get(k) for k in ('id', 'nombre', 'boda_date', 'end_date', 'location', 'status', 'parent_job_id', 'parent_name', 'secondary')}
            published = {a['id'] for a in all_assignments if a['member_id'] == member['id']
                         and (a.get('published_at') or a['status'] in VISIBLE_ASSIGNMENTS)}
            cost_rows = [c for c in store.records(db, tenant, 'cost') if c['beneficiary'] == member['id']
                         and c['status'] in ('aprobado','incurrido')
                         and (not c.get('assignment_id') or c['assignment_id'] in published)]
            all_advances = [a for a in store.records(db, tenant, 'advance') if a['member_id'] == member['id']]
            accessible_ids = job_ids | {c['job_id'] for c in cost_rows} | {a['job_id'] for a in all_advances}
            today = datetime.now(teams_zone(crm_store, tenant)).date().isoformat()
            travel_plans = store.records(db, tenant, 'travel')
            wedding_options = []
            for identifier in accessible_ids:
                job = read_job(identifier)
                own = [a for a in assignments if a['job_id'] == identifier]
                day = job.get('boda_date') or ''
                event_end = max(day, job.get('end_date') or day)
                ranges = [(day, event_end)] if day else []
                trips = [assignment_trip(a, travel_plans) for a in own]
                ranges.extend((trip['departure'], trip['return_date']) for trip in trips if trip and trip['response'] != 'wedding_only')
                canceled = job.get('status') in ('Cancelado', 'Archivado')
                changed = any(a['job_day'] != day for a in own)
                status = ('inactive' if canceled else 'review' if changed or any(a['status'] == 'reconfirmar' for a in own)
                          else 'pending' if any(a['status'] == 'pendiente' for a in own)
                          else 'completed' if own and all(a['status'] == 'realizada' for a in own)
                          else 'confirmed' if own else 'history')
                wedding_options.append(dict(id=identifier, name=job.get('nombre'), display_name=wedding_name(job.get('nombre')),
                    day=day, event_end=event_end, last_day=max((end for _, end in ranges), default=day),
                    location=job.get('location') or 'Lugar por confirmar', roles=list(dict.fromkeys(a['role'] for a in own)),
                    status=status, status_label={'inactive':'Evento inactivo', 'review':'Por reconfirmar', 'pending':'Por responder',
                        'confirmed':'Confirmada', 'completed':'Realizada', 'history':'Solo historial'}[status],
                    schedule_pending=any(a.get('schedule_pending') for a in own),
                    reserved=bool(day and own and not canceled), reserved_ranges=ranges))
            wedding_options.sort(key=lambda j: (
                not (j['reserved'] and j['last_day'] >= today), j['day'], j['name'] or ''))
            selected_job_id = request.args.get('job_id', '')
            if selected_job_id and selected_job_id not in accessible_ids:
                abort(404)
            if calendar_only:
                return dict(wedding_options=wedding_options, brand=g.teams_portal_brand)
            selected_wedding = next((j for j in wedding_options if j['id'] == selected_job_id), None)
            if selected_job_id:
                assignments = [a for a in assignments if a['job_id'] == selected_job_id]
                cost_rows = [c for c in cost_rows if c['job_id'] == selected_job_id]
            costs = []
            for c in cost_rows:
                paid = store.paid(db, tenant, c['id'])
                costs.append(dict(id=c['id'], job_id=c['job_id'], category=c['category'], description=c['description'],
                                  amount=cost_amount(c), paid=paid, pending=cost_amount(c)-paid if c['status'] in ('aprobado','incurrido') else 0,
                                  status=c['status'], honorarium=bool(c.get('assignment_id')), assignment_id=c.get('assignment_id'), schedule_id=c.get('schedule_id')))
            coverage = []
            for a in assignments:
                c = next((c for c in cost_rows if c.get('assignment_id') == a['id']), None)
                own = {k: a.get(k) for k in ('id','job_id','role','slot','start','end','buffer','schedule_pending','status','instructions','version','terms_version','accepted_terms')}
                own.update(trip=assignment_trip(a, travel_plans), job=jobs[a['job_id']], amount=cost_amount(c) if c else 0,
                           changed=a['job_day'] != jobs[a['job_id']]['boda_date'] or jobs[a['job_id']]['status'] in ('Cancelado','Archivado'))
                coverage.append(own)
            current_job_ids = {a['job_id'] for a in assignments if a['job_day'] == jobs[a['job_id']]['boda_date']
                               and jobs[a['job_id']]['status'] not in ('Cancelado', 'Archivado')}
            # Only a current, shared coverage grants a roster; never serialize coworkers' records.
            wedding_team = {}
            if selected_job_id in current_job_ids:
                members = {m['id']: m for m in store.records(db, tenant, 'member')}
                for a in all_assignments:
                    person = members.get(a['member_id'])
                    if (a['job_id'] != selected_job_id or a['status'] not in VISIBLE_ASSIGNMENTS
                            or a['job_day'] != jobs[selected_job_id]['boda_date'] or not person):
                        continue
                    teammate = wedding_team.setdefault(a['member_id'], dict(
                        name=person['name'], roles=[], is_self=a['member_id'] == member['id']))
                    if a['role'] not in teammate['roles']:
                        teammate['roles'].append(a['role'])
            wedding_team = sorted(wedding_team.values(), key=lambda p: (not p['is_self'], p['name'].casefold()))
            receipts = [r for r in store.records(db, tenant, 'receipt') if r['member_id'] == member['id']]
            documents = []
            for d in store.records(db, tenant, 'document'):
                if d['job_id'] in current_job_ids and document_visible(store, db, tenant, d, member['id']):
                    own = {k: d.get(k) for k in ('id','job_id','title','kind','content','file_name','version','published_at')}
                    own['read'] = any(r['document_id'] == d['id'] and r['document_version'] == d['version'] for r in receipts)
                    documents.append(own)
            advances = [dict(id=a['id'], job_id=a['job_id'], amount=a['amount'], remaining=advance_balance(store, db, tenant, a))
                        for a in all_advances if not selected_job_id or a['job_id'] == selected_job_id]
            tasks = [{k: t.get(k) for k in ('id','job_id','purpose','due','status','version')}
                     for t in store.records(db, tenant, 'task') if t['member_id'] == member['id']
                     and any(a['id'] == t['assignment_id'] and a['terms_version'] == t['terms_version'] for a in assignments)]
            requests = [{k: r.get(k) for k in ('id','job_id','description','amount','status','file_name','created_at')}
                        for r in store.records(db, tenant, 'expense_request') if r['member_id'] == member['id'] and (not selected_job_id or r['job_id'] == selected_job_id)]
            availability = [{k:r.get(k) for k in ('id','start','end','note','version','status')}
                            for r in store.records(db, tenant, 'availability') if r['member_id'] == member['id'] and r.get('status') != 'retirada']
            owned_cost_ids = {c['id'] for c in costs}
            cost_map = {c['id']: c for c in costs}
            history = []
            payments = [p for p in store.records(db, tenant, 'payment') if p['beneficiary'] == member['id']]
            reversed_ids = {p.get('reversal_of') for p in payments if p['sign'] == -1}
            for payment in payments:
                if selected_job_id and payment.get('advance_id') and payment.get('job_id') != selected_job_id:
                    continue
                allocations = [a for a in payment['allocations'] if a['cost_id'] in owned_cost_ids]
                if not allocations and not payment.get('advance_id'):
                    continue
                own = dict(id=payment['id'], date=payment.get('effective_date'),
                    amount=(sum(a['amount'] for a in allocations) if allocations else payment['amount']) * payment['sign'],
                    reference=payment.get('reference', ''), method=payment.get('method', ''), file_name=payment.get('file_name', ''),
                    kind='Fondo para gastos' if payment.get('advance_id') else 'Pago' if payment['sign']==1 else 'Corrección de pago',
                    status='Anulado' if payment['id'] in reversed_ids else 'Corrección' if payment['sign']==-1 else 'Recibido',
                    fee_amount=sum(a['amount'] for a in allocations if cost_map[a['cost_id']]['honorarium']) * payment['sign'],
                    reimbursement_amount=sum(a['amount'] for a in allocations if not cost_map[a['cost_id']]['honorarium']) * payment['sign'],
                    fee_job_ids=list(dict.fromkeys(a['job_id'] for a in allocations if cost_map[a['cost_id']]['honorarium'])),
                    cost_ids=[a['cost_id'] for a in allocations], sign=payment['sign'], valid=payment['sign']==1 and payment['id'] not in reversed_ids,
                    job_ids=list(dict.fromkeys([a['job_id'] for a in allocations] + ([payment['job_id']] if payment.get('advance_id') else []))))
                history.append(own)
            schedules = store.records(db, tenant, 'schedule')
            for c in costs:
                c['confirmed'] = c['status'] in ('aprobado', 'incurrido')
                c['due_date'] = payment_deadline(read_job(c['job_id']), next((r.get('due_date', '') for r in cost_rows if r['id'] == c['id']), '')) if c['honorarium'] else ''
                c['movements'] = [dict(p, amount=sum(part['amount'] for payment in payments if payment['id']==p['id'] for part in payment['allocations'] if part['cost_id']==c['id']) * p['sign']) for p in history if c['id'] in p['cost_ids']]
                c['payment_count'] = sum(p['valid'] for p in c['movements'])
                c['schedule_count'] = c['schedule_completed'] = 0
                c['next_payment'] = None
                plan = next((r for r in schedules if r['id'] == c['schedule_id']), None)
                if plan:
                    remaining = c['paid']
                    c['schedule_count'] = len(plan['plan'])
                    for entry in plan['plan']:
                        applied = min(remaining, entry['amount'])
                        remaining -= applied
                        c['schedule_completed'] += applied == entry['amount']
                        if applied < entry['amount'] and c['next_payment'] is None:
                            c['next_payment'] = dict(date=entry['due_date'], amount=entry['amount']-applied)
                c['overpaid'] = c['paid'] > c['amount']
            for a in coverage:
                c = next((c for c in costs if c['assignment_id']==a['id']), None)
                a['financial'] = c
                a['amount'] = c['amount'] if c else None
            fee_costs = [c for c in costs if c['honorarium']]
            fee_payments = [p for p in history if p['fee_amount']]
            fee_summary = dict(amount=sum(c['amount'] for c in fee_costs if c['confirmed']),
                paid=sum(c['paid'] for c in fee_costs), pending=sum(c['pending'] for c in fee_costs if c['confirmed']),
                count=sum(p['valid'] for p in fee_payments),
                unconfirmed=sum(not c['confirmed'] for c in fee_costs),
                advance_paid=sum(c['paid'] for c in fee_costs if not c['confirmed']),
                overpaid=any(c['overpaid'] for c in fee_costs))
            fee_summary['due_date'] = min((c['due_date'] for c in fee_costs if c['due_date']), default='')
            fee_summary['progress'] = round(fee_summary['paid'] * 100 / fee_summary['amount'], 1) if fee_summary['amount'] else None
            history_years = sorted({p['date'][:4] for p in history if p.get('date') and len(p['date'])>=10}, reverse=True)
        financial_ids = {c['job_id'] for c in costs} | {a['job_id'] for a in advances}
        financial_jobs = []
        for identifier in financial_ids:
            job = read_job(identifier)
            own = [c for c in costs if c['job_id']==identifier]
            financial_jobs.append(dict(id=identifier,name=job.get('nombre'),day=job.get('boda_date'),
                honorarium=sum(c['amount'] for c in own if c['honorarium']),reimbursements=sum(c['amount'] for c in own if not c['honorarium']),
                paid=sum(c['paid'] for c in own),pending=sum(c['pending'] for c in own),
                fees=[c for c in own if c['honorarium']],
                fee_amount=sum(c['amount'] for c in own if c['honorarium'] and c['confirmed']),
                fee_paid=sum(c['paid'] for c in own if c['honorarium']),
                fee_pending=sum(c['pending'] for c in own if c['honorarium'] and c['confirmed']),
                fee_count=sum(p['valid'] for p in fee_payments if identifier in p['fee_job_ids'])))
        year = request.args.get('year', str(datetime.now(teams_zone(crm_store, tenant)).year))
        if year == 'all':
            year = ''
        if year and (len(year)!=4 or not year.isdigit()):
            abort(400)
        history = sorted((p for p in history if not year or (p.get('date') or '').startswith(year+'-')),key=lambda p:p.get('date') or '',reverse=True)
        totals = dict(amount=sum(c['amount'] for c in costs),paid=sum(c['paid'] for c in costs),pending=sum(c['pending'] for c in costs),
                      honorarium=sum(c['amount'] for c in costs if c['honorarium']),
                      reimbursements=sum(c['amount'] for c in costs if not c['honorarium']),
                      funds_remaining=sum(a['remaining'] for a in advances))
        return dict(selected_wedding=selected_wedding, wedding_options=wedding_options, wedding_team=wedding_team, member={k: member.get(k) for k in ('id','name','email','phone')}, assignments=coverage, documents=documents,
                    costs=costs, advances=advances, tasks=tasks, expense_requests=requests, availability=availability,
                    financial_jobs=sorted(financial_jobs,key=lambda j:j['day'] or ''),history=history,year=year,totals=totals,
                    fee_summary=fee_summary, history_years=history_years, current_year=str(datetime.now(teams_zone(crm_store, tenant)).year),
                    history_total=sum(p['amount'] for p in history), history_count=sum(p['valid'] for p in history),
                    history_fee_total=sum(p['fee_amount'] for p in history), history_fee_count=sum(p['valid'] for p in history if p['fee_amount']),
                    history_reimbursements=sum(p['reimbursement_amount'] for p in history),
                    upcoming_assignments=sorted((a for a in coverage if a['end'][:10] >= datetime.now(teams_zone(crm_store, tenant)).date().isoformat()), key=lambda a:a['start']),
                    past_assignments=sorted((a for a in coverage if a['end'][:10] < datetime.now(teams_zone(crm_store, tenant)).date().isoformat()), key=lambda a:a['start'], reverse=True),
                    brand_name=crm_store.get('tenants',tenant).get('name','Tu equipo'),
                    brands=[dict(key=b['key'], name=b['name']) for b in g.teams_portal_brands], brand=g.teams_portal_brand,
                    preview=bool(session.get('teams_member_preview')))

    @contextmanager
    def brand_scope(brand):
        original = g.teams_portal_tenant, g.teams_member, g.teams_portal_brand
        g.teams_portal_tenant = brand['tenant']
        g.teams_member = g.portal_members[brand['tenant']]
        g.teams_portal_brand = brand['key']
        try:
            yield
        finally:
            g.teams_portal_tenant, g.teams_member, g.teams_portal_brand = original

    def overview_state(calendar_only=False):
        if not g.portal_combined:
            return state(calendar_only)
        parts = []
        for brand in g.teams_portal_brands:
            with brand_scope(brand):
                part = state(calendar_only)
            for key in ('wedding_options', 'documents', 'history', 'costs', 'financial_jobs', 'availability', 'expense_requests'):
                for row in part.get(key, []):
                    row['brand'] = brand['key']
                    row['brand_label'] = brand['name']
            job_names = {row['id']: row['display_name'] for row in part['wedding_options']}
            for doc in part.get('documents', []):
                doc['wedding_name'] = job_names.get(doc['job_id'], '')
            movements = [m for cost in part.get('costs', []) for m in cost['movements']]
            for movement in [*part.get('history', []), *movements]:
                movement['brand'] = brand['key']
                movement['job_names'] = {key: job_names.get(key, '') for key in movement['job_ids']}
            parts.append(part)
        merged = dict(parts[0], brand='all')
        for key in ('wedding_options', 'assignments', 'documents', 'costs', 'advances', 'tasks', 'expense_requests',
                    'availability', 'financial_jobs', 'history', 'upcoming_assignments', 'past_assignments'):
            if key in merged:
                merged[key] = [row for part in parts for row in part[key]]
        today = datetime.now(teams_zone(crm_store, g.teams_portal_tenant)).date().isoformat()
        merged['wedding_options'].sort(key=lambda j: (j['day'] < today, j['day'], j['display_name']))
        if calendar_only:
            return merged
        merged['history'].sort(key=lambda row: row.get('date') or '', reverse=True)
        merged['financial_jobs'].sort(key=lambda row: row.get('day') or '')
        merged['upcoming_assignments'].sort(key=lambda row: row['start'])
        merged['past_assignments'].sort(key=lambda row: row['start'], reverse=True)
        merged['history_years'] = sorted({year for part in parts for year in part['history_years']}, reverse=True)
        for key in ('history_total', 'history_count', 'history_fee_total', 'history_fee_count', 'history_reimbursements'):
            merged[key] = sum(part[key] for part in parts)
        merged['totals'] = {key: sum(part['totals'][key] for part in parts) for key in merged['totals']}
        fees = {key: sum(part['fee_summary'][key] for part in parts)
                for key in ('amount', 'paid', 'pending', 'count', 'unconfirmed', 'advance_paid')}
        fees['overpaid'] = any(part['fee_summary']['overpaid'] for part in parts)
        fees['due_date'] = min((part['fee_summary']['due_date'] for part in parts if part['fee_summary']['due_date']), default='')
        fees['progress'] = round(fees['paid'] * 100 / fees['amount'], 1) if fees['amount'] else None
        merged['fee_summary'] = fees
        return merged

    @portal.route('')
    @portal.route('/')
    def page():
        fragment = request.headers.get('X-Calendar-Fragment') == '1'
        data = overview_state(calendar_only=fragment)
        today = datetime.now(teams_zone(crm_store, g.teams_portal_tenant)).date().isoformat()
        agenda = wedding_agenda(data['wedding_options'], today, request.args)
        if fragment:
            return render_template('_teams_portal_agenda.html', fragment=True, agenda=agenda, **data)
        return render_template('teams_portal.html', login=False, csrf=session['teams_portal_csrf'], agenda=agenda, **data)

    @portal.route('/summary')
    def summary():
        return jsonify(overview_state())

    @portal.route('/command', methods=['POST'])
    def command():
        member = g.teams_member
        actor = ('Vista de prueba del propietario · ' if session.get('teams_member_preview') else 'Miembro · ') + member['id']
        result=store.command(g.teams_portal_tenant, actor, request.get_json(silent=True), read_job, member_id=member['id'])
        data=request.get_json(silent=True) or {}
        if data.get('action') in ('response', 'travel_response') and not app.config.get('FLOW_TEAMS_LOCAL'):
            from src.google_calendar import connected_email
            from src.teams import teams_zone
            if connected_email(g.teams_portal_tenant):
                try:
                    app.extensions['teams_calendar'].enqueue(g.teams_portal_tenant,read_job(result['record']['job_id']),
                        os.environ.get('APP_BASE_URL','https://flowingcrm.com').rstrip('/'),
                        teams_zone(crm_store,g.teams_portal_tenant),app.secret_key)
                except Exception:app.logger.warning('Calendar update not queued; member response remains saved')
        return jsonify(result)

    @portal.route('/logout', methods=['POST'])
    def logout():
        for key in list(session):
            if key.startswith('teams_member') or key == 'teams_portal_csrf':
                session.pop(key)
        return jsonify(ok=True, record={}, warnings=[])

    def download(document):
        if not document.get('file_data'):
            raise TeamsError('Este documento contiene texto; no tiene archivo adjunto.', 404)
        response = send_file(BytesIO(base64.b64decode(document['file_data'])), mimetype=document['file_type'],
                             as_attachment=True, download_name=document['file_name'], max_age=0)
        response.headers['Content-Security-Policy'] = "default-src 'none'; sandbox"
        return response

    @portal.route('/expenses/upload', methods=['POST'])
    def expense_upload():
        data = request.form.to_dict()
        data['action'] = 'expense_request'
        attachment = request.files.get('file')
        if attachment and attachment.filename:
            raw = attachment.read(MAX_FILE_BYTES+1)
            data.update(file_data=base64.b64encode(raw).decode(),file_name=attachment.filename)
            file_fields(data)
        actor = ('Vista de prueba del propietario · ' if session.get('teams_member_preview') else 'Miembro · ') + g.teams_member['id']
        return jsonify(store.command(g.teams_portal_tenant,actor,data,read_job,member_id=g.teams_member['id']))

    @portal.route('/expenses/<identifier>/download')
    def member_expense_download(identifier):
        with store.transaction() as db:
            receipt = store.get(db,g.teams_portal_tenant,'expense_request',identifier)
            if receipt['member_id'] != g.teams_member['id']:
                abort(404)
        return download(receipt)

    @owner_blueprint.route('/teams/expenses/<identifier>/download')
    def owner_expense_download(identifier):
        with store.transaction() as db:
            receipt = store.get(db,session['tenant_id'],'expense_request',identifier)
            owner_job_reader(receipt['job_id'])
        return download(receipt)

    @owner_blueprint.route('/api/teams/payments/upload', methods=['POST'])
    def payment_upload():
        data = request.form.to_dict()
        data['action'] = 'payment'
        try:
            data['allocations'] = json.loads(data.get('allocations', '[]'))
        except (ValueError, TypeError):
            raise TeamsError('Selecciona los importes a abonar.')
        attachment = request.files.get('file')
        if attachment and attachment.filename:
            raw = attachment.read(MAX_FILE_BYTES+1)
            data.update(file_data=base64.b64encode(raw).decode(), file_name=attachment.filename)
        return jsonify(store.command(session['tenant_id'], session['user_email'], data, owner_job_reader))

    @owner_blueprint.route('/teams/payments/<identifier>/download')
    def owner_payment_download(identifier):
        with store.transaction() as db:
            payment = store.get(db, session['tenant_id'], 'payment', identifier)
            for allocation in payment['allocations']:
                owner_job_reader(allocation['job_id'])
        return download(payment)

    @portal.route('/payments/<identifier>/download')
    def member_payment_download(identifier):
        visible_ids = {c['id'] for c in state()['costs']}
        with store.transaction() as db:
            payment = store.get(db, g.teams_portal_tenant, 'payment', identifier)
            if payment['beneficiary'] != g.teams_member['id']:
                abort(404)
            # Apply the same publication rules as the personal payment history.
            if not any(a['cost_id'] in visible_ids for a in payment['allocations']):
                abort(404)
        return download(payment)

    @portal.route('/calendar-document/<token>')
    def calendar_document(token):
        from datetime import timezone
        from itsdangerous import URLSafeSerializer, BadSignature
        try:
            payload=URLSafeSerializer(app.secret_key,salt='teams-calendar-document').loads(token)
            if not isinstance(payload,dict) or payload['expires'] <= datetime.now(timezone.utc).timestamp():abort(404)
            tenant=payload['tenant']
            if not teams_available(crm_store.get('tenants', tenant)):
                abort(404)
            with store.transaction() as db:
                member=store.get(db,tenant,'member',payload['member'])
                doc=store.get(db,tenant,'document',payload['document'])
                if (not member['active'] or member.get('access_version',1)!=payload['access']
                    or doc['version']!=payload['version'] or not document_visible(store,db,tenant,doc,member['id'])):abort(404)
                g.teams_portal_tenant=tenant
                job=read_job(doc['job_id'])
                if job.get('status') in ('Cancelado','Archivado') or not any(a['member_id']==member['id'] and a['job_id']==job['id']
                    and a['status'] in VISIBLE_ASSIGNMENTS and a['job_day']==job.get('boda_date')
                    for a in store.records(db,tenant,'assignment')):abort(404)
        except (BadSignature,KeyError,TypeError,ValueError):abort(404)
        # This link authorizes only this published document; it never signs into the portal.
        if doc.get('file_data'):return download(doc)
        from flask import Response
        return Response(doc['title']+'\n\n'+doc['content'],mimetype='text/plain',headers={'Content-Security-Policy':"default-src 'none'; sandbox"})

    @portal.route('/documents/<identifier>/download')
    def member_download(identifier):
        with store.transaction() as db:
            doc = store.get(db, g.teams_portal_tenant, 'document', identifier)
            if not document_visible(store, db, g.teams_portal_tenant, doc, g.teams_member['id']):
                abort(404)
            job = read_job(doc['job_id'])
            current = [a for a in store.records(db, g.teams_portal_tenant, 'assignment') if a['job_id'] == doc['job_id']
                       and a['member_id'] == g.teams_member['id'] and a['status'] in VISIBLE_ASSIGNMENTS
                       and a['job_day'] == job.get('boda_date')]
            if job.get('status') in ('Cancelado', 'Archivado') or not current:
                abort(404)
        return download(doc)

    @owner_blueprint.route('/teams/documents/<identifier>/download')
    def owner_download(identifier):
        with store.transaction() as db:
            doc = store.get(db, session['tenant_id'], 'document', identifier)
            owner_job_reader(doc['job_id'])
        return download(doc)

    @owner_blueprint.route('/api/teams/documents/upload', methods=['POST'])
    def upload():
        data = request.form.to_dict()
        data.update(action='document', audience_ids=request.form.getlist('audience_ids'))
        if 'version' in data:
            try:
                data['version'] = int(data['version'])
            except ValueError:
                raise TeamsError('Versión inválida.')
        attachment = request.files.get('file')
        if attachment and attachment.filename:
            raw = attachment.read(MAX_FILE_BYTES+1)
            data.update(file_data=base64.b64encode(raw).decode(), file_name=attachment.filename)
            file_fields(data)
        return jsonify(store.command(session['tenant_id'], session['user_email'], data, owner_job_reader))

    def calendar_rows():
        with store.transaction() as db:
            assignments = [a for a in store.records(db, g.teams_portal_tenant, 'assignment') if a['member_id'] == g.teams_member['id']
                           and a['status'] in VISIBLE_ASSIGNMENTS]
            plans = store.records(db, g.teams_portal_tenant, 'travel')
            for a in assignments:
                a['trip'] = assignment_trip(a, plans)
        selected_job_id = request.args.get('job_id', '')
        if selected_job_id:
            if selected_job_id not in {a['job_id'] for a in assignments}:
                abort(404)
            assignments = [a for a in assignments if a['job_id'] == selected_job_id]
        jobs = {a['job_id']: read_job(a['job_id']) for a in assignments}
        assignments = [a for a in assignments if jobs[a['job_id']].get('status') not in ('Cancelado', 'Archivado')
                       and a['job_day'] == jobs[a['job_id']].get('boda_date')]
        return assignments, jobs

    @portal.route('/calendar.ics')
    def member_calendar():
        if g.portal_combined:
            assignments, jobs = [], {}
            for brand in g.teams_portal_brands:
                with brand_scope(brand):
                    rows, local_jobs = calendar_rows()
                jobs.update({(brand['key'], key): job for key, job in local_jobs.items()})
                assignments.extend(dict(row, job_id=(brand['key'], row['job_id'])) for row in rows)
        else:
            assignments, jobs = calendar_rows()
        return send_file(BytesIO(calendar_text(assignments, jobs).encode()), mimetype='text/calendar',
                         as_attachment=True, download_name='mis-coberturas.ics', max_age=0)

    app.register_blueprint(portal)
    app.register_blueprint(entry)
