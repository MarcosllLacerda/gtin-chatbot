(() => {
    'use strict';

    const byId = id => document.getElementById(id);
    const config = JSON.parse(byId('glace-assistant-config').textContent);
    const shell = byId('glace-shell');
    const content = byId('glace-content');
    const toggle = byId('glace-assistant-toggle');
    const panel = byId('glace-assistant');
    const close = byId('ga-close');
    const newChat = byId('ga-new');
    const welcome = byId('ga-welcome');
    const log = byId('ga-log');
    const scroll = byId('ga-scroll');
    const pending = byId('ga-pending');
    const feedback = byId('ga-feedback');
    const retry = byId('ga-retry');
    const form = byId('ga-form');
    const input = byId('ga-message');
    const send = byId('ga-send');
    const announcement = byId('ga-announcement');
    const compact = matchMedia('(max-width: 1119px)');
    const storageKey = 'glace-assistant-v1-' + config.storage;
    const maxSavedTurns = 16;
    let open = false;
    let pageScroll = 0;
    let active = null;
    let draftReply = null;
    let failed = null;
    let retryTimer;
    const initial = restore();
    let turns = initial.turns;

    function restore() {
        try {
            const saved = JSON.parse(sessionStorage.getItem(storageKey));
            if (Array.isArray(saved?.turns)) {
                return {
                    open: saved.open === true,
                    turns: saved.turns.slice(-maxSavedTurns).filter(turn =>
                        typeof turn?.question === 'string' && typeof turn?.answer === 'string'
                        && turn.question.length <= config.messageChars && turn.answer.length <= config.answerChars
                    ),
                };
            }
        } catch {
            // A sessão continua em memória se o navegador bloquear o armazenamento.
        }
        return { open: false, turns: [] };
    }

    function persist() {
        try {
            sessionStorage.setItem(storageKey, JSON.stringify({ open, turns }));
        } catch {
            // sessionStorage pode estar indisponível.
        }
    }

    function syncViewport() {
        if (open) {
            shell.style.setProperty('--ga-viewport', `${window.visualViewport?.height ?? window.innerHeight}px`);
        }
    }

    function setOpen(value, focus = true) {
        if (open === value) return;
        if (value) pageScroll = window.scrollY;
        else if (!compact.matches) pageScroll = content.scrollTop;
        open = value;
        if (!value && focus) toggle.focus({ preventScroll: true });
        syncViewport();
        shell.classList.toggle('is-assistant-open', value);
        panel.inert = !value;
        toggle.setAttribute('aria-expanded', String(value));
        if (value) {
            if (!compact.matches) content.scrollTop = pageScroll;
            if (focus) close.focus({ preventScroll: true });
            scrollToLatest();
        } else {
            window.scrollTo(0, pageScroll);
        }
        persist();
    }

    function appendInline(target, text) {
        const pattern = /\*\*([^*\n]+)\*\*|\[\[([a-z]+)\]\]/g;
        let from = 0;
        for (const match of text.matchAll(pattern)) {
            target.append(document.createTextNode(text.slice(from, match.index)));
            if (match[1]) {
                const bold = document.createElement('strong');
                bold.textContent = match[1];
                target.append(bold);
            } else if (Object.hasOwn(config.links, match[2])) {
                const link = document.createElement('a');
                link.href = config.links[match[2]].href;
                link.textContent = config.links[match[2]].title;
                target.append(link);
            } else {
                target.append(document.createTextNode(match[0]));
            }
            from = match.index + match[0].length;
        }
        target.append(document.createTextNode(text.slice(from)));
    }

    function renderAnswer(target, text) {
        target.replaceChildren();
        let block = null;
        for (const line of text.split(/\r?\n/)) {
            if (!line.trim()) {
                block = null;
                continue;
            }
            const ordered = line.match(/^\s*(\d+)\.\s+(.*)$/);
            const unordered = line.match(/^\s*[-*]\s+(.*)$/);
            const kind = ordered ? 'ol' : unordered ? 'ul' : 'p';
            if (block?.localName !== kind) {
                block = document.createElement(kind);
                if (ordered) block.start = Number(ordered[1]);
                target.append(block);
            }
            if (kind === 'p') {
                if (block.hasChildNodes()) block.append(document.createElement('br'));
                appendInline(block, line);
            } else {
                const item = document.createElement('li');
                appendInline(item, ordered ? ordered[2] : unordered[1]);
                block.append(item);
            }
        }
    }

    function addMessage(author, text, formatted = false) {
        const item = document.createElement('li');
        item.className = 'ga-message' + (author === 'Você' ? ' ga-user' : '');
        const label = document.createElement('span');
        label.textContent = author;
        const body = document.createElement('div');
        if (formatted) renderAnswer(body, text);
        else body.textContent = text;
        item.append(label, body);
        log.append(item);
        return body;
    }

    function showTurns() {
        log.replaceChildren();
        welcome.hidden = turns.length > 0;
        for (const turn of turns) {
            addMessage('Você', turn.question);
            addMessage('Assistente Glace', turn.answer, true);
        }
    }

    function scrollToLatest() {
        scroll.scrollTop = scroll.scrollHeight;
    }

    function atLatest() {
        return scroll.scrollHeight - scroll.clientHeight - scroll.scrollTop < 64;
    }

    function compose() {
        send.disabled = Boolean(active || config.unavailable || !input.value.trim());
        byId('ga-count').textContent = `${input.value.length}/${config.messageChars}`;
        input.style.height = 'auto';
        input.style.height = `${input.scrollHeight}px`;
    }

    function clearFeedback() {
        clearInterval(retryTimer);
        feedback.hidden = true;
        failed = null;
    }

    function showError(task, error) {
        const noRetry = ['private', 'session', 'invalid', 'too_large', 'duplicate', 'disabled',
            'missing_key', 'free_tier', 'model', 'authentication'].includes(error.code);
        feedback.hidden = false;
        byId('ga-error').textContent = error.message;
        announcement.textContent = error.message;
        retry.hidden = noRetry;
        if (!noRetry) {
            failed = {
                question: task.question,
                id: error.ambiguous ? task.id : null,
                available: Date.now() + (error.retry_after || 0) * 1000,
            };
            const updateRetry = () => {
                retry.disabled = Date.now() < failed.available;
                if (!retry.disabled) clearInterval(retryTimer);
            };
            retryTimer = setInterval(updateRetry, 1000);
            updateRetry();
        }
        scrollToLatest();
    }

    function requestId() {
        if (crypto.randomUUID) return crypto.randomUUID();
        const bytes = crypto.getRandomValues(new Uint8Array(16));
        bytes[6] = (bytes[6] & 15) | 64;
        bytes[8] = (bytes[8] & 63) | 128;
        const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('');
        return hex.replace(/^(........)(....)(....)(....)(............)$/, '$1-$2-$3-$4-$5');
    }

    function boundedHistory() {
        const history = [];
        let remaining = config.historyChars;
        for (const turn of turns.slice().reverse()) {
            if (!turn.forward || history.length === config.historyTurns) continue;
            remaining -= turn.question.length;
            if (remaining < 1) break;
            const answer = turn.answer.slice(0, remaining);
            remaining -= answer.length;
            history.unshift({ question: turn.question, answer });
        }
        return history;
    }

    async function readEvents(response, onDelta) {
        if (!response.ok || !response.headers.get('content-type')?.includes('application/x-ndjson')) {
            const event = await response.json();
            if (event.type === 'error' || event.type === 'reply') return event;
            throw new Error('Resposta inesperada');
        }
        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = '';
        let answer = '';
        try {
            while (true) {
                const chunk = await reader.read();
                if (chunk.done) throw new Error('Resposta incompleta');
                buffer += decoder.decode(chunk.value, { stream: true });
                const lines = buffer.split('\n');
                buffer = lines.pop();
                for (const line of lines) {
                    const event = JSON.parse(line);
                    if (event.type === 'error') return event;
                    if (event.type === 'delta') {
                        answer += event.text;
                        onDelta(answer);
                    } else if (event.type === 'done' && answer.trim()) {
                        return { type: 'reply', text: answer, remember: event.remember, forward: true };
                    }
                }
            }
        } finally {
            reader.cancel().catch(() => {});
        }
    }

    async function submit(question, id = null) {
        question = question.trim();
        if (active || config.unavailable || !question || question.length > config.messageChars) return;
        const task = { question, id: id || requestId(), controller: new AbortController() };
        active = task;
        clearFeedback();
        showTurns();
        welcome.hidden = true;
        const visibleQuestion = addMessage('Você', question);
        pending.textContent = 'Preparando resposta…';
        pending.hidden = false;
        announcement.textContent = pending.textContent;
        input.value = '';
        compose();
        scrollToLatest();

        const timeout = setTimeout(() => task.controller.abort(), config.timeout * 1000);
        try {
            const response = await fetch(config.url, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', 'X-Glace-Assistant': config.csrf },
                body: JSON.stringify({ message: question, module: config.module, history: boundedHistory(), request_id: task.id }),
                signal: task.controller.signal,
            });
            const event = await readEvents(response, text => {
                if (active !== task) return;
                const follow = atLatest();
                if (!draftReply) {
                    pending.textContent = 'Recebendo resposta…';
                    draftReply = addMessage('Assistente Glace', '');
                    draftReply.className = 'ga-draft';
                }
                draftReply.textContent = text;
                if (follow) scrollToLatest();
            });
            if (active !== task) return;
            if (event.type === 'error') {
                draftReply?.closest('li').remove();
                if (event.code === 'private') {
                    visibleQuestion.closest('li').remove();
                    welcome.hidden = turns.length > 0;
                }
                showError(task, event);
                return;
            }
            const follow = atLatest();
            const reply = draftReply || addMessage('Assistente Glace', '');
            reply.classList.remove('ga-draft');
            renderAnswer(reply, event.text);
            announcement.textContent = 'Assistente Glace. ' + reply.innerText;
            if (event.remember) {
                turns = [...turns, { question, answer: event.text, forward: Boolean(event.forward) }].slice(-maxSavedTurns);
                persist();
            }
            if (follow) scrollToLatest();
        } catch (error) {
            if (active !== task) return;
            draftReply?.closest('li').remove();
            showError(task, {
                message: error.name === 'AbortError'
                    ? 'O Assistente Glace demorou para responder. Tente novamente.'
                    : 'A conexão com o Assistente Glace foi interrompida. Tente novamente.',
                ambiguous: true,
            });
        } finally {
            clearTimeout(timeout);
            if (active === task) {
                active = null;
                draftReply = null;
                pending.hidden = true;
                compose();
            }
        }
    }

    toggle.addEventListener('click', () => setOpen(!open));
    close.addEventListener('click', () => setOpen(false));
    panel.addEventListener('keydown', event => {
        if (event.key === 'Escape' && !event.isComposing) setOpen(false);
    });
    toggle.addEventListener('keydown', event => {
        if (event.key === 'Escape' && open) setOpen(false);
    });
    newChat.addEventListener('click', () => {
        active?.controller.abort();
        active = null;
        draftReply = null;
        turns = [];
        input.value = '';
        pending.hidden = true;
        clearFeedback();
        showTurns();
        compose();
        persist();
        announcement.textContent = 'Nova conversa iniciada.';
    });
    retry.addEventListener('click', () => {
        if (failed && !retry.disabled) {
            input.focus({ preventScroll: true });
            submit(failed.question, failed.id);
        }
    });
    for (const button of welcome.querySelectorAll('button')) {
        button.addEventListener('click', () => {
            input.focus({ preventScroll: true });
            submit(button.querySelector('span').textContent);
        });
    }
    input.addEventListener('input', compose);
    input.addEventListener('keydown', event => {
        if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
            event.preventDefault();
            if (!send.disabled) form.requestSubmit();
        }
    });
    form.addEventListener('submit', event => {
        event.preventDefault();
        submit(input.value);
    });
    compact.addEventListener('change', event => {
        if (open && event.matches && content.contains(document.activeElement)) close.focus();
    });
    window.addEventListener('resize', syncViewport);
    window.visualViewport?.addEventListener('resize', syncViewport);
    showTurns();
    if (initial.open) setOpen(true, false);
    compose();
})();
