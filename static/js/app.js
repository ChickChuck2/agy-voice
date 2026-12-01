/* ==========================================================================
   AGY-Voice v2.0 • Frontend Controller (CasaOS & Vercel Cloud UI)
   ========================================================================== */

const TOKEN_KEY = "agyvoice_auth_token";
const BROWSER_TTS_KEY = "agyvoice_browser_auto_tts";

let currentState = null;
let currentSettings = {};
let lastSeenAgentStep = -1;
let hasInitializedSteps = false;
let browserAutoTTS = localStorage.getItem(BROWSER_TTS_KEY) === "true";
let sseSource = null;
let pollTimer = null;

// Web Speech API (Reconhecimento de Voz no Celular / Navegador)
let recognition = null;
let isRemoteListening = false;

//mapeamento amigável dos estados do serviço local no PC
const STATE_LABELS = {
    OFFLINE: {
        title: "AGY-Voice Parado no PC",
        desc: "O serviço local está desligado. Clique no botão abaixo para iniciá-lo.",
        icon: "fa-power-off",
        cls: "state-offline"
    },
    INIT: {
        title: "Inicializando Serviço...",
        desc: "Conectando ao Antigravity IDE na porta 9000",
        icon: "fa-spinner fa-spin",
        cls: "state-busy"
    },
    INIT_DIAGNOSTICS: {
        title: "Auto-Diagnóstico no PC",
        desc: "Verificando microfone e ponte CDP...",
        icon: "fa-stethoscope",
        cls: "state-busy"
    },
    IDLE_LISTENING: {
        title: "Ocioso • Escutando no PC & Web",
        desc: "Pronto para receber comandos por voz ou texto",
        icon: "fa-ear-listen",
        cls: "state-listening"
    },
    MIC_MUTED: {
        title: "Modo Silencioso (Mic do PC Mutado)",
        desc: "Apenas comandos remotos via Web/Celular ativos",
        icon: "fa-microphone-slash",
        cls: "state-offline"
    },
    CAPTURING_COMMAND: {
        title: "Ouvindo Comando no PC...",
        desc: "Capturando fala no microfone físico do PC",
        icon: "fa-microphone-lines",
        cls: "state-listening"
    },
    INJECTING_CDP: {
        title: "Injetando Comando no IDE...",
        desc: "Enviando prompt via Chrome DevTools Protocol (<5ms)",
        icon: "fa-bolt",
        cls: "state-busy"
    },
    WAITING_AGENT_RESPONSE: {
        title: "Antigravity Executando no IDE...",
        desc: "Aguardando a conclusão da resposta do agente",
        icon: "fa-brain",
        cls: "state-busy"
    },
    PROMPT_READ_CHOICE: {
        title: "Perguntando: 'Ler Resposta?'",
        desc: "Responda Sim/Não no PC ou clique nos botões abaixo",
        icon: "fa-circle-question",
        cls: "state-question"
    },
    READING_TTS: {
        title: "Lendo Resposta em Voz Alta no PC",
        desc: "Reproduzindo voz neural pt-BR-AntonioNeural",
        icon: "fa-volume-high",
        cls: "state-listening"
    },
    SHUTTING_DOWN: {
        title: "Desligando AGY-Voice...",
        desc: "Encerrando serviço de voz no PC com segurança",
        icon: "fa-power-off",
        cls: "state-offline"
    }
};

function getToken() {
    return localStorage.getItem(TOKEN_KEY) || "";
}

function setToken(token) {
    localStorage.setItem(TOKEN_KEY, token);
}

async function apiFetch(url, options = {}) {
    const headers = {
        "Content-Type": "application/json",
        "X-Auth-Token": getToken(),
        ...(options.headers || {})
    };
    const resp = await fetch(url, { ...options, headers });
    if (resp.status === 401) {
        showAuthModal();
        throw new Error("Não autorizado");
    }
    return resp;
}

function showToast(message, icon = "fa-circle-check") {
    const stack = document.getElementById("toast-container");
    if (!stack) return;
    const item = document.createElement("div");
    item.className = "toast-item";
    item.innerHTML = `<i class="fa-solid ${icon}" style="color: var(--cyan-primary)"></i><span>${escapeHtml(message)}</span>`;
    stack.appendChild(item);
    setTimeout(() => {
        item.style.opacity = "0";
        setTimeout(() => item.remove(), 250);
    }, 3400);
}

function escapeHtml(str) {
    return String(str || "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;");
}

