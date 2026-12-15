"""Execution modal and read-only renderers for the RFQ and final structure."""

from datetime import date, datetime, timezone

import dash_ag_grid as dag
import dash_mantine_components as dmc
from dash import dcc, html
from dash_iconify import DashIconify

from services.derivatives_rfq_state import LOCAL_TZ
from services.derivatives_solves import active_solve_legs, linked_final_fields, solve_characteristics, solve_member_labels

from .calculations import decimal_value, leg_fields, pricing_basis
from .grids import FIELD_LABELS, display_number, premium
from .workflow import (ACCOUNT_TYPE_LABELS, EVENT_LABELS, LEGACY_EVENT_LABELS, RETURN_EVENT, STATES, STEP_ROLES,
                       allocation_event_values)

STEP_NAMES = ("Accounts", "Delta", "Structure", "Cross", "Summary")
TITLES = tuple(f"{name} — {role}" for name, role in zip(STEP_NAMES, STEP_ROLES)) + ("Execution Summary",)
SUBTITLES = ("Define allocation sizes and delta execution instructions.", "Register the executed delta quantity and average price for each account.",
             "Review and confirm the final nominal terms of each allocation.", "Define the final client premium for the entire strategy.",
             "Consolidated execution results and confirmed final terms.")
ACTIONS = ("Confirm Instructions →", "Confirm Delta →", "Send to APS for Cross →", "Confirm Cross ✓")
HIDDEN = {"display": "none"}


def button(label, identifier, primary=False, *, disabled=False):
    return html.Button(label, id=f"ex-{identifier}", type="button", n_clicks=0,
                       disabled=disabled,
                       className="rfq-primary-btn" if primary else "rfq-secondary-btn")


def copy(identifier, label):
    return html.Label([dcc.Clipboard(id=f"ex-{identifier}", title=label, className="ex-copy-icon"), html.Span(label, id=f"ex-{identifier}-label")],
                      className="ex-copy")


