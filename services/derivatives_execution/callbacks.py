"""Wire the RFQ execution modal to the transaction service."""

import logging
import sqlite3
from time import time_ns

from dash import ClientsideFunction, Input, Output, State, callback, clientside_callback, ctx, html, no_update
from dash.exceptions import PreventUpdate

from services.access import DATABASE_PATH, current_profile
from services.derivatives_solves import linked_final_fields

from .grids import FIELD_LABELS, clipboard, columns, display_number, footer, grid_rows, metrics, reference_row, row_action_column, sum_field
from .layout import (ACTIONS, HIDDEN, STEP_NAMES, SUBTITLES, TITLES, best_quote_card, empty_state, final_detail, history, original_card, quote_card, saved_notes, stat,
                     step_label)
from .workflow import (STATES, accepted_quote, apply, best_quote, can_operate, can_return, execution_eligible, execution_role,
                       snapshot, source_key, status, statuses)

logger = logging.getLogger(__name__)


def display(show):
    return {} if show else HIDDEN


def selection_ids(selection):
    if isinstance(selection, dict):
        return selection.get("ids") or []
    return [row["id"] for row in (selection or [])]


def signed_class(value):
    return "ex-positive" if value is not None and value > 0 else "ex-negative" if value is not None and value < 0 else ""


def cell_edits(edits, current):
    versions, fields = {}, {}
    for item in edits if isinstance(edits, list) else [edits] if edits else []:
        row = item.get("data") or {}
        identifier = row.get("id")
        if identifier in current and row.get("version") == current[identifier]["version"]:
            versions[identifier] = row["version"]
            fields.setdefault(identifier, {})[item["colId"]] = item.get("newValue", item.get("value", row.get(item["colId"])))
    return versions, fields


@callback(Output("ex-modal", "opened"), Output("ex-context", "data"), Output("ex-step", "value"),
          Output("ex-revision", "data"), Output("ex-feedback", "children"),
          Output("ex-invalid-edit", "data"), Output("ex-focus-request", "data"),
          Input("rfq-grid", "cellRendererData"), Input("rfq-tabs", "value"), Input("current-user", "data"),
          Input("ex-grid", "cellValueChanged"), Input("ex-grid", "cellRendererData"),
          Input("ex-confirm-request", "data"),
          *[Input(f"ex-{action}", "n_clicks") for action in ("add", "add-first", "fill-delta")],
          State("ex-modal", "opened"), State("ex-context", "data"), State("ex-step", "value"),
          State("ex-grid", "selectedRows"), State("ex-grid", "rowData"), State("ex-note", "value"), State("ex-best-quote", "data"),
          State("ex-note-context", "data"),
          prevent_initial_call=True)
