"""FX Recon page and the boundary between Dash sessions and SQLite."""

import sqlite3

import dash_mantine_components as dmc
from dash import Input, Output, State, callback, clientside_callback, ctx, dcc, get_asset_url, html, no_update, register_page
from dash.exceptions import PreventUpdate
from flask import current_app

from services.access import DATABASE_PATH, current_profile, has_gwm_access
from services.fx_recon import mock_data
from services.fx_recon.component import Workspace
from services.fx_recon.repository import ReconRepository


register_page(__name__, path="/fx-recon", name="FX Recon")


def layout():
    return html.Main([
        dcc.Interval(id="fx-recon-heartbeat", interval=12_000),
        dcc.Store(id="fx-recon-snapshot"),
        dcc.Store(id="fx-recon-date-window"),
        Workspace(
            id="fx-recon-workspace",
            flow_script=get_asset_url("fx_recon_vendor/react-flow.js"),
            flow_style=get_asset_url("fx_recon_vendor/react-flow.css"),
            children=dmc.DatePickerInput(
                id="fx-recon-dates",
                type="range",
                label="UGM date range (Dt Begin)",
                placeholder="All dates",
                value=[None, None],
                valueFormat="DD MMM YYYY",
                allowSingleDateInRange=True,
                clearable=True,
                clearButtonProps={"aria-label": "Clear date range"},
                ariaLabels={"previousMonth": "Previous month", "nextMonth": "Next month",
                            "monthLevelControl": "Choose month", "yearLevelControl": "Choose year"},
                popoverProps={"position": "bottom-start"},
                className="fxr-date-picker",
                classNames={"label": "fxr-date-label", "input": "fxr-date-input"},
            ),
        ),
    ], className="page-container fx-recon")


def repository():
    return ReconRepository(DATABASE_PATH, mock_data.load_trades, seed=mock_data.seed_connections, demo=True)


clientside_callback(
    """function (range) {
        const [start, end] = range || [];
        if (!start && !end) return null;
        return start && end ? [start, end] : window.dash_clientside.no_update;
    }""",
    Output("fx-recon-date-window", "data"),
    Input("fx-recon-dates", "value"),
)


@callback(
    Output("fx-recon-workspace", "model"),
    Output("fx-recon-workspace", "receipt"),
    Output("fx-recon-snapshot", "data"),
    Input("fx-recon-heartbeat", "n_intervals"),
    Input("fx-recon-workspace", "action"),
    Input("fx-recon-date-window", "data"),
    State("fx-recon-snapshot", "data"),
    State("current-user", "data"),
)
def update_workspace(_tick, action, date_range, snapshot, user):
    profile = current_profile(user)
    if not profile or has_gwm_access(profile.get("role")):
        raise PreventUpdate
    action = action if "fx-recon-workspace.action" in ctx.triggered_prop_ids and isinstance(action, dict) else None
    nonce = action.get("nonce") if action else None
    actor = f'{profile["user"]} [key {profile["key_id"]}]'
    try:
        model, message, undo = repository().workspace(action, actor=actor, date_range=date_range)
    except (sqlite3.Error, ValueError):
        current_app.logger.exception("Could not load the FX reconciliation workspace")
        receipt = {"nonce": nonce, "text": "FX Recon could not load. Try again shortly.", "error": True}
        return no_update, receipt, no_update
    receipt = {"nonce": nonce, **message, "undo": undo} if message else no_update
    current = {"revision": model["revision"], "date_windows": model["date_windows"],
               "pnl_as_of": model["pnl_report"]["as_of"]}
    if current == snapshot:
        return no_update, receipt, no_update
    return model, receipt, current
