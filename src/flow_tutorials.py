"""Tutorial library for managed Flow accounts."""
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .storage import store

LESSONS = {
    '01-configurar-estudio': ('Configura tu empresa', 'Configura tu marca, tu formulario de contacto y el origen de tus leads.', '0:46'),
    '02-workflows': ('Personaliza tus workflows', 'Edita los pasos, los plazos y las plantillas de seguimiento.', '1:03'),
    '03-cotizacion': ('Crea una cotización', 'Elige paquetes y envía a tu cliente un enlace con tu marca.', '0:53'),
    '04-agregar-boda': ('Agrega una boda', 'Crea el trabajo y encuentra sus documentos y pagos en un solo lugar.', '1:11'),
    '05-pagos': ('Registra tus pagos', 'Consulta lo cobrado y lo pendiente, registra cuotas y comparte recibos.', '0:58'),
    '06-teams': ('Organiza a tu equipo con Teams', 'Asigna fotógrafos y videógrafos a tus bodas. Disponible en Flow Studio.', '0:59'),
}

MEDIA = {
    'horizontal': 'horizontal/{lesson}.mp4',
    'vertical': 'vertical/{lesson}.mp4',
    'poster': 'poster/{lesson}.jpg',
    'poster-vertical': 'poster/{lesson}-vertical.jpg',
}


def media_directory():
    return Path(os.environ.get('FLOW_TUTORIALS_DIR') or Path(store.data_dir) / 'flow-tutorials')


def available():
    return media_directory().is_dir()


def show_welcome(account):
    if not account or not available():
        return False
    try:
        started = datetime.fromisoformat(account['created_at'])
    except (KeyError, TypeError, ValueError):
        return False
    if started.tzinfo is None or not timedelta(0) <= datetime.now(timezone.utc) - started < timedelta(days=30):
        return False
    return not store.get_tenant_dict('flow_tutorial_welcome', tenant_id=account['tenant_id']).get('dismissed')