def execute(event, asset, user, edits, row_action, confirmation, _add, _add_first, _fill_delta,
            opened, context, stage, selection, rows, note, source, note_context):
    trigger = "ex-confirm-request" if "ex-confirm-request.data" in ctx.triggered_prop_ids else ctx.triggered_id
    if trigger in ("rfq-tabs", "current-user"):
        if not opened:
            raise PreventUpdate
        return False, None, "0", no_update, "", None, None
    if asset != "derivatives":
        raise PreventUpdate
    profile = current_profile(user, DATABASE_PATH)
    if not execution_role(profile):
        raise PreventUpdate
    if trigger == "rfq-grid":
        clicked = (event or {}).get("value") or {}
        if clicked.get("action") != "execute" or type(clicked.get("id")) is not int:
            raise PreventUpdate
        try:
            data = snapshot(DATABASE_PATH, clicked["id"], profile)
        except (ValueError, sqlite3.Error):
            raise PreventUpdate
        step = max((STATES.index(a["state"]) for a in data["allocations"] if a["state"] != STATES[-1]),
                   default=4 if data["allocations"] else 0)
        return True, {"id": clicked["id"], "open": time_ns()}, str(step), time_ns(), "", None, None
    if not opened or not context:
        raise PreventUpdate
    step = int(stage)
    rfq_id = context["id"]
    current = {r["id"]: r for r in (rows or []) if r.get("editable")}
    versions = {identifier: current[identifier]["version"] for identifier in selection_ids(selection) if identifier in current}
    fields = {}
    action = trigger.removeprefix("ex-")
    if action == "add-first":
        action = "add"
    try:
        if trigger == "ex-grid":
            if ctx.triggered[0]["prop_id"].endswith("cellRendererData"):
                item = (row_action or {}).get("value") or {}
                target = next((row for row in (rows or []) if row["id"] == item.get("id")), None)
                if not target or target["state"] != STATES[step] or (step == 0 and not target["editable"]):
                    raise PreventUpdate
                action = "delete" if step == 0 else "return"
                versions = {target["id"]: item.get("version")}
                if action == "return" and target["id"] not in selection_ids(selection):
                    note = None
            else:
                if step == 4 or not edits:
                    raise PreventUpdate
                action = "edit"
                versions, fields = cell_edits(edits, current)
                if not versions:
                    raise PreventUpdate
        elif action == "confirm-request":
            if not confirmation or confirmation["open"] != context["open"] or confirmation["stage"] != stage:
                raise PreventUpdate
            action = "confirm"
            versions = {row["id"]: row["version"] for row in confirmation["rows"]}
            fields = {row["id"]: row["edits"] for row in confirmation["rows"] if row.get("edits")}
        elif action == "add":
            fields = {"source": source}
        elif action == "fill-delta" and step == 1:
            action = "fill"
            versions = {r["id"]: r["version"] for r in current.values() if r.get("executed") in (None, "")
                        and r.get("requested") is not None}
        if step == 4 and action != "return":
            raise PreventUpdate
        notes_allowed = (action == "confirm" and can_operate(execution_role(profile), step)
                         or action == "return" and can_return(execution_role(profile), step))
        if notes_allowed and note and note_context != note_key(context, step, versions):
            raise ValueError("Review the notes for the selected accounts before continuing.")
        if action == "confirm" and len(versions) > 1 and not (note or "").strip():
            note = None
        updated = apply(DATABASE_PATH, rfq_id, profile, action, step=step, versions=versions, fields=fields, note=note)
    except (ValueError, sqlite3.Error) as exc:
        if isinstance(exc, sqlite3.Error):
            logger.exception("Could not update derivative execution")
        message = str(exc) if isinstance(exc, ValueError) else "The change could not be saved. Try again."
        invalid = {"fields": {identifier: list(changes) for identifier, changes in fields.items()}, "message": message} if action == "edit" else None
        return no_update, no_update, no_update, time_ns(), message, invalid, None
    next_step = str(step + 1) if action == "confirm" else no_update
    if action == "return":
        next_step = str(step - 1)
    return (no_update, no_update, next_step, time_ns(), "", None,
            updated["allocations"][-1]["id"] if action == "add" else None)


def note_key(context, step, identifiers):
    return {"open": context["open"], "step": step, "ids": sorted(identifiers)}


@callback(Output("ex-note", "value"), Output("ex-note", "disabled"), Output("ex-note-label", "children"),
          Output("ex-note-context", "data"),
          Input("ex-context", "data"), Input("ex-step", "value"), Input("ex-grid", "selectedRows"),
          Input("ex-rendered", "data"), State("ex-grid", "rowData"), State("ex-note-context", "data"))
def allocation_note(context, stage, selection, rendered, rows, previous):
    step = int(stage or "0")
    label = "Return notes (optional)" if step == 4 else f"{STEP_NAMES[step]} notes (optional)"
    if not context or not rendered or rendered["open"] != context["open"] or rendered["stage"] != step:
        return "", True, label, None
    selected = set(selection_ids(selection))
    eligible = [row for row in (rows or []) if row["id"] in selected and row["state"] == STATES[step]
                and (row["editable"] or step == 4)]
    if not eligible:
        return "", True, label, None
    key = note_key(context, step, (row["id"] for row in eligible))
    if key == previous:
        raise PreventUpdate
    notes = {row.get("step_notes", {}).get(STATES[step], "") for row in eligible}
    if len(notes) > 1:
        label += " · Leave blank to keep individual notes"
    return (notes.pop() if len(notes) == 1 and step != 4 else ""), False, label, key


clientside_callback(ClientsideFunction("derivativeExecution", "confirm"), Output("ex-confirm-request", "data"),
                    Input("ex-confirm", "n_clicks"), State("ex-context", "data"), State("ex-step", "value"),
                    prevent_initial_call=True)
