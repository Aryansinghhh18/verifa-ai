import ipaddress
import json
import logging
import re
import time
from urllib.parse import urlparse
from typing import Any, Dict, Optional, Tuple
import httpx

from app.config import settings
from app.core.security import decrypt_api_key

logger = logging.getLogger("verifa.services.chatbot_client")

GEMINI_MISSING_KEY_MSG = (
    "Gemini API Key Missing. Please configure your Gemini API key before starting Batch Evaluation."
)
GEMINI_AUTH_FAILED_MSG = (
    "Gemini API Authentication Failed. Please check your API key and try again."
)

_PLACEHOLDER_KEYS = {
    "your_api_key",
    "your_gemini_api_key",
    "your-gemini-api-key",
    "replace_me",
    "changeme",
    "none",
    "null",
    "undefined",
}

# Disallowed IP ranges for SSRF mitigation
CLOUD_METADATA_NETWORK = ipaddress.ip_network("169.254.0.0/16")  # Link-Local / Cloud Metadata (AWS, GCP, Azure, Oracle)

DISALLOWED_NETWORKS = [
    ipaddress.ip_network("127.0.0.0/8"),      # Loopback
    ipaddress.ip_network("10.0.0.0/8"),       # RFC 1918 Private
    ipaddress.ip_network("172.16.0.0/12"),    # RFC 1918 Private
    ipaddress.ip_network("192.168.0.0/16"),   # RFC 1918 Private
    ipaddress.ip_network("::1/128"),          # IPv6 Loopback
    ipaddress.ip_network("fc00::/7"),         # IPv6 Unique Local
]


