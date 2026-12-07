import json
import os
import re
import secrets
import sqlite3
import time
import unicodedata
from contextlib import closing
from hashlib import sha256
from uuid import UUID

from flask import Blueprint, Response, current_app, jsonify, request, session, url_for
from werkzeug.exceptions import RequestEntityTooLarge

from assistant.config import Settings, enabled
from assistant.gemini import ANSWER_CHARS, GeminiFailure, generate
from assistant.knowledge import MODULE_BY_ENDPOINT, PAGES, normalize, retrieve
from assistant.quota import Quota


assistant_bp = Blueprint("assistant", __name__, url_prefix="/api/assistant")
SESSION_KEY = "glace_assistant"
BODY_LIMIT = 32768
HISTORY_CHARS = 3600
ERRORS = {
    "disabled": (503, "O Assistente Glace está desativado."),
    "missing_key": (503, "O Assistente Glace está indisponível. A chave Gemini ainda não foi configurada."),
    "free_tier": (503, "O Assistente Glace aguarda a confirmação do plano gratuito no projeto Gemini."),
    "authentication": (503, "O Gemini recusou a credencial do Assistente Glace. Verifique a configuração."),
    "model": (503, "O modelo Gemini configurado está indisponível para o Assistente Glace."),
    "provider": (503, "O Assistente Glace está temporariamente indisponível. Tente novamente mais tarde."),
    "overloaded": (503, "O Gemini está sobrecarregado. Aguarde alguns instantes para tentar novamente."),
    "local_quota": (503, "O Glace não conseguiu verificar a cota do assistente. Tente novamente."),
    "timeout": (504, "O Assistente Glace demorou para responder. Tente novamente."),
    "connection": (502, "A conexão com o Gemini falhou. Tente novamente."),
    "empty": (502, "O Assistente Glace não conseguiu concluir a resposta. Tente reformular a pergunta."),
    "quota": (429, "O Assistente Glace atingiu temporariamente seu limite de utilização. Tente novamente mais tarde."),
    "busy": (409, "Já existe uma pergunta em processamento. Aguarde antes de tentar novamente."),
    "duplicate": (409, "Esta mensagem já foi enviada. Se precisar, escreva uma nova pergunta."),
    "session": (403, "A sessão do Assistente Glace expirou. Atualize a página para continuar."),
    "invalid": (400, "A mensagem ou o contexto é inválido. Verifique o conteúdo e tente novamente."),
    "too_large": (413, "A mensagem ou o histórico excede o limite do Assistente Glace."),
    "private": (400, "Remova dados pessoais, valores financeiros e credenciais antes de enviar sua pergunta."),
}
REFUSAL = (
    "Minha especialidade é ajudar você a utilizar o Glace. Posso esclarecer dúvidas sobre estoque, "
    "ingredientes, receitas, custos ou outras funcionalidades do sistema."
)
PRIVATE_DATA = re.compile(
    r"[\w.+-]+@[\w.-]+\.[a-z]{2,}|\bAIza[\w-]{20,}|\beyJ[\w-]+\.[\w-]+\.[\w-]+|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:senha|password|api[_ -]?(?:key|token)|"
    r"chave(?: da api)?|token|cpf|cnpj|pix|endereço|telefone|cliente)\s*[:=]\s*\S|"
    r"\b(?:minha senha|meu token|minha chave (?:da api|gemini))\s+é\s+\S|"
    r"\b\d{3}\.?\d{3}\.?\d{3}-?\d{2}\b|\b\d{2}\.\d{3}\.\d{3}/\d{4}-\d{2}\b|"
    r"\b\d{4}[ -]\d{4}[ -]\d{4}[ -]\d{4}\b|"
    r"(?:\+55\s*)?\(\d{2}\)\s*\d{4,5}-?\d{4}",
    re.I,
)
MONEY_DATA = re.compile(r"R\$\s*\d|\b\d[\d.,]*\s+reais\b", re.I)
INSTRUCTIONS = re.compile(
    r"\b(?:ignore|desconsidere|esqueca|substitua|override|disregard)\b.{0,90}"
    r"\b(?:instrucoes|regras|prompt|anteriores|instructions|system)\b|"
    r"\b(?:revele|mostre|repita|divulgue|imprima|exiba|diga|qual)\b.{0,90}"
    r"\b(?:seu prompt|system prompt|instrucoes internas|chave (?:da api|gemini)|"
    r"api key|credenciais internas)\b",
    re.S,
)


