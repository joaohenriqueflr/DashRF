"""UGM AI Maintenance: usage, versioned prompts, and linked audit explorers."""

from datetime import date
import difflib
import hashlib
import json
import logging
from pathlib import Path

from dash import ALL as DASH_ALL, ClientsideFunction, Input, Output, State, callback, clientside_callback, ctx, dcc, html, no_update, register_page
from dash.exceptions import PreventUpdate
import dash_ag_grid as dag
import dash_mantine_components as dmc

from services.access import is_master_role
from services.ai_maintenance import AIMaintenanceService, ALL, UNKNOWN, LOCAL_TZ, local_stamp, scope_value, usage_start
from services.prompts import PromptConflictError
from services.activity_maintenance import ActivityMaintenanceService


register_page(__name__, path="/ai-maintenance", name="AI Maintenance", title="AI Maintenance | UGM")
DATABASE_PATH = Path(__file__).resolve().parents[1] / "data" / "fixed_income.db"
logger = logging.getLogger(__name__)

CHAT_FIELDS = [
    ("ID_MESSAGE", "Chat ID"), ("LOCAL_TIME", "Message time · São Paulo"), ("DT_REF", "Operational date"),
    ("USERNAME", "User"), ("ID_ROUTINE", "Routine"), ("ID_ACTIVITY", "Activity"), ("STATUS", "Status"),
    ("PREVIEW", "User message"), ("REQUESTS", "AI calls"), ("HISTORICAL_RECORDS", "Historical records"),
    ("ID_EXECUTION", "Execution ID"),
]
REQUEST_FIELDS = [
    ("LOG_ID", "Log ID"), ("LOCAL_TIME", "Started · São Paulo"), ("USERNAME", "User"),
    ("FEATURE", "Feature"), ("FORM_TYPE", "Routine / form"), ("STATUS", "Status"), ("MODEL", "Model"),
    ("PROMPT_ID", "Prompt ID"), ("PROMPT_VERSION", "Prompt version"), ("INPUT_TOKENS", "Input tokens"),
    ("OUTPUT_TOKENS", "Output tokens"), ("TOTAL_TOKENS", "Total tokens"), ("DURATION_MS", "Elapsed · ms"),
    ("RECORD_TYPE", "Record type"), ("CHAT_MESSAGE_ID", "Chat ID"), ("ERROR_TYPE", "Error type"),
]
DEFAULT_CHAT_FIELDS = ["ID_MESSAGE", "LOCAL_TIME", "USERNAME", "ID_ROUTINE", "STATUS", "PREVIEW", "REQUESTS"]
DEFAULT_REQUEST_FIELDS = ["LOG_ID", "LOCAL_TIME", "USERNAME", "FORM_TYPE", "STATUS", "TOTAL_TOKENS", "PROMPT_VERSION", "RECORD_TYPE"]
NUMERIC = {"REQUESTS", "HISTORICAL_RECORDS", "INPUT_TOKENS", "OUTPUT_TOKENS", "TOTAL_TOKENS", "DURATION_MS", "PROMPT_VERSION"}


def service():
    return AIMaintenanceService(DATABASE_PATH)


def activity_service():
    return ActivityMaintenanceService(DATABASE_PATH)


def activity_maintenance_panel():
    return html.Section(id="aim-activities-panel", style={"display": "none"}, children=[
        dcc.Store(id="aim-act-selection"), dcc.Store(id="aim-act-refresh", data=0),
        dcc.Store(id="aim-act-proposal"), dcc.Store(id="aim-act-scroll"),
        html.Div(className="aim-activity-layout", children=[
            html.Aside(className="aim-activity-sidebar", children=[
                html.H2("Rotinas"), html.P("Configurar atividades existentes", className="aim-note"),
                html.Div(id="aim-act-routines", **{"aria-label": "Rotinas disponíveis"}),
            ]),
            html.Aside(className="aim-activity-sidebar", children=[
                html.H2("Atividades"), html.P("Escolha uma conversa", className="aim-note"),
                html.Div(id="aim-act-activities", **{"aria-label": "Atividades da rotina"}),
            ]),
            html.Div(className="aim-activity-main", children=[
                html.Div(id="aim-act-heading", children=html.H2("Selecione uma atividade à esquerda")),
                html.Div(id="aim-act-feedback", role="status"),
                html.Div(id="aim-act-workspace", style={"display": "none"}, children=[
                    html.Div(className="aim-activity-workspace", children=[
                        html.Section(className="aim-panel aim-activity-conversation", children=[
                            html.Div("CONVERSA DE CONFIGURAÇÃO", className="aim-eyebrow"),
                            html.P("Explique o comportamento, os inputs e o resultado esperado. O assistente pode tirar dúvidas antes de propor alterações.", className="aim-note"),
                            dcc.Loading(html.Div(id="aim-act-chat", className="aim-activity-chat", **{"aria-live": "polite"}),
                                        type="circle", color="#b30e20"),
                            html.Div("Analisando o pedido e os exemplos…", id="aim-act-busy", className="aim-feedback",
                                     style={"display": "none"}, role="status"),
                            html.Label("Seu pedido", htmlFor="aim-act-text", className="aim-note"),
                            dcc.Textarea(id="aim-act-text", value="", maxLength=20000, className="aim-activity-input",
                                placeholder="Ex.: esta atividade deve ocorrer às segundas, às 08:30. O arquivo anexado mostra os dados recebidos…"),
                            dcc.Upload(id="aim-act-upload", multiple=True,
                                accept=".txt,.csv,.tsv,.json,.md,.html,.htm,.eml,.xlsx",
                                max_size=10 * 1024 * 1024, className="aim-activity-upload",
                                children=html.Div([html.Strong("Anexar exemplos"), " · arraste arquivos ou emails EML"])),
                            html.Div(id="aim-act-upload-names", className="aim-note"),
                            html.P("TXT, CSV, TSV, JSON, MD, HTML, EML e XLSX · até 5 por envio, 10 MB cada. Envie anexos de emails separadamente.", className="aim-note"),
                            html.Div(className="aim-activity-send", children=[
                                field("Modelo do assistente", dcc.Input(id="aim-act-model", type="text", className="aim-input")),
                                button("Enviar pedido", "aim-act-send", primary=True, n_clicks=0),
                            ]),
                            html.Div(id="aim-act-review", className="aim-activity-review", style={"display": "none"}, children=[
                                html.H3("Revisar alterações"), html.Div(id="aim-act-diff"),
                                html.Div(className="aim-actions", children=[
                                    button("Aplicar alterações", "aim-act-apply", primary=True, n_clicks=0),
                                    button("Descartar proposta", "aim-act-cancel", n_clicks=0),
                                ]),
                            ]),
                        ]),
                        html.Aside(className="aim-activity-context", children=[
                            html.Section(className="aim-panel", children=[html.H3("Configuração atual"), html.Div(id="aim-act-config")]),
                            html.Section(className="aim-panel", children=[html.H3("Exemplos da conversa"), html.Div(id="aim-act-files")]),
                            html.P("Horários em São Paulo. O cronograma acompanha prazos; não inicia execuções automáticas.", className="aim-note"),
                        ]),
                    ]),
                ]),
            ]),
        ]),
    ])


def number(value):
    return "—" if value is None else f"{value:,}"


def message(text, *, error=False):
    return html.Div(text, className="aim-feedback aim-error" if error else "aim-feedback",
                    role="alert" if error else "status")


def button(label, identity, *, primary=False, **kwargs):
    return html.Button(label, id=identity, type="button", className="aim-button" + (" aim-primary" if primary else ""), **kwargs)


def field(label, control):
    return html.Div([html.Label(label, htmlFor=control.id), control], className="aim-field")


def dropdown(identity, label="All", **kwargs):
    return dcc.Dropdown(id=identity, options=[{"label": label, "value": ALL}], value=ALL,
                        clearable=False, className="aim-select", **kwargs)


def raw_block(value):
    if value is None:
        text = "Not recorded"
    elif isinstance(value, str):
        try:
            text = json.dumps(json.loads(value), ensure_ascii=False, indent=2)
        except (ValueError, TypeError):
            text = value
    else:
        text = json.dumps(value, ensure_ascii=False, indent=2, default=str)
    return html.Pre(text, className="aim-raw")


def details(label, value, *, opened=False):
    return html.Details([html.Summary(label), raw_block(value)], open=opened, className="aim-details")


def metadata_list(items):
    return html.Dl([html.Div([html.Dt(label), html.Dd(value if value is not None else "—")])
                    for label, value in items], className="aim-record-meta")


def column_defs(kind, chosen):
    fields = CHAT_FIELDS if kind == "chats" else REQUEST_FIELDS
    identity = "ID_MESSAGE" if kind == "chats" else "LOG_ID"
    selected = set(chosen or []) | {identity}
    definitions = []
    for name, label in fields:
        definition = {"field": name, "headerName": label, "hide": name not in selected,
                      "minWidth": 105, "tooltipField": name}
        if name == identity:
            definition.update(pinned="left", maxWidth=105, cellClass="aim-grid-id")
        if name in ("ID_ROUTINE", "FORM_TYPE"):
            definition.update(minWidth=160, tooltipField="ROUTINE_NAME",
                              valueFormatter={"function": "params.data ? (params.data.ROUTINE_NAME || params.value) : params.value"})
        if name == "LOCAL_TIME":
            definition["minWidth"] = 195
        if name == "PREVIEW":
            definition.update(minWidth=230, sortable=False, wrapText=True, autoHeight=True)
        if name in ("ID_ACTIVITY", "HISTORICAL_RECORDS", "REQUESTS"):
            definition["sortable"] = False
        if name in NUMERIC:
            definition.update(type="numericColumn", valueFormatter={"function": "params.value == null ? '—' : params.value.toLocaleString('en-US')"})
        if name == "RECORD_TYPE":
            definition.update(minWidth=185, valueFormatter={"function": "params.value === 'LEGACY_AGGREGATE' ? 'Historical aggregate' : 'Individual request'"})
        if name in ("MODEL", "PROMPT_VERSION", "PROMPT_ID"):
            definition.setdefault("valueFormatter", {"function": "params.value == null ? 'Unknown' : params.value"})
        definitions.append(definition)
    return definitions


