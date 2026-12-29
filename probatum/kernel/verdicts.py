"""A judge that answers twice for one item gets its least favourable answer."""


def worst_by_key(rows, key, order):
    """``order`` lists verdicts from worst to best; ``rows`` are (mapping or model)."""
    get = lambda row, name: row[name] if isinstance(row, dict) else getattr(row, name)
    kept = {}
    for row in rows:
        k = get(row, key)
        if k not in kept or order.index(get(row, "verdict")) < order.index(get(kept[k], "verdict")):
            kept[k] = row
    return kept


CRITERION_ORDER = ("NOT_MET", "UNCLEAR", "MET")
SUPPORT_ORDER = ("NOT_SUPPORTED", "INSUFFICIENT", "SUPPORTED")
