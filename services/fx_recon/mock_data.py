"""Deterministic examples consumed through the same source interface as future adapters."""

from decimal import Decimal

from .calculations import Trade, cambio_pnl


def _source_trade(system, trade_id, account, direction, quantity, pair="USD/BRL", **extra):
    return dict(system=system, trade_id=trade_id, account=account, direction=direction,
                pair=pair, quantity=str(quantity), dt_begin="2026-12-09", dt_settl="2026-12-11", **extra)


def _ugm(label, account, quantity, pnl, direction="BUY", pair="USD/BRL"):
    return _source_trade("UGM", f"UG-{label}", account, direction, quantity, pair,
                         pnl=str(pnl), gwm_rate="5.4250", ib_rate="5.4225")


def _family(label, account, quantity, direction="SELL", gwm="5.4250", ib="5.4225", pair="USD/BRL"):
    ref = f"BR-{label}"
    opposite = "BUY" if direction == "SELL" else "SELL"
    cambio = _source_trade("CAMBIO", f"CX-{label}", account, direction, quantity, pair,
                           gwm_rate=gwm, ib_rate=ib, reference_id=ref)
    gwm_leg = _source_trade("MOR", f"MO-{label}-1", account, direction, quantity, pair,
                            fx_rate=gwm, reference_id=ref, book_date="2026-12-09")
    ib_leg = _source_trade("MOR", f"MO-{label}-2", account, opposite, quantity, pair,
                           fx_rate=ib, reference_id=ref, book_date="2026-12-10")
    return cambio, gwm_leg, ib_leg


def _dataset():
    rows, decisions = [], []

    def save(group, *families, manual=True, mor="confirmed"):
        rows.append(group)
        for cambio, *legs in families:
            rows.extend([cambio, *legs])
            if manual:
                decisions.append((group, cambio, "manual", "confirmed"))
            if mor:
                decisions.extend((cambio, leg, "automatic", mor) for leg in legs)

    one = _family("24081", "710482", "1000000")
    save(_ugm("81034", "710482", "1000000", "2500.00"), one)

    first = _family("24082", "710482", "600000", "BUY", "5.4260", "5.4230")
    second = _family("24087", "710482", "400000", "BUY", "5.4250", "5.4225")
    expected = sum(cambio_pnl(Trade.from_source(item[0])) for item in (first, second))
    save(_ugm("81039", "710482", "1000000", expected, "SELL"), first, second)

    suggested = _family("24101", "710402", "725000", "SELL", "5.4503", "5.4478", "EUR/BRL")
    save(_ugm("81042", "710402", "725000", "1812.50", pair="EUR/BRL"), suggested, manual=False, mor=None)
    rows.extend([_ugm("81045", "710402", "125000", "312.50"),
                 _source_trade("CAMBIO", "CX-24103", "710402", "SELL", "125000",
                               gwm_rate="5.4250", ib_rate="5.4225"),
                 _source_trade("MOR", "MO-4106", "", "BUY", "125000", fx_rate="5.4225",
                               book_date="2026-12-11")])

    quantity_break = _family("24112", "710760", "490000")
    save(_ugm("81060", "710760", "500000", "1225.00"), quantity_break)

    exposure_break = _family("24115", "710760", "900000")
    exposure_break[2]["quantity"] = "875000"
    save(_ugm("81063", "710760", "900000", "2250.00"), exposure_break)
    rows.append(_source_trade("MOR", "MO-24115-A", "710760", "BUY", "25000",
                              fx_rate="5.4225", book_date="2026-12-11"))

    pnl_break = _family("24132", "710891", "320000")
    save(_ugm("81071", "710891", "320000", "803.01"), pnl_break)

    boundary = _family("24136", "710891", "800000")
    boundary[2]["dt_settl"] = "2026-12-14"
    save(_ugm("81075", "710891", "800000", Decimal("1998.00")), boundary)

    rejected = _family("24150", "711028", "250000")
    save(_ugm("81099", "711028", "250000", "625.00"), rejected, mor="rejected")

    ambiguous = _family("24151", "711028", "450000")
    save(_ugm("81105", "711028", "450000", "1125.00"), ambiguous, manual=False, mor=None)
    rows.append(dict(ambiguous[0], trade_id="CX-24154"))
    return rows, decisions


def load_trades():
    return _dataset()[0]


def seed_connections():
    return [(Trade.from_source(left).key, Trade.from_source(right).key, method, status)
            for left, right, method, status in _dataset()[1]]