def layout():
    return html.Div([
        dcc.Store(id="ex-context"),
        dcc.Store(id="ex-rendered"),
        dcc.Store(id="ex-header-rendered"),
        dcc.Store(id="ex-best-quote"),
        dcc.Store(id="ex-note-context"),
        dcc.Store(id="ex-confirm-request"),
        dcc.Store(id="ex-invalid-edit"),
        dcc.Store(id="ex-focus-request"),
        dcc.Store(id="ex-focused-draft"),
        dcc.Store(id="ex-poll"),
        dcc.Store(id="ex-revision"),
        dcc.Store(id="ex-grid-statuses"),
        dcc.Store(id="ex-final-draft"),
        dcc.Interval(id="ex-interval", interval=4000),
        dmc.Modal(id="ex-modal", title=html.Span(["RFQ Execution", html.Span(id="ex-status-card")], className="ex-modal-title"),
                  opened=False, size="60vw", centered=True, zIndex=2010,
                  keepMounted=True, classNames={"content": "ex-modal", "header": "ex-modal-header", "body": "ex-modal-body"},
                  children=[
            html.Div(id="ex-identity", className="ex-identity"),
            html.Div([
                    html.Details([html.Summary(["Original RFQ", html.Small(id="ex-original-collapsed", className="ex-collapsed-summary")]), html.Div([
                        html.Div(id="ex-original"),
                    ], className="ex-snapshot-body")], className="ex-original ex-details", open=True),
                    html.Details([html.Summary(["Selected MM", html.Small(id="ex-quote-collapsed", className="ex-collapsed-summary")]),
                                  html.Div(id="ex-quote", className="ex-snapshot-body")],
                                 className="ex-quote ex-details", open=True),
            ], className="ex-header-cards"),
            dmc.Tabs([
                dmc.TabsList([dmc.TabsTab(id=f"ex-tab-{step}", value=str(step)) for step in range(5)], grow=True),
            ], id="ex-step", value="0", className="ex-stepper"),
            html.Section([
                html.Div([html.Div([html.H4(id="ex-step-title"), html.Small(id="ex-step-subtitle")]),
                          html.Span(id="ex-step-badge", className="ex-step-badge"),
                          html.Div(button([DashIconify(icon="tabler:plus", width=14), "Add Account"], "add", True),
                                   id="ex-add-wrap")], className="ex-line"),
                html.Div(id="ex-kpis", className="ex-kpis"),
                html.Div(id="ex-discrepancy", className="ex-discrepancy"),
                html.Div([
                    html.Div([
                        copy("copy-grid", "Copy Summary"),
                        html.Button([DashIconify(icon="tabler:copy", width=15), "Copy Summary"], disabled=True,
                                    type="button", className="rfq-secondary-btn ex-copy-empty"),
                    ], id="ex-copy-wrap", className="ex-summary-copy", **{"data-empty": "true"}),
                ], id="ex-summary-toolbar", className="ex-line ex-summary-toolbar", style=HIDDEN),
                html.Div([html.Span(id="ex-delta-pending"), button("Fill empty quantities", "fill-delta")],
                         id="ex-delta-toolbar", className="ex-delta-toolbar", style=HIDDEN),
                html.Div(id="ex-linked-info", className="ex-inline-info", role="status"),
                html.Div(id="ex-pending-info", className="ex-quote-warning", role="status"),
                dag.AgGrid(id="ex-grid", className="ag-theme-alpine ex-grid", getRowId="params.data.id",
                           defaultColDef={"resizable": False, "sortable": False, "filter": False,
                                          "suppressMovable": True, "suppressHeaderMenuButton": True},
                           eventListeners={"cellEditingStarted": ["setEventData(executionActiveEditor(params))"],
                                           "cellEditingStopped": ["setEventData(null)"]},
                           style={"height": "clamp(248px, 34vh, 420px)", "width": "100%"}),
                html.Div([
                    html.Span(id="ex-empty-icon", **{"aria-hidden": "true"}),
                    html.Strong(id="ex-empty-title"), html.P(id="ex-empty-message"),
                    button("+ Add first account", "add-first"),
                ], id="ex-empty", className="ex-empty", style=HIDDEN, **{"data-stage": "0"}),
                html.P(id="ex-grid-guidance", className="ex-grid-guidance"),
                html.Div([
                    html.Div(id="ex-saved-notes", className="ex-saved-notes"),
                    html.Div([html.Label("Add notes (optional)", id="ex-note-label", htmlFor="ex-note"),
                              dcc.Textarea(id="ex-note", rows=2, maxLength=2000, disabled=True)],
                             id="ex-note-wrap", className="ex-confirm-note"),
                ], className="ex-notes-box"),
                html.Div([
                    button("Confirm", "confirm", True, disabled=True),
                ], id="ex-action", className="ex-action"),
                html.Div(id="ex-feedback", role="status", className="ex-feedback"),
                html.Section([
                    html.Div([html.H3("Final Strategy Terms"),
                              html.Div(dmc.SegmentedControl(id="ex-detail-select", data=[], size="xs", disabled=True,
                                                            **{"aria-label": "Account"}),
                                       className="ex-detail-accounts")], className="ex-line"),
                    html.Div(id="ex-detail"),
                    html.Div(copy("copy-final", "Copy Final Terms"), id="ex-copy-final-wrap", style=HIDDEN),
                ], id="ex-detail-wrap", className="ex-final", style=HIDDEN),
                html.Aside(id="ex-revenue", className="ex-revenue", **{"aria-label": "Internal revenue"}),
            ], className="ex-workspace", id="ex-workspace", style=HIDDEN),
            html.Footer([
                html.Section([html.H3("Execution history"), html.Div(id="ex-history")], className="ex-audit"),
            ], className="ex-footer"),
        ]),
    ])


def stat(label, value, cls=""):
    return html.Div([html.Small(label), html.Strong(value, className=cls)], className="ex-stat")


def empty_state(step, can_add):
    icon, title, message = (
        ("users", "No allocations yet", "Add an account to begin the execution workflow." if can_add
         else "A valid Best quote from UGM is required."),
        ("chart-bar-popular", "No accounts available for delta", "Confirm account instructions in Step 1 first."),
        ("stack-2", "No final terms to confirm", "Complete delta execution for at least one account."),
        ("arrows-exchange", "No accounts available for cross", "Confirm the final strategy terms first."),
        ("clipboard-list", "No allocations to display", "Execution results will appear here as accounts progress."),
    )[step]
    return DashIconify(icon=f"tabler:{icon}", width=25), title, message


