"""Role and state validation for derivative execution."""

import hashlib
import json
from contextlib import closing
from datetime import datetime, timezone
from uuid import uuid4

from services.derivatives_quotes import execution_quote_terms
from services.derivatives_solves import (
    SOLVE_FIELDS, UNIT_TYPES, active_solve_legs, apply_solved_value, linked_final_fields, solve_characteristics,
)

from .calculations import (ZERO, calculate_executed_size, calculate_gross_revenue, calculate_requested_delta,
                           decimal_value, final_suggestions, leg_fields, rounded, stored, to_signed_premium)
from .repository import connect, read_execution, read_rfq, write_execution

STATES = ("AWAITING_INSTRUCTIONS", "AWAITING_DELTA", "AWAITING_FINAL_TERMS", "AWAITING_CROSS", "COMPLETED")
STATE_LABELS = dict(zip(STATES, ("Awaiting Instructions", "Awaiting Delta", "Awaiting Final Terms",
                                 "Awaiting Cross", "Completed")))
STEP_ROLES = ("APS", "UGM", "UGM", "APS")
EVENT_LABELS = ("Instructions sent to UGM", "Delta finalized", "Final terms confirmed", "Cross confirmed")
LEGACY_EVENT_LABELS = dict(zip(("Instruções enviadas à UGM", "Delta finalizado",
                               "Estrutura confirmada", "Cross confirmado"), EVENT_LABELS))
RETURN_EVENT = "Allocation returned"
# Keep the persisted delta types compatible with existing allocations.
ACCOUNT_TYPE_LABELS = {"Mercado": "Market", "Limitado": "Limit", "OTD": "OTD"}
ACCOUNT_TYPES_BY_LABEL = {label: value for value, label in ACCOUNT_TYPE_LABELS.items()}
PRICE_LIMIT_METHODS = ("Limitado", "OTD")


def execution_role(profile):
    return {"aps": "APS", "trader": "UGM", "master": "UGM"}.get(str((profile or {}).get("role", "")).strip().lower())


def can_operate(role, step):
    return step in range(len(STEP_ROLES)) and (role == "UGM" or role == STEP_ROLES[step])


def can_return(role, step):
    return 0 < step < len(STATES) and can_operate(role, min(step, len(STEP_ROLES) - 1))


def status(allocations, started):
    if not started or not allocations:
        return "Not started"
    return "Completed" if allocations and all(a["state"] == STATES[4] for a in allocations) else "In Execution"


def statuses(path):
    with closing(connect(path)) as conn:
        return {str(row["RFQ_ID"]): status(json.loads(row["ALLOCATIONS_JSON"]), True)
                for row in conn.execute("SELECT RFQ_ID, ALLOCATIONS_JSON FROM TRADES_OPC")}


def snapshot(path, rfq_id, profile):
    require_role(profile)
    with closing(connect(path)) as conn:
        data = read_execution(conn, rfq_id) or read_rfq(conn, rfq_id)
    return restore_step_notes(data)


def restore_step_notes(data):
    # Older confirmations kept notes only in the audit log.
    notes = {row["id"]: row.setdefault("step_notes", {}) for row in data["allocations"]}
    for event in reversed(data["events"]):
        label = LEGACY_EVENT_LABELS.get(event["action"], event["action"])
        if label in EVENT_LABELS:
            phase = STATES[EVENT_LABELS.index(label)]
            for allocation in event["allocations"]:
                if allocation["id"] in notes:
                    notes[allocation["id"]].setdefault(phase, allocation.get("note", event.get("note")) or "")
    return data


def require_role(profile):
    actual = execution_role(profile)
    if not actual:
        raise ValueError("Your profile does not have permission to perform this action.")
    return actual


def source_key(quote):
    return hashlib.sha256(json.dumps(quote, sort_keys=True).encode()).hexdigest()


def best_quote(data):
    selected = [quote for quote in data.get("quote_options", ()) if quote["terms"].get("best") is True]
    return selected[0] if len(selected) == 1 else None


