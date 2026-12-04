import contextlib
import re
from datetime import datetime, timedelta, timezone

from src import saas


def test_welcome_dismisses_per_account_and_tutorials_remain(flask_app, auth_client, monkeypatch, tmp_path):
    monkeypatch.setenv('FLOW_TUTORIALS_DIR', str(tmp_path))
    (tmp_path / 'horizontal').mkdir()
    (tmp_path / 'horizontal' / '01-configurar-estudio.mp4').write_bytes(b'video-test-bytes')
    recent, _ = saas.register_trial('tutorial-recent@example.test', 'Prueba tutorial')
    other, _ = saas.register_trial('tutorial-other@example.test', 'Otro espacio')
    client = flask_app.test_client()
    library = '/settings/tutoriales'
    media = library + '/media/horizontal/01-configurar-estudio'

    def sign_in(account):
        with client.session_transaction() as session:
            session.update(logged_in=True, user_email=account['email'], tenant_id=account['tenant_id'])

    assert client.get(media).status_code == 302
    assert auth_client.get(library).status_code == 404
    assert auth_client.get(media).status_code == 404
    assert 'Ayuda y tutoriales' not in auth_client.get('/settings').get_data(as_text=True)

    sign_in(recent)
    home = client.get('/dashboard').get_data(as_text=True)
    assert 'Ver tutoriales' in home
    assert 'Ayuda y tutoriales' in client.get('/settings').get_data(as_text=True)
    page = client.get(library + '?video=06-teams').get_data(as_text=True)
    assert 'Disponible en Flow Studio' in page and 'aria-current="page"' in page
    video = client.get(media, headers={'Range': 'bytes=0-4'})
    assert video.status_code == 206 and video.mimetype == 'video/mp4' and video.data == b'video'
    assert client.get(library + '/media/archivo/01-configurar-estudio').status_code == 404

    dismiss = library + '/ocultar-bienvenida'
    token = re.search(r'action="/settings/tutoriales/ocultar-bienvenida">\s*'
                      r'<input type="hidden" name="csrf_token" value="([^"]+)"', home)[1]
    assert client.post(dismiss, data={'csrf_token': token}).status_code == 303
    assert 'Ver tutoriales' not in client.get('/dashboard').get_data(as_text=True)
    assert client.get(library).status_code == 200

    sign_in(other)
    assert 'Ver tutoriales' in client.get('/dashboard').get_data(as_text=True)
    older = (datetime.now(timezone.utc) - timedelta(days=31)).isoformat()
    with contextlib.closing(saas._connect()) as connection:
        connection.execute('UPDATE flow_accounts SET created_at = ? WHERE tenant_id = ?', (older, other['tenant_id']))
    assert 'Ver tutoriales' not in client.get('/dashboard').get_data(as_text=True)
    assert 'Ayuda y tutoriales' in client.get('/settings').get_data(as_text=True)
