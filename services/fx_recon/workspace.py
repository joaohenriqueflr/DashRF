"""Serialize derived reconciliation state for the canvas without rounding stored values."""

from collections import defaultdict
from dataclasses import asdict
from datetime import date, datetime
import json
from zoneinfo import ZoneInfo

from .calculations import (EXCEPTIONS, LINK_EXCEPTIONS, SYSTEMS, assess_group, cambio_pnl,
                           components, iso_date, ugm_pnl_periods, warning)


MATCH_WINDOW_PADDING = 5
LOCAL_TZ = ZoneInfo("America/Sao_Paulo")


def trade_date_windows(selection):
    if not isinstance(selection, (list, tuple)) or len(selection) != 2:
        return {}
    first, last = (iso_date(day) for day in selection)
    if first is None or last is None:
        return {}
    start, end = sorted((first, last))
    padded = (date.fromordinal(max(date.min.toordinal(), start.toordinal() - MATCH_WINDOW_PADDING)),
              date.fromordinal(min(date.max.toordinal(), end.toordinal() + MATCH_WINDOW_PADDING)))
    return {"UGM": (start, end), "CAMBIO": padded, "MOR": padded}


def in_date_window(trade, windows):
    if not windows:
        return True
    lower, upper = windows[trade.system]
    begin = trade.begin_date
    return begin is not None and lower <= begin <= upper


def quantity(value):
    if value is None:
        return None
    return "0" if value.is_zero() else f"{value:+,f}"


def pnl(value):
    return f"{value:+,.2f}" if value is not None else None


def pnl_report(trades, as_of):
    scopes = ugm_pnl_periods(trades, as_of)
    return {
        "as_of": as_of.isoformat(),
        "scopes": [
            {"account": account, "currency": currency, "dly": pnl(values["dly"]), "mtd": pnl(values["mtd"])}
            for (account, currency), values in scopes.items()
        ],
    }


def rate(value):
    return format(value, "f") if value is not None else None


def format_figure(name, value):
    if value is None:
        return None
    if name == "pnl_difference":
        # Keep differences just over the tolerance visible even below one cent.
        whole, _, fraction = f"{value:,f}".partition(".")
        return f"{whole}.{fraction.rstrip('0').ljust(2, '0')}"
    if "quantity" in name or name == "cambio_difference":
        return quantity(value)
    return pnl(value)


def trade_view(trade):
    fields = {"quantity": quantity(trade.signed_quantity), "dt_begin": trade.raw.get("dt_begin"),
              "dt_settl": trade.raw.get("dt_settl")}
    if trade.system == "MOR":
        fields.update(fx_rate=rate(trade.fx_rate), book_date=trade.raw.get("book_date"))
    else:
        fields.update(gwm_rate=rate(trade.gwm_rate), ib_rate=rate(trade.ib_rate),
                      pnl=pnl(trade.provided_pnl if trade.system == "UGM" else cambio_pnl(trade)))
    if trade.system != "UGM":
        fields["reference_id"] = trade.reference
    return dict(key=trade.key, trade_id=trade.trade_id, system=trade.system, account=trade.account,
                currency=trade.currency_label,
                pair=trade.pair, direction=trade.side.title(),
                fields=json.loads(json.dumps(fields, default=str)),
                raw=json.loads(json.dumps(trade.raw.get("source_record", trade.raw), default=str)))


def build_workspace(trades, links, ambiguous, revision, demo, *, date_range=None):
    windows = trade_date_windows(date_range)
    as_of = windows["UGM"][1] if windows else datetime.now(LOCAL_TZ).date()
    roots = components(trades, links)
    groups = defaultdict(list)
    edges = defaultdict(list)
    visible = {}
    for key, trade in trades.items():
        groups[roots[key]].append(trade)
        if in_date_window(trade, windows):
            visible[key] = trade_view(trade)
    for link in links:
        edge = asdict(link)
        edge["warning"] = warning(trades[link.source], trades[link.target])
        edges[roots[link.source]].append((link, edge))

    summary = dict(ugm=0, reconciled=0, unmatched=0, quantity=0, exposure=0, pnl=0, settlement=0)
    group_views = []
    for root, members in groups.items():
        shown = [trade for trade in members if trade.key in visible]
        if not shown:
            continue
        group_links = edges[root]
        shown_links = [view for _, view in group_links if view["source"] in visible and view["target"] in visible]
        status, exceptions, figures = assess_group(members, [link for link, _ in group_links], ambiguous)
        n_ugm = sum(trade.system == "UGM" for trade in shown)
        unmatched = bool(set(exceptions) & LINK_EXCEPTIONS.keys())
        summary["ugm"] += n_ugm
        summary["reconciled"] += n_ugm if status == "reconciled" else 0
        summary["unmatched"] += len(shown) if unmatched else 0
        for metric, code in (("quantity", "CAMBIO_QUANTITY_BREAK"), ("exposure", "MOR_EXPOSURE_BREAK"),
                             ("pnl", "PNL_BREAK")):
            summary[metric] += code in exceptions
        summary["settlement"] += sum(bool(view["warning"]) for _, view in group_links)

        group_views.append({
            "id": root, "account": members[0].account, "status": status, "unmatched": unmatched,
            "exceptions": exceptions,
            "has_ugm": any(trade.system == "UGM" for trade in members),
            "hidden_trades": len(members) - len(shown),
            "link_count": len(group_links),
            "columns": {system: sorted((t.key for t in shown if t.system == system),
                                       key=lambda key: trades[key].trade_id) for system in SYSTEMS},
            "figures": {name: format_figure(name, value) for name, value in figures.items()},
            "links": shown_links,
        })
    group_views.sort(key=lambda group: (not group["account"], group["account"],
                                        not any(group["columns"]["UGM"]), group["id"]))
    return dict(revision=revision, demo=demo, trades=visible, groups=group_views,
                source_trade_count=len(trades),
                exceptions=EXCEPTIONS, summary=summary, pnl_report=pnl_report(trades.values(), as_of),
                date_windows={system: [day.isoformat() for day in dates] for system, dates in windows.items()})