def execution_eligible(original):
    strategy = original.get("strategy") or {}
    size = original.get("qty") if strategy.get("size_unit") == "Shares" else original.get("volume")
    return bool(strategy.get("legs") and strategy.get("size_unit") in ("Shares", "Financial") and size and size > 0)


def accepted_quote(data, expected_source):
    strategy = data["original"]["strategy"]
    if not strategy or not strategy["legs"]:
        raise ValueError("Save an RFQ strategy before starting execution.")
    if not execution_eligible(data["original"]):
        raise ValueError("Execution requires a positive RFQ size in shares or financial value.")
    source = best_quote(data)
    if source is None:
        raise ValueError("UGM must mark one market-maker quote as Best before execution can start.")
    if expected_source != source_key(source):
        raise ValueError("UGM’s Best quote changed. Review the updated quote and try again.")
    maker = source["maker"]
    active = active_solve_legs(strategy)
    solution = " + ".join(solve_characteristics(active))
    captured = source["terms"]
    unit, side = captured.get("unit"), captured.get("side")
    if unit not in UNIT_TYPES:
        raise ValueError("UGM must record the quote unit in the Best response.")
    terms = execution_quote_terms(strategy, captured)
    treatment = terms.get("solve_treatment", "Fixed" if unit == "Nominal" else "Linked") if solution else None
    value = stored(decimal_value(captured.get("value"), "Quoted Value", minimum=ZERO))
    resolved = None
    if solution:
        resolved = apply_solved_value(strategy, 1, value)
        for index, leg in active:
            resolved["legs"][index][SOLVE_FIELDS[leg["solve"]]] = value
        resolved["resolved_solve_unit"] = unit
    if not solution:
        to_signed_premium(value, side)
        if decimal_value(value) == 0:
            side = None
    quoted_delta = captured.get("delta") if captured.get("delta_unit") == "Percentage" else None
    if quoted_delta in (None, ""):
        raise ValueError("UGM must record signed delta in % on the Best quote before starting execution.")
    delta = decimal_value(quoted_delta, "Delta (%)")
    if abs(delta) > 100:
        raise ValueError("The signed strategy delta must be between -100% and +100%.")
    reference = terms.get("reference", strategy.get("reference"))
    return dict(maker=maker, source=source, kind=solution or "Premium", unit=unit,
                value=value, side=side if not solution else None, delta_pct=stored(delta),
                reference=positive(reference, "Quote Reference") if reference is not None else None,
                size=terms.get("size"), solve_treatment=treatment,
                solve_group=1 if solution else None, resolved_strategy=resolved,
                percentage_basis=terms.get("percentage_basis", "Linked"),
                target_premium_basis=terms.get("target_premium_basis", "Linked"),
                pending_terms=terms.get("pending_terms", []))


def positive(value, label, *, whole=False):
    number = decimal_value(value, label, whole=whole)
    if number <= 0 or not whole and rounded(number) == 0:
        raise ValueError(f"{label}: enter a positive value.")
    return stored(number if whole else rounded(number))


def allocation_event_values(row, step):
    if step == 2:
        return {**row.get("final", {}), "executed_size": row.get("executed_size")}
    fields = (
        ("size", "delta_type", "limit", "requested", "cross_delta_with_mm"),
        ("size", "requested", "executed", "executed_size", "average"),
        (),
        ("executed_size", "cross", "cross_side", "unit_revenue", "revenue"),
    )[step]
    return {field: row[field] for field in fields if row.get(field) is not None}


def record_transition(data, profile, action, previous, target, rows, note):
    allocations = [dict(id=row["id"], account=row["account"], values=allocation_event_values(row, min(previous, target)))
                   for row in rows]
    if target > previous:
        for allocation, row in zip(allocations, rows):
            allocation["note"] = row["step_notes"][STATES[previous]]
    data["events"].append(dict(
        id=uuid4().hex, action=action, previous_state=STATES[previous], next_state=STATES[target],
        at=datetime.now(timezone.utc).isoformat(timespec="seconds"), user=profile["user"], role=execution_role(profile),
        allocations=allocations,
        note=str(note or "").strip()[:2000],
    ))


