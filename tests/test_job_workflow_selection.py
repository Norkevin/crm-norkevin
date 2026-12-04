from src import saas
from src.workflow import jobs as job_workflows


def test_job_workflow_choices_preserve_progress_and_existing_records(flask_app):
    import app as crm

    owner, _ = saas.register_trial('job-workflow@example.test', 'Ejemplo de workflows')
    tenant_id = owner['tenant_id']
    crm.store.upsert('clients', {'id': 'workflow-test-client', 'first_name': 'Luna', 'tenant_id': tenant_id})
    client = flask_app.test_client()

    def sign_in(account):
        with client.session_transaction() as session:
            session.update(logged_in=True, user_email=account['email'], tenant_id=account['tenant_id'])

    sign_in(owner)
    catalog = '/api/workflow/templates'
    session_workflow = 'job_sessions_v1'
    production_workflow = 'job_production_v1'
    templates = client.get(catalog).get_json()
    assert templates['default_job_workflow_id'] == job_workflows.BASE_ID
    assert {t['name'] for t in templates['templates']} >= {'Bodas', 'Sesiones', 'Producción'}

    def set_preference(template_id, action):
        return client.post(f'/api/workflow/job-templates/{template_id}/preferences', json={'action': action})

    def create_job(title, **fields):
        response = client.post('/api/jobs/new', json={'nombre': title, 'client_id': 'workflow-test-client', **fields})
        assert response.status_code == 200
        return response.get_json()['job']

    old = create_job('Trabajo con el anterior predeterminado')
    assert set_preference(session_workflow, 'default').status_code == 200
    job = create_job('Retratos', type='Sesión')
    assert job['workflow_template_id'] == session_workflow
    initial = crm._job_workflow_instance(job)
    assert initial and initial.workflow_id == session_workflow and initial.auto_prepare
    assert crm.store.get('jobs', old['id'])['workflow_template_id'] == job_workflows.BASE_ID
    assert create_job('Rodaje', workflow_template_id=production_workflow)['workflow_template_id'] == production_workflow
    crm.store.upsert('quotes', {'id': 'workflow-test-quote', 'job_id': job['id'], 'tenant_id': tenant_id, 'precio_total': 800})

    root = '/api/jobs/' + job['id']
    assert client.post(root + '/trigger-step', json={'step_id': 'preparar_sesion'}).status_code == 200
    assert client.post(root + '/workflow', json={'workflow_template_id': production_workflow}).status_code == 200
    assert client.post(root + '/trigger-step', json={'step_id': 'preparar_sesion'}).status_code == 404
    assert client.post(root + '/trigger-step', json={'step_id': 'aprobar_brief'}).status_code == 200
    assert client.post(root + '/workflow', json={'workflow_template_id': session_workflow}).status_code == 200

    instances = {item.workflow_id: item for item in crm.workflow_engine.list_instances(subject_id=job['id'])}
    assert instances[session_workflow].step_states['preparar_sesion'].value == 'done'
    assert instances[production_workflow].step_states['aprobar_brief'].value == 'done'
    assert instances[production_workflow].status.value == 'paused'
    assert crm.store.get('quotes', 'workflow-test-quote')['precio_total'] == 800
    assert 'Definir lugar y horario' in client.get('/jobs/' + job['id']).get_data(as_text=True)

    for name in ('Eventos', 'Comercial'):
        assert client.post('/api/workflow/template', json={'name': name, 'trigger_type': 'job.created'}).status_code == 200
    assert client.post('/api/workflow/template', json={'name': 'Sexto', 'trigger_type': 'job.created'}).status_code == 409
    edit = client.get(f'/api/workflow/template/{session_workflow}').get_json()['template']
    edit['name'] = 'Sesiones de retrato'
    edit['steps'][0]['name'] = 'Fijar fecha de retrato'
    edit['steps'] = [edit['steps'][0], {'id': 'elegir_fondo', 'name': 'Elegir fondo', 'action_type': 'create_task'}]
    assert client.put(f'/api/workflow/template/{session_workflow}', json=edit).status_code == 200
    steps, _, name = crm.compute_workflow_steps_for_job(crm.store.get('jobs', job['id']))
    assert name == 'Sesiones de retrato'
    assert [(step['name'], step['status']) for step in steps] == [
        ('Fijar fecha de retrato', 'done'), ('Elegir fondo', 'pending')]
    assert set_preference(session_workflow, 'delete').status_code == 200
    assert client.get(catalog).get_json()['default_job_workflow_id'] == job_workflows.BASE_ID
    assert session_workflow not in {t['id'] for t in client.get(catalog).get_json()['templates']}
    assert 'Fijar fecha de retrato' in client.get('/jobs/' + job['id']).get_data(as_text=True)
    assert set_preference(session_workflow, 'restore').status_code == 200
    assert set_preference(job_workflows.BASE_ID, 'delete').status_code == 200
    assert job_workflows.BASE_ID not in {t['id'] for t in client.get(catalog).get_json()['templates']}
    assert client.get('/jobs/' + old['id']).status_code == 200

    other, _ = saas.register_trial('other-job-workflow@example.test', 'Otro espacio')
    sign_in(other)
    assert client.post(root + '/workflow', json={'workflow_template_id': session_workflow}).status_code == 404
    assert client.post('/api/workflow/job-templates/eventos/preferences', json={'action': 'default'}).status_code == 400
