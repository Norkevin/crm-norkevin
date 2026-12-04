"""Workspace choices for the part of a workflow that belongs to a job."""
from .models import ActionType, Step, TriggerType, Workflow
from .templates import PRODUCTION_WORKFLOW, _saved_override, _tenant_template_id
from ..storage import store

BASE_ID = 'production_workflow_v1'
IMPORTED_ID = 'studio_ninja'
LIMIT = 5
JOB_TRIGGERS = (TriggerType.JOB_CREATED, TriggerType.QUOTE_ACCEPTED)

EXAMPLES = {
    'job_sessions_v1': ('Sesiones', 'Prepara la sesión, toma las fotos y entrega la selección.', [
        ('preparar_sesion', 'Definir lugar y horario', 'Acordá dónde y cuándo se hará la sesión.', ActionType.CREATE_TASK, None),
        ('realizar_sesion', 'Realizar la sesión', 'Hacé la sesión y respaldá los archivos.', ActionType.CREATE_TASK, None),
        ('envio_galeria', 'Entregar la galería', 'Compartí el enlace con el cliente.', ActionType.SEND_GALLERY, 'tpl-galeria'),
        ('job_complete', 'Completar el trabajo', 'Marcá el trabajo como listo después de entregar.', ActionType.CHANGE_STATUS, None),
    ]),
    'job_production_v1': ('Producción', 'Define el alcance, organiza el rodaje y entrega los archivos.', [
        ('aprobar_brief', 'Aprobar el brief', 'Acordá el alcance, el formato y los entregables.', ActionType.CREATE_TASK, None),
        ('coordinar_rodaje', 'Coordinar el rodaje', 'Confirmá horarios, locación y equipo.', ActionType.CREATE_TASK, None),
        ('entregar_produccion', 'Entregar los archivos finales', 'Compartí la entrega aprobada con el cliente.', ActionType.CREATE_TASK, None),
        ('job_complete', 'Completar el trabajo', 'Marcá el trabajo como listo después de entregar.', ActionType.CHANGE_STATUS, None),
    ]),
}


def example_template(template_id, tenant_id=None):
    name, description, steps = EXAMPLES[template_id]
    return Workflow(id=template_id, name=name, description=description, trigger=TriggerType.JOB_CREATED,
                    is_template=True, steps=[
                        Step(id=key, name=title, description=body, action_type=action,
                             email_template_id=_tenant_template_id(tenant_id, email) if email else None)
                        for key, title, body, action, email in steps
                    ])


def preferences(tenant_id):
    return store.get_tenant_dict('job_workflow_preferences', tenant_id=tenant_id) if tenant_id else {}


def catalog(tenant_id, *, saved_templates=None):
    if saved_templates is None:
        saved_templates = store.get_tenant_dict('workflow_templates', tenant_id=tenant_id) if tenant_id else {}
    templates = {BASE_ID: PRODUCTION_WORKFLOW(tenant_id, saved_templates=saved_templates)}
    if not tenant_id:
        return templates
    for template_id in saved_templates:
        if template_id == BASE_ID:
            continue
        workflow = _saved_override(template_id, tenant_id, saved_templates=saved_templates)
        if workflow and workflow.trigger in JOB_TRIGGERS:
            templates[template_id] = workflow
    for template_id in EXAMPLES:
        if template_id not in templates:
            templates[template_id] = example_template(template_id, tenant_id)
    return templates


def choices(tenant_id, *, templates=None, rules=None, saved_templates=None):
    if saved_templates is None:
        saved_templates = store.get_tenant_dict('workflow_templates', tenant_id=tenant_id) if tenant_id else {}
    templates = catalog(tenant_id, saved_templates=saved_templates) if templates is None else templates
    rules = preferences(tenant_id) if rules is None else rules
    hidden = rules.get('archived', [])
    # Keep existing saved templates and add the example choices while there is room.
    available = {key: t for key, t in templates.items()
                 if key not in hidden and (key not in EXAMPLES or key in saved_templates)}
    for key in EXAMPLES:
        if key in templates and key not in hidden and len(available) < LIMIT:
            available.setdefault(key, templates[key])
    return available


def default_id(tenant_id, available=None):
    available = choices(tenant_id) if available is None else available
    key = preferences(tenant_id).get('default')
    return key if key in available else next(iter(available), BASE_ID)


def selected_id(job):
    if job.get('workflow_template_id'):
        return job['workflow_template_id']
    return IMPORTED_ID if job.get('studio_ninja_workflow') is not None else BASE_ID