def return_allocations(data, profile, step, rows, note):
    destination = step - 1
    returned = {row["id"]: row for row in rows}
    # Freeze legacy confirmation values before reopening an allocation for edits.
    for event in data["events"]:
        label = LEGACY_EVENT_LABELS.get(event["action"], event["action"])
        if label in EVENT_LABELS:
            confirmed_step = EVENT_LABELS.index(label)
            for allocation in event["allocations"]:
                if allocation["id"] in returned and "values" not in allocation:
                    allocation["values"] = allocation_event_values(returned[allocation["id"]], confirmed_step)
    record_transition(data, profile, RETURN_EVENT, step, destination, rows, note)
    for row in rows:
        row["state"] = STATES[destination]
        row["version"] += 1
        fields = (("executed", "average", "executed_size", "executed_size_manual"),
                  ("final", "manual"), ("cross", "cross_side"), ("unit_revenue", "revenue"))
        for downstream_fields in fields[destination:]:
            for field in downstream_fields:
                row.pop(field, None)
        if destination == 1:
            update_executed_size(row, data["quote"])


def checked_rows(data, versions, step):
    if not versions:
        raise ValueError("Select at least one pending allocation.")
    rows = [a for a in data["allocations"] if a["id"] in versions]
    if len(rows) != len(versions) or any(a["state"] != STATES[step] or a["version"] != versions[a["id"]] for a in rows):
        raise ValueError("An allocation was changed by another user. Review the updated data and try again.")
    return rows


def draft_edit_receipt(step, version, changes):
    return {"step": step, "version": version, "fields": changes}


def numeric_draft(value, label, *, minimum=ZERO, whole=False):
    if value in (None, ""):
        return None
    number = decimal_value(value, label, minimum=minimum, whole=whole)
    return stored(number if whole else rounded(number))


def update_executed_size(row, quote):
    if not row.get("executed_size_manual"):
        row["executed_size"] = calculate_executed_size(
            row["size"], row["requested"], row.get("executed"), quote["delta_pct"])


def edit_fields(data, row, step, changes):
    if step == 0:
        if set(changes) - {"account", "size", "delta_type", "limit", "cross_delta_with_mm"}:
            raise ValueError("Invalid instruction field.")
        if "account" in changes:
            row["account"] = str(changes["account"] or "").strip()[:100]
        if "size" in changes:
            row["size"] = numeric_draft(changes["size"], "Size", whole=True)
            row["requested"] = stored(calculate_requested_delta(row["size"], data["quote"]["delta_pct"])) if row["size"] else None
        if "delta_type" in changes:
            delta_type = changes["delta_type"]
            if delta_type not in (*ACCOUNT_TYPE_LABELS, *ACCOUNT_TYPES_BY_LABEL, "", None):
                raise ValueError("Invalid delta type.")
            row["delta_type"] = ACCOUNT_TYPES_BY_LABEL.get(delta_type, delta_type)
            if row["delta_type"] not in PRICE_LIMIT_METHODS:
                row["limit"] = None
        if "limit" in changes:
            if row.get("delta_type") not in PRICE_LIMIT_METHODS:
                raise ValueError("A price limit applies only to Limit and OTD orders.")
            row["limit"] = numeric_draft(changes["limit"], "Limit")
        if "cross_delta_with_mm" in changes:
            if type(changes["cross_delta_with_mm"]) is not bool:
                raise ValueError("Choose whether to cross delta with the market maker.")
            row["cross_delta_with_mm"] = changes["cross_delta_with_mm"]
    elif step == 1:
        if set(changes) - {"executed", "average", "executed_size"}:
            raise ValueError("Invalid delta execution field.")
        for key, label in (("executed", "Executed Delta"), ("average", "Delta Avg. Price"),
                           ("executed_size", "Executed Size")):
            if key in changes:
                row[key] = numeric_draft(changes[key], label, whole=key != "average")
        if "executed_size" in changes:
            row["executed_size_manual"] = row["executed_size"] is not None
        if {"executed", "executed_size"} & changes.keys():
            update_executed_size(row, data["quote"])
    elif step == 2:
        linked = linked_final_fields(data["original"]["strategy"])
        if set(changes) - (set(row["final"]) - {"adjustment", *linked[1:]}):
            raise ValueError("Invalid final terms field.")
        update_premiums(row["final"], changes, "mm_premium", "mm_side")
        if linked and linked[0] in changes:
            row["final"].update(dict.fromkeys(linked[1:], row["final"][linked[0]]))
            changes = {**changes, **dict.fromkeys(linked[1:])}
        row["manual"] = sorted(set(row["manual"]) | changes.keys())
        if "mm_premium" in changes and row["final"].get("mm_premium") in ("0.0000", None):
            row["manual"] = sorted(set(row["manual"]) | {"mm_side"})
    elif step == 3:
        if set(changes) - {"cross", "cross_side"}:
            raise ValueError("Invalid cross field.")
        update_premiums(row, changes, "cross", "cross_side")


