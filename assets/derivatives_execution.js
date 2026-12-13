(function () {
    const dag = window.dashAgGridFunctions = window.dashAgGridFunctions || {};
    const components = window.dashAgGridComponentFunctions = window.dashAgGridComponentFunctions || {};
    const client = window.dash_clientside = window.dash_clientside || {};

    document.addEventListener("mousedown", event => {
        const button = event.target.closest?.("#ex-confirm");
        if (button && !button.disabled && dash_ag_grid.getApi("ex-grid")?.getEditingCells().length) {
            // Keep the editor active until the button's click can submit its value.
            event.preventDefault();
        }
    });

    components.DerivativeExecutionButton = function (p) {
        if (!p.data || !p.data.persisted) return null;
        const status = p.value || "Not started";
        const paths = {
            "Not started": "M8 5l12 7-12 7z",
            "In Execution": "M12 7v5l3 2 M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0",
            "Completed": "M5 12l4 4L19 6"
        };
        return React.createElement("button", {
            type: "button", className: "ex-grid-button", "data-status": status,
            title: status, "aria-label": status,
            onClick: event => {
                event.stopPropagation();
                p.setData({action: "execute", id: p.data.id});
            }
        }, React.createElement("svg", {
            viewBox: "0 0 24 24", width: 16, height: 16, fill: "none", stroke: "currentColor",
            strokeWidth: 1.7, strokeLinecap: "round", strokeLinejoin: "round", "aria-hidden": true
        }, React.createElement("path", {d: paths[status]})));
    };
    components.ExecutionStatusCell = function (p) {
        const lock = p.data?.locked && React.createElement(window.dash_mantine_components.ThemeIcon, {
            className: "ex-lock", variant: "transparent", color: "gray", size: 14, role: "img", "aria-label": "Locked"
        }, React.createElement(window.dash_iconify.DashIconify, {icon: "tabler:lock", width: 13, height: 13}));
        return React.createElement("span", {className: "ex-status", "data-state": p.data?.state, "data-label": p.value},
            React.createElement("span", {className:"ex-status-text"}, p.value), lock || null);
    };
    components.ExecutionDeleteCell = function (p) {
        if (p.node.rowPinned || !(p.completedOnly ? p.data?.state === "COMPLETED" : p.data?.editable)) return null;
        const label = p.returnTo ? `Return allocation to ${p.returnTo}` : "Delete allocation";
        return React.createElement("button", {
            type: "button", className: "ex-delete-button", "aria-label": label, title: label,
            onClick: event => {
                event.stopPropagation();
                p.setData({id: p.data.id, version: p.data.version});
            }
        }, React.createElement("svg", {
            width: 15, height: 15, viewBox: "0 0 24 24", fill: "none", stroke: "currentColor",
            strokeWidth: 1.7, strokeLinecap: "round", strokeLinejoin: "round", "aria-hidden": "true"
        }, React.createElement("path", {d: "M4 7h16M9 7V4h6v3m3 0-1 13H7L6 7m4 4v5m4-5v5"})));
    };

    dag.executionEditable = function (p) {
        if (p.node?.rowPinned || !p.data?.editable || !p.colDef?.editable) return false;
        const field = p.colDef.field;
        if (field === "limit") return p.data.delta_type === "Limit" || p.data.delta_type === "OTD";
        if (field === "cross_side") return p.data.cross == null || Number(p.data.cross) !== 0;
        if (field === "mm_side") return p.data.mm_premium == null || Number(p.data.mm_premium) !== 0;
        return true;
    };

    dag.executionInvalidMessage = function (p) {
        const edit = p.context?.executionInvalidEdit;
        return edit?.fields?.[p.data?.id]?.includes(p.colDef.field) ? edit.message : null;
    };

    dag.executionActiveEditor = function ({data}) {
        return data?.editable ? {id: data.id, state: data.state, version: data.version} : null;
    };

    dag.executionSetDraftValue = function (p) {
        if (p.newValue === p.oldValue) return false;
        const field = p.colDef.field;
        p.data[field] = p.newValue;
        (p.data.executionEdits ??= {})[field] = p.newValue;
        return true;
    };

    dag.executionCompare = function (a, b) {
        if (a == null) return b == null ? 0 : -1;
        if (b == null) return 1;
        return Number(a) - Number(b);
    };

    components.ExecutionInputCell = function (p) {
        const editable = dag.executionEditable(p);
        const empty = p.value === null || p.value === undefined || p.value === "";
        const labels = {executed: "Qty", executed_size: "Size", average: "0.00", account: "Account", size: "Size", limit: "Price"};
        const pending = p.data?.state === "AWAITING_FINAL_TERMS" &&
            (p.colDef.field.startsWith("leg_") || p.colDef.field === "mm_premium");
        const value = empty && editable ? (labels[p.colDef.field] || (pending ? "Pending" : "—")) : (p.valueFormatted ?? p.value ?? "—");
        const choices = editable && p.colDef.cellEditor === "agSelectCellEditor";
        const linked = p.colDef.context?.sharedTerm;
        const link = linked ? React.createElement("svg", {
            width: 12, height: 12, viewBox: "0 0 24 24", fill: "none", stroke: "currentColor", strokeWidth: 2,
            strokeLinecap: "round", "aria-label": "Linked term", role: "img"
        }, React.createElement("path", {d: "M10 13a4 4 0 0 0 6 0l4-4a4 4 0 0 0-6-6l-2 2m2 6a4 4 0 0 0-6 0l-4 4a4 4 0 0 0 6 6l2-2"})) : null;
        const inputClass = editable ? "ex-input-cell" : linked ? "ex-linked-cell" : "ex-readonly-cell";
        return React.createElement("span", {
            className: inputClass, "data-empty": String(empty)
        }, React.createElement("span", {className: "ex-cell-text"}, value),
        choices ? React.createElement("span", {className: "ex-input-chevron", "aria-hidden": "true"}) : link);
    };

    components.ExecutionSummaryAccount = function (p) {
        const label = p.value || "—";
        if (p.node?.rowPinned) return label;
        const repeated = p.data?.duplicate_account ? p.data.id.slice(0, 8) : null;
        const code = repeated ? React.createElement("small", {className: "ex-allocation-code"}, repeated) : null;
        const account = p.data?.confirmed_terms ? React.createElement("button", {
            type: "button", className: "ex-summary-account",
            "aria-label": `View final terms for ${label}${repeated ? " allocation " + repeated : ""}`,
            onClick: event => {
                event.stopPropagation();
                p.node.setSelected(true, true);
            }
        }, label) : label;
        return React.createElement("span", null, account, code);
    };

    dag.executionNumber = function (p, digits, accountFormat) {
        if (p.value === null || p.value === undefined || p.value === "") return "—";
        if (!/^-?\d+(?:\.\d+)?$/.test(String(p.value))) return p.value;
        return new Intl.NumberFormat(accountFormat ? "en-US" : "pt-BR", {
            minimumFractionDigits: digits, maximumFractionDigits: digits
        }).format(p.value);
    };

    client.derivativeExecution = {
        confirm: function (clicks, context, stage) {
            if (!clicks || !context) return client.no_update;
            const api = dash_ag_grid.getApi("ex-grid");
            if (!api) return client.no_update;
            const cell = api.getEditingCells()[0];
            const editing = cell && api.getDisplayedRowAtIndex(cell.rowIndex)?.data;
            // Commit the cell editor before reading the edits. Dash's cell event can arrive later.
            api.stopEditing();
            const selected = api.getSelectedRows().filter(row => row.editable);
            if (editing?.editable && !editing.ready && Object.keys(editing.executionEdits || {}).length &&
                !selected.some(row => row.id === editing.id)) {
                selected.push(editing);
            }
            const rows = selected.map(row => ({
                id: row.id, version: row.version, edits: {...row.executionEdits}
            }));
            return {clicks, open: context.open, stage, rows};
        },
        focusDraft: async function (id, rows, focused, stage) {
            if (!id || id === focused || stage !== "0" || !(rows || []).some(row => row.id === id)) return client.no_update;
            const api = await dash_ag_grid.getApiAsync("ex-grid");
            const node = api.getRowNode(id);
            if (!node || node.rowIndex == null || !node.data?.editable) return client.no_update;
            api.ensureNodeVisible(node);
            api.setFocusedCell(node.rowIndex, "account");
            api.startEditingCell({rowIndex: node.rowIndex, colKey: "account"});
            return id;
        },
        poll: async function (tick, opened) {
            const typing = () => {
                const active = document.activeElement;
                return active?.closest(".ex-modal") &&
                    (active.matches("textarea, input:not([type='checkbox']):not([type='radio'])") || active.isContentEditable);
            };
            if (!opened || typing()) return client.no_update;
            try {
                const api = await dash_ag_grid.getApiAsync("ex-grid");
                if (typing() || api.getEditingCells().length) return client.no_update;
                return tick;
            } catch (_) {
                return client.no_update;
            }
        },
        originalText: function (draft) {
            return draft ? draft.rfq_text || client.derivativeRfq.rfqText(draft) : "";
        }
    };
})();
