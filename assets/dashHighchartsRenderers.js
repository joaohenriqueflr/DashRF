(function () {
    var dc = (window.dash_clientside = window.dash_clientside || {});
    dc.highcharts = dc.highcharts || {};
    var pendingRenders = {};
    var retryTimer = null;
    var retryCount = 0;
    var lastPayoffOptions = new WeakMap();
    var payoffRenderTimer;

    function parseOptions(payload) {
        if (!payload) {
            return null;
        }
        if (typeof payload === "string") {
            try {
                return JSON.parse(payload);
            } catch (e) {
                return null;
            }
        }
        return payload;
    }

    function flushPendingRenders() {
        var containerIds = Object.keys(pendingRenders);
        if (!containerIds.length) {
            return;
        }
        for (var i = 0; i < containerIds.length; i += 1) {
            var containerId = containerIds[i];
            var options = pendingRenders[containerId];
            delete pendingRenders[containerId];
            if (options) {
                renderSpecificChart(containerId, options);
            }
        }
    }

    function scheduleRetry() {
        if (retryTimer) {
            return;
        }
        retryTimer = window.setInterval(function () {
            retryCount += 1;
            flushPendingRenders();
            if (!Object.keys(pendingRenders).length) {
                window.clearInterval(retryTimer);
                retryTimer = null;
                retryCount = 0;
                return;
            }
            if (retryCount >= 60) {
                window.clearInterval(retryTimer);
                retryTimer = null;
                retryCount = 0;
            }
        }, 500);
    }

    function isSeriesTypeReady(options) {
        if (!window.Highcharts || !window.Highcharts.seriesTypes) {
            return false;
        }
        var chartType = options && options.chart && options.chart.type;
        if (chartType && !window.Highcharts.seriesTypes[chartType]) {
            return false;
        }
        var series = (options && options.series) || [];
        for (var i = 0; i < series.length; i += 1) {
            var seriesType = series[i] && series[i].type;
            if (seriesType && !window.Highcharts.seriesTypes[seriesType]) {
                return false;
            }
        }
        return true;
    }

    function renderSpecificChart(containerId, options) {
        if (!options) {
            return;
        }
        var container = document.getElementById(containerId);
        if (!container) {
            return;
        }
        var payoffKey = containerId === "dp-payoff" ? JSON.stringify(options) : null;
        if (payoffKey !== null && lastPayoffOptions.get(container) === payoffKey) {
            delete pendingRenders[containerId];
            return;
        }
        if (!isSeriesTypeReady(options)) {
            pendingRenders[containerId] = options;
            scheduleRetry();
            return;
        }
        delete pendingRenders[containerId];
        try {
            window.Highcharts.chart(container, options);
            if (payoffKey !== null) lastPayoffOptions.set(container, payoffKey);
        } catch (e) {
            // Keep UI responsive even if one chart fails.
        }
    }

    function payoffAtPrice(points, price) {
        // Locate the first point at or above the price. At a barrier the middle
        // point is the exact payoff, between the two one-sided values.
        var tolerance = Number.EPSILON * Math.max(1, Math.abs(price)) * 4;
        var lo = 0, hi = points.length;
        while (lo < hi) {
            var mid = (lo + hi) >>> 1;
            if (points[mid][0] < price - tolerance) lo = mid + 1;
            else hi = mid;
        }
        var right = points[lo], left = points[lo - 1];
        if (right && Math.abs(right[0] - price) <= tolerance) {
            return points[lo + 1] && points[lo + 1][0] === right[0] ? points[lo + 1][1] : right[1];
        }
        if (!left || !right) return (left || right)[1];
        return left[1] + (right[1] - left[1]) * (price - left[0]) / (right[0] - left[0]);
    }

    function enablePayoffHover(chart, step) {
        var axis = chart.xAxis[0];
        var line = chart.renderer.path().attr({stroke: "#64748b", "stroke-width": 1, dashstyle: "ShortDash", zIndex: 5})
            .css({pointerEvents: "none"}).add().hide();
        var label = chart.renderer.label("", 0, 0, "rect").attr({fill: "#fff", stroke: "#cbd5e1", "stroke-width": 1, padding: 7, r: 4, zIndex: 8})
            .css({color: "#334155", fontSize: "12px", pointerEvents: "none"}).add().hide();
        function hide() { line.hide(); label.hide(); }
        function move(event) {
            var pointer = chart.pointer.normalize(event);
            var left = chart.plotLeft, top = chart.plotTop;
            var right = left + chart.plotWidth, bottom = top + chart.plotHeight;
            if (pointer.chartX < left || pointer.chartX > right || pointer.chartY < top || pointer.chartY > bottom ||
                event.target?.closest?.(".highcharts-legend")) {
                hide();
                return;
            }
            var visible = chart.series.filter(function (series) { return series.visible && series.options.data.length; });
            if (!visible.length) { hide(); return; }
            var extremes = axis.getExtremes();
            var first = Math.ceil(extremes.min / step - 1e-9), last = Math.floor(extremes.max / step + 1e-9);
            var tick = Math.round(axis.toValue(pointer.chartX) / step);
            var price = first <= last ? Number((Math.min(last, Math.max(first, tick)) * step).toFixed(2)) : axis.toValue(pointer.chartX);
            var x = axis.toPixels(price);
            line.attr({d: [["M", x, top], ["L", x, bottom]]}).show();
            var text = "<b>" + window.Highcharts.numberFormat(price, 2) + "</b>";
            visible.forEach(function (series) {
                text += "<br/>" + series.name + ": " + window.Highcharts.numberFormat(payoffAtPrice(series.options.data, price), 2);
            });
            label.attr({text: text}).show();
            var width = label.getBBox().width;
            label.attr({x: x + width + 9 <= right ? x + 9 : Math.max(left, x - width - 9), y: top + 38});
        }
        var removeMove = window.Highcharts.addEvent(chart.container, "pointermove", move);
        var removeLeave = window.Highcharts.addEvent(chart.container, "pointerleave", hide);
        window.Highcharts.addEvent(chart, "destroy", function () { removeMove(); removeLeave(); });
    }

    dc.highcharts.renderDerivativePayoff = function (options, opened) {
        window.clearTimeout(payoffRenderTimer);
        delete pendingRenders["dp-payoff"];
        if (opened && options) {
            var step = options.custom && options.custom.hoverStep;
            if (step && options.series.length) {
                options = Object.assign({}, options, {chart: Object.assign({}, options.chart, {
                    events: {load: function () { enablePayoffHover(this, step); }}
                })});
            }
            var container = document.getElementById("dp-payoff");
            if (container && lastPayoffOptions.has(container)) {
                // Let the leg reveal finish before rebuilding the chart.
                payoffRenderTimer = window.setTimeout(function () { renderSpecificChart("dp-payoff", options); }, 200);
            } else {
                renderSpecificChart("dp-payoff", options);
            }
        }
        return dc.no_update;
    };

    function destroyWhenDetached(chart) {
        var observer = new MutationObserver(function () {
            if (!chart.renderTo.isConnected) {
                chart.destroy();
            }
        });
        observer.observe(document.body, {childList: true, subtree: true});
        window.Highcharts.addEvent(chart, "destroy", function () { observer.disconnect(); });
    }

    function positionDonutTotal() {
        var center = this.series[0].center;
        var x = this.plotLeft + center[0];
        var y = this.plotTop + center[1];
        if (!this.donutTotalLabel) {
            this.donutTotalLabel = this.renderer.text(this.options.custom.donutTotal)
                .addClass("aim-donut-total").attr({align: "center", zIndex: 4}).add();
            this.donutUnitLabel = this.renderer.text("tokens")
                .addClass("aim-donut-unit").attr({align: "center", zIndex: 4}).add();
        }
        this.donutTotalLabel.css({fontSize: "24px"});
        var width = this.donutTotalLabel.getBBox(true).width;
        var size = Math.min(24, 24 * (center[3] - 14) / Math.max(1, width));
        this.donutTotalLabel.css({fontSize: Math.max(10, size) + "px"}).attr({x: x, y: y + 2});
        this.donutUnitLabel.attr({x: x, y: y + 22});
    }

    dc.highcharts.renderAIUsageChart = function (options, containerId) {
        delete pendingRenders[containerId];
        if (!options) {
            return dc.no_update;
        }
        var chartOptions = Object.assign({}, options, {
            chart: Object.assign({}, options.chart, {
                events: {load: function () { destroyWhenDetached(this); }}
            })
        });
        if (options.custom && options.custom.donutTotal) {
            chartOptions.chart.events.render = positionDonutTotal;
        }
        window.requestAnimationFrame(function () {
            renderSpecificChart(containerId, chartOptions);
        });
        return dc.no_update;
    };

    dc.highcharts.renderSpreadVolumeChart = function (optionsJson) {
        var options = parseOptions(optionsJson);
        if (!options) {
            return window.dash_clientside.no_update;
        }
        options.tooltip = options.tooltip || {};
        options.tooltip.useHTML = true;
        options.tooltip.formatter = function () {
            var pointList = this.points || (this.point ? [this.point] : []);
            var lines = [];
            var categoryLabel = this.x;
            var xIndex = null;
            var i;

            if (pointList.length && pointList[0].point && typeof pointList[0].point.x !== "undefined") {
                xIndex = String(pointList[0].point.x);
                var categoryIndex = pointList[0].point.x;
                var axisCategories =
                    this.series &&
                    this.series.chart &&
                    this.series.chart.xAxis &&
                    this.series.chart.xAxis[0] &&
                    this.series.chart.xAxis[0].categories;
                if (
                    axisCategories &&
                    typeof categoryIndex !== "undefined" &&
                    axisCategories[categoryIndex] !== undefined
                ) {
                    categoryLabel = axisCategories[categoryIndex];
                }
            }

            lines.push("<div style=\"font-size:12px;color:#0f172a;line-height:1.4;\">");
            lines.push("<div style=\"font-weight:700;margin-bottom:6px;\">" + categoryLabel + "</div>");

            for (i = 0; i < pointList.length; i += 1) {
                var point = pointList[i];
                if (!point || !point.series) {
                    continue;
                }
                if (point.series.type === "scatter") {
                    continue;
                }
                var valueText = "";
                if (point.series.name === "Daily Volume") {
                    valueText = window.Highcharts.numberFormat(point.y || 0, 2) + "M";
                } else {
                    valueText = window.Highcharts.numberFormat(point.y || 0, 3);
                }
                lines.push(
                    "<div><span style=\"color:" + point.color + ";\">&#9679;</span> " +
                    point.series.name + ": <b>" + valueText + "</b></div>"
                );
            }

            var custom = (this.series && this.series.chart && this.series.chart.options && this.series.chart.options.custom) || {};
            var quoteActivityByIndex = custom.quoteActivityByIndex || {};
            var quoteActivity = xIndex !== null ? quoteActivityByIndex[xIndex] : null;

            function renderQuoteBlock(title, color, rows) {
                var j;
                if (!rows || !rows.length) {
                    return;
                }
                lines.push(
                    "<div style=\"margin-top:8px;font-weight:700;color:" + color + ";\">" + title + "</div>"
                );
                for (j = 0; j < rows.length; j += 1) {
                    var row = rows[j];
                    lines.push(
                        "<div style=\"padding-left:10px;\">" +
                        row.broker + ": <b>" + window.Highcharts.numberFormat(row.quote || 0, 3) + "</b></div>"
                    );
                }
            }

            if (quoteActivity) {
                renderQuoteBlock("Bid Quotes", "#16a34a", quoteActivity.bid);
                renderQuoteBlock("Ask Quotes", "#f97316", quoteActivity.ask);
            }

            lines.push("</div>");
            return lines.join("");
        };
        renderSpecificChart("spread-volume-chart", options);
        return window.dash_clientside.no_update;
    };

    dc.highcharts.renderPortfolioExposureChart = function (optionsJson) {
        var payload = parseOptions(optionsJson);
        if (!payload) {
            return window.dash_clientside.no_update;
        }
        renderSpecificChart("exposure-by-issuer-chart", payload.exposure);
        return window.dash_clientside.no_update;
    };

    dc.highcharts.renderPortfolioDurationFixedChart = function (optionsJson) {
        var payload = parseOptions(optionsJson);
        if (!payload) {
            return window.dash_clientside.no_update;
        }
        var duration = payload.duration || {};
        renderSpecificChart("duration-fixed-chart", duration.fixed);
        return window.dash_clientside.no_update;
    };

    dc.highcharts.renderPortfolioDurationFloatingChart = function (optionsJson) {
        var payload = parseOptions(optionsJson);
        if (!payload) {
            return window.dash_clientside.no_update;
        }
        var duration = payload.duration || {};
        renderSpecificChart("duration-floating-chart", duration.floating);
        return window.dash_clientside.no_update;
    };

    dc.highcharts.renderPortfolioDurationIpcaChart = function (optionsJson) {
        var payload = parseOptions(optionsJson);
        if (!payload) {
            return window.dash_clientside.no_update;
        }
        var duration = payload.duration || {};
        renderSpecificChart("duration-ipca-chart", duration.inflation);
        return window.dash_clientside.no_update;
    };

    dc.highcharts.renderPortfolioInstrumentTypeChart = function (optionsJson) {
        var payload = parseOptions(optionsJson);
        if (!payload) {
            return window.dash_clientside.no_update;
        }
        renderSpecificChart(
            "exposure-by-instrument-type-chart",
            payload.instrument_type
        );
        return window.dash_clientside.no_update;
    };

    dc.highcharts.renderPortfolioForwardCashFlowChart = function (optionsJson) {
        var payload = parseOptions(optionsJson);
        if (!payload) {
            return window.dash_clientside.no_update;
        }
        renderSpecificChart("forward-cashflow-chart", payload.forward_cashflow);
        return window.dash_clientside.no_update;
    };
})();
