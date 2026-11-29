import json
import copy
import pytest
from html.parser import HTMLParser
from test_lead_package_availability import booking


@pytest.fixture(autouse=True)
def restore_warning_data(booking):
    crm = booking[0]
    snapshots = {table: copy.deepcopy(crm.store._read_raw(table))
                 for table in ('jobs', 'leads', 'calendar', 'pending_emails', 'mail_log')}
    yield
    for table, rows in snapshots.items(): crm.store._save(table, rows)


class WarningButtons(HTMLParser):
    def __init__(self):
        super().__init__(); self.buttons = []
    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        handler = attrs.get('onclick') or ''
        if tag == 'button' and handler.startswith(('openDateConflict(event, ', 'openLeadDateConflict(event, ')):
            args = handler.split('(event, ', 1)[1][:-1]
            self.buttons.append((attrs, json.loads('[' + args + ']')))


def test_job_warning_names_both_job_and_lead_and_links_to_them(booking):
    crm, client, lead, job, *_ = booking
    other = dict(job, id=job['id'] + '-civil', lead_id=job['lead_id'] + '-civil', nombre='Boda civil coincidente')
    crm.store.upsert('jobs', job); crm.store.upsert('jobs', other)
    parser = WarningButtons(); parser.feed(client.get('/jobs').get_data(as_text=True))
    attrs, (subject, items) = next(row for row in parser.buttons if row[1][0] == job['nombre'])
    assert attrs['type'] == 'button'
    assert {item['name'] for item in items} == {other['nombre'], lead['nombre']}
    assert {item['url'] for item in items} == {'/jobs/' + other['id'], '/leads/' + lead['id']}
    assert all(item['date'] == job['boda_date'] and item['date_label'] for item in items)
    assert all(item['date_label'] == crm._format_date_es(job['boda_date']) for item in items)
    crm.store.delete('jobs', other['id'])


def test_lead_warning_explains_block_and_links_to_calendar(booking):
    crm, client, lead, *_ = booking
    block = client.post('/api/calendar/events', json={'type':'block','date':'2027-05-15','title':'Descanso personal'}).json['event']
    parser = WarningButtons(); parser.feed(client.get('/leads').get_data(as_text=True))
    _, (_, items, _, _) = next(row for row in parser.buttons if row[1][0] == lead['nombre'])
    assert any(item['type'] == 'block' and item['name'] == 'Descanso personal' and item['url'] == '/calendar?year=2027&month=5' for item in items)
    crm.store.delete('calendar', block['id'])


def test_lead_date_warning_shares_peers_and_excludes_repeat_inquiries(booking):
    crm, client, lead, *_ = booking
    repeated = dict(lead, id=lead['id'] + '-repeat')
    other = dict(lead, id=lead['id'] + '-other', nombre='Otra pareja', email='other@example.invalid')
    crm.store.upsert('leads', repeated)
    crm.store.upsert('leads', other)
    html = client.get('/leads').get_data(as_text=True)
    parser = WarningButtons()
    parser.feed(html)
    _, (_, _, day, excluded) = next(row for row in parser.buttons
                                     if row[1][0] == lead['nombre'] and lead['id'] in row[1][3])
    peers, _ = json.JSONDecoder().raw_decode(html.split('var conflictPeers = ', 1)[1])
    assert set(excluded) == {lead['id'], repeated['id']}
    assert [item['url'] for key, item in peers[day].items() if key not in excluded] == ['/leads/' + other['id']]