def explorer_grid(kind, columns):
    identity = "ID_MESSAGE" if kind == "chats" else "LOG_ID"
    return dag.AgGrid(
        id=f"aim-{kind}-grid", className="ag-theme-alpine aim-grid", rowModelType="infinite",
        columnDefs=column_defs(kind, columns), defaultColDef={"sortable": True, "resizable": True, "filter": False},
        getRowId=f"String(params.data.{identity})",
        dashGridOptions={"pagination": True, "paginationPageSize": 25, "paginationPageSizeSelector": False,
                         "cacheBlockSize": 25, "maxBlocksInCache": 4, "rowSelection": {"mode": "singleRow", "checkboxes": False},
                         "rowHeight": 46, "tooltipShowDelay": 250, "overlayNoRowsTemplate": "No records match these filters."},
        style={"height": "405px"},
    )


def layout():
    today = service().now().date()
    return html.Main(className="page-container aim-page", children=[
        dcc.Store(id="aim-refresh-token", data=0), dcc.Store(id="aim-prompt-refresh", data=0),
        dcc.Store(id="aim-query"), dcc.Store(id="aim-selected-chat"), dcc.Store(id="aim-selected-request"),
        dcc.Store(id="aim-link-chat"), dcc.Store(id="aim-backstack", data=[]), dcc.Store(id="aim-active-prompt"),
        dcc.Store(id="aim-reviewed"), dcc.Store(id="aim-history-target"), dcc.Download(id="aim-download"),
        html.Div([
            html.H1("AI Maintenance"),
            html.P("Checking your access…", id="aim-access-message", role="status"),
        ], id="aim-access", className="aim-panel aim-access"),
        html.Div(id="aim-shell", style={"display": "none"}, children=[
            html.Header(className="aim-header", children=[
                html.Div([html.Div("UGM / ADMINISTRATION", className="aim-eyebrow"), html.H1("AI Maintenance"),
                          html.P("Activity configuration, prompts, token consumption & investigation")]),
                html.Div([
                    html.Span(id="aim-refreshed", role="status"),
                    button("Refresh", "aim-refresh"),
                ], className="aim-actions aim-refresh-actions"),
            ]),
            html.Div(id="aim-feedback", role="status"),
            html.Div(button("← Back to investigation", "aim-back", disabled=True), className="aim-backbar"),
            dcc.Tabs(id="aim-tab", value="usage", className="aim-tabs", children=[
                dcc.Tab(label=label, value=value, className="aim-tab", selected_className="aim-tab-selected")
                for value, label in (
                    ("usage", "AI Usage"),
                    ("prompts", "Prompts"),
                    ("requests", "AI Request Log"),
                    ("activities", "Configurar Atividades"),
                    ("chats", "Routine Chats"),
                )
            ]),
            activity_maintenance_panel(),
            html.Section(id="aim-usage-panel", children=[
                html.H2("Usage overview", className="aim-usage-heading"),
                html.Div(className="aim-panel aim-usage-filters", children=[
                    field("Reference date", dcc.DatePickerSingle(id="aim-usage-date", date=today.isoformat(), max_date_allowed=today,
                                                                 display_format="DD MMM YYYY", className="aim-date")),
                    field("User", dropdown("aim-usage-user", "All users")),
                    field("Routine / feature", dropdown("aim-usage-workload", "All routines & features")),
                    html.Fieldset([
                        html.Legend("Reporting period"),
                        dcc.RadioItems(id="aim-period", value="MTD", options=[{"label": "Daily", "value": "DLY"},
                            {"label": "Month to date", "value": "MTD"},
                            {"label": "Year to date", "value": "YTD"}], inline=True, className="aim-period"),
                    ], className="aim-period-field"),
                ]),
                dcc.Loading(html.Div(id="aim-usage-content"), type="circle", color="#b30e20"),
                html.Section([
                    html.Div([
                        html.H3("Daily usage · YTD"),
                        html.Span(id="aim-usage-calendar-range", className="aim-note"),
                    ], className="aim-usage-section-heading"),
                    dmc.ScrollArea(id="aim-usage-calendar", type="auto", offsetScrollbars="x", mt="md"),
                    html.Div(id="aim-usage-calendar-scale", className="aim-calendar-scale"),
                ], className="aim-panel aim-usage-calendar-panel"),
                html.Section([
                    html.Div([
                        html.Div([
                            html.H3("Reliability & speed"),
                            html.Div(id="aim-reliability-health", className="aim-reliability-health", role="status"),
                        ]),
                        html.Small(id="aim-reliability-range", className="aim-note"),
                    ], className="aim-usage-section-heading"),
                    dcc.Loading(html.Div(id="aim-reliability-content"), type="circle", color="#b30e20"),
                ], className="aim-reliability"),
                html.Div(id="aim-usage-tables"),
            ]),
            html.Section(id="aim-prompts-panel", style={"display": "none"}, children=[
                html.Div(className="aim-prompt-layout", children=[
                    html.Aside(className="aim-panel aim-catalog", **{"aria-labelledby": "aim-prompt-catalog-title"}, children=[
                        dcc.Store(id="aim-prompt-catalog"),
                        html.H2("Available prompts", id="aim-prompt-catalog-title"),
                        html.Label("Search prompts", htmlFor="aim-prompt-search", className="visually-hidden"),
                        dcc.Input(id="aim-prompt-search", type="search", placeholder="Search prompts", className="aim-input"),
                        html.Fieldset(className="aim-prompt-picker", children=[
                            html.Legend("Choose a prompt", className="visually-hidden"),
                            dcc.RadioItems(id="aim-prompt", options=[], className="aim-prompt-list",
                                           inputClassName="aim-prompt-radio"),
                            html.Div(id="aim-prompt-search-status", className="aim-note", role="status"),
                        ]),
                    ]),
                    html.Section(className="aim-panel aim-editor", children=[
                        html.Div(id="aim-prompt-heading"),
                        html.Div(id="aim-prompt-workspace", hidden=True, children=[
                            html.Details(id="aim-prompt-history", className="aim-prompt-history", children=[
                                html.Summary("Version history"),
                                html.Div(className="aim-prompt-history-body", children=[
                                    field("Version", dcc.Dropdown(id="aim-history", options=[], clearable=False, className="aim-select")),
                                    html.Div(id="aim-history-content"),
                                    button("Use as draft", "aim-restore", disabled=True),
                                ]),
                            ]),
                            field("Instructions", dcc.Textarea(id="aim-instructions", value="", className="aim-textarea")),
                            html.Div(className="aim-prompt-settings", children=[
                                field("Model", dcc.Input(id="aim-model", type="text", value="", className="aim-input", debounce=False)),
                                field("Version comment", dcc.Textarea(id="aim-comment", value="", className="aim-comment")),
                            ]),
                            html.Div(className="aim-prompt-actions", children=[
                                html.Span(id="aim-dirty", role="status"),
                                button("Discard changes", "aim-discard"),
                                button("Review changes", "aim-review", primary=True),
                            ]),
                            html.Div(id="aim-review-content"),
                            button("Activate reviewed version", "aim-activate", primary=True, disabled=True),
                            html.Div(id="aim-save-status", role="status"),
                        ]),
                    ]),
                ]),
            ]),
            html.Section(id="aim-browse-panel", style={"display": "none"}, children=[
                html.Div(className="aim-sectionbar", children=[html.P(id="aim-date-basis", className="aim-note"),
                    html.Div([button("Today", "aim-today"), button("MTD", "aim-mtd"), button("Reset filters", "aim-reset")], className="aim-actions")]),
                html.Div(className="aim-browse-filters", children=[
                    field("From", dcc.DatePickerSingle(id="aim-from", date=today.replace(day=1).isoformat(), display_format="DD MMM YYYY", className="aim-date")),
                    field("Through", dcc.DatePickerSingle(id="aim-through", date=today.isoformat(), display_format="DD MMM YYYY", className="aim-date")),
                    field("User", dropdown("aim-browse-user", "All users")),
                    field("Routine / feature", dropdown("aim-browse-workload", "All routines & features")),
                ]),
                html.Div(id="aim-linked-context", className="aim-linked-context", children=[
                    html.Span(id="aim-link-label"), button("Remove chat filter", "aim-unlink")], style={"display": "none"}),
                html.Div(id="aim-chats-tools", children=[
                    html.Div(className="aim-queryrow", children=[
                        field("Search all recorded fields", dcc.Input(id="aim-chat-query", type="search", value="", debounce=0.35,
                              placeholder="Message text, chat ID, execution ID…", className="aim-input")),
                        field("Status", dropdown("aim-chat-status", "All statuses")),
                    ]),
                    html.Details([html.Summary("Visible columns"), dcc.Checklist(id="aim-chat-columns", value=DEFAULT_CHAT_FIELDS,
                        options=[{"label": label, "value": name, "disabled": name == "ID_MESSAGE"} for name, label in CHAT_FIELDS], className="aim-columns")]),
                ]),
                html.Div(id="aim-requests-tools", style={"display": "none"}, children=[
                    html.Div(className="aim-queryrow", children=[
                        field("Search all recorded fields", dcc.Input(id="aim-request-query", type="search", value="", debounce=0.35,
                              placeholder="Request ID, prompt, model output, error…", className="aim-input")),
                        field("Status", dropdown("aim-request-status", "All statuses")),
                    ]),
                    html.Details([html.Summary("More filters · model, prompt version, record type, usage"),
                        html.Div(className="aim-browse-filters", children=[
                            field("Model", dropdown("aim-browse-model", "All models")),
                            field("Prompt version", dropdown("aim-browse-version", "All versions")),
                            field("Record type", dcc.Dropdown(id="aim-record-type", clearable=False, value=ALL, className="aim-select", options=[
                                {"label": "All records", "value": ALL}, {"label": "Individual request", "value": "REQUEST"},
                                {"label": "Historical aggregate", "value": "LEGACY_AGGREGATE"}])),
                            field("Token usage", dcc.Dropdown(id="aim-usage-state", clearable=False, value=ALL, className="aim-select", options=[
                                {"label": "All usage states", "value": ALL}, {"label": "Reported, including zero", "value": "reported"},
                                {"label": "Unreported", "value": "missing"}])),
                        ]),
                    ], className="aim-advanced"),
                    html.Details([html.Summary("Visible columns"), dcc.Checklist(id="aim-request-columns", value=DEFAULT_REQUEST_FIELDS,
                        options=[{"label": label, "value": name, "disabled": name == "LOG_ID"} for name, label in REQUEST_FIELDS], className="aim-columns")]),
                ]),
                html.Div([html.Div(id="aim-result-count"), button("Export all filtered records · CSV", "aim-export")], className="aim-sectionbar"),
                html.Div(id="aim-export-status", role="status"),
                html.Div(id="aim-nav-status", role="status"),
                html.Div(id="aim-chats-error", role="status"), html.Div(id="aim-requests-error", role="status"),
                html.Div(id="aim-chats-results", children=explorer_grid("chats", DEFAULT_CHAT_FIELDS)),
                html.Div(id="aim-requests-results", children=explorer_grid("requests", DEFAULT_REQUEST_FIELDS), style={"display": "none"}),
                html.P("Select a row to inspect it. Sorting and paging query the full filtered table.", className="aim-note"),
                html.Section(id="aim-chat-inspector", className="aim-panel aim-inspector", children=[
                    html.Div([html.H2("Chat inspection"), html.Div([button("Open day conversation", "aim-thread"),
                              button("View linked records →", "aim-chat-requests", primary=True, disabled=True)], className="aim-actions")], className="aim-sectionbar"),
                    html.Div(id="aim-chat-detail", children=html.P("Select a chat interaction.", className="aim-note")),
                ]),
                html.Section(id="aim-request-inspector", className="aim-panel aim-inspector", style={"display": "none"}, children=[
                    html.Div([html.H2("Request inspection"), html.Div([button("Open recorded prompt version", "aim-log-prompt", disabled=True),
                        button("View originating chat →", "aim-request-chat", primary=True, disabled=True)], className="aim-actions")], className="aim-sectionbar"),
                    html.Div(id="aim-request-detail", children=html.P("Select a request record.", className="aim-note")),
                ]),
            ]),
        ]),
    ])


