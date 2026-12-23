import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional

DEFAULT_GROQ_API_URL = "https://api.groq.com/openai/v1/chat/completions"
DEFAULT_GROQ_MODEL = "llama-3.3-70b-versatile"
_RETRY_IN_RE = re.compile(r"try again in\s+([0-9]+(?:\.[0-9]+)?)s", re.IGNORECASE)
_TPM_LIMIT_RE = re.compile(r"Limit\s+(\d+),\s*Used\s+(\d+),\s*Requested\s+(\d+)", re.IGNORECASE)


def _parse_rate_limit_wait(
    detail: str,
    headers,
    attempt: int,
    max_retry_wait: float,
) -> Optional[float]:
    """Compute seconds to wait after a 429 rate-limit error, or None if unrecoverable."""
    limit_match = _TPM_LIMIT_RE.search(detail)
    if limit_match:
        tpm_limit = int(limit_match.group(1))
        requested = int(limit_match.group(3))
        if requested > tpm_limit:
            return None

    if headers is not None:
        retry_after = headers.get("Retry-After")
        if retry_after is not None:
            try:
                return min(max(float(retry_after), 0.5) + 0.5, max_retry_wait)
            except ValueError:
                pass

    msg_match = _RETRY_IN_RE.search(detail)
    if msg_match:
        return min(float(msg_match.group(1)) + 0.5, max_retry_wait)

    return min(2.0 * (2 ** attempt), max_retry_wait)


def load_env_file(env_path: Optional[Path] = None) -> Optional[Path]:
    """
    Load key=value pairs from a .env file into os.environ without overwriting
    variables that are already set in the process environment.
    """
    candidates = (
        [Path(env_path)]
        if env_path is not None
        else [
            Path.cwd() / ".env",
            Path(__file__).resolve().parents[2] / ".env",
        ]
    )

    for candidate in candidates:
        if not candidate.is_file():
            continue

        for raw_line in candidate.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue

            key, value = line.split("=", 1)
            key = key.strip()
            if key.startswith("export "):
                key = key[len("export "):].strip()

            value = value.strip()
            if (
                len(value) >= 2
                and value[0] == value[-1]
                and value[0] in ('"', "'")
            ):
                value = value[1:-1]

            if key:
                os.environ.setdefault(key, value)

        return candidate

    return None


class GroqLLMClient:
    """Groq Chat Completions client implementing Aura's LLMClient protocol."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        *,
        api_url: str = DEFAULT_GROQ_API_URL,
        timeout: float = 30.0,
        temperature: float = 0.0,
        max_retries: int = 3,
        max_retry_wait: float = 30.0,
        env_path: Optional[Path] = None,
    ):
        load_env_file(env_path)

        resolved_key = api_key if api_key is not None else os.environ.get("GROQ_API_KEY", "")
        if not isinstance(resolved_key, str) or not resolved_key.strip():
            raise ValueError(
                "GROQ_API_KEY is not set. Add GROQ_API_KEY to your .env file or environment."
            )

        resolved_model = model or os.environ.get("GROQ_MODEL", DEFAULT_GROQ_MODEL)
        if not isinstance(resolved_model, str) or not resolved_model.strip():
            raise ValueError("Groq model name must be a non-empty string.")

        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            raise ValueError("timeout must be a positive number.")

        self._api_key = resolved_key.strip()
        self.model = resolved_model.strip()
        self.api_url = api_url
        self.timeout = float(timeout)
        self.temperature = float(temperature)
        self.max_retries = max(0, int(max_retries))
        self.max_retry_wait = float(max_retry_wait)

    def generate_json(self, system_prompt: str, user_prompt: str) -> str:
        """Send prompts to Groq's JSON-mode chat completions API and return content."""
        if not isinstance(system_prompt, str) or not system_prompt.strip():
            raise ValueError("system_prompt must be a non-empty string.")
        if not isinstance(user_prompt, str) or not user_prompt.strip():
            raise ValueError("user_prompt must be a non-empty string.")

        payload = {
            "model": self.model,
            "temperature": self.temperature,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }

        body = json.dumps(payload).encode("utf-8")
        for attempt in range(self.max_retries + 1):
            request = urllib.request.Request(
                self.api_url,
                data=body,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self._api_key}",
                    "User-Agent": "Aura/0.1.0",
                },
            )

            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    raw_body = response.read().decode("utf-8")
                break
            except urllib.error.HTTPError as error:
                detail = ""
                try:
                    detail = error.read().decode("utf-8", errors="replace")
                except Exception:
                    detail = str(error.reason)

                if error.code == 429 and attempt < self.max_retries:
                    wait_seconds = _parse_rate_limit_wait(
                        detail,
                        getattr(error, "headers", None),
                        attempt,
                        self.max_retry_wait,
                    )
                    if wait_seconds is not None:
                        time.sleep(wait_seconds)
                        continue

                raise RuntimeError(
                    f"Groq API error (HTTP {error.code}): {detail}"
                ) from error
            except urllib.error.URLError as error:
                raise RuntimeError(f"Groq API request failed: {error.reason}") from error

        try:
            data = json.loads(raw_body)
            content = data["choices"][0]["message"]["content"]
        except (json.JSONDecodeError, KeyError, IndexError, TypeError) as error:
            raise ValueError(f"Unexpected Groq API response format: {error}") from error

        if not isinstance(content, str) or not content.strip():
            raise ValueError("Groq API returned empty message content.")

        return content