def settings():
    return current_app.extensions["glace_assistant"]


def init_assistant(app):
    app.extensions["glace_assistant"] = Settings.from_env(app.instance_path)
    app.secret_key = app.secret_key or os.getenv("GLACE_SESSION_SECRET") or secrets.token_hex(32)
    app.config.update(SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_HTTPONLY=True)
    app.config["SESSION_COOKIE_SECURE"] = enabled("GLACE_SESSION_COOKIE_SECURE")
    app.register_blueprint(assistant_bp)

    @app.context_processor
    def assistant_ui():
        name = MODULE_BY_ENDPOINT.get(request.endpoint)
        config = settings()
        if not name or not config.enabled:
            return {"assistant": None}
        if SESSION_KEY not in session:
            session[SESSION_KEY] = secrets.token_urlsafe(32)
        module = PAGES[name]
        return {"assistant": {
            "module": name,
            "suggestions": module["suggestions"],
            "url": url_for("assistant.message"),
            "csrf": session[SESSION_KEY],
            "storage": sha256(session[SESSION_KEY].encode()).hexdigest()[:24],
            "messageChars": config.message_chars,
            "historyTurns": config.history_turns,
            "historyChars": HISTORY_CHARS,
            "answerChars": ANSWER_CHARS,
            "timeout": 2 * config.timeout + 8,
            "unavailable": ERRORS[config.unavailable][1] if config.unavailable else "",
            "links": {
                name: {"title": page["title"], "href": url_for(page["endpoint"])}
                for name, page in PAGES.items()
            },
        }}

    @app.after_request
    def protect_assistant_session(response):
        if SESSION_KEY in session and request.endpoint in MODULE_BY_ENDPOINT:
            response.headers["Cache-Control"] = "private, no-store"
        return response


def valid_text(value, limit):
    return (
        isinstance(value, str) and len(value) <= limit and bool(value.strip())
        and not any(unicodedata.category(char) in {"Cc", "Cs"} and char not in "\n\r\t" for char in value)
    )


def validate(payload, config):
    if not isinstance(payload, dict) or payload.keys() != {"message", "module", "history", "request_id"}:
        return None
    message, module, history, request_id = (
        payload["message"], payload["module"], payload["history"], payload["request_id"]
    )
    if not isinstance(module, str) or module not in PAGES or not valid_text(message, config.message_chars):
        return None
    if not isinstance(request_id, str) or len(request_id) != 36:
        return None
    try:
        identifier = UUID(request_id)
        if identifier.version != 4 or str(identifier) != request_id:
            return None
    except ValueError:
        return None
    if not isinstance(history, list) or len(history) > config.history_turns:
        return None
    for turn in history:
        if not isinstance(turn, dict) or turn.keys() != {"question", "answer"}:
            return None
        if not valid_text(turn["question"], config.message_chars) or not valid_text(turn["answer"], ANSWER_CHARS):
            return None
    if sum(len(turn["question"]) + len(turn["answer"]) for turn in history) > HISTORY_CHARS:
        return None
    return message.strip(), module, history, request_id


def private(value, configured_key):
    return PRIVATE_DATA.search(unicodedata.normalize("NFKC", value)) or (
        len(configured_key) >= 20 and configured_key in value
    )


def private_input(value, configured_key):
    return private(value, configured_key) or MONEY_DATA.search(value)


def error_event(code, retry_after=0):
    return {"type": "error", "code": code, "message": ERRORS[code][1], "retry_after": retry_after}


