from src import saas


PRODUCTION = 'job_production_v1'
SESSIONS = 'job_sessions_v1'


def _workspace(flask_app, name):
    email = f'{name}@example.test'
    owner, _ = saas.register_trial(email, name)
    saas.ensure_account_defaults(owner['tenant_id'], name, email)
    client = flask_app.test_client()
    with client.session_transaction() as session:
        session.update(logged_in=True, user_email=email, tenant_id=owner['tenant_id'])
    return client, owner


def _lead(client, workflow_id):
    response = client.post('/api/leads/new', json={
        'nombre': 'Consulta de prueba', 'email': 'consulta@example.test',
        'tipo_evento': 'Producción', 'workflow_template_id': workflow_id,
    })
    assert response.status_code == 200, response.get_json()
    lead = response.get_json()['lead']
    assert lead['workflow_template_id'] == workflow_id
    return lead


def test_consultation_has_its_own_steps_and_continues_after_conversion(flask_app):
    import app as crm

    client, owner = _workspace(flask_app, 'journey-production')
    production_editor = f'/workflow-editor?id={PRODUCTION}&stage=lead'
    session_editor = f'/workflow-editor?id={SESSIONS}&stage=lead'
    assert 'Revisar el alcance' in client.get(production_editor).text
    assert 'Aclarar la consulta' in client.get(session_editor).text

    step_id = 'acordar_entregables'
    step_title = 'Acordar los entregables del rodaje'
    response = client.put(f'/api/workflow/template/{PRODUCTION}', json={
        'stage': 'lead', 'name': 'Producción', 'description': 'Consulta de producción',
        'steps': [{'id': step_id, 'name': step_title, 'action_type': 'create_task'}],
    })
    assert response.status_code == 200, response.get_json()
    assert step_title in client.get(production_editor).text
    assert step_title not in client.get(session_editor).text
    foreign, _ = _workspace(flask_app, 'journey-foreign')
    assert step_title not in foreign.get(production_editor).text

    lead = _lead(client, PRODUCTION)
    lead_path = '/api/leads/' + lead['id']
    lead_page = client.get('/leads/' + lead['id']).text
    assert step_title in lead_page
    assert 'Aprobar el brief' in lead_page
    response = client.post(lead_path + '/trigger-step', json={'step_id': step_id, 'send_email': False})
    assert response.status_code == 200, response.get_json()

    preference = client.post(f'/api/workflow/job-templates/{PRODUCTION}/preferences', json={'action': 'delete'})
    assert preference.status_code == 200
    converted = client.post(lead_path + '/accept')
    assert converted.status_code == 200, converted.get_json()
    job_id = converted.get_json()['job_id']
    assert crm.store.get('jobs', job_id)['workflow_template_id'] == PRODUCTION
    workflow_page = client.get('/jobs/' + job_id + '?tab=workflow').text
    assert step_title in workflow_page
    assert 'Aprobar el brief' in workflow_page
    instance = crm._workflow_instance_for('lead', lead['id'], tenant_id=owner['tenant_id'])
    assert instance.step_states[step_id].value == 'done'


def test_uncontacted_lead_can_change_workflow_but_prepared_mail_locks_it(flask_app):
    import app as crm

    client, owner = _workspace(flask_app, 'journey-switch')
    lead = _lead(client, SESSIONS)
    lead_path = '/api/leads/' + lead['id']
    response = client.post(lead_path + '/workflow', json={'workflow_template_id': PRODUCTION})
    assert response.status_code == 200, response.get_json()
    assert crm.store.get('leads', lead['id'])['workflow_template_id'] == PRODUCTION
    assert 'Revisar el alcance' in client.get('/leads/' + lead['id']).text

    step_id = 'enviar_resumen_del_rodaje'
    response = client.put(f'/api/workflow/template/{PRODUCTION}', json={
        'stage': 'lead', 'name': 'Producción', 'description': '',
        'steps': [{
            'id': step_id, 'name': 'Enviar resumen del rodaje', 'action_type': 'send_email',
            'email_template_id': f'{owner["tenant_id"]}-tpl-paquetes',
        }],
    })
    assert response.status_code == 200, response.get_json()
    result = client.post(lead_path + '/trigger-step', json={'step_id': step_id})
    assert result.status_code == 200, result.get_json()
    assert result.get_json()['mail_id']

    rejected = client.post(lead_path + '/workflow', json={'workflow_template_id': SESSIONS})
    assert rejected.status_code == 409, rejected.get_json()
    assert crm.store.get('leads', lead['id'])['workflow_template_id'] == PRODUCTION


def test_linked_lead_keeps_its_choice_when_created_from_work_list(flask_app):
    client, _ = _workspace(flask_app, 'journey-linked')
    lead = _lead(client, SESSIONS)
    response = client.post('/api/jobs/new', json={
        'nombre': 'Sesión de retrato', 'lead_id': lead['id'], 'client_id': lead['client_id'],
    })
    assert response.status_code == 200, response.get_json()
    assert response.get_json()['job']['workflow_template_id'] == SESSIONS