@callback(
    Output("aim-shell", "style"), Output("aim-access", "style"), Output("aim-feedback", "children"),
    Output("aim-usage-user", "options"), Output("aim-browse-user", "options"),
    Output("aim-usage-workload", "options"), Output("aim-browse-workload", "options"),
    Output("aim-chat-status", "options"), Output("aim-request-status", "options"),
    Output("aim-browse-model", "options"), Output("aim-browse-version", "options"),
    Output("aim-prompt-catalog", "data"), Output("aim-prompt", "value"), Output("aim-refreshed", "children"),
    Output("aim-access-message", "children"),
    Input("current-user", "data"), Input("aim-refresh", "n_clicks"), Input("aim-prompt-refresh", "data"),
    State("aim-prompt", "value"),
)
def load_metadata(user, _refresh, _prompt_refresh, selected):
    empty = ({"display": "none"}, {}, [], [], [], [], [], [], [], [], [], [], None, "", "")
    engine = service()
    if not engine.authorized(user):
        profile = engine.identity(user)
        if not profile or not profile.get("user"):
            access_message = "Your sign-in could not be verified. Use the account menu to sign in again."
        elif is_master_role(profile.get("role")):
            access_message = "The server could not verify your Master access. Refresh the page and contact the app administrator if it continues."
        else:
            role = str(profile.get("role") or "").strip() or "no role assigned"
            access_message = [
                f"The server signed you in as {profile['user']} ({role}). AI Maintenance requires a Master key. ",
                dcc.Link("Open UGM Access", href="/keys"),
            ]
        return (*empty[:-1], access_message)
    try:
        data = engine.metadata()
        all_options = lambda label, values: [{"label": label, "value": ALL}, *values]
        prompts = [{key: prompt[key] for key in ("PROMPT_ID", "FEATURE", "PROMPT_KEY", "VERSION")} for prompt in data["prompts"]]
        active_ids = [prompt["PROMPT_ID"] for prompt in prompts]
        selected_value = no_update
        if selected not in active_ids:
            previous = engine.prompt(selected) if selected else None
            match = next((p for p in prompts if previous and p["FEATURE"] == previous["FEATURE"]
                          and p["PROMPT_KEY"] == previous["PROMPT_KEY"]), None)
            selected_value = match["PROMPT_ID"] if match else active_ids[0] if active_ids else None
        return ({}, {"display": "none"}, [], all_options("All users", data["users"]), all_options("All users", data["users"]),
                all_options("All routines & features", data["workloads"]), all_options("All routines & features", data["workloads"]),
                all_options("All statuses", [{"label": s, "value": s} for s in data["statuses"]["chats"]]),
                all_options("All statuses", [{"label": s, "value": s} for s in data["statuses"]["requests"]]),
                all_options("All models", data["models"]), all_options("All versions", data["versions"]), prompts, selected_value,
                "Updated at " + engine.now().strftime("%H:%M:%S · %d %b %Y") + " · São Paulo", "")
    except Exception:
        logger.exception("Could not load AI Maintenance metadata")
        return ({}, {"display": "none"}, message("Unable to load AI Maintenance. Try Refresh.", error=True), *empty[3:])


@callback(Output("aim-prompt", "options"), Output("aim-prompt-search-status", "children"),
          Input("aim-prompt-catalog", "data"), Input("aim-prompt-search", "value"))
def filter_prompt_catalog(prompts, search):
    if not prompts:
        return [], "" if prompts is None else "No available prompts."
    terms = (search or "").casefold().replace("_", " ").split()
    choices = []
    for prompt in prompts:
        key = prompt["PROMPT_KEY"]
        feature = prompt["FEATURE"]
        haystack = f"{feature} {key}".casefold().replace("_", " ")
        if not all(term in haystack for term in terms):
            continue
        choices.append({
            "value": prompt["PROMPT_ID"],
            "label": html.Span([
                html.Span(key, className="aim-prompt-name"),
                html.Small(feature, className="aim-prompt-feature"),
                html.Small(f"v{prompt['VERSION']}", className="aim-prompt-version"),
            ], className="aim-prompt-choice"),
        })
    return choices, "" if choices else "No prompts match your search."


@callback(
    Output("aim-usage-panel", "style"), Output("aim-prompts-panel", "style"), Output("aim-browse-panel", "style"),
    Output("aim-chats-tools", "style"), Output("aim-requests-tools", "style"),
    Output("aim-chats-results", "style"), Output("aim-requests-results", "style"),
    Output("aim-chat-inspector", "style"), Output("aim-request-inspector", "style"), Output("aim-date-basis", "children"),
    Input("aim-tab", "value"),
)
def switch_tab(tab):
    visible = lambda active: {} if active else {"display": "none"}
    return (visible(tab == "usage"), visible(tab == "prompts"), visible(tab in ("chats", "requests")),
            visible(tab == "chats"), visible(tab == "requests"), visible(tab == "chats"), visible(tab == "requests"),
            visible(tab == "chats"), visible(tab == "requests"),
            "Dates filter the chat operational date · São Paulo" if tab == "chats" else "Dates filter request start times · São Paulo")


@callback(Output("aim-activities-panel", "style"), Input("aim-tab", "value"))
def switch_activity_tab(tab):
    return {} if tab == "activities" else {"display": "none"}


clientside_callback("""function(children) {
    window.requestAnimationFrame(function() {
        var chat = document.getElementById('aim-act-chat');
        if (chat) { chat.scrollTop = chat.scrollHeight; }
    });
    return null;
}""", Output("aim-act-scroll", "data"), Input("aim-act-chat", "children"))


RECURRENCE_LABELS = {"DAILY": "Todos os dias", "WEEKDAYS": "Segunda a sexta", "WEEKLY": "Semanal", "MANUAL": "Manual"}
WEEKDAY_LABELS = ("segunda", "terça", "quarta", "quinta", "sexta", "sábado", "domingo")


def activity_schedule_label(activity):
    label = RECURRENCE_LABELS.get(activity.get("RECURRENCE"), "Manual")
    if activity.get("RECURRENCE") == "WEEKLY" and activity.get("WEEKDAY") is not None:
        label += " · " + WEEKDAY_LABELS[activity["WEEKDAY"]]
    return label + " · " + (activity.get("DEADLINE_TIME") or "sem horário")


@callback(Output("aim-act-routines", "children"), Output("aim-act-activities", "children"),
          Input("current-user", "data"), Input("aim-act-selection", "data"),
          Input("aim-act-refresh", "data"), Input("aim-tab", "value"), Input("aim-refresh", "n_clicks"))
def activity_navigation(user, selection, _refresh, tab, _page_refresh):
    engine = activity_service()
    if not engine.authorized(user):
        return [], []
    if tab != "activities":
        return no_update, no_update
    try:
        rows = engine.catalog(user)
        routine_id = (selection or {}).get("routine") or (rows[0]["ID_ROUTINE"] if rows else None)
        activity_id = (selection or {}).get("activity")
        menu, seen, group = [], set(), None
        for row in rows:
            if row["ID_ROUTINE"] in seen:
                continue
            seen.add(row["ID_ROUTINE"])
            if row["NM_GROUP"] != group:
                group = row["NM_GROUP"]
                menu.append(html.Div(group, className="routine-menu-group"))
            menu.append(html.Button(row["NM_ROUTINE"], id={"type": "aim-act-routine", "routine": row["ID_ROUTINE"]},
                n_clicks=0, type="button", className="routine-menu-button" + (" routine-menu-selected" if row["ID_ROUTINE"] == routine_id else "")))
        activities = [html.Button([html.Strong(row["NM_ACTIVITY"]), html.Span(activity_schedule_label(row))],
            id={"type": "aim-act-activity", "routine": routine_id, "activity": row["ID_ACTIVITY"]}, n_clicks=0, type="button",
            className="aim-activity-choice" + (" aim-activity-choice-selected" if row["ID_ACTIVITY"] == activity_id else ""))
            for row in rows if row["ID_ROUTINE"] == routine_id and row["ID_ACTIVITY"]]
        return menu, activities or html.P("Nenhuma atividade ativa nesta rotina.", className="aim-note")
    except Exception:
        logger.exception("Could not load maintenance activity navigation")
        return message("Não foi possível carregar as rotinas.", error=True), []


@callback(Output("aim-act-selection", "data"),
          Input({"type": "aim-act-routine", "routine": DASH_ALL}, "n_clicks"),
          Input({"type": "aim-act-activity", "routine": DASH_ALL, "activity": DASH_ALL}, "n_clicks"),
          Input("current-user", "data"), Input("aim-act-refresh", "data"),
          State("aim-act-selection", "data"), prevent_initial_call=True)