def update_premiums(target, changes, amount_key, side_key):
    for key, value in changes.items():
        if key == side_key:
            if value not in (None, "", "Bid", "Ask"):
                raise ValueError("Select Bid or Ask.")
            if target.get(amount_key) != "0.0000":
                target[key] = value or None
        else:
            target[key] = numeric_draft(value, "Premium" if key == amount_key else "Final Term")
    if target.get(amount_key) == "0.0000":
        target[side_key] = None


def validate_row(row, step, strategy):
    if step == 0:
        if not row.get("account") or row.get("delta_type") not in ACCOUNT_TYPE_LABELS:
            raise ValueError("Enter the account and delta type.")
        positive(row.get("size"), "Size", whole=True)
        if row["delta_type"] == "Limitado" or row["delta_type"] == "OTD" and row.get("limit") is not None:
            positive(row.get("limit"), "Limit")
        decimal_value(row.get("requested"), "Requested Delta", minimum=ZERO)
    elif step == 1:
        if decimal_value(row["requested"]) == ZERO:
            decimal_value(row.get("executed"), "Executed Delta", minimum=ZERO, whole=True)
        else:
            positive(row.get("executed"), "Executed Delta", whole=True)
        positive(row.get("average"), "Delta Avg. Price")
        positive(row.get("executed_size"), "Executed Size", whole=True)
    elif step == 2:
        final = row["final"]
        linked = linked_final_fields(strategy)
        if len({final.get(key) for key in linked}) > 1:
            raise ValueError("Linked legs must have the same final term.")
        for index, leg in enumerate(strategy["legs"], start=1):
            for key in leg_fields(leg):
                value = final.get(f"leg_{index - 1}_{key}")
                if key == "rebate":
                    decimal_value(value, f"Rebate for leg {index}", minimum=ZERO)
                else:
                    positive(value, f"{'Strike' if key == 'strike' else 'Barrier'} for leg {index}")
        if to_signed_premium(final.get("mm_premium"), final.get("mm_side")) == ZERO and final.get("mm_side"):
            raise ValueError("A zero market maker premium has no side.")
    else:
        validate_row(row, 2, strategy)
        if to_signed_premium(row.get("cross"), row.get("cross_side")) == ZERO and row.get("cross_side"):
            raise ValueError("A zero cross premium has no side.")


def is_ready(row, step, strategy):
    if row["state"] != STATES[step]:
        return False
    try:
        validate_row(row, step, strategy)
    except ValueError:
        return False
    return True