class ChatbotClientError(Exception):
    def __init__(
        self,
        message: str,
        status_code: Optional[int] = None,
        error_code: Optional[str] = None,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code


class ChatbotSSRFError(ChatbotClientError):
    pass


def is_placeholder_api_key(api_key: Optional[str]) -> bool:
    """Returns True if the API key is missing, empty, or an unreplaced placeholder."""
    if not api_key or not isinstance(api_key, str):
        return True
    cleaned = api_key.strip()
    if not cleaned:
        return True
    return cleaned.lower() in _PLACEHOLDER_KEYS


def is_gemini_endpoint(endpoint_url: str, name: str = "") -> bool:
    """Returns True if the endpoint URL (or chatbot name) targets Google Gemini API."""
    url_lower = (endpoint_url or "").lower()
    if "generativelanguage.googleapis.com" in url_lower or "googleapis.com" in url_lower:
        return True
    if "/models/" in url_lower and "gemini" in url_lower:
        return True
    if name and "gemini" in name.lower():
        return True
    return False


def classify_gemini_error(status_code: int, response_text: str) -> Tuple[str, str, int]:
    """Maps Gemini HTTP error responses to structured error_code, message, and HTTP status."""
    lower = (response_text or "").lower()
    if status_code in (401, 403) or (
        status_code == 400
        and any(
            token in lower
            for token in (
                "api_key_invalid",
                "api key not valid",
                "invalid api key",
                "api key expired",
                "api key missing",
                "unauthenticated",
                "permission_denied",
            )
        )
    ):
        return ("auth_failed", GEMINI_AUTH_FAILED_MSG, 400)
    if status_code == 429:
        return (
            "rate_limited",
            "Gemini API rate limit exceeded or quota exhausted. Please wait and try again later.",
            429,
        )
    if status_code >= 500:
        return (
            "unavailable",
            f"Gemini API is currently unavailable (HTTP {status_code}). Please try again later.",
            503,
        )
    return (
        "api_error",
        f"Gemini API request failed (HTTP {status_code}): {(response_text or '')[:200]}",
        400,
    )


def validate_endpoint_url(url: str, allow_local: Optional[bool] = None) -> None:
    """Validates endpoint URL to prevent Server-Side Request Forgery (SSRF)."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ChatbotSSRFError(f"Invalid URL scheme '{parsed.scheme}'. Only http and https are allowed.")

    hostname = parsed.hostname
    if not hostname:
        raise ChatbotSSRFError("Invalid URL: missing hostname.")

    if allow_local is None:
        allow_local = getattr(settings, "ALLOW_LOCAL_URLS", False)

    try:
        ip = ipaddress.ip_address(hostname)
        # Cloud metadata is strictly forbidden under all circumstances
        if ip in CLOUD_METADATA_NETWORK:
            raise ChatbotSSRFError(f"Access to link-local/cloud metadata address '{hostname}' is forbidden for security.")

        if not allow_local:
            for disallowed in DISALLOWED_NETWORKS:
                if ip in disallowed:
                    raise ChatbotSSRFError(f"Access to private/local address '{hostname}' is forbidden for security.")
    except ValueError:
        # Hostname is a domain name
        if not allow_local and hostname.lower() in ("localhost", "127.0.0.1", "0.0.0.0"):
            raise ChatbotSSRFError("Access to localhost is forbidden for security.")


def extract_json_path(data: Any, path: str) -> str:
    """Extracts a string from nested JSON using dot / bracket notation.

    Examples:
        'choices[0].message.content'
        'data.answer'
        'response'
    """
    if not path or not data:
        return str(data)

    current = data
    # Normalize paths like choices[0].message.content -> ['choices', 0, 'message', 'content']
    tokens = []
    part = ""
    i = 0
    while i < len(path):
        char = path[i]
        if char == ".":
            if part:
                tokens.append(part)
                part = ""
        elif char == "[":
            if part:
                tokens.append(part)
                part = ""
            # parse index until ]
            j = path.find("]", i)
            if j != -1:
                idx_str = path[i + 1:j]
                try:
                    tokens.append(int(idx_str))
                except ValueError:
                    tokens.append(idx_str)
                i = j
        else:
            part += char
        i += 1
    if part:
        tokens.append(part)

    for token in tokens:
        if isinstance(token, int) and isinstance(current, list):
            if 0 <= token < len(current):
                current = current[token]
            else:
                raise ChatbotClientError(f"Index {token} out of range in response list")
        elif isinstance(current, dict):
            if token in current:
                current = current[token]
            else:
                raise ChatbotClientError(f"Key '{token}' not found in chatbot response")
        else:
            raise ChatbotClientError(f"Cannot traverse token '{token}' on type {type(current).__name__}")

    return str(current) if current is not None else ""


class ChatbotClient:
    """Outbound client for interacting with user chatbot/LLM endpoints.

    Strictly protects external API keys:
    - Decrypts key in-memory immediately before outbound request.
    - Never logs keys or displays them in error messages.
    """

    def __init__(self, timeout_seconds: Optional[int] = None):
        self._timeout = timeout_seconds or settings.REQUEST_TIMEOUT_SECONDS

    async def validate_gemini_api_key(
        self,
        endpoint_url: str,
        api_key: Optional[str],
        allow_local_urls: Optional[bool] = None,
    ) -> None:
        """Validates Gemini API key presence, format, and live authentication before starting Batch Evaluation."""
        validate_endpoint_url(endpoint_url, allow_local=allow_local_urls)

        if is_placeholder_api_key(api_key):
            raise ChatbotClientError(
                GEMINI_MISSING_KEY_MSG,
                status_code=400,
                error_code="missing_key",
            )

        plain_key = api_key.strip()
        match = re.match(r"^(https?://[^/]+/v\d+(?:beta\d*)?/models)", endpoint_url, re.IGNORECASE)
        if match:
            models_url = match.group(1)
        else:
            parsed = urlparse(endpoint_url)
            models_url = f"{parsed.scheme}://{parsed.netloc}/v1beta/models"

        headers = {
            "x-goog-api-key": plain_key,
            "User-Agent": "VeriFA-AI-Evaluation-Harness/1.0",
        }

        try:
            async with httpx.AsyncClient(timeout=min(self._timeout, 10)) as client:
                response = await client.get(models_url, headers=headers)

            if response.status_code >= 400:
                err_code, err_msg, http_status = classify_gemini_error(
                    response.status_code, response.text
                )
                raise ChatbotClientError(
                    err_msg,
                    status_code=http_status,
                    error_code=err_code,
                )
        except ChatbotClientError:
            raise
        except httpx.TimeoutException:
            raise ChatbotClientError(
                "Gemini API connection timed out while validating API key. Please check your network and try again.",
                status_code=503,
                error_code="unavailable",
            )
        except httpx.RequestError as e:
            raise ChatbotClientError(
                f"Gemini API is unavailable or unreachable: {str(e)}",
                status_code=503,
                error_code="unavailable",
            )

    async def call_chatbot(
        self,
        endpoint_url: str,
        encrypted_api_key: str,
        prompt: str,
        http_method: str = "POST",
        request_template: Optional[str] = None,
        response_json_path: Optional[str] = None,
        custom_headers: Optional[Dict[str, str]] = None,
        allow_local_urls: Optional[bool] = None
    ) -> Tuple[str, int, float]:
        """Calls external chatbot endpoint with user prompt.

        Returns:
            Tuple of (extracted_response_text, http_status_code, latency_ms)
        """
        validate_endpoint_url(endpoint_url, allow_local=allow_local_urls)

        # Decrypt API key in memory only for request execution (never logged!)
        plain_key = decrypt_api_key(encrypted_api_key) if encrypted_api_key else ""

        # Replace API key placeholders if present in endpoint URL (e.g. ?key=YOUR_API_KEY or ?key={{api_key}})
        if plain_key:
            if "YOUR_API_KEY" in endpoint_url:
                endpoint_url = endpoint_url.replace("YOUR_API_KEY", plain_key)
            if "{{api_key}}" in endpoint_url:
                endpoint_url = endpoint_url.replace("{{api_key}}", plain_key)

        headers = {
            "Content-Type": "application/json",
            "User-Agent": "VeriFA-AI-Evaluation-Harness/1.0"
        }
        if plain_key:
            # Google APIs (Gemini) use 'x-goog-api-key' instead of 'Authorization: Bearer'
            if is_gemini_endpoint(endpoint_url):
                headers["x-goog-api-key"] = plain_key
            else:
                headers["Authorization"] = f"Bearer {plain_key}"

        if custom_headers:
            headers.update(custom_headers)

        # Prepare payload
        template = request_template or '{"messages": [{"role": "user", "content": "{{prompt}}"}]}'
        # Substitute prompt safely using JSON serialization
        json_prompt = json.dumps(prompt)[1:-1]  # escape inner quotes and newlines
        payload_str = template.replace("{{prompt}}", json_prompt)
        
        try:
            payload = json.loads(payload_str)
        except json.JSONDecodeError as e:
            raise ChatbotClientError(f"Request template could not be parsed as valid JSON: {str(e)}", status_code=400)

        start_time = time.perf_counter()
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            try:
                if http_method.upper() == "POST":
                    response = await client.post(endpoint_url, json=payload, headers=headers)
                elif http_method.upper() == "GET":
                    response = await client.get(endpoint_url, params={"prompt": prompt}, headers=headers)
                else:
                    raise ChatbotClientError(f"Unsupported HTTP method: {http_method}", status_code=400)

                end_time = time.perf_counter()
                latency_ms = (end_time - start_time) * 1000.0

                if response.status_code >= 400:
                    error_preview = response.text[:200]
                    err_code = None
                    if is_gemini_endpoint(endpoint_url):
                        err_code, _, _ = classify_gemini_error(response.status_code, response.text)
                    raise ChatbotClientError(
                        f"Chatbot endpoint returned HTTP {response.status_code}: {error_preview}",
                        status_code=response.status_code,
                        error_code=err_code,
                    )

                response_data = response.json()
                path = response_json_path or "choices[0].message.content"
                extracted_text = extract_json_path(response_data, path)

                return extracted_text, response.status_code, latency_ms

            except ChatbotClientError:
                raise
            except httpx.TimeoutException:
                end_time = time.perf_counter()
                latency_ms = (end_time - start_time) * 1000.0
                raise ChatbotClientError(
                    f"Chatbot endpoint timed out after {self._timeout}s.",
                    status_code=504,
                    error_code="unavailable",
                )
            except httpx.RequestError as e:
                end_time = time.perf_counter()
                latency_ms = (end_time - start_time) * 1000.0
                raise ChatbotClientError(
                    f"Network error connecting to chatbot: {str(e)}",
                    status_code=503,
                    error_code="unavailable",
                )