function formatMarkdownSimple(rawText) {
    if (!rawText) return "";

    // Se a biblioteca Marked estiver carregada, utiliza o parser completo GFM
    if (typeof window !== "undefined" && window.marked && typeof window.marked.parse === "function") {
        try {
            return window.marked.parse(rawText, {
                gfm: true,
                breaks: true
            });
        } catch (e) {
            console.warn("Falha no marked parser, usando fallback:", e);
        }
    }

    // Fallback nativo avançado para markdown .md (####, listas, negrito, etc.)
    let html = escapeHtml(rawText || "");

    // Blocos de código ```...```
    html = html.replace(/```(\w*)\n([\s\S]*?)```/g, (_, lang, code) => {
        return `<pre><code>${code.trim()}</code></pre>`;
    });

    // Código inline `...`
    html = html.replace(/`([^`\n]+)`/g, "<code>$1</code>");

    // Cabeçalhos Markdown (#, ##, ###, ####, #####)
    html = html.replace(/^##### (.*$)/gim, '<h5 class="md-h5">$1</h5>');
    html = html.replace(/^#### (.*$)/gim, '<h4 class="md-h4">$1</h4>');
    html = html.replace(/^### (.*$)/gim, '<h3 class="md-h3">$1</h3>');
    html = html.replace(/^## (.*$)/gim, '<h2 class="md-h2">$1</h2>');
    html = html.replace(/^# (.*$)/gim, '<h1 class="md-h1">$1</h1>');

    // Linhas horizontais (--- ou ***)
    html = html.replace(/^(?:---|\*\*\*|___)\s*$/gim, '<hr class="md-hr">');

    // Negrito **...** e Itálico *...* ou _..._
    html = html.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    html = html.replace(/\*([^*]+)\*/g, "<em>$1</em>");

    // Checkboxes de tarefas [ ] e [x]
    html = html.replace(/\[ \]\s+(.*)/gi, '<div class="md-task-item"><i class="fa-regular fa-square"></i> <span>$1</span></div>');
    html = html.replace(/\[x\]\s+(.*)/gi, '<div class="md-task-item done"><i class="fa-solid fa-square-check" style="color:var(--cyan-primary)"></i> <span>$1</span></div>');

    // Listas com marcadores (- ou *)
    html = html.replace(/^[\*\-]\s+(.*$)/gim, '<li class="md-bullet">$1</li>');

    // Links markdown [label](url)
    html = html.replace(/\[([^\]]+)\]\(([^)]+)\)/g, '<a href="$2" target="_blank" rel="noopener" style="color: var(--cyan-primary)">$1</a>');

    // Quebras de parágrafo preservando blocos
    const paragraphs = html.split(/\n{2,}/).map(p => {
        if (p.startsWith("<h") || p.startsWith("<pre") || p.startsWith("<hr") || p.startsWith("<div") || p.startsWith("<li")) {
            return p;
        }
        return `<p>${p.replace(/\n/g, "<br>")}</p>`;
    });

    return paragraphs.join("");
}

function stripMarkdownForSpeech(text) {
    return String(text || "")
        .replace(/```[\s\S]*?```/g, " [bloco de código] ")
        .replace(/`([^`]+)`/g, "$1")
        .replace(/\[([^\]]+)\]\([^)]+\)/g, "$1")
        .replace(/[*_#>-]+/g, " ")
        .replace(/\s+/g, " ")
        .trim();
}

let isPlanModeActive = false;
let projectsCatalogCache = null;

function togglePlanMode() {
    isPlanModeActive = !isPlanModeActive;
    const btn = document.getElementById("btn-toggle-plan");
    if (btn) {
        if (isPlanModeActive) {
            btn.classList.add("active");
            showToast("Modo /plan ATIVADO: o Antigravity planejará antes de executar!", "fa-compass-drafting");
        } else {
            btn.classList.remove("active");
            showToast("Modo /plan desativado (envio normal).", "fa-paper-plane");
        }
    }
}

function updatePlanBanner(activePlan) {
    const banner = document.getElementById("active-plan-banner");
    const body = document.getElementById("plan-content-body");
    const timeLabel = document.getElementById("plan-time-label");
    if (!banner || !body) return;

    if (!activePlan || !activePlan.content) {
        banner.classList.add("hidden");
        return;
    }

    // Se o usuário dispensou este plano nesta conversa, mantém oculto
    const dismissed = sessionStorage.getItem("dismissed_plan_" + (currentState.conversation_id || "default"));
    if (dismissed && parseInt(dismissed) >= (activePlan.updated_at || 0)) {
        banner.classList.add("hidden");
        return;
    }

    banner.classList.remove("hidden");
    body.innerHTML = formatMarkdownSimple(activePlan.content);
    // Mantém o corpo recolhido (hidden) por padrão para não poluir o chat
    if (!body.dataset.userExpanded) {
        body.classList.add("hidden");
        const icon = document.getElementById("icon-plan-chevron");
        if (icon) icon.className = "fa-solid fa-chevron-down";
    }
    if (timeLabel) {
        timeLabel.textContent = "Plano de implementação disponível para revisão.";
    }
}

function dismissPlan(event) {
    if (event) event.stopPropagation();
    const banner = document.getElementById("active-plan-banner");
    if (banner) banner.classList.add("hidden");
    if (currentState.active_plan && currentState.active_plan.updated_at) {
        sessionStorage.setItem("dismissed_plan_" + (currentState.conversation_id || "default"), currentState.active_plan.updated_at);
    }
    showToast("Banner do plano recolhido.", "fa-xmark");
}

function togglePlanDetails() {
    const body = document.getElementById("plan-content-body");
    const icon = document.getElementById("icon-plan-chevron");
    if (!body) return;
    const isHidden = body.classList.contains("hidden");
    if (isHidden) {
        body.classList.remove("hidden");
        body.dataset.userExpanded = "true";
        if (icon) icon.className = "fa-solid fa-chevron-up";
    } else {
        body.classList.add("hidden");
        delete body.dataset.userExpanded;
        if (icon) icon.className = "fa-solid fa-chevron-down";
    }
}

async function approvePlanAndProceed(event) {
    if (event) event.stopPropagation();
    showToast("Aprovando plano de implementação...", "fa-check");
    await sendPromptToIDE("Perfeito, aprovei o plano! Pode prosseguir com a implementação.", "web_action");
}

async function openProjectsDrawer() {
    const drawer = document.getElementById("drawer-projects");
    if (drawer) drawer.classList.remove("hidden");
    await loadProjectsCatalog();
}

function closeProjectsDrawer() {
    const drawer = document.getElementById("drawer-projects");
    if (drawer) drawer.classList.add("hidden");
}

async function loadProjectsCatalog() {
    const container = document.getElementById("projects-catalog-body");
    if (!container) return;

    try {
        const resp = await apiFetch("/api/projects");
        const data = await resp.json();
        projectsCatalogCache = data;
        renderProjectsCatalog(data);
    } catch (err) {
        container.innerHTML = `
            <div class="empty-chat-state">
                <i class="fa-solid fa-triangle-exclamation" style="color:var(--rose-danger)"></i>
                <h3>Falha ao carregar projetos</h3>
                <p>${escapeHtml(err.message)}</p>
            </div>
        `;
    }
}

function renderProjectsCatalog(catalog, filterQuery = "") {
    const container = document.getElementById("projects-catalog-body");
    if (!container || !catalog) return;

    const query = (filterQuery || "").trim().toLowerCase();
    const projects = catalog.projects || [];
    const generalConvos = catalog.general_conversations || [];

    // Agrupa por categoria
    const categoriesMap = {};
    projects.forEach(p => {
        const cat = p.category || "Outros";
        if (!categoriesMap[cat]) categoriesMap[cat] = [];
        categoriesMap[cat].push(p);
    });

    let html = "";

    // Itera categorias
    for (const [catName, repoList] of Object.entries(categoriesMap)) {
        const matchingRepos = repoList.filter(r => {
            if (!query) return true;
            if (r.name.toLowerCase().includes(query)) return true;
            if (r.path.toLowerCase().includes(query)) return true;
            return (r.conversations || []).some(c => c.title.toLowerCase().includes(query));
        });

        if (!matchingRepos.length) continue;

        html += `
            <div class="project-category-group">
                <div class="category-title">
                    <i class="fa-solid fa-folder"></i>
                    <span>${escapeHtml(catName)} (${matchingRepos.length})</span>
                </div>
                <div class="repos-list">
        `;

        matchingRepos.forEach(repo => {
            const hasGitBadge = repo.has_git ? '<i class="fa-brands fa-git-alt" style="color:#f97316" title="Repositório Git"></i>' : "";
            const convos = repo.conversations || [];
            const safePath = encodeURIComponent(repo.path || "");
            const safeProjId = encodeURIComponent(repo.antigravity_project_id || "");

            html += `
                <div class="repo-item">
                    <div class="repo-main-row">
                        <div class="repo-name-wrap">
                            ${hasGitBadge}
                            <span>${escapeHtml(repo.name)}</span>
                            <small class="mono-tag" style="font-size:0.65rem">${convos.length} chats</small>
                        </div>
                        <div class="repo-actions-wrap">
                            <button type="button" class="btn-repo-action" onclick="newChatInRepo(decodeURIComponent('${safePath}'), decodeURIComponent('${safeProjId}'))" title="Criar novo chat neste projeto">
                                <i class="fa-solid fa-plus"></i> Novo Chat
                            </button>
                        </div>
                    </div>
            `;

            if (convos.length > 0) {
                html += `<div class="repo-chats-list">`;
                convos.forEach(c => {
                    const safeCid = encodeURIComponent(c.conversation_id || "");
                    html += `
                        <div class="chat-subitem" onclick="switchToConversation(decodeURIComponent('${safeCid}'))" title="Abrir esta conversa no Antigravity IDE">
                            <span><i class="fa-regular fa-comment-dots"></i> ${escapeHtml(c.title)}</span>
                            <small class="mono-tag">${c.step_count} steps</small>
                        </div>
                    `;
                });
                html += `</div>`;
            }

            html += `</div>`;
        });

        html += `
                </div>
            </div>
        `;
    }

    // Conversas fora de projeto / gerais
    const matchingGeneral = generalConvos.filter(c => {
        if (!query) return true;
        return c.title.toLowerCase().includes(query);
    });

    if (matchingGeneral.length > 0) {
        html += `
            <div class="project-category-group">
                <div class="category-title">
                    <i class="fa-solid fa-layer-group"></i>
                    <span>Conversas Gerais / Fora de Projeto (${matchingGeneral.length})</span>
                </div>
                <div class="repos-list">
                    <div class="repo-item">
                        <div class="repo-chats-list" style="margin:0; padding:0; border:none">
        `;
        matchingGeneral.forEach(c => {
            const safeCid = encodeURIComponent(c.conversation_id || "");
            html += `
                <div class="chat-subitem" onclick="switchToConversation(decodeURIComponent('${safeCid}'))" title="Abrir conversa">
                    <span><i class="fa-regular fa-comment-dots"></i> ${escapeHtml(c.title)}</span>
                    <small class="mono-tag">${c.step_count} steps</small>
                </div>
            `;
        });
        html += `
                        </div>
                    </div>
                </div>
            </div>
        `;
    }

    if (!html) {
        html = `
            <div class="empty-chat-state" style="padding:20px 0">
                <i class="fa-solid fa-folder-open"></i>
                <p>Nenhum repositório ou conversa encontrado para "${escapeHtml(query)}".</p>
            </div>
        `;
    }

    container.innerHTML = html;
}

function filterProjectsList() {
    const q = document.getElementById("inp-search-projects")?.value || "";
    if (projectsCatalogCache) {
        renderProjectsCatalog(projectsCatalogCache, q);
    }
}

async function switchToConversation(convId) {
    if (!convId) return;
    closeProjectsDrawer();
    showToast(`Trocando para conversa ${convId.slice(0, 8)}...`, "fa-arrow-right-arrow-left");
    await triggerRemoteAction("switch_conversation", "", { conversation_id: convId });
}

async function newChatInRepo(repoPath, projId) {
    closeProjectsDrawer();
    const repoName = repoPath.split("\\").pop() || repoPath;
    showToast(`Iniciando novo chat em ${repoName}...`, "fa-folder-plus");
    await triggerRemoteAction("new_chat_in_project", repoPath, { project_id: projId, project_path: repoPath });
}

async function wakeAndStartPC() {
    showToast("Enviando sinal Wake-on-LAN para o CasaOS...", "fa-bolt");
    try {
        await triggerRemoteAction("wake_and_start_pc");
        showToast("Sinal enviado! O PC e o AGY-Voice ligarão em instantes.", "fa-circle-check");
    } catch (err) {
        showToast("Falha ao enviar sinal WOL: " + err.message, "fa-triangle-exclamation");
    }
}

async function forceSendQueuedPrompt() {
    showToast("Forçando envio imediato do comando...", "fa-bolt");
    try {
        await triggerRemoteAction("force_send_prompt");
        setTimeout(refreshStatusNow, 400);
    } catch (err) {
        showToast("Falha ao forçar envio: " + err.message, "fa-triangle-exclamation");
    }
}

async function cancelQueuedPrompt() {
    showToast("Cancelando comando da fila...", "fa-xmark");
    try {
        await triggerRemoteAction("cancel_queued_prompt");
        setTimeout(refreshStatusNow, 400);
    } catch (err) {
        showToast("Falha ao cancelar: " + err.message, "fa-triangle-exclamation");
    }
}

async function cancelActiveTask() {
    showToast("Interrompendo tarefa ativa no Antigravity...", "fa-hand");
    try {
        await triggerRemoteAction("cancel_agent_task");
        setTimeout(refreshStatusNow, 400);
    } catch (err) {
        showToast("Falha ao interromper: " + err.message, "fa-triangle-exclamation");
    }
}

async function restartAgyVoice() {
    if (!confirm("Deseja reiniciar o serviço AGY-Voice no PC?")) {
        return;
    }
    showToast("Enviando sinal para reiniciar AGY-Voice...", "fa-arrows-rotate");
    try {
        await triggerRemoteAction("restart_service");
        showToast("Comando de reinicialização enviado! O serviço retornará em instantes.", "fa-check");
        setTimeout(refreshStatusNow, 2500);
    } catch (err) {
        showToast("Erro ao reiniciar: " + err.message, "fa-triangle-exclamation");
    }
}

async function shutdownAgyVoice() {
    if (!confirm("Deseja desligar e fechar o AGY-Voice no PC?")) {
        return;
    }
    showToast("Enviando comando para desligar o AGY-Voice...", "fa-power-off");
    try {
        await triggerRemoteAction("shutdown_service");
        showToast("AGY-Voice encerrado no computador.", "fa-circle-check");
        setTimeout(refreshStatusNow, 1500);
    } catch (err) {
        showToast("Erro ao desligar: " + err.message, "fa-triangle-exclamation");
    }
}

async function lockPCNow() {
    if (!confirm("Bloquear a tela do PC Windows agora? (O AGY-Voice continuará ativo em segundo plano)")) {
        return;
    }
    showToast("Bloqueando tela do PC Windows...", "fa-lock");
    try {
        await triggerRemoteAction("lock_pc");
        showToast("Tela do Windows bloqueada com segurança!", "fa-shield-halved");
    } catch (err) {
        showToast("Erro ao bloquear tela: " + err.message, "fa-triangle-exclamation");
    }
}

async function cycleAutoLockMode() {
    const order = ["smart", "always", "off"];
    const current = (currentState && currentState.autolock_mode) ? String(currentState.autolock_mode).toLowerCase() : "smart";
    const nextIdx = (order.indexOf(current) + 1) % order.length;
    const nextMode = order[nextIdx];
    const labels = { smart: "Inteligente (trava só se ocioso)", always: "Sempre travar no boot", off: "Desligado" };
    showToast(`Auto-Lock pós-boot: ${labels[nextMode]}`, "fa-shield-halved");
    try {
        await triggerRemoteAction("set_autolock_mode", nextMode, { mode: nextMode });
        setTimeout(refreshStatusNow, 400);
    } catch (err) {
        showToast("Erro ao alterar Auto-Lock: " + err.message, "fa-triangle-exclamation");
    }
}

async function refreshModelQuotasNow() {
    showToast("Atualizando cotas dos modelos da IDE...", "fa-microchip");
    try {
        await triggerRemoteAction("refresh_quotas");
        setTimeout(refreshStatusNow, 650);
    } catch (err) {
        showToast("Erro ao atualizar cotas: " + err.message, "fa-triangle-exclamation");
    }
}

function focusModelQuotas() {
    if (window.innerWidth <= 860 && typeof switchMobileTab === "function") {
        switchMobileTab("controls");
    }
    const card = document.getElementById("model-quotas-card");
    if (card) {
        setTimeout(() => {
            card.scrollIntoView({ behavior: "smooth", block: "nearest" });
            card.classList.add("highlight-flash");
            setTimeout(() => card.classList.remove("highlight-flash"), 900);
        }, 80);
    }
}

/* ==========================================================================
   Renderização de Estado e Mensagens
   ========================================================================== */

function updateUIWithState(state, settings = null) {
    currentState = state || {};
    if (settings) {
        currentSettings = settings;
        renderQuickPrompts(settings.quick_prompts || []);
        const wakeBtn = document.getElementById("btn-wakeoncasa");
        if (wakeBtn && settings.wakeoncasa_url) {
            wakeBtn.href = settings.wakeoncasa_url;
        }
    }

    const pcOnline = Boolean(currentState.pc_online);
    const ideConnected = Boolean(currentState.ide_connected);
    const activeProject = currentState.active_project || (ideConnected ? "Antigravity IDE" : "Nenhum chat");
    const assistantState = pcOnline ? (currentState.assistant_state || "IDLE_LISTENING") : "OFFLINE";
    const agentBusy = Boolean(currentState.agent_busy);

    // 1. Pill PC Status & Serviço AGY-Voice
    const pillPc = document.getElementById("pill-pc-status");
    const lblPc = document.getElementById("label-pc-status");
    const pillService = document.getElementById("pill-service-status");
    const lblService = document.getElementById("label-service-status");
    const btnStartService = document.getElementById("btn-start-service");
    const btnCardStart = document.getElementById("btn-card-start-service");
    const wakeBtn = document.getElementById("btn-wakeoncasa");
    const directWolBtn = document.getElementById("btn-direct-wol");
    const launchIdeBtn = document.getElementById("btn-launch-ide");

    const serviceRunning = Boolean(currentState.service_online);

    if (pcOnline) {
        pillPc.className = "telemetry-pill online";
        lblPc.textContent = `PC: Online (${currentState.hostname || "Windows"})`;
        if (wakeBtn) wakeBtn.classList.add("hidden");
        if (directWolBtn) directWolBtn.classList.add("hidden");
        if (launchIdeBtn) {
            if (ideConnected) launchIdeBtn.classList.add("hidden");
            else launchIdeBtn.classList.remove("hidden");
        }
    } else {
        pillPc.className = "telemetry-pill offline";
        lblPc.textContent = "PC: Offline";
        if (wakeBtn) wakeBtn.classList.remove("hidden");
        if (directWolBtn) directWolBtn.classList.remove("hidden");
        if (launchIdeBtn) launchIdeBtn.classList.add("hidden");
    }

    // Status explícito do serviço AGY-Voice (se está ON no PC ou OFF)
    if (serviceRunning) {
        if (pillService) {
            pillService.className = "telemetry-pill online";
            if (lblService) lblService.textContent = "AGY-Voice: ON";
        }
        if (btnStartService) btnStartService.classList.add("hidden");
        if (btnCardStart) btnCardStart.classList.add("hidden");
    } else {
        if (pillService) {
            pillService.className = "telemetry-pill offline";
            if (lblService) lblService.textContent = "AGY-Voice: OFF";
        }
        if (btnStartService) btnStartService.classList.remove("hidden");
        if (btnCardStart) btnCardStart.classList.remove("hidden");
    }

    // 2. Pill Projeto Ativo no IDE (limpa qualquer URL crua e mantém conciso)
    const lblIde = document.getElementById("label-ide-project");
    let cleanProject = activeProject || "";
    if (cleanProject.includes("workspaceUri=")) {
        const m = cleanProject.match(/workspaceUri=([^&]+)/i);
        if (m) {
            try {
                cleanProject = decodeURIComponent(decodeURIComponent(m[1])).replace(/[\\/]$/, "").split(/[\\/]/).pop() || "agy-voice";
            } catch(e) { cleanProject = "agy-voice"; }
        }
    }
    if (cleanProject.startsWith("http://") || cleanProject.startsWith("https://") || cleanProject.includes("extensionView")) {
        cleanProject = "agy-voice";
    }
    if (cleanProject.length > 22) {
        cleanProject = cleanProject.slice(0, 20) + "...";
    }

    if (pcOnline && ideConnected) {
        if (lblIde) lblIde.textContent = `IDE: ${cleanProject}`;
        document.getElementById("chat-project-heading").textContent = `Conversa Ativa • ${cleanProject}`;
    } else if (pcOnline) {
        if (lblIde) lblIde.textContent = "IDE: Janela fechada";
        document.getElementById("chat-project-heading").textContent = "Antigravity IDE (Janela fechada)";
    } else {
        if (lblIde) lblIde.textContent = "IDE: Desconectado";
        document.getElementById("chat-project-heading").textContent = "Antigravity IDE (Offline)";
    }

    // 2.5 Atualiza banner do plano de implementação /plan (se houver)
    updatePlanBanner(currentState.active_plan);

    // 2.8 Barra de Comandos Enfileirados (fila de espera e botão forçar envio)
    const queueBar = document.getElementById("queued-prompts-bar");
    const queueCountLabel = document.getElementById("queue-count-label");
    const queuePreviewText = document.getElementById("queue-preview-text");
    const pendingList = currentState.pending_prompts || [];

    if (queueBar) {
        if (pendingList.length > 0) {
            queueBar.classList.remove("hidden");
            const first = pendingList[0];
            const textPreview = (first.text || "").length > 40 ? (first.text || "").slice(0, 40) + "..." : (first.text || "");
            if (queueCountLabel) {
                queueCountLabel.textContent = pendingList.length === 1 ? "1 na fila" : `${pendingList.length} na fila`;
            }
            if (queuePreviewText) {
                queuePreviewText.textContent = `"${textPreview}"`;
            }
        } else {
            queueBar.classList.add("hidden");
        }
    }

    // 3. Pill Modo de Conexão
    const lblSync = document.getElementById("label-sync-mode");
    const mode = currentState.connection_mode === "lan_direct" ? "LAN Direta (<10ms)" : "Firestore Cloud";
    lblSync.textContent = mode;

    // 4. IP do PC
    document.getElementById("pc-ip-badge").textContent = currentState.local_ip ? `${currentState.local_ip}:8092` : "Nuvem";

    // 5. Banner de Estado do Serviço no PC
    const stateMeta = STATE_LABELS[assistantState] || STATE_LABELS.IDLE_LISTENING;
    const banner = document.getElementById("pc-assistant-banner");
    banner.className = `assistant-state-box ${stateMeta.cls}`;
    document.getElementById("pc-state-icon").className = `fa-solid ${stateMeta.icon}`;
    document.getElementById("pc-state-title").textContent = stateMeta.title;
    document.getElementById("pc-state-desc").textContent = stateMeta.desc;

    // 6. Alerta Interativo quando o PC pergunta "Ler resposta?"
    const confirmBox = document.getElementById("read-confirm-banner");
    if (pcOnline && assistantState === "PROMPT_READ_CHOICE") {
        confirmBox.classList.remove("hidden");
    } else {
        confirmBox.classList.add("hidden");
    }

    // 7. Badge Agente Executando e Botão Interromper
    const busyBadge = document.getElementById("agent-busy-badge");
    const btnCancelTask = document.getElementById("btn-cancel-task");
    const isBusy = pcOnline && (agentBusy || assistantState === "WAITING_AGENT_RESPONSE");
    if (busyBadge) {
        if (isBusy) busyBadge.classList.remove("hidden");
        else busyBadge.classList.add("hidden");
    }
    if (btnCancelTask) {
        if (isBusy) btnCancelTask.classList.remove("hidden");
        else btnCancelTask.classList.add("hidden");
    }

    // 8. Estado dos Botões de Hardware
    const btnPcMic = document.getElementById("btn-toggle-pc-mic");
    const lblPcMic = document.getElementById("lbl-pc-mic-state");
    if (currentState.mic_muted) {
        btnPcMic.className = "hw-btn muted";
        lblPcMic.textContent = "Mutado";
    } else {
        btnPcMic.className = "hw-btn active";
        lblPcMic.textContent = "Escutando";
    }

    const btnAutoRead = document.getElementById("btn-toggle-pc-autoread");
    const lblAutoRead = document.getElementById("lbl-pc-autoread-state");
    if (currentState.auto_read_pc) {
        btnAutoRead.className = "hw-btn active";
        lblAutoRead.textContent = "Sempre Ler";
    } else {
        btnAutoRead.className = "hw-btn";
        lblAutoRead.textContent = "Perguntar";
    }

    updateBrowserTTSButton();

    // 8.2 Status Auto-Login do Windows & Modo Auto-Lock Pós-Boot
    const badgeAl = document.getElementById("badge-autologin-status");
    const lblAl = document.getElementById("lbl-autologin-status");
    if (badgeAl && lblAl) {
        if (currentState.autologin_enabled) {
            badgeAl.className = "boot-chip on";
            lblAl.textContent = "Auto-Login: ON";
        } else {
            badgeAl.className = "boot-chip off";
            lblAl.textContent = "Auto-Login: OFF";
        }
    }
    const btnAlock = document.getElementById("btn-cycle-autolock");
    const lblAlock = document.getElementById("lbl-autolock-mode");
    if (btnAlock && lblAlock) {
        const mode = (currentState.autolock_mode || "smart").toLowerCase();
        const map = { smart: "Inteligente", always: "Sempre", off: "OFF" };
        lblAlock.textContent = `Auto-Lock: ${map[mode] || "Inteligente"}`;
        btnAlock.className = `boot-chip clickable ${mode === "off" ? "off" : "on"}`;
    }

    // 8.5 Cotas dinâmicas de modelos (tokens restantes)
    renderModelQuotas(currentState.model_quotas || [], currentState.selected_model || "");

    // 9. Mensagens da Conversa
    renderChatMessages(currentState.recent_messages || []);
}

let renderedQuotasSignature = "";

function getQuotaLevelClass(pct) {
    if (pct === null || pct === undefined || Number.isNaN(Number(pct))) return "quota-mid";
    const num = Number(pct);
    if (num >= 50) return "quota-high";
    if (num >= 20) return "quota-mid";
    return "quota-low";
}

function formatResetEta(resetTs) {
    if (!resetTs) return "";
    const diffSec = Math.floor(Number(resetTs) - Date.now() / 1000);
    if (!Number.isFinite(diffSec) || diffSec <= 0) return "";
    const days = Math.floor(diffSec / 86400);
    const hours = Math.floor((diffSec % 86400) / 3600);
    const mins = Math.floor((diffSec % 3600) / 60);
    if (days > 0) return `Reseta em ${days}d ${hours}h`;
    if (hours > 0) return `Reseta em ${hours}h ${mins}m`;
    return `Reseta em ${Math.max(1, mins)}m`;
}

function formatPctLabel(pct) {
    if (pct === null || pct === undefined || Number.isNaN(Number(pct))) return "--%";
    const num = Number(pct);
    return Number.isInteger(num) ? `${num}%` : `${num.toFixed(1)}%`;
}

function renderModelQuotas(models, selectedModel) {
    const list = document.getElementById("model-quotas-list");
    const countBadge = document.getElementById("quota-models-count");
    const pill = document.getElementById("pill-model-quota");
    const pillLabel = document.getElementById("label-model-quota");

    const items = Array.isArray(models) ? models : [];
    const activeItem = items.find(m => m.is_selected) || items.find(m => selectedModel && m.name === selectedModel) || items[0] || null;

    if (pill && pillLabel) {
        if (activeItem && activeItem.remaining_pct !== null && activeItem.remaining_pct !== undefined) {
            const pctStr = formatPctLabel(activeItem.remaining_pct);
            const lvl = getQuotaLevelClass(activeItem.remaining_pct);
            const shortName = String(activeItem.name || selectedModel || "Modelo")
                .replace(/^Orchestrator\s*/i, "Orch ")
                .replace(/^Gemini\s+/i, "G")
                .replace(/^Claude\s+/i, "C.");
            pillLabel.textContent = `${shortName}: ${pctStr}`;
            pill.className = `telemetry-pill quota-pill clickable ${lvl}`;
            pill.title = `Modelo ativo: ${activeItem.name} (${pctStr} disponível)`;
        } else {
            pill.classList.add("hidden");
        }
    }

    if (countBadge) {
        countBadge.textContent = items.length ? `${items.length} modelos` : "--";
    }
    if (!list) return;

    const sig = JSON.stringify({
        selectedModel,
        items: items.map(m => [m.name, m.remaining_pct, m.reset_ts, m.tag, m.disabled, m.is_selected])
    });
    if (sig === renderedQuotasSignature) return;
    renderedQuotasSignature = sig;

    if (!items.length) {
        list.innerHTML = `<div class="quota-empty">Conecte o Antigravity IDE no PC para ver as cotas em tempo real.</div>`;
        return;
    }

    list.innerHTML = items.map(m => {
        const pct = m.remaining_pct !== null && m.remaining_pct !== undefined ? Math.max(0, Math.min(100, Number(m.remaining_pct))) : null;
        const pctStr = formatPctLabel(pct);
        const lvl = getQuotaLevelClass(pct);
        const widthPct = pct !== null ? pct : 0;
        const resetText = formatResetEta(m.reset_ts);
        const tagBadge = m.tag ? `<span class="quota-tag ${m.tag.toLowerCase().includes("leaving") ? "warn" : ""}">${escapeHtml(m.tag)}</span>` : "";
        const selBadge = m.is_selected ? `<span class="quota-active-badge">ATIVO</span>` : "";
        const effortsTxt = Array.isArray(m.efforts) && m.efforts.length ? `Níveis: ${m.efforts.join(", ")}` : "";

        return `
            <div class="quota-item ${m.is_selected ? "is-selected" : ""} ${m.disabled ? "is-disabled" : ""}">
                <div class="quota-item-top">
                    <div class="quota-name-group">
                        <span class="quota-name" title="${escapeHtml(m.name)}">${escapeHtml(m.name)}</span>
                        ${selBadge}
                        ${tagBadge}
                    </div>
                    <span class="quota-pct ${lvl}">${pctStr}</span>
                </div>
                <div class="quota-bar-track">
                    <div class="quota-bar-fill ${lvl}" style="width: ${widthPct}%"></div>
                </div>
                ${(resetText || effortsTxt) ? `
                    <div class="quota-item-meta">
                        <span>${escapeHtml(effortsTxt)}</span>
                        <span>${escapeHtml(resetText)}</span>
                    </div>
                ` : ""}
            </div>
        `;
    }).join("");
}

function renderQuickPrompts(prompts) {
    const container = document.getElementById("quick-prompts-list");
    if (!container) return;
    container.innerHTML = "";
    prompts.forEach(item => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "prompt-chip";
        btn.innerHTML = `<i class="fa-solid fa-terminal"></i><span>${escapeHtml(item.label)}</span>`;
        btn.onclick = () => sendPromptToIDE(item.prompt, "quick_prompt");
        container.appendChild(btn);
    });
}

