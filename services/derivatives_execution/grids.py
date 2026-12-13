"""Shared column definitions, totals and clipboard output for execution grids."""

from collections import Counter

from services.derivatives_solves import SOLVE_FIELDS, linked_final_fields

from .calculations import ZERO, decimal_value, leg_fields, rounded, stored
from .workflow import ACCOUNT_TYPE_LABELS, STATES, STATE_LABELS, is_ready

FIELD_LABELS = {"strike": "Strike", "level": "Barrier", "rebate": "Rebate"}


def fmt(value, digits=4):
    if value is None or value == "":
        return "—"
    return display_number(value, digits).translate(str.maketrans(",.", ".,"))


def display_number(value, digits=4):
    return "—" if value in (None, "") else f"{rounded(decimal_value(value), digits):,.{digits}f}"


def premium(value, side, digits=4):
    return display_number(value, digits) + (" " + side if side else "")


def sum_field(rows, field):
    return sum((decimal_value(row[field]) for row in rows if row.get(field) not in (None, "")), ZERO)


def metrics(rows):
    completed = [row for row in rows if row["state"] == STATES[-1]]
    size = sum_field(completed, "executed_size")
    gross = sum_field(completed, "revenue")
    return size, len(completed), rounded(gross / size) if size else None, gross


def col(field, title, *, edit=False, digits=None, choices=None, pin=False, extra_class=None, width=110):
    column = dict(field=field, headerName=title, minWidth=width, width=width, cellDataType=False)
    if edit:
        condition = "executionEditable(params)"
        column.update(editable={"function": condition}, cellRenderer="ExecutionInputCell",
                      valueSetter={"function": "executionSetDraftValue(params)"},
                      cellClassRules={"ex-cell-editable": condition, "ex-invalid-edit": "Boolean(executionInvalidMessage(params))"},
                      tooltipValueGetter={"function": "executionInvalidMessage(params)"})
    if digits is not None:
        column.update(type="numericColumn", context={"executionDigits": digits},
                      valueFormatter={"function": f"executionNumber(params, {digits}, true)"},
                      comparator={"function": "executionCompare(valueA, valueB)"})
    else:
        column["valueFormatter"] = {"function": "params.value == null ? '—' : params.value"}
    if choices:
        column.update(cellEditor="agSelectCellEditor", cellEditorParams={"values": ["", *choices]})
    if pin:
        column["pinned"] = "left"
    if extra_class:
        column["cellClass"] = extra_class
    return column


def row_action_column(return_to=None, *, completed_only=False, pinned=True):
    return dict(colId="row_action", headerName="", cellRenderer="ExecutionDeleteCell",
                cellRendererParams={"returnTo": return_to, "completedOnly": completed_only}, sortable=False, resizable=False,
                width=44, flex=0, pinned="right" if pinned else None, suppressHeaderMenuButton=True)