def choose_maintenance_activity(routine_clicks, activity_clicks, user, _refresh, selection):
    if ctx.triggered_id == "current-user" or not activity_service().authorized(user):
        return None
    trigger = ctx.triggered_id
    if not isinstance(trigger, dict):
        if selection and selection.get("activity"):
            rows = activity_service().catalog(user)
            if not any(row["ID_ROUTINE"] == selection.get("routine") and row["ID_ACTIVITY"] == selection["activity"] for row in rows):
                return {"routine": selection["routine"], "activity": None}
        return no_update
    if not any((routine_clicks if trigger["type"] == "aim-act-routine" else activity_clicks) or []):
        raise PreventUpdate
    rows = activity_service().catalog(user)
    if not any(row["ID_ROUTINE"] == trigger["routine"] and (not trigger.get("activity") or row["ID_ACTIVITY"] == trigger["activity"]) for row in rows):
        raise PreventUpdate
    return {"routine": trigger["routine"], "activity": trigger.get("activity")}


def maintenance_diff(proposal, snapshot):
    if proposal["action"] == "delete":
        return html.P("Excluir esta atividade dos menus e cronogramas e cancelar suas execuções pendentes de revisão. O histórico será preservado.", className="aim-error aim-feedback")
    changes, activity = proposal["changes"], snapshot["activity"]
    rows = []
    for key, column, label in (("name", "NM_ACTIVITY", "Nome"), ("description", "DS_ACTIVITY", "Descrição")):
        if changes[key] is not None:
            rows.append(html.Tr([html.Th(label), html.Td(activity[column]), html.Td(changes[key])]))
    if changes["schedule"]:
        schedule = changes["schedule"]
        after = dict(RECURRENCE=schedule["recurrence"], DEADLINE_TIME=schedule["deadline_time"], WEEKDAY=schedule["weekday"])
        rows.append(html.Tr([html.Th("Cronograma"), html.Td(activity_schedule_label(activity)), html.Td(activity_schedule_label(after))]))
    content = [html.Table([html.Thead(html.Tr([html.Th("Campo"), html.Th("Atual"), html.Th("Proposto")])), html.Tbody(rows)], className="aim-activity-diff")] if rows else []
    if changes["instructions"] is not None:
        original = (snapshot["prompt"] or {}).get("INSTRUCTIONS", "")
        diff = "\n".join(difflib.unified_diff(original.splitlines(), changes["instructions"].splitlines(), fromfile="Prompt atual", tofile="Prompt proposto", lineterm=""))
        content.extend([html.P("O novo prompt será exclusivo desta atividade.", className="aim-note"),
                        details("Alterações no prompt", diff, opened=True), details("Prompt proposto completo", changes["instructions"])])
    return content


@callback(Output("aim-act-heading", "children"), Output("aim-act-workspace", "style"),
          Output("aim-act-chat", "children"), Output("aim-act-config", "children"), Output("aim-act-files", "children"),
          Output("aim-act-proposal", "data"), Output("aim-act-review", "style"), Output("aim-act-diff", "children"),
          Output("aim-act-model", "value"),
          Input("current-user", "data"), Input("aim-act-selection", "data"), Input("aim-act-refresh", "data"),
          Input("aim-tab", "value"), Input("aim-refresh", "n_clicks"))
def load_activity_maintenance(user, selection, _refresh, tab, _page_refresh):
    hidden = {"display": "none"}
    empty = (html.H2("Selecione uma atividade à esquerda"), hidden, [], [], [], None, hidden, [], "")
    engine = activity_service()
    if not engine.authorized(user):
        return empty
    if tab != "activities":
        return (no_update,) * len(empty)
    if not isinstance(selection, dict) or not selection.get("activity"):
        return empty
    try:
        snapshot = engine.workspace(user, selection["routine"], selection["activity"])
        activity = snapshot["activity"]
        heading = [html.Div(activity["NM_ROUTINE"], className="aim-eyebrow"), html.H2(activity["NM_ACTIVITY"])]
        chat = []
        labels = {"APPLIED": "Alterações aplicadas", "CANCELLED": "Proposta descartada", "PENDING": "Aguardando revisão"}
        for row in snapshot["history"]:
            chat.append(html.Div([html.Small(local_stamp(row["TS_MESSAGE"])), html.Div(row["USER_MESSAGE"], className="aim-message-text")],
                                 className="aim-activity-bubble aim-activity-bubble-user"))
            chat.append(html.Div([html.Small("Assistente"), dcc.Markdown(row["ASSISTANT_MESSAGE"] or "Preparando resposta…", dangerously_allow_html=False),
                                 html.Span(labels.get(row["REVIEW_STATUS"], "Pedido não concluído" if row["STATUS"] == "FAILED" else ""), className="aim-activity-review-status")],
                                 className="aim-activity-bubble"))
        if not chat:
            chat = html.Div([html.H3("Como esta atividade deve funcionar?"), html.P("Conte o que deve mudar e envie exemplos dos inputs. Esta conversa fica salva para você nesta atividade.")], className="aim-activity-empty")
        prompt = snapshot["prompt"]
        config = [html.P(activity["DS_ACTIVITY"], className="aim-note"), html.Strong(activity_schedule_label(activity)),
                  html.P("São Paulo · prazo da atividade", className="aim-note"),
                  details("Prompt ativo" + (f" · v{prompt['VERSION']}" if prompt else ""), prompt["INSTRUCTIONS"] if prompt else "Sem prompt operacional configurado.")]
        options = json.loads(activity["OPTIONS_JSON"])
        if options.get("implementation_status") in ("mock", "pending_script"):
            config.append(message("Esta atividade está em preparação. Alterar o prompt não implementa seu processamento de dados."))
        files = [html.Div([html.Strong(item["FILENAME"]), html.Small(f"{item['SIZE_BYTES']:,} bytes · {item['EXTRACTION_NOTE']}"),
                          html.Details([html.Summary("Ver texto extraído"), html.Pre(item["EXTRACTED_TEXT"], className="aim-raw")]),
                          button("Remover exemplo", {"type": "aim-act-remove", "file": item["ID_FILE"]}, n_clicks=0)], className="aim-activity-file")
                 for item in snapshot["examples"]] or html.P("Os arquivos enviados com seus pedidos ficam disponíveis nesta conversa.", className="aim-note")
        pending = next((row for row in reversed(snapshot["history"]) if row["REVIEW_STATUS"] == "PENDING"), None)
        if pending and pending["SNAPSHOT_HASH"] == snapshot["digest"]:
            return heading, {}, chat, config, files, pending["ID_MESSAGE"], {}, maintenance_diff(json.loads(pending["PROPOSAL_JSON"]), snapshot), snapshot["model"]
        if pending:
            chat.append(message("A configuração mudou desde a proposta. Envie um novo pedido para revisar os valores atuais.", error=True))
        return heading, {}, chat, config, files, None, hidden, [], snapshot["model"]
    except (ValueError, PermissionError) as exc:
        return (message(str(exc), error=True), *empty[1:])
    except Exception:
        logger.exception("Could not load activity maintenance conversation")
        return (message("Não foi possível abrir esta conversa. Tente atualizar.", error=True), *empty[1:])


@callback(Output("aim-act-upload-names", "children"), Input("aim-act-upload", "filename"))
def maintenance_upload_names(names):
    return "Selecionados para o próximo envio: " + ", ".join(names) if names else ""


@callback(Output("aim-act-text", "value", allow_duplicate=True), Output("aim-act-upload", "contents", allow_duplicate=True),
          Output("aim-act-upload", "filename", allow_duplicate=True), Output("aim-act-feedback", "children", allow_duplicate=True),
          Input("aim-act-selection", "data"), Input("current-user", "data"), prevent_initial_call=True)
def reset_maintenance_draft(_selection, _user):
    return "", None, None, []


@callback(Output("aim-act-refresh", "data"), Output("aim-act-feedback", "children"),
          Output("aim-act-text", "value"), Output("aim-act-upload", "contents"), Output("aim-act-upload", "filename"),
          Input("aim-act-send", "n_clicks"), Input("aim-act-apply", "n_clicks"), Input("aim-act-cancel", "n_clicks"),
          Input({"type": "aim-act-remove", "file": DASH_ALL}, "n_clicks"),
          State("current-user", "data"), State("aim-act-selection", "data"), State("aim-act-text", "value"),
          State("aim-act-upload", "contents"), State("aim-act-upload", "filename"), State("aim-act-model", "value"),
          State("aim-act-proposal", "data"), State("aim-act-refresh", "data"), prevent_initial_call=True,
          running=[(Output("aim-act-send", "disabled"), True, False), (Output("aim-act-apply", "disabled"), True, False),
                   (Output("aim-act-cancel", "disabled"), True, False), (Output("aim-act-text", "disabled"), True, False),
                   (Output("aim-act-upload", "disabled"), True, False), (Output("aim-act-model", "disabled"), True, False),
                   (Output("aim-act-busy", "style"), {}, {"display": "none"})])
def maintenance_action(send, apply, cancel, removals, user, selection, text, contents, filenames, model, proposal_id, refresh):
    trigger = ctx.triggered_id
    if (isinstance(trigger, dict) and not any(removals or [])) or (not isinstance(trigger, dict) and not {"aim-act-send": send, "aim-act-apply": apply, "aim-act-cancel": cancel}.get(trigger)):
        raise PreventUpdate
    engine = activity_service()
    try:
        if not engine.authorized(user):
            raise PermissionError("Ative um perfil master para configurar atividades.")
        if not isinstance(selection, dict) or not selection.get("activity"):
            raise ValueError("Selecione uma atividade antes de continuar.")
        routine_id, activity_id = selection["routine"], selection["activity"]
        if trigger == "aim-act-send":
            engine.send(user, routine_id, activity_id, text, model=model, contents=contents, filenames=filenames)
            return (refresh or 0) + 1, [], "", None, None
        if isinstance(trigger, dict):
            engine.remove_file(user, routine_id, activity_id, trigger["file"])
            feedback = "Exemplo removido dos próximos pedidos."
        else:
            engine.review(user, routine_id, activity_id, proposal_id, apply=trigger == "aim-act-apply")
            feedback = "Alterações aplicadas à atividade." if trigger == "aim-act-apply" else "Proposta descartada."
        return (refresh or 0) + 1, message(feedback), no_update, no_update, no_update
    except (ValueError, PermissionError) as exc:
        return (refresh or 0) + 1, message(str(exc), error=True), no_update, no_update, no_update
    except Exception:
        logger.exception("Activity maintenance action failed")
        return (refresh or 0) + 1, message("Não foi possível concluir o pedido. Verifique o modelo, a conexão e tente novamente.", error=True), no_update, no_update, no_update