def named_value(label, value):
    return html.Div([html.Dt(label), html.Dd(value or "—")])


def step_label(index, allocations):
    total = len(allocations)
    complete = sum(STATES.index(row["state"]) > min(index, 3) for row in allocations)
    return html.Span([
        html.Span([html.Span(className="ex-step-indicator", **{"aria-hidden": "true"}),
                   html.Strong(f"{index + 1}. {STEP_NAMES[index]}")], className="ex-step-caption"),
        html.Small(STEP_ROLES[index] if index < 4 else "Overview", className="ex-step-owner"),
        html.Small(f"{complete}/{total}", className="ex-step-count",
                   **{"aria-label": f"{complete} of {total} allocations completed"}),
    ], className="ex-step-label", **{"data-complete": str(bool(total and complete == total)).lower()})


def quote_card(data, quote):
    strategy = data["original"]["strategy"]
    value = f"{decimal_value(quote['value']):.4f}" if quote["value"] is not None else "—"
    if quote["value"] is not None:
        value += "%" if quote["unit"] == "Percentage" else ""
        if quote["side"]:
            value += " " + quote["side"]
    extra = []
    if quote["kind"] != "Premium":
        extra.append(named_value("Target premium", target_premium(strategy)))
    if quote.get("pending_terms"):
        extra.append(named_value("Leg terms to reconfirm", str(len(quote["pending_terms"]))))
    text = (quote.get("source") or {}).get("text")
    original = data["original"]
    requested = (display_number(original["qty"], 0) + " shares") if original["qty"] is not None else ("R$ " + display_number(original["volume"], 2))
    reference_label = "Reference"
    if (quote.get("source") or {}).get("terms", {}).get("reference"):
        reference_label = "Quote reference"
    elif not data["id"] or strategy.get("reference") is not None and display_number(strategy["reference"]) == display_number(quote["reference"]):
        reference_label = "RFQ reference"
    if quote["kind"] != "Premium":
        extra.append(named_value("Solved terms", {"Fixed": "Fixed at quote", "Linked": "Linked to Delta Avg. Price",
                                                  "Pending": "Pending UGM confirmation"}.get(
                                                      pricing_basis(quote, "solve_treatment", "Fixed" if quote["unit"] == "Nominal" else "Linked"))))
    if strategy["unit"] == "Percentage":
        basis_labels = {"Fixed": "Fixed at quote", "Linked": "Linked to Delta Avg. Price", "Pending": "Pending UGM confirmation"}
        if quote.get("percentage_basis"):
            extra.append(named_value("Original % terms", basis_labels[pricing_basis(quote, "percentage_basis")]))
        if quote["kind"] != "Premium" and not strategy["zero"] and quote.get("target_premium_basis"):
            extra.append(named_value("Target premium basis", basis_labels[pricing_basis(quote, "target_premium_basis")]))
    return [
        html.H3(quote["maker"]),
        html.Small("Accepted Premium" if quote["kind"] == "Premium" else f"Quoted {quote['kind']}"),
        html.Div(value, className="ex-quote-value", title=text),
        html.Dl([
            named_value("Delta", f"{decimal_value(quote['delta_pct']):+f}%"),
            named_value(reference_label, f"{decimal_value(quote['reference']):,.2f}" if quote["reference"] is not None else "—"),
            named_value("Quoted size", f"{decimal_value(quote['size']):,.0f}" if quote["size"] is not None else "—"),
            named_value("RFQ size", requested),
            *extra,
        ], className="ex-quote-stats"),
        html.P("Without a reference price, UGM must confirm the final premium in Structure.",
               className="ex-quote-warning") if quote["kind"] == "Premium" and quote["reference"] is None
        and (quote["unit"] == "Percentage" or decimal_value(quote["delta_pct"]) != 0) else None,
    ]


