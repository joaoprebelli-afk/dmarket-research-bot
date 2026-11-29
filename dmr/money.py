"""Integer-cent money helpers. Money is never handled as float."""
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal, InvalidOperation


class MoneyError(ValueError):
    pass


def cents_from_str(value: str) -> int:
    """Parse an integer-cents string such as DMarket's "1599"."""
    s = str(value).strip()
    if not s.isdigit():
        raise MoneyError(f"not an integer cents string: {value!r}")
    return int(s)


def cents_from_dollars(value: str) -> int:
    """Parse a dollar string such as "15.99" into cents. Rejects floats-as-input ambiguity by requiring str."""
    if not isinstance(value, str):
        raise MoneyError("dollar amounts must be passed as strings")
    try:
        d = Decimal(value.strip())
    except InvalidOperation as e:
        raise MoneyError(f"invalid dollar amount: {value!r}") from e
    if not d.is_finite() or d < 0:
        raise MoneyError(f"invalid dollar amount: {value!r}")
    return int((d * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def fraction_of(cents: int, fraction: str | Decimal, *, round_up: bool = True) -> int:
    """cents * fraction, rounded up by default (conservative for fees)."""
    f = Decimal(str(fraction))
    if f < 0 or f > 1:
        raise MoneyError(f"fraction out of range: {fraction}")
    mode = ROUND_CEILING if round_up else ROUND_HALF_UP
    return int((Decimal(cents) * f).quantize(Decimal(1), rounding=mode))


def bps(part: int, whole: int) -> int:
    """part/whole in basis points, rounded half-up. whole must be > 0."""
    if whole <= 0:
        raise MoneyError("whole must be positive")
    return int((Decimal(part) * 10000 / Decimal(whole)).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def fmt(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    c = abs(cents)
    return f"{sign}${c // 100}.{c % 100:02d}"
