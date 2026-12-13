var dagcomponentfuncs = window.dashAgGridComponentFunctions || {};

dagcomponentfuncs.SourceBadge = function (props) {
    var value = props.value ? props.value.toString().toLowerCase() : "";
    if (!value) {
        return null;
    }
    return React.createElement(
        "span",
        { className: "source-badge source-" + value },
        value
    );
};

dagcomponentfuncs.SideBadge = function (props) {
    var value = props.value ? props.value.toString().toLowerCase() : "";
    if (!value) {
        return null;
    }
    var label = value === "ask" ? "OFFER" : value.toUpperCase();
    return React.createElement(
        "span",
        { className: "type-badge type-" + value },
        label
    );
};

window.dashAgGridComponentFunctions = dagcomponentfuncs;

const rfqGridFunctions = window.dashAgGridFunctions = window.dashAgGridFunctions || {};

rfqGridFunctions.isRfqArchiveDayStart = function ({data, node, api}) {
    if (!data?.rfq_archive_day || !(node.rowIndex > 0)) return false;
    const previousDay = api.getDisplayedRowAtIndex(node.rowIndex - 1)?.data?.rfq_archive_day;
    return Boolean(previousDay && previousDay !== data.rfq_archive_day);
};

rfqGridFunctions.refreshRfqArchiveDividers = function ({api}) {
    const first = api.getDisplayedRowAtIndex(0)?.data;
    if (!first || !Object.hasOwn(first, 'rfq_archive_day')) return;
    // A sorted or filtered row can keep its data while its visible predecessor changes.
    requestAnimationFrame(() => {
        if (!api.isDestroyed()) api.redrawRows();
    });
};

window.dashMantineFunctions = window.dashMantineFunctions || {};
window.dashMantineFunctions.formatExposure = function (value) {
    if (value === null || value === undefined || Number.isNaN(value)) {
        return "";
    }
    return "R$ " + Number(value).toFixed(2) + "B";
};

dagcomponentfuncs.BondTypeBadge = function (props) {
    if (!props.value) {
        return null;
    }
    return React.createElement(
        "span",
        { className: "portfolio-badge" },
        props.value
    );
};

dagcomponentfuncs.RatingBadge = function (props) {
    if (!props.value) {
        return null;
    }
    var value = props.value.toString();
    var ratingClassMap = {
        "AAA": "aaa",
        "AA+": "aa-plus",
        "AA": "aa",
        "AA-": "aa-minus",
        "A+": "a-plus",
        "A": "a",
        "A-": "a-minus",
        "BBB+": "bbb-plus",
        "BBB": "bbb",
        "Unrated": "unrated"
    };
    var normalizedValue =
        ratingClassMap[value] || value.toString().toLowerCase().replace(/\s+/g, "-");
    var className =
        "portfolio-badge rating-" + normalizedValue;
    return React.createElement("span", { className: className }, value);
};

dagcomponentfuncs.CashflowEventBadge = function (props) {
    if (!props.value) {
        return null;
    }
    var value = props.value.toString();
    var slug = value.toLowerCase().replace(/\s+/g, "-");
    return React.createElement(
        "span",
        { className: "portfolio-cashflow-badge " + slug },
        value
    );
};

dagcomponentfuncs.RfqDirectionBadge = function (props) {
    if (!props.value) {
        return null;
    }
    var value = props.value.toString().toLowerCase();
    return React.createElement(
        "span",
        { className: "rfq-badge rfq-" + value },
        props.value
    );
};

dagcomponentfuncs.RfqQuoteFormatBadge = function (props) {
    if (!props.value) {
        return null;
    }
    var value = props.value.toString();
    var slug = value.toLowerCase().replace(/\s+/g, "-");
    var className = "rfq-format-badge";
    if (slug === "trade" || slug === "mkt-color") {
        className += " rfq-format-" + slug;
    }
    return React.createElement("span", { className: className }, value);
};

