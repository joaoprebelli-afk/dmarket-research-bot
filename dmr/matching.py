"""Exact matching between a market offer and buy orders (targets).

A target's attributes (`floatPartValue`, `phase`, `paintSeed`) are either "any" or a required value.
A target matches an offer only if every required value equals the offer's value exactly. Any
attribute key we do not understand makes the target non-matching (we cannot prove it would fill).
"""
import re

FLOAT_PART_RE = re.compile(r"^FLOAT_PART_(FN|MW|FT|WW|BS)_(\d)$")
MATCH_KEYS = frozenset({"floatPartValue", "phase", "paintSeed"})
ANY = frozenset({None, "", "any"})


def normalize_float_part(raw: str | None) -> str | None:
    """Offer enum FLOAT_PART_FT_2 -> target value FT-2; unspecified/unknown -> None."""
    m = FLOAT_PART_RE.match(raw or "")
    return f"{m.group(1)}-{m.group(2)}" if m else None


def is_unrestricted(attrs: dict) -> bool:
    return all(k in MATCH_KEYS and v in ANY for k, v in (attrs or {}).items())


def bid_matches_offer(attrs: dict, offer) -> bool:
    for key, want in (attrs or {}).items():
        if key not in MATCH_KEYS:
            return False
        if want in ANY:
            continue
        want = str(want)
        if key == "floatPartValue":
            if offer.float_part is None or offer.float_part != want:
                return False
        elif key == "phase":
            if not offer.phase or offer.phase != want:
                return False
        elif key == "paintSeed":
            if offer.paint_seed is None or str(offer.paint_seed) != want:
                return False
    return True


def best_bid_for(offer, bids):
    """Highest-priced matching target with remaining amount, or None."""
    fits = [b for b in bids if b.title == offer.title and b.amount > 0 and bid_matches_offer(b.attrs, offer)]
    return max(fits, key=lambda b: b.price_cents, default=None)
