"""Redistribuye un abono ya registrado en un único plan activo de Flow.

Por defecto muestra el resultado. Con --aplicar ejecutar durante mantenimiento,
sin otro proceso escribiendo payments.json (el bloqueo del almacén es local).
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def reconcile(tenant, quote_id, apply=False, *, expected=None):
    import app as crm

    token = crm._workflow_tenant.set(tenant)
    try:
        with crm.store.locked_tables('payment_schedules', 'payments'):
            schedules = [s for s in crm.store.list('payment_schedules')
                         if s.get('origin') == quote_id and s.get('status') == crm.SCHEDULE_ACTIVE]
            if len(schedules) != 1:
                raise ValueError('No se encontró un único calendario activo para esa cuenta y cotización.')
            schedule = schedules[0]
            rows_by_id = {p['id']: p for p in crm.list_payments(tenant) if p.get('job_id') == schedule['job_id']
                          and p.get('quote_id') == quote_id and p.get('tipo') != 'team_payment'}
            rows = [rows_by_id.get(pid) for pid in schedule.get('payment_ids') or []]
            if (not rows or len(rows) != schedule['cuotas'] or any(not p for p in rows)
                    or len({p['id'] for p in rows}) != len(rows)
                    or any(p.get('status') == 'Cancelado' or p.get('original_amount') is None for p in rows)
                    or len({crm._currency_for(p) for p in rows}) != 1):
                raise ValueError('El calendario tiene cuotas incompletas o incompatibles.')
            total = round(sum(crm._row_original_amount(p) for p in rows), 2)
            paid = round(sum(crm._row_paid_amount(p) for p in rows), 2)
            due = round(sum(crm._row_saldo_vivo(p) for p in rows), 2)
            if total != schedule['total_plan'] or total != round(paid + due, 2):
                raise ValueError('Los importes del calendario no cuadran.')
            pending = [p for p in rows if crm._row_saldo_vivo(p) > 0]
            changed = []
            if len(pending) > 1 and crm._row_paid_amount(pending[0]) > 0:
                if expected is not None and rows != expected:
                    raise ValueError('Los registros cambiaron desde la revisión.')
                target = pending[0]
                day = target.get('paid_date') or target.get('fecha_pago')
                if not day or any(crm._row_paid_amount(p) for p in pending[1:]):
                    raise ValueError('La fecha o los abonos posteriores requieren revisión.')
                changed = crm._apply_installment_receipt(pending, 0, day)
                if apply:
                    crm.store.upsert_many('payments', changed)
            return {'total': total, 'pagado': paid, 'pendiente': due, 'cuotas': [
                (p.get('cuota'), p['status'], p['amount'], p.get('due_date')) for p in rows],
                'ajustes': len(changed)}
    finally:
        crm._workflow_tenant.reset(token)


def apply_requested_repair(data_dir):
    """Procesa una solicitud del operador antes de aceptar tráfico en el servicio."""
    path = Path(data_dir) / 'repartir-abono-pendiente.json'
    if path.is_file():
        request = json.loads(path.read_text())
        result = reconcile(request['cuenta'], request['cotizacion'], True, expected=request['antes'])
        path.replace(path.with_suffix('.aplicado.json'))
        print(f"Reparto de abono verificado: {result['ajustes']} cuotas ajustadas.", flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cuenta', required=True)
    parser.add_argument('--cotizacion', required=True)
    parser.add_argument('--aplicar', action='store_true')
    args = parser.parse_args()
    try:
        print(reconcile(args.cuenta, args.cotizacion, args.aplicar))
    except ValueError as exc:
        parser.exit(1, str(exc) + '\n')