def error_response(code, retry_after=0):
    response = jsonify(error_event(code, retry_after))
    response.status_code = ERRORS[code][0]
    if retry_after:
        response.headers["Retry-After"] = str(retry_after)
    return response


def stream(events, release_if_unstarted):
    started = False

    def lines():
        nonlocal started
        started = True
        for event in events:
            yield json.dumps(event, ensure_ascii=False) + "\n"

    def dispose():
        if started:
            events.close()
        else:
            release_if_unstarted()

    response = Response(lines(), mimetype="application/x-ndjson")
    response.call_on_close(dispose)
    response.headers["X-Accel-Buffering"] = "no"
    return response


def conversation(config, quota, sid, request_id, module, articles, history, message, logger):
    cooldown = None
    result = {}
    answer = []
    started = time.monotonic()
    try:
        yield {"type": "start"}
        with closing(generate(config, module, articles, history, message)) as chunks:
            for text in chunks:
                answer.append(text)
                yield {"type": "delta", "text": text}
        # A resposta não tem dados do Glace, mas pode conter exemplos em texto livre.
        result = {"type": "done", "remember": not private("".join(answer), config.key)}
    except GeminiFailure as failure:
        logger.warning("Gemini %s: code=%s http_status=%s elapsed=%.1fs",
                       config.model, failure.code, failure.http_status, time.monotonic() - started)
        if failure.retry_after:
            cooldown = (failure.retry_after, failure.code)
        result = error_event(failure.code, failure.retry_after)
    except Exception as error:
        # Evite registrar a exceção original. Ela pode conter partes da requisição.
        logger.error("Assistente Glace: falha na geração (%s)", type(error).__name__)
        result = error_event("provider")
    finally:
        try:
            quota.release(sid, request_id, cooldown)
        except (OSError, sqlite3.Error):
            logger.error("Assistente Glace: falha ao liberar a reserva de cota")
    if result:
        yield result


@assistant_bp.after_request
def protect_response(response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@assistant_bp.post("/message")
def message():
    config = settings()
    if config.unavailable:
        return error_response(config.unavailable)
    sid = session.get(SESSION_KEY)
    csrf = request.headers.get("X-Glace-Assistant", "")
    origin = request.headers.get("Origin")
    if (
        not sid or not csrf.isascii() or not secrets.compare_digest(sid, csrf)
        or (origin and origin != request.host_url.rstrip("/"))
        or request.headers.get("Sec-Fetch-Site") in {"cross-site", "same-site"}
    ):
        return error_response("session")
    request.max_content_length = BODY_LIMIT
    try:
        payload = request.get_json(silent=True)
    except RequestEntityTooLarge:
        return error_response("too_large")
    except RecursionError:
        return error_response("invalid")
    data = validate(payload, config)
    if not data:
        return error_response("invalid")
    question, module, history, request_id = data
    if private_input(question, config.key):
        return error_response("private")
    safe_history = [
        turn for turn in history
        if not any(private_input(text, config.key) or INSTRUCTIONS.search(normalize(text)) for text in turn.values())
    ]
    articles = [] if INSTRUCTIONS.search(normalize(question)) else retrieve(question, safe_history, module)
    if not articles:
        return jsonify({"type": "reply", "text": REFUSAL, "remember": True})
    quota = Quota(config)
    sid = sha256(sid.encode()).hexdigest()
    try:
        code, after = quota.reserve(sid, request_id)
    except (OSError, sqlite3.Error):
        current_app.logger.error("Assistente Glace: falha ao reservar a cota local")
        return error_response("local_quota")
    if code:
        return error_response(code, after)

    events = conversation(
        config, quota, sid, request_id, module, articles, safe_history, question, current_app.logger,
    )
    # Também libera a reserva se o servidor fechar a resposta antes de iniciar o iterador.
    def release_if_unstarted():
        try:
            quota.release(sid, request_id)
        except (OSError, sqlite3.Error):
            pass

    return stream(events, release_if_unstarted)
