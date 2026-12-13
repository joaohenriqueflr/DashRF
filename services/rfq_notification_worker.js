self.addEventListener("install", () => self.skipWaiting());

self.addEventListener("notificationclick", event => {
    const target = event.notification.data;
    event.notification.close();
    if (!target || !Number.isSafeInteger(target.id)) return;
    event.waitUntil((async () => {
        const windows = await self.clients.matchAll({type:"window", includeUncontrolled:true});
        const rfq = windows.find(client => new URL(client.url).pathname === "/rfq");
        if (rfq) {
            rfq.postMessage({type:"kratos-rfq-notice", target});
            await rfq.focus();
        } else {
            const url = new URL("/rfq", self.location.origin);
            url.searchParams.set("notice", target.id);
            url.searchParams.set("kind", target.kind);
            if (target.key) url.searchParams.set("notice_key", target.key);
            if (target.broker) url.searchParams.set("broker", target.broker);
            await self.clients.openWindow(url.href);
        }
    })());
});