def columns(step, strategy, writable, *, empty_accounts=False):
    account = col("account", "APS Account", edit=writable and step == 0, pin=step in (1, 2), width=120 if step in (0, 3) else 110)
    size = col("size", "Option Size" if step == 0 else "Requested Size", digits=0,
               edit=writable and step == 0, pin=step == 2, width=100)
    filled_size = col("executed_size", "Executed Size", digits=0, edit=writable and step == 1, pin=step == 2, width=100)
    requested = col("requested", "Trade Delta", digits=0, width=90)
    delta_type = col("delta_type", "Delta Execution" if step == 0 else "Execution Method", edit=writable and step == 0,
                     choices=ACCOUNT_TYPE_LABELS.values(), width=140 if step == 0 else 120)
    limit = col("limit", "Limit Price", edit=writable and step == 0, digits=4, width=110 if step == 0 else 95)
    average = col("average", "Delta Avg. Price", edit=writable and step == 1, digits=4 if step < 2 else 2, pin=step == 2,
                  width=100 if step == 2 else 110)
    average["wrapHeaderText"] = True
    executed = col("executed", "Executed Delta", edit=writable and step == 1, digits=0, width=125 if step == 1 else 120)
    mm = col("mm_display", "MM Premium", extra_class="ex-reference", width=105)
    state = col("display_status", "Status", width=155 if step == 4 else 110)
    state.update(flex=1, cellRenderer="ExecutionStatusCell", tooltipField="display_status")
    if step == 0:
        cross_delta = col("cross_delta_with_mm", "Cross delta w/ mkt mkr", width=130)
        cross_delta.update(cellRenderer="agCheckboxCellRenderer", cellDataType="boolean", cellClass="ex-cross-delta",
                           editable={"function": "executionEditable(params)"} if writable else False,
                           valueSetter={"function": "executionSetDraftValue(params)"})
        for column, minimum, flex in ((account, 56, 1.1), (size, 42, 0.8), (delta_type, 80, 1.4),
                                      (limit, 52, 1), (cross_delta, 103, 1.25), (requested, 66, .9), (state, 53, 1)):
            column.update(minWidth=minimum, flex=flex)
            column["wrapHeaderText"] = True
        result = [account, size, delta_type, limit, cross_delta, requested, state]
        if empty_accounts:
            return result
        if writable:
            result.append(row_action_column())
        return result
    if step == 1:
        balance = col("balance", "Delta Balance", digits=0, width=78)
        balance["cellClassRules"] = {"ex-attention": "params.value != null && Number(params.value) !== 0"}
        for column, minimum in ((account, 82), (size, 73), (requested, 66), (delta_type, 94), (limit, 65),
                                (executed, 71), (average, 90), (balance, 61), (filled_size, 73), (state, 88)):
            column.update(minWidth=minimum, flex=1, wrapHeaderText=True)
        instructions = group("Execution Instructions", size, requested, delta_type, limit)
        results = group("Execution Results", executed, average, balance, filled_size, state)
        instructions["headerClass"] = "ex-delta-instructions"
        results["headerClass"] = "ex-delta-results"
        return [account, instructions, results]
    if step == 2:
        for column, width in ((account, 70), (size, 68), (filled_size, 68), (average, 72)):
            column.update(width=width, minWidth=width, wrapHeaderText=True)
        executed.update(headerName="Delta Exec.", width=64, minWidth=64, pinned="left", wrapHeaderText=True)
        state.update(minWidth=75, flex=1.2, suppressSpanHeaderHeight=True)
        base = [group("Allocation", account, size, filled_size, executed, average)]
        linked = linked_final_fields(strategy)
        for index, leg in enumerate(strategy["legs"]):
            title = f"L{index + 1} · {leg['direction']} {leg['option']}" + (f" {leg['barrier']}" if leg["barrier"] != "None" else "")
            fields = []
            for key in leg_fields(leg):
                field = f"leg_{index}_{key}"
                shared = len(linked) > 1 and field in linked
                label = FIELD_LABELS[key] + (" · Linked" if shared else "")
                cell_class = "ex-term-number"
                if not shared and SOLVE_FIELDS.get(leg["solve"]) == key:
                    cell_class += " ex-solve"
                fields.append(col(field, label, edit=writable and field not in linked[1:], digits=2,
                                  width=54 if key == "rebate" else 58, extra_class=cell_class))
                fields[-1]["flex"] = 1
                if shared:
                    fields[-1]["context"]["sharedTerm"] = True
                    fields[-1]["cellRenderer"] = "ExecutionInputCell"
                fields[-1].setdefault("cellClassRules", {})["ex-unresolved"] = "params.data?.state === 'AWAITING_FINAL_TERMS' && params.value == null"
            group_def = group(title, *fields)
            group_def["headerClass"] = "ex-leg-group-a" if index % 2 == 0 else "ex-leg-group-b"
            group_def["headerTooltip"] = " · ".join(str(value) for value in (
                title, f"{leg['ratio']}%" if leg.get("ratio") is not None else None, leg.get("maturity"),
                leg.get("exercise_style"), leg.get("observation") if leg["barrier"] != "None" else None,
            ) if value)
            for column in fields:
                column["headerTooltip"] = group_def["headerTooltip"]
            base.append(group_def)
        premium_col = col("mm_premium", "Final Premium", edit=writable, digits=2, width=71, extra_class="ex-term-number")
        premium_col.update(flex=1.2, wrapHeaderText=True)
        premium_col.setdefault("cellClassRules", {})["ex-unresolved"] = "params.data?.state === 'AWAITING_FINAL_TERMS' && params.value == null"
        side_col = col("mm_side", "Side", edit=writable, choices=("Bid", "Ask"), width=48, extra_class="ex-term-side")
        side_col["flex"] = 0.8
        return [*base, group("MM Final Premium", premium_col, side_col), state]
    if step == 3:
        cross = col("cross", "Cross Premium", edit=writable, digits=2, width=78)
        side = col("cross_side", "Side", edit=writable, choices=("Bid", "Ask"), width=100)
        flexible = (account, size, filled_size, average, side)
        for column, minimum, flex in zip(flexible, (76, 74, 74, 110, 66), (1, 1, 1, 1.2, .8)):
            column.update(minWidth=minimum, flex=flex, wrapHeaderText=True)
        average["wrapHeaderText"] = False
        cross["wrapHeaderText"] = True
        state.update(width=88, minWidth=88, maxWidth=88, flex=0, pinned="right",
                     cellClass="ex-cross-status", headerClass="ex-cross-status-header")
        return [account, size, filled_size, average, mm, cross, side, state]
    account["cellRenderer"] = "ExecutionSummaryAccount"
    cross = col("cross_display", "Client Premium", width=125)
    summary_fields = [account, size, filled_size, executed, average, cross, state]
    for column, minimum, flex in zip(summary_fields, (76, 70, 70, 72, 94, 92, 90), (1, .8, .8, 1, 1, 1.2, 1)):
        column.update(minWidth=minimum, flex=flex, wrapHeaderText=True)
    return summary_fields


