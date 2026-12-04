"""Tenant-selected records and their documents in an Excel-friendly archive."""

import csv
import io
import json
from collections import defaultdict
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from werkzeug.utils import secure_filename


SHEETS = {
    'Trabajos': ('id', 'nombre', 'type', 'status', 'boda_date', 'location', 'package',
                 'currency', 'price_total', 'price_paid', 'client_id', 'lead_id', 'created', 'notas'),
    'Clientes': ('id', 'first_name', 'last_name', 'company', 'email', 'phone', 'address', 'created'),
    'Consultas': ('id', 'nombre', 'email', 'telefono', 'status', 'tipo_evento',
                  'fecha_tentativa', 'locacion', 'fuente', 'client_id', 'notas'),
    'Cotizaciones': ('id', 'job_id', 'client_id', 'lead_id', 'status', 'currency',
                     'precio_total', 'paquete_nombre', 'created', 'archived_at'),
    'Pagos': ('id', 'job_id', 'client_id', 'invoice_id', 'quote_id', 'concepto', 'cuota',
              'currency', 'original_amount', 'amount', 'paid_amount', 'status', 'due_date',
              'paid_date', 'fecha_pago', 'tipo', 'archived_at'),
    'Facturas': ('invoice_id', 'job_id', 'client_id', 'quote_id'),
    'Contratos': ('id', 'job_id', 'client_id', 'status', 'signed_at', 'created', 'archived_at'),
    'Cuestionarios': ('id', 'job_id', 'client_id', 'lead_id', 'name', 'status', 'answered_at'),
    'Archivos': ('id', 'job_id', 'client_id', 'name', 'size', 'status', 'created'),
}

# Internal links and signing credentials are independent of the exported materials.
PRIVATE_FIELDS = {'tenant_id', 'stored', 'password', 'secret', 'payment_link_url',
                  'portal_url', 'api_key', 'access_key', 'csrf', 'credentials'}


def _portable(value):
    if isinstance(value, dict):
        return {
            key: _portable(item) for key, item in value.items()
            if key.casefold() not in PRIVATE_FIELDS
            and not any(secret in key.casefold() for secret in ('token', 'secret', 'password', 'api_key'))
        }
    if isinstance(value, list):
        return [_portable(item) for item in value]
    return value


def _csv_cell(value):
    if isinstance(value, (dict, list)):
        value = json.dumps(_portable(value), ensure_ascii=False)
    if isinstance(value, str) and value.lstrip().startswith(('=', '+', '-', '@')):
        return "'" + value
    return value


def _csv(rows, fields):
    text = io.StringIO(newline='')
    writer = csv.writer(text)
    writer.writerow(fields)
    for row in rows:
        writer.writerow(_csv_cell(row.get(field, '')) for field in fields)
    return text.getvalue().encode('utf-8-sig')


class _ZipOutput:
    """An unseekable destination lets ZipFile send each entry as it is produced."""

    def __init__(self):
        self.buffer = io.BytesIO()

    def write(self, data):
        return self.buffer.write(data)

    def flush(self):
        pass

    def take(self):
        data = self.buffer.getvalue()
        self.buffer = io.BytesIO()
        return data


def _file_part(value, fallback):
    return secure_filename(str(value or ''))[:120] or fallback


def stream_jobs_zip(*, records, linked_clients, job_by_lead, documents, uploads_dir, logger):
    output = _ZipOutput()
    missing = []
    folders = {}
    grouped = defaultdict(lambda: defaultdict(list))
    jobs = records['Trabajos']
    clients = {row['id']: row for row in records['Clientes'] if row.get('id')}
    for index, job in enumerate(jobs, 1):
        label = _file_part(job.get('nombre'), 'Trabajo')
        folders[job['id']] = f"Trabajos/{index:04d}-{label}"
        grouped[job['id']]['trabajo'] = job
        grouped[job['id']]['clientes'] = [
            {'rol': item['role'], **clients[item['client_id']]}
            for item in linked_clients.get(job['id'], []) if item['client_id'] in clients
        ]

    def job_id_for(row):
        return row.get('job_id') or job_by_lead.get(row.get('lead_id') or row.get('id'))

    with ZipFile(output, 'w', compression=ZIP_DEFLATED, compresslevel=3) as archive:
        archive.writestr('LEEME.txt', (
            'Exportación de trabajos de Flow CRM\n\n'
            'Los archivos CSV se pueden abrir en Excel o Google Sheets.\n'
            'Cada carpeta contiene los datos del trabajo y sus documentos disponibles.\n'
            'La carpeta Sin-trabajo contiene documentos sin un trabajo vinculado.\n'
            'Consulta Documentos-no-disponibles.csv para revisar cualquier documento omitido.\n'
        ))
        yield output.take()
        for name, fields in SHEETS.items():
            archive.writestr(f'{name}.csv', _csv(records[name], fields))
            yield output.take()
        for name, rows in records.items():
            if name in ('Trabajos', 'Clientes'):
                continue
            for row in rows:
                job_id = job_id_for(row)
                grouped[job_id if job_id in folders else None][name.lower()].append(row)
        for job_id, data in grouped.items():
            folder = folders.get(job_id, 'Sin-trabajo')
            archive.writestr(f'{folder}/Datos.json', json.dumps(_portable(data), ensure_ascii=False, indent=2))
            yield output.take()
        for category, render_pdf in documents.items():
            for index, row in enumerate(records[category], 1):
                folder = folders.get(job_id_for(row), 'Sin-trabajo')
                doc_id = row.get('invoice_id') if category == 'Facturas' else row.get('id')
                stem = _file_part(doc_id, 'Documento')
                try:
                    pdf = render_pdf(row)
                    if not pdf.startswith(b'%PDF-'):
                        raise ValueError('El documento no está disponible como PDF.')
                    archive.writestr(f'{folder}/{category}/{index:04d}-{stem}.pdf', pdf)
                except Exception as error:
                    logger.warning('Flow export omitted %s record %s (%s)', category, doc_id, type(error).__name__)
                    missing.append({'tipo': category, 'id': doc_id, 'carpeta': folder, 'motivo': 'PDF no disponible'})
                yield output.take()
        root = Path(uploads_dir).resolve()
        for index, row in enumerate(records['Archivos'], 1):
            folder = folders.get(job_id_for(row), 'Sin-trabajo')
            stored = row.get('stored')
            filename = _file_part(row.get('name'), 'Adjunto')
            try:
                if not isinstance(stored, str) or not stored.startswith(f"{row['id']}__"):
                    raise OSError('Archivo no disponible')
                path = (root / stored).resolve()
                if path.parent != root:
                    raise OSError('Archivo fuera de la carpeta de adjuntos')
                with path.open('rb') as source, archive.open(f'{folder}/Archivos/{index:04d}-{filename}', 'w', force_zip64=True) as target:
                    while chunk := source.read(512 * 1024):
                        target.write(chunk)
                        yield output.take()
                yield output.take()
            except (OSError, KeyError):
                missing.append({'tipo': 'Archivos', 'id': row.get('id'), 'carpeta': folder, 'motivo': 'Archivo no disponible'})
        archive.writestr('Documentos-no-disponibles.csv', _csv(missing, ('tipo', 'id', 'carpeta', 'motivo')))
        yield output.take()
    yield output.take()
