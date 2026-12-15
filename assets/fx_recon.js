(function () {
    "use strict";

    const systems = ["UGM", "CAMBIO", "MOR"];
    const systemNames = {UGM: "UGM", CAMBIO: "Câmbio", MOR: "MOR"};
    const fieldNames = {
        quantity: "Signed quantity", gwm_rate: "GWM Rate", ib_rate: "IB Rate", pnl: "PnL (BRL)",
        fx_rate: "FX Rate", dt_begin: "Dt Begin", dt_settl: "Dt Settl", book_date: "Book Date",
        reference_id: "Shared reference", trade_id: "Trade ID", account: "Client account",
        pair: "Currency pair", direction: "Direction", system: "Source system",
        SPREAD: "SPREAD (%)", DT_BOOK: "DT_BOOK (PnL accounting date)"
    };
    const tradeFields = {
        UGM: ["quantity", "gwm_rate", "ib_rate", "pnl", "dt_begin", "dt_settl"],
        CAMBIO: ["quantity", "gwm_rate", "ib_rate", "pnl", "dt_begin", "dt_settl", "reference_id"],
        MOR: ["quantity", "fx_rate", "book_date", "reference_id", "dt_begin", "dt_settl"]
    };
    const metrics = [
        ["ugm", "UGM trades", "Total source UGM trades"],
        ["reconciled", "Reconciled UGM", "UGM trades with all mandatory checks passed"],
        ["unmatched", "Unmatched trades", "Trades in chains that still need confirmed links"],
        ["quantity", "Quantity breaks", "Chains where Câmbio quantity does not offset UGM"],
        ["exposure", "MOR exposure breaks", "Chains with residual MOR foreign currency exposure"],
        ["pnl", "PnL breaks", "Chains with a PnL spread greater than BRL 2.00"],
        ["settlement", "Settlement warnings", "Direct connections with different settlement dates"]
    ];
    const statusNames = {reconciled: "Reconciled", unmatched: "Needs links", exception: "Exceptions"};
    const dateFormat = new Intl.DateTimeFormat("en-GB", {
        day: "numeric", month: "short", year: "numeric", timeZone: "UTC"
    });
    const width = 296;
    const baseCardHeight = 90;
    const warningRowHeight = 14;
    const warningPadding = 7;
    const step = 350;
    const boardInset = 18;
    const boardWidth = 2 * step + width + 2 * boardInset;
    const groupPad = 6;
    const groupHead = 23;
    const cardGap = 6;
    const emptyFilters = {account: "", currency: "", status: "", exception: "", query: "", hide: false};
    const el = (...args) => React.createElement(...args);
    const button = (label, props = {}) => el("button", {type: "button", ...props}, label);
    const accountName = account => account || "Unresolved account";
    const tradeLabel = trade => systemNames[trade.system] + " " + trade.trade_id;
    const dateFromIso = day => new Date(day + "T00:00:00Z");
    let flowPromise;

    function loadFlow(script, stylesheet) {
        if (flowPromise) return flowPromise;
        let jsxBridge;
        if (!window.ReactFlow && !window.jsxRuntime) {
            // React Flow 12.11's UMD build expects JSX helpers alongside Dash's React globals.
            const jsx = (type, props, key) => el(type, key === undefined ? props : {...props, key});
            jsxBridge = {jsx, jsxs: jsx, Fragment: React.Fragment};
            window.jsxRuntime = jsxBridge;
        }
        function asset(tag, attributes) {
            return new Promise((resolve, reject) => {
                const element = Object.assign(document.createElement(tag), attributes);
                element.onload = resolve;
                element.onerror = () => {
                    element.remove();
                    reject(new Error("The reconciliation canvas assets could not load."));
                };
                document.head.appendChild(element);
            });
        }
        const loadScript = window.ReactFlow ? null : asset("script", {src: script}).finally(() => {
            if (jsxBridge && window.jsxRuntime === jsxBridge) delete window.jsxRuntime;
        });
        flowPromise = Promise.all([
            loadScript,
            asset("link", {rel: "stylesheet", href: stylesheet})
        ]).catch(error => {
            flowPromise = null;
            throw error;
        });
        return flowPromise;
    }

    function matches(group, model, filters) {
        const trades = systems.flatMap(system => group.columns[system].map(key => model.trades[key]));
        const query = filters.query.trim().toLowerCase();
        return (!filters.account || (filters.account === "-" ? !group.account : group.account === filters.account))
            && (!filters.currency || trades.some(trade => trade.currency === filters.currency))
            && (!filters.status || (filters.status === "unmatched" ? group.unmatched : group.status === filters.status))
            && (!filters.exception || group.exceptions.includes(filters.exception))
            && (!query || trades.some(trade => trade.trade_id.toLowerCase().includes(query)))
            && (!filters.hide || group.status !== "reconciled");
    }

    function filtersPanel(model, filters, setFilters) {
        function select(field, label, placeholder, items) {
            const id = "fxr-filter-" + field;
            return el("div", {className: "fxr-filter", key: field},
                el("label", {htmlFor: id}, label),
                el("select", {id, value: filters[field], onChange: event => update(field, event.target.value)},
                    el("option", {value: ""}, placeholder),
                    items.map(([value, name]) => el("option", {key: value, value}, name))));
        }
        function update(field, value) {
            setFilters(previous => ({...previous, [field]: value}));
        }
        const accounts = [...new Set(model.groups.map(group => group.account))];
        const currencies = [...new Set(Object.values(model.trades).map(trade => trade.currency).filter(Boolean))].sort();
        const selectedAccount = filters.account === "-" ? "" : filters.account;
        if (filters.account && !accounts.includes(selectedAccount)) accounts.push(selectedAccount);
        if (filters.currency && !currencies.includes(filters.currency)) currencies.push(filters.currency);
        return el("div", {className: "fxr-filters"},
            select("account", "Client account", "All accounts", accounts.map(account => [account || "-", accountName(account)])),
            select("currency", "Currency", "All currencies", currencies.map(currency => [currency, currency])),
            select("status", "Status", "All statuses", Object.entries(statusNames)),
            select("exception", "Exception", "All exceptions", Object.entries(model.exceptions)),
            el("label", {className: "fxr-filter fxr-trade-search"}, "Trade ID",
                el("input", {type: "search", placeholder: "Search trade ID", value: filters.query,
                    onChange: event => update("query", event.target.value)})),
            el("div", {className: "fxr-filter-actions"},
                el("label", {className: "fxr-check"},
                    el("input", {type: "checkbox", checked: filters.hide, onChange: event => update("hide", event.target.checked)}),
                    "Hide reconciled trades"),
                button("Clear", {className: "fxr-button fxr-clear", onClick: () => setFilters(emptyFilters),
                    disabled: !Object.keys(filters).some(key => filters[key] !== emptyFilters[key])})));
    }

    function pnlPanel(report, filters) {
        const account = filters.account === "-" ? "" : filters.account || null;
        const currency = filters.currency || null;
        const scope = report.scopes.find(row => row.account === account && row.currency === currency);
        const amounts = scope || {dly: "0.00", mtd: "0.00"};
        return el("section", {className: "fxr-sidebar-section", "aria-label": "UGM PnL"},
            el("div", {className: "fxr-sidebar-heading"},
                el("h2", null, "PnL (BRL)"),
                el("span", {title: "Source UGM PnL by DT_REF"}, "UGM · " + dateFormat.format(dateFromIso(report.as_of)))),
            el("div", {className: "fxr-pnl-metrics"},
                [["dly", "DLY PnL", "UGM PnL on the reporting date"],
                    ["mtd", "MTD PnL", "UGM PnL from the first of the month through the reporting date"]].map(([key, label, help]) => {
                    const value = amounts[key];
                    const tone = value?.startsWith("-") ? "loss" : value?.startsWith("+") && value !== "+0.00" ? "gain" : "flat";
                    return el("div", {className: "fxr-pnl-metric", key,
                        title: value == null ? "Source PnL is missing for one or more UGM trades in this period." : help},
                        el("span", null, label),
                        el("strong", {"data-pnl-metric": key, "data-tone": tone}, value === "+0.00" ? "0.00" : value ?? "—"));
                })));
    }

    function summaryPanel(summary) {
        return el("section", {className: "fxr-sidebar-section", "aria-label": "Reconciliation summary"},
            el("h2", null, "Reconciliation"),
            el("div", {className: "fxr-summary"},
                metrics.map(([key, label, help]) => el("div", {className: "fxr-metric", key, title: help},
                    el("span", {className: "fxr-metric-label"}, label),
                    el("strong", {"data-metric": key, "data-attention": String(["quantity", "exposure", "pnl", "settlement"].includes(key)
                        && !!summary[key])}, summary[key])))));
    }

    function layoutGroups(model, filters, collapsed) {
        const nodes = [], edges = [];
        const accounts = new Map();
        const groupByTrade = new Map();
        const activePairs = new Set();
        let hasHiddenTrades = false;
        for (const group of model.groups) {
            for (const system of systems) {
                for (const key of group.columns[system]) groupByTrade.set(key, group);
            }
            for (const link of group.links) activePairs.add(JSON.stringify([link.source, link.target]));
            if (!matches(group, model, filters)) continue;
            if (group.hidden_trades) hasHiddenTrades = true;
            if (!accounts.has(group.account)) accounts.set(group.account, []);
            accounts.get(group.account).push(group);
        }

        let y = 8;
        let visibleGroups = 0;
        for (const [account, groups] of accounts) {
            const isCollapsed = collapsed.has(account);
            const count = groups.reduce((sum, group) => sum + systems.reduce(
                (subtotal, system) => subtotal + group.columns[system].length, 0), 0);
            nodes.push({
                id: "account:" + account, type: "account", draggable: false, zIndex: 2,
                position: {x: 12, y}, style: {width: boardWidth - 24},
                data: {account, count, collapsed: isCollapsed}
            });
            y += isCollapsed ? 32 : 37;
            if (isCollapsed) continue;

            // Independent groups can share a row only when they occupy disjoint columns.
            const shelves = [];
            for (const group of groups) {
                const occupied = systems.filter(system => group.columns[system].length);
                let shelf = shelves.find(row => occupied.every(system => !row.occupied.has(system)));
                if (!shelf) {
                    shelf = {groups: [], occupied: new Set()};
                    shelves.push(shelf);
                }
                occupied.forEach(system => shelf.occupied.add(system));
                shelf.groups.push(group);
            }
            for (const shelf of shelves) {
                let rowHeight = baseCardHeight;
                for (const group of shelf.groups) {
                    visibleGroups++;
                    const hasLinks = group.link_count > 0;
                    const warnings = group.unmatched ? [] : exceptionLabels(group, model);
                    const cardHeight = baseCardHeight + (warnings.length ? warnings.length * warningRowHeight + warningPadding : 0);
                    const grouped = {
                        CAMBIO: group.columns.CAMBIO.length > 1, MOR: hasLinks && group.columns.MOR.length > 0
                    };
                    systems.forEach((system, col) => {
                        const keys = group.columns[system];
                        if (!keys.length) return;
                        const x = boardInset + col * step;
                        const cardTop = grouped[system] ? groupHead + groupPad : 0;
                        const columnHeight = cardTop + keys.length * cardHeight + (keys.length - 1) * cardGap + (grouped[system] ? groupPad : 0);
                        rowHeight = Math.max(rowHeight, columnHeight);
                        if (grouped[system]) {
                            nodes.push({
                                id: "aggregate:" + system + ":" + group.id, type: "aggregate",
                                draggable: false, zIndex: 1, position: {x: x - groupPad, y},
                                style: {width: width + groupPad * 2, height: columnHeight},
                                data: {system, group}
                            });
                        }
                        keys.forEach((key, index) => nodes.push({
                            id: key, type: "trade", zIndex: 5,
                            position: {x, y: y + cardTop + index * (cardHeight + cardGap)},
                            style: {width, height: cardHeight}, dragHandle: ".fxr-card",
                            data: {trade: model.trades[key], group, warnings}
                        }));
                    });
                    for (const edge of group.links) {
                        edges.push({id: String(edge.id), source: edge.source, target: edge.target,
                            type: "decision", zIndex: 3, focusable: true,
                            ariaLabel: connectionLabel(edge, model.trades), data: edge});
                    }
                }
                y += rowHeight + 13;
            }
            y += 8;
        }
        const cardNodes = nodes.filter(node => node.type === "trade");
        return {nodes, edges, groupByTrade, activePairs, cardNodes, visibleGroups, hasHiddenTrades,
            positions: new Map(nodes.map(node => [node.id, node]))};
    }

    function explainLink(model, board, source, target) {
        if (source === target) return "Choose a different trade.";
        const left = model.trades[source], right = model.trades[target];
        if (!left.account || !right.account) return "Resolve the client account before linking.";
        if (left.account !== right.account) return "Trades must belong to the same account.";
        const a = systems.indexOf(left.system), b = systems.indexOf(right.system);
        if (a === b) return "Choose a trade in an adjacent column.";
        if (Math.abs(a - b) !== 1) return "UGM and MOR must connect through Câmbio.";
        if (left.pair && right.pair && left.pair !== right.pair) return "Trades must use the same currency pair.";
        const pair = a < b ? [source, target] : [target, source];
        if (board.activePairs.has(JSON.stringify(pair))) return "These trades are already connected. Use the line to review the link.";
        const groupA = board.groupByTrade.get(source), groupB = board.groupByTrade.get(target);
        if (groupA.id !== groupB.id && groupA.has_ugm && groupB.has_ugm) {
            return "A reconciliation can contain only one UGM trade.";
        }
        return null;
    }

    function intersection(card, position, point, candidates) {
        let best = null;
        let bestArea = 0;
        const cardHeight = card.style.height;
        for (const other of candidates) {
            if (other.id === card.id) continue;
            const {x, y} = other.position;
            const bottom = y + other.style.height;
            if (point && x <= point.x && point.x <= x + width && y <= point.y && point.y <= bottom) return other;
            const dx = Math.min(position.x + width, x + width) - Math.max(position.x, x);
            const dy = Math.min(position.y + cardHeight, bottom) - Math.max(position.y, y);
            const area = dx > 0 && dy > 0 ? dx * dy : 0;
            if (area > bestArea) {
                best = other;
                bestArea = area;
            }
        }
        return bestArea >= width * cardHeight * .2 ? best : null;
    }

    function connectionLabel(link, trades) {
        const label = link.status === "confirmed" ? "Confirmed link" : "Suggested link";
        return label + " · " + tradeLabel(trades[link.source]) + " / " + tradeLabel(trades[link.target]);
    }

    function warningLabel(link, trades) {
        if (!link.warning) return "";
        const {source_date, target_date, days} = link.warning;
        return "Settlement date mismatch · " + systemNames[trades[link.source].system] + " " + source_date
            + " · " + systemNames[trades[link.target].system] + " " + target_date + " · " + days
            + (days === 1 ? " day apart" : " days apart");
    }

    let interactionContext;
    function context() {
        interactionContext ??= React.createContext(null);
        return interactionContext;
    }

    function Account({data}) {
        const ui = React.useContext(context());
        return el("div", {className: "fxr-account"},
            button(el(React.Fragment, null,
                el("span", {className: "fxr-caret", "aria-hidden": true}, data.collapsed ? "›" : "⌄"),
                data.account ? "Account " + data.account : accountName(data.account),
                el("span", {className: "fxr-account-count"}, data.count + " trades")),
            {className: "nodrag nopan fxr-account-toggle", "aria-expanded": !data.collapsed,
                onClick: () => ui.toggleAccount(data.account)}),
            el("span", {className: "fxr-account-line"}));
    }

    function exceptionLabels(group, model) {
        const metrics = {CAMBIO_QUANTITY_BREAK: group.figures.cambio_difference,
            MOR_EXPOSURE_BREAK: group.figures.mor_quantity};
        return group.exceptions.map(code => {
            if (code === "PNL_BREAK" && group.figures.pnl_difference) {
                return "PnL difference · BRL " + group.figures.pnl_difference;
            }
            return model.exceptions[code] + (metrics[code] ? " (" + metrics[code] + ")" : "");
        });
    }

    function titleFor(group, model) {
        const status = exceptionLabels(group, model).join(" · ") || "Reconciled";
        return group.hidden_trades ? status + " · " + hiddenTradesLabel(group.hidden_trades) : status;
    }

    function hiddenTradesLabel(count) {
        return count + (count === 1 ? " linked trade outside the date range" : " linked trades outside the date range");
    }

    function Aggregate({data}) {
        const {group, system} = data;
        const {model} = React.useContext(context());
        const mor = system === "MOR";
        const quantity = mor ? group.figures.mor_quantity : group.figures.cambio_quantity;
        const pnl = mor ? group.figures.mor_pnl : group.figures.cambio_pnl;
        const title = titleFor(group, model) + (mor && !pnl && group.figures.mor_cash
            ? " · Net BRL cash flow " + group.figures.mor_cash : "");
        return el("div", {className: "fxr-aggregate", title},
            el("div", {className: "fxr-aggregate-head"},
                el("span", null, "Quantity ", el("strong", null, quantity ?? "—")),
                el("span", null, "PnL ", el("strong", null, pnl ?? "Pending"))));
    }

    function TradeCard({data: {trade, group, warnings}}) {
        const ui = React.useContext(context());
        const {Handle, Position} = window.ReactFlow;
        const state = ui.target === trade.key ? (ui.targetError ? "invalid" : "target")
            : ui.validTargets.has(trade.key) ? "valid" : "";
        const currentGroup = ui.highlight && ui.board.groupByTrade.get(ui.highlight)?.id;
        const showDetail = () => ui.setDialog({type: "details", trade});
        const openMenu = event => {
            event.preventDefault();
            event.stopPropagation();
            const anchor = event.currentTarget.getBoundingClientRect();
            ui.setMenu({trade, x: event.type === "contextmenu" ? event.clientX : anchor.right,
                y: event.type === "contextmenu" ? event.clientY : anchor.bottom});
        };
        return el("article", {
            className: "fxr-card", tabIndex: 0, "data-key": trade.key, "data-status": group.status,
            "data-tone": group.unmatched ? "unmatched" : warnings.length ? "warning" : "normal",
            "data-drop": state, "data-highlight": String(currentGroup === group.id), "data-system": trade.system,
            title: titleFor(group, ui.model), "aria-label": tradeLabel(trade) + " · " + titleFor(group, ui.model),
            onDoubleClick: showDetail, onContextMenu: openMenu,
            onClick: () => { if (ui.linking) ui.chooseTarget(trade.key); },
            onKeyDown: event => {
                if (event.target !== event.currentTarget) return;
                if (event.key === "Enter" || event.key === " ") {
                    event.preventDefault();
                    if (ui.linking) ui.chooseTarget(trade.key);
                    else showDetail();
                }
                if (event.key === "ContextMenu" || (event.shiftKey && event.key === "F10")) openMenu(event);
            }
        },
        trade.system !== "UGM" && el(Handle, {type: "target", position: Position.Left, isConnectable: false}),
        trade.system !== "MOR" && el(Handle, {type: "source", position: Position.Right, isConnectable: false}),
        el("div", {className: "fxr-card-title"},
            el("strong", null, trade.trade_id),
            el("span", {className: "fxr-pair"}, trade.pair || "—"),
            el("span", {className: "fxr-side", "data-side": trade.direction}, trade.direction || "—"),
            button("⋯", {className: "nodrag nopan fxr-card-menu", title: "Trade actions", "aria-label": "Actions for " + tradeLabel(trade),
                onClick: openMenu, onDoubleClick: event => event.stopPropagation()})),
        el("dl", {className: "fxr-card-fields"},
            tradeFields[trade.system].map(field => {
                const value = trade.fields[field];
                const label = field === "dt_begin" ? (trade.system === "UGM" ? "Ref Date" : "Dt Start")
                    : field === "reference_id" ? "Reference" : fieldNames[field];
                return el("div", {key: field, title: value == null ? undefined : String(value)},
                    el("dt", null, label), el("dd", null, value || "—"));
            })),
        warnings.length > 0 && el("ul", {className: "fxr-card-warnings", "aria-label": "Reconciliation warnings"},
            warnings.map(warning => el("li", {key: warning},
                el("span", {className: "fxr-card-warning-icon", "aria-hidden": true}, "!"),
                el("span", {className: "fxr-card-warning-text"}, warning)))));
    }

    function DecisionEdge(props) {
        const ui = React.useContext(context());
        const [hover, setHover] = React.useState(false);
        const link = props.data;
        // React Flow can still render the previous edge while the date-filtered nodes are syncing.
        if (!ui.model.trades[link.source] || !ui.model.trades[link.target]) return null;
        const {BaseEdge, EdgeLabelRenderer, getBezierPath} = window.ReactFlow;
        const [path, x, y] = getBezierPath(props);
        const suggested = link.status === "suggested";
        const warning = warningLabel(link, ui.model.trades);
        const title = connectionLabel(link, ui.model.trades) + (warning ? " · " + warning : "");
        const action = type => ui.submit(type, {link_id: link.id, link_version: link.version});
        return el(React.Fragment, null,
            el("g", {className: "fxr-edge " + link.status, "data-hover": String(hover),
                onMouseEnter: () => setHover(true), onMouseLeave: () => setHover(false)},
                el("title", null, title), el(BaseEdge, {id: props.id, path, interactionWidth: 20})),
            el(EdgeLabelRenderer, null, el("div", {
                className: "nodrag nopan fxr-edge-label " + link.status, "data-hover": String(hover),
                "data-warning": String(!!warning), style: {transform: "translate(-50%, -50%) translate(" + x + "px," + y + "px)"},
                title, onMouseEnter: () => setHover(true), onMouseLeave: () => setHover(false)
            },
            warning && el("span", {className: "fxr-warning-dot", "aria-label": warning}, "!"),
            el("div", {className: "fxr-edge-actions"}, suggested
                ? [
                    button("✓", {key: "confirm", className: "fxr-edge-confirm", title: "Confirm suggestion",
                        "aria-label": "Confirm " + title, disabled: ui.busy, onClick: () => action("confirm")}),
                    button("×", {key: "reject", className: "fxr-edge-remove", title: "Reject suggestion",
                        "aria-label": "Reject " + title, disabled: ui.busy, onClick: () => action("reject")})
                ] : button("✂", {className: "fxr-edge-remove", title: "Remove connection",
                    "aria-label": "Remove " + title, disabled: ui.busy, onClick: () => action("remove")})))));
    }

    const nodeTypes = {account: Account, aggregate: Aggregate, trade: TradeCard};
    const edgeTypes = {decision: DecisionEdge};

    function modal(dialog, close, submit) {
        if (!dialog) return null;
        return ReactDOM.createPortal(el(Modal, {dialog, close, submit}), document.body);
    }

    function Modal({dialog, close, submit}) {
        const ref = React.useRef(null);
        React.useEffect(() => {
            const element = ref.current;
            element.showModal();
            return () => element.close();
        }, []);
        const {trade} = dialog;
        const details = dialog.type === "details";
        return el("dialog", {className: "fxr-dialog", ref, "aria-labelledby": "fxr-dialog-title",
            onCancel: close, onClick: event => { if (event.target === ref.current) close(); }},
            el("div", {className: "fxr-dialog-body"},
                el("div", {className: "fxr-dialog-title"},
                    el("h2", {id: "fxr-dialog-title"}, details ? tradeLabel(trade) : "Dissolve reconciliation group?"),
                    button("×", {className: "fxr-button", onClick: close, "aria-label": "Close"})),
                details
                    ? el("dl", {className: "fxr-source-fields"},
                        Object.entries(trade.raw).map(([key, value]) => el("div", {key},
                            el("dt", null, fieldNames[key] || key),
                            el("dd", null, value == null || value === "" ? "—"
                                : typeof value === "object" ? JSON.stringify(value) : String(value)))))
                    : el(React.Fragment, null,
                        el("p", null, "Remove every link in the group containing " + tradeLabel(trade) + "? All source trades will stay in the workspace."),
                        dialog.hiddenTrades > 0 && el("p", null, "This group has " + hiddenTradesLabel(dialog.hiddenTrades) + "."),
                        el("div", {className: "fxr-dialog-buttons"},
                            button("Cancel", {className: "fxr-button", onClick: close}),
                            button("Dissolve group", {className: "fxr-button fxr-danger", onClick: () => {
                                close();
                                submit("dissolve", {trade: trade.key, confirmed: true}, dialog.revision);
                            }})))));
    }

    function tradeMenu(menu, ui) {
        if (!menu) return null;
        const {trade} = menu;
        const group = ui.board.groupByTrade.get(trade.key);
        const hasLinks = group?.link_count > 0;
        function select(callback) {
            return () => { ui.setMenu(null); callback(); };
        }
        return ReactDOM.createPortal(el("div", {
            className: "fxr-menu", "aria-label": "Trade actions",
            style: {left: Math.max(8, Math.min(window.innerWidth - 226, menu.x)), top: Math.max(8, Math.min(window.innerHeight - 194, menu.y))},
            onPointerDown: event => event.stopPropagation()
        },
        button("View trade details", {autoFocus: true, onClick: select(() => ui.setDialog({type: "details", trade}))}),
        button("Link to a trade", {disabled: ui.busy, onClick: select(() => {
            ui.setHighlight(null);
            ui.setLinking(trade.key);
        })}),
        button("Highlight connected trades", {disabled: !hasLinks, onClick: select(() => ui.setHighlight(trade.key))}),
        button("Remove all links from trade", {disabled: !hasLinks || ui.busy,
            onClick: select(() => ui.submit("unlink_trade", {trade: trade.key}))}),
        button("Dissolve reconciliation group", {disabled: !hasLinks || ui.busy,
            onClick: select(() => ui.setDialog({type: "dissolve", trade, revision: ui.model.revision,
                hiddenTrades: group.hidden_trades}))})), document.body);
    }

    function Canvas({model, filters, collapsed, toggleAccount, submit, busy, report}) {
        const {ReactFlow, Background, BackgroundVariant} = window.ReactFlow;
        const stage = React.useRef(null);
        const flow = React.useRef(null);
        const drag = React.useRef(null);
        const [moving, setMoving] = React.useState(null);
        const [linking, setLinking] = React.useState(null);
        const [highlight, setHighlight] = React.useState(null);
        const [menu, setMenu] = React.useState(null);
        const [dialog, setDialog] = React.useState(null);
        const board = React.useMemo(() => layoutGroups(model, filters, collapsed), [model, filters, collapsed]);
        const activeSource = moving?.source ?? linking;
        const validTargets = React.useMemo(() => {
            if (!activeSource || !model.trades[activeSource]) return new Set();
            return new Set(board.cardNodes.filter(node => !moving?.ids.has(node.id)
                && !explainLink(model, board, activeSource, node.id)).map(node => node.id));
        }, [activeSource, board, model, moving?.ids]);

        function resetView(instance = flow.current) {
            if (!instance || !stage.current) return;
            const available = stage.current.clientWidth;
            const zoom = Math.max(.65, Math.min(1.07, (available - 18) / boardWidth));
            instance.setViewport({x: Math.max(0, (available - boardWidth * zoom) / 2), y: 1, zoom});
        }

        const [rangeStart, rangeEnd] = model.date_windows.UGM || [];
        React.useEffect(() => {
            flow.current?.setViewport({...flow.current.getViewport(), y: 1});
        }, [filters, rangeStart, rangeEnd]);

        React.useEffect(() => {
            drag.current = null;
            setMoving(null);
            setMenu(null);
            setLinking(key => key && board.positions.has(key) ? key : null);
        }, [board]);

        React.useEffect(() => {
            if (!menu && !linking && !highlight) return;
            function cancel(event) {
                if (event.key === "Escape") {
                    setMenu(null);
                    setLinking(null);
                    setHighlight(null);
                }
            }
            function dismiss(event) {
                if (!event.target.closest(".fxr-menu, .fxr-card-menu")) setMenu(null);
            }
            window.addEventListener("keydown", cancel);
            window.addEventListener("pointerdown", dismiss);
            return () => {
                window.removeEventListener("keydown", cancel);
                window.removeEventListener("pointerdown", dismiss);
            };
        }, [menu, linking, highlight]);

        function chooseTarget(target) {
            if (!linking || busy) return;
            const error = explainLink(model, board, linking, target);
            if (error) report(error, true);
            else {
                submit("link", {source: linking, target});
                setLinking(null);
            }
        }

        function dragStart(_event, node) {
            if (busy || linking || !board.groupByTrade.has(node.id)) return;
            const group = board.groupByTrade.get(node.id);
            const ids = new Set(systems.flatMap(system => group.columns[system]));
            for (const system of ["CAMBIO", "MOR"]) ids.add("aggregate:" + system + ":" + group.id);
            drag.current = {source: node.id, ids, origin: board.positions.get(node.id).position,
                candidates: board.cardNodes.filter(card => !ids.has(card.id))};
            setMenu(null);
            setHighlight(null);
        }

        function currentMotion(event, node) {
            const active = drag.current;
            const card = board.positions.get(node.id);
            if (!active || !card) return null;
            const pointer = event.sourceEvent ?? event;
            const contact = pointer.changedTouches?.[0] ?? pointer;
            const point = Number.isFinite(contact.clientX) && flow.current
                ? flow.current.screenToFlowPosition({x: contact.clientX, y: contact.clientY}) : null;
            const target = intersection(card, node.position, point, active.candidates)?.id;
            const targetError = target ? explainLink(model, board, node.id, target) : null;
            return {...active, target, targetError,
                dx: node.position.x - active.origin.x, dy: node.position.y - active.origin.y};
        }

        function dragMove(event, node) {
            const motion = currentMotion(event, node);
            if (motion) setMoving(motion);
        }

        function dragEnd(event, node) {
            const motion = currentMotion(event, node);
            drag.current = null;
            setMoving(null);
            if (!motion || busy) return;
            if (motion.target && !motion.targetError) {
                submit("link", {source: node.id, target: motion.target});
            } else {
                report(motion.targetError || "Drop onto a trade in an adjacent column.", true);
            }
        }

        const nodes = React.useMemo(() => board.nodes.map(node => {
            if (!moving?.ids.has(node.id)) return node;
            return {...node, zIndex: node.zIndex + 20,
                position: {x: node.position.x + moving.dx, y: node.position.y + moving.dy}};
        }), [board, moving]);

        const ui = {model, board, toggleAccount, submit, busy, validTargets, highlight, setHighlight,
            linking, setLinking, chooseTarget, setDialog, setMenu, target: moving?.target, targetError: moving?.targetError};
        return el(context().Provider, {value: ui},
            el("section", {className: "fxr-workspace", "aria-label": "Trade matching canvas"},
                el("div", {className: "fxr-canvas-bar"},
                    el("div", {className: "fxr-canvas-heading"},
                        el("h2", null, "Matching workspace"),
                        el("span", null, board.visibleGroups + (board.visibleGroups === 1 ? " visible group" : " visible groups"))),
                    el("div", {className: "fxr-legend", "aria-label": "Connection legend"},
                        el("span", null, el("i", {className: "fxr-legend-line"}), "Confirmed"),
                        el("span", null, el("i", {className: "fxr-legend-line fxr-dashed"}), "Suggested"),
                        el("span", null, el("i", {className: "fxr-legend-warning"}), "Settlement mismatch")),
                    el("div", {className: "fxr-zoom"},
                        button("−", {title: "Zoom out", "aria-label": "Zoom out", onClick: () => flow.current?.zoomOut({duration: 150})}),
                        button("+", {title: "Zoom in", "aria-label": "Zoom in", onClick: () => flow.current?.zoomIn({duration: 150})}),
                        button("Reset view", {onClick: () => resetView()}))),
                el("div", {className: "fxr-columns"}, systems.map(system => el("div", {key: system}, systemNames[system]))),
                board.hasHiddenTrades && el("div", {className: "fxr-date-scope-hint"},
                    "Some linked trades fall outside the date range. Reconciliation totals cover the full group."),
                el("div", {className: "fxr-stage", ref: stage},
                    el(ReactFlow, {
                        nodes, edges: board.edges, nodeTypes, edgeTypes, colorMode: "light",
                        onInit: instance => { flow.current = instance; resetView(instance); },
                        nodesDraggable: !busy && !linking, nodesConnectable: false, nodesFocusable: false,
                        onNodeDragStart: dragStart, onNodeDrag: dragMove, onNodeDragStop: dragEnd,
                        onPaneClick: () => { setMenu(null); setHighlight(null); },
                        onPaneContextMenu: event => event.preventDefault(),
                        nodeDragThreshold: 5, panOnScroll: true, zoomOnScroll: false, zoomOnPinch: true,
                        zoomOnDoubleClick: false, minZoom: .32, maxZoom: 1.65,
                        deleteKeyCode: null, multiSelectionKeyCode: null, selectionKeyCode: null,
                        edgesReconnectable: false, elevateEdgesOnSelect: false,
                        proOptions: {hideAttribution: true}
                    }, el(Background, {variant: BackgroundVariant.Dots, gap: 17, size: 1.15, color: "#cbd5e2"})),
                    !board.nodes.length && el("div", {className: "fxr-empty"},
                        model.source_trade_count ? "No groups match the current filters." : "No FX trades have been loaded."),
                    linking && model.trades[linking] && el("div", {className: "fxr-link-mode", role: "status"},
                        "Choose a trade to link to " + tradeLabel(model.trades[linking]) + ".",
                        button("Cancel", {className: "fxr-button", onClick: () => setLinking(null)}))),
                el("div", {className: "fxr-canvas-footer"}, "Drag a card onto a trade in an adjacent column. Double-click a card for source details.")),
            tradeMenu(menu, ui), modal(dialog, () => setDialog(null), submit));
    }

    function Workspace(props) {
        const {id, flow_script, flow_style, receipt, setProps, children} = props;
        const [model, setModel] = React.useState(null);
        const [filters, setFilters] = React.useState(emptyFilters);
        const [collapsed, setCollapsed] = React.useState(() => new Set());
        const [ready, setReady] = React.useState(false);
        const [loadError, setLoadError] = React.useState(null);
        const [notice, setNotice] = React.useState(null);
        const [pending, setPending] = React.useState(null);
        const sequence = React.useRef(0);
        const inFlight = React.useRef(null);

        function requestAssets() {
            setLoadError(null);
            loadFlow(flow_script, flow_style).then(() => setReady(true), error => setLoadError(error.message));
        }
        React.useEffect(requestAssets, [flow_script, flow_style]);
        React.useEffect(() => {
            if (props.model) setModel(props.model);
        }, [props.model]);
        React.useEffect(() => {
            if (!receipt) return;
            if (receipt.nonce === inFlight.current) {
                inFlight.current = null;
                setPending(null);
            }
            setNotice(previous => receipt.error && previous?.undo ? {...receipt, undo: previous.undo} : receipt);
        }, [receipt]);
        React.useEffect(() => {
            if (!pending) return;
            const timer = window.setTimeout(() => {
                if (inFlight.current !== pending) return;
                inFlight.current = null;
                setPending(null);
                setNotice(previous => ({...previous, error: true,
                    text: "The save is taking longer than expected. Check the latest links before retrying."}));
            }, 20_000);
            return () => window.clearTimeout(timer);
        }, [pending]);

        function submit(type, fields, revision = model?.revision) {
            if (!model || inFlight.current !== null) return;
            const nonce = Date.now() + ":" + (++sequence.current);
            inFlight.current = nonce;
            setPending(nonce);
            setProps({action: {type, revision, nonce, ...fields}});
        }
        function toggleAccount(account) {
            setCollapsed(previous => {
                const current = new Set(previous);
                if (current.has(account)) current.delete(account);
                else current.add(account);
                return current;
            });
        }
        function report(text, error) {
            setNotice(previous => ({text, error, undo: previous?.undo}));
        }

        const matchingWindow = model?.date_windows?.CAMBIO;
        const matchingWindowLabel = matchingWindow
            ? dateFormat.formatRange(...matchingWindow.map(dateFromIso))
            : "Five extra calendar days on each side";
        return el("div", {id, className: "fxr-shell"},
            el("header", {className: "fxr-header"},
                el("h1", null, "FX Recon"),
                model?.demo && el("span", {className: "fxr-demo", title: "This workspace uses sample source trades."}, "Demo data")),
            el("div", {className: "fxr-content"},
                el("aside", {className: "fxr-sidebar", "aria-label": "FX Recon filters and metrics"},
                    el("section", {className: "fxr-sidebar-section", "aria-label": "Trade filters"},
                        el("h2", null, "Filters"),
                        el("div", {className: "fxr-date-tools"}, children,
                            el("div", {className: "fxr-date-window", "aria-live": "polite"},
                                el("span", null, "Câmbio and MOR"),
                                el("strong", null, matchingWindowLabel))),
                        model && filtersPanel(model, filters, setFilters)),
                    model && pnlPanel(model.pnl_report, filters),
                    model && summaryPanel(model.summary)),
                el("div", {className: "fxr-board-column"},
                    el("div", {className: "fxr-message", role: "status", "data-error": String(!!notice?.error)},
                        pending ? "Saving changes…" : notice?.text,
                        notice?.undo && !pending && button("Undo", {className: "fxr-undo", onClick: () => submit("undo", notice.undo)}),
                        notice && !pending && button("×", {className: "fxr-dismiss", "aria-label": "Dismiss message", onClick: () => setNotice(null)})),
                    loadError ? el("div", {className: "fxr-loading", role: "alert"}, loadError,
                        button("Retry", {className: "fxr-button", onClick: requestAssets}))
                        : model && ready ? el(Canvas, {
                            model, filters, collapsed, toggleAccount, submit, busy: !!pending, report
                        }) : el("div", {className: "fxr-loading", role: "status"},
                            notice?.error ? "Waiting to reconnect…" : "Loading FX trades…"))));
    }

    window.fx_recon = {Workspace};
})();
