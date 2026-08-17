document.addEventListener("DOMContentLoaded", () => {
    // State
    let state = {
        stats: { sent: 0, failed: 0, queued: 0, duplicates_blocked: 0 },
        rules: [],
        events: [],
        queue: [],
        config: {},
        lastCommentId: null,
        lastEventId: null
    };

    // DOM Elements
    const statSent = document.getElementById("stat-sent");
    const statQueued = document.getElementById("stat-queued");
    const statDuplicates = document.getElementById("stat-duplicates");
    const statFailed = document.getElementById("stat-failed");
    const rulesBadge = document.getElementById("rules-count-badge");
    const rulesListContainer = document.getElementById("rules-list-container");
    const queueTableBody = document.getElementById("queue-table-body");
    const eventsTableBody = document.getElementById("events-table-body");
    const rlDesc = document.getElementById("rl-desc");
    const rlBar = document.getElementById("rl-bar");
    const sandboxResult = document.getElementById("sandbox-result");

    // Modal elements
    const settingsModal = document.getElementById("settings-modal");
    const simulateModal = document.getElementById("simulate-modal");
    const btnOpenSettings = document.getElementById("btn-open-settings");
    const btnCloseSettings = document.getElementById("btn-close-settings");
    const btnOpenSimulate = document.getElementById("btn-open-simulate");
    const btnCloseSimulate = document.getElementById("btn-close-simulate");
    const btnSaveSettings = document.getElementById("btn-save-settings");
    const btnApplyKey = document.getElementById("btn-apply-key");
    const btnGetKey = document.getElementById("btn-get-key");
    const keygenMsg = document.getElementById("keygen-msg");

    // Fetch and update Stats
    async function updateStats() {
        try {
            const res = await fetch("/stats");
            if (res.ok) {
                const data = await res.json();
                state.stats = data;
                statSent.textContent = data.sent;
                statQueued.textContent = data.queued;
                statDuplicates.textContent = data.duplicates_blocked;
                statFailed.textContent = data.failed;
            }
        } catch (e) {
            console.error("Failed to fetch /stats:", e);
        }
    }

    // Fetch and update Rules
    async function updateRules() {
        try {
            const res = await fetch("/api/rules");
            if (res.ok) {
                state.rules = await res.json();
                rulesBadge.textContent = `${state.rules.length} Active`;
                renderRules();
            }
        } catch (e) {
            console.error("Failed to fetch rules:", e);
        }
    }

    function renderRules() {
        if (!state.rules || state.rules.length === 0) {
            rulesListContainer.innerHTML = `<div class="empty-state">No rules created yet. Add one above!</div>`;
            return;
        }

        rulesListContainer.innerHTML = state.rules.map(rule => `
            <div class="rule-item">
                <div class="rule-meta">
                    <span class="keyword-badge">${escapeHtml(rule.keyword)}</span>
                    <span class="rule-msg-preview" title="${escapeHtml(rule.dm_message)}">${escapeHtml(rule.dm_message)}</span>
                </div>
                <button class="btn btn-ghost btn-sm" onclick="window.deleteRule('${rule.rule_id}')" title="Delete Rule">
                    <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="3 6 5 6 21 6"></polyline><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"></path></svg>
                </button>
            </div>
        `).join("");
    }

    window.deleteRule = async (ruleId) => {
        try {
            const res = await fetch(`/api/rules/${ruleId}`, { method: "DELETE" });
            if (res.ok) {
                await updateRules();
            }
        } catch (e) {
            console.error("Failed to delete rule:", e);
        }
    };

    // Form Submission: Create Rule
    document.getElementById("create-rule-form").addEventListener("submit", async (e) => {
        e.preventDefault();
        const keywordInput = document.getElementById("rule-keyword");
        const messageInput = document.getElementById("rule-message");

        try {
            const res = await fetch("/rules", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    keyword: keywordInput.value,
                    dm_message: messageInput.value
                })
            });

            if (res.ok) {
                keywordInput.value = "";
                messageInput.value = "";
                await updateRules();
            } else {
                const err = await res.json();
                alert(`Error: ${JSON.stringify(err)}`);
            }
        } catch (e) {
            console.error("Failed to create rule:", e);
        }
    });

    // Fetch and render Queue & Reconciliation status
    async function updateQueue() {
        try {
            const res = await fetch("/api/queue?limit=25");
            if (res.ok) {
                state.queue = await res.json();
                renderQueue();
            }
        } catch (e) {
            console.error("Failed to fetch queue:", e);
        }
    }

    function renderQueue() {
        if (!state.queue || state.queue.length === 0) {
            queueTableBody.innerHTML = `<tr><td colspan="5" class="empty-state">No DMs currently in queue.</td></tr>`;
            return;
        }

        queueTableBody.innerHTML = state.queue.map(item => {
            const statusClass = `status-${item.status}`;
            const timeAgo = formatTime(item.created_at);
            const extra = item.dm_id ? `<span class="mono" style="color: #38bdf8;">${item.dm_id}</span>` : (item.last_error ? `<span style="color: #f87171;" title="${escapeHtml(item.last_error)}">${escapeHtml(item.last_error).slice(0, 24)}...</span>` : '-');

            return `
                <tr>
                    <td class="mono">${escapeHtml(item.recipient_user_id)}</td>
                    <td><span class="status-pill ${statusClass}">${item.status}</span></td>
                    <td class="mono">${item.attempts}</td>
                    <td>${extra}</td>
                    <td style="color: var(--text-muted); font-size: 0.75rem;">${timeAgo}</td>
                </tr>
            `;
        }).join("");
    }

    // Fetch and render Webhook Events
    async function updateEvents() {
        try {
            const res = await fetch("/api/events?limit=25");
            if (res.ok) {
                state.events = await res.json();
                renderEvents();
            }
        } catch (e) {
            console.error("Failed to fetch events:", e);
        }
    }

    function renderEvents() {
        if (!state.events || state.events.length === 0) {
            eventsTableBody.innerHTML = `<tr><td colspan="5" class="empty-state">No events received yet.</td></tr>`;
            return;
        }

        eventsTableBody.innerHTML = state.events.map(evt => {
            return `
                <tr>
                    <td class="mono" style="font-size: 0.75rem;">${escapeHtml(evt.event_id || '-')}</td>
                    <td><span class="badge" style="background: rgba(255,255,255,0.05);">${escapeHtml(evt.event_type || '-')}</span></td>
                    <td class="mono">${escapeHtml(evt.user_id || evt.username || '-')}</td>
                    <td style="max-width: 140px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;">${escapeHtml(evt.text || '-')}</td>
                    <td><span class="mono" style="font-size: 0.75rem; color: #a5b4fc;">${escapeHtml(evt.status || '-')}</span></td>
                </tr>
            `;
        }).join("");
    }

    // Fetch Config & Rate Limiter status
    async function updateConfig() {
        try {
            const res = await fetch("/api/config");
            if (res.ok) {
                state.config = await res.json();
                const rl = state.config.rate_limiter_status || {};
                const calls = rl.calls_in_window || 0;
                const maxCalls = rl.max_calls || 10;
                const percent = Math.min(100, (calls / maxCalls) * 100);

                rlDesc.textContent = rl.is_paused 
                    ? `⚠️ Paused for ${rl.pause_remaining_seconds}s (Retry-After)` 
                    : `${calls} / ${maxCalls} calls in window`;
                rlBar.style.width = `${percent}%`;

                document.getElementById("cfg-api-key").value = state.config.api_key || "";
                document.getElementById("cfg-pseudogram-url").value = state.config.pseudogram_url || "";
                document.getElementById("cfg-verify-sig").checked = state.config.verify_signature;
            }
        } catch (e) {
            console.error("Failed to fetch config:", e);
        }
    }

    // Sandbox Event Triggers
    document.getElementById("btn-quick-comment").addEventListener("click", async () => {
        const rand = Math.floor(Math.random() * 9000) + 1000;
        state.lastCommentId = `cmt_${rand}`;
        state.lastEventId = `evt_${rand}_${Date.now()}`;
        const payload = {
            event_id: state.lastEventId,
            event_type: "comment.created",
            sent_at: new Date().toISOString(),
            data: {
                comment_id: state.lastCommentId,
                post_id: "post_sample",
                text: "PRICE please 🙏",
                created_at: new Date().toISOString(),
                from: {
                    user_id: `usr_${rand}`,
                    username: `tester_${rand}`
                }
            }
        };

        await sendWebhookPayload(payload);
    });

    document.getElementById("btn-quick-duplicate").addEventListener("click", async () => {
        if (!state.lastEventId) {
            sandboxResult.textContent = "Please send a comment first to generate an event ID to duplicate.";
            return;
        }
        const payload = {
            event_id: state.lastEventId,
            event_type: "comment.created",
            sent_at: new Date().toISOString(),
            data: {
                comment_id: state.lastCommentId,
                post_id: "post_sample",
                text: "PRICE please 🙏",
                from: { user_id: "usr_duplicate", username: "duplicate_user" }
            }
        };

        await sendWebhookPayload(payload);
    });

    document.getElementById("btn-quick-delete").addEventListener("click", async () => {
        if (!state.lastCommentId) {
            sandboxResult.textContent = "Please send a comment first to have a comment ID to delete.";
            return;
        }
        const payload = {
            event_id: `evt_del_${Date.now()}`,
            event_type: "comment.deleted",
            sent_at: new Date().toISOString(),
            data: {
                comment_id: state.lastCommentId
            }
        };

        await sendWebhookPayload(payload);
    });

    async function sendWebhookPayload(payload) {
        sandboxResult.textContent = `Sending webhook ${payload.event_type} (event_id: ${payload.event_id})...`;
        try {
            const res = await fetch("/webhook", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(payload)
            });
            const data = await res.json();
            sandboxResult.textContent = `Response [HTTP ${res.status}]:\n${JSON.stringify(data, null, 2)}`;
            await refreshAll();
        } catch (e) {
            sandboxResult.textContent = `Webhook failed: ${e.message}`;
        }
    }

    // Modal Handlers
    btnOpenSettings.addEventListener("click", () => settingsModal.classList.add("active"));
    btnCloseSettings.addEventListener("click", () => settingsModal.classList.remove("active"));
    btnOpenSimulate.addEventListener("click", () => simulateModal.classList.add("active"));
    btnCloseSimulate.addEventListener("click", () => simulateModal.classList.remove("active"));

    // Save Settings
    btnSaveSettings.addEventListener("click", async () => {
        const apiKey = document.getElementById("cfg-api-key").value;
        const pseudogramUrl = document.getElementById("cfg-pseudogram-url").value;
        const verifySig = document.getElementById("cfg-verify-sig").checked;

        try {
            const res = await fetch("/api/config", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    api_key: apiKey,
                    pseudogram_url: pseudogramUrl,
                    verify_signature: verifySig
                })
            });
            if (res.ok) {
                settingsModal.classList.remove("active");
                await updateConfig();
            }
        } catch (e) {
            console.error("Failed to save config:", e);
        }
    });

    // Apply for Key
    btnApplyKey.addEventListener("click", async () => {
        const name = document.getElementById("apply-name").value;
        const email = document.getElementById("apply-email").value;
        const phone = document.getElementById("apply-phone").value;
        const linkedin = document.getElementById("apply-linkedin").value;

        keygenMsg.textContent = "Applying...";
        keygenMsg.style.color = "#94a3b8";

        try {
            const res = await fetch("/api/apply", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ name, email, phone, linkedin_url: linkedin })
            });
            const data = await res.json();
            keygenMsg.textContent = `Applied [HTTP ${res.status}]: ${JSON.stringify(data)}`;
            keygenMsg.style.color = res.ok ? "#34d399" : "#f87171";
        } catch (e) {
            keygenMsg.textContent = `Error: ${e.message}`;
            keygenMsg.style.color = "#f87171";
        }
    });

    // Fetch Keygen
    btnGetKey.addEventListener("click", async () => {
        const email = document.getElementById("apply-email").value;
        keygenMsg.textContent = "Fetching key...";
        keygenMsg.style.color = "#94a3b8";

        try {
            const res = await fetch("/api/keygen", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ email })
            });
            const data = await res.json();
            if (data.api_key) {
                document.getElementById("cfg-api-key").value = data.api_key;
                keygenMsg.textContent = `Key retrieved successfully: ${data.api_key.slice(0, 8)}...`;
                keygenMsg.style.color = "#34d399";
                await updateConfig();
            } else {
                keygenMsg.textContent = `Failed [HTTP ${res.status}]: ${JSON.stringify(data)}`;
                keygenMsg.style.color = "#f87171";
            }
        } catch (e) {
            keygenMsg.textContent = `Error: ${e.message}`;
            keygenMsg.style.color = "#f87171";
        }
    });

    // Launch Simulation
    document.getElementById("btn-start-simulation").addEventListener("click", async () => {
        const webhookUrl = document.getElementById("sim-webhook-url").value;
        const count = parseInt(document.getElementById("sim-count").value) || 500;
        const duration = parseInt(document.getElementById("sim-duration").value) || 10;
        const resultBox = document.getElementById("sim-result-box");

        resultBox.style.display = "block";
        resultBox.textContent = `Starting simulation (${count} events over ${duration}s)...`;

        try {
            const res = await fetch("/api/simulate/start", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ webhook_url: webhookUrl, count, duration_seconds: duration })
            });
            const data = await res.json();
            resultBox.textContent = `Simulation Started:\n${JSON.stringify(data, null, 2)}`;

            if (data.run_id) {
                resultBox.textContent += `\n\nRun ID: ${data.run_id}\nWaiting for simulation to complete...`;
                const runId = data.run_id;
                let pollInterval = setInterval(async () => {
                    try {
                        const truthRes = await fetch(`/api/simulate/${runId}/truth`);
                        if (truthRes.ok) {
                            const truthData = await truthRes.json();
                            const status = truthData.truth ? truthData.truth.status : "unknown";
                            resultBox.textContent = `Simulation Run: ${runId} (Status: ${status})\n\n` + JSON.stringify(truthData, null, 2);
                            if (status === "complete" || status === "failed") {
                                clearInterval(pollInterval);
                            }
                        }
                    } catch (err) {
                        console.error("Error polling simulation truth:", err);
                    }
                }, 3000);
            }
        } catch (e) {
            resultBox.textContent = `Simulation failed: ${e.message}`;
        }
    });

    document.getElementById("btn-refresh-queue").addEventListener("click", refreshAll);

    async function refreshAll() {
        await Promise.all([
            updateStats(),
            updateRules(),
            updateQueue(),
            updateEvents(),
            updateConfig()
        ]);
    }

    // Utilities
    function escapeHtml(str) {
        if (!str) return "";
        return String(str)
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;")
            .replace(/'/g, "&#039;");
    }

    function formatTime(timestamp) {
        if (!timestamp) return "-";
        const seconds = Math.floor(Date.now() / 1000 - timestamp);
        if (seconds < 5) return "just now";
        if (seconds < 60) return `${seconds}s ago`;
        const mins = Math.floor(seconds / 60);
        if (mins < 60) return `${mins}m ago`;
        return `${Math.floor(mins / 60)}h ago`;
    }

    // Initial load and polling
    refreshAll();
    setInterval(refreshAll, 1500);
});