clientside_callback(ClientsideFunction("derivativeExecution", "poll"), Output("ex-poll", "data"),
                    Input("ex-interval", "n_intervals"), State("ex-modal", "opened"))
clientside_callback(ClientsideFunction("derivativeExecution", "focusDraft"), Output("ex-focused-draft", "data"),
                    Input("ex-focus-request", "data"), Input("ex-grid", "rowData"),
                    State("ex-focused-draft", "data"), State("ex-step", "value"))
clientside_callback(ClientsideFunction("derivativeExecution", "originalText"), Output("ex-copy-final", "content"),
                    Input("ex-final-draft", "data"))


@callback(Output("ex-grid-statuses", "data"), Input("ex-interval", "n_intervals"), Input("ex-revision", "data"),
          Input("rfq-tabs", "value"), Input("current-user", "data"), State("ex-grid-statuses", "data"))
def refresh_statuses(_tick, _revision, asset, user, previous):
    if asset != "derivatives" or not execution_role(current_profile(user, DATABASE_PATH)):
        return {} if previous else no_update
    try:
        results = statuses(DATABASE_PATH)
    except sqlite3.Error:
        logger.exception("Could not load derivative execution statuses")
        raise PreventUpdate
    return results if results != previous else no_update


@callback(Output("ex-identity", "children"), Output("ex-original", "children"),
          Output("ex-quote", "children"),
          Output("ex-best-quote", "data"), Output("ex-history", "children"),
          Output("ex-header-rendered", "data"), Output("ex-status-card", "children"), Output("ex-saved-notes", "children"),
          Output("ex-original-collapsed", "children"), Output("ex-quote-collapsed", "children"),
          *[Output(f"ex-tab-{index}", "children") for index in range(5)],
          Input("ex-context", "data"), Input("ex-revision", "data"), Input("ex-poll", "data"),
          State("ex-modal", "opened"), State("current-user", "data"), State("ex-header-rendered", "data"), prevent_initial_call=True)
def header(context, _revision, _poll, opened, user, rendered):
    if not context or not opened:
        raise PreventUpdate
    profile = current_profile(user, DATABASE_PATH)
    if not execution_role(profile):
        raise PreventUpdate
    data = snapshot(DATABASE_PATH, context["id"], profile)
    first = "ex-context.data" in ctx.triggered_prop_ids or not rendered or rendered.get("open") != context["open"]
    selected = best_quote(data)
    source = source_key(selected) if selected else None
    counts = [sum(row["state"] == state for row in data["allocations"]) for state in STATES]
    signature = [data["id"], source if not data["id"] else None, counts, len(data["events"])]
    if not first and rendered.get("signature") == signature:
        raise PreventUpdate
    original = data["original"]
    strategy = original["strategy"] or {}
    eligible = execution_eligible(original)
    preview = data["quote"]
    problem = ""
    if preview is None and eligible and selected:
        try:
            preview = accepted_quote(data, source)
        except ValueError as exc:
            problem = str(exc)
    execution_status = {"Not started": "Not Started", "In Execution": "In Progress", "Completed": "Completed"}[
        status(data["allocations"], data["id"])]
    display_id = original.get("display_id") or f"{data['rfq_id']:04d}"
    identity = " · ".join(part for part in (f"#RFQ-ID-{display_id}#",
                          f"EX-{data['id']:04d}" if data["id"] else None, original["ticker"], strategy.get("strategy")) if part)
    status_card = html.Span(execution_status, className="ex-pill", **{"data-status": execution_status})
    card = original_card(data) if first else no_update
    quote = quote_card(data, preview) if preview else best_quote_card(selected, problem)
    if not data["id"] and not eligible:
        quote = html.P("Execution requires a saved strategy and a positive RFQ size.", className="ex-muted")
    return (identity, card, quote, source if preview and not data["id"] else None,
            history(data),
            {"open": context["open"], "signature": signature},
            status_card, saved_notes(data["allocations"]), original["ticker"], (preview or selected or {}).get("maker", "Waiting for quote"),
            *[step_label(i, data["allocations"]) for i in range(5)])


