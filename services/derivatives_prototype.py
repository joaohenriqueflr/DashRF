"""Derivatives RFQ editing, AI parsing and persistence."""
from collections import Counter
from contextlib import closing
from copy import deepcopy
from datetime import date, datetime
from hashlib import sha256
import json
import logging
import re
import sqlite3
from sys import float_info
from threading import Lock

from dash import ALL, ClientsideFunction, Input, Output, State, callback, clientside_callback, ctx, dcc, html, no_update
from dash.exceptions import PreventUpdate
import dash_mantine_components as dmc
from dash_iconify import DashIconify

from services.access import DATABASE_PATH, current_profile
from services.ai_audit import AIRequestLog
from services.openai_client import AIError, AIConfigurationError, OpenAIService
from services.prompts import PromptStore
from services.rfq_prompt_keys import CLASSIFICATION_PROMPT_KEY, PROMPT_KEY, RFQ_TEXT_PROMPT_KEY
from services.derivatives_payoff import payoff_chart_options
from services.derivatives_quotes import (
    DELTA_UNITS, PERCENT_DELTA_LIMIT, configured_makers, display_quotes, normalize_delta_unit,
    quote_edit_role, response_entries, rfq_recipients, save_quote, set_rfq_recipients,
)
from services.derivatives_solves import (
    active_solve_legs, linked_solve_choices, solve_characteristics, solve_member_labels, validate_forward,
)
from services.derivatives_rfq_state import (
    LOCAL_TZ, RFQ_PRIORITIES, archive_derivative_rfqs, barrier_direction, blank, derivative_deadline,
    derivative_rfq_label, leg, rfq_local_date, solved,
)
from services.derivatives_strategy import (
    CLASSIFICATION_SCHEMA, MAX_TEXT_LENGTH, OBSERVATION_TYPES, STRATEGY_SCHEMA,
    draft_from_strategy, economic_terms, normalize_barrier_description, object_schema, strategy_from_draft,
    unpack_strategy, validate_classification,
)
from services.rfq_notifications import capture_quote_notices, local_stamp

logger = logging.getLogger(__name__)

RFQ_TEXT_SCHEMA = object_schema({"rfq_text": {"type": "string"}})

_submission_phases = {}
_submission_lock = Lock()
SUBMISSION_STEPS = (
    ("Reviewing strategy", "Checking the final RFQ fields and option legs."),
    ("Classifying strategy", "The AI model is identifying the characteristics of your final strategy."),
    ("Drafting RFQ text", "Preparing the message to share with market makers."),
    ("Saving RFQ", "Writing the strategy, classification, and message to the RFQ table."),
)


def submission_step(phase):
    title, description = SUBMISSION_STEPS[phase]
    return [html.Strong(title), html.P(description),
            html.Ol([html.Li(label, **{"aria-current": "step" if index == phase else None,
                                     "data-state": "done" if index < phase else "active" if index == phase else "pending"})
                     for index, (label, _) in enumerate(SUBMISSION_STEPS)])]


def submission_summary(data):
    legs = data["legs"]
    if not legs:
        return None
    maturity = max((item["maturity"] for item in legs if item["maturity"]), default=None)
    size = compact_size(data["size"])
    facts = [
        ("Reference", fmt(data["reference"], "Nominal") if data["reference"] is not None else None),
        ("Size", f"{size} {data['size_unit']}" if size != "—" else None),
        ("Latest expiry", maturity),
        ("Structure", f"{len(legs)} option {'leg' if len(legs) == 1 else 'legs'}"),
    ]
    kinds = dict.fromkeys(item["barrier"] for item in legs if item["barrier"] != "None")
    if kinds:
        facts.append(("Barriers", " / ".join(kinds)))
    if solved(data):
        facts.append(("Solve", expected(data)))
        if data["zero"]:
            facts.append(("Target premium", "Zero Cost"))
        elif data["premium"] is not None:
            target = fmt(data["premium"], data["unit"])
            facts.append(("Target premium", f"{target} {data['side'] or ''}".strip()))
    title = " · ".join(dict.fromkeys(part for part in (data["underlying"], data["strategy"]) if part))
    combinations = Counter(f"{item['direction']} {item['option']}" for item in legs)
    return [html.Strong(title) if title else None,
            html.Dl([html.Div([html.Dt(label), html.Dd(value)]) for label, value in facts if value]),
            html.Ul([html.Li(label if count == 1 else f"{label} ×{count}") for label, count in combinations.items()],
                    className="dp-submission-legs", **{"aria-label": "Option leg directions"})]


def reference_price_required(draft):
    return draft.get("unit") != "Percentage" or draft.get("size_unit") == "Financial"


def validate_rfq_submission(draft):
    warnings = {}
    ticker = draft.get("underlying")
    if not isinstance(ticker, str) or not ticker.strip():
        warnings["ticker"] = "Enter an underlying ticker."
    size, unit = draft.get("size"), draft.get("size_unit")
    if unit not in ("Shares", "Financial"):
        warnings["size_unit"] = "Select Shares or Financial as the size unit."
    if type(size) not in (int, float) or not 0 < size <= float_info.max:
        warnings["size"] = "Enter a positive RFQ size."
    elif unit == "Shares" and (size % 1 or size >= 2**63):
        warnings["size"] = "Enter a positive whole number of shares within the supported range."
    reference = draft.get("reference")
    if reference in (None, ""):
        if reference_price_required(draft):
            warnings["reference"] = "Enter a reference price for a nominal quote or an RFQ sized by financial value."
    elif type(reference) not in (int, float) or not 0 < reference <= 1e308:
        warnings["reference"] = "Enter a positive reference price."
    legs = draft.get("legs") or []
    if general_maturity := draft.get("general_maturity"):
        legs = [{**item, "maturity": general_maturity} for item in legs]
    if draft.get("priority", "Normal") not in RFQ_PRIORITIES:
        warnings["priority"] = "Select a valid priority."
    try:
        derivative_deadline(draft.get("quote_deadline"), datetime.now(LOCAL_TZ).date())
    except ValueError as exc:
        warnings["deadline"] = str(exc)
    if not legs:
        warnings["legs"] = "Add at least one option leg."
    solve_active = any(item.get("solve", "None") != "None" for item in legs)
    zero_cost = draft.get("zero") is True
    if solve_active and not zero_cost:
        premium = draft.get("premium")
        if type(premium) not in (int, float) or not 0 < premium <= 1e308:
            warnings["target_premium"] = "Enter a target premium greater than zero, or select Zero Cost."
        if draft.get("side") not in ("Bid", "Ask"):
            warnings["premium_side"] = "Select Bid or Ask for a specific target premium."
    maturities = []
    for index, item in enumerate(legs, 1):
        maturity = item.get("maturity")
        try:
            parsed = date.fromisoformat(maturity)
            if parsed.isoformat() != maturity:
                raise ValueError
            maturities.append(parsed)
        except (TypeError, ValueError):
            warnings[f"maturity:{item.get('id', index)}"] = f"Select a maturity for option leg {index}."
    if warnings:
        return warnings, None
    try:
        normalized = {**draft, "legs": legs, "underlying": ticker.strip().upper(),
                      "reference": None if reference == "" else reference}
        if solve_active and zero_cost:
            normalized.update(premium=0, side=None)
        strategy = strategy_from_draft(normalized)
    except ValueError as exc:
        return {"strategy": str(exc)}, None
    if strategy["premium"] is not None and strategy["premium"] < 0:
        return {"target_premium": "Enter the target premium as a nonnegative magnitude."}, None
    return warnings, (strategy, max(maturities))


def classify_derivative_rfq(strategy, requester):
    prompt = PromptStore(DATABASE_PATH).get_active("rfq", CLASSIFICATION_PROMPT_KEY)
    response = OpenAIService(database_path=DATABASE_PATH).extract(
        prompt=prompt, schema=CLASSIFICATION_SCHEMA, schema_name="derivative_classification",
        payload={"strategy": economic_terms(strategy)},
        audit_context={"username": requester, "form_type": "derivatives_classification"},
    )
    try:
        classification = validate_classification(response.data)
        validate_forward(strategy, classification)
        return classification
    except ValueError as exc:
        if response.log_id is not None:
            AIRequestLog(DATABASE_PATH).mark_invalid(response.log_id, error_type="InvalidClassification", message=str(exc))
        raise


def draft_derivative_rfq_text(rfq_json, requester, rfq_id):
    strategy = rfq_json["result"]
    active = active_solve_legs(strategy)
    if len(solve_characteristics(active)) > 1:
        return format_mixed_solve_rfq(strategy, rfq_id, active)
    prompt = PromptStore(DATABASE_PATH).get_active("rfq", RFQ_TEXT_PROMPT_KEY)
    response = OpenAIService(database_path=DATABASE_PATH).extract(
        prompt=prompt, schema=RFQ_TEXT_SCHEMA, schema_name="derivative_rfq_text",
        payload={"RFQ_ID": rfq_id, "RFQ_JSON": rfq_json},
        audit_context={"username": requester, "form_type": "derivatives_rfq_text"},
    )
    data = response.data
    message = "The model did not return RFQ text."
    if isinstance(data, dict) and data.keys() == {"rfq_text"} and isinstance(data["rfq_text"], str):
        text = data["rfq_text"].strip()
        if text:
            if not text.upper().startswith("ERROR:"):
                return normalize_barrier_description(text)
            message = "The model reported incomplete or inconsistent RFQ data. Review the strategy before trying again."
    if response.log_id is not None:
        AIRequestLog(DATABASE_PATH).mark_invalid(response.log_id, error_type="InvalidRFQText", message=message)
    raise ValueError(message)


def format_mixed_solve_rfq(strategy, rfq_id, active):
    """Keep the shared unknown explicit while the live text prompt is unchanged."""
    suffix = "%" if strategy["unit"] == "Percentage" else ""

    def quote_amount(value):
        return f"{value}{suffix}"

    reference = f" Ref @{strategy['reference']}" if strategy.get("reference") is not None else ""
    size_unit = "shs" if strategy["size_unit"] == "Shares" else "BRL"
    lines = [f"#RFQ-ID-{rfq_id:04d}#", "", f"{strategy['underlying']}{reference}",
             f"Size: {strategy['size']:,} {size_unit}", f"Quote unit: {strategy['unit']}"]
    if strategy.get("underlying_enabled"):
        position = {"BUY": "Client buys", "SELL": "Client sells", "OWN": "Client owns"}.get(strategy["underlying_position"])
        if position:
            lines.append(f"{position} underlying")
        borrow = strategy.get("borrow")
        if borrow == "Subsidized" and strategy.get("rate") is not None:
            borrow = f"{borrow} {strategy['rate']}% p.a."
        if borrow:
            lines.append(f"Borrow: {borrow}")
    lines.append("")
    for index, leg in enumerate(strategy["legs"], start=1):
        for field, characteristic in (("ratio", "Ratio"), ("strike", "Strike"), ("level", "Barrier Level")):
            if (field != "level" or leg["barrier"] != "None") and leg["solve"] != characteristic:
                if leg[field] is None or leg[field] <= 0:
                    raise ValueError(f"Leg {index} requires a positive {characteristic.lower()}.")
        strike = "XXX" if leg["solve"] == "Strike" else quote_amount(leg["strike"])
        line = (f"Leg {index}: {leg['direction']} {leg['option']} {strike} · {leg['exercise_style'] or 'European'}"
                f" · Ratio {leg['ratio']}% · Venc {leg['maturity']}")
        if leg["barrier"] != "None":
            level = "XXX" if leg["solve"] == "Barrier Level" else quote_amount(leg["level"])
            line += f" · {leg['barrier']} {level}"
            if leg["observation"]:
                line += f" {leg['observation']}"
            if leg["rebate"] is not None:
                line += f" · Rebate {quote_amount(leg['rebate'])}"
        lines.append(line)
    target = "Zero Cost" if strategy["zero"] else f"{quote_amount(strategy['premium'])} {strategy['side']}"
    lines.extend(("", f"Solve one shared value (XXX) for {solve_member_labels(active)} · Target premium: {target}"))
    return "\n".join(lines)


