"""Calls to the AI providers DocCraft AI supports, over plain HTTPS.

Plain ``requests`` calls (shipped with every Odoo version) rather than the
providers' Python libraries: nothing for the customer to install, and the same
code on Odoo 14 to 20 whatever their Python version.

Every provider takes the same arguments and returns the same result::

    complete(api_key, model, instructions, request, schema, timeout, base_url, files)
      -> {"data": <dict parsed from the JSON answer>,
          "input_tokens": int, "output_tokens": int}

``files`` is a list of ``{"name", "mimetype", "data"}`` (data in base64): the
PDF or the pictures of the document to read. The providers read PDFs and
pictures themselves, so no OCR engine is needed on the server.

Errors raise :class:`AIError` with a message a user can act on.
"""

import json
import time

import requests

TIMEOUT = 180
MAX_OUTPUT_TOKENS = 16000


class AIError(Exception):
    """A request to the AI provider failed; ``str(error)`` explains why."""


# ----------------------------------------------------------------------
# Shared HTTP handling
# ----------------------------------------------------------------------
def _post(url, headers, body, timeout, provider):
    """POST JSON and return the decoded answer; one retry when the provider is busy."""
    for attempt in (1, 2):
        try:
            response = requests.post(url, headers=headers, json=body, timeout=timeout)
        except requests.Timeout as exc:
            raise AIError(f"{provider} did not answer within {timeout} seconds.") from exc
        except requests.RequestException as exc:
            raise AIError(f"{provider} could not be reached: {exc.__class__.__name__}.") from exc
        # rate limit or a busy provider: one more try after a short pause
        if response.status_code in (429, 500, 502, 503, 504, 529) and attempt == 1:
            try:
                wait = float(response.headers.get("retry-after") or 3)
            except ValueError:
                wait = 3
            time.sleep(min(10.0, max(1.0, wait)))
            continue
        break
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if response.status_code in (401, 403):
        raise AIError(f"{provider} refused the API key. Check it in DocCraft AI › Configuration › Settings.")
    if response.status_code == 404:
        raise AIError(f"{provider} does not know this model. Check the model name in the settings.")
    if response.status_code == 413:
        raise AIError(f"{provider} refused the file: it is too large.")
    if response.status_code == 429:
        raise AIError(f"{provider} is limiting requests for this key. Try again in a minute.")
    if response.status_code >= 500:
        raise AIError(f"{provider} is busy or unavailable ({response.status_code}). Try again later.")
    if response.status_code != 200:
        raise AIError(f"{provider} rejected the request: {_api_message(payload) or response.status_code}")
    return payload


def _url(url, base_url):
    """``url`` on another host (a company proxy or gateway) when one is set."""
    if not base_url:
        return url
    path = url.split("/", 3)[3]
    return base_url.rstrip("/") + "/" + path


def _api_message(payload):
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict):
        return str(error.get("message") or "")[:300]
    return ""


def _parse_json(text, provider):
    try:
        data = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise AIError(f"{provider} returned an answer that is not valid JSON.") from exc
    if not isinstance(data, dict):
        raise AIError(f"{provider} returned an answer of the wrong shape.")
    return data


def _is_pdf(file):
    return file["mimetype"] == "application/pdf"


# ----------------------------------------------------------------------
# Claude (Anthropic Messages API)
# ----------------------------------------------------------------------
ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2026-10-21"


def complete_anthropic(api_key, model, instructions, request, schema, timeout=TIMEOUT, base_url=None, files=None):
    headers = {
        "content-type": "application/json",
        "x-api-key": api_key,
        "anthropic-version": ANTHROPIC_VERSION,
    }
    content = []
    for file in files or []:
        content.append({
            "type": "document" if _is_pdf(file) else "image",
            "source": {"type": "base64", "media_type": file["mimetype"], "data": file["data"]},
        })
    content.append({"type": "text", "text": request})
    body = {
        "model": model,
        "max_tokens": MAX_OUTPUT_TOKENS,
        "system": instructions,
        "messages": [{"role": "user", "content": content}],
        "output_config": {"format": {"type": "json_schema", "schema": schema}},
    }
    payload = _post(_url(ANTHROPIC_URL, base_url), headers, body, timeout, "Claude")
    stop = payload.get("stop_reason")
    if stop == "refusal":
        raise AIError("Claude declined to read this document.")
    if stop == "max_tokens":
        raise AIError("Claude's answer was too long: the document has too many lines.")
    text = "".join(
        block.get("text", "") for block in payload.get("content") or [] if block.get("type") == "text"
    )
    usage = payload.get("usage") or {}
    return {
        "data": _parse_json(text, "Claude"),
        "input_tokens": int(usage.get("input_tokens") or 0),
        "output_tokens": int(usage.get("output_tokens") or 0),
    }