let renderedMessagesSignature = "";

function renderChatMessages(messages) {
    const feed = document.getElementById("chat-messages-feed");
    if (!feed) return;

    const sig = JSON.stringify(messages.map(m => `${m.role}:${m.step_index}:${(m.text || "").length}`));
    if (sig === renderedMessagesSignature) return;
    renderedMessagesSignature = sig;

    if (!messages.length) {
        feed.innerHTML = `
            <div class="empty-chat-state">
                <i class="fa-solid fa-comments"></i>
                <h3>Nenhuma mensagem recente nesta conversa</h3>
                <p>Envie um comando por voz ou texto abaixo para iniciar ou continuar o trabalho no Antigravity IDE.</p>
            </div>
        `;
        return;
    }

    feed.innerHTML = "";
    let newestAgentMsg = null;

    messages.forEach(msg => {
        const isUser = msg.role === "user";
        const card = document.createElement("article");
        card.className = `msg-card ${isUser ? "role-user" : "role-agent"}`;

        const authorIcon = isUser ? "fa-user-astronaut" : "fa-robot";
        const authorLabel = isUser ? "VOCÊ" : "ANTIGRAVITY IDE";
        const stepBadge = msg.step_index ? `Step #${msg.step_index}` : "";

        const encodedText = encodeURIComponent(msg.text || "");

        card.innerHTML = `
            <div class="msg-meta">
                <span class="msg-author">
                    <i class="fa-solid ${authorIcon}"></i> ${authorLabel}
                    <small style="font-weight:400; color:var(--text-muted)">${stepBadge}</small>
                </span>
                <div class="msg-actions">
                    <button type="button" class="msg-action-btn" onclick="speakInBrowser(decodeURIComponent('${encodedText}'))" title="Ouvir esta mensagem neste dispositivo">
                        <i class="fa-solid fa-headphones"></i> Ouvir Aqui
                    </button>
                    <button type="button" class="msg-action-btn" onclick="copyMessageText(decodeURIComponent('${encodedText}'))" title="Copiar texto">
                        <i class="fa-regular fa-copy"></i>
                    </button>
                </div>
            </div>
            <div class="msg-body">${formatMarkdownSimple(msg.text)}</div>
        `;
        feed.appendChild(card);

        if (!isUser) {
            newestAgentMsg = msg;
        }
    });

    feed.scrollTop = feed.scrollHeight;

    // Se chegou uma resposta nova do agente e "Voz Aqui (Web)" estiver ligada, lê automaticamente no celular/navegador!
    if (newestAgentMsg && newestAgentMsg.step_index) {
        if (!hasInitializedSteps) {
            lastSeenAgentStep = newestAgentMsg.step_index;
            hasInitializedSteps = true;
        } else if (newestAgentMsg.step_index > lastSeenAgentStep) {
            lastSeenAgentStep = newestAgentMsg.step_index;
            showToast("Nova resposta do Antigravity recebida!", "fa-robot");
            if (browserAutoTTS) {
                speakInBrowser(newestAgentMsg.text);
            }
        }
    } else {
        hasInitializedSteps = true;
    }
}

