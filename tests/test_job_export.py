import io
import json
from zipfile import ZipFile


def test_job_archive_includes_owned_documents_and_reports_unavailable_files(
    auth_client, sample_business, tmp_path, monkeypatch
):
    import app as crm

    client, job = sample_business['client'], sample_business['job']
    owner = {'tenant_id': job['tenant_id'], 'job_id': job['id'], 'client_id': client['id']}
    records = (
        ('quotes', dict(owner, id='quote-zip', paquete_nombre='Cobertura', incluye=['Fotografía'], precio_total=100)),
        ('contracts', dict(owner, id='contract-zip', nombre='Contrato de prueba', archived_at='2026-07-01')),
        ('questionnaires', dict(owner, id='questionnaire-zip', name='Preferencias', status='Respondido',
                                answers={'horario': '17:00'}, public_token='PRIVATE_EXAMPLE_TOKEN')),
        ('files', dict(owner, id='file-upload', name='programa.txt', stored='file-upload__programa.txt')),
        ('files', dict(owner, id='file-missing', name='registro sin adjunto')),
        ('jobs', {'id': 'foreign-job', 'tenant_id': 'tenant-norkevin-photography', 'nombre': 'PRIVATE_FOREIGN_JOB'}),
        ('clients', {'id': 'formula-test', 'tenant_id': job['tenant_id'], 'first_name': '=42+1'}),
    )
    auth_client._context_stack.close()
    for table, record in records:
        crm.store.upsert(table, record)
    monkeypatch.setattr(crm, 'UPLOADS_DIR', str(tmp_path))
    (tmp_path / 'file-upload__programa.txt').write_text('Programa del evento de prueba')
    response = auth_client.get('/api/jobs/export.zip')
    assert response.status_code == 200 and response.mimetype == 'application/zip'
    assert response.headers['Cache-Control'] == 'private, no-store'
    with ZipFile(io.BytesIO(response.data)) as archive:
        assert archive.testzip() is None
        names = archive.namelist()
        for category in ('Cotizaciones', 'Facturas', 'Contratos', 'Cuestionarios'):
            [name] = [name for name in names if f'/{category}/' in name]
            assert archive.read(name).startswith(b'%PDF-')
        [attachment] = [name for name in names if name.endswith('programa.txt')]
        assert archive.read(attachment).decode() == 'Programa del evento de prueba'
        [data_file] = [name for name in names if name.startswith('Trabajos/') and name.endswith('Datos.json')]
        data = json.loads(archive.read(data_file))
        assert data['clientes'][0]['email'] == client['email']
        assert data['cuestionarios'][0]['answers']['horario'] == '17:00'
        assert b'PRIVATE_EXAMPLE_TOKEN' not in archive.read(data_file)
        assert b'PRIVATE_FOREIGN_JOB' not in archive.read('Trabajos.csv')
        assert b"'=42+1" in archive.read('Clientes.csv')
        assert b'file-missing' in archive.read('Documentos-no-disponibles.csv')


def test_job_archive_requires_login(client):
    response = client.get('/api/jobs/export.zip')
    assert response.status_code == 401 and response.mimetype == 'application/json'