def reserve_derivative_rfq_id():
    # Reserve an AUTOINCREMENT ID without keeping a write lock during the AI call.
    with closing(sqlite3.connect(DATABASE_PATH, timeout=30)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        highest_id, = conn.execute("SELECT COALESCE(MAX(RFQ_ID), 0) FROM RFQ").fetchone()
        sequence = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='RFQ'").fetchone()
        rfq_id = max(highest_id, sequence[0] if sequence else 0) + 1
        if sequence:
            conn.execute("UPDATE sqlite_sequence SET seq=? WHERE name='RFQ'", (rfq_id,))
        else:
            conn.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('RFQ', ?)", (rfq_id,))
        return rfq_id


def insert_derivative_rfq(rfq_json, maturity, requester, rfq_text, rfq_id, *, root_id=None, deadline=None, priority="Normal"):
    strategy = rfq_json["result"]
    size, unit = strategy["size"], strategy["size_unit"]

    with closing(sqlite3.connect(DATABASE_PATH, timeout=30)) as conn, conn:
        version = None
        if root_id is not None:
            conn.execute("BEGIN IMMEDIATE")
            version, = conn.execute("""
                SELECT COALESCE(MAX(RFQ_VERSION), 1) + 1 FROM RFQ WHERE RFQ_ROOT_ID = ?
            """, (root_id,)).fetchone()
            tag = f"#RFQ-ID-{derivative_rfq_label(rfq_id, root_id, version, padded=True)}#"
            rfq_text = re.sub(r"^#RFQ-ID-\d+(?:-v\d+)?#\s*", "", rfq_text, count=1, flags=re.IGNORECASE)
            rfq_text = f"{tag}\n{rfq_text}"
        now = datetime.now(LOCAL_TZ)
        conn.execute(
            """INSERT INTO RFQ (RFQ_ID, DT_INPUT, USR_INPUT, REQUESTER, CLASS, DIRECTION, TYPE,
                                SEC_NAME, DT_MATURITY, QTY, VOLUME, "LIMIT", STR_RESPONSE, FL_ACTIVE,
                                RFQ_JSON, RFQ_STR, RFQ_ROOT_ID, RFQ_VERSION, RFQ_DEADLINE, RFQ_PRIORITY)
               VALUES (?, ?, ?, ?, 'Derivatives', NULL, 'Mkt Color', ?, ?, ?, ?, NULL, NULL, 1, ?, ?, ?, ?, ?, ?)""",
            (rfq_id, now.isoformat(timespec="seconds"), requester, requester,
             strategy["underlying"], maturity.isoformat(), int(size) if unit == "Shares" else None,
             float(size) if unit == "Financial" else None, json.dumps(rfq_json, ensure_ascii=False, allow_nan=False),
             rfq_text, root_id, version, derivative_deadline(deadline, now.date()), priority),
        )
    return derivative_rfq_label(rfq_id, root_id, version)


@callback(Output("dp-archive-day", "data"), Input("rfq-live-interval", "n_intervals"),
          Input("rfq-tabs", "value"), State("dp-archive-day", "data"))
def check_derivative_day(_tick, tab, previous):
    today = datetime.now(LOCAL_TZ).date().isoformat()
    if tab != "derivatives" or today == previous:
        raise PreventUpdate
    return today


@callback(Output("dp-saved-records", "data"), Output("dp-saved-signature", "data"), Input("rfq-tabs", "value"),
          Input("current-user", "data"), Input("dp-create-status", "children"), Input("rfq-refresh", "data"),
          Input("dp-quote-revision", "data"), Input("dp-priority-revision", "data"), Input("dp-archive-day", "data"),
          Input("rfq-live-interval", "n_intervals"), State("dp-saved-signature", "data"))
def load_saved_derivative_rfqs(tab, current_user, _status, _refresh, _quotes, _priority, _day, _tick, previous):
    polling = ctx.triggered_id == "rfq-live-interval"
    if tab != "derivatives":
        if polling:
            raise PreventUpdate
        return [], None
    profile = current_profile(current_user, DATABASE_PATH)
    if not profile:
        return [], None
    now = datetime.now(LOCAL_TZ)
    try:
        with closing(sqlite3.connect(DATABASE_PATH)) as conn, conn:
            archive_derivative_rfqs(conn, now)
            makers = configured_makers(conn)
            rows = conn.execute('''SELECT RFQ_ID, REQUESTER, SEC_NAME, DT_MATURITY, QTY, VOLUME, DT_INPUT, FL_ACTIVE,
                                           RFQ_JSON, STR_RESPONSE, RFQ_STR, RFQ_ROOT_ID, RFQ_VERSION, RFQ_PRIORITY, RFQ_DEADLINE
                                    FROM RFQ WHERE CLASS = 'Derivatives' AND TYPE = 'Mkt Color'
                                    ORDER BY DT_INPUT DESC, RFQ_ID DESC''').fetchall()
    except sqlite3.Error:
        logger.exception("Could not load saved derivatives RFQs")
        if polling:
            raise PreventUpdate
        return [], None
    can_edit_quotes = quote_edit_role(profile)
    signature = sha256(json.dumps((now.date().isoformat(), can_edit_quotes, sorted(makers), rows)).encode()).hexdigest()
    if polling and signature == previous:
        raise PreventUpdate
    records = []
    for (rfq_id, requester, ticker, maturity, qty, volume, created, active, strategy_json,
         responses, rfq_text, root_id, version, priority, deadline) in rows:
        draft = {**blank(), "strategy": "Market Color", "legs": []}
        if strategy_json:
            try:
                draft = draft_from_strategy(unpack_strategy(json.loads(strategy_json), saved=True))
            except ValueError as exc:
                draft["strategy_issue"] = str(exc)
                logger.warning("Invalid saved strategy on derivatives RFQ %s", rfq_id)
        day = rfq_local_date(created)
        stamp = local_stamp(deadline)
        entries = response_entries(responses)
        records.append({**draft, "id": rfq_id, "display_id": derivative_rfq_label(rfq_id, root_id, version),
                        "persisted": True, "requester": requester,
                        "underlying": ticker or "", "saved_maturity": maturity,
                        "rfq_text": normalize_barrier_description(rfq_text),
                        "size": qty if qty is not None else volume, "size_unit": "Shares" if qty is not None else "Financial",
                        "created_at": created, "time": created[11:16] if created else "—",
                        "priority": priority if priority in RFQ_PRIORITIES else "Normal",
                        "deadline": stamp.isoformat() if stamp else None,
                        "quote_deadline": stamp.strftime("%H:%M") if stamp else "",
                        "quotes": display_quotes(entries, include_commentary=can_edit_quotes),
                        "quote_makers": sorted(makers) if draft["legs"] and can_edit_quotes else [],
                        "can_renew": bool(draft["legs"] and day is not None and day < now.date()),
                        "closed": not active or day != now.date()})
    return records, signature



def cid(field, leg="general"):
    return {"type":"dp-field", "field":field, "leg":leg}


def field(label, control, cls=""):
    return html.Div([html.Label(label), control], className="dp-field " + cls)


def reveal_panel(component_id, expanded, content):
    return html.Div(html.Div(content, className="dp-reveal-body"), id=component_id,
                    className="dp-reveal-panel", **{"data-expanded": str(expanded).lower()})


def number(data, name, label, *, identity="general", readonly=False, disabled=False, cls="", debounce=250, **kwargs):
    value = data.get(name)
    wrapper = field(label, dmc.NumberInput(id=cid(name, identity), value=value if value is not None else "",
        readOnly=readonly, disabled=disabled, hideControls=True, size="xs", debounce=debounce,
        thousandSeparator="," if name in ("size", "reference") else False, **kwargs),cls)
    if identity!="general":
        wrapper.id={"type":"dp-number-wrap","leg":identity,"field":name}
    return wrapper


def segment(data, name, label, choices, *, identity="general", readonly=False, cls=""):
    return field(label, dmc.SegmentedControl(id=cid(name,identity), data=choices, value=data.get(name) or "",
                                           disabled=readonly, size="xs"), cls)


def option_leg(data, item, index, readonly):
    identity = item["id"]
    unit = "%" if data["unit"]=="Percentage" else "nominal"
    active = active_solve_legs(data)
    selected = active[0][1] if active else None
    choices = linked_solve_choices(item, active)
    linking = selected and item["solve"] == "None"
    shared = len(active) > 1
    def num(name, label, target=None):
        is_solve = item["solve"] == target if target else False
        control = number(item, name, label, identity=identity, readonly=readonly, disabled=is_solve,
                         placeholder="SOLVE" if is_solve else "—",cls="dp-solve-field" if is_solve else "")
        if name in ("ratio", "strike"):
            control.style = {"flex": "0.6 1 66px"}
        return control
    def toggle(name, label, disabled=False):
        is_solve = name == "solve"
        return html.Div(dmc.Switch(id={"type":"dp-leg-toggle","leg":identity,"field":name}, label=label,
                                  checked=item[name]!="None", disabled=readonly or disabled, size="sm",
                                  color="orange" if is_solve else "blue"),
                        className="dp-leg-switch dp-solve-switch" if is_solve else "dp-leg-switch")

    summary = html.Div([
        html.Strong(f"LEG {index:02d}"),
        html.Div([
            html.Span(item["direction"],className="dp-buy" if item["direction"]=="Buy" else "dp-sell",id={"type":"dp-leg-side","leg":identity}),
            " ", html.Span(item["option"],className="dp-option-"+item["option"].lower(),id={"type":"dp-leg-option","leg":identity}),
            " · ", html.Small(item["barrier"] if item["barrier"]!="None" else "Vanilla",id={"type":"dp-leg-barrier-chip","leg":identity},className="dp-summary-barrier"),
        ],className="dp-summary-line"),
    ],className="dp-leg-name dp-leg-summary")
    children = [html.Div(className="dp-leg-main", children=[
        segment(item,"direction","Direction",["Buy","Sell"],identity=identity,readonly=readonly),
        segment(item,"option","Option",["Put","Call"],identity=identity,readonly=readonly),
        num("ratio","Ratio (%)"),
        num("strike",f"Strike ({unit})","Strike"),
        segment({"exercise_style":item.get("exercise_style","European")},"exercise_style","Exercise style",
                ["American","European"],identity=identity,readonly=readonly,cls="dp-exercise-style"),
        field("Maturity",dmc.DatePickerInput(id=cid("maturity",identity),value=item["maturity"],valueFormat="DD/MM/YYYY",
            disabled=readonly or bool(data.get("general_maturity")), size="xs", clearable=True, popoverProps={"zIndex":2200})),
        toggle("barrier", "Barrier"),
        toggle("solve", "Link to existing solve" if linking else "Solve",
               not choices),
    ])]
    children.append(reveal_panel({"type":"dp-barrier-row","leg":identity}, item["barrier"]!="None", html.Div([
            html.Strong("Knock-in configuration" if item["barrier"]=="KI" else "Knock-out configuration",id={"type":"dp-barrier-label","leg":identity}),
            segment({"barrier":"KI" if item["barrier"]=="None" else item["barrier"]},
                    "barrier","Barrier type",["KI","KO"],identity=identity,readonly=readonly),
            num("level",f"Barrier level ({unit})","Barrier Level"),
            field("Barrier direction · auto",dmc.TextInput(id={"type":"dp-barrier-direction","leg":identity},value=barrier_direction(data["unit"],data.get("reference"),item.get("level")) or ("SOLVE" if item["solve"]=="Barrier Level" else ""),placeholder="Above / below reference",readOnly=True,size="xs",tabIndex=-1)),
            field("Observation",dmc.Select(id=cid("observation",identity),data=list(OBSERVATION_TYPES),
                value=item["observation"],disabled=readonly,size="xs",allowDeselect=False,comboboxProps={"withinPortal":False})),
            num("rebate",f"Rebate ({unit}) · optional","Rebate"),
        ],className="dp-leg-extra")))
    children.append(reveal_panel({"type":"dp-target-row","leg":identity}, item["solve"]!="None", html.Div([
            field("Solve for",dmc.Select(id=cid("solve",identity),data=choices,
                value=item["solve"] if item["solve"]!="None" else None,allowDeselect=False,
                disabled=readonly or len(choices) < 2,size="xs",comboboxProps={"withinPortal":False}),"dp-solve-dropdown"),
            html.Span([html.Span(DashIconify(icon="tabler:link", width=13, height=13), **{"aria-hidden": "true"}), " Shared Solve"],
                      id={"type":"dp-shared-solve","leg":identity}, className="dp-shared-solve",
                      hidden=not (shared and item["solve"] != "None")),
        ],className="dp-leg-extra dp-target")))
    content = [summary, html.Div(children,className="dp-leg-form")]
    if not readonly:
        label = f"Delete option leg {index}"
        content.append(html.Button(
            html.Span(className="dp-trash-icon", **{"aria-hidden":"true"}),
            id={"type":"dp-delete","leg":identity}, type="button", className="dp-leg-delete",
            title=label, n_clicks=0, **{"aria-label":label},
        ))
    return html.Div(content,key=identity,id={"type":"dp-leg-block","leg":identity},className="dp-leg dp-leg-"+item["direction"].lower()+(" dp-leg-has-solve" if item["solve"]!="None" else ""))


def strategy_builder(data, readonly=False):
    underlying_enabled = data.get("underlying_enabled", True)
    position = data.get("underlying_position", "") if underlying_enabled else ""
    borrow_locked = readonly or position not in ("BUY", "OWN")
    unit = "%" if data["unit"] == "Percentage" else "nominal"
    return [
        html.Div("GENERAL INFORMATION",className="dp-section-label"),
        html.Div(className="dp-general",children=[
            field("Underlying",dmc.TextInput(id=cid("underlying"),value=data["underlying"],readOnly=readonly,size="xs",
                  placeholder="e.g. PETR4"),"dp-underlying-field"),
            number(data, "reference", "Reference price", readonly=readonly, cls="dp-reference-field",
                   required=not readonly and reference_price_required(data)),
            html.Div([
                number(data,"size","Size",readonly=readonly,debounce=False,cls="dp-size-field"),
                field("Maturity", dmc.DatePickerInput(id=cid("general_maturity"), value=data.get("general_maturity"),
                      valueFormat="DD/MM/YYYY", clearable=True, disabled=readonly, size="xs",
                      popoverProps={"zIndex": 2200}), "dp-maturity-field"),
            ],className="dp-size-maturity"),
            segment(data,"size_unit","Size unit",["Shares","Financial"],readonly=readonly),
            field("Global quote unit",html.Div([
                dmc.SegmentedControl(id=cid("unit"),data=[{"label":"$","value":"Nominal"},{"label":"%","value":"Percentage"}],value=data["unit"],disabled=readonly,size="xs"),
                html.Span(data["unit"],id="dp-unit-label"),
            ],className="dp-unit-control"),"dp-unit-field"),
        ]),
        html.Div(id="dp-underlying-block",className="dp-underlying-leg dp-underlying-"+position.lower(),children=[
            html.Div([
                html.Strong("UNDERLYING"),
                html.Div([
                    html.Span(data.get("underlying") or "Asset",id="dp-underlying-label"),
                    " · ", html.Small(({"BUY":"Buy","SELL":"Sell","OWN":"Owned"}.get(position,"Position") if underlying_enabled else "Off"),
                                      id="dp-underlying-position-label",className="dp-summary-position"),
                ],className="dp-summary-line"),
            ],className="dp-leg-name dp-leg-summary"),
            html.Div([
                field("Include underlying", html.Div(dmc.Switch(
                    id={"type":"dp-leg-toggle","leg":"general","field":"underlying_enabled"},
                    checked=underlying_enabled, disabled=readonly, size="sm",
                    **{"aria-label":"Include underlying position"},
                ),className="dp-leg-switch"),"dp-underlying-toggle"),
                reveal_panel("dp-underlying-settings", underlying_enabled, html.Div([
                    segment(data,"underlying_position","Client Underlying Position",[
                        {"label":"Buys","value":"BUY"}, {"label":"Sells","value":"SELL"},
                        {"label":"Currently Owns","value":"OWN"},
                    ],readonly=readonly,cls="dp-client-position"),
                    html.Div([
                        segment(data,"borrow","Borrow type",["N/A","Market","Subsidized"],readonly=borrow_locked),
                        reveal_panel("dp-borrow-rate", data["borrow"]=="Subsidized",
                                     number(data,"rate","Subsidized rate (% p.a.)",readonly=readonly,disabled=borrow_locked)),
                    ],className="dp-borrow-group"),
                ],className="dp-underlying-settings")),
            ],className="dp-underlying-form"),
        ]),
        html.Div("OPTION LEGS",className="dp-section-label dp-option-heading"),
        *[option_leg(data,item,i,readonly) for i,item in enumerate(data["legs"],1)],
        reveal_panel("dp-structure-target", bool(solved(data)), html.Div([
            number(data, "premium", f"Target premium ({unit})", readonly=readonly, disabled=readonly or data["zero"]),
            field("Zero cost", html.Div(dmc.Checkbox(id={"type":"dp-zero","leg":"general"}, label="Zero Cost",
                  checked=data["zero"], disabled=readonly, size="xs", color="orange"), className="dp-zero-control"), "dp-zero-field"),
            segment(data, "side", "Premium side", ["Bid","Ask"], readonly=readonly, cls="dp-premium-side"),
        ], className="dp-leg-extra dp-target dp-structure-target")),
        html.Button("+ Add Option Leg",id="dp-add",className="dp-add",n_clicks=0,style={"display":"none"} if readonly else {}),
        html.Small("Changing quote unit clears nonzero quote amounts; zero values are retained. No conversion is performed.",className="dp-muted") if not readonly else None,
    ]


def fmt(value, unit="Percentage"):
    if value is None or value=="":
        return "—"
    return f"{value:,.2f}" + ("%" if unit=="Percentage" else "")


def compact_size(size):
    if size is None or size == "":
        return "—"
    if size >= 1_000_000:
        return f"{size / 1_000_000:g}m"
    if size >= 1_000:
        return f"{size / 1_000:g}k"
    return f"{size:g}"


def expected(data):
    active = active_solve_legs(data)
    if not active:
        return "Structure Premium Bid/Ask"
    solve = active[0][1]["solve"]
    if len(solve_characteristics(active)) > 1:
        return "Shared Solve · " + solve_member_labels(active)
    if len(active) > 1:
        return "Shared " + solve + " · Legs " + ", ".join(str(index + 1) for index, _ in active)
    return f"{active[0][1]['option']} {solve}"


def preview(data, *, common_terms=False):
    def cards(items, *, solve_cards=False):
        return html.Dl([
            html.Div([html.Dt(label), html.Dd(value)], className="dp-preview-stat")
            for label, value in items
        ], className="dp-preview-stats" + (" dp-preview-solve-stats" if solve_cards else ""))

    size = compact_size(data["size"])
    size_value = [size, html.Small(data["size_unit"], className="dp-preview-stat-unit")] if size != "—" and data["size_unit"] else size
    if data.get("persisted") and not data["legs"]:
        return html.Div([
            html.Div([html.Strong(data["underlying"]), html.Span("Requester: " + (data["requester"] or "—"))],
                     className="dp-preview-heading"),
            cards([("Size", size_value), ("Maturity", data["saved_maturity"] or "—")]),
            html.P(data["strategy_issue"], role="alert") if data.get("strategy_issue") else None,
        ], className="dp-preview-box")
    unit=data["unit"]
    position=data.get("underlying_position", "")
    def token(label,kind):
        return html.Span(label,className="dp-token dp-token-"+kind)
    underlying_enabled = data.get("underlying_enabled", True)
    selected = solved(data)
    shared = len(active_solve_legs(data)) > 1
    maturities = {item["maturity"] for item in data["legs"] if item["maturity"]}
    maturity = max(maturities, default=None)
    styles = {item.get("exercise_style") for item in data["legs"] if item.get("exercise_style")}
    separate_maturity = not common_terms or len(maturities) != 1
    separate_style = not common_terms or len(styles) != 1
    solve_summary = None
    if selected:
        target = "Zero Cost" if data["zero"] else fmt(data["premium"],unit)
        if data["side"] and not data["zero"]:
            target += " · " + data["side"]
        solve_summary = cards([("Solve Characteristic", expected(data)), ("Target Premium", target)], solve_cards=True)
    stats = [
        ("Reference Price", fmt(data["reference"],"Nominal")),
        ("Size", size_value),
        ("Maturity", date.fromisoformat(maturity).strftime("%d %b %Y") if maturity else "—"),
        ("Quote Unit", {"Percentage": "%", "Nominal": "$"}.get(unit, "—")),
    ]
    if common_terms and separate_maturity:
        stats = [item for item in stats if item[0] != "Maturity"]
    if not separate_style:
        stats.append(("Exercise", next(iter(styles))))
    if common_terms and not underlying_enabled:
        stats.append(("Underlying Position", "Options Only"))
    if common_terms and data["borrow"] not in ("Market", "Subsidized"):
        stats.append(("Borrow", "N/A"))
    if underlying_enabled and position in ("BUY", "OWN") and data["borrow"] in ("Market", "Subsidized"):
        borrow = f"{fmt(data['rate'])} p.a." if data["borrow"] == "Subsidized" else "Market"
        stats.append(("Borrow", borrow))
    rows=[html.Tr([html.Td("UND"),html.Td(token({"BUY":"Buy","SELL":"Sell","OWN":"Owned"}.get(position,"—"),position.lower())),
                   html.Td(data.get("underlying") or "—"),html.Td("Ref. "+fmt(data.get("reference"),"Nominal")),
                   *([html.Td("—")] if separate_maturity else []),html.Td("100%"),html.Td("Underlying position"),html.Td("—")],className="dp-preview-underlying")] if underlying_enabled else []
    for i,item in enumerate(data["legs"],1):
        def value(name,target):
            return token("SOLVE X" if shared else "SOLVE","solve") if item["solve"]==target else fmt(item[name],unit)
        expiry=date.fromisoformat(item["maturity"]).strftime("%d%b%y") if item["maturity"] else "—"
        barrier=[item["barrier"]," · ",value("level","Barrier Level")," · ",barrier_direction(unit,data.get("reference"),item.get("level")) or ("SOLVE" if item["solve"]=="Barrier Level" else "—")," ",item["observation"]] if item["barrier"]!="None" else "—"
        exercise = html.Small(item.get("exercise_style","European"),className="dp-preview-exercise") if separate_style else None
        rows.append(html.Tr([html.Td(f"{i:02d}"),html.Td(token(item["direction"],item["direction"].lower())),
            html.Td([token(item["option"],"option"),exercise]),html.Td(value("strike","Strike")),
            *([html.Td(expiry)] if separate_maturity else []),html.Td(fmt(item["ratio"])),
            html.Td(barrier),html.Td(value("rebate","Rebate") if item["barrier"]!="None" else "—")]))
    headers = ["Leg", "Direction", "Option", "Strike"]
    if separate_maturity:
        headers.append("Maturity")
    headers.extend(["Ratio", "Barrier / observation", "Rebate"])
    return html.Div(className="dp-preview-box",children=[
        cards(stats),
        html.Div(
            html.Table([html.Thead(html.Tr([html.Th(x) for x in headers])),html.Tbody(rows)],className="dp-preview-table"),
            className="dp-preview-scroll", tabIndex=0, role="region", **{"aria-label":"Strategy preview table"},
        ),
        solve_summary,
    ])


def grid_columns(makers, *, archived=False, can_archive=False):
    # Text/numbers remain available to AG Grid; renderers only change presentation.
    specs = [("ID","display_id",68,None), ("Priority","priority",45,"DerivativeRfqPriority"),
             ("Time","time",64,None), ("Requester","requester",104,None),
             ("Underlying","underlying",116,"DerivativeRfqUnderlying"),
             ("Strategy","strategy",200,"DerivativeRfqStrategy"),
             ("Size","size_value",94,"DerivativeRfqTwoLine"),
             ("Maturity","expiry",112,"DerivativeRfqTwoLine"),
             ("Quote","quote_label",142,"DerivativeRfqCategory"),
             ("Timer","deadline",98,"DerivativeRfqTimer")]
    columns=[]
    for label,key,width,renderer in specs:
        col=dict(headerName=label,field=key,width=width,flex=0,minWidth=min(width,80),sortable=False,filter=False,resizable=False,
                 headerClass="dp-info-header",cellClass="dp-info-cell")
        if renderer:
            col["cellRenderer"]=renderer
        if key in ("display_id","priority","requester","time","underlying","strategy"):
            col["pinned"]="left"
        if key in ("size_value","expiry"):
            col["cellRendererParams"]={"secondary":"size_unit_label" if key=="size_value" else "borrow_label"}
        if key=="strategy":
            col["tooltipField"]="structure_text"
        if key=="requester":
            col["tooltipField"]="requester"
        if key=="display_id":
            # Keep the displayed version label separate from the numeric row key.
            col.update(colId="derivatives_trade_id", hide=False, lockPinned=True,
                       lockPosition="left", tooltipField=key)
        if key=="expiry":
            col["tooltipField"]="maturities_text"
        if key == "priority":
            col.update(sortable=True, editable=not archived, headerName="", headerTooltip="Priority",
                       tooltipField=key, cellClass="dp-info-cell dp-priority-cell",
                       comparator={"function": "derivativeRfqPriorityOrder(valueA, valueB)"},
                       cellEditor="agSelectCellEditor", cellEditorParams={"values": list(RFQ_PRIORITIES)})
        columns.append(col)
    columns.append(dict(headerName="Actions", colId="derivatives_actions", field="execution_status",
                        width=130 if archived or can_archive else 100,
                        minWidth=125 if archived or can_archive else 96, flex=0, sortable=False, filter=False, resizable=False,
                        headerClass="dp-info-header", cellClass="dp-info-cell",
                        cellRenderer="DerivativeRowActions", cellRendererParams={"canArchive": can_archive}))
    quotes=[]
    for index,maker in enumerate(makers):
        quotes.append(dict(headerName=maker,headerTooltip=maker,field="mm_"+maker,minWidth=80,flex=1,
            cellDataType=False,sortable=False,filter=False,resizable=False,cellRenderer="DerivativeRfqQuote",
            headerClass="dp-mm-header dp-mm-"+str(index%2)+(" dp-mm-first" if index==0 else ""),cellClass="dp-mm-cell"+(" dp-mm-first" if index==0 else ""),
            cellRendererParams={"maker":maker}))
    return [dict(headerName="RFQ Information",headerClass="dp-info-group",children=columns),
            dict(headerName="Market Maker Quotations",headerClass="dp-mm-group",children=quotes)]


def compact_leg(item,unit):
    sign="+" if item["direction"]=="Buy" else "−"
    ratio="" if item["ratio"]==100 else f"{item['ratio']/100:g}"
    strike="?" if item["solve"]=="Strike" else f"{item['strike']:g}" if item["strike"] is not None else "—"
    text=sign+ratio+item["option"][0]+strike
    if item["barrier"]!="None":
        level="?" if item["solve"]=="Barrier Level" else f"{item['level']:g}" if item["level"] is not None else "—"
        text+=" "+item["barrier"]+level
        if item["solve"]=="Rebate":
            text+=" R?"
        elif item["rebate"] is not None:
            text+=f" R{item['rebate']:g}"
    return text


def grid_rows(records, *, show_received=True):
    private_quote_fields = {"commentary"} if show_received else {"commentary", "received_rfq"}
    result=[]
    for d in records:
        selected=solved(d)
        expiry = d["saved_maturity"] or "—"
        active = active_solve_legs(d)
        category = "Linked" if len(solve_characteristics(active)) > 1 else (
            selected["solve"].replace(" Level", "") if selected else "Premium")
        target=(fmt(0 if d["zero"] else d["premium"],d["unit"])+" · ") if selected else ""
        structure_text = " / ".join(compact_leg(l, d["unit"]) for l in d["legs"])
        if len(active) > 1:
            structure_text += " · " + expected(d)
        if structure_text:
            structure_text += " (" + d["unit"].lower() + ")"
        size=d["size"]
        size_text=compact_size(size)
        result.append(dict(id=d["id"],rfq_id=d["id"],display_id=d.get("display_id", str(d["id"])),
            can_renew=d["closed"] and d.get("can_renew", False),prototype=True,persisted=True,time=d["time"],underlying=d["underlying"],
            strategy=d["strategy"],requester=d.get("requester") or "—",reference=d["reference"],legs=d["legs"],
            priority=d.get("priority", "Normal"), deadline=d.get("deadline"),
            structure_text=d.get("strategy_issue") or structure_text, rfq_text=d.get("rfq_text"),
            size_value=size,size_text=size_text,size_unit_label="Shares" if d["size_unit"]=="Shares" else "Financial",
            expiry=expiry,maturities_text=expiry,
            borrow_label="Sub. "+fmt(d["rate"]) if d["borrow"]=="Subsidized" else "Mkt Borrow" if d["borrow"]=="Market" else "Borrow N/A",
            quote_label=category if d["legs"] else "Mkt Color",target_label=target+d["side"].upper(),request_side=d["side"],closed=d["closed"],
            unit=d["unit"],quote_kind=expected(d),
            quote_makers=d.get("quote_makers", []), economic_solve=bool(selected),
            has_best_quote=any(q and q.get("best") is True for q in d["quotes"].values()),
            **{"mm_"+maker: {key: value for key, value in q.items() if key not in private_quote_fields} if q else q
               for maker,q in d["quotes"].items()}))
    return result


def quote_editor_layout():
    return dmc.Modal(id="dp-quote-modal", opened=False, title="Market maker quote", size="min(1120px, 94vw)",
                     centered=True, zIndex=2100, classNames={"content": "dp-quote-modal"}, children=[
        dcc.Store(id="dp-quote-context"),
        html.Div([
            html.Section(id="dp-quote-preview", className="dp-quote-panel dp-quote-preview"),
            html.Div([
                html.Section([
                    html.Div([
                        html.H3("Market maker response"),
                        html.Button("New Quote", id="dp-quote-new", type="button",
                                    className="dp-quote-new", style={"display": "none"}),
                    ], className="dp-quote-heading"),
                    field("Response", dmc.SegmentedControl(id="dp-quote-status", size="xs", data=[
                        {"value": "ACTIVE", "label": "Quote"}, {"value": "PASS", "label": "Pass"},
                    ], value="ACTIVE")),
                    html.Div([
                        html.Div([
                            field(html.Span(id="dp-quote-value-label"),
                                  dmc.NumberInput(id="dp-quote-value", value="", hideControls=True, min=0, size="xs")),
                            html.Div([
                                html.Div(field("Premium side", dmc.SegmentedControl(id="dp-quote-side", size="xs",
                                         data=["Bid", "Ask"])), id="dp-quote-premium-side"),
                                html.Div(field("Quote unit", dmc.SegmentedControl(id="dp-quote-unit", size="xs", data=[
                                    {"value": "Percentage", "label": "%"}, {"value": "Nominal", "label": "Nominal"},
                                ])), id="dp-quote-unit-field"),
                            ], className="dp-quote-format"),
                        ], className="dp-quote-terms"),
                        html.P(id="dp-quote-unit-warning", role="status", className="dp-quote-unit-warning"),
                        html.Div([
                            field("Delta (optional)", dmc.NumberInput(id="dp-quote-delta", value="", hideControls=True, size="xs",
                                  min=-PERCENT_DELTA_LIMIT, max=PERCENT_DELTA_LIMIT, clampBehavior="strict")),
                            field("Delta unit", dmc.SegmentedControl(id="dp-quote-delta-unit", size="xs",
                                  value="Percentage", data=[{"value": unit, "label": label} for unit, label in DELTA_UNITS.items()])),
                        ], className="dp-quote-delta"),
                        dmc.Checkbox(id="dp-quote-best", label="Mark as best quote", color="green", checked=False, size="xs"),
                    ], id="dp-quote-fields", className="dp-quote-fields"),
                ], className="dp-quote-panel dp-quote-response"),
                dmc.Textarea(id="dp-quote-commentary", label="Commentary", description="Optional · UGM only",
                             autosize=True, minRows=3, maxRows=7, size="sm", variant="default",
                             className="dp-quote-panel"),
                html.Div([
                    html.P(id="dp-quote-error", role="alert", className="dp-quote-error"),
                    html.Button("Save Quote", id="dp-quote-save", type="button", className="rfq-primary-btn"),
                ], className="dp-quote-footer"),
            ], className="dp-quote-form"),
        ], className="dp-quote-layout"),
    ])


layout=html.Div(id="rfq-derivatives-prototype",className="dp-page dp-embedded",style={"display":"none"},children=[
    quote_editor_layout(),
    dcc.Store(id="dp-timer-target"),
    dmc.Modal(id="dp-timer-modal", title="Quote Deadline", opened=False, size="xs", centered=True, zIndex=2100,
              children=[
                  dmc.TimePicker(id="dp-timer-value", label="São Paulo time", format="24h", withSeconds=False, size="sm"),
                  html.P(id="dp-timer-error", role="alert", className="dp-quote-error"),
                  dmc.Group([
                      dmc.Button("Remove deadline", id="dp-timer-remove", variant="subtle", size="xs"),
                      dmc.Button("Save deadline", id="dp-timer-save", size="xs"),
                  ], justify="space-between", mt="md"),
              ]),
    dcc.Store(id="dp-share-context"),
    dcc.Store(id="dp-share-selection-times"),
    dcc.Store(id="dp-saved-signature"),
    dmc.Modal(id="dp-share-modal", opened=False, size="60vw", centered=True, zIndex=2100,
              closeOnClickOutside=True, children=[
                  html.Div([
                      html.Div([
                          html.Section([
                              html.H3("Strategy Preview"),
                              html.Div(id="dp-share-preview"),
                          ], className="dp-share-panel dp-share-message"),
                          html.Section([
                              html.Div([html.H3("RFQ text"), html.Div([
                                  html.Button(DashIconify(icon="tabler:copy", width=15), id="dp-share-copy",
                                              type="button", title="Copy RFQ text", className="dp-share-copy",
                                              **{"aria-label": "Copy RFQ text"}),
                                  html.Span(id="dp-share-copy-status", role="status"),
                              ], className="dp-share-copy-control")], className="dp-share-heading"),
                              html.Pre(id="dp-share-text"),
                          ], className="dp-share-panel dp-share-message"),
                      ], className="dp-share-review"),
                      html.Section([
                          html.H3("Market makers"), html.P(id="dp-share-guidance"),
                          dcc.Checklist(id="dp-share-makers", className="dp-share-makers"),
                      ], className="dp-share-panel"),
                  ], className="dp-share-layout"),
                  html.P(id="dp-share-error", role="alert", className="dp-quote-error"),
              ]),
    dcc.Store(id="dp-archive-day"),
    dcc.Store(id="dp-renew-source"),
    dmc.Modal(id="dp-renew-modal", opened=False, title="Refresh Derivatives RFQ", size="min(760px, 94vw)", centered=True, zIndex=2050,
              children=html.Div([
                  html.Div(id="dp-renew-preview", className="dp-quote-panel"),
                  dmc.NumberInput(id="dp-renew-reference", label="Reference price",
                                  description="The other strategy terms carry over from the selected RFQ.",
                                  min=0, hideControls=True),
                  html.P(id="dp-renew-error", role="alert", className="dp-quote-error"),
                  dmc.Button("Create Refreshed RFQ", id="dp-renew-submit", style={"justifySelf": "end"}),
              ], className="dp-quote-form")),
    dcc.Store(id="dp-draft",data={"mode":"CREATE","data":blank()}),
    dcc.Store(id="dp-saved-records"),dcc.Store(id="dp-quote-revision"),dcc.Store(id="dp-priority-revision"),
    dcc.Store(id="dp-builder-signature"),dcc.Store(id="dp-copy-grid-result"),dcc.Store(id="dp-payoff-context"),dcc.Store(id="dp-ui-sync"),
    html.Div(className="dp-toolbar",children=[
        dmc.TextInput(id="dp-search",placeholder="Search underlying, strategy…",size="xs",w=235),
        html.Details([html.Summary("Market makers"),dcc.Checklist(id="dp-makers",options=[],value=[])],className="dp-makers-menu"),
    ]),
    html.Div(id="dp-grid-message",className="dp-muted",role="status"),
    html.Div(id="dp-create-status",className="dp-muted",role="status"),
    dcc.Store(id="dp-submit-feedback"),
    dcc.Store(id="dp-parse-request"),
    dcc.Store(id="dp-feedback-history"),
    dcc.Store(id="dp-submission-focus"),
    dcc.Interval(id="dp-submission-poll", interval=350, disabled=True),
    dmc.Modal(id="dp-modal",opened=False,title="New Derivatives RFQ",size="89vw",zIndex=2000,keepMounted=True,closeOnClickOutside=False,
        classNames={"content":"rfq-modal-content dp-modal-content","header":"rfq-modal-header dp-modal-header","body":"rfq-modal-body dp-modal-body"},children=[
            html.Div(id="dp-modal-workspace", children=[
                html.Div(id="dp-modal-columns",className="dp-modal-columns",children=[
                    html.Div(className="dp-modal-review",children=[
                        html.Section([html.H4([html.Span("✦",className="dp-ai-sparkles", **{"aria-hidden":"true"}), "AI Strategy Input"],className="dp-ai-heading"),dcc.Textarea(id="dp-text",rows=6,maxLength=MAX_TEXT_LENGTH,className="rfq-ai-textarea",
                            placeholder="Compra collar PETR4, ref 38.50, 100k ações, put 95%, call solve zero cost ask…"),
                            html.Div([html.Div([
                                html.Div([html.Span(className="rfq-ai-spinner", **{"aria-hidden":"true"}),
                                          "Parsing strategy. Results will appear shortly."],className="dp-ai-progress",role="status"),
                                html.Div(id="dp-ai-status",role="status",className="dp-ai-status"),
                            ]),html.Div([
                                html.Small(f"0 / {MAX_TEXT_LENGTH}",id="dp-text-count",className="dp-muted"),
                                html.Button([html.Span(className="dp-play-icon", **{"aria-hidden":"true"}), "Parse Strategy"],id="dp-parse",className="rfq-primary-btn"),
                            ],className="dp-ai-buttons")],className="dp-ai-actions")],
                            id="dp-ai-panel",className="dp-ai dp-top-panel"),
                        html.Section([html.H4("Strategy Preview"),html.Div(id="dp-preview")],className="dp-top-panel"),
                        html.Section(id="dp-payoff-panel",className="dp-payoff-panel dp-top-panel",children=[
                            html.H4("Expiry P/L preview"),
                            dcc.Store(id="dp-payoff-options"),
                            dcc.Store(id="dp-payoff-render"),
                            html.Div(id="dp-payoff",className="highcharts-light",style={"height":"275px","width":"100%","colorScheme":"light"}),
                            html.Div(className="dp-payoff-footer",children=[
                                html.Small([
                                    "Illustrative expiry P/L per underlying unit. Positive premium is paid; negative is received. Existing holdings use the reference price as the current P/L basis. Borrow, financing and transaction costs are excluded.",
                                    html.Span(id="dp-payoff-barrier-note"),
                                ],className="dp-muted"),
                                html.Div(id="dp-payoff-premium-wrap",children=field("Illustrative net premium paid (nominal / unit)",
                                    dmc.NumberInput(id="dp-payoff-premium",value=0,hideControls=True,size="xs",debounce=250))),
                            ]),
                            reveal_panel("dp-payoff-strike-wrap", False, field(html.Span("Illustrative SOLVE strike · chart only",id="dp-payoff-strike-label"),
                                dmc.NumberInput(id="dp-payoff-strike",value="",hideControls=True,size="xs",debounce=250))),
                        ]),
                    ]),
                    html.Div(id="dp-modal-editor",className="dp-modal-editor",children=[
                        html.Section([
                            html.H4("Strategy Builder"),
                            html.Div(id="dp-ai-concerns", className="dp-message", role="status"),
                            html.Fieldset(html.Div(id="dp-builder"),id="dp-builder-lock",className="dp-builder-lock"),
                        ],className="dp-top-panel"),
                        html.Div(id="dp-modal-message",className="dp-message",role="alert"),
                    ]),
                ]),
                html.Footer([
                    html.Fieldset([
                        field("Quote Deadline", dmc.TimePicker(id=cid("quote_deadline"), value="", format="24h",
                              withSeconds=False, clearable=True, size="xs"), "dp-deadline-field"),
                        field("Priority", dmc.SegmentedControl(id=cid("priority"), data=list(RFQ_PRIORITIES),
                              value="Normal", size="xs"), "dp-priority-field"),
                    ], id="dp-footer-lock", className="dp-builder-lock dp-footer-controls"),
                    html.Button("Close",id="dp-cancel",className="rfq-secondary-btn",style={"display":"none"}),
                    html.Button("Create RFQ",id="dp-create",className="rfq-primary-btn")],className="dp-footer"),
            ]),
            html.Div(html.Div([
                html.H3("Creating RFQ", id="dp-submission-title"),
                html.Div([html.Span(className="rfq-ai-spinner", **{"aria-hidden": "true"}),
                          html.Div(submission_step(0), id="dp-submission-stage", role="status",
                                   **{"aria-live": "polite", "aria-atomic": "true"})], className="dp-submission-progress"),
                html.Div(id="dp-submission-summary", className="dp-submission-summary"),
            ], className="dp-submission-card"), id="dp-submission-overlay", className="dp-submission-overlay",
                     hidden=True, tabIndex=-1, **{"aria-labelledby": "dp-submission-title"}),
        ]),
])


def show_grid(records, active, makers, current_user, execution_statuses=None):
    visible = [record for record in records if record["closed"] == (not active)]
    ugm = quote_edit_role(current_user)
    rows = grid_rows(visible, show_received=ugm)
    if not active:
        for row, record in zip(rows, visible):
            day = rfq_local_date(record.get("created_at"))
            row["rfq_archive_day"] = day.isoformat() if day else None
    from services.derivatives_execution.workflow import execution_eligible, execution_role

    execution = isinstance(current_user, dict) and execution_role(current_user)
    can_archive = active and ugm
    if execution:
        states = execution_statuses or {}
        for row, record in zip(rows, visible):
            recorded = states.get(str(row["id"]))
            requested_size = "qty" if record["size_unit"] == "Shares" else "volume"
            if recorded or execution_eligible({"strategy": record, requested_size: record["size"]}):
                row["execution_status"] = recorded or "Not started"
    if not active:
        rows.sort(key=lambda row: row["rfq_archive_day"] or "", reverse=True)
    return rows, grid_columns(makers, archived=not active, can_archive=can_archive)


@callback(Output("dp-priority-revision", "data"), Input("rfq-grid", "cellValueChanged"),
          State("rfq-tabs", "value"), State("current-user", "data"),
          prevent_initial_call=True)
def save_derivative_priority(changes, tab, user):
    if tab != "derivatives" or not current_profile(user, DATABASE_PATH):
        raise PreventUpdate
    updates = []
    for event in changes if isinstance(changes, list) else [changes] if changes else []:
        value = event.get("newValue", event.get("value"))
        identifier = (event.get("data") or {}).get("rfq_id")
        if event.get("colId") == "priority" and type(identifier) is int and value in RFQ_PRIORITIES:
            updates.append((value, identifier))
    if not updates:
        raise PreventUpdate
    with closing(sqlite3.connect(DATABASE_PATH)) as conn, conn:
        saved = conn.executemany("""
            UPDATE RFQ SET RFQ_PRIORITY=? WHERE RFQ_ID=? AND CLASS='Derivatives' AND TYPE='Mkt Color' AND FL_ACTIVE=1
        """, updates)
        if not saved.rowcount:
            raise PreventUpdate
    return datetime.now(LOCAL_TZ).isoformat()


@callback(Output("dp-timer-modal", "opened"), Output("dp-timer-target", "data"),
          Output("dp-timer-value", "value"), Output("dp-timer-error", "children"),
          Output("rfq-refresh", "data", allow_duplicate=True),
          Input("rfq-grid", "cellRendererData"), Input("dp-timer-save", "n_clicks"), Input("dp-timer-remove", "n_clicks"),
          State("dp-timer-target", "data"), State("dp-timer-modal", "opened"), State("dp-timer-value", "value"),
          State("rfq-tabs", "value"), State("current-user", "data"), State("rfq-refresh", "data"),
          prevent_initial_call=True)
def edit_derivative_deadline(event, _save, _remove, target, opened, value, tab, user, refresh):
    if tab != "derivatives" or not current_profile(user, DATABASE_PATH):
        raise PreventUpdate
    opening = ctx.triggered_id == "rfq-grid"
    if opening:
        request = (event or {}).get("value") or {}
        if request.get("action") != "deadline":
            raise PreventUpdate
        target = request.get("id")
    if type(target) is not int or (not opening and not opened):
        raise PreventUpdate
    try:
        with closing(sqlite3.connect(DATABASE_PATH)) as conn, conn:
            if not opening:
                conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("""
                SELECT DT_INPUT, RFQ_DEADLINE FROM RFQ
                WHERE RFQ_ID=? AND CLASS='Derivatives' AND TYPE='Mkt Color' AND FL_ACTIVE=1
            """, (target,)).fetchone()
            day = rfq_local_date(row[0]) if row else None
            if day != datetime.now(LOCAL_TZ).date():
                if opening:
                    raise PreventUpdate
                return no_update, no_update, no_update, "This RFQ is no longer active.", no_update
            if opening:
                deadline = local_stamp(row[1])
                return True, target, deadline.strftime("%H:%M") if deadline else "", "", no_update
            deadline = derivative_deadline(None if ctx.triggered_id == "dp-timer-remove" else value, day)
            conn.execute("UPDATE RFQ SET RFQ_DEADLINE=? WHERE RFQ_ID=?", (deadline, target))
    except (sqlite3.Error, ValueError) as exc:
        if opening:
            raise PreventUpdate
        message = str(exc) if isinstance(exc, ValueError) else "Could not save the quote deadline. Try again."
        return no_update, no_update, no_update, message, no_update
    return False, None, "", "", (refresh or 0) + 1


@callback(Output("dp-share-modal", "opened"), Output("dp-share-context", "data"),
          Output("dp-share-modal", "title"), Output("dp-share-text", "children"),
          Output("dp-share-preview", "children"),
          Output("dp-share-guidance", "children"),
          Output("dp-share-makers", "options"), Output("dp-share-makers", "value"),
          Output("dp-share-error", "children"), Output("dp-quote-revision", "data", allow_duplicate=True),
          Input("rfq-grid", "cellRendererData"), Input("dp-share-modal", "opened"),
          State("dp-share-context", "data"), State("dp-share-makers", "value"), State("dp-share-selection-times", "data"),
          State("rfq-tabs", "value"), State("current-user", "data"), prevent_initial_call=True)
def share_derivative_rfq(event, opened, context, selected, selection_times, tab, user):
    profile = current_profile(user, DATABASE_PATH)
    if tab != "derivatives" or not profile:
        raise PreventUpdate
    request = (event or {}).get("value") or {}
    opening = ctx.triggered_id == "rfq-grid"
    if opening:
        if request.get("action") != "share" or type(request.get("id")) is not int:
            raise PreventUpdate
        identifier = request["id"]
    else:
        if opened or not context or not context.get("editable") or not quote_edit_role(profile):
            raise PreventUpdate
        identifier = context["id"]
    now = datetime.now(LOCAL_TZ)
    try:
        with closing(sqlite3.connect(DATABASE_PATH, timeout=10)) as conn, conn:
            if not opening:
                conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("""
                SELECT DT_INPUT, FL_ACTIVE, RFQ_STR, RFQ_ROOT_ID, RFQ_VERSION, STR_RESPONSE, RFQ_JSON
                FROM RFQ WHERE RFQ_ID = ? AND CLASS = 'Derivatives' AND TYPE = 'Mkt Color'
            """, (identifier,)).fetchone()
            if not row or not row[2]:
                raise PreventUpdate
            active = row[1] and rfq_local_date(row[0]) == now.date()
            editable = bool(active and quote_edit_role(profile))
            makers = configured_makers(conn)
            entries = response_entries(row[5])
            saved = rfq_recipients(entries)
            if opening:
                initial = sorted(saved & makers)
                context = {"id": identifier, "editable": editable, "initial": initial, "opened_at": now.isoformat()}
                options = [{"label": maker, "value": maker, "disabled": not editable} for maker in sorted(makers)]
                label = derivative_rfq_label(identifier, row[3], row[4])
                guidance = "Selections are saved when you close." if editable else "Market makers selected for this RFQ."
                try:
                    strategy = unpack_strategy(json.loads(row[6] or "null"), saved=True)
                    summary = preview(draft_from_strategy(strategy))
                except (ValueError, TypeError):
                    summary = html.P("No saved strategy preview is available for this RFQ.")
                return (True, context, f"Share RFQ {label}", normalize_barrier_description(row[2]), summary,
                        guidance, options, initial, "", no_update)
            if not editable:
                return no_update, None, *([no_update] * 8)
            initial = set(context["initial"]) & makers
            checked = set(selected or []) & makers
            updated = (saved | (checked - initial)) - (initial - checked)
            timestamps = (selection_times or {}).get("times", {}) if (
                (selection_times or {}).get("opened_at") == context.get("opened_at")
            ) else {}
            marked_at = {}
            for maker in (checked - initial) & (updated - saved):
                stamp = now
                try:
                    captured = datetime.fromisoformat(timestamps.get(maker, ""))
                    if captured.tzinfo is not None:
                        stamp = captured.astimezone(LOCAL_TZ)
                except (ValueError, TypeError):
                    pass
                marked_at[maker] = stamp.isoformat(timespec="milliseconds")
            before = json.dumps(entries, ensure_ascii=False)
            set_rfq_recipients(entries, makers, updated, marked_at=marked_at)
            after = json.dumps(entries, ensure_ascii=False)
            changed = before != after
            if changed:
                conn.execute("UPDATE RFQ SET STR_RESPONSE = ? WHERE RFQ_ID = ?", (after, identifier))
                capture_quote_notices(conn, identifier, now)
    except sqlite3.Error:
        logger.exception("Could not load or save RFQ market-maker selections")
        if opening:
            raise PreventUpdate
        return True, *([no_update] * 7), "Could not save market-maker selections. Close to try again.", no_update
    return no_update, None, *([no_update] * 7), datetime.now(LOCAL_TZ).isoformat() if changed else no_update


clientside_callback(ClientsideFunction("derivativeRfq", "copySharedRfq"),
                    Output("dp-share-copy-status", "children"), Input("dp-share-copy", "n_clicks"),
                    Input("dp-share-context", "data"), State("dp-share-text", "children"),
                    prevent_initial_call=True)
clientside_callback(ClientsideFunction("derivativeRfq", "trackSharedRfqSelections"),
                    Output("dp-share-selection-times", "data"), Input("dp-share-makers", "value"),
                    Input("dp-share-context", "data"), State("dp-share-selection-times", "data"),
                    prevent_initial_call=True)




@callback(Output("dp-draft","data"),Output("dp-modal","opened"),
          Output("dp-submit-feedback","data"),Output("dp-create-status","children"),Output("dp-ai-status","children"),
          Input("rfq-create-btn","n_clicks"),Input("rfq-grid","cellRendererData"),
          Input("dp-cancel","n_clicks"),
          Input("dp-add","n_clicks",allow_optional=True),
          Input({"type":"dp-delete","leg":ALL},"n_clicks"),
          State("dp-draft","data"),
          State("dp-text","value"),State("rfq-tabs","value"),
          State("dp-saved-records","data"),prevent_initial_call=True)
def interact(_new,event,_cancel,_add,deletes,draft,text,tab,saved_records):
    if tab!="derivatives":
        raise PreventUpdate
    trigger=ctx.triggered_id
    if trigger=="dp-cancel":
        if not draft or draft.get("mode") != "VIEW":
            raise PreventUpdate
        return no_update,False,None,no_update,""
    if trigger=="rfq-create-btn":
        return {"mode":"CREATE","data":blank()},True,None,no_update,""
    if trigger=="rfq-grid":
        value=(event or {}).get("value") or {}
        if value.get("action") in ("execute", "quote", "renew", "share", "archive", "deadline"):
            raise PreventUpdate
        row=next((r for r in (saved_records or []) if r["id"]==value.get("id")),None)
        if not row:
            raise PreventUpdate
        return {"mode":"VIEW","data":row},True,None,no_update,""
    if not draft or draft.get("mode")!="CREATE":
        raise PreventUpdate
    d=deepcopy(draft["data"])
    d["text"]=text or ""
    if trigger=="dp-add":
        d["legs"].append(leg(maturity=d["general_maturity"]) if d.get("general_maturity") else leg())
    elif isinstance(trigger,dict) and trigger["type"] == "dp-delete":
        if not any(deletes or []):
            raise PreventUpdate
        d["legs"]=[item for item in d["legs"] if item["id"]!=trigger["leg"]]
        if not solved(d):
            d.update(premium=None,zero=False,side=None)
    else:
        raise PreventUpdate
    return {"mode":"CREATE","data":d},no_update,no_update,no_update,no_update


def read_renewal_source(rfq_id):
    if type(rfq_id) is not int:
        raise ValueError("Select an archived derivatives RFQ.")
    with closing(sqlite3.connect(DATABASE_PATH)) as conn:
        row = conn.execute("""
            SELECT DT_INPUT, RFQ_JSON, COALESCE(RFQ_ROOT_ID, RFQ_ID), RFQ_VERSION
            FROM RFQ WHERE RFQ_ID = ? AND CLASS = 'Derivatives' AND TYPE = 'Mkt Color'
        """, (rfq_id,)).fetchone()
    day = rfq_local_date(row[0]) if row else None
    if day is None or day >= datetime.now(LOCAL_TZ).date():
        raise ValueError("Only RFQs from a previous São Paulo trading date can be refreshed.")
    strategy = unpack_strategy(json.loads(row[1] or "null"), saved=True)
    if not strategy.get("legs"):
        raise ValueError("The archived RFQ has no saved option legs.")
    return strategy, row[2], row[3]


@callback(Output("dp-renew-modal", "opened"), Output("dp-renew-modal", "title"),
          Output("dp-renew-source", "data"), Output("dp-renew-reference", "value"),
          Output("dp-renew-preview", "children"), Output("dp-renew-error", "children"),
          Input("rfq-grid", "cellRendererData"), State("rfq-tabs", "value"), State("current-user", "data"),
          prevent_initial_call=True)
def open_renewal(event, tab, user):
    request = (event or {}).get("value") or {}
    if tab != "derivatives" or request.get("action") != "renew" or not current_profile(user, DATABASE_PATH):
        raise PreventUpdate
    identifier = request.get("id")
    try:
        strategy, root, version = read_renewal_source(identifier)
    except (ValueError, sqlite3.Error):
        raise PreventUpdate
    label = derivative_rfq_label(identifier, root if version is not None else None, version)
    summary = [
        html.P(f"{strategy['underlying']} · {strategy['strategy']}", className="dp-quote-strategy"),
        preview(draft_from_strategy(strategy), common_terms=True),
    ]
    return True, f"Refresh RFQ {label}", identifier, strategy["reference"], summary, ""


@callback(Output("dp-renew-modal", "opened", allow_duplicate=True),
          Output("dp-renew-error", "children", allow_duplicate=True),
          Output("dp-create-status", "children", allow_duplicate=True),
          Output("rfq-active-switch", "checked", allow_duplicate=True),
          Output("rfq-activity-btn", "aria-pressed", allow_duplicate=True),
          Input("dp-renew-submit", "n_clicks"), State("dp-renew-source", "data"),
          State("dp-renew-reference", "value"), State("rfq-tabs", "value"),
          State("current-user", "data"), prevent_initial_call=True,
          running=[(Output("dp-renew-submit", "loading"), True, False),
                   (Output("dp-renew-modal", "closeOnClickOutside"), False, True),
                   (Output("dp-renew-modal", "closeOnEscape"), False, True),
                   (Output("dp-renew-modal", "withCloseButton"), False, True)])
def renew_derivative_rfq(clicks, source, reference, tab, user):
    if not clicks or tab != "derivatives" or not (profile := current_profile(user, DATABASE_PATH)):
        raise PreventUpdate
    try:
        strategy, root, _version = read_renewal_source(source)
        strategy["reference"] = None if reference == "" else reference
        warnings, prepared = validate_rfq_submission(draft_from_strategy(strategy))
        if warnings:
            raise ValueError(" ".join(warnings.values()))
        _, maturity = prepared
        requester = profile["user"]
        classification = strategy.get("classification")
        if classification is None:
            classification = classify_derivative_rfq(strategy, requester)
        rfq_json = {"result": {**economic_terms(strategy), "classification": classification},
                    "concerns": strategy["concerns"]}
        identifier = reserve_derivative_rfq_id()
        text = draft_derivative_rfq_text(rfq_json, requester, identifier)
        label = insert_derivative_rfq(rfq_json, maturity, requester, text, identifier, root_id=root)
    except ValueError as exc:
        return no_update, str(exc), no_update, no_update, no_update
    except (AIError, LookupError, sqlite3.Error):
        logger.exception("Could not refresh derivatives RFQ")
        return no_update, "Could not refresh the RFQ. Try again.", no_update, no_update, no_update
    return False, "", f"RFQ {label} created.", True, False


@callback(
    Output("dp-modal", "opened", allow_duplicate=True),
    Output("dp-submit-feedback", "data", allow_duplicate=True),
    Output("dp-create-status", "children", allow_duplicate=True),
    Output("dp-ai-status", "children", allow_duplicate=True),
    Input("dp-create", "n_clicks"), State("dp-draft", "data"), State("rfq-tabs", "value"),
    State("current-user", "data"), prevent_initial_call=True,
    running=[
        (Output("dp-submission-overlay", "hidden"), False, True),
        (Output("dp-submission-poll", "disabled"), False, True),
        (Output("dp-create", "disabled"), True, False),
        (Output("dp-modal", "closeOnEscape"), False, True),
        (Output("dp-modal", "withCloseButton"), False, True),
        (Output("dp-modal", "overlayProps"), {"blur": 3}, {}),
    ],
)
def create_derivative_rfq(clicks, draft, tab, current_user):
    if not clicks or tab != "derivatives" or not draft or draft.get("mode") != "CREATE":
        raise PreventUpdate
    data = draft["data"]
    draft_id = data["id"]
    feedback = {"draft_id": draft_id}
    with _submission_lock:
        if draft_id in _submission_phases:
            raise PreventUpdate
        _submission_phases[draft_id] = 0
    try:
        requester = (current_profile(current_user, DATABASE_PATH) or {}).get("user")
        if not requester:
            return no_update, {**feedback, "error": "Sign in before creating an RFQ."}, no_update, no_update
        warnings, prepared = validate_rfq_submission(data)
        if warnings:
            return no_update, {**feedback, "warnings": list(warnings.items())}, no_update, no_update
        with _submission_lock:
            _submission_phases[draft_id] = 1
        try:
            strategy, maturity = prepared
            classification = classify_derivative_rfq(strategy, requester)
        except (AIError, LookupError, ValueError, sqlite3.Error) as exc:
            logger.warning("Could not classify derivatives RFQ (%s)", type(exc).__name__)
            return no_update, {**feedback, "error": "Could not classify the RFQ. Review the strategy and try again."}, no_update, no_update
        with _submission_lock:
            _submission_phases[draft_id] = 2
        rfq_json = {"result": {**economic_terms(strategy), "classification": classification},
                    "concerns": strategy["concerns"]}
        try:
            rfq_id = reserve_derivative_rfq_id()
            rfq_text = draft_derivative_rfq_text(rfq_json, requester, rfq_id)
        except LookupError:
            return no_update, {**feedback, "error": f"No active RFQ text prompt is configured for rfq/{RFQ_TEXT_PROMPT_KEY}."}, no_update, no_update
        except ValueError as exc:
            return no_update, {**feedback, "error": str(exc)}, no_update, no_update
        except (AIError, sqlite3.Error) as exc:
            logger.warning("Could not draft derivatives RFQ text (%s)", type(exc).__name__)
            return no_update, {**feedback, "error": "Could not draft the RFQ text. Please try again."}, no_update, no_update
        with _submission_lock:
            _submission_phases[draft_id] = 3
        try:
            insert_derivative_rfq(rfq_json, maturity, requester, rfq_text, rfq_id,
                                  deadline=data.get("quote_deadline"), priority=data.get("priority", "Normal"))
        except sqlite3.Error:
            logger.exception("Could not save derivatives RFQ")
            return no_update, {**feedback, "error": "Could not save the RFQ. Please try again."}, no_update, no_update
        return False, None, f"RFQ {rfq_id} created.", ""
    finally:
        with _submission_lock:
            _submission_phases.pop(draft_id, None)


@callback(Output("dp-submission-stage", "children"), Output("dp-submission-stage", "data-phase"),
          Input("dp-submission-poll", "n_intervals"), Input("dp-submission-poll", "disabled"),
          State("dp-draft", "data"), State("dp-submission-stage", "data-phase"), prevent_initial_call=True)
def show_submission_stage(_tick, disabled, draft, previous):
    phase = 0
    if not disabled and draft:
        with _submission_lock:
            phase = _submission_phases.get(draft["data"]["id"])
        if phase is None:
            raise PreventUpdate
    if str(phase) == previous:
        raise PreventUpdate
    return submission_step(phase), str(phase)


@callback(Output("dp-submission-summary", "children"), Input("dp-draft", "data"))
def show_submission_summary(draft):
    return submission_summary(draft["data"]) if draft and draft["mode"] == "CREATE" else None


clientside_callback(ClientsideFunction("derivativeRfq", "submissionFocus"),
                    Output("dp-submission-focus", "data"), Input("dp-submission-overlay", "hidden"))


@callback(Output("dp-modal-message", "children"), Output("dp-feedback-history", "data"),
          Input("dp-submit-feedback", "data"), Input("dp-draft", "data"), State("dp-feedback-history", "data"))
def render_submission_feedback(feedback, draft, history):
    if not feedback or not draft or draft["mode"] != "CREATE" or feedback["draft_id"] != draft["data"]["id"]:
        return None, None
    draft_id = feedback["draft_id"]
    tracked = dict(history["warnings"]) if history and history["draft_id"] == draft_id else {}
    if "warnings" in feedback or tracked:
        current, prepared = validate_rfq_submission(draft["data"])
        for key, message in feedback.get("warnings", []):
            tracked.setdefault(key, message)
        tracked.update(current)
    else:
        current = {}
        prepared = None
    # Strategy validation runs after the individual fields pass, so its previous warning stays open until checked again.
    if "strategy" in tracked and current and "strategy" not in current and prepared is None:
        current["strategy"] = tracked["strategy"]

    def item(message, resolved=False):
        return html.Li([
            html.Span("✓" if resolved else "•", className="dp-warning-mark", **{"aria-hidden":"true"}),
            html.Span(message),
        ], className="dp-warning-item dp-warning-resolved" if resolved else "dp-warning-item",
           **{"aria-label": ("Resolved: " if resolved else "Warning: ") + message})

    error = feedback.get("error")
    items = [item(error)] if error else []
    items += [item(message, key not in current) for key, message in tracked.items()]
    return html.Div([
        html.Span("⚠︎", className="dp-warning-icon", **{"aria-hidden":"true"}),
        html.Div([
            html.Strong("Review before creating the RFQ" if error or current else "All warnings resolved"),
            html.Ul(items, className="dp-warning-list"),
        ]),
    ], className="dp-warning-card"), {"draft_id":draft_id,"warnings":list(tracked.items())}


@callback(
    Output("dp-draft","data",allow_duplicate=True),
    Output("dp-submit-feedback","data",allow_duplicate=True),
    Output("dp-parse-request","data"),
    Input("dp-parse","n_clicks"), State("dp-text","value"), State("dp-modal","opened"),
    State("rfq-tabs","value"), State("dp-draft","data"), prevent_initial_call=True,
)
def start_derivative_parse(clicks, text, opened, tab, draft):
    if not clicks or not opened or tab != "derivatives" or not draft or draft.get("mode") != "CREATE":
        raise PreventUpdate
    data = blank()
    data.update(id=draft["data"]["id"], text=text or "")
    for name in ("priority", "quote_deadline"):
        if name in draft["data"]:
            data[name] = draft["data"][name]
    fresh = {"mode":"CREATE", "data":data}
    return fresh, None, fresh


@callback(
    Output("dp-draft","data",allow_duplicate=True),
    Output("dp-ai-status","children",allow_duplicate=True),
    Input("dp-parse-request","data"), State("current-user","data"),
    State("dp-modal","opened"), State("rfq-tabs","value"),
    prevent_initial_call=True,
    running=[
        (Output("dp-ai-panel","aria-busy"),"true","false"),
        (Output("dp-parse","disabled"),True,False),
        (Output("dp-text","disabled"),True,False),
        (Output("dp-create","disabled"),True,False),
        (Output("dp-cancel","disabled"),True,False),
        (Output("dp-builder-lock","disabled"),True,False),
        (Output("dp-footer-lock","disabled"),True,False),
        (Output("dp-modal","closeOnEscape"),False,True),
        (Output("dp-modal","withCloseButton"),False,True),
    ],
)
def parse_derivative_strategy(draft, current_user, opened, tab):
    if not opened or tab != "derivatives" or not draft or draft.get("mode") != "CREATE":
        raise PreventUpdate
    text = draft["data"]["text"]
    profile = current_profile(current_user, DATABASE_PATH)
    if not profile:
        return no_update, "Sign in before parsing a strategy."
    if not isinstance(text, str) or not text.strip():
        return no_update, "Enter a strategy description to parse."
    if len(text.encode("utf-16-le", errors="surrogatepass")) // 2 > MAX_TEXT_LENGTH:
        return no_update, f"Keep the description within {MAX_TEXT_LENGTH:,} characters."

    try:
        prompt = PromptStore(DATABASE_PATH).get_active("rfq", PROMPT_KEY)
        result = OpenAIService(database_path=DATABASE_PATH).extract(
            prompt=prompt, schema=STRATEGY_SCHEMA, schema_name="derivative_strategy",
            payload={"request_text": text.strip()},
            audit_context={"username": profile["user"], "form_type": "derivatives", "text": text},
        )
    except AIConfigurationError:
        logger.warning("Derivatives strategy AI is not configured")
        return no_update, "AI parsing is unavailable. You can fill the strategy manually."
    except LookupError:
        return no_update, "No active Parse Strategy prompt is configured. You can fill the strategy manually."
    except (AIError, sqlite3.Error) as exc:
        logger.warning("Derivatives strategy AI request failed (%s)", type(exc).__name__)
        return no_update, str(exc) if isinstance(exc, AIError) else "AI parsing is temporarily unavailable."

    strategy = None
    try:
        strategy = unpack_strategy(result.data)
        if strategy["result"] == "failed":
            raise ValueError(strategy["concerns"][0] if strategy["concerns"] else
                             "Describe one strategy with at least one option leg, including Buy or Sell and Call or Put.")
        data = draft_from_strategy(strategy)
    except ValueError as exc:
        if result.log_id is not None:
            try:
                AIRequestLog(DATABASE_PATH).mark_invalid(result.log_id, error_type="InvalidStrategy", message=str(exc))
            except sqlite3.Error:
                logger.exception("Could not record derivatives strategy validation failure")
        if strategy and strategy["concerns"]:
            return {**draft, "data": {**draft["data"], "concerns": strategy["concerns"]}}, str(exc)
        return no_update, str(exc)

    data.update(id=draft["data"]["id"], text=text)
    for name in ("priority", "quote_deadline"):
        if name in draft["data"]:
            data[name] = draft["data"][name]
    count = len(data["legs"])
    partial = strategy["result"] == "partial"
    return {"mode": "CREATE", "data": data}, html.Div([
        html.Span("⚠︎" if partial else "✓",className="dp-warning-mark" if partial else "dp-ai-check", **{"aria-hidden":"true"}),
        html.Strong("Strategy Partially Implemented" if partial else "Strategy Implemented"),
        html.Small(f"{count} option {'leg' if count == 1 else 'legs'} filled. Review the strategy before creating the RFQ.",className="dp-muted"),
    ],className="dp-ai-success")


@callback(Output("dp-ai-concerns", "children"), Input("dp-draft", "data"))
def show_ai_concerns(draft):
    if not draft or draft["mode"] != "CREATE" or not draft["data"].get("concerns"):
        return None
    return html.Div([
        html.Span("⚠︎", className="dp-warning-icon", **{"aria-hidden": "true"}),
        html.Div([
            html.Strong("AI concerns"),
            html.Ul([html.Li([
                html.Span("•", className="dp-warning-mark", **{"aria-hidden": "true"}),
                html.Span(concern),
            ], className="dp-warning-item") for concern in draft["data"]["concerns"]], className="dp-warning-list"),
        ]),
    ], className="dp-warning-card")


@callback(Output("dp-preview","children"),Output("dp-modal","title"),Output("dp-text","readOnly"),
          Output("dp-text","value"),Output("dp-parse","style"),Output("dp-create","style"),
          Output("dp-cancel","style"),Output("dp-modal-columns","style"),
          Output("dp-modal-editor","style"),Output("dp-payoff-panel","style"),Output("dp-ai-panel","style"),
          Input("dp-draft","data"),State("dp-text","value"))
def refresh_preview(draft,current_text):
    readonly=draft["mode"]=="VIEW"
    d=draft["data"]
    summary_only = d.get("persisted") and not d["legs"]
    hidden = {"display":"none"} if summary_only else {}
    columns_style = {"gridTemplateColumns":"minmax(0,1fr)"} if summary_only else {}
    title = "View Derivatives RFQ" if readonly else "New Derivatives RFQ"
    if readonly and d.get("persisted"):
        title += f" · {d.get('display_id', d['id'])}"
    return (preview(d),title,readonly,
            d["text"] if readonly or not d["text"] else no_update,
            {"display":"none"} if readonly else {},{"display":"none"} if readonly else {},
            {} if readonly else {"display":"none"},
            columns_style,hidden,hidden,{"display":"none"} if d.get("persisted") else {})


clientside_callback(
    f"function(text) {{ return (text || '').length + ' / {MAX_TEXT_LENGTH}'; }}",
    Output("dp-text-count","children"), Input("dp-text","value"),
)


@callback(Output("dp-builder","children"),Output("dp-builder-signature","data"),Input("dp-draft","data"),State("dp-builder-signature","data"))
def refresh_builder(draft,previous):
    d=draft["data"]
    signature=[draft["mode"],d["id"],d["unit"],[l["id"] for l in d["legs"]]]
    if signature==previous:
        raise PreventUpdate
    return strategy_builder(d,draft["mode"]=="VIEW"),signature


@callback(Output("dp-quote-modal", "opened"), Output("dp-quote-modal", "title"),
          Output("dp-quote-context", "data"), Output("dp-quote-status", "value"),
          Output("dp-quote-value", "value"), Output("dp-quote-value-label", "children"),
          Output("dp-quote-unit", "value"),
          Output("dp-quote-side", "value"), Output("dp-quote-premium-side", "style"),
          Output("dp-quote-delta", "value"), Output("dp-quote-delta-unit", "value"),
          Output("dp-quote-best", "checked"), Output("dp-quote-commentary", "value"),
          Output("dp-quote-preview", "children"), Output("dp-quote-error", "children"),
          Output("dp-quote-new", "style"),
          Input("rfq-grid", "cellRendererData"), Input("dp-quote-modal", "opened"), Input("dp-quote-new", "n_clicks"),
          State("dp-quote-context", "data"), State("rfq-tabs", "value"), State("current-user", "data"),
          State("dp-saved-records", "data"), prevent_initial_call=True)
def open_quote_editor(event, opened, _new, previous, tab, user, saved):
    trigger = ctx.triggered_id
    hidden = {"display": "none"}
    if trigger == "dp-quote-modal":
        if opened:
            raise PreventUpdate
        return (False, "Market maker quote", None, "ACTIVE", "", "", None, "", {},
                "", "Percentage", False, "", None, "", hidden)
    if trigger == "dp-quote-new":
        if not opened or not previous:
            raise PreventUpdate
        request = {**previous, "action": "quote", "mode": "new"}
    else:
        request = (event or {}).get("value") or {}
    if tab != "derivatives" or request.get("action") != "quote":
        raise PreventUpdate
    if not quote_edit_role(current_profile(user, DATABASE_PATH)):
        raise PreventUpdate
    rfq_id, maker = request.get("id"), request.get("maker")
    row = next((row for row in (saved or []) if row["id"] == rfq_id), None)
    if (row is None or row["closed"] or rfq_local_date(row.get("created_at")) != datetime.now(LOCAL_TZ).date()
            or maker not in row["quote_makers"]):
        raise PreventUpdate
    saved_quote = row["quotes"].get(maker) or {}
    editing = request.get("mode") != "new" and saved_quote.get("status") in ("ACTIVE", "PASS")
    quote = saved_quote if editing else {}
    has_solve = bool(solved(row))
    context = {"id": rfq_id, "maker": maker, "revision": saved_quote.get("revision"), "requested_unit": row["unit"],
               "mode": "edit" if editing else "new"}
    summary = [
        html.H3("Strategy Preview"),
        html.P(" · ".join(text for text in (row["underlying"], row["strategy"]) if text),
               className="dp-quote-strategy"),
        preview(row),
    ]
    title = "Edit Quote" if editing else "New Quote"
    # Empty strings keep Mantine's numeric controls blank instead of retaining their last value.
    value, delta = quote.get("value"), quote.get("delta")
    return (True, f"{title} · {maker} · RFQ {row.get('display_id', rfq_id)}", context, quote.get("status", "ACTIVE"),
            "" if value is None else value, expected(row), quote.get("unit") or row["unit"],
            quote.get("side") or "", hidden if has_solve else {},
            "" if delta is None else delta, normalize_delta_unit(quote.get("delta_unit")), quote.get("best") is True,
            quote.get("commentary", ""), summary, "", {} if editing else hidden)


@callback(Output("dp-quote-unit-field", "data-mismatch"), Output("dp-quote-unit-warning", "children"),
          Input("dp-quote-unit", "value"), Input("dp-quote-context", "data"))
def show_quote_unit_difference(unit, context):
    requested = (context or {}).get("requested_unit")
    labels = {"Percentage": "%", "Nominal": "nominal"}
    if unit not in labels or requested not in labels or unit == requested:
        return "false", ""
    return "true", (f"The requester asked for {labels[requested]}. This quote will be recorded in {labels[unit]}. "
                    "Enter the market maker’s value as quoted.")


@callback(Output("dp-quote-delta", "min"), Output("dp-quote-delta", "max"),
          Output("dp-quote-delta", "clampBehavior"), Input("dp-quote-delta-unit", "value"))
def quote_delta_bounds(unit):
    if unit == "Percentage":
        return -PERCENT_DELTA_LIMIT, PERCENT_DELTA_LIMIT, "strict"
    return None, None, "none"


@callback(Output("dp-quote-fields", "style"), Input("dp-quote-status", "value"))
def show_quote_fields(status):
    return {"display": "none"} if status == "PASS" else {}


@callback(Output("dp-quote-modal", "opened", allow_duplicate=True), Output("dp-quote-revision", "data"),
          Output("dp-grid-message", "children"),
          Output("dp-quote-error", "children", allow_duplicate=True),
          Input("dp-quote-save", "n_clicks"), State("dp-quote-context", "data"),
          State("dp-quote-status", "value"), State("dp-quote-value", "value"), State("dp-quote-unit", "value"),
          State("dp-quote-side", "value"), State("dp-quote-delta", "value"), State("dp-quote-delta-unit", "value"),
          State("dp-quote-best", "checked"), State("dp-quote-commentary", "value"),
          State("rfq-tabs", "value"), State("current-user", "data"),
          prevent_initial_call=True,
          running=[(Output("dp-quote-save", "disabled"), True, False),
                   (Output("dp-quote-new", "disabled"), True, False),
                   (Output("dp-quote-modal", "closeOnEscape"), False, True),
                   (Output("dp-quote-modal", "closeOnClickOutside"), False, True),
                   (Output("dp-quote-modal", "withCloseButton"), False, True)])
def submit_quote_editor(clicks, context, status, value, unit, side, delta, delta_unit, best, commentary, tab, user):
    if not clicks or tab != "derivatives" or not context:
        raise PreventUpdate
    profile = current_profile(user, DATABASE_PATH)
    if not quote_edit_role(profile):
        return no_update, no_update, no_update, "Your profile cannot edit derivatives quotes."
    rfq_id, maker = context["id"], context["maker"]
    if type(rfq_id) is not int:
        raise PreventUpdate
    quote = dict(status=status, value=value, unit=unit, side=side, delta=delta, delta_unit=delta_unit,
                 best=best, commentary=commentary)
    try:
        save_quote(DATABASE_PATH, rfq_id, maker, quote, profile, expected_revision=context.get("revision"))
    except (ValueError, sqlite3.Error) as exc:
        message = str(exc) if isinstance(exc, ValueError) else "The market maker response could not be saved. Try again."
        return no_update, datetime.now(LOCAL_TZ).isoformat(), no_update, message
    return False, datetime.now(LOCAL_TZ).isoformat(), "Market maker response saved.", ""


@callback(Output("rfq-derivatives-prototype","style"),Output("rfq-grid","dashGridOptions"),Output("rfq-grid","className"),
          Output("rfq-page","className"),Output("rfq-grid","style"),
          Input("rfq-tabs","value"),Input("dp-search","value"))
def configure_derivatives_tab(tab,search):
    options={"singleClickEdit":True,"stopEditingWhenCellsLoseFocus":True,
             "rowHeight":42,"headerHeight":32,"groupHeaderHeight":30,"quickFilterText":"",
             "rowClassRules":{"rfq-archive-day-start":{"function":"isRfqArchiveDayStart(params)"}}}
    if tab=="derivatives":
        options.update(rowHeight=58,headerHeight=32,groupHeaderHeight=30,quickFilterText=search or "")
        options["rowClassRules"]["dp-row-best"] = {"function": "params.data && params.data.has_best_quote"}
    visible={} if tab=="derivatives" else {"display":"none"}
    return visible,options,"ag-theme-alpine rfq-grid dp-grid" + ("" if tab=="derivatives" else " rfq-bond-grid"), \
        "page-container rfq-page"+(" dp-rfq-page" if tab=="derivatives" else ""), \
        {"height":"704px" if tab=="derivatives" else "672px"}

@callback(Output("dp-payoff-options","data"),Output("dp-payoff-premium-wrap","style"),Output("dp-payoff-strike-wrap","data-expanded"),Output("dp-payoff-strike-label","children"),Output("dp-payoff-barrier-note","children"),
          Input("dp-draft","data"),Input("dp-payoff-premium","value"),Input("dp-payoff-strike","value"))
def refresh_payoff(draft,premium,strike):
    data=draft["data"]
    characteristics = solve_characteristics(active_solve_legs(data))
    solve = " + ".join(characteristics).lower()
    fixed_premium=solve and (data.get("zero") or isinstance(data.get("premium"),(int,float)))
    return payoff_chart_options(data,premium,strike), {"display":"none"} if fixed_premium else {}, \
        "true" if solve else "false", \
        "Illustrative SOLVE "+(solve or "value")+" ("+("%" if data["unit"]=="Percentage" else "nominal")+") · chart only", \
        " The chart treats every barrier as European and checks it only at expiry." if any(l["barrier"]!="None" for l in data["legs"]) else ""


clientside_callback(ClientsideFunction(namespace="highcharts", function_name="renderDerivativePayoff"),
    Output("dp-payoff-render","data"), Input("dp-payoff-options","data"), Input("dp-modal","opened"))


@callback(Output("dp-payoff-premium","value"),Output("dp-payoff-strike","value"),Output("dp-payoff-context","data"),
          Input("dp-draft","data"),State("dp-payoff-context","data"))
def reset_payoff_assumptions(draft,previous):
    data=draft["data"]
    context = [data["id"], data["unit"], list(solve_characteristics(active_solve_legs(data)))]
    if context==previous:
        raise PreventUpdate
    return 0,"",context


clientside_callback(ClientsideFunction(namespace="derivativeRfq",function_name="applyFields"),
    Output("dp-draft","data",allow_duplicate=True),
    Input({"type":"dp-field","field":ALL,"leg":ALL},"value"),
    Input({"type":"dp-zero","leg":ALL},"checked"),
    Input({"type":"dp-leg-toggle","field":ALL,"leg":ALL},"checked"),
    State({"type":"dp-field","field":ALL,"leg":ALL},"id"),
    State({"type":"dp-zero","leg":ALL},"id"),State("dp-draft","data"),State("dp-text","value"),
    State({"type":"dp-leg-toggle","field":ALL,"leg":ALL},"id"),
    prevent_initial_call=True)

clientside_callback(ClientsideFunction(namespace="derivativeRfq",function_name="syncForm"),
    Output("dp-ui-sync","data"),Input("dp-draft","data"),Input("dp-builder-signature","data"),
    State({"type":"dp-field","field":ALL,"leg":ALL},"id"),
    State({"type":"dp-field","field":ALL,"leg":ALL},"value"),
    State({"type":"dp-zero","leg":ALL},"id"),State({"type":"dp-zero","leg":ALL},"checked"),
    State({"type":"dp-leg-toggle","field":ALL,"leg":ALL},"id"),
    State({"type":"dp-leg-toggle","field":ALL,"leg":ALL},"checked"),State("dp-ui-sync","data"))