/* ==========================================================================
   Ações Remotas e Envio de Prompts para o Antigravity IDE
   ========================================================================== */

async function sendPromptToIDE(text, source = "web_text", force = false) {
    let clean = String(text || "").trim();
    if (!clean) return;

    if (isPlanModeActive && !clean.toLowerCase().startsWith("/plan")) {
        clean = `/plan ${clean}`;
    }

    const btnSend = document.getElementById("btn-send-prompt");
    const btnForce = document.getElementById("btn-force-prompt");
    const textarea = document.getElementById("prompt-textarea");
    if (btnSend) btnSend.disabled = true;
    if (btnForce) btnForce.disabled = true;

    try {
        const resp = await apiFetch("/api/chat/send", {
            method: "POST",
            body: JSON.stringify({ text: clean, source, force: Boolean(force) })
        });
        const data = await resp.json();
        if (!resp.ok) {
            throw new Error(data.detail || "Falha ao enviar comando");
        }
        if (textarea && source === "web_text") {
            textarea.value = "";
            textarea.style.height = "auto";
        }
        const via = data.delivery === "lan_direct" ? "LAN Direta (<10ms)" : "Nuvem Firestore";
        if (force) {
            showToast("Comando forçado para injeção imediata no Antigravity!", "fa-bolt");
        } else if (currentState.agent_busy) {
            showToast("Comando enfileirado! O Antigravity está ocupado agora e receberá assim que terminar.", "fa-clock");
        } else {
            showToast(`Comando enviado ao Antigravity (${via})!`, "fa-paper-plane");
        }
        setTimeout(refreshStatusNow, 450);
    } catch (err) {
        showToast(err.message || "Erro ao enviar comando", "fa-triangle-exclamation");
    } finally {
        if (btnSend) btnSend.disabled = false;
        if (btnForce) btnForce.disabled = false;
    }
}

