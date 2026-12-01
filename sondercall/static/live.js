document.querySelectorAll("[data-live-url]").forEach((region) => {
    const panel = region.closest("[data-update-panel]");
    const form = panel?.querySelector("[data-update-form]");
    const feedback = panel?.querySelector("[data-update-feedback]");
    const liveFeedback = region.parentElement?.querySelector("[data-live-feedback]");
    const maintenanceBanner = document.querySelector("[data-maintenance-banner]");
    let previous = null;
    let reading = false;
    let submitting = false;

    function showFeedback(message) {
        if (!feedback) return;
        feedback.textContent = message;
        feedback.hidden = !message;
    }

    function showLiveFeedback(message) {
        if (!liveFeedback) return;
        liveFeedback.textContent = message;
        liveFeedback.hidden = !message;
    }

    function syncButtons() {
        if (!form) return;
        const busy = region.querySelector("[data-update-busy]")?.dataset.updateBusy === "yes";
        form.querySelectorAll("button").forEach((button) => {
            button.disabled = submitting || busy;
        });
    }

    async function refresh() {
        if (reading || submitting || document.hidden) return;
        reading = true;
        const controller = new AbortController();
        const timeout = setTimeout(() => controller.abort(), 7000);
        try {
            const response = await fetch(region.dataset.liveUrl, {cache: "no-store", signal: controller.signal});
            if (response.redirected || response.status === 401) {
                if (region.hasAttribute("data-clear-on-session-end")) {
                    region.replaceChildren();
                    previous = null;
                }
                showLiveFeedback("Die Sitzung ist abgelaufen. Bitte erneut anmelden.");
                return;
            }
            if (!response.ok || response.headers.get("X-Sondercall-Fragment") !== region.dataset.fragment) {
                showLiveFeedback("Live-Anzeige vorübergehend unterbrochen. Angezeigt wird der letzte Stand.");
                return;
            }
            const next = await response.text();
            showLiveFeedback("");
            if (next !== previous) {
                region.innerHTML = next;
                previous = next;
                syncButtons();
                const maintenance = region.querySelector("[data-maintenance]");
                if (maintenanceBanner && maintenance) maintenanceBanner.hidden = maintenance.dataset.maintenance !== "yes";
            }
        } catch {
            showLiveFeedback("Live-Anzeige vorübergehend unterbrochen. Angezeigt wird der letzte Stand.");
        } finally {
            clearTimeout(timeout);
            reading = false;
        }
    }

    form?.addEventListener("submit", async (event) => {
        if (!event.submitter) return;
        event.preventDefault();
        if (submitting) return;
        const fields = new FormData(form);
        fields.set(event.submitter.name, event.submitter.value);
        submitting = true;
        syncButtons();
        const controller = new AbortController();
        const timeout = setTimeout(() => controller.abort(), 10000);
        try {
            const response = await fetch(form.getAttribute("action"), {
                method: "POST", body: fields, headers: {"X-Sondercall-Live": "1"}, signal: controller.signal,
            });
            if (response.status === 204) {
                showFeedback("Update-Auftrag gespeichert.");
            } else if (response.status === 409) {
                showFeedback("Es läuft bereits ein Update-Auftrag.");
            } else if (response.status === 503) {
                showFeedback("Während der Wartung ist kein weiterer Update-Auftrag möglich.");
            } else {
                showFeedback("Update-Auftrag konnte nicht gespeichert werden. Bitte prüfe den Status.");
            }
        } catch {
            showFeedback("Verbindung unterbrochen. Bitte prüfe den angezeigten Update-Status.");
        } finally {
            clearTimeout(timeout);
            submitting = false;
            syncButtons();
            refresh();
        }
    });

    setInterval(refresh, 2500);
    document.addEventListener("visibilitychange", refresh);
});