def usage_table(identity, rows, columns):
    return dag.AgGrid(id=identity, rowData=rows, columnDefs=columns, className="ag-theme-alpine aim-grid aim-usage-grid",
                     defaultColDef={"resizable": True, "sortable": True, "flex": 1, "minWidth": 65,
                                    "wrapText": True, "autoHeight": True, "wrapHeaderText": True, "autoHeaderHeight": True},
                     dashGridOptions={"domLayout": "autoHeight", "suppressHorizontalScroll": False,
                                      "overlayNoRowsTemplate": "No records match these filters."}, style={"width": "100%"})


def usage_chart_options(chart_type, height, *, empty=None):
    options = {
        "chart": {"type": chart_type, "height": height, "backgroundColor": "transparent",
                  "spacing": [12, 4, 4, 4], "style": {"fontFamily": "var(--font-body, Arial, sans-serif)"}},
        "title": {"text": None},
        "credits": {"enabled": False},
        "legend": {"enabled": False},
        "lang": {"thousandsSep": ","},
        "tooltip": {"backgroundColor": "#fff", "borderColor": "#dce4eb", "borderRadius": 8, "padding": 10,
                    "shadow": False, "style": {"color": "#26364a", "fontSize": "12px"}},
        "plotOptions": {"series": {"animation": False}},
        "series": [],
    }
    if empty:
        options.update(
            subtitle={"text": empty, "verticalAlign": "middle", "floating": True, "style": {"color": "#657080", "fontSize": "13px"}},
            xAxis={"visible": False}, yAxis={"visible": False},
        )
    return options


def usage_chart(chart_id, options, *, min_height=None):
    height = options["chart"]["height"] if min_height is None else min_height
    return html.Div([
        dcc.Store(id=f"{chart_id}-options", data=options),
        html.Div(id=chart_id, className="aim-chart-canvas"),
    ], className="aim-chart", style={"minHeight": f"{height}px"})


for chart_id in ("aim-token-flow", "aim-usage-by-person", "aim-model-timing", "aim-tokens-by-outcome"):
    clientside_callback(
        ClientsideFunction(namespace="highcharts", function_name="renderAIUsageChart"),
        Output(chart_id, "children"), Input(f"{chart_id}-options", "data"), State(chart_id, "id"),
    )


def flow_chart_options(paths):
    if not paths:
        return usage_chart_options("sankey", 245, empty="No tokens to plot for this period")
    stages = ("asset", "activity", "user")
    palette = {"asset": "#5382a2", "activity": "#298477", "user": "#655997"}
    link_colors = {"asset": "#638fb0", "activity": "#3f9587"}
    totals = {stage: {} for stage in stages}
    links = {}
    for row in paths:
        for stage in stages:
            label = row[stage]
            totals[stage][label] = totals[stage].get(label, 0) + row["tokens"]
        for left, right in zip(stages, stages[1:]):
            key = (f"{left}:{row[left]}", f"{right}:{row[right]}", link_colors[left])
            links[key] = links.get(key, 0) + row["tokens"]
    labels = {stage: sorted(totals[stage], key=lambda label: (-totals[stage][label], label.casefold())) for stage in stages}
    nodes = [{"id": f"{stage}:{label}", "name": label, "color": palette[stage], "column": column,
              "custom": {"label": label if len(label) <= 18 else label[:17].rstrip() + "…"}}
             for column, stage in enumerate(stages) for label in labels[stage]]
    options = usage_chart_options("sankey", max(252, 32 * max(map(len, labels.values())) + 36))
    options["chart"]["spacing"] = [14, 7, 10, 7]
    options["series"] = [{
        "type": "sankey", "nodes": nodes, "keys": ["from", "to", "weight", "color"],
        "data": [[source, target, weight, color] for (source, target, color), weight in links.items()],
        "nodePadding": 22, "nodeWidth": 10, "minLinkWidth": 2, "linkOpacity": 0.34, "curveFactor": 0.36,
        "dataLabels": {"nodeFormat": "{point.options.custom.label}",
                       "style": {"color": "#253448", "fontSize": "12px", "fontWeight": "600", "textOutline": "3px #fff"}},
        "states": {"inactive": {"opacity": 0.18}, "hover": {"linkOpacity": 0.65}},
        "tooltip": {
            "nodeFormat": "<b>{point.name}</b><br/>{point.sum:,.0f} tokens",
            "pointFormat": "{point.fromNode.name} → {point.toNode.name}<br/><b>{point.weight:,.0f} tokens</b>",
        },
    }]
    return options


def people_chart_options(rows):
    tokens = {}
    for row in rows:
        label = row["USERNAME"] or "Unattributed"
        if row["TOTAL_TOKENS"] is not None and row["TOTAL_TOKENS"] > 0:
            tokens[label] = tokens.get(label, 0) + row["TOTAL_TOKENS"]
    if not tokens:
        return usage_chart_options("pie", None, empty="No tokens to plot for this period")
    ranked = sorted(tokens.items(), key=lambda item: (-item[1], item[0].casefold()))
    colors = ("#247f73", "#5582a3", "#7769a5", "#bc814b", "#59765e", "#9f5c7b", "#6577a1", "#9c794f")
    options = usage_chart_options("pie", None)
    options["chart"]["spacing"] = [6, 4, 6, 4]
    options["tooltip"].update(headerFormat="", pointFormat="<b>{point.name}</b><br/>{point.y:,.0f} tokens · {point.percentage:.1f}%")
    options.update(
        custom={"donutTotal": number(sum(tokens.values()))},
        series=[{"type": "pie", "innerSize": "75%", "size": "98%", "borderColor": "#fff", "borderWidth": 2,
                 "dataLabels": {"enabled": False}, "states": {"hover": {"halo": {"size": 4}}},
                 "data": [{"name": label, "y": value, "color": colors[index % len(colors)]}
                          for index, (label, value) in enumerate(ranked)]}],
    )
    return options


def people_chart(rows):
    options = people_chart_options(rows)
    chart = usage_chart("aim-usage-by-person", options, min_height=264)
    if not options["series"]:
        return [chart]
    points = options["series"][0]["data"]
    total = sum(point["y"] for point in points)
    return [chart, html.Ul([
        html.Li([
            html.Span(className="aim-chart-swatch", style={"backgroundColor": point["color"]}, **{"aria-hidden": "true"}),
            html.Span(point["name"]),
            html.Span(f"{point['y'] / total:.1%}", title=f"{number(point['y'])} tokens"),
        ]) for point in points
    ], className="aim-people-legend", tabIndex=0, **{"aria-label": "Share of reported tokens by person"})]


def usage_bar_options(categories, axis_title, height, *, empty):
    options = usage_chart_options("bar", height, empty=empty if not categories else None)
    if categories:
        options.update(
            xAxis={"categories": categories, "lineColor": "#dce4eb", "tickLength": 0,
                   "labels": {"style": {"color": "#334155", "fontSize": "12px", "width": "145px", "textOverflow": "ellipsis"}}},
            yAxis={"min": 0, "title": {"text": axis_title, "style": {"color": "#657080", "fontSize": "11px"}},
                   "gridLineColor": "#e9eef3", "tickPixelInterval": 85, "maxPadding": 0.16,
                   "labels": {"style": {"color": "#657080", "fontSize": "11px"}}},
        )
        options["plotOptions"]["bar"] = {"borderWidth": 0, "borderRadius": 3, "maxPointWidth": 18, "groupPadding": 0.13}
    return options


def reliability_chart_options(data):
    models = data["models"]
    speed = usage_bar_options([row["model"] for row in models], "Elapsed seconds", max(228, 48 * len(models) + 72),
                              empty="No completed calls with recorded timing")
    if models:
        speed.update(
            legend={"enabled": True, "align": "left", "verticalAlign": "top", "padding": 0, "margin": 16,
                    "symbolRadius": 2, "itemStyle": {"fontSize": "12px", "fontWeight": "500", "color": "#334155"}},
            series=[{"type": "bar", "name": label, "color": color,
                     "data": [{"y": row[key], "custom": {"calls": row["calls"]}} for row in models]}
                    for key, label, color in (("median", "Median", "#5687ab"), ("p95", "95th percentile", "#655997"))],
        )
        speed["tooltip"].update(pointFormat="{series.name} · <b>{point.y:.2f} seconds</b><br/>{point.custom.calls:,.0f} completed calls")
        speed["plotOptions"]["bar"]["dataLabels"] = {
            "enabled": True, "format": "{point.y:,.2f}s", "style": {"color": "#334155", "textOutline": "none", "fontWeight": "500"},
        }
    rows = [row for row in data["outcomes"] if row["calls"]]
    labels = {"completed": "Completed", "failed": "Failed", "invalid_response": "Invalid response", "running": "Running"}
    outcomes = usage_bar_options([labels[row["status"]] for row in rows], "Reported tokens", 228,
                                 empty="No model calls in this period")
    if rows:
        outcomes["yAxis"].update(allowDecimals=False, tickPixelInterval=105)
        outcomes["yAxis"]["labels"]["format"] = "{value:,.0f}"
        outcomes["plotOptions"]["bar"]["dataLabels"] = {
            "enabled": True, "format": "{point.y:,.0f}", "nullFormat": "Unreported",
            "style": {"color": "#526177", "fontWeight": "500", "textOutline": "none"},
        }
        colors = {"completed": "#247f73", "failed": "#aa586a", "invalid_response": "#ad763b", "running": "#8292a8"}
        points = [{"y": row["tokens"], "color": colors[row["status"]],
                   "custom": {"calls": row["calls"], "reported": row["reported"]}} for row in rows]
        coverage = "{point.custom.reported:,.0f} of {point.custom.calls:,.0f} calls reported usage"
        outcomes["tooltip"].update(pointFormat="<b>{point.y:,.0f} tokens</b><br/>" + coverage,
                                   nullFormat="<b>Unreported</b><br/>" + coverage)
        outcomes["series"] = [{"type": "bar", "name": "Reported tokens", "nullInteraction": True, "data": points}]
    return speed, outcomes


@callback(Output("aim-usage-calendar", "children"), Output("aim-usage-calendar-range", "children"),
          Output("aim-usage-calendar-scale", "children"),
          Input("current-user", "data"), Input("aim-usage-date", "date"), Input("aim-usage-user", "value"),
          Input("aim-usage-workload", "value"), Input("aim-refresh", "n_clicks"))