@callback(Output("ex-workspace", "style"), Output("ex-grid", "columnDefs"), Output("ex-grid", "rowData"),
          Output("ex-grid", "dashGridOptions"), Output("ex-grid", "selectedRows"), Output("ex-rendered", "data"),
          Output("ex-step-title", "children"), Output("ex-step-subtitle", "children"), Output("ex-kpis", "children"),
          Output("ex-step-badge", "children"), Output("ex-discrepancy", "children"), Output("ex-summary-toolbar", "style"),
          Output("ex-add-wrap", "style"), Output("ex-copy-wrap", "data-empty"), Output("ex-copy-grid", "content"),
          Output("ex-copy-grid", "title"), Output("ex-copy-grid-label", "children"), Output("ex-action", "style"),
          Output("ex-confirm", "children"), Output("ex-detail-wrap", "style"),
          Output("ex-detail-select", "data"), Output("ex-revenue", "children"),
          Output("ex-grid", "style"), Output("ex-grid", "className"), Output("ex-empty", "style"), Output("ex-add-first", "style"),
          Output("ex-empty-message", "children"), Output("ex-add", "disabled"), Output("ex-note-wrap", "style"),
          Output("ex-delta-toolbar", "style"), Output("ex-delta-pending", "children"), Output("ex-fill-delta", "disabled"),
          Output("ex-grid-guidance", "children"),
          Output("ex-empty", "data-stage"), Output("ex-empty-icon", "children"), Output("ex-empty-title", "children"),
          Output("ex-detail-select", "disabled"), Output("ex-kpis", "data-stage"),
          Output("ex-linked-info", "children"), Output("ex-pending-info", "children"),
          Output("ex-confirm", "style"),
          Input("ex-context", "data"), Input("ex-step", "value"), Input("ex-revision", "data"), Input("ex-poll", "data"),
          Input("ex-best-quote", "data"),
          Input("ex-invalid-edit", "data"), State("ex-modal", "opened"),
          State("current-user", "data"), State("ex-rendered", "data"), State("ex-grid", "selectedRows"),
          prevent_initial_call=True)