function sendPromptFromInput(force = false) {
    const textarea = document.getElementById("prompt-textarea");
    if (textarea && textarea.value.trim()) {
        sendPromptToIDE(textarea.value, "web_text", force);
    }
}

async function triggerRemoteAction(actionName, extraText = "", extraParams = {}) {
    try {
        const payload = { action: actionName, text: extraText, ...extraParams };
        const resp = await apiFetch("/api/chat/action", {
            method: "POST",
            body: JSON.stringify(payload)
        });
        const data = await resp.json();
        if (!resp.ok) {
            throw new Error(data.detail || "Erro ao enviar ação");
        }
        showToast(`Ação enviada: ${actionName}`, "fa-bolt");
        setTimeout(refreshStatusNow, 500);
    } catch (err) {
        showToast(err.message || "Falha ao executar ação remota", "fa-triangle-exclamation");
    }
}

/* ==========================================================================
   Voz no Navegador / Celular (Web Speech API STT + SpeechSynthesis TTS)
   ========================================================================== */

function setupWebSpeechRecognition() {
    const SpeechRec = window.SpeechRecognition || window.webkitSpeechRecognition;
    const orbBtn = document.getElementById("btn-remote-mic");
    const compMicBtn = document.getElementById("btn-composer-mic");
    const orbCaption = document.getElementById("orb-status-text");
    const previewBubble = document.getElementById("live-transcript-preview");
    const textarea = document.getElementById("prompt-textarea");

    if (!SpeechRec) {
        if (orbCaption) {
            orbCaption.textContent = "Seu navegador não suporta ditado por voz nativo (use Chrome/Edge/Safari).";
        }
        return;
    }

    recognition = new SpeechRec();
    recognition.lang = "pt-BR";
    recognition.continuous = false;
    recognition.interimResults = true;
    recognition.maxAlternatives = 1;

    recognition.onstart = () => {
        isRemoteListening = true;
        orbBtn.classList.add("listening");
        compMicBtn.classList.add("listening");
        orbCaption.textContent = "Ouvindo você... Pode falar o comando!";
        previewBubble.classList.remove("hidden");
        previewBubble.textContent = "...";
    };

    recognition.onresult = (event) => {
        let interim = "";
        let finalTranscript = "";
        for (let i = event.resultIndex; i < event.results.length; ++i) {
            const transcript = event.results[i][0].transcript;
            if (event.results[i].isFinal) {
                finalTranscript += transcript;
            } else {
                interim += transcript;
            }
        }
        const currentText = (finalTranscript || interim).trim();
        if (currentText) {
            previewBubble.textContent = `"${currentText}"`;
        }
        if (finalTranscript.trim()) {
            const cleaned = finalTranscript.trim().replace(/^antigravity[\s,.:;-]*/i, "").trim() || finalTranscript.trim();
            const autoSend = document.getElementById("chk-auto-send-voice")?.checked;
            if (autoSend) {
                sendPromptToIDE(cleaned, "web_voice");
            } else if (textarea) {
                textarea.value = (textarea.value ? textarea.value + " " : "") + cleaned;
                textarea.focus();
            }
        }
    };

    recognition.onerror = (event) => {
        orbCaption.textContent = `Microfone Web: ${event.error === "not-allowed" ? "Permissão negada pelo navegador" : "Toque para falar"}`;
    };

    recognition.onend = () => {
        isRemoteListening = false;
        orbBtn.classList.remove("listening");
        compMicBtn.classList.remove("listening");
        orbCaption.textContent = "Toque para falar com o Antigravity de longe";
        setTimeout(() => {
            if (!isRemoteListening) previewBubble.classList.add("hidden");
        }, 2800);
    };

    const toggleMic = () => {
        if (isRemoteListening) {
            recognition.stop();
        } else {
            if ("speechSynthesis" in window) window.speechSynthesis.cancel();
            try {
                recognition.start();
            } catch (e) {
                console.warn(e);
            }
        }
    };

    orbBtn.addEventListener("click", toggleMic);
    compMicBtn.addEventListener("click", toggleMic);
}