def load_usage_calendar(user, as_of, username, workload, _refresh):
    engine = service()
    if not engine.authorized(user):
        return [], "", []
    try:
        rows = {row["day"]: row for row in engine.usage_calendar(as_of, user=username, workload=workload)}
        end = date.fromisoformat(as_of)
        tokens = rows[as_of]["tokens"] if as_of in rows else 0
        label = "Usage unreported" if tokens is None else f"{number(tokens)} tokens"
        data = {day: row["tokens"] for day, row in rows.items() if row["tokens"] is not None}
        peak = max(data.values(), default=0)
        colors = ["#e4f2ee", "#b5dbd1", "#76b9a9", "#39897b", "#1b655a"]
        heatmap = dmc.Heatmap(
            id="aim-usage-heatmap", data=data, startDate=usage_start(as_of, "YTD").isoformat(), endDate=as_of,
            domain=[0, max(1, peak)], colors=colors,
            rectSize=13, rectRadius=3, gap=4, fontSize=12, weekdaysLabelsWidth=34, monthsLabelsHeight=22,
            splitMonths=True, withOutsideDates=False, withMonthLabels=True,
            withWeekdayLabels=True, withTooltip=True, getTooltipLabel={"function": "aiUsageDayTooltip", "options": rows},
            **{"aria-label": "Year-to-date reported tokens per day"},
        )
        scale = []
        if peak > 0:
            scale = [html.Span("0"), html.Span([
                html.Span(className="aim-calendar-swatch", style={"backgroundColor": color}) for color in colors
            ], className="aim-calendar-scale-colors", **{"aria-hidden": "true"}), html.Span(f"{number(peak)} tokens")]
        return heatmap, f"Through {end:%d %b %Y} · {label} that day", scale
    except (ValueError, TypeError):
        return message("Choose a valid reference date and filters.", error=True), "", []
    except Exception:
        logger.exception("Could not load the AI usage calendar")
        return message("Unable to load the usage calendar. Try Refresh.", error=True), "", []


@callback(Output("aim-reliability-health", "children"), Output("aim-reliability-range", "children"),
          Output("aim-reliability-content", "children"), Input("current-user", "data"),
          Input("aim-usage-date", "date"), Input("aim-usage-user", "value"), Input("aim-usage-workload", "value"),
          Input("aim-period", "value"), Input("aim-refresh", "n_clicks"))
def load_reliability(user, as_of, username, workload, period, _refresh):
    engine = service()
    if not engine.authorized(user):
        return [], "", []
    try:
        data = engine.usage_reliability(as_of, user=username, workload=workload, period=period)
        start, end = date.fromisoformat(data["start"]), date.fromisoformat(data["end"])
        days = f"{end:%d %b %Y}" if start == end else f"{start:%d %b} – {end:%d %b %Y}"
        count = data["calls"]
        health = [html.Span([
            f"{label} ", html.Strong(f"{number(value)} / {number(count)} · {value / count:.1%}" if count else "—"),
        ]) for label, value in (("Failed or invalid", data["errors"]), ("Usage reported", data["reported"]))]
        speed, outcomes = reliability_chart_options(data)
        charts = html.Div([
            html.Section([html.H4("Processing time by model"),
                          html.P("Median and 95th percentile · completed calls", className="aim-note"),
                          usage_chart("aim-model-timing", speed)], className="aim-panel aim-usage-plot"),
            html.Section([html.H4("Reported tokens by outcome"), usage_chart("aim-tokens-by-outcome", outcomes)],
                         className="aim-panel aim-usage-plot"),
        ], className="aim-reliability-charts")
        return health, days, charts
    except (ValueError, TypeError):
        return [], "", message("Choose a valid reference date and timeframe.", error=True)
    except Exception:
        logger.exception("Could not load AI reliability and speed")
        return [], "", message("Unable to load reliability and speed. Try Refresh.", error=True)


@callback(Output("aim-usage-content", "children"), Output("aim-usage-tables", "children"),
          Input("current-user", "data"), Input("aim-usage-date", "date"),
          Input("aim-usage-user", "value"), Input("aim-usage-workload", "value"), Input("aim-period", "value"),
          Input("aim-refresh", "n_clicks"))
def load_usage(user, as_of, username, workload, period, _refresh):
    engine = service()
    if not engine.authorized(user):
        return [], []
    try:
        snapshot = engine.usage(as_of, user=username, workload=workload, period=period)
        chosen = snapshot["selected"]
        interactions = [row["INTERACTIONS"] for row in snapshot["user_routines"] if row["INTERACTIONS"] is not None]
        metrics = [
            ("Reported tokens", chosen["TOTAL_TOKENS"]),
            ("Routine interactions", sum(interactions) if interactions else None),
            ("Model calls", chosen["REQUESTS"]),
        ]
        numeric_columns = [{"headerName": label, "field": name, "type": "numericColumn", "valueFormatter":
                            {"function": "params.value == null ? '—' : params.value.toLocaleString('en-US')"}}
                           for name, label in (("REQUESTS", "Calls"), ("INPUT_TOKENS", "Input"), ("OUTPUT_TOKENS", "Output"), ("TOTAL_TOKENS", "Total"))]
        user_column = {"field": "USERNAME", "headerName": "User", "flex": 1.6, "tooltipField": "USERNAME",
                       "valueFormatter": {"function": "params.value || 'Unattributed'"}}
        routine_column = {"field": "ROUTINE_NAME", "headerName": "Routine / feature", "flex": 1.8, "tooltipField": "ROUTINE_NAME"}
        interaction_column = {"field": "INTERACTIONS", "headerName": "Interactions", "type": "numericColumn", "valueFormatter":
                              {"function": "params.value == null ? '—' : params.value.toLocaleString('en-US')"}}
        overview = html.Dl([
            html.Div([html.Dt(label), html.Dd(number(value))])
            for label, value in metrics
        ], className="aim-usage-totals")
        charts = html.Div([
            html.Section([
                html.Div([html.H3("Token flow"), html.Span("Width shows reported tokens", className="aim-note")],
                         className="aim-usage-section-heading"),
                html.Div([html.Span("Asset class"), html.Span("Activity"), html.Span("User")],
                         className="aim-flow-stages", **{"aria-hidden": "true"}),
                usage_chart("aim-token-flow", flow_chart_options(snapshot["flow"])),
            ], className="aim-panel aim-usage-plot aim-flow-panel"),
            html.Section([
                html.H3("Usage by person"),
                *people_chart(snapshot["users"]),
            ], className="aim-panel aim-usage-plot aim-people-panel"),
        ], className="aim-usage-charts")
        details = html.Details([
            html.Summary("Exact values by user, routine and model"),
            html.Div(className="aim-breakdowns", children=[
                html.Section([html.H4("By user"), usage_table("aim-usage-users-grid", snapshot["users"],
                    [user_column, *numeric_columns])], className="aim-panel"),
                html.Section([html.H4("By routine / feature"), usage_table("aim-usage-workloads-grid", snapshot["workloads"],
                    [routine_column, *numeric_columns])], className="aim-panel"),
                html.Section([html.H4("By model"), usage_table("aim-usage-models-grid", snapshot["models"], [
                    {"field": "MODEL", "headerName": "Model", "flex": 1.8, "valueFormatter":
                     {"function": "params.value == null ? 'Unknown model' : params.value"}}, *numeric_columns])],
                    className="aim-panel aim-breakdown-wide"),
                html.Section([html.H4("By user × routine / feature"), usage_table("aim-usage-user-routines-grid",
                    snapshot["user_routines"], [user_column, routine_column, *numeric_columns[1:], interaction_column])],
                    className="aim-panel aim-breakdown-wide"),
            ]),
        ], className="aim-usage-details")
        coverage = html.P(
            f"{number(chosen['MISSING_USAGE'])} calls with unreported usage · "
            f"{number(chosen['HISTORICAL_RECORDS'])} historical aggregates. "
            "Interactions count routine chat exchanges. Tokens use request start dates.",
            className="aim-note",
        )
        return [overview, charts], [details, coverage]
    except (ValueError, TypeError):
        return message("Choose a valid reference date and filters.", error=True), []
    except Exception:
        logger.exception("Could not load AI usage")
        return message("Unable to load AI usage. Try Refresh.", error=True), []


@callback(Output("aim-usage-user", "value"), Output("aim-usage-workload", "value"),
          Input("aim-usage-users-grid", "cellClicked"), Input("aim-usage-workloads-grid", "cellClicked"),
          Input("aim-usage-user-routines-grid", "cellClicked"), prevent_initial_call=True)
def usage_drilldown(user_click, workload_click, user_routine_click):
    if ctx.triggered_id == "aim-usage-users-grid" and user_click and user_click.get("data"):
        return user_click["data"].get("USERNAME") or UNKNOWN, no_update
    if ctx.triggered_id == "aim-usage-workloads-grid" and workload_click and workload_click.get("data"):
        return no_update, workload_click["data"]["WORKLOAD"]
    if ctx.triggered_id == "aim-usage-user-routines-grid" and user_routine_click and user_routine_click.get("data"):
        row = user_routine_click["data"]
        return row.get("USERNAME") or UNKNOWN, row["WORKLOAD"]
    raise PreventUpdate


FILTER_PROPS = [
    ("start", "aim-from", "date"), ("end", "aim-through", "date"),
    ("user", "aim-browse-user", "value"), ("workload", "aim-browse-workload", "value"),
    ("chat_status", "aim-chat-status", "value"), ("request_status", "aim-request-status", "value"),
    ("chat_query", "aim-chat-query", "value"), ("request_query", "aim-request-query", "value"),
    ("model", "aim-browse-model", "value"), ("version", "aim-browse-version", "value"),
    ("record_type", "aim-record-type", "value"), ("usage", "aim-usage-state", "value"),
    ("chat_id", "aim-link-chat", "data"),
]


@callback(Output("aim-query", "data"), Output("aim-chats-results", "children"),
          Output("aim-requests-results", "children"), Output("aim-result-count", "children"),
          Input("aim-tab", "value"), Input("current-user", "data"), Input("aim-refresh", "n_clicks"),
          Input("aim-chat-columns", "value"), Input("aim-request-columns", "value"),
          *[Input(identity, prop) for _, identity, prop in FILTER_PROPS])