def render(context, stage, _revision, _poll, best_source, invalid_edit, opened, user, previous, selection):
    if not context or not opened:
        raise PreventUpdate
    profile = current_profile(user, DATABASE_PATH)
    role = execution_role(profile)
    if not role:
        raise PreventUpdate
    step = int(stage)
    data = snapshot(DATABASE_PATH, context["id"], profile)
    strategy = data["original"]["strategy"] or {"legs": []}
    quote = data["quote"] or {}
    if step == 2 and not quote and best_source:
        try:
            quote = accepted_quote(data, best_source)
        except ValueError:
            pass
    writable = can_operate(role, step)
    same = previous and previous["open"] == context["open"] and previous.get("stage") == step
    if ctx.triggered_id == "ex-poll" and same and previous["version"] == data["version"]:
        raise PreventUpdate
    rows = grid_rows(data, step, writable)
    is_empty = not rows
    cols = columns(step, strategy, writable, empty_accounts=is_empty and step == 0)
    return_allowed = can_return(role, step)
    if return_allowed:
        cols.append(row_action_column(STEP_NAMES[step - 1], completed_only=step == 4, pinned=step != 1))
    valid = {r["id"] for r in rows if r["ready"] and r["editable"]}
    old_valid = set((previous or {}).get("valid", [])) if same else set()
    old_selection = set(selection_ids(selection)) if same else set()
    if step == 4:
        confirmed = [r["id"] for r in rows if r["confirmed_terms"]]
        selected = old_selection & set(confirmed)
        if not selected and confirmed:
            selected = {confirmed[0]}
    else:
        selected = (valid - old_valid) | (old_selection & {r["id"] for r in rows if r["editable"]})
    state = dict(open=context["open"], stage=step, version=data["version"], valid=sorted(valid))
    row_height, header_height, group_height = 36, 42, 28
    grid_options = dict(rowHeight=row_height, headerHeight=header_height, groupHeaderHeight=group_height, stopEditingWhenCellsLoseFocus=True,
                        domLayout="autoHeight" if step == 4 else "normal",
                        singleClickEdit=True, enterNavigatesVerticallyAfterEdit=True, animateRows=False, suppressScrollOnNewData=True,
                        context={"executionInvalidEdit": invalid_edit or {}},
                        pinnedTopRowData=[reference_row(strategy, quote)] if step == 2 and quote else [],
                        pinnedBottomRowData=footer(rows, step) if rows and step > 2 else [],
                        suppressNoRowsOverlay=True, suppressRowHoverHighlight=True, suppressMovableColumns=True,
                        suppressHeaderFocus=True)
    if writable and rows:
        grid_options["selectionColumnDef"] = {"width": 36, "minWidth": 36, "maxWidth": 36, "pinned": "left", "resizable": False}
        grid_options["rowSelection"] = dict(mode="multiRow", headerCheckbox=False, enableClickSelection=False, hideDisabledCheckboxes=True,
                                            checkboxes={"function": "params.data && params.data.editable && !params.node.rowPinned"},
                                            isRowSelectable={"function": "params.data && params.data.editable && !params.rowPinned"})
    elif step == 4:
        grid_options["rowSelection"] = dict(mode="singleRow", checkboxes=False, enableClickSelection=True,
                                            isRowSelectable={"function": "Boolean(params.data?.confirmed_terms)"})
    kpis, revenue, discrepancy, badge = [], [], "", ""
    if step == 0:
        allocated = sum_field(rows, "size")
        kpis = [stat("Allocated Size", f"{allocated:,.0f}"),
                stat("Trade Delta", f"{sum_field(rows, 'requested'):,.0f}"),
                stat("Allocations", len(rows))]
        original_qty = data["original"]["qty"]
        if rows and original_qty is None:
            discrepancy = f"Original RFQ: R$ {display_number(data['original']['volume'], 2)}. Enter the base options for each account."
        elif rows and allocated != original_qty:
            discrepancy = f"Original RFQ: {display_number(original_qty, 0)} shares · Allocated: {display_number(allocated, 0)} base options."
        if rows and quote.get("size") is not None and allocated != sum_field([quote], "size"):
            discrepancy += f" Quoted size: {display_number(quote['size'], 0)} options."
    elif step == 1:
        balance = sum_field(rows, "balance")
        kpis = [stat("Delta Requested", f"{sum_field(rows, 'requested'):,.0f}"),
                stat("Delta Executed", f"{sum_field(rows, 'executed'):,.0f}"),
                stat("Delta Balance", f"{balance:,.0f}", "ex-attention" if balance else "ex-positive" if rows else "")]
    elif step == 2:
        badge = f"{sum(row['state'] == STATES[step] for row in rows)} pending"
    elif step == 4:
        size, complete, weighted, gross = metrics(data["allocations"])
        kpis = [stat("Completed Size", display_number(size, 0)),
                stat("Completed Allocations", f"{complete}/{len(data['allocations'])}")]
        if rows:
            revenue = [stat("Gross Revenue", "R$ " + display_number(gross, 2), signed_class(gross)),
                       stat("Avg. Unit Revenue", display_number(weighted, 2), signed_class(weighted))]
    title = SUBTITLES[step]
    copy_label = "Copy Summary" if step == 4 else "Copy Grid"
    can_add = can_operate(role, 0) and (bool(data["id"]) or bool(best_source))
    header_space = header_height + (group_height if step in (1, 2) else 0) + 16
    visible_row_count = len(rows) + len(grid_options["pinnedTopRowData"]) + len(grid_options["pinnedBottomRowData"])
    grid_height = f"{min(header_space + row_height * visible_row_count, 360)}px"
    empty_icon, empty_title, empty_message = empty_state(step, can_add)
    delta_pending = sum(row["state"] == STATES[1] for row in rows) if step == 1 else 0
    can_fill_delta = writable and any(row.get("editable") and row.get("executed") in (None, "")
                                     and row.get("requested") is not None for row in rows)
    completed_guidance = {1: "All available delta executions are confirmed.", 2: "All available final terms are confirmed.",
                          3: "All available crosses are confirmed."}
    if rows and step in completed_guidance and all(row["locked"] for row in rows):
        guidance = completed_guidance[step]
    else:
        guidance = {1: "A partial delta fill reduces the suggested option size. You can edit Executed Size before confirming.",
                    2: "Enter all final financial terms in nominal values."}.get(step, "")
    linked = linked_final_fields(strategy) if step == 2 else ()
    linked_info = f"Shared {FIELD_LABELS[linked[0].split('_')[-1]].lower()} · The option legs remain linked." if len(linked) > 1 else ""
    pending_info = ""
    if step == 2:
        missing = {
            FIELD_LABELS.get(field.split("_")[-1], "market-maker premium")
            for row in rows if row["state"] == STATES[2]
            for field, value in row.items()
            if value is None and (field.startswith("leg_") or field == "mm_premium")
        }
        if missing:
            pending_info = "Confirm the final " + ", ".join(sorted(term.lower() for term in missing)) + " with the market maker."
    confirmed_options = [{"label": r["account"], "value": r["id"]}
                         for r in rows if STATES.index(r["state"]) >= 3] if step == 4 else []
    grid_signature = [writable, is_empty, invalid_edit, grid_options["pinnedTopRowData"], grid_options["pinnedBottomRowData"]]
    state.update(empty=is_empty, grid_signature=grid_signature)
    options = no_update if same and previous.get("grid_signature") == grid_signature else grid_options
    selected_output = no_update if same and selected == old_selection else {"ids": sorted(selected)}
    summary_return = return_allowed and step == 4 and any(row["state"] == STATES[4] for row in rows)
    return ({}, no_update if same and previous.get("empty") == is_empty else cols, rows, options,
            selected_output, state, TITLES[step], title, kpis, badge,
            discrepancy, display(step == 4), display(writable and step == 0), str(is_empty).lower(),
            clipboard(cols, rows) if rows else "", copy_label, copy_label,
            display(writable or summary_return), ACTIONS[step] if step < 4 else "",
            display(step == 4),
            confirmed_options,
            revenue, {"width": "100%"} if step == 4 else {"height": grid_height, "width": "100%"},
            "ag-theme-alpine ex-grid" + (" ex-grid-inputs", " ex-grid-inputs", " ex-grid-terms", " ex-grid-cross", " ex-grid-summary")[step],
            display(is_empty), display(is_empty and step == 0 and can_add), empty_message, not can_add,
            display((writable and (step == 0 or bool(rows))) or summary_return),
            display(step == 1), f"{delta_pending} allocation{'s' if delta_pending != 1 else ''} awaiting delta",
            not can_fill_delta, guidance,
            str(step), empty_icon, empty_title, not confirmed_options, str(step), linked_info, pending_info,
            display(writable))