def apply(path, rfq_id, profile, action, *, step=0, versions=None, fields=None, note=""):
    role = execution_role(profile)
    if action == "return":
        allowed = can_return(role, step)
    else:
        if step not in range(len(STEP_ROLES)):
            raise ValueError("Invalid execution step.")
        allowed = can_operate(role, 0 if action in ("add", "delete") else step)
    if not allowed:
        raise ValueError("Your profile does not have permission to perform this action.")
    with closing(connect(path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        data = read_execution(conn, rfq_id)
        if data is not None:
            restore_step_notes(data)
        if action == "add":
            if data is None:
                data = read_rfq(conn, rfq_id)
                data["quote"] = accepted_quote(data, (fields or {}).get("source"))
            row = dict(id=uuid4().hex, version=0, state=STATES[0], account="", delta_type="Mercado",
                       cross_delta_with_mm=False)
            data["allocations"].append(row)
        elif data is None:
            raise ValueError("Add an account before confirming allocations.")
        else:
            submitted = versions or {}
            edits = fields or {}
            if edits and action in ("edit", "confirm"):
                submitted = dict(submitted)
                for row in data["allocations"]:
                    identifier = row["id"]
                    if identifier not in submitted or identifier not in edits:
                        continue
                    version = submitted[identifier]
                    receipt = draft_edit_receipt(step, version, edits[identifier])
                    if row.get("last_draft_edit") != receipt:
                        continue
                    if action == "confirm" and row["state"] == STATES[step] and row["version"] == version + 1:
                        submitted[identifier] = row["version"]
                    elif action == "edit" and (
                        row["state"] == STATES[step] and row["version"] == version + 1
                        or row["state"] == STATES[step + 1] and row["version"] in (version + 1, version + 2)
                    ):
                        submitted.pop(identifier)
                if not submitted and action == "edit" and versions:
                    return data
            rows = checked_rows(data, submitted, step)
            strategy = data["original"]["strategy"]
            if action == "return":
                return_allocations(data, profile, step, rows, note)
            elif action == "delete" and step == 0:
                data["allocations"] = [a for a in data["allocations"] if a["id"] not in versions]
            elif action == "edit":
                for row in rows:
                    changes = edits[row["id"]]
                    edit_fields(data, row, step, changes)
                    row["last_draft_edit"] = draft_edit_receipt(step, row["version"], changes)
                    row["version"] += 1
            elif action == "fill" and step == 1:
                for row in rows:
                    if row.get("executed") in (None, "") and row.get("requested") is not None:
                        row["executed"] = row["requested"]
                        update_executed_size(row, data["quote"])
                        row["version"] += 1
            elif action in ("fill", "recalculate") and step == 2:
                for row in rows:
                    suggestions = final_suggestions(strategy, data["quote"], row["average"])
                    applicable = {k: v for k, v in suggestions.items() if k not in row["manual"]}
                    if action == "fill":
                        applicable = {k: v for k, v in applicable.items() if row["final"].get(k) is None}
                    row["final"].update(applicable)
                    row["version"] += 1
            elif action == "confirm":
                phase_note = str(note or "").strip()[:2000]
                for row in rows:
                    try:
                        identifier = row["id"]
                        if identifier in edits and row["version"] == versions[identifier]:
                            changes = edits[identifier]
                            edit_fields(data, row, step, changes)
                            row["last_draft_edit"] = draft_edit_receipt(step, row["version"], changes)
                        validate_row(row, step, strategy)
                    except ValueError as exc:
                        raise ValueError(f"Account {row.get('account') or '(no account number)'} · {exc}") from exc
                for row in rows:
                    if step == 1:
                        row["final"] = final_suggestions(strategy, data["quote"], row["average"])
                        row["manual"] = []
                    if step == 3:
                        row["unit_revenue"], row["revenue"] = calculate_gross_revenue(
                            row["final"]["mm_premium"], row["final"]["mm_side"],
                            row["cross"], row.get("cross_side"), row["executed_size"])
                    row["state"] = STATES[step + 1]
                    row["version"] += 1
                    previous_notes = row.setdefault("step_notes", {})
                    if note is not None or STATES[step] not in previous_notes:
                        previous_notes[STATES[step]] = phase_note
                record_transition(data, profile, EVENT_LABELS[step], step, step + 1, rows, phase_note)
            else:
                raise ValueError("This action is unavailable at this step.")
        write_execution(conn, data)
        return data