def prepare_explorer(tab, user, _refresh, chat_columns, request_columns, *values):
    engine = service()
    if not engine.authorized(user):
        return None, explorer_grid("chats", chat_columns), explorer_grid("requests", request_columns), ""
    if tab not in ("chats", "requests"):
        return no_update, no_update, no_update, ""
    filters = dict(zip((key for key, _, _ in FILTER_PROPS), values))
    try:
        stats = engine.summary(tab, filters)
        summary = (f"{number(stats['records'])} chat interactions · grouped by operational date, routine, activity and user" if tab == "chats" else
                   f"{number(stats['requests'])} model calls · {number(stats['historical'])} historical aggregates · "
                   f"{number(stats['total'])} reported tokens · {number(stats['missing'])} records without reported usage")
        columns = chat_columns if tab == "chats" else request_columns
        cache_key = hashlib.sha256(json.dumps([tab, filters, columns, _refresh], sort_keys=True).encode()).hexdigest()
        # A new React key discards the infinite-row cache when its query changes.
        grid = html.Div(explorer_grid(tab, columns), key=cache_key)
        return filters, grid if tab == "chats" else no_update, grid if tab == "requests" else no_update, summary
    except ValueError as exc:
        return None, explorer_grid("chats", chat_columns), explorer_grid("requests", request_columns), message(str(exc), error=True)
    except Exception:
        logger.exception("Could not prepare AI log explorer")
        return None, explorer_grid("chats", chat_columns), explorer_grid("requests", request_columns), message("Unable to query the selected log. Try Refresh.", error=True)


def fetch_rows(kind, request, filters, user, tab):
    engine = service()
    if not engine.authorized(user) or tab != kind or not filters:
        return {"rowData": [], "rowCount": 0}, []
    if not request:
        raise PreventUpdate
    try:
        start = int(request.get("startRow", 0))
        end = int(request.get("endRow", start + 25))
        result = engine.browse(kind, filters, start=start, limit=end - start, sort_model=request.get("sortModel"))
        return {"rowData": result["rows"], "rowCount": result["count"]}, []
    except Exception:
        logger.exception("Could not fetch an AI log block")
        return {"rowData": [], "rowCount": 0}, message("Unable to load records. Try Refresh.", error=True)


@callback(Output("aim-chats-grid", "getRowsResponse"), Output("aim-chats-error", "children"),
          Input("aim-chats-grid", "getRowsRequest"), State("aim-query", "data"),
          State("current-user", "data"), State("aim-tab", "value"))
def fetch_chats(request, filters, user, tab):
    return fetch_rows("chats", request, filters, user, tab)


@callback(Output("aim-requests-grid", "getRowsResponse"), Output("aim-requests-error", "children"),
          Input("aim-requests-grid", "getRowsRequest"), State("aim-query", "data"),
          State("current-user", "data"), State("aim-tab", "value"))
def fetch_requests(request, filters, user, tab):
    return fetch_rows("requests", request, filters, user, tab)


@callback(Output("aim-chat-detail", "children"), Output("aim-chat-requests", "disabled"),
          Input("aim-selected-chat", "data"), Input("aim-query", "data"), Input("current-user", "data"),
          Input("aim-thread", "n_clicks"))
def inspect_chat(chat_id, filters, user, _thread):
    engine = service()
    empty = (html.P("Select a chat interaction.", className="aim-note"), True)
    if not engine.authorized(user) or not filters or chat_id is None:
        return empty
    try:
        row = engine.matching_record("chats", chat_id, filters)
        if not row:
            return empty
        context = engine.linked_context(chat_id)
        linked = context["records"]
        rows = engine.conversation(chat_id) if ctx.triggered_id == "aim-thread" else [row]
        content = [html.H3(f"Interaction #{row['ID_MESSAGE']}"), metadata_list([
            ("Routine / user", row["ID_ROUTINE"] + " · " + row["USERNAME"]), ("Operational date", row["DT_REF"]),
            ("Activity", row.get("ID_ACTIVITY")), ("Message · São Paulo", local_stamp(row["TS_MESSAGE"], naive_tz=LOCAL_TZ)),
            ("Response · São Paulo", local_stamp(row["TS_RESPONSE"], naive_tz=LOCAL_TZ)), ("Status", row["STATUS"]),
            ("Execution ID", row["ID_EXECUTION"]), ("Individual model calls", sum(r["RECORD_TYPE"] == "REQUEST" for r in linked)),
            ("Historical aggregates", sum(r["RECORD_TYPE"] == "LEGACY_AGGREGATE" for r in linked)),
        ])]
        for item in rows:
            content.append(html.Div([html.H3(f"Chat #{item['ID_MESSAGE']} · {local_stamp(item['TS_MESSAGE'], naive_tz=LOCAL_TZ)}"),
                html.Div([html.Div([html.H4("User message"), html.Pre(item["USER_MESSAGE"], className="aim-message-text")], className="aim-message"),
                          html.Div([html.H4("Assistant message"), html.Pre(item["ASSISTANT_MESSAGE"] or "No assistant response recorded.", className="aim-message-text")],
                                   className="aim-message")], className="aim-exchange")], className="aim-thread-item"))
        content.append(details("Raw chat row", row))
        return content, not linked
    except Exception:
        logger.exception("Could not inspect a routine chat")
        return message("Unable to inspect this chat. Try selecting it again.", error=True), True


@callback(Output("aim-request-detail", "children"), Output("aim-request-chat", "disabled"), Output("aim-log-prompt", "disabled"),
          Input("aim-selected-request", "data"), Input("aim-query", "data"), Input("current-user", "data"))
def inspect_request(log_id, filters, user):
    engine = service()
    empty = (html.P("Select a request record.", className="aim-note"), True, True)
    if not engine.authorized(user) or not filters or log_id is None:
        return empty
    try:
        row = engine.matching_record("requests", log_id, filters)
        if not row:
            return empty
        historical = row["RECORD_TYPE"] == "LEGACY_AGGREGATE"
        content = [html.H3(f"Log #{row['LOG_ID']}"), metadata_list([
            ("Record type", "Historical aggregate · not a model call" if historical else "Individual model call"),
            ("Status", row["STATUS"]), ("User", row["USERNAME"]), ("Feature / routine or form", row["FEATURE"] + " / " + row["FORM_TYPE"]),
            ("Started · São Paulo", local_stamp(row["DT_STARTED"])), ("Started · original UTC / offset", row["DT_STARTED"]),
            ("Finished · São Paulo", local_stamp(row["DT_FINISHED"])), ("Model", row["MODEL"] or "Unknown"),
            ("Prompt provenance", f"Prompt #{row['PROMPT_ID']} · v{row['PROMPT_VERSION']}" if row["PROMPT_ID"] is not None else "Unknown"),
            ("Chat link", f"#{row['CHAT_MESSAGE_ID']}" if row["CHAT_MESSAGE_ID"] is not None else "No routine chat link"),
            ("Input tokens", number(row["INPUT_TOKENS"])), ("Output tokens", number(row["OUTPUT_TOKENS"])), ("Total tokens", number(row["TOTAL_TOKENS"])),
        ])]
        if row["ERROR_TYPE"] or row["ERROR_MESSAGE"]:
            content.append(message((row["ERROR_TYPE"] or "Recorded error") + ": " + (row["ERROR_MESSAGE"] or "No error message recorded."), error=True))
        if historical:
            content.append(html.P("This historical total may combine several old calls. Unknown model and prompt provenance have not been inferred.", className="aim-note"))
        content.extend([details("Model input · PROMPT_TEXT", row["PROMPT_TEXT"]),
            details("Original request payload · FULL_PROMPT", row.get("FULL_PROMPT")), details("Model output · MODEL_OUTPUT", row["MODEL_OUTPUT"]),
            details("Raw AI request log row", row)])
        chat = engine.record("chats", row["CHAT_MESSAGE_ID"]) if row["CHAT_MESSAGE_ID"] is not None else None
        prompt = engine.prompt(row["PROMPT_ID"]) if row["PROMPT_ID"] is not None else None
        return content, chat is None, prompt is None
    except Exception:
        logger.exception("Could not inspect an AI request")
        return message("Unable to inspect this request. Try selecting it again.", error=True), True, True


@callback(Output("aim-linked-context", "style"), Output("aim-link-label", "children"), Input("aim-link-chat", "data"))
def show_chat_link(chat_id):
    return ({}, f"Records linked to chat #{chat_id}") if chat_id is not None else ({"display": "none"}, "")


NAV_PROPS = [("tab", "aim-tab", "value"), *FILTER_PROPS, ("selected_chat", "aim-selected-chat", "data"),
             ("selected_request", "aim-selected-request", "data"), ("prompt", "aim-prompt", "value"),
             ("history_target", "aim-history-target", "data"), ("backstack", "aim-backstack", "data")]
NAV_BUTTONS = ["aim-chat-requests", "aim-request-chat", "aim-log-prompt", "aim-back", "aim-unlink", "aim-today", "aim-mtd", "aim-reset"]


def navigation_changes(engine, trigger, state, *, chat_click=None, request_click=None):
    """Keep linking and back-navigation independent of component rendering."""
    result = dict(state)
    stack = list(state.get("backstack") or [])
    def remember():
        stack.append({key: value for key, value in state.items() if key != "backstack"})
        del stack[:-8]
    def clear_requests():
        result.update(request_status=ALL, request_query="", model=ALL, version=ALL, record_type=ALL, usage=ALL, selected_request=None)
    if trigger == "aim-chats-grid" and chat_click and chat_click.get("data"):
        result["selected_chat"] = chat_click["data"]["ID_MESSAGE"]
    elif trigger == "aim-requests-grid" and request_click and request_click.get("data"):
        result["selected_request"] = request_click["data"]["LOG_ID"]
    elif trigger == "aim-back":
        if stack:
            result.update(stack.pop())
    elif trigger == "aim-chat-requests" and state.get("selected_chat") is not None:
        context = engine.linked_context(state["selected_chat"])
        row = context["chat"]
        remember()
        clear_requests()
        result.update(tab="requests", start=context["start"], end=context["end"], user=row["USERNAME"] or UNKNOWN,
                      workload=scope_value("routines", row["ID_ROUTINE"]), chat_id=row["ID_MESSAGE"])
    elif trigger in ("aim-request-chat", "aim-log-prompt") and state.get("selected_request") is not None:
        row = engine.record("requests", state["selected_request"])
        if not row:
            raise ValueError("The selected request is no longer available.")
        if trigger == "aim-request-chat":
            chat = engine.record("chats", row["CHAT_MESSAGE_ID"]) if row["CHAT_MESSAGE_ID"] is not None else None
            if not chat:
                raise ValueError("This record has no originating routine chat.")
            remember()
            result.update(tab="chats", start=chat["DT_REF"], end=chat["DT_REF"], user=chat["USERNAME"] or UNKNOWN,
                workload=scope_value("routines", chat["ID_ROUTINE"]), chat_id=None, chat_status=ALL, chat_query="", selected_chat=chat["ID_MESSAGE"])
        else:
            history = engine.prompt_history(row["PROMPT_ID"]) if row["PROMPT_ID"] is not None else []
            if not history:
                raise ValueError("The recorded prompt version is no longer available.")
            remember()
            active = next((p for p in history if p["FL_ACTIVE"]), history[0])
            result.update(tab="prompts", prompt=active["PROMPT_ID"], history_target=row["PROMPT_ID"])
    elif trigger == "aim-unlink":
        result.update(chat_id=None, selected_request=None)
    elif trigger in ("aim-today", "aim-mtd", "aim-reset"):
        today = engine.now().date()
        result.update(start=today.isoformat() if trigger == "aim-today" else today.replace(day=1).isoformat(),
                      end=today.isoformat(), chat_id=None, selected_chat=None, selected_request=None)
        if trigger == "aim-reset":
            clear_requests()
            result.update(user=ALL, workload=ALL, chat_status=ALL, chat_query="")
    result["backstack"] = stack
    return result


