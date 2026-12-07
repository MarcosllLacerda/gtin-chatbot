import json
import math
import re
import time
from contextlib import closing
from email.utils import parsedate_to_datetime

import httpx2
from google import genai
from google.genai import errors, types

from .knowledge import PAGES
from .prompt import SYSTEM_PROMPT
from .quota import pacific_reset


ANSWER_CHARS = 5000
MAX_CONTEXT_CHARS = 3600


class GeminiFailure(Exception):
    def __init__(self, code, retry_after=0, http_status=None):
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after
        self.http_status = http_status


def retry_information(error, now):
    headers = getattr(error.response, "headers", {})
    header = headers.get("Retry-After", "")
    delay = 0
    if header.isdecimal():
        delay = int(header)
    elif header:
        try:
            delay = parsedate_to_datetime(header).timestamp() - now
        except (ValueError, OverflowError):
            pass
    payload = error.details if isinstance(error.details, dict) else {}
    nested = payload.get("error")
    if isinstance(nested, dict):
        payload = nested
    for detail in payload.get("details") or []:
        if not isinstance(detail, dict):
            continue
        if detail.get("@type", "").endswith("RetryInfo"):
            seconds = str(detail.get("retryDelay", ""))
            if re.fullmatch(r"\d+(?:\.\d+)?s", seconds):
                delay = max(delay, float(seconds[:-1]))
        if detail.get("@type", "").endswith("QuotaFailure"):
            for violation in detail.get("violations") or []:
                quota = f"{violation.get('quotaId', '')} {violation.get('quotaMetric', '')}"
                if re.search(r"per.?day|\bdaily\b", quota, re.I):
                    delay = max(delay, pacific_reset(now) - now)
    return max(0, math.ceil(delay))


def provider_failure(error):
    if error.code == 503:
        return GeminiFailure("overloaded", max(10, retry_information(error, time.time())), error.code)
    if error.code == 429:
        return GeminiFailure("quota", max(60, retry_information(error, time.time())), error.code)
    if error.code in {401, 403} or (
        error.code == 400 and "API_KEY_INVALID" in str(error.details)
    ):
        return GeminiFailure("authentication", http_status=error.code)
    if error.code in {400, 404}:
        return GeminiFailure("model", http_status=error.code)
    if error.code in {408, 504}:
        return GeminiFailure("timeout", http_status=error.code)
    return GeminiFailure("provider", retry_information(error, time.time()), error.code)


def generate(settings, module, articles, history, message):
    documents = "\n\n".join(
        f"{article['title']}"
        + (f" (página [[{name}]])" if name in PAGES else "")
        + f"\n{article['text']}" for name, article in articles
    )[:MAX_CONTEXT_CHARS]
    instruction = (
        f"{SYSTEM_PROMPT}\n\nMódulo atual: {PAGES[module]['title']} ([[{module}]])."
        f"\nDocumentação oficial recuperada:\n{documents}"
    )
    content = json.dumps({"historico": history, "pergunta": message}, ensure_ascii=False)
    options = types.HttpOptions(
        base_url="https://generativelanguage.googleapis.com/",
        api_version="v1beta",
        timeout=settings.timeout * 1000,
        retry_options=types.HttpRetryOptions(attempts=1),
        client_args={"follow_redirects": False},
    )
    config = types.GenerateContentConfig(
        system_instruction=instruction,
        max_output_tokens=settings.output_tokens,
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        thinking_config=types.ThinkingConfig(
            thinking_level=(
                types.ThinkingLevel.MINIMAL if settings.model == "gemini-3.1-flash-lite"
                else types.ThinkingLevel.LOW
            ),
        ),
    )
    expires = time.monotonic() + settings.timeout
    remaining = ANSWER_CHARS
    try:
        with genai.Client(vertexai=False, api_key=settings.key, http_options=options) as client:
            with closing(client.models.generate_content_stream(
                model=settings.model, contents=content, config=config,
            )) as chunks:
                for chunk in chunks:
                    if time.monotonic() >= expires:
                        raise GeminiFailure("timeout")
                    if chunk.text:
                        text = chunk.text[:remaining]
                        remaining -= len(text)
                        yield text
                        if not remaining:
                            break
    except errors.APIError as error:
        raise provider_failure(error) from None
    except (TimeoutError, httpx2.TimeoutException):
        raise GeminiFailure("timeout") from None
    except httpx2.RequestError:
        raise GeminiFailure("connection") from None
    if remaining == ANSWER_CHARS:
        raise GeminiFailure("empty")
