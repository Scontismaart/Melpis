(function attachDashboardSettings(root, factory) {
  const api = factory(root);
  if (root) root.MelpisDashboardSettings = api;
})(typeof window !== "undefined" ? window : globalThis, function createDashboardSettings(root) {
  "use strict";

  return Object.freeze({
    create(deps) {
      const {
        API_BASE, apiFetch, getContext, getRole, t, _tDash, sanitize, toast, securityStatus,
        localeCorrente, navigateTo, normalizeSettingsTab, settingsSearchForTab,
        closeAccountMenu, loadMfaStatus, getIntegrationsApi, refreshSidebarIdentity = () => {},
        redirect = (url) => { root.location.href = url; },
      } = deps;
      const document = root.document;
      const topbarTitle = document.getElementById("topbar-title");
      const scopeFlights = new Map();
      const checkoutAttempts = new Map();
      const titleKeys = {
        piano: "title_account", fatturazione: "title_account", whatsapp: "title_whatsapp",
        instagram: "title_instagram", calendar: "title_calendar", reviews: "title_reviews_settings",
        "booking-pms": "title_pms", airtable: "title_airtable",
      };
      const legacyTabs = {
        generale: "generale", integrazioni: "whatsapp", audit: "audit", account: "piano",
        piano: "piano", fatturazione: "fatturazione", profilo: "profilo",
        "assistente-regole": "assistente-regole", assistente: "assistente-regole",
        sicurezza: "sicurezza", whatsapp: "whatsapp", instagram: "instagram",
        calendar: "calendar", reviews: "reviews", webhook: "webhook",
        "booking-pms": "booking-pms", booking: "booking-pms", pms: "booking-pms", airtable: "airtable",
      };
      const integrationTabs = new Set(["whatsapp", "instagram", "calendar", "reviews", "webhook", "booking-pms", "airtable"]);
      const accountPlans = [
        { slug: "starter", nome: "Essenziale", prezzo: "€29", cadenza: "/mese", limite: "500 risposte AI / mese", features: [
          "1 numero WhatsApp Business", "1 account titolare", "PDF/RAG previsto per tutti i piani, previa approvazione di sicurezza e collaudo",
          "Google Calendar opzionale, previa certificazione operativa", "Gestione orari e listino servizi", "Supporto standard",
        ], popolare: false },
        { slug: "pro", nome: "Crescita", prezzo: "€69", cadenza: "/mese", limite: "2.000 risposte AI / mese", features: [
          "1 numero WhatsApp Business", "Fino a 3 account, titolare incluso",
          "PDF/RAG previsto per tutti i piani, previa approvazione di sicurezza e collaudo",
          "Google Calendar opzionale, previa certificazione operativa", "Supporto prioritario",
        ], popolare: true },
        { slug: "business", nome: "Scala", prezzo: "€149", cadenza: "/mese", limite: "10.000 risposte AI / mese", features: [
          "PDF/RAG previsto per tutti i piani, previa approvazione di sicurezza e collaudo", "Google Calendar opzionale, previa certificazione operativa",
          "Nessun limite numerico di piano per operatori e numeri WhatsApp", "Supporto dedicato 1-to-1",
        ], popolare: false },
      ];
      let active = false;
      let epoch = 0;
      let scope = null;
      let activeTab = "generale";
      let timezoneLoaded = false;
      let timezoneFlight = null;
      let auditOffset = 0;
      let auditHasMore = false;
      let auditEvents = [];

      function scopeKey(context = getContext()) {
        return JSON.stringify([context?.userId, context?.sessionOrganizationId, context?.selectedOrganizationId]);
      }

      function capture() { return { context: getContext(), epoch }; }

      function current(token) {
        const now = getContext();
        return active && token?.epoch === epoch
          && ["impostazioni", "account"].includes(now?.view)
          && Boolean(now?.userId && now?.sessionOrganizationId)
          && JSON.stringify(now) === JSON.stringify(token.context);
      }

      function settingsText(key, fallback) {
        const translated = t(key, { defaultValue: fallback });
        return translated === key ? fallback : translated;
      }

      function canManageBilling() { return ["owner", "manager"].includes(getRole()); }

      function setTitle(tab) {
        if (!topbarTitle) return;
        topbarTitle.dataset.i18n = `dashboard:topbar.${titleKeys[tab] || "title_impostazioni"}`;
        topbarTitle.textContent = t(topbarTitle.dataset.i18n);
      }

      function openCategory(category = "generale") {
        const tab = normalizeSettingsTab(category);
        const search = settingsSearchForTab(root.location.search, tab);
        const navigated = navigateTo("impostazioni", { search, hash: root.location.hash, replaceSuffix: true });
        if (navigated) closeAccountMenu();
        return navigated;
      }

      function activateCategory(category) {
        const tab = legacyTabs[category] || category || "generale";
        if (integrationTabs.has(activeTab) && !integrationTabs.has(tab)) getIntegrationsApi()?.onExit();
        document.querySelectorAll("[data-settings-cat-btn]").forEach((button) => {
          const selected = button.dataset.settingsCatBtn === tab;
          button.classList.toggle("active", selected);
          button.setAttribute("aria-selected", String(selected));
        });
        document.querySelectorAll("[data-settings-panel]").forEach((panel) => {
          panel.hidden = panel.dataset.settingsPanel !== tab;
        });
        activeTab = tab;
        setTitle(tab);
        if (tab === "generale") void loadTimezone();
        else if (integrationTabs.has(tab)) getIntegrationsApi()?.onEnter(tab);
        else if (tab === "piano" || tab === "fatturazione") void loadAccount();
        else if (tab === "audit") void loadAudit();
        else if (tab === "sicurezza") loadMfaStatus();
      }

      function navigateTab(category) {
        const tab = normalizeSettingsTab(category);
        const search = settingsSearchForTab(root.location.search, tab);
        return navigateTo("impostazioni", { search, hash: root.location.hash, replaceSuffix: true });
      }

      function filterSettings() {
        const input = document.getElementById("settings-search-input");
        if (!input) return;
        const query = input.value.trim().toLowerCase();
        let matchCount = 0;
        document.querySelectorAll("[data-settings-cat-btn]").forEach((button) => {
          const text = `${button.textContent} ${button.dataset.keywords || ""}`.toLowerCase();
          const deniedBilling = !canManageBilling() && ["piano", "fatturazione"].includes(button.dataset.settingsCatBtn);
          const match = !deniedBilling && (!query || text.includes(query));
          button.style.display = match ? "" : "none";
          if (match) matchCount += 1;
        });
        document.querySelectorAll(".settings-nav-group").forEach((group) => {
          const visible = group.querySelectorAll('[data-settings-cat-btn]:not([style*="display: none"])');
          group.style.display = visible.length ? "" : "none";
        });
        const emptyMessage = document.getElementById("settings-search-empty");
        if (emptyMessage) emptyMessage.hidden = matchCount > 0;
      }

      function clearFeedback() {
        for (const id of ["settings-timezone-status", "account-status"]) {
          const status = document.getElementById(id);
          if (status) { status.textContent = ""; status.style.color = ""; status.hidden = id === "account-status"; }
        }
      }

      function clearScopeData() {
        timezoneLoaded = false;
        timezoneFlight = null;
        auditOffset = 0;
        auditHasMore = false;
        auditEvents = [];
        const timezone = document.getElementById("settings-timezone");
        if (timezone) timezone.replaceChildren();
        const timezoneSave = document.getElementById("settings-timezone-save");
        if (timezoneSave) timezoneSave.disabled = true;
        const auditList = document.getElementById("audit-list");
        if (auditList) auditList.replaceChildren();
        const auditCount = document.getElementById("audit-count");
        if (auditCount) auditCount.textContent = "";
        for (const [id, value] of Object.entries({
          "account-stato": "…", "account-plan-nome": "…", "account-plan-prezzo": "",
          "account-rinnovo": "", "account-usage": "",
        })) {
          const element = document.getElementById(id);
          if (element) element.textContent = value;
        }
        const sidebarPlan = document.getElementById("sidebar-account-plan");
        if (getContext()?.userId) refreshSidebarIdentity();
        else if (sidebarPlan) sidebarPlan.textContent = _tDash("sidebar.menu_piano", "Piano e abbonamento");
        document.getElementById("account-plans")?.replaceChildren();
        clearFeedback();
      }

      async function loadTimezone() {
        const token = capture();
        if (!current(token) || activeTab !== "generale") return null;
        if (timezoneLoaded) return true;
        const flightKey = `${scope}:${token.epoch}`;
        if (timezoneFlight?.key === flightKey) return timezoneFlight.promise;
        const select = document.getElementById("settings-timezone");
        const saveButton = document.getElementById("settings-timezone-save");
        const status = document.getElementById("settings-timezone-status");
        if (!select || !saveButton) return null;
        if (status) { status.textContent = t("settings:timezone_section.load_loading"); status.style.color = ""; }
        saveButton.disabled = true;
        const promise = (async () => {
          try {
            const response = await apiFetch(`${API_BASE}/api/impostazioni/organizzazione`);
            if (!current(token)) return null;
            if (!response.ok) throw new Error(`HTTP ${response.status}`);
            const data = await response.json();
            if (!current(token)) return null;
            select.replaceChildren();
            (data.timezone_disponibili || []).forEach((timezone) => {
              const option = document.createElement("option");
              option.value = timezone;
              option.textContent = timezone;
              option.selected = timezone === data.timezone;
              select.appendChild(option);
            });
            if (![...select.options].some((option) => option.value === data.timezone)) {
              const option = document.createElement("option");
              option.value = data.timezone;
              option.textContent = data.timezone;
              option.selected = true;
              select.appendChild(option);
            }
            timezoneLoaded = true;
            saveButton.disabled = false;
            if (status) status.textContent = "";
            return true;
          } catch {
            if (!current(token)) return null;
            saveButton.disabled = true;
            if (status) { status.textContent = settingsText("settings:timezone_section.load_error", "Impossibile caricare il fuso orario. Riprova."); status.style.color = "var(--red)"; }
            return null;
          } finally {
            if (timezoneFlight?.promise === promise) timezoneFlight = null;
          }
        })();
        timezoneFlight = { key: flightKey, promise };
        return promise;
      }

      async function saveTimezone() {
        const token = capture();
        if (!current(token) || !timezoneLoaded || activeTab !== "generale") return null;
        const key = `${scope}:timezone`;
        if (scopeFlights.has(key)) return scopeFlights.get(key);
        const saveButton = document.getElementById("settings-timezone-save");
        const status = document.getElementById("settings-timezone-status");
        const select = document.getElementById("settings-timezone");
        if (saveButton) saveButton.disabled = true;
        if (status) { status.textContent = t("settings:timezone_section.save_loading"); status.style.color = ""; }
        const operation = (async () => {
          try {
            const response = await apiFetch(`${API_BASE}/api/impostazioni/organizzazione`, {
              method: "PUT", headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ timezone: select?.value }),
            });
            const currentAfterRequest = current(token);
            await response.json().catch(() => ({}));
            if (!currentAfterRequest || !current(token)) return null;
            if (!response.ok) {
              if (status) { status.textContent = settingsText("settings:timezone_section.save_error", "Impossibile salvare il fuso orario."); status.style.color = "var(--red)"; }
              return null;
            }
            if (status) securityStatus(status, t("settings:timezone_section.save_success"));
            return true;
          } catch {
            if (!current(token)) return null;
            if (status) { status.textContent = settingsText("settings:timezone_section.connection_error", "Errore di connessione."); status.style.color = "var(--red)"; }
            return null;
          } finally {
            if (scopeFlights.get(key) === operation) scopeFlights.delete(key);
            if (saveButton && scope === scopeKey(getContext()) && active) saveButton.disabled = !timezoneLoaded;
          }
        })();
        scopeFlights.set(key, operation);
        return operation;
      }

      function accountStatus(message) {
        const status = document.getElementById("account-status");
        if (status) { status.hidden = false; status.textContent = message; status.style.color = "var(--red)"; }
      }

      function accountStatePill(state) {
        const pill = document.getElementById("account-stato");
        if (!pill) return;
        if (state === "active") { pill.textContent = "Attivo"; pill.className = "account-stato-pill"; }
        else if (state === "trialing") { pill.textContent = "Prova gratuita"; pill.className = "account-stato-pill stato-trial"; }
        else if (state === "expired") { pill.textContent = "Periodo scaduto"; pill.className = "account-stato-pill stato-pausa"; }
        else if (state === "canceled" || state === "past_due") { pill.textContent = "In pausa"; pill.className = "account-stato-pill stato-pausa"; }
        else { pill.textContent = "Nessun abbonamento"; pill.className = "account-stato-pill stato-pausa"; }
      }

      function renderProviderRecovery(attempts, token) {
        const section = document.getElementById("account-provider-recovery");
        const list = document.getElementById("account-provider-recovery-list");
        if (!section || !list || !current(token)) return;
        list.replaceChildren();
        section.hidden = !attempts.length;
        attempts.forEach((attempt) => {
          const item = document.createElement("div");
          item.className = "account-plan-card";
          const date = new Date(attempt.created_at);
          const dateLabel = Number.isNaN(date.getTime())
            ? "Tentativo recente"
            : (root.MelpisI18n?.formatDate?.(date) || date.toLocaleDateString(localeCorrente()));
          const provider = attempt.provider === "openrouter" ? "OpenRouter"
            : attempt.provider === "groq" ? "Groq" : "provider AI";
          const title = document.createElement("strong");
          title.textContent = `${provider} · ${dateLabel}`;
          item.appendChild(title);
          const state = document.createElement("p");
          state.className = "settings-help";
          if (attempt.dispatch_state === "verified") {
            state.textContent = "Metriche provider verificate; manca una stima costo supportata. Il blocco resta attivo.";
          } else if (!attempt.can_recover) {
            state.textContent = "Tentativo ancora in verifica. Aggiorna lo stato più tardi; nessuna nuova generazione verrà inviata.";
          } else {
            state.textContent = "Puoi verificare l'esito con una sessione MFA recente. Il servizio riparte solo con prove attendibili.";
          }
          item.appendChild(state);
          if (attempt.dispatch_state === "verified") {
            list.appendChild(item);
            return;
          }
          const action = document.createElement("button");
          action.type = "button";
          action.className = attempt.can_recover ? "review-analyze" : "report-refresh";
          action.textContent = attempt.can_recover ? "Verifica esito e ripristina" : "Aggiorna stato";
          if (attempt.can_recover) {
            action.addEventListener("click", () => { void recoverProviderAttempt(attempt.attempt_id); });
          } else {
            action.addEventListener("click", () => { void loadProviderRecovery(); });
          }
          item.appendChild(action);
          list.appendChild(item);
        });
      }

      async function loadProviderRecovery() {
        const token = capture();
        if (!current(token) || !canManageBilling()) return null;
        const key = `${scope}:provider-recovery-list`;
        if (scopeFlights.has(key)) return scopeFlights.get(key);
        const operation = (async () => {
          try {
            const response = await apiFetch(`${API_BASE}/api/billing/provider-attempts/recovery`);
            if (!current(token)) return null;
            if (!response.ok) throw new Error("recovery list unavailable");
            const data = await response.json();
            if (!current(token)) return null;
            renderProviderRecovery(Array.isArray(data.attempts) ? data.attempts : [], token);
            return data;
          } catch {
            if (!current(token)) return null;
            const section = document.getElementById("account-provider-recovery");
            if (section) section.hidden = true;
            return null;
          } finally {
            if (scopeFlights.get(key) === operation) scopeFlights.delete(key);
          }
        })();
        scopeFlights.set(key, operation);
        return operation;
      }

      async function recoverProviderAttempt(attemptId) {
        const token = capture();
        if (!current(token) || !canManageBilling() || typeof attemptId !== "string") return null;
        try {
          const response = await apiFetch(
            `${API_BASE}/api/billing/provider-attempts/${encodeURIComponent(attemptId)}/recover`,
            { method: "POST" },
          );
          const data = await response.json().catch(() => ({}));
          if (!current(token)) return null;
          const status = document.getElementById("account-status");
          if (response.status === 403) {
            accountStatus("Per verificare l'accounting AI, accedi di nuovo con MFA e riprova.");
          } else if (response.status === 409) {
            accountStatus("L'esito del provider è ancora incerto. Nessuna richiesta è stata reinviata e il blocco resta attivo.");
          } else if (!response.ok) {
            accountStatus("Verifica non disponibile. Il blocco resta attivo; riprova più tardi.");
          } else if (data.state === "verified" || data.state === "not_sent") {
            accountStatus(data.state === "verified"
              ? "Metriche del tentativo verificate e contabilizzate."
              : "Confermato: la richiesta non era stata inviata.");
            if (status) status.style.color = "var(--green-deep)";
          } else if (data.state === "verified_cost_unavailable") {
            accountStatus("Metriche verificate, ma la stima costo non è disponibile. Il blocco resta attivo.");
          } else {
            accountStatus("Nessuna prova sufficiente per ripristinare il servizio. Il blocco resta attivo.");
          }
          await loadProviderRecovery();
          return data;
        } catch {
          if (!current(token)) return null;
          accountStatus("Verifica non disponibile. Il blocco resta attivo; riprova più tardi.");
          return null;
        }
      }

      async function loadAccount() {
        const token = capture();
        if (!current(token) || !canManageBilling()) return null;
        const status = document.getElementById("account-status");
        const usage = document.getElementById("account-usage");
        const usageUnavailable = () => _tDash("account_usage.unavailable", "Consumo AI al momento non disponibile.");
        try {
          const response = await apiFetch(`${API_BASE}/api/billing/subscription`);
          if (!current(token)) return null;
          if (!response.ok) throw new Error(`HTTP ${response.status}`);
          const subscription = await response.json();
          if (!current(token)) return null;
          const state = subscription.subscription_status || "none";
          const periodDeadline = subscription.current_period_end && Date.parse(subscription.current_period_end);
          const paidExpired = state === "active" && Number.isFinite(periodDeadline) && periodDeadline <= Date.now();
          accountStatePill(paidExpired ? "expired" : state);
          const currentPlan = accountPlans.find((plan) => plan.slug === subscription.plan);
          const name = currentPlan ? currentPlan.nome : "Nessun piano";
          const price = currentPlan ? `${currentPlan.prezzo}${currentPlan.cadenza || "/mese"}` : "";
          const nameEl = document.getElementById("account-plan-nome");
          const priceEl = document.getElementById("account-plan-prezzo");
          const sidebarPlan = document.getElementById("sidebar-account-plan");
          if (nameEl) nameEl.textContent = name;
          if (priceEl) priceEl.textContent = price;
          if (sidebarPlan) sidebarPlan.textContent = currentPlan ? `Piano ${currentPlan.nome}` : "Piano e abbonamento";
          const renewal = document.getElementById("account-rinnovo");
          const formatDate = (iso) => {
            if (!iso) return "";
            const date = new Date(iso);
            if (Number.isNaN(date.getTime())) return "";
            return root.MelpisI18n?.formatDate?.(date) || date.toLocaleDateString(localeCorrente());
          };
          const trial = state === "trialing";
          const paidPeriod = currentPlan && ["active", "past_due"].includes(state);
          const used = subscription.messages_used_this_period;
          const limit = subscription.messages_limit;
          const hasUsage = (trial || paidPeriod) && Number.isSafeInteger(used) && used >= 0
            && Number.isSafeInteger(limit) && limit > 0;
          const exhausted = hasUsage && used >= limit;
          const trialDeadline = subscription.trial_end && Date.parse(subscription.trial_end);
          const trialFinished = trial && (exhausted
            || (Number.isFinite(trialDeadline) && trialDeadline <= Date.now()));

          if (usage) {
            usage.textContent = usageUnavailable();
            if (hasUsage) {
              const numbers = new Intl.NumberFormat(localeCorrente());
              const values = { used: numbers.format(used), limit: numbers.format(limit) };
              const label = trial
                ? _tDash("account_usage.trial", "{{used}} / {{limit}} risposte AI conteggiate nella prova.", values)
                : _tDash("account_usage.period", "{{used}} / {{limit}} risposte AI conteggiate nel periodo corrente.", values);
              const quota = exhausted
                ? _tDash("account_usage.exhausted", "Quota esaurita. Le operazioni manuali autorizzate restano disponibili.")
                : "";
              usage.textContent = [label, quota].filter(Boolean).join(" ");
            }
          }
          if (renewal) {
            const trialEnd = formatDate(subscription.trial_end);
            const periodEnd = formatDate(subscription.current_period_end);
            if (trial && exhausted) renewal.textContent = _tDash("account_usage.trial_quota_reached", "Prova conclusa per raggiungimento della quota.");
            else if (trial && trialEnd) renewal.textContent = new Date(subscription.trial_end).getTime() > Date.now()
              ? _tDash("account_usage.trial_ends", "Scadenza della prova il {{date}} o al raggiungimento della quota.", { date: trialEnd })
              : _tDash("account_usage.trial_ended", "Prova conclusa.");
            else if (state === "canceled") renewal.textContent = "Abbonamento disattivato.";
            else if (paidExpired && periodEnd) renewal.textContent = _tDash("account_usage.period_expired", "Periodo pagato scaduto il {{date}}. Le generazioni AI sono sospese fino al rinnovo; dashboard e operazioni manuali restano disponibili.", { date: periodEnd });
            else if (paidPeriod && periodEnd) renewal.textContent = _tDash("account_usage.period_ends", "Fine del periodo corrente il {{date}}.", { date: periodEnd });
            else renewal.textContent = "Nessun rinnovo programmato.";
          }
          const wrap = document.getElementById("account-plans");
          if (wrap) {
            wrap.replaceChildren();
            accountPlans.forEach((plan) => {
              const isCurrent = plan.slug === subscription.plan;
              const card = document.createElement("div");
              card.className = `account-plan-card${isCurrent ? " account-plan-attuale" : ""}${plan.popolare ? " popolare" : ""}`;
              const popularBadge = plan.popolare ? '<span class="account-badge-popolare">Consigliato</span>' : "";
              const activeBadge = isCurrent && state === "active" && !paidExpired ? '<span class="account-stato-pill">Piano Attivo</span>' : "";
              const features = plan.features.map((feature) => `<li class="account-plan-feat-item"><svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" class="account-feat-check"><polyline points="20 6 9 17 4 12"/></svg><span>${sanitize(feature)}</span></li>`).join("");
              card.innerHTML = `${popularBadge}<div class="dash-card-header" style="margin-bottom: 0;"><span class="dash-card-title">${sanitize(plan.nome)}</span>${activeBadge}</div><div class="account-plan-price-row"><span class="account-plan-price-amount">${sanitize(plan.prezzo)}</span><span class="account-plan-price-period">${sanitize(plan.cadenza || "/mese")}</span></div><p class="account-plan-limit">${sanitize(plan.limite)}</p><ul class="account-plan-feat-list">${features}</ul>`;
              const actions = document.createElement("div");
              actions.className = "settings-actions";
              const button = document.createElement("button");
              button.type = "button";
              button.className = isCurrent ? "report-refresh" : (plan.popolare ? "review-analyze" : "report-refresh");
              const canSelect = !isCurrent || state === "canceled" || trialFinished || paidExpired;
              button.textContent = isCurrent && paidExpired
                ? "Rinnova nel portale"
                : canSelect
                  ? (state === "canceled" ? `Riattiva ${plan.nome}` : `Passa a ${plan.nome}`)
                  : (state === "active" ? "Piano in uso" : "Piano associato");
              if (!canSelect) button.disabled = true;
              else button.addEventListener("click", () => {
                if (paidPeriod) void openBillingPortal();
                else void changePlan(plan.slug);
              });
              actions.appendChild(button);
              card.appendChild(actions);
              wrap.appendChild(card);
            });
          }
          if (status) status.hidden = true;
          void loadProviderRecovery();
          return subscription;
        } catch {
          if (!current(token)) return null;
          if (usage) usage.textContent = usageUnavailable();
          accountStatus("Impossibile caricare lo stato dell'abbonamento: torna su questa sezione per riprovare.");
          return null;
        }
      }

      async function changePlan(slug) {
        const token = capture();
        if (!current(token) || !canManageBilling()) return null;
        const key = `${scope}:checkout:${slug}`;
        if (scopeFlights.has(key)) return scopeFlights.get(key);
        const attemptKey = `${scope}:${slug}`;
        const previous = checkoutAttempts.get(attemptKey);
        const attempt = previous && Date.now() - previous.created < 25 * 60 * 1000
          ? previous : { key: root.crypto.randomUUID(), created: Date.now() };
        checkoutAttempts.set(attemptKey, attempt);
        const operation = (async () => {
          try {
            const response = await apiFetch(`${API_BASE}/api/billing/create-checkout-session`, {
              method: "POST", headers: { "Content-Type": "application/json", "Idempotency-Key": attempt.key },
              body: JSON.stringify({ plan: slug, interval: "monthly", success_url: root.location.origin + "/app/", cancel_url: root.location.origin + "/app/" }),
            });
            const currentAfterRequest = current(token);
            const data = await response.json().catch(() => ({}));
            if (!currentAfterRequest || !current(token)) return null;
            if (!response.ok) {
              if (response.status === 403) {
                if (!data.detail?.mfa_required) {
                  accountStatus("Operazione riservata al titolare con verifica MFA recente.");
                }
                return null;
              }
              if (response.status === 409 && data.detail?.code === "trial_active_checkout_deferred") {
                const deadline = new Date(data.detail.trial_end);
                const formatted = Number.isNaN(deadline.getTime())
                  ? "la scadenza della prova gratuita"
                  : (root.MelpisI18n?.formatDate?.(deadline) || deadline.toLocaleDateString(localeCorrente()));
              accountStatus(`La scadenza prevista della prova è ${formatted}. Non è richiesta una carta. Il checkout sarà disponibile dopo questa scadenza.`);
                const status = document.getElementById("account-status");
                if (status) status.style.color = "var(--green-deep)";
                return null;
              }
              if (response.status === 409 && typeof data.detail === "string" && data.detail.includes("subscription already exists")) {
                accountStatus("Per modificare un abbonamento esistente, usa il portale di fatturazione.");
                return null;
              }
              throw new Error("checkout non disponibile");
            }
            if (data.url) redirect(data.url);
            return data;
          } catch {
            if (!current(token)) return null;
            accountStatus("Impossibile avviare il cambio piano. Riprova più tardi.");
            return null;
          } finally {
            if (scopeFlights.get(key) === operation) scopeFlights.delete(key);
          }
        })();
        scopeFlights.set(key, operation);
        return operation;
      }

      async function openBillingPortal() {
        const token = capture();
        if (!current(token) || !canManageBilling()) return null;
        const key = `${scope}:billing-portal`;
        if (scopeFlights.has(key)) return scopeFlights.get(key);
        const operation = (async () => {
          try {
            const response = await apiFetch(`${API_BASE}/api/billing/create-portal-session`, { method: "POST" });
            const currentAfterRequest = current(token);
            const data = await response.json().catch(() => ({}));
            if (!currentAfterRequest || !current(token)) return null;
            if (!response.ok) {
              if (response.status === 403) {
                if (!data.detail?.mfa_required) {
                  accountStatus("Operazione riservata al titolare con verifica MFA recente.");
                }
                return null;
              }
              throw new Error("portale non disponibile");
            }
            if (data.url) redirect(data.url);
            return data;
          } catch {
            if (!current(token)) return null;
            accountStatus("Impossibile aprire il portale Stripe. Riprova più tardi.");
            return null;
          } finally {
            if (scopeFlights.get(key) === operation) scopeFlights.delete(key);
          }
        })();
        scopeFlights.set(key, operation);
        return operation;
      }

      function renderAudit() {
        const list = document.getElementById("audit-list");
        const count = document.getElementById("audit-count");
        if (!list) return;
        list.replaceChildren();
        if (!auditEvents.length) {
          const empty = document.createElement("p");
          empty.className = "inbox-empty";
          empty.textContent = "Nessuna azione registrata: le modifiche a impostazioni, prenotazioni e documenti compariranno qui.";
          list.appendChild(empty);
          if (count) count.textContent = "";
          return;
        }
        auditEvents.forEach((event) => {
          const item = document.createElement("div");
          item.className = "audit-item";
          const date = new Date(event.created_at).toLocaleString(localeCorrente(), { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" });
          const details = event.details && Object.keys(event.details).length
            ? Object.entries(event.details).map(([key, value]) => `${key}: ${value}`).join(" · ") : "";
          item.innerHTML = `<div class="audit-main"><strong>${sanitize(auditActionLabel[event.action] || event.action)}</strong>${details ? `<span class="audit-details">${sanitize(details)}</span>` : ""}</div><div class="audit-meta"><span>${sanitize(event.user_email || "sistema")}</span><time>${sanitize(date)}</time></div>`;
          list.appendChild(item);
        });
        if (count) count.textContent = `${auditOffset} eventi`;
        if (auditHasMore) {
          const button = document.createElement("button");
          button.type = "button";
          button.id = "audit-load-more";
          button.className = "inbox-load-more";
          button.textContent = "Carica altri eventi";
          button.addEventListener("click", () => { button.disabled = true; button.textContent = "Carico…"; void loadAudit({ append: true }); });
          list.appendChild(button);
        }
      }

      const auditActionLabel = {
        "profilo.aggiornato": "Profilo aggiornato", "org.timezone_updated": "Fuso orario aggiornato",
        "prenotazione.confermata": "Prenotazione confermata", "prenotazione.rifiutata": "Prenotazione rifiutata",
        "prenotazione.annullata": "Prenotazione annullata", documento_eliminato: "Documento eliminato",
      };

      async function loadAudit({ append = false } = {}) {
        const token = capture();
        if (!current(token) || activeTab !== "audit") return null;
        const list = document.getElementById("audit-list");
        if (!list) return null;
        if (!append) {
          auditOffset = 0;
          auditHasMore = false;
          auditEvents = [];
          list.innerHTML = '<div class="skeleton skeleton-line-lg"></div><div class="skeleton skeleton-line-lg"></div><div class="skeleton skeleton-line-lg"></div>';
        }
        const key = `${scope}:audit:${append ? auditOffset : 0}`;
        if (scopeFlights.has(key)) return scopeFlights.get(key);
        const operation = (async () => {
          try {
            const response = await apiFetch(`${API_BASE}/api/audit?limit=20&offset=${auditOffset}`);
            if (!current(token)) return null;
            if (!response.ok) {
              list.textContent = "";
              const empty = document.createElement("p");
              empty.className = "inbox-empty";
              empty.textContent = "Registro non disponibile.";
              list.appendChild(empty);
              return null;
            }
            const data = await response.json();
            if (!current(token)) return null;
            auditHasMore = Boolean(data.has_more);
            auditEvents = append ? [...auditEvents, ...(data.eventi || [])] : (data.eventi || []);
            auditOffset = auditEvents.length;
            renderAudit();
            return data;
          } catch {
            if (!current(token)) return null;
            list.textContent = "";
            const empty = document.createElement("p");
            empty.className = "inbox-empty";
            empty.textContent = "Registro non disponibile.";
            list.appendChild(empty);
            return null;
          } finally {
            if (scopeFlights.get(key) === operation) scopeFlights.delete(key);
          }
        })();
        scopeFlights.set(key, operation);
        return operation;
      }

      async function loadAccountForLegacyRoute() {
        return loadAccount();
      }

      document.querySelectorAll("[data-settings-cat-btn]").forEach((button) => {
        button.addEventListener("click", () => navigateTab(button.dataset.settingsCatBtn));
      });
      document.getElementById("settings-search-input")?.addEventListener("input", filterSettings);
      document.getElementById("settings-timezone-save")?.addEventListener("click", () => { void saveTimezone(); });
      document.getElementById("account-portal-btn")?.addEventListener("click", () => { void openBillingPortal(); });
      document.getElementById("account-cancel-btn")?.addEventListener("click", () => { void openBillingPortal(); });

      function onEnter(category) {
        const context = getContext();
        if (context?.view !== "impostazioni" || !context?.userId || !context?.sessionOrganizationId) return;
        const nextScope = scopeKey(context);
        if (scope !== nextScope) {
          epoch += 1;
          active = false;
          getIntegrationsApi()?.invalidate();
          clearScopeData();
          scope = nextScope;
        } else {
          epoch += 1;
        }
        active = true;
        const tab = normalizeSettingsTab(category);
        activateCategory(tab);
      }

      function onExit() {
        active = false;
        epoch += 1;
        getIntegrationsApi()?.onExit();
        if (document.getElementById("settings-timezone-status")?.textContent === t("settings:timezone_section.load_loading")
          || document.getElementById("settings-timezone-status")?.textContent === t("settings:timezone_section.save_loading")) {
          const status = document.getElementById("settings-timezone-status");
          if (status) status.textContent = "";
        }
      }

      function invalidate() {
        active = false;
        epoch += 1;
        scope = null;
        getIntegrationsApi()?.invalidate();
        clearScopeData();
      }

      function refreshLanguage() {
        if (!active) return;
        setTitle(activeTab);
        getIntegrationsApi()?.refreshLanguage();
        if (activeTab === "audit" && auditEvents.length) renderAudit();
      }

      return Object.freeze({
        openCategory, onEnter, onExit, invalidate, refreshLanguage,
        loadAccount: loadAccountForLegacyRoute,
      });
    },
  });
});