dagcomponentfuncs.RfqQuoteCell = function (props) {
    var missing = !props.value || props.value === "--";
    var parts = missing ? [] : String(props.value).split("|");
    var quote = parts[0]?.trim();
    if (props.showYieldPercent && /^[+-]?(?:\d[\d,]*(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?$/i.test(quote)) {
        quote += "%";
    }
    var size = props.data?.quote_sizes?.[props.colDef?.field];
    var details = [size, parts[1]].filter(Boolean).join(" · ");
    var classes = "rfq-quote-stack" + (missing ? " rfq-quote-missing" : "");
    var attributes = {className: classes};
    if (props.openQuoteEditor && props.data) {
        var maker = props.colDef.headerName;
        var label = (missing ? "New quote" : "Edit response") + " · " + maker;
        attributes.type = "button";
        attributes.title = label;
        attributes["aria-label"] = [label, quote, details].filter(Boolean).join(" · ");
        attributes["aria-haspopup"] = "dialog";
        attributes.onClick = function (event) {
            event.stopPropagation();
            props.setData({action: "corporate-quote", rfq_id: props.data.rfq_id, maker: maker});
        };
    } else if (missing) {
        attributes["aria-label"] = "No quote";
    }
    return React.createElement(
        attributes.type ? "button" : missing ? "span" : "div",
        attributes,
        missing ? "—" : React.createElement("span", {className: "rfq-quote-main"}, quote),
        details ? React.createElement("span", {className: "rfq-quote-time", title: details}, details) : null
    );
};

dagcomponentfuncs.rfqParseQuoteValue = function (value) {
    if (value === null || value === undefined) {
        return NaN;
    }
    var text = value.toString();
    if (!text || text === "--") {
        return NaN;
    }
    var quote = text.split("|")[0] || "";
    var cleaned = quote.replace(/,/g, "").trim();
    if (!cleaned) {
        return NaN;
    }
    var parsed = parseFloat(cleaned);
    return Number.isFinite(parsed) ? parsed : NaN;
};

dagcomponentfuncs.rfqParseNumber = function (value) {
    if (value === null || value === undefined) {
        return NaN;
    }
    if (typeof value === "number") {
        return Number.isFinite(value) ? value : NaN;
    }
    var cleaned = value.toString().replace(/,/g, "").trim();
    if (!cleaned) {
        return NaN;
    }
    var parsed = parseFloat(cleaned);
    return Number.isFinite(parsed) ? parsed : NaN;
};

dagcomponentfuncs.rfqQuoteFields = function (data) {
    if (Object.prototype.hasOwnProperty.call(data, "best_quote")) {
        return ["best_quote"];
    }
    return Object.keys(data).filter(function (key) {
        return key.indexOf("cp_") === 0;
    });
};

dagcomponentfuncs.RfqQuoteHighlight = function (params) {
    if (!params || !params.data) {
        return false;
    }
    var direction = (params.data.direction || "").toString().toLowerCase();
    if (direction !== "buy" && direction !== "sell") {
        return false;
    }
    var keys = dagcomponentfuncs.rfqQuoteFields(params.data);
    if (!keys.length) {
        return false;
    }
    var values = [];
    keys.forEach(function (key) {
        var value = dagcomponentfuncs.rfqParseQuoteValue(params.data[key]);
        if (Number.isFinite(value)) {
            values.push(value);
        }
    });
    if (!values.length) {
        return false;
    }
    var target =
        direction === "buy"
            ? Math.max.apply(Math, values)
            : Math.min.apply(Math, values);
    var current = dagcomponentfuncs.rfqParseQuoteValue(params.value);
    if (!Number.isFinite(current)) {
        return false;
    }
    return Math.abs(current - target) < 1e-9;
};

dagcomponentfuncs.RfqLimitHighlight = function (params) {
    if (!params || !params.data) {
        return false;
    }
    var direction = (params.data.direction || "").toString().toLowerCase();
    if (direction !== "buy" && direction !== "sell") {
        return false;
    }
    var limitValue = dagcomponentfuncs.rfqParseQuoteValue(params.value);
    if (!Number.isFinite(limitValue)) {
        return false;
    }
    var keys = dagcomponentfuncs.rfqQuoteFields(params.data);
    if (!keys.length) {
        return false;
    }
    var values = [];
    keys.forEach(function (key) {
        var value = dagcomponentfuncs.rfqParseQuoteValue(params.data[key]);
        if (Number.isFinite(value)) {
            values.push(value);
        }
    });
    if (!values.length) {
        return false;
    }
    var minValue = Math.min.apply(Math, values);
    var maxValue = Math.max.apply(Math, values);
    if (direction === "sell") {
        return limitValue < minValue;
    }
    return limitValue > maxValue;
};

window.dashAgGridFunctions = window.dashAgGridFunctions || {};
window.dashAgGridFunctions.rfqQuoteHighlight = function (params) {
    return dagcomponentfuncs.RfqQuoteHighlight(params);
};
window.dashAgGridFunctions.rfqLimitHighlight = function (params) {
    return dagcomponentfuncs.RfqLimitHighlight(params);
};

(function () {
    var dc = (window.dash_clientside = window.dash_clientside || {});
    dc.rfq = dc.rfq || {};

    var rfqAudio;
    function unlockRfqAudio(event) {
        if (rfqAudio?.state === "running" || !event.target.closest) return;
        if (event.target.closest("#rfq-sound-control") ||
            (event.target.closest("#rfq-page") && document.querySelector("#rfq-sound-control input:checked"))) {
            var Audio = window.AudioContext || window.webkitAudioContext;
            if (Audio) {
                rfqAudio = rfqAudio || new Audio();
                rfqAudio.resume().catch(function () {});
            }
        }
    }
    document.addEventListener("keydown", unlockRfqAudio);
    document.addEventListener("change", async function (event) {
        if (!event.target.matches?.("#rfq-desktop-control input")) return;
        var status = "";
        if (event.target.checked) {
            var DesktopNotification = window.Notification;
            if (!window.isSecureContext || !DesktopNotification) {
                status = "Desktop alerts are unavailable in this browser or connection.";
            } else if (DesktopNotification.permission !== "granted") {
                try {
                    if (DesktopNotification.permission !== "denied") await DesktopNotification.requestPermission();
                    if (DesktopNotification.permission !== "granted") status = "Allow notifications in your browser settings.";
                } catch (_) {
                    status = "Could not enable desktop alerts.";
                }
            }
        }
        dc.set_props("rfq-desktop-status", {children:status});
        if (status) dc.set_props("rfq-desktop-enabled", {checked:false});
    });
    document.addEventListener("click", function (event) {
        unlockRfqAudio(event);
        if (event.defaultPrevented || event.target.closest("button")) return;
        var toast = event.target.closest(".rfq-new-toast");
        var link = event.target.closest(".rfq-notice-link") || (toast && toast.querySelector(".rfq-notice-link"));
        if (!link) return;
        event.preventDefault();
        openNotice({id:Number(link.dataset.rfqId), kind:link.dataset.rfqKind, broker:link.dataset.rfqBroker, key:link.dataset.rfqKey});
    });

    function openNotice(target) {
        dc.set_props("rfq-notice-click", {data:{...target, at:Date.now()}});
    }

    if (window.navigator?.serviceWorker) {
        window.navigator.serviceWorker.addEventListener("message", function (event) {
            if (event.data?.type === "kratos-rfq-notice") openNotice(event.data.target);
        });
    }

    async function claimNotice(channel, key) {
        function claim() {
            try {
                const storage = window.localStorage;
                if (!storage) return true;
                const name = "kratos:rfq-notice:" + channel;
                const recent = JSON.parse(storage.getItem(name) || "{}");
                const now = Date.now();
                if (recent[key] && now - recent[key] < 172800000) return false;
                for (const event in recent) if (now - recent[event] >= 172800000) delete recent[event];
                recent[key] = now;
                storage.setItem(name, JSON.stringify(recent));
            } catch (_) {
                return true;
            }
            return true;
        }
        const locks = window.navigator?.locks;
        return locks ? locks.request("kratos:rfq-notice:" + channel, claim) : claim();
    }

    dc.rfq.showRfqToasts = async function (cards, enabled) {
        if (!enabled || !cards?.length) return dc.no_update;
        const claimed = [];
        for (const card of cards) {
            if (await claimNotice("toast", card.props.id)) claimed.push(card);
        }
        return claimed.length ? claimed : dc.no_update;
    };

    dc.rfq.playNewRfqSound = async function (signal, enabled) {
        if (!enabled || !signal?.length || !rfqAudio || rfqAudio.state !== "running") return dc.no_update;
        let play = false;
        for (const key of signal) if (await claimNotice("sound", key)) play = true;
        if (!play) return dc.no_update;
        var oscillator = rfqAudio.createOscillator();
        var volume = rfqAudio.createGain();
        var time = rfqAudio.currentTime;
        oscillator.frequency.value = 700;
        volume.gain.setValueAtTime(0.0001, time);
        volume.gain.exponentialRampToValueAtTime(0.13, time + 0.02);
        volume.gain.exponentialRampToValueAtTime(0.0001, time + 0.18);
        oscillator.connect(volume);
        volume.connect(rfqAudio.destination);
        oscillator.start(time);
        oscillator.stop(time + 0.18);
        return signal;
    };

    dc.rfq.showDesktopRfqNotices = async function (entries, enabled) {
        const DesktopNotification = window.Notification;
        if (!enabled || !entries?.length || DesktopNotification?.permission !== "granted") return dc.no_update;
        const claimed = [];
        for (const entry of entries) {
            if (!await claimNotice("desktop", entry.key || entry.id)) continue;
            const target = {id:entry.id, kind:entry.kind || "new", broker:entry.broker, key:entry.key};
            const options = {body:entry.body || ("RFQ " + entry.label), tag:"kratos-rfq-" + (entry.key || entry.id),
                icon:"/assets/kratos-notification.png", silent:true, data:target};
            const title = "Kratos · " + entry.title;
            const workers = window.navigator?.serviceWorker;
            if (workers && DesktopNotification.maxActions > 0) {
                try {
                    const registration = await workers.register("/rfq-notification-worker.js", {scope:"/rfq"});
                    const ready = registration.active ? registration : await Promise.race([
                        workers.ready,
                        new Promise(resolve => window.setTimeout(() => resolve(null), 1500)),
                    ]);
                    if (ready?.scope !== registration.scope) throw new Error("RFQ notification worker is unavailable.");
                    await ready.showNotification(title, {...options, actions:[{action:"open", title:entry.button}]});
                    claimed.push(entry.id);
                    continue;
                } catch (_) {
                    // Fall back to a clickable system notification in this tab.
                }
            }
            try {
                const toast = new DesktopNotification(title, options);
                toast.onclick = function () {
                    window.focus();
                    openNotice(target);
                    toast.close();
                };
                claimed.push(entry.id);
            } catch (_) {
                dc.set_props("rfq-desktop-status", {children:"Could not show desktop alerts."});
            }
        }
        return claimed.length ? claimed : dc.no_update;
    };

    dc.rfq.focusNewRfq = async function (target, rows, tab, active, focused) {
        if (!target || target.tab !== tab || target.active !== active || target.at === focused ||
            !(rows || []).some(function (row) { return row.rfq_id === target.id; })) return dc.no_update;
        try {
            var api = await window.dash_ag_grid.getApiAsync("rfq-grid");
            // Dash may deliver rowData before AG Grid has committed its new row nodes.
            for (var attempt = 0; attempt < 12; attempt++) {
                var node = api.getRowNode(String(target.id));
                if (node) {
                    if (node.rowIndex == null && api.isAnyFilterPresent()) api.setFilterModel(null);
                    if (node.rowIndex != null) {
                        document.getElementById("rfq-grid")?.scrollIntoView({block:"nearest"});
                        api.ensureNodeVisible(node, "middle");
                        api.flashCells({rowNodes:[node], flashDuration:1100});
                        return target.at;
                    }
                }
                await new Promise(function (resolve) { window.requestAnimationFrame(resolve); });
            }
        } catch (_) {
            return dc.no_update;
        }
        return dc.no_update;
    };

    function sameData(left, right) {
        if (left === right || (left == null && right == null)) return true;
        if (!left || !right || typeof left !== "object" || typeof right !== "object") return false;
        if (Array.isArray(left) !== Array.isArray(right)) return false;
        var keys = Object.keys(left);
        return keys.length === Object.keys(right).length && keys.every(function (key) {
            return Object.prototype.hasOwnProperty.call(right, key) && sameData(left[key], right[key]);
        });
    }

    dc.rfq.applyLiveSnapshot = function (snapshot, tab, showActive, user, refresh, editEvent, rows, columns) {
        var noUpdate = window.dash_clientside.no_update;
        var unchanged = [noUpdate, noUpdate];
        var view = [tab, Boolean(showActive), user, refresh, editEvent];
        if (!snapshot || !sameData(snapshot.view, view)) {
            return unchanged;
        }
        try {
            var api = window.dash_ag_grid.getApi("rfq-grid");
            // Check on delivery too: the user may have started typing during the request.
            if (!api || api.getEditingCells().length) {
                return unchanged;
            }
        } catch (error) {
            // A page change can destroy the grid while a poll is in flight.
            return unchanged;
        }
        return [
            sameData(rows, snapshot.rows) ? noUpdate : snapshot.rows,
            sameData(columns, snapshot.columns) ? noUpdate : snapshot.columns,
        ];
    };

    function getVisibleColumns(columnDefs) {
        if (!Array.isArray(columnDefs)) {
            return [];
        }
        var columns = [];
        columnDefs.forEach(function (col) {
            if (!col || col.hide) {
                return;
            }
            if (col.children) {
                columns.push.apply(columns, getVisibleColumns(col.children));
                return;
            }
            var field = col.field;
            if (!field || field === "actions") {
                return;
            }
            columns.push({
                field: field,
                headerName: col.headerName || field,
            });
        });
        return columns;
    }

    function cleanGridValue(value, field) {
        if (value === null || value === undefined || value === "--") {
            return "";
        }
        var text = value.toString();
        if (field && (field.indexOf("cp_") === 0 || field === "best_quote")) {
            var parts = text.split("|");
            var quote = (parts[0] || "").trim();
            var time = (parts[1] || "").trim();
            text = time ? quote + " " + time : quote;
        }
        return text.replace(/[\r\n\t]+/g, " ").trim();
    }

    function buildGridTsv(rowData, columnDefs) {
        var columns = getVisibleColumns(columnDefs);
        if (!Array.isArray(rowData) || !rowData.length || !columns.length) {
            return "";
        }
        var lines = [
            columns
                .map(function (col) {
                    return cleanGridValue(col.headerName, col.field);
                })
                .join("\t"),
        ];
        rowData.forEach(function (row) {
            lines.push(
                columns
                    .map(function (col) {
                        return cleanGridValue(row ? row[col.field] : "", col.field);
                    })
                    .join("\t")
            );
        });
        return lines.join("\r\n");
    }

    function fallbackCopy(text) {
        var previousFocus = document.activeElement;
        var textarea = document.createElement("textarea");
        textarea.value = text;
        textarea.setAttribute("readonly", "");
        textarea.style.position = "fixed";
        textarea.style.left = "-9999px";
        textarea.style.top = "0";
        document.body.appendChild(textarea);
        try {
            textarea.focus();
            textarea.select();
            textarea.setSelectionRange(0, text.length);
            return document.execCommand("copy") === true;
        } catch (error) {
            return false;
        } finally {
            document.body.removeChild(textarea);
            if (previousFocus && typeof previousFocus.focus === "function") {
                previousFocus.focus({preventScroll: true});
            }
        }
    }

    function copyText(text) {
        if (
            window.isSecureContext !== false &&
            window.navigator &&
            window.navigator.clipboard &&
            typeof window.navigator.clipboard.writeText === "function"
        ) {
            try {
                return Promise.resolve(window.navigator.clipboard.writeText(text)).then(
                    function () { return true; },
                    function () { return fallbackCopy(text); }
                );
            } catch (error) {
                return Promise.resolve(fallbackCopy(text));
            }
        }
        // Run synchronously in the click handler when the secure API is unavailable.
        return Promise.resolve(fallbackCopy(text));
    }

    dc.rfq.copyTradeToClipboard = function (row) {
        var text = row && row.rfq_copy_text;
        if (!text) {
            return Promise.resolve(false);
        }
        return copyText(text).then(function (copied) {
            if (!copied) {
                window.prompt("Automatic copy is unavailable. Copy this RFQ text:", text);
            }
            return copied;
        });
    };

    dc.rfq.copyGridToClipboard = function (nClicks, rowData, columnDefs) {
        if (Array.isArray(rowData) && rowData.some(function (row) { return row.prototype === true; })) {
            return dc.derivativeRfq.copyGrid(nClicks, rowData, columnDefs);
        }
        if (!nClicks) {
            return window.dash_clientside.no_update;
        }
        var text = buildGridTsv(rowData, columnDefs);
        if (!text) {
            return {
                copied: false,
                rows: 0,
                timestamp: Date.now(),
            };
        }
        return copyText(text).then(function (copied) {
            return {
                copied: copied,
                rows: Array.isArray(rowData) ? rowData.length : 0,
                timestamp: Date.now(),
            };
        });
    };
})();

dagcomponentfuncs.RfqActionsCell = function (props) {
    var quoteType = String((props.data || {}).quote_format || "").trim().toLowerCase();
    var canConclude = !props.mktColorOnly || quoteType === "mkt color";
    return React.createElement(
        "div",
        { className: "rfq-actions" },
        React.createElement(
            "span",
            {
                className: "rfq-action neutral",
                title: "Copy RFQ",
                onClick: function (event) {
                    event.stopPropagation();
                    // Keep copying inside the user's click; no server round trip.
                    return window.dash_clientside.rfq.copyTradeToClipboard(props && props.data);
                },
            },
            "⧉"
        ),
        React.createElement(
            "span",
            {
                className: "rfq-action success",
                title: canConclude ? "Close RFQ" : "GWM users can conclude Mkt Color RFQs only",
                onClick: function (event) {
                    event.stopPropagation();
                    if (canConclude && typeof props.setData === "function") {
                        props.setData({
                            action: "close",
                            rfq_id: props.data ? props.data.rfq_id : null,
                        });
                    }
                },
            },
            "✓"
        )
    );
};
