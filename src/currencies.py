"""Currencies for client documents and workspace reporting."""
from decimal import Decimal, InvalidOperation
from functools import lru_cache

from babel.core import get_global
from babel.numbers import get_currency_name, get_territory_currencies

DEFAULT = 'GTQ'
SECONDARY = 'USD'


@lru_cache(maxsize=1)
def options():
    codes = {code for territory in get_global('territory_currencies')
             for code in get_territory_currencies(territory)}
    names = {code: get_currency_name(code, locale='es').capitalize() for code in codes}
    return dict(sorted(names.items(), key=lambda item: item[1]))


def code(value):
    normalized = value.strip().upper() if isinstance(value, str) else ''
    return normalized if normalized in options() else None


def prefix(currency):
    return {'GTQ': 'Q', 'USD': 'US$'}.get(currency, f'{currency} ')


def rate(value):
    try:
        result = Decimal(str(value))
        if result.is_finite() and Decimal('0.00000001') <= result <= Decimal('1000000000'):
            return result
    except (InvalidOperation, ValueError):
        pass
    return None


class WorkspaceCurrency:
    def __init__(self, company, fallback=DEFAULT):
        self.primary = code(company.get('currency')) or code(fallback) or DEFAULT
        self.legacy = code(company.get('legacy_currency')) or self.primary
        self.usd_rates = company.get('usd_rates') or {}
        self.missing = set()

    def record(self, document):
        return code(document.get('currency')) or self.legacy

    def converted(self, currency, amount):
        if currency == self.primary:
            return amount
        if not amount:
            return 0
        source_rate = Decimal(1) if currency == SECONDARY else rate(self.usd_rates.get(currency))
        target_rate = Decimal(1) if self.primary == SECONDARY else rate(self.usd_rates.get(self.primary))
        if source_rate is None or target_rate is None:
            self.missing.add(currency)
            return 0
        return float(Decimal(str(amount)) / source_rate * target_rate)