function speakInBrowser(text) {
    if (!("speechSynthesis" in window)) {
        showToast("Seu navegador não suporta leitura em voz alta (TTS).", "fa-volume-xmark");
        return;
    }
    window.speechSynthesis.cancel();
    const clean = stripMarkdownForSpeech(text);
    if (!clean) return;

    const utter = new SpeechSynthesisUtterance(clean);
    utter.lang = "pt-BR";
    utter.rate = 1.08;
    const voices = window.speechSynthesis.getVoices();
    const ptVoice = voices.find(v => v.lang.toLowerCase().includes("pt-br")) || voices.find(v => v.lang.toLowerCase().includes("pt"));
    if (ptVoice) utter.voice = ptVoice;
    window.speechSynthesis.speak(utter);
    showToast("Lendo resposta neste dispositivo...", "fa-headphones");
}

function toggleBrowserAutoTTS() {
    browserAutoTTS = !browserAutoTTS;
    localStorage.setItem(BROWSER_TTS_KEY, String(browserAutoTTS));
    updateBrowserTTSButton();
    showToast(
        browserAutoTTS ? "Leitura automática neste navegador ATIVADA!" : "Leitura automática no navegador desativada.",
        "fa-headphones"
    );
}

function updateBrowserTTSButton() {
    const btn = document.getElementById("btn-browser-tts");
    const lbl = document.getElementById("lbl-browser-tts-state");
    if (!btn || !lbl) return;
    if (browserAutoTTS) {
        btn.className = "hw-btn active";
        lbl.textContent = "Auto-Ler ON";
    } else {
        btn.className = "hw-btn";
        lbl.textContent = "Desativado";
    }
}