def group(name, *children):
    return dict(headerName=name, marryChildren=True, children=list(children))


def reference_row(strategy, quote):
    def value(number, unit):
        if number is None:
            return None
        return f"{rounded(decimal_value(number), 2):.2f}" + ("%" if unit == "Percentage" else "")

    result = dict(id="quote", account=f"{quote['maker']} Ref.", size=quote["size"],
                  average=stored(rounded(decimal_value(quote["reference"]), 2)) if quote["reference"] is not None else None,
                  display_status="Reference")
    for index, leg in enumerate(strategy["legs"]):
        for field in leg_fields(leg):
            solved = field == SOLVE_FIELDS.get(leg["solve"])
            result[f"leg_{index}_{field}"] = value(quote["value"], quote["unit"]) if solved else value(leg.get(field), strategy["unit"])
    if quote["kind"] == "Premium":
        result.update(mm_premium=value(quote["value"], quote["unit"]), mm_side=quote["side"])
    else:
        result.update(mm_premium="Zero Cost" if strategy["zero"] else value(strategy["premium"], strategy["unit"]),
                      mm_side=None if strategy["zero"] else strategy["side"])
    return result


def grid_rows(data, step, writable):
    strategy = data["original"]["strategy"] or {"legs": []}
    result = []
    accounts = Counter(row["account"] for row in data["allocations"]) if step == 4 else {}
    for row in data["allocations"]:
        stage = STATES.index(row["state"])
        if step < 4 and stage < step:
            continue
        editable = writable and stage == step
        final = row.get("final", {})
        label = STATE_LABELS[row["state"]]
        if step == 0:
            label = "Draft" if stage == 0 else "Confirmed"
        balance = delta_status = None
        if row.get("requested") is not None:
            requested = decimal_value(row["requested"])
            executed = decimal_value(row.get("executed") or "0")
            balance = stored(requested - executed)
            delta_status = ("Confirmed" if stage > 1 else "Pending" if row.get("executed") is None else
                            "Partial" if executed < requested else "Overfilled" if executed > requested else "Filled")
        ready = step < 4 and is_ready(row, step, strategy)
        if step == 1:
            label = delta_status
        if step == 2 and stage == 2:
            label = ("Edited · Ready" if row["manual"] else "Suggested · Ready") if ready else "Terms Required"
        elif step == 2 and stage > 2:
            label = "Confirmed"
        if step == 3 and stage == 3:
            label = "Ready" if ready else "Pending"
        result.append({**row, **final, "delta_type": ACCOUNT_TYPE_LABELS.get(row.get("delta_type")),
                       "cross_delta_with_mm": row.get("cross_delta_with_mm", False),
                       "confirmed_terms": stage >= 3, "duplicate_account": accounts.get(row["account"], 0) > 1,
                       "balance": balance, "display_status": label,
                       "locked": step < 4 and stage > step, "editable": editable, "ready": ready,
                       "mm_display": premium(final["mm_premium"], final.get("mm_side"), 2) if final.get("mm_premium") is not None and (step < 4 or stage >= 3) else None,
                       "cross_display": premium(row["cross"], row.get("cross_side"), 2) if row.get("cross") is not None and (step < 4 or stage == 4) else None})
    return result


def footer(rows, step):
    total = {"id": "total", "account": "Totals"}
    if step == 0:
        total.update(size=stored(sum_field(rows, "size")), requested=stored(sum_field(rows, "requested")))
    elif step == 4:
        total.update(size=stored(sum_field(rows, "size")), executed_size=stored(sum_field(rows, "executed_size")),
                     executed=stored(sum_field(rows, "executed")))
    return [total] if step in (0, 4) else []


def clipboard(definitions, rows):
    cols = [child for parent in definitions for child in parent.get("children", [parent]) if "field" in child]
    lines = ["\t".join(col_def["headerName"] for col_def in cols)]
    for row in rows:
        values = []
        for definition in cols:
            value = row.get(definition["field"])
            digits = definition.get("context", {}).get("executionDigits")
            if digits is not None:
                values.append(fmt(value, digits).replace(".", "") if not digits else fmt(value, digits))
            else:
                values.append(str(value if value is not None else "—").replace("\t", " ").replace("\n", " "))
        lines.append("\t".join(values))
    return "\n".join(lines)
