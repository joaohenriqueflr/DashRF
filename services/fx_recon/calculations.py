"""Source trade normalization, matching rules and Decimal reconciliation."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation, localcontext
import json
import re


SYSTEMS = ("UGM", "CAMBIO", "MOR")
ACTIVE = ("suggested", "confirmed")
LINK_EXCEPTIONS = {
    "MISSING_UGM_LINK": "Missing UGM link",
    "MISSING_CAMBIO_LINK": "Missing Câmbio link",
    "MISSING_MOR_LINK": "Missing MOR link",
    "UNCONFIRMED_LINK": "Unconfirmed link",
}
EXCEPTIONS = {
    **LINK_EXCEPTIONS,
    "CAMBIO_QUANTITY_BREAK": "Câmbio quantity break",
    "MOR_EXPOSURE_BREAK": "MOR exposure break",
    "PNL_BREAK": "PnL break",
    "SETTLEMENT_DATE_MISMATCH": "Settlement date mismatch",
    "AMBIGUOUS_REFERENCE_ID": "Ambiguous reference ID",
    "MISSING_REQUIRED_DATA": "Missing required data",
    "UNSUPPORTED_CURRENCY_CONVENTION": "Unsupported currency convention",
}
ZERO = Decimal("0")
PNL_TOLERANCE = Decimal("2.00")


def decimal(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def iso_date(value):
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def source_text(value):
    return "" if value is None else str(value).strip()


@dataclass(frozen=True)
class Trade:
    system: str
    trade_id: str
    account: str
    pair: str
    side: str
    original_quantity: Decimal | None
    gwm_rate: Decimal | None
    ib_rate: Decimal | None
    fx_rate: Decimal | None
    provided_pnl: Decimal | None
    settlement: date | None
    reference: str
    raw: dict

    @classmethod
    def from_source(cls, row):
        system = row["system"]
        trade_id = source_text(row["trade_id"])
        if system not in SYSTEMS or not trade_id:
            raise ValueError("A source trade requires a known system and trade ID.")
        return cls(system, trade_id, source_text(row.get("account")),
                   source_text(row.get("pair")).upper().replace(" ", ""),
                   source_text(row.get("direction")).upper(),
                   decimal(row.get("quantity")), decimal(row.get("gwm_rate")),
                   decimal(row.get("ib_rate")), decimal(row.get("fx_rate")),
                   decimal(row.get("pnl")), iso_date(row.get("dt_settl")),
                   source_text(row.get("reference_id")), row)

    @property
    def key(self):
        return json.dumps([self.system, self.ledger_id], separators=(",", ":"))

    @property
    def ledger_id(self):
        # Separate live IDs from old demo IDs while retaining the demo audit history.
        table = self.raw.get("source_table")
        return f"{table}:{self.trade_id}" if table else self.trade_id

    @property
    def currency(self):
        # The supplied pair and any declared rate convention must agree.
        convention = source_text(self.raw.get("rate_convention")).upper()
        if convention and convention != "BRL_PER_FOREIGN":
            return None
        currency = re.fullmatch(r"([A-Z]{3})/BRL", self.pair)
        return currency[1] if currency and currency[1] != "BRL" else None

    @property
    def currency_label(self):
        return self.currency or self.pair.partition("/")[0]

    @property
    def begin_date(self):
        return iso_date(source_text(self.raw.get("dt_begin")))

    @property
    def signed_quantity(self):
        if self.original_quantity is None:
            return None
        if self.side == "BUY":
            return self.original_quantity.copy_abs()
        if self.side == "SELL":
            return self.original_quantity.copy_abs().copy_negate()
        return None

    @property
    def missing_required(self):
        return (not self.account or not self.pair or self.signed_quantity is None
                or (self.system == "UGM" and self.provided_pnl is None)
                or (self.system == "CAMBIO" and not positive_rates(self.gwm_rate, self.ib_rate))
                or (self.system == "MOR" and not positive_rates(self.fx_rate)))


def positive_rates(*rates):
    return all(rate is not None and rate > ZERO for rate in rates)


def precision(trades):
    values = [value for trade in trades for value in
              (trade.signed_quantity, trade.gwm_rate, trade.ib_rate, trade.fx_rate, trade.provided_pnl)
              if value is not None]
    if not values:
        return 28
    # Cover the full significant range of two multiplied operands and all additions.
    integer = max(0, *(value.adjusted() + 1 for value in values))
    fractional = max(0, *(-value.as_tuple().exponent for value in values))
    return max(28, 2 * (integer + fractional) + len(str(len(values))) + 4)


def cambio_pnl(trade):
    quantity = trade.signed_quantity
    if not trade.currency or quantity is None or not positive_rates(trade.gwm_rate, trade.ib_rate):
        return None
    with localcontext() as context:
        context.prec = precision([trade])
        return quantity * (trade.ib_rate - trade.gwm_rate)


@dataclass(frozen=True)
class Link:
    id: str | int
    source: str
    target: str
    method: str
    status: str
    reference: str = ""
    version: int = 0

    @property
    def pair(self):
        return self.source, self.target


def components(trades, links):
    neighbors = defaultdict(list)
    for link in links:
        if link.status in ACTIVE and link.source in trades and link.target in trades:
            neighbors[link.source].append(link.target)
            neighbors[link.target].append(link.source)
    groups = {}
    for root in sorted(trades):
        if root in groups:
            continue
        queued = [root]
        groups[root] = root
        for key in queued:
            for other in neighbors[key]:
                if other not in groups:
                    groups[other] = root
                    queued.append(other)
    return groups


def ordered_pair(trades, first, second):
    if not isinstance(first, str) or not isinstance(second, str) or first not in trades or second not in trades:
        raise ValueError("The trade is no longer available.")
    return tuple(sorted((first, second), key=lambda key: SYSTEMS.index(trades[key].system)))


def pair_error(left, right):
    if not left.account or not right.account:
        return "Resolve the client account before linking."
    if left.account != right.account:
        return "Trades must belong to the same account."
    if left.system == right.system:
        return "Choose a trade in an adjacent column."
    if abs(SYSTEMS.index(left.system) - SYSTEMS.index(right.system)) != 1:
        return "UGM and MOR must connect through Câmbio."
    if left.pair and right.pair and left.pair != right.pair:
        return "Trades must use the same currency pair."
    return None


def validate_link(trades, links, pair, *, existing_id=None):
    left, right = (trades[key] for key in pair)
    error = pair_error(left, right)
    if error:
        raise ValueError(error)
    active = [link for link in links if link.status in ACTIVE and link.id != existing_id]
    if any(link.pair == pair for link in active):
        raise ValueError("These trades are already connected. Use the line to review the link.")
    groups = components(trades, active)
    roots = {groups[key] for key in pair}
    if sum(trade.system == "UGM" and groups[key] in roots for key, trade in trades.items()) > 1:
        raise ValueError("A reconciliation can contain only one UGM trade.")


def warning(left, right):
    if left.settlement is not None and right.settlement is not None and left.settlement != right.settlement:
        return {"source_date": left.settlement.isoformat(), "target_date": right.settlement.isoformat(),
                "days": abs((left.settlement - right.settlement).days)}
    return None


def reference_suggestions(trades, links, blocked=()):
    """Propose only unambiguous shared IDs within known accounts and currency pairs."""
    by_reference = defaultdict(lambda: defaultdict(list))
    unresolved = defaultdict(list)
    for key, trade in trades.items():
        if trade.system not in ("CAMBIO", "MOR") or not trade.reference:
            continue
        if not trade.account:
            unresolved[trade.reference].append(key)
        else:
            by_reference[(trade.account, trade.reference)][trade.system].append(key)
    confirmed_by_mor = defaultdict(list)
    for link in links:
        if link.status == "confirmed" and link.target in trades and trades[link.target].system == "MOR":
            confirmed_by_mor[link.target].append(link)
    proposals, ambiguous = {}, set()
    for (_, reference), sides in by_reference.items():
        cambios, mors = sides["CAMBIO"], sides["MOR"]
        if not cambios:
            continue
        unknown = unresolved.get(reference, [])
        if unknown:
            ambiguous.update((*cambios, *unknown))
        for mor in mors:
            candidates = [cambio for cambio in cambios if (cambio, mor) not in blocked]
            if not candidates:
                continue
            confirmed = confirmed_by_mor[mor]
            if any(link.source in candidates or link.method == "manual" for link in confirmed):
                continue
            if confirmed or len(candidates) != 1 or pair_error(trades[candidates[0]], trades[mor]):
                ambiguous.update((mor, *candidates, *(link.source for link in confirmed)))
                continue
            proposals[(candidates[0], mor)] = reference
    return proposals, ambiguous


def sum_known(values):
    values = list(values)
    return sum(values, ZERO) if values and all(value is not None for value in values) else None


def ugm_pnl_periods(trades, as_of):
    """Summarize source PnL by trade date, with account and currency subtotals."""
    month_start = as_of.replace(day=1)
    scopes = defaultdict(list)
    for trade in trades:
        if trade.system != "UGM":
            continue
        begin = trade.begin_date
        if begin is None or not month_start <= begin <= as_of:
            continue
        currency = trade.currency_label
        for scope in ((None, None), (trade.account, None), (None, currency), (trade.account, currency)):
            scopes[scope].append((trade, begin))
    totals = {}
    for scope, entries in scopes.items():
        with localcontext() as context:
            context.prec = precision([trade for trade, _ in entries])
            daily = [trade.provided_pnl for trade, begin in entries if begin == as_of]
            totals[scope] = {
                "dly": sum_known(daily) if daily else ZERO,
                "mtd": sum_known(trade.provided_pnl for trade, _ in entries),
            }
    return totals


def group_financials(ugm, cambios, mors, same_currency):
    with localcontext() as context:
        context.prec = precision([*ugm, *cambios, *mors])
        ugm_quantity = ugm[0].signed_quantity if ugm else None
        ugm_pnl = ugm[0].provided_pnl if ugm else None
        cambio_quantity = sum_known(trade.signed_quantity for trade in cambios) if same_currency else None
        cambio_result = sum_known(cambio_pnl(trade) for trade in cambios) if same_currency else None
        mor_quantity = sum_known(trade.signed_quantity for trade in mors) if same_currency else None
        mor_cash = sum_known(
            -trade.signed_quantity * trade.fx_rate
            if trade.signed_quantity is not None and positive_rates(trade.fx_rate) else None
            for trade in mors
        ) if same_currency else None
        mor_pnl = mor_cash if mor_quantity == ZERO else None
        values = [ugm_pnl, cambio_result, mor_pnl]
        difference = max(values) - min(values) if all(value is not None for value in values) else None
        quantity_difference = (ugm_quantity + cambio_quantity
                               if ugm_quantity is not None and cambio_quantity is not None else None)
        return dict(ugm_quantity=ugm_quantity, ugm_pnl=ugm_pnl, cambio_quantity=cambio_quantity,
                    cambio_pnl=cambio_result, cambio_difference=quantity_difference,
                    mor_quantity=mor_quantity, mor_cash=mor_cash, mor_pnl=mor_pnl, pnl_difference=difference)


def assess_group(members, links, ambiguous):
    ugm, cambios, mors = ([trade for trade in members if trade.system == system] for system in SYSTEMS)
    confirmed_to = defaultdict(set)
    for link in links:
        if link.status == "confirmed":
            confirmed_to[link.source].add(link.target)
            confirmed_to[link.target].add(link.source)
    ugm_keys = {trade.key for trade in ugm}
    cambio_keys = {trade.key for trade in cambios}
    mor_keys = {trade.key for trade in mors}
    same_currency = None not in {trade.currency for trade in members} and len({trade.currency for trade in members}) == 1
    figures = group_financials(ugm, cambios, mors, same_currency)
    flags = {
        "MISSING_UGM_LINK": len(ugm) != 1 or any(not (confirmed_to[key] & ugm_keys) for key in cambio_keys),
        "MISSING_CAMBIO_LINK": (not cambios or any(not (confirmed_to[key] & cambio_keys) for key in ugm_keys | mor_keys)),
        "MISSING_MOR_LINK": not mors or any(not (confirmed_to[key] & mor_keys) for key in cambio_keys),
        "UNCONFIRMED_LINK": any(link.status == "suggested" for link in links),
        "CAMBIO_QUANTITY_BREAK": figures["cambio_difference"] not in (None, ZERO),
        "MOR_EXPOSURE_BREAK": bool(cambios) and figures["mor_quantity"] not in (None, ZERO),
        "PNL_BREAK": figures["pnl_difference"] is not None and figures["pnl_difference"] > PNL_TOLERANCE,
        "AMBIGUOUS_REFERENCE_ID": any(trade.key in ambiguous for trade in members),
        "MISSING_REQUIRED_DATA": any(trade.missing_required for trade in members),
        "UNSUPPORTED_CURRENCY_CONVENTION": (any(trade.pair and not trade.currency for trade in members)
                                            or len({trade.currency for trade in members if trade.currency}) > 1),
    }
    lookup = {trade.key: trade for trade in members}
    flags["SETTLEMENT_DATE_MISMATCH"] = any(warning(lookup[link.source], lookup[link.target]) for link in links)
    exceptions = [code for code in EXCEPTIONS if flags[code]]
    blockers = set(exceptions) - {"SETTLEMENT_DATE_MISMATCH"}
    status = ("reconciled" if not blockers else "exception" if blockers - LINK_EXCEPTIONS.keys() else "unmatched")
    return status, exceptions, figures