function stopAllSpeech() {
    if ("speechSynthesis" in window) {
        window.speechSynthesis.cancel();
    }
    triggerRemoteAction("stop_speaking_pc");
}

function copyMessageText(text) {
    navigator.clipboard.writeText(text || "");
    showToast("Texto copiado para a área de transferência!", "fa-copy");
}

/* ==========================================================================
   Sincronização SSE + Polling (CasaOS & Vercel Serverless)
   ========================================================================== */

async function refreshStatusNow() {
    try {
        const resp = await apiFetch("/api/status");
        const data = await resp.json();
        updateUIWithState(data.state, data.settings);
    } catch (err) {
        console.debug("Status poll:", err.message);
    }
}

function startRealtimeSync() {
    refreshStatusNow();
    if (pollTimer) clearInterval(pollTimer);
    pollTimer = setInterval(refreshStatusNow, 2200);

    if (sseSource) sseSource.close();
    const token = getToken();
    if (!token) return;

    try {
        sseSource = new EventSource(`/api/stream-status?token=${encodeURIComponent(token)}`);
        sseSource.onmessage = (event) => {
            try {
                const payload = JSON.parse(event.data);
                if (payload.type === "state_update" && payload.state) {
                    updateUIWithState(payload.state);
                }
            } catch (e) {
                console.warn("SSE parse error:", e);
            }
        };
        sseSource.onerror = () => {
            // Na Vercel Serverless o SSE fecha após o snapshot inicial e o pollTimer de 2.2s assume automaticamente
            sseSource.close();
        };
    } catch (e) {
        console.debug("SSE fallback para polling:", e);
    }
}

