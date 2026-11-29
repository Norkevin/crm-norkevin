import pytest


@pytest.mark.parametrize('route', ['/dashboard', '/leads', '/clients', '/jobs'])
def test_mobile_shell_and_selected_tab_are_ready_before_first_paint(auth_client, route):
    html = auth_client.get(route).get_data(as_text=True)
    head = html[:html.index('</head>')]
    assert '/static/flow-shell.css?' in head
    assert '/static/mobile.css?' in head
    assert '/static/flow-design.css?' in head
    assert '/static/tailwind.css?' in head
    assert 'cdn.tailwindcss.com' not in html
    assert f'href="{route}" class="bottom-nav-item active" aria-current="page"' in html


def test_mobile_job_starts_on_requested_tab_without_blocking_on_notifications(auth_client, sample_business, monkeypatch):
    import app as crm
    calls = []
    monkeypatch.setattr(crm, '_build_recent_notifications', lambda *args, **kwargs: calls.append(args) or [])
    url = '/jobs/' + sample_business['job']['id']
    html = auth_client.get(url + '?tab=pagos').get_data(as_text=True)
    assert 'data-mobile-tab="pagos"' in html
    assert 'data-tab="pagos" aria-pressed="true"' in html
    assert 'data-defer-notifications' in html.split('<body', 1)[1].split('>', 1)[0]
    assert not calls
    assert auth_client.get('/api/notifications/recent?limit=5').status_code == 200
    assert len(calls) == 1