def best_quote_card(quote, problem):
    if quote is None:
        return html.P("Waiting for UGM to mark a market-maker quote as Best.", className="ex-muted")
    return [
        html.Small("Best quote · Selected by UGM"),
        html.H3(quote["maker"]),
        html.Small(quote["text"], className="ex-source-text"),
        html.P(problem, className="ex-quote-warning", role="status"),
    ]


def target_premium(strategy):
    if strategy["zero"]:
        return "Zero Cost"
    unit = "%" if strategy["unit"] == "Percentage" else ""
    return f"{display_number(strategy['premium'])}{unit} {strategy['side'] or ''}".strip()


def original_card(data):
    original = data["original"]
    if original["strategy"]:
        strategy = original["strategy"]
        legs = strategy["legs"]
        separate_maturity = len({leg["maturity"] for leg in legs}) > 1
        separate_style = len({leg["exercise_style"] for leg in legs}) > 1
        has_barrier = any(leg["barrier"] != "None" for leg in legs)
        has_observation = any(leg.get("observation") for leg in legs)
        has_rebate = any("rebate" in leg_fields(leg) for leg in legs)
        headings = ["Side", "Option", "Ratio", "Strike"]
        headings += [label for label, applicable in (("Barrier", has_barrier), ("Observation", has_observation),
                                                       ("Rebate", has_rebate)) if applicable]
        if separate_maturity:
            headings.append("Maturity")
        if separate_style:
            headings.append("Exercise")

        def expiry(value):
            try:
                return date.fromisoformat(value).strftime("%d-%b-%Y")
            except (TypeError, ValueError):
                return value or "—"

        def leg_value(leg, key, label):
            if leg["solve"] == label:
                return html.Span("Solve", className="ex-solve-value")
            raw_value = leg.get(key)
            return display_number(raw_value) + ("%" if raw_value is not None and strategy["unit"] == "Percentage" else "")

        rows = []
        for leg in legs:
            side = leg["direction"]
            cells = [html.Td(side, **{"data-side": side}),
                     html.Td(leg["option"]), html.Td(f"{decimal_value(leg['ratio']) / 100:f}x"),
                     html.Td(leg_value(leg, "strike", "Strike"))]
            if has_barrier:
                barrier = [leg["barrier"] + " ", leg_value(leg, "level", "Barrier Level")] if leg["barrier"] != "None" else "—"
                cells.append(html.Td(barrier))
            if has_observation:
                cells.append(html.Td(leg.get("observation") or "—"))
            if has_rebate:
                cells.append(html.Td(leg_value(leg, "rebate", "Rebate")))
            if separate_maturity:
                cells.append(html.Td(expiry(leg["maturity"])))
            if separate_style:
                cells.append(html.Td(leg["exercise_style"]))
            rows.append(html.Tr(cells))
        size = f"{display_number(original['qty'], 0)} shs" if original["qty"] is not None else f"R$ {display_number(original['volume'], 2)}"
        maturity = original["maturity"] or max((leg["maturity"] for leg in legs if leg["maturity"]), default=None)
        active = active_solve_legs(strategy)
        borrow = strategy["borrow"] or "N/A"
        if borrow == "Subsidized" and strategy["rate"] is not None:
            borrow += f" · {display_number(strategy['rate'], 2)}% p.a."
        position = {"BUY": "Buys", "SELL": "Sells", "OWN": "Currently Owns"}.get(strategy["underlying_position"])
        return html.Div([
            html.Dl([
                named_value("Underlying", original["ticker"]),
                named_value("Reference", display_number(strategy["reference"], 2)),
                named_value("Requested size", size),
                named_value("Maturity", expiry(maturity)),
                named_value("Quote unit", strategy["unit"]),
                named_value("Exercise", legs[0]["exercise_style"]) if legs and not separate_style else None,
                named_value("Borrow", borrow),
                named_value("Position", position) if strategy["underlying_enabled"] else None,
            ], className="ex-original-terms"),
            html.Div(html.Table([html.Thead(html.Tr([html.Th(heading, scope="col") for heading in headings])),
                                 html.Tbody(rows)], className="ex-leg-table"), className="ex-table-scroll"),
            html.Div(f"{'Shared ' if len(active) > 1 else ''}{' + '.join(solve_characteristics(active))} Solve · {target_premium(strategy)}",
                     className="ex-solve-strip") if active else None,
        ], className="ex-original-content")
    quantity = original["qty"] if original["qty"] is not None else original["volume"]
    return html.Div([
        html.P(f"{original['ticker']} · {display_number(quantity, 0)} · {original['maturity'] or '—'} · Strategy unavailable."),
        html.P(original["issue"], role="alert") if original.get("issue") else None,
    ])