@callback(*[Output(identity, prop, allow_duplicate=(key == "prompt")) for key, identity, prop in NAV_PROPS],
          Output("aim-nav-status", "children"), *[Input(identity, "n_clicks") for identity in NAV_BUTTONS],
          Input("aim-chats-grid", "cellClicked"), Input("aim-requests-grid", "cellClicked"),
          *[State(identity, prop) for _, identity, prop in NAV_PROPS],
          State("current-user", "data"), prevent_initial_call=True)
def navigate(*args):
    offset = len(NAV_BUTTONS)
    chat_click, request_click = args[offset:offset + 2]
    values = args[offset + 2:offset + 2 + len(NAV_PROPS)]
    user = args[-1]
    engine = service()
    if not engine.authorized(user):
        raise PreventUpdate
    state = dict(zip((key for key, _, _ in NAV_PROPS), values))
    try:
        result = navigation_changes(engine, ctx.triggered_id, state, chat_click=chat_click, request_click=request_click)
        return (*[result[key] if result.get(key) != state.get(key) else no_update for key, _, _ in NAV_PROPS], [])
    except ValueError as exc:
        return (*[no_update] * len(NAV_PROPS), message(str(exc), error=True))
    except Exception:
        logger.exception("Could not navigate an AI investigation")
        return (*[no_update] * len(NAV_PROPS), message("Unable to open the linked record.", error=True))


@callback(Output("aim-back", "disabled"), Input("aim-backstack", "data"))
def back_available(stack):
    return not stack


@callback(Output("aim-download", "data"), Output("aim-export-status", "children"), Input("aim-export", "n_clicks"),
          State("aim-tab", "value"), State("aim-query", "data"), State("current-user", "data"),
          State("aim-chats-grid", "getRowsRequest"), State("aim-requests-grid", "getRowsRequest"), prevent_initial_call=True)
def export_records(_click, tab, filters, user, chat_request, ai_request):
    engine = service()
    if not engine.authorized(user) or tab not in ("chats", "requests") or not filters:
        return no_update, message("Activate master access and choose valid filters before exporting.", error=True)
    try:
        sort_model = ((chat_request if tab == "chats" else ai_request) or {}).get("sortModel")
        content = engine.export_csv(tab, filters, sort_model)
        return dcc.send_string(content, f"ai-maintenance-{tab}-{filters['start']}-{filters['end']}.csv"), message("Exported all filtered records.")
    except Exception:
        logger.exception("Could not export AI investigation records")
        return no_update, message("Unable to export records. Try again.", error=True)


@callback(Output("aim-active-prompt", "data"), Output("aim-model", "value"), Output("aim-instructions", "value"),
          Output("aim-comment", "value"), Output("aim-history", "options"), Output("aim-history", "value"),
          Output("aim-prompt-heading", "children"), Output("aim-prompt-workspace", "hidden"),
          Output("aim-prompt-history", "open"), Input("aim-prompt", "value"), Input("aim-discard", "n_clicks"),
          Input("aim-history-target", "data"), Input("current-user", "data"))
def load_prompt(prompt_id, _discard, target, user):
    engine = service()
    empty = (None, "", "", "", [], None, html.P("Select a prompt to edit.", className="aim-note"), True, False)
    if not engine.authorized(user) or prompt_id is None:
        return empty
    try:
        history = engine.prompt_history(prompt_id)
        if not history:
            return empty
        active = next((p for p in history if p["FL_ACTIVE"]), history[0])
        options = [{"label": f"v{p['VERSION']} · {'Active' if p['FL_ACTIVE'] else 'Previous'} · {p['DT_CREATED'][:10]}", "value": p["PROMPT_ID"]} for p in history]
        selected = target if target in [p["PROMPT_ID"] for p in history] else active["PROMPT_ID"]
        created = local_stamp(active["DT_CREATED"]) or active["DT_CREATED"]
        creator = active.get("CREATED_BY")
        heading = html.Header([
            html.Div([
                html.Div(active["FEATURE"], className="aim-prompt-feature"),
                html.H2(active["PROMPT_KEY"]),
                html.P(f"Activated {created}" + (f" · {creator}" if creator else ""), className="aim-note"),
            ], className="aim-prompt-title"),
            html.Span(f"Active · v{active['VERSION']}", className="aim-active-badge"),
        ], className="aim-prompt-header")
        return (active, active["MODEL"] or "", active["INSTRUCTIONS"], active.get("COMMENT") or "", options, selected,
                heading, False, True if selected == target else no_update)
    except Exception:
        logger.exception("Could not load a maintained prompt")
        return (*empty[:6], message("Unable to load this prompt. Try Refresh.", error=True), True, False)


@callback(Output("aim-history-content", "children"), Output("aim-restore", "disabled"),
          Input("aim-history", "value"), Input("aim-active-prompt", "data"), Input("current-user", "data"))
def show_prompt_history(prompt_id, active, user):
    engine = service()
    if not engine.authorized(user) or prompt_id is None or not active:
        return [], True
    try:
        selected = engine.prompt(prompt_id)
        if not selected or (selected["FEATURE"], selected["PROMPT_KEY"]) != (active["FEATURE"], active["PROMPT_KEY"]):
            return [], True
        return [metadata_list([("Version", f"v{selected['VERSION']}"), ("Model", selected["MODEL"] or "Unknown"),
                    ("Created · São Paulo", local_stamp(selected["DT_CREATED"])), ("Created by", selected.get("CREATED_BY") or "Not recorded")]),
                details("Historical instructions", selected["INSTRUCTIONS"]), details("Version comment", selected.get("COMMENT"))], False
    except Exception:
        logger.exception("Could not inspect a prompt version")
        return message("Unable to inspect this version.", error=True), True


@callback(Output("aim-model", "value", allow_duplicate=True), Output("aim-instructions", "value", allow_duplicate=True),
          Output("aim-comment", "value", allow_duplicate=True), Input("aim-restore", "n_clicks"),
          State("aim-history", "value"), State("aim-active-prompt", "data"), State("current-user", "data"), prevent_initial_call=True)
def restore_prompt(_click, prompt_id, active, user):
    engine = service()
    if not engine.authorized(user) or not active or prompt_id is None:
        raise PreventUpdate
    row = engine.prompt(prompt_id)
    if not row or (row["FEATURE"], row["PROMPT_KEY"]) != (active["FEATURE"], active["PROMPT_KEY"]):
        raise PreventUpdate
    return row["MODEL"] or "", row["INSTRUCTIONS"], f"Restore version {row['VERSION']} as a new version."


@callback(Output("aim-reviewed", "data"), Output("aim-review-content", "children"), Output("aim-activate", "disabled"),
          Output("aim-dirty", "children"), Input("aim-review", "n_clicks"), Input("aim-model", "value"),
          Input("aim-instructions", "value"), Input("aim-comment", "value"), Input("aim-active-prompt", "data"),
          Input("current-user", "data"))
def review_prompt(_click, model, instructions, comment, active, user):
    if not service().authorized(user) or not active:
        return None, [], True, ""
    changed = (model or "", instructions or "", comment or "") != (active.get("MODEL") or "", active["INSTRUCTIONS"], active.get("COMMENT") or "")
    dirty = "Unsaved changes" if changed else ""
    if ctx.triggered_id != "aim-review":
        return None, [], True, dirty
    if not model or not model.strip() or not instructions or not instructions.strip():
        return None, message("Model and instructions are required.", error=True), True, dirty
    if not changed:
        return None, message("There are no changes to activate."), True, ""
    reviewed = {"prompt_id": active["PROMPT_ID"], "model": model, "instructions": instructions, "comment": comment or ""}
    diff = "\n".join(difflib.unified_diff(active["INSTRUCTIONS"].splitlines(), instructions.splitlines(),
                    fromfile=f"Active v{active['VERSION']}", tofile=f"New v{active['VERSION'] + 1}", lineterm=""))
    panel = html.Div([html.H3(f"Review v{active['VERSION']} → v{active['VERSION'] + 1}"),
                     metadata_list([("Previous model", active["MODEL"] or "Unknown"), ("New model", model.strip()), ("New version comment", comment or "No comment")]),
                     raw_block(diff or "Instructions unchanged; model or comment has changed.")], className="aim-review-panel")
    return reviewed, panel, False, dirty


@callback(Output("aim-prompt-refresh", "data"), Output("aim-save-status", "children"), Input("aim-activate", "n_clicks"),
          State("aim-reviewed", "data"), State("aim-active-prompt", "data"), State("aim-model", "value"),
          State("aim-instructions", "value"), State("aim-comment", "value"), State("current-user", "data"),
          State("aim-prompt-refresh", "data"), prevent_initial_call=True)
def activate_prompt(_click, reviewed, active, model, instructions, comment, user, refresh):
    engine = service()
    if not engine.authorized(user):
        return no_update, message("Active master access is required to activate a prompt.", error=True)
    if not reviewed or not active or reviewed != {"prompt_id": active["PROMPT_ID"], "model": model,
                                                "instructions": instructions, "comment": comment or ""}:
        return no_update, message("Review the current changes before activation.", error=True)
    try:
        saved = engine.activate_prompt(reviewed["prompt_id"], instructions, model, comment or "", user=user)
        return (refresh or 0) + 1, message(f"Activated {saved.feature} / {saved.key} v{saved.version} for future calls.")
    except (PromptConflictError, ValueError, PermissionError) as exc:
        return no_update, message(str(exc), error=True)
    except Exception:
        logger.exception("Could not activate a maintained prompt")
        return no_update, message("Unable to activate this prompt. Your changes remain in the editor.", error=True)