/* ==========================================================================
   Autenticação & Configurações
   ========================================================================== */

function showAuthModal() {
    document.getElementById("modal-auth")?.classList.remove("hidden");
}

function hideAuthModal() {
    document.getElementById("modal-auth")?.classList.add("hidden");
}

function logoutApp() {
    localStorage.removeItem(TOKEN_KEY);
    closeSettingsModal();
    showAuthModal();
}

function openSettingsModal() {
    document.getElementById("inp-target-ip").value = currentSettings.target_pc_ip || currentState?.local_ip || "";
    document.getElementById("inp-target-port").value = currentSettings.target_pc_port || 8092;
    document.getElementById("inp-wakeoncasa-url").value = currentSettings.wakeoncasa_url || "https://wakeoncasa.vercel.app";
    document.getElementById("modal-settings")?.classList.remove("hidden");
}

function closeSettingsModal() {
    document.getElementById("modal-settings")?.classList.add("hidden");
}

function scrollChatToBottom() {
    const feed = document.getElementById("chat-messages-feed");
    if (feed) {
        requestAnimationFrame(() => {
            feed.scrollTop = feed.scrollHeight;
        });
    }
}

function switchMobileTab(tabName) {
    document.body.classList.remove("mobile-tab-chat");
    document.body.classList.remove("mobile-tab-controls");
    const btnChat = document.getElementById("tab-btn-chat");
    const btnControls = document.getElementById("tab-btn-controls");

    if (tabName === "controls") {
        document.body.classList.add("mobile-tab-controls");
        if (btnChat) btnChat.classList.remove("active");
        if (btnControls) btnControls.classList.add("active");
    } else {
        document.body.classList.add("mobile-tab-chat");
        if (btnChat) btnChat.classList.add("active");
        if (btnControls) btnControls.classList.remove("active");
        setTimeout(scrollChatToBottom, 60);
        setTimeout(scrollChatToBottom, 200);
    }
}

// Suporte avançado para redimensionamento e teclado virtual no Android
if (typeof window !== "undefined" && window.visualViewport) {
    window.visualViewport.addEventListener("resize", () => {
        if (window.innerWidth <= 860) {
            const grid = document.querySelector(".cockpit-grid");
            if (grid) {
                const topbar = document.querySelector(".topbar");
                const navBar = document.querySelector(".mobile-nav-bar");
                const topH = (topbar ? topbar.offsetHeight : 46) + (navBar ? navBar.offsetHeight : 40);
                const h = Math.max(200, window.visualViewport.height - topH);
                grid.style.height = `${h}px`;
                setTimeout(scrollChatToBottom, 80);
            }
        }
    });
}

document.addEventListener("DOMContentLoaded", async () => {
    document.body.classList.add("mobile-tab-chat");
    setupWebSpeechRecognition();

    // Form Composer
    const composerForm = document.getElementById("chat-composer-form");
    const textarea = document.getElementById("prompt-textarea");

    textarea.addEventListener("input", () => {
        textarea.style.height = "auto";
        textarea.style.height = Math.min(textarea.scrollHeight, 120) + "px";
    });

    textarea.addEventListener("keydown", (e) => {
        if (e.key === "Enter" && !e.shiftKey) {
            e.preventDefault();
            composerForm.requestSubmit();
        }
    });

    composerForm.addEventListener("submit", (e) => {
        e.preventDefault();
        sendPromptToIDE(textarea.value, "web_text");
    });

    // Modal Settings
    document.getElementById("btn-open-settings")?.addEventListener("click", openSettingsModal);
    document.getElementById("btn-open-projects")?.addEventListener("click", openProjectsDrawer);
    document.getElementById("form-settings")?.addEventListener("submit", async (e) => {
        e.preventDefault();
        const payload = {
            target_pc_ip: document.getElementById("inp-target-ip").value.trim(),
            target_pc_port: parseInt(document.getElementById("inp-target-port").value, 10) || 8092,
            wakeoncasa_url: document.getElementById("inp-wakeoncasa-url").value.trim()
        };
        try {
            const resp = await apiFetch("/api/settings", {
                method: "PUT",
                body: JSON.stringify(payload)
            });
            const data = await resp.json();
            currentSettings = data.settings || payload;
            closeSettingsModal();
            showToast("Configurações salvas!", "fa-floppy-disk");
            refreshStatusNow();
        } catch (err) {
            showToast("Erro ao salvar configurações", "fa-triangle-exclamation");
        }
    });

    // Modal Login
    document.getElementById("form-auth")?.addEventListener("submit", async (e) => {
        e.preventDefault();
        const pwd = document.getElementById("inp-auth-password").value;
        const errEl = document.getElementById("auth-error-msg");
        errEl.classList.add("hidden");
        try {
            const resp = await fetch("/api/auth/login", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ password: pwd })
            });
            if (!resp.ok) {
                errEl.classList.remove("hidden");
                return;
            }
            const data = await resp.json();
            setToken(data.token);
            hideAuthModal();
            startRealtimeSync();
        } catch (err) {
            errEl.classList.remove("hidden");
        }
    });

    // Verifica token salvo
    try {
        const verifyResp = await fetch("/api/auth/verify", {
            headers: { "X-Auth-Token": getToken() }
        });
        const verifyData = await verifyResp.json();
        if (verifyData.valid) {
            hideAuthModal();
            startRealtimeSync();
        } else {
            showAuthModal();
        }
    } catch (e) {
        showAuthModal();
    }
});