def history_values(values):
    labels = {
        "size": ("Requested size", 0), "requested": ("Trade delta", 0), "executed": ("Delta executed", 0),
        "executed_size": ("Executed size", 0),
        "limit": ("Limit", 4), "average": ("Delta Avg. Price", 4),
        "unit_revenue": ("Unit revenue", 4), "revenue": ("Revenue R$", 2),
    }
    parts = []
    for key, value in values.items():
        if value is None:
            continue
        if key in labels:
            label, precision = labels[key]
            parts.append(f"{label} {display_number(value, precision)}")
        elif key == "delta_type":
            parts.append(f"Method {ACCOUNT_TYPE_LABELS.get(value, value)}")
        elif key == "cross_delta_with_mm":
            parts.append("Cross delta with market maker " + ("Yes" if value else "No"))
        elif key.startswith("leg_"):
            _, index, field = key.split("_")
            parts.append(f"L{int(index) + 1} {FIELD_LABELS[field].lower()} {display_number(value)}")
        elif key in ("mm_premium", "cross"):
            label, side_key = ("MM premium", "mm_side") if key == "mm_premium" else ("Cross", "cross_side")
            parts.append(f"{label} {premium(value, values.get(side_key))}")
    return " · ".join(parts)


def saved_notes(allocations):
    items = [
        html.Li([
            html.Strong(f"Account {row['account']} · {STEP_NAMES[step]}", title=row["id"]),
            html.P(note),
        ])
        for row in allocations
        for step, phase in enumerate(STATES[:-1])
        if (note := row.get("step_notes", {}).get(phase))
    ]
    return html.Ul(items) if items else None


def history(data):
    rows = {row["id"]: row for row in data["allocations"]}
    step_names = dict(zip(STATES, STEP_NAMES))
    lines = []
    for event in data["events"]:
        action = LEGACY_EVENT_LABELS.get(event["action"], event["action"])
        if action != RETURN_EVENT and action not in EVENT_LABELS:
            continue
        start = step_names.get(event.get("previous_state"))
        end = step_names.get(event.get("next_state"))
        if action in EVENT_LABELS:
            step = EVENT_LABELS.index(action)
            start = start or STEP_NAMES[step]
            end = end or STEP_NAMES[step + 1]
        action_label = f"Returned to {end}" if action == RETURN_EVENT and end else action
        timestamp = datetime.fromisoformat(event["at"])
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)
        local_time = timestamp.astimezone(LOCAL_TZ)
        for allocation in event["allocations"]:
            identifier = allocation.get("id")
            row = rows.get(identifier, {})
            account = allocation.get("account") or "—"
            if account == "—" and row.get("account"):
                account = row["account"]
            values = allocation.get("values")
            if values is None and action in EVENT_LABELS and row:
                values = allocation_event_values(row, EVENT_LABELS.index(action))
            summary = history_values(values or {})
            note = allocation.get("note", event.get("note"))
            lines.append(html.Li([
                html.P(html.Strong(f"{account} | {start or '—'} → {end or '—'} | {action_label}", title=identifier)),
                html.P(summary, className="ex-event-values") if summary else None,
                html.P([
                    f"{event['user']} · ",
                    html.Time(local_time.strftime("%Y-%m-%d %H:%M:%S") + " São Paulo", dateTime=local_time.isoformat()),
                ], className="ex-event-meta"),
                html.P(note, className="ex-event-note") if note else None,
            ]))
    return html.Ol(lines, className="ex-history") if lines else html.P("No activity recorded.", className="ex-muted")


