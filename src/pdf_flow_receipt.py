"""Printable copy of the Flow subscription receipt."""
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from textwrap import wrap

from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A5
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

from .pdf_document_system import card, regla

STATIC = Path(__file__).resolve().parents[1] / 'static'
INK = HexColor('#172B4D')
MUTED = HexColor('#596A80')


@lru_cache(maxsize=1)
def _register_receipt_fonts():
    for weight in ('Regular', 'Bold'):
        font = f'Manrope-{weight}'
        pdfmetrics.registerFont(TTFont(f'Receipt-{weight}', str(STATIC / 'fonts' / f'{font}.ttf')))


def render_flow_receipt_pdf(document):
    _register_receipt_fonts()
    stream = BytesIO()
    pdf = Canvas(stream, pagesize=A5)
    pdf.setTitle(document['title'])
    pdf.setAuthor('Flow CRM')
    width, height = A5
    left = 15 * mm
    right = width - left

    def text(x, y, value, size, *, weight='Regular', color=INK):
        pdf.setFillColor(color)
        pdf.setFont(f'Receipt-{weight}', size)
        pdf.drawString(x, y, value)

    y = height - left
    card(pdf, left, y - 49, right - left, 49, fondo=HexColor('#142536'), borde=None, radio=8)
    pdf.drawImage(str(STATIC / 'logo-flow-crm-dark.png'), left + 15, y - 36,
                  width=116, height=23.25, mask='auto')

    y -= 86
    text(left, y, document['title'], 21, weight='Bold')
    y -= 83
    tint = '#EFF5FF' if document['is_demo'] else '#EAF8F0'
    card(pdf, left, y, right - left, 67, fondo=HexColor(tint), borde=None, radio=8)
    text(left + 14, y + 46, document['status'], 10, weight='Bold')
    amount = document['amount']
    amount_size = min(25, (right - left - 28) / pdfmetrics.stringWidth(amount, 'Receipt-Bold', 1))
    text(left + 14, y + 13, amount, amount_size, weight='Bold')

    for label, value in (('Suscripción', document['plan']),
                         (document['date_label'], document['payment_date']),
                         ('Número de recibo', document['number'])):
        y -= 28
        text(left, y, label, 9, color=MUTED)
        for line in wrap(value, width=34, break_on_hyphens=False):
            y -= 16
            text(left, y, line, 11, weight='Bold')
        y -= 11
        regla(pdf, left, y, right)

    pdf.showPage()
    pdf.save()
    return stream.getvalue()
