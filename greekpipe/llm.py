"""OpenRouter chat client: the only module that talks to the LLM API."""
from __future__ import annotations

import base64
import json
import re
import time
from pathlib import Path

import httpx

REFERER = "https://github.com/risedphantom/greek"
TITLE = "greek-course-companion"
_BAD_ESCAPE = re.compile(r'\\\\|\\(?!["/bfnrtu])')  # keep "\\\\" pairs, double lone ones
AUTH_CODES = (401, 402, 403, 404)  # 404: model retired on OpenRouter


class LLMError(Exception):
    pass


class LLMTransient(LLMError):
    """Rate limit, 5xx, timeout or transport failure that persisted past all retries."""


class LLMAuthError(LLMError):
    """Bad key or no credits: systemic, callers should abort the run."""


class LLMBadOutput(LLMError):
    """The API replied, but not with a usable JSON object."""


def image_part(path: Path) -> dict:
    data = base64.b64encode(Path(path).read_bytes()).decode()
    return {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{data}"}}


def text_part(s: str) -> dict:
    return {"type": "text", "text": s}


def _strip_fences(content: str) -> str:
    text = content.strip()
    if text.startswith("```"):
        lines = text.splitlines()[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text


def _retry_after(resp: httpx.Response) -> int:
    try:
        return int(resp.headers.get("Retry-After", 0))
    except ValueError:
        return 0


class LLMClient:
    def __init__(
        self,
        api_key: str,
        base_url: str = "https://openrouter.ai/api/v1",
        http: httpx.Client | None = None,
        max_retries: int = 4,
        sleep=time.sleep,
    ):
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.http = http or httpx.Client(timeout=120)
        self.max_retries = max_retries
        self.sleep = sleep
        self.last_cost = 0.0
        self.last_usage: dict = {}

    def chat_json(self, model: str, system: str, user_parts: list[dict], schema_name: str) -> dict:
        body = {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user_parts},
            ],
            "response_format": {"type": "json_object"},
        }
        data = self._post_with_retry(body, schema_name)
        usage = data.get("usage") or {}
        self.last_usage = usage
        self.last_cost += float(usage.get("cost") or 0.0)
        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as e:
            raise LLMBadOutput(f"{schema_name}: malformed reply ({e!r})") from e
        if not isinstance(content, str):
            raise LLMBadOutput(f"{schema_name}: empty or non-text content")
        text = _strip_fences(content)
        try:
            parsed = _loads_concatenated(text)
        except json.JSONDecodeError as e:
            try:
                # Models sometimes write stray backslashes (\( … \), \ος) inside strings.
                parsed = _loads_concatenated(_BAD_ESCAPE.sub(lambda m: "\\\\", text))
            except json.JSONDecodeError:
                raise LLMBadOutput(f"{schema_name}: reply is not valid JSON ({e})") from e
        if not isinstance(parsed, dict):
            raise LLMBadOutput(f"{schema_name}: reply is not a JSON object")
        return parsed

    def _post_with_retry(self, body: dict, schema_name: str) -> dict:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": REFERER,
            "X-Title": TITLE,
        }
        reason = ""
        for attempt in range(self.max_retries + 1):
            retry_after = 0
            try:
                resp = self.http.post(f"{self.base_url}/chat/completions", headers=headers, json=body)
            except (httpx.TimeoutException, httpx.TransportError) as e:
                reason = f"{type(e).__name__}: {e}"
            else:
                if resp.status_code in AUTH_CODES:
                    raise LLMAuthError(f"{schema_name}: HTTP {resp.status_code}: {resp.text[:200]}")
                if resp.status_code in (408, 425, 429) or resp.status_code >= 500:
                    reason = f"HTTP {resp.status_code}"
                    retry_after = _retry_after(resp)
                elif resp.status_code >= 400:
                    raise LLMBadOutput(f"{schema_name}: HTTP {resp.status_code}: {resp.text[:200]}")
                else:
                    try:
                        data = resp.json()
                    except ValueError:
                        data = None
                    if not isinstance(data, dict):
                        reason = "200 with non-JSON-object body"
                    else:
                        err = data.get("error")
                        if not err:
                            return data
                        if not isinstance(err, dict):
                            raise LLMBadOutput(f"{schema_name}: API error: {err!r}")
                        code = err.get("code")
                        if code in AUTH_CODES:
                            raise LLMAuthError(f"{schema_name}: API error {code}: {err.get('message')}")
                        if not (isinstance(code, int) and (code in (408, 425, 429) or code >= 500)):
                            raise LLMBadOutput(f"{schema_name}: API error {code}: {err.get('message')}")
                        reason = f"API error {code}"
            if attempt < self.max_retries:
                self.sleep(max(2 ** (attempt + 1), retry_after))
        raise LLMTransient(f"{schema_name}: gave up after {self.max_retries + 1} attempts ({reason})")


def _loads_concatenated(text: str):
    """Parse a reply; models sometimes emit several JSON objects back to back
    (e.g. a lexicon batch split into two {"entries": [...]}). Merge them:
    list values are concatenated, other keys keep their first value."""
    decoder = json.JSONDecoder(strict=False)  # allow raw newlines/tabs inside strings
    text = text.strip()
    values, pos = [], 0
    while pos < len(text):
        value, pos = decoder.raw_decode(text, pos)
        values.append(value)
        while pos < len(text) and text[pos].isspace():
            pos += 1
    if len(values) == 1 or not all(isinstance(v, dict) for v in values):
        if len(values) != 1:
            raise json.JSONDecodeError("Extra data", text, 0)
        return values[0]
    merged: dict = {}
    for value in values:
        for key, item in value.items():
            if isinstance(merged.get(key), list) and isinstance(item, list):
                merged[key] = merged[key] + item
            else:
                merged.setdefault(key, item)
    return merged