# ----------------------------------------------------------------------
# ChatGPT (OpenAI Responses API)
# ----------------------------------------------------------------------
OPENAI_URL = "https://api.openai.com/v1/responses"


def complete_openai(api_key, model, instructions, request, schema, timeout=TIMEOUT, base_url=None, files=None):
    headers = {"content-type": "application/json", "authorization": f"Bearer {api_key}"}
    content = []
    for file in files or []:
        data_url = f"data:{file['mimetype']};base64,{file['data']}"
        if _is_pdf(file):
            content.append({"type": "input_file", "filename": file.get("name") or "document.pdf", "file_data": data_url})
        else:
            content.append({"type": "input_image", "image_url": data_url})
    content.append({"type": "input_text", "text": request})
    body = {
        "model": model,
        "instructions": instructions,
        "input": [{"role": "user", "content": content}],
        "max_output_tokens": MAX_OUTPUT_TOKENS,
        "text": {
            "format": {"type": "json_schema", "name": "doccraft_answer", "schema": schema, "strict": True}
        },
    }
    payload = _post(_url(OPENAI_URL, base_url), headers, body, timeout, "ChatGPT")
    if payload.get("status") == "incomplete":
        reason = (payload.get("incomplete_details") or {}).get("reason") or "unknown"
        raise AIError(f"ChatGPT did not finish its answer ({reason}).")
    texts = []
    for item in payload.get("output") or []:
        if item.get("type") != "message":
            continue
        for part in item.get("content") or []:
            if part.get("type") == "refusal":
                raise AIError("ChatGPT declined to read this document.")
            if part.get("type") == "output_text":
                texts.append(part.get("text") or "")
    usage = payload.get("usage") or {}
    return {
        "data": _parse_json("".join(texts), "ChatGPT"),
        "input_tokens": int(usage.get("input_tokens") or 0),
        "output_tokens": int(usage.get("output_tokens") or 0),
    }


# ----------------------------------------------------------------------
# Gemini (Google Gemini API)
# ----------------------------------------------------------------------
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
GEMINI_DONE = ("STOP", "FINISH_REASON_UNSPECIFIED", None)


def complete_gemini(api_key, model, instructions, request, schema, timeout=TIMEOUT, base_url=None, files=None):
    model = model[len("models/"):] if model.startswith("models/") else model
    headers = {"content-type": "application/json", "x-goog-api-key": api_key}
    parts = [{"inlineData": {"mimeType": file["mimetype"], "data": file["data"]}} for file in files or []]
    parts.append({"text": request})
    body = {
        "systemInstruction": {"parts": [{"text": instructions}]},
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "responseJsonSchema": schema,
            "maxOutputTokens": MAX_OUTPUT_TOKENS,
            "temperature": 0,
        },
    }
    payload = _post(_url(GEMINI_URL.format(model=model), base_url), headers, body, timeout, "Gemini")
    blocked = (payload.get("promptFeedback") or {}).get("blockReason")
    if blocked:
        raise AIError(f"Gemini declined to read this document ({blocked}).")
    candidates = payload.get("candidates") or []
    if not candidates:
        raise AIError("Gemini returned no answer.")
    finish = candidates[0].get("finishReason")
    if finish == "MAX_TOKENS":
        raise AIError("Gemini's answer was too long: the document has too many lines.")
    if finish not in GEMINI_DONE:
        raise AIError(f"Gemini stopped before finishing its answer ({finish}).")
    answer = (candidates[0].get("content") or {}).get("parts") or []
    usage = payload.get("usageMetadata") or {}
    return {
        "data": _parse_json("".join(part.get("text", "") for part in answer), "Gemini"),
        "input_tokens": int(usage.get("promptTokenCount") or 0),
        "output_tokens": int(usage.get("candidatesTokenCount") or 0),
    }


PROVIDERS = {
    "anthropic": complete_anthropic,
    "openai": complete_openai,
    "gemini": complete_gemini,
}

#: Default model per provider, used when the settings leave the model empty.
#: ChatGPT has none: the administrator enters a model their account offers.
DEFAULT_MODELS = {"anthropic": "claude-opus-5-5", "openai": "", "gemini": "gemini-2.5-flash"}