@callback(Output("ex-confirm", "disabled"), Input("ex-grid", "selectedRows"), Input("ex-grid", "rowData"),
          Input("ex-grid", "eventData"))
def confirm_disabled(selection, rows, editor):
    selected = set(selection_ids(selection))
    active = (editor or {}).get("data") or {}
    for row in rows or []:
        if not row["editable"]:
            continue
        chosen = row["id"] in selected
        if chosen and row["ready"]:
            return False
        if (chosen or not row["ready"]) and active == {key: row[key] for key in ("id", "state", "version")}:
            return False
    return True


@callback(Output("ex-detail-select", "value"), Output("ex-detail", "children"), Output("ex-final-draft", "data"),
          Output("ex-copy-final-wrap", "style"),
          Output("ex-grid", "selectedRows", allow_duplicate=True), Input("ex-grid", "selectedRows"),
          Input("ex-detail-select", "value"), Input("ex-rendered", "data"), State("ex-grid", "rowData"),
          State("ex-context", "data"), State("current-user", "data"), prevent_initial_call=True)
def details(selection, selected_id, rendered, rows, context, user):
    if not context or not rendered or rendered.get("stage") != 4 or rendered.get("open") != context["open"]:
        raise PreventUpdate
    rows_by_id = {r["id"]: r for r in (rows or [])}
    confirmed = [identifier for identifier, row in rows_by_id.items() if STATES.index(row["state"]) >= 3]
    selected_in_grid = next(iter(selection_ids(selection)), None)
    if ctx.triggered_id == "ex-detail-select" and selected_id in rows_by_id:
        identifier = selected_id
    elif selected_in_grid in rows_by_id:
        identifier = selected_in_grid
    else:
        identifier = next(iter(confirmed), None)
    data = snapshot(DATABASE_PATH, context["id"], current_profile(user, DATABASE_PATH))
    row = next((a for a in data["allocations"] if a["id"] == identifier), None)
    detail, draft = final_detail(data, row)
    selected = {"ids": [identifier]} if identifier and identifier != selected_in_grid else no_update
    dropdown_value = identifier if identifier in confirmed else None
    return dropdown_value if selected_id != dropdown_value else no_update, detail, draft, display(bool(draft)), selected