def final_detail(data, row):
    from services.derivatives_strategy import draft_from_strategy

    if not row or STATES.index(row["state"]) < 3:
        return html.P("No confirmed strategy terms available.", className="ex-final-empty"), None
    strategy = data["original"]["strategy"]
    final = row["final"]
    legs = strategy["legs"]
    shared = linked_final_fields(strategy)
    same_expiry = len({leg["maturity"] for leg in legs}) == 1
    same_exercise = len({leg["exercise_style"] for leg in legs}) == 1
    headings = ["Direction", "Option", "Ratio", "Strike R$", "Barrier R$", "Observation"]
    if any("rebate" in list(leg_fields(leg)) for leg in legs):
        headings.append("Rebate R$")
    if not same_expiry:
        headings.append("Maturity")
    if not same_exercise:
        headings.append("Exercise Style")
    rows = []
    for i, leg in enumerate(legs):
        barrier = final.get(f"leg_{i}_level")
        values = [leg["direction"], leg["option"], display_number(leg["ratio"], 2).rstrip("0").rstrip(".") + "%",
                  display_number(final[f"leg_{i}_strike"], 2),
                  f"{leg['barrier']} {display_number(barrier, 2)}" if barrier is not None else "—", leg["observation"] or "—"]
        if "Rebate R$" in headings:
            values.append(display_number(final.get(f"leg_{i}_rebate"), 2))
        if not same_expiry:
            values.append(leg["maturity"])
        if not same_exercise:
            values.append(leg["exercise_style"])
        side, *terms = values
        rows.append(html.Tr([
            html.Td(html.Span(side, className="ex-client-side", **{"data-side": side})),
            *[html.Td(value) for value in terms],
        ]))
    common = [legs[0]["maturity"] if same_expiry else None, legs[0]["exercise_style"] if same_exercise else None,
              f"Borrow {strategy['borrow'] or 'N/A'}" +
              (f" · {display_number(strategy['rate'])}% p.a." if strategy["borrow"] == "Subsidized" else "")]
    if strategy["underlying_enabled"]:
        common.append({"BUY": "Buy Shares", "SELL": "Sell Shares", "OWN": "Shares Held"}.get(strategy["underlying_position"]))

    draft = draft_from_strategy(strategy)
    shared_legs = sorted({int(field.split("_")[1]) + 1 for field in shared})
    shared_note = f"Linked {shared[0].split('_')[-1]} · legs " + ", ".join(map(str, shared_legs)) if len(shared) > 1 else None
    active = active_solve_legs(strategy)
    if len(solve_characteristics(active)) > 1:
        shared_note = "Shared Solve · " + solve_member_labels(active)
    if shared_note:
        common.append(shared_note)
    draft.update(id=data["original"].get("display_id", data["rfq_id"]), reference=row["average"],
                 size=row["executed_size"], size_unit="Shares", unit="Nominal",
                 executionTerms={"allocation": row["account"], "executed": row["executed"],
                                 "cross": row.get("cross") if row["state"] == STATES[-1] else None,
                                 "crossSide": row.get("cross_side") if row["state"] == STATES[-1] else None,
                                 "shared": shared_note})
    for i, leg in enumerate(draft["legs"]):
        for key in leg_fields(leg):
            leg[key] = final.get(f"leg_{i}_{key}")
        leg.update(solve="None", solve_group=None)
    return html.Div([
        html.P(f"Account {row['account']}", className="ex-detail-account"),
        html.Dl([
            named_value("Requested Size", display_number(row["size"], 0)),
            named_value("Executed Size", display_number(row["executed_size"], 0)),
            named_value("Delta Executed", display_number(row["executed"], 0)),
            named_value("Delta Avg. Price", display_number(row["average"], 2)),
            named_value("Client Premium", premium(row.get("cross"), row.get("cross_side"), 2) if row["state"] == STATES[-1] else "—"),
        ], className="ex-detail-metadata"),
        html.P(" · ".join(filter(None, common)), className="ex-muted"),
        html.Div(html.Table([html.Thead(html.Tr([html.Th(heading) for heading in headings])),
                             html.Tbody(rows)], className="ex-leg-table"), className="ex-table-scroll"),
    ], className="ex-detail-panel"), draft
