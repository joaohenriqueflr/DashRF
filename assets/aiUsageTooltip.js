window.dashMantineFunctions = window.dashMantineFunctions || {};
window.dashMantineFunctions.aiUsageDayTooltip = function ({date, value}, rows) {
    const row = rows[date];
    if (!row) return `${date} · No activity`;
    const tokens = value == null ? "Usage unreported" : `${value.toLocaleString("en-US")} reported tokens`;
    const calls = row.calls.toLocaleString("en-US");
    const unreported = row.unreported
        ? ` · ${row.unreported.toLocaleString("en-US")} with unreported usage` : "";
    return `${date} · ${tokens} · ${calls} model calls${unreported}`;
};

(function () {
    function fitHeatmap() {
        const svg = document.getElementById("aim-usage-heatmap");
        if (!svg) return;
        const width = svg.getAttribute("width");
        const height = svg.getAttribute("height");
        const viewBox = `0 0 ${width} ${height}`;
        if (svg.getAttribute("viewBox") === viewBox) return;
        // Mantine supplies the intrinsic SVG size and updates it with the date range.
        svg.setAttribute("viewBox", viewBox);
        svg.setAttribute("preserveAspectRatio", "xMinYMin meet");
        svg.style.setProperty("--aim-heatmap-intrinsic-width", `${width}px`);
    }

    new MutationObserver(fitHeatmap).observe(document.documentElement, {
        childList: true, subtree: true, attributes: true, attributeFilter: ["width", "height"],
    });
    fitHeatmap();
})();
