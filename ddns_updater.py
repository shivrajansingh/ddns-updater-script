#!/usr/bin/env python3
"""DDNS Updater: keep Cloudflare DNS records pointed at your current IP address.

Standard library only. Configuration is read from environment variables and an
optional .env file; see README.md and .env.example for the supported settings.
"""

from __future__ import annotations

import argparse
import http.client
import ipaddress
import json
import logging
import math
import os
import re
import socket
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

VERSION = "1.0.0"
TOOL_NAME = "DDNS Updater"

API_BASE = "https://api.cloudflare.com/client/v4"
USER_AGENT = f"ddns-updater/{VERSION}"

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_CONFIG = 2
EXIT_IP = 3
EXIT_API = 4

DEFAULT_ENV_FILE = Path(__file__).resolve().parent / ".env"
DEFAULT_IPV4_LOOKUP_URLS: tuple[str, ...] = (
    "https://api.ipify.org",
    "https://ipv4.icanhazip.com",
    "https://ifconfig.me/ip",
)
DEFAULT_IPV6_LOOKUP_URLS: tuple[str, ...] = (
    "https://api6.ipify.org",
    "https://ipv6.icanhazip.com",
)
DEFAULT_TIMEOUT = 10.0
DEFAULT_RETRIES = 3
DEFAULT_BACKOFF = 1.0
DEFAULT_TTL = 1
MAX_RETRY_AFTER = 60.0
MAX_RECORD_PAGES = 100
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")

_HEX32 = re.compile(r"^[0-9a-f]{32}$")
_HOSTNAME_LABEL = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")

logger = logging.getLogger("ddns_updater")


class DdnsError(Exception):
    """Base error carrying the process exit code."""

    exit_code = EXIT_ERROR


class ConfigError(DdnsError):
    exit_code = EXIT_CONFIG


class IpLookupError(DdnsError):
    exit_code = EXIT_IP


class CloudflareError(DdnsError):
    exit_code = EXIT_API


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------


class _BelowWarning(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno < logging.WARNING


def setup_logging(level: str) -> None:
    """Configure module logging: INFO and below to stdout, warnings and errors to stderr."""
    logger.setLevel(getattr(logging, level))
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
    formatter = logging.Formatter(
        "%(asctime)s %(levelname)-7s %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    )
    stdout_handler = logging.StreamHandler(sys.stdout)
    stdout_handler.setLevel(logging.DEBUG)
    stdout_handler.addFilter(_BelowWarning())
    stdout_handler.setFormatter(formatter)
    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setLevel(logging.WARNING)
    stderr_handler.setFormatter(formatter)
    logger.addHandler(stdout_handler)
    logger.addHandler(stderr_handler)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Config:
    api_token: str
    zone_id: str
    record_names: tuple[str, ...]
    record_types: tuple[str, ...]
    ip_source: str = "public"
    static_ips: tuple[str, ...] = ()
    ttl: int = DEFAULT_TTL
    proxied: bool = False
    ipv4_lookup_urls: tuple[str, ...] = DEFAULT_IPV4_LOOKUP_URLS
    ipv6_lookup_urls: tuple[str, ...] = DEFAULT_IPV6_LOOKUP_URLS
    timeout: float = DEFAULT_TIMEOUT
    retries: int = DEFAULT_RETRIES
    backoff: float = DEFAULT_BACKOFF
    dry_run: bool = False
    log_level: str = "INFO"


def _split_list(value: str) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse a simple KEY=VALUE file without executing or expanding anything."""
    values: dict[str, str] = {}
    text = path.read_text(encoding="utf-8-sig")
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        if "=" not in line:
            raise ConfigError(f"{path.name}:{lineno}: expected KEY=VALUE")
        key, value = line.split("=", 1)
        key = key.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ConfigError(f"{path.name}:{lineno}: invalid variable name")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        values[key] = value
    return values


def load_environment(
    env_file: Path, environ: Mapping[str, str] | None = None, *, explicit: bool = False
) -> dict[str, str]:
    """Merge an optional .env file with process environment variables (process wins)."""
    merged: dict[str, str] = {}
    if env_file.exists():
        if os.name == "posix":
            try:
                mode = stat.S_IMODE(env_file.stat().st_mode)
            except OSError:
                mode = 0
            if mode & 0o077:
                logger.warning(
                    "Environment file %s is readable by other users; consider chmod 600",
                    env_file,
                )
        merged.update(parse_env_file(env_file))
    elif explicit:
        raise ConfigError(f"Environment file not found: {env_file}")
    merged.update(dict(os.environ if environ is None else environ))
    return merged


def _normalize_record_name(raw: str) -> str:
    name = raw.strip().lower().rstrip(".")
    if not name or len(name) > 253:
        raise ConfigError("DDNS_RECORD_NAME contains an empty or overlong DNS name")
    if "*" in name:
        raise ConfigError("Wildcard record names are not supported in DDNS_RECORD_NAME")
    labels = name.split(".")
    if len(labels) < 2 or any(not _HOSTNAME_LABEL.fullmatch(label) for label in labels):
        raise ConfigError("DDNS_RECORD_NAME contains an invalid DNS name")
    return name


def _env_bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = env.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{name} must be true or false")


def _env_int(env: Mapping[str, str], name: str, default: int, lo: int, hi: int) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be an integer between {lo} and {hi}") from None
    if not lo <= value <= hi:
        raise ConfigError(f"{name} must be an integer between {lo} and {hi}")
    return value


def _env_float(
    env: Mapping[str, str], name: str, default: float, lo: float, hi: float
) -> float:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a number between {lo} and {hi}") from None
    if not math.isfinite(value) or not lo <= value <= hi:
        raise ConfigError(f"{name} must be a number between {lo} and {hi}")
    return value


def _parse_ip_literal(raw: str, label: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    try:
        return ipaddress.ip_address(raw.strip())
    except ValueError:
        raise ConfigError(f"{label} contains an invalid IP address") from None


def _parse_lookup_urls(
    env: Mapping[str, str], name: str, default: tuple[str, ...]
) -> tuple[str, ...]:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    urls: list[str] = []
    for part in _split_list(raw):
        parsed = urllib.parse.urlsplit(part)
        if parsed.scheme.lower() != "https" or not parsed.netloc:
            raise ConfigError(f"{name} entries must be https:// URLs")
        urls.append(part)
    if not urls:
        raise ConfigError(f"{name} must contain at least one https:// URL")
    return tuple(urls)


def build_config(
    env: Mapping[str, str], *, dry_run: bool = False, cli_ips: Sequence[str] = ()
) -> Config:
    token = env.get("CLOUDFLARE_API_TOKEN", "").strip()
    if not token or any(ch.isspace() for ch in token):
        raise ConfigError("CLOUDFLARE_API_TOKEN is missing or malformed")

    zone_id = env.get("CLOUDFLARE_ZONE_ID", "").strip().lower()
    if not _HEX32.fullmatch(zone_id):
        raise ConfigError("CLOUDFLARE_ZONE_ID must be the 32-character hexadecimal zone ID")

    raw_names = env.get("DDNS_RECORD_NAME", "")
    if not raw_names.strip():
        raise ConfigError("DDNS_RECORD_NAME is required (comma-separated for multiple records)")
    record_names: list[str] = []
    for raw in _split_list(raw_names):
        name = _normalize_record_name(raw)
        if name not in record_names:
            record_names.append(name)

    record_types: list[str] = []
    for raw in _split_list(env.get("DDNS_RECORD_TYPES", "A").upper()):
        if raw not in ("A", "AAAA"):
            raise ConfigError(
                "DDNS_RECORD_TYPES supports only A and AAAA (for example A, AAAA or A,AAAA)"
            )
        if raw not in record_types:
            record_types.append(raw)
    if not record_types:
        raise ConfigError("DDNS_RECORD_TYPES must list at least one of A or AAAA")
    record_types.sort(key=lambda item: 0 if item == "A" else 1)

    source = env.get("DDNS_IP_SOURCE", "").strip().lower() or "public"
    if source not in ("public", "interface", "static"):
        raise ConfigError("DDNS_IP_SOURCE must be one of: public, interface, static")

    static_ips: list[str] = []
    if cli_ips:
        for raw in cli_ips:
            address = str(_parse_ip_literal(raw, "--ip"))
            if address not in static_ips:
                static_ips.append(address)
        source = "static"
    elif source == "static":
        for raw in _split_list(env.get("DDNS_STATIC_IP", "")):
            address = str(_parse_ip_literal(raw, "DDNS_STATIC_IP"))
            if address not in static_ips:
                static_ips.append(address)
        if not static_ips:
            raise ConfigError("DDNS_STATIC_IP is required when DDNS_IP_SOURCE=static")

    if source == "static":
        available = {ipaddress.ip_address(address).version for address in static_ips}
        for record_type in record_types:
            version = 4 if record_type == "A" else 6
            if version not in available:
                raise ConfigError(
                    f"Static IP configuration needs an IPv{version} address for record type {record_type}"
                )

    ttl = _env_int(env, "DDNS_TTL", DEFAULT_TTL, 1, 86400)
    if ttl != 1 and ttl < 60:
        raise ConfigError("DDNS_TTL must be 1 (automatic) or between 60 and 86400 seconds")

    log_level = env.get("DDNS_LOG_LEVEL", "").strip().upper() or "INFO"
    if log_level not in LOG_LEVELS:
        raise ConfigError("DDNS_LOG_LEVEL must be one of: " + ", ".join(LOG_LEVELS))

    return Config(
        api_token=token,
        zone_id=zone_id,
        record_names=tuple(record_names),
        record_types=tuple(record_types),
        ip_source=source,
        static_ips=tuple(static_ips),
        ttl=ttl,
        proxied=_env_bool(env, "DDNS_PROXIED", False),
        ipv4_lookup_urls=_parse_lookup_urls(env, "DDNS_IPV4_LOOKUP_URLS", DEFAULT_IPV4_LOOKUP_URLS),
        ipv6_lookup_urls=_parse_lookup_urls(env, "DDNS_IPV6_LOOKUP_URLS", DEFAULT_IPV6_LOOKUP_URLS),
        timeout=_env_float(env, "DDNS_HTTP_TIMEOUT", DEFAULT_TIMEOUT, 0.1, 300.0),
        retries=_env_int(env, "DDNS_RETRIES", DEFAULT_RETRIES, 0, 10),
        backoff=_env_float(env, "DDNS_RETRY_BACKOFF_SECONDS", DEFAULT_BACKOFF, 0.0, 60.0),
        dry_run=bool(dry_run) or _env_bool(env, "DDNS_DRY_RUN", False),
        log_level=log_level,
    )


# ---------------------------------------------------------------------------
# HTTP transport
# ---------------------------------------------------------------------------


@dataclass
class HttpResponse:
    status: int
    headers: Mapping[str, str]
    body: bytes


Transport = Callable[[str, str, dict[str, str], bytes | None, float], HttpResponse]


class TransportError(Exception):
    """Raised by a transport when no HTTP response was received."""


def _transport_error_text(exc: BaseException) -> str:
    reason = getattr(exc, "reason", None)
    text = " ".join(str(reason if reason is not None else exc).split())
    return (text or exc.__class__.__name__)[:200]


def urllib_transport(
    method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float
) -> HttpResponse:
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return HttpResponse(response.status, dict(response.headers.items()), response.read())
    except urllib.error.HTTPError as exc:
        try:
            data = exc.read()
        except Exception:
            data = b""
        finally:
            exc.close()
        response_headers = dict(exc.headers.items()) if exc.headers else {}
        return HttpResponse(exc.code, response_headers, data)
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
        raise TransportError(_transport_error_text(exc)) from None


def _clean_text(value: Any, limit: int) -> str:
    return " ".join(str(value).split())[:limit]


def _summarize_errors(errors: Any) -> str:
    if not isinstance(errors, list):
        return ""
    parts: list[str] = []
    for item in errors:
        if isinstance(item, dict):
            message = item.get("message")
            if isinstance(message, str) and message.strip():
                code = item.get("code")
                text = _clean_text(message, 200)
                parts.append(f"[{code}] {text}" if code is not None else text)
        elif isinstance(item, str) and item.strip():
            parts.append(_clean_text(item, 200))
    return _clean_text("; ".join(parts), 300)


def _describe_error_body(body: bytes) -> str:
    text = body.decode("utf-8", errors="replace").strip()
    if not text:
        return ""
    try:
        data = json.loads(text)
    except ValueError:
        return _clean_text(text, 200)
    if isinstance(data, dict):
        summary = _summarize_errors(data.get("errors"))
        if summary:
            return summary
        message = data.get("message")
        if isinstance(message, str) and message.strip():
            return _clean_text(message, 200)
    return _clean_text(text, 200)


def _get_header(headers: Mapping[str, str] | None, name: str) -> Any:
    if not headers:
        return None
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return None


def _parse_retry_after(value: Any) -> float | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except ValueError:
        try:
            when = parsedate_to_datetime(text)
        except (TypeError, ValueError):
            return None
        if when is None:
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        seconds = (when - datetime.now(timezone.utc)).total_seconds()
    if not math.isfinite(seconds):
        return None
    return max(0.0, seconds)


def _attempts_label(count: int) -> str:
    return f"{count} attempt" + ("" if count == 1 else "s")


# ---------------------------------------------------------------------------
# Cloudflare API client
# ---------------------------------------------------------------------------


class CloudflareClient:
    """Minimal Cloudflare DNS API client with retries for transient failures."""

    def __init__(
        self,
        api_token: str,
        zone_id: str,
        *,
        api_base: str = API_BASE,
        timeout: float = DEFAULT_TIMEOUT,
        retries: int = DEFAULT_RETRIES,
        backoff: float = DEFAULT_BACKOFF,
        transport: Transport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not _HEX32.fullmatch(zone_id):
            raise ConfigError("CLOUDFLARE_ZONE_ID must be the 32-character hexadecimal zone ID")
        self.api_token = api_token
        self.zone_id = zone_id
        self.api_base = api_base.rstrip("/")
        self.timeout = timeout
        self.retries = retries
        self.backoff = backoff
        self._transport = transport or urllib_transport
        self._sleep = sleep

    def _request(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, Any] | None = None,
        payload: Mapping[str, Any] | None = None,
        retry_transport_errors: bool = True,
    ) -> dict[str, Any]:
        url = f"{self.api_base}{path}"
        if query:
            url = f"{url}?{urllib.parse.urlencode(query)}"
        headers = {
            "Authorization": f"Bearer {self.api_token}",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }
        body: bytes | None = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload, separators=(",", ":")).encode("utf-8")

        attempts = self.retries + 1
        last_error = "unknown error"
        for attempt in range(attempts):
            is_last = attempt == attempts - 1
            base_delay = self.backoff * (2**attempt)
            try:
                response = self._transport(method, url, headers, body, self.timeout)
            except TransportError as exc:
                last_error = str(exc) or "network error"
                if is_last or not retry_transport_errors:
                    break
                logger.warning(
                    "Cloudflare API %s request failed (%s); retrying in %.1fs",
                    method,
                    last_error,
                    base_delay,
                )
                self._sleep(base_delay)
                continue

            if response.status in (408, 429) or 500 <= response.status < 600:
                detail = _describe_error_body(response.body)
                last_error = f"HTTP {response.status}" + (f": {detail}" if detail else "")
                if is_last:
                    break
                delay = base_delay
                retry_after = _parse_retry_after(_get_header(response.headers, "Retry-After"))
                if retry_after is not None:
                    delay = max(base_delay, min(retry_after, MAX_RETRY_AFTER))
                logger.warning(
                    "Cloudflare API returned %s; retrying in %.1fs", last_error, delay
                )
                self._sleep(delay)
                continue

            if not 200 <= response.status < 300:
                detail = _describe_error_body(response.body)
                raise CloudflareError(
                    f"Cloudflare API returned HTTP {response.status}"
                    + (f": {detail}" if detail else "")
                )

            try:
                data = json.loads(response.body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                raise CloudflareError(
                    f"Cloudflare API returned an invalid JSON response (HTTP {response.status})"
                ) from None
            if not isinstance(data, dict):
                raise CloudflareError("Cloudflare API returned an unexpected response")
            if data.get("success") is not True:
                detail = _summarize_errors(data.get("errors")) or "request was not successful"
                raise CloudflareError(f"Cloudflare API error: {detail}")
            return data

        raise CloudflareError(
            f"Cloudflare API request failed after {_attempts_label(attempt + 1)}: {last_error}"
        )

    def list_records(self, record_type: str, record_name: str) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        page = 1
        total_pages = 1
        while page <= total_pages:
            data = self._request(
                "GET",
                f"/zones/{self.zone_id}/dns_records",
                query={
                    "type": record_type,
                    "name": record_name,
                    "per_page": 100,
                    "page": page,
                },
            )
            result = data.get("result")
            if not isinstance(result, list):
                raise CloudflareError("Cloudflare API returned an unexpected record list")
            records.extend(item for item in result if isinstance(item, dict))
            info = data.get("result_info")
            if isinstance(info, dict) and isinstance(info.get("total_pages"), int):
                total_pages = max(1, info["total_pages"])
            else:
                total_pages = page
            if total_pages > MAX_RECORD_PAGES:
                raise CloudflareError("Cloudflare API returned an unexpectedly large result set")
            page += 1
        return records

    def create_record(
        self,
        record_type: str,
        record_name: str,
        content: str,
        ttl: int,
        proxied: bool,
    ) -> dict[str, Any]:
        payload = {
            "type": record_type,
            "name": record_name,
            "content": content,
            "ttl": ttl,
            "proxied": proxied,
        }
        data = self._request(
            "POST",
            f"/zones/{self.zone_id}/dns_records",
            payload=payload,
            retry_transport_errors=False,
        )
        result = data.get("result")
        if not isinstance(result, dict):
            raise CloudflareError("Cloudflare API returned an unexpected create response")
        return result

    def update_record(
        self,
        record_id: str,
        record_type: str,
        record_name: str,
        content: str,
        ttl: int,
        proxied: bool,
    ) -> dict[str, Any]:
        if not _HEX32.fullmatch(record_id.lower()):
            raise CloudflareError("Cloudflare returned a DNS record with an invalid id")
        payload = {
            "type": record_type,
            "name": record_name,
            "content": content,
            "ttl": ttl,
            "proxied": proxied,
        }
        data = self._request(
            "PATCH",
            f"/zones/{self.zone_id}/dns_records/{record_id.lower()}",
            payload=payload,
            retry_transport_errors=True,
        )
        result = data.get("result")
        if not isinstance(result, dict):
            raise CloudflareError("Cloudflare API returned an unexpected update response")
        return result


# ---------------------------------------------------------------------------
# IP discovery
# ---------------------------------------------------------------------------


def parse_ip_response(text: str, expected_version: int) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """Parse a plain-text or JSON ({"ip": ...}) response and validate its family."""
    candidate: Any
    stripped = text.strip()
    if not stripped:
        raise ValueError("empty response")
    try:
        data = json.loads(stripped)
    except ValueError:
        candidate = stripped
    else:
        if not isinstance(data, dict):
            raise ValueError("unexpected JSON response")
        candidate = data.get("ip")
        if not isinstance(candidate, str):
            raise ValueError("JSON response has no ip field")
    try:
        address = ipaddress.ip_address(candidate.strip())
    except ValueError:
        raise ValueError(f"response is not a valid IPv{expected_version} address") from None
    if address.version != expected_version:
        raise ValueError(f"expected an IPv{expected_version} address")
    return address


def local_interface_ip(version: int) -> str:
    """Return the local source address used for the default route of the given family.

    A UDP connect only performs a route lookup; no packets are sent.
    """
    family = socket.AF_INET6 if version == 6 else socket.AF_INET
    target: tuple[Any, ...] = (
        ("2001:4860:4860::8888", 53) if version == 6 else ("8.8.8.8", 53)
    )
    try:
        with socket.socket(family, socket.SOCK_DGRAM) as sock:
            sock.connect(target)
            address = sock.getsockname()[0]
    except OSError as exc:
        reason = exc.strerror or str(exc) or exc.__class__.__name__
        raise IpLookupError(
            f"Could not determine local IPv{version} address: {_clean_text(reason, 120)}"
        ) from None
    raw = address.split("%", 1)[0]
    try:
        parsed = ipaddress.ip_address(raw)
    except ValueError:
        raise IpLookupError(f"Local IPv{version} lookup returned an invalid address") from None
    if parsed.version != version or parsed.is_loopback or parsed.is_unspecified:
        raise IpLookupError(
            f"Local IPv{version} lookup returned an unusable address ({parsed}); is a route available?"
        )
    return str(parsed)


class IpResolver:
    """Resolve the desired address for record type A or AAAA."""

    def __init__(
        self,
        source: str,
        *,
        static_ips: Sequence[str] = (),
        ipv4_lookup_urls: Sequence[str] = DEFAULT_IPV4_LOOKUP_URLS,
        ipv6_lookup_urls: Sequence[str] = DEFAULT_IPV6_LOOKUP_URLS,
        timeout: float = DEFAULT_TIMEOUT,
        transport: Transport | None = None,
        interface_probe: Callable[[int], str] | None = None,
    ) -> None:
        self.source = source
        self.static_ips = tuple(static_ips)
        self.ipv4_lookup_urls = tuple(ipv4_lookup_urls)
        self.ipv6_lookup_urls = tuple(ipv6_lookup_urls)
        self.timeout = timeout
        self._transport = transport or urllib_transport
        self._interface_probe = interface_probe or local_interface_ip

    def resolve(self, record_type: str) -> str:
        version = 4 if record_type == "A" else 6
        if self.source == "static":
            return self._resolve_static(version)
        if self.source == "interface":
            return self._resolve_interface(version)
        if self.source == "public":
            return self._resolve_public(version)
        raise ConfigError("DDNS_IP_SOURCE must be one of: public, interface, static")

    def _resolve_static(self, version: int) -> str:
        for address in self.static_ips:
            try:
                parsed = ipaddress.ip_address(address)
            except ValueError:
                continue
            if parsed.version == version:
                return str(parsed)
        raise IpLookupError(f"No static IPv{version} address is configured")

    def _resolve_interface(self, version: int) -> str:
        address = self._interface_probe(version)
        try:
            parsed = ipaddress.ip_address(address)
        except ValueError:
            raise IpLookupError(
                f"Local IPv{version} lookup returned an invalid address"
            ) from None
        if parsed.version != version:
            raise IpLookupError(f"Local lookup returned an IPv{parsed.version} address, expected IPv{version}")
        return str(parsed)

    def _resolve_public(self, version: int) -> str:
        urls = self.ipv4_lookup_urls if version == 4 else self.ipv6_lookup_urls
        failures: list[str] = []
        for url in urls:
            host = urllib.parse.urlsplit(url).netloc
            try:
                response = self._transport(
                    "GET",
                    url,
                    {"User-Agent": USER_AGENT, "Accept": "application/json, text/plain"},
                    None,
                    self.timeout,
                )
            except TransportError as exc:
                failures.append(f"{host}: {exc or 'network error'}")
                continue
            if response.status != 200:
                failures.append(f"{host}: HTTP {response.status}")
                continue
            try:
                address = parse_ip_response(
                    response.body.decode("utf-8", errors="replace"), version
                )
            except ValueError as exc:
                failures.append(f"{host}: {exc}")
                continue
            if not address.is_global:
                failures.append(f"{host}: returned a non-public address")
                continue
            return str(address)
        detail = "; ".join(failures) if failures else "no lookup URLs configured"
        raise IpLookupError(f"Could not determine public IPv{version} address ({detail})")


def resolver_from_config(cfg: Config, *, lookup_transport: Transport | None = None) -> IpResolver:
    return IpResolver(
        cfg.ip_source,
        static_ips=cfg.static_ips,
        ipv4_lookup_urls=cfg.ipv4_lookup_urls,
        ipv6_lookup_urls=cfg.ipv6_lookup_urls,
        timeout=cfg.timeout,
        transport=lookup_transport,
    )


# ---------------------------------------------------------------------------
# Reconciliation
# ---------------------------------------------------------------------------


def _same_ip(current: Any, desired: str) -> bool:
    if not isinstance(current, str):
        return False
    try:
        return ipaddress.ip_address(current.strip()) == ipaddress.ip_address(desired)
    except ValueError:
        return current.strip() == desired


def _record_matches(record: Mapping[str, Any], record_type: str, record_name: str) -> bool:
    rtype = record.get("type")
    rname = record.get("name")
    if not isinstance(rtype, str) or rtype.upper() != record_type:
        return False
    if not isinstance(rname, str):
        return False
    return rname.strip().lower().rstrip(".") == record_name


def reconcile_record(
    client: CloudflareClient, cfg: Config, record_name: str, record_type: str, desired_ip: str
) -> str:
    """Create or update one record. Returns the action taken (or planned in dry-run)."""
    records = client.list_records(record_type, record_name)
    matches = [item for item in records if _record_matches(item, record_type, record_name)]
    if len(matches) > 1:
        raise CloudflareError(
            f"multiple {record_type} records exist for {record_name}; refusing to choose one"
        )

    ttl = 1 if cfg.proxied else cfg.ttl
    proxy_label = "true" if cfg.proxied else "false"
    if not matches:
        if cfg.dry_run:
            logger.info(
                "[dry-run] Would create %s %s -> %s (TTL %s, proxied=%s)",
                record_name,
                record_type,
                desired_ip,
                ttl,
                proxy_label,
            )
            return "would-create"
        client.create_record(record_type, record_name, desired_ip, ttl, cfg.proxied)
        logger.info(
            "Created %s %s -> %s (TTL %s, proxied=%s)",
            record_name,
            record_type,
            desired_ip,
            ttl,
            proxy_label,
        )
        return "created"

    record = matches[0]
    current_ip = record.get("content")
    current_label = (
        current_ip if isinstance(current_ip, str) and current_ip.strip() else "unknown"
    )
    same_ip = _same_ip(current_ip, desired_ip)
    ttl_differs = record.get("ttl") is not None and record.get("ttl") != ttl
    proxied_differs = (
        record.get("proxied") is not None and bool(record.get("proxied")) != cfg.proxied
    )
    if same_ip and not ttl_differs and not proxied_differs:
        logger.info("Unchanged: %s %s already points to %s", record_name, record_type, desired_ip)
        return "unchanged"

    if not same_ip:
        change = f"{current_label} -> {desired_ip}"
    else:
        details: list[str] = []
        if ttl_differs:
            details.append(f"TTL {record.get('ttl')} -> {ttl}")
        if proxied_differs:
            current_proxy = "true" if bool(record.get("proxied")) else "false"
            details.append(f"proxied {current_proxy} -> {proxy_label}")
        change = f"IP unchanged at {desired_ip}; adjusting " + ", ".join(details)

    if cfg.dry_run:
        logger.info("[dry-run] Would update %s %s: %s", record_name, record_type, change)
        return "would-update"

    record_id = record.get("id")
    if not isinstance(record_id, str) or not record_id:
        raise CloudflareError(f"Cloudflare returned a {record_type} record for {record_name} without an id")
    client.update_record(record_id, record_type, record_name, desired_ip, ttl, cfg.proxied)
    logger.info("Updated %s %s: %s", record_name, record_type, change)
    return "updated"


SUMMARY_KEYS = ("updated", "created", "unchanged", "would-update", "would-create")


def run(
    cfg: Config,
    *,
    client: CloudflareClient | None = None,
    resolver: IpResolver | None = None,
    lookup_transport: Transport | None = None,
) -> int:
    """Resolve addresses and reconcile every configured name/type. Returns an exit code."""
    setup_logging(cfg.log_level)
    if cfg.dry_run:
        logger.info("Dry run: reading current state only; no DNS records will be changed")

    exit_code = EXIT_OK
    if resolver is None:
        resolver = resolver_from_config(cfg, lookup_transport=lookup_transport)

    desired: dict[str, str] = {}
    for record_type in cfg.record_types:
        try:
            address = resolver.resolve(record_type)
        except DdnsError as exc:
            logger.error("%s", exc)
            exit_code = exit_code or exc.exit_code
            continue
        desired[record_type] = address
        logger.info("Detected %s address: %s", record_type, address)

    if not desired:
        return exit_code

    if client is None:
        client = CloudflareClient(
            cfg.api_token,
            cfg.zone_id,
            timeout=cfg.timeout,
            retries=cfg.retries,
            backoff=cfg.backoff,
        )

    summary = {key: 0 for key in SUMMARY_KEYS}
    failures = 0
    for record_type, address in desired.items():
        for record_name in cfg.record_names:
            try:
                action = reconcile_record(client, cfg, record_name, record_type, address)
            except DdnsError as exc:
                logger.error("%s %s: %s", record_name, record_type, exc)
                failures += 1
                exit_code = exit_code or exc.exit_code
                continue
            summary[action] += 1

    if cfg.dry_run:
        logger.info(
            "Summary (dry run): would_update=%d, would_create=%d, unchanged=%d, failed=%d",
            summary["would-update"],
            summary["would-create"],
            summary["unchanged"],
            failures,
        )
    else:
        logger.info(
            "Summary: updated=%d, created=%d, unchanged=%d, failed=%d",
            summary["updated"],
            summary["created"],
            summary["unchanged"],
            failures,
        )
    return exit_code


# ---------------------------------------------------------------------------
# Offline demo mode
# ---------------------------------------------------------------------------

DEMO_ZONE_ID = "0123456789abcdef0123456789abcdef"
DEMO_DESIRED_A = "203.0.113.25"
DEMO_DESIRED_AAAA = "2001:db8::25"
DEMO_TTL = 120

# (type, name, current content, ttl, proxied)
DEMO_SEED_RECORDS: tuple[tuple[str, str, str, int, bool], ...] = (
    ("A", "home.example.com", "198.51.100.10", DEMO_TTL, False),
    ("AAAA", "home.example.com", "2001:db8::10", DEMO_TTL, False),
    ("A", "unchanged.example.com", DEMO_DESIRED_A, DEMO_TTL, False),
    ("AAAA", "unchanged.example.com", DEMO_DESIRED_AAAA, DEMO_TTL, False),
)


class DemoCloudflareTransport:
    """In-memory stand-in for the Cloudflare DNS API used by --demo (no network)."""

    def __init__(
        self,
        seed_records: Iterable[tuple[str, str, str, int, bool]] = DEMO_SEED_RECORDS,
        zone_id: str = DEMO_ZONE_ID,
    ) -> None:
        self.zone_id = zone_id
        self.records: list[dict[str, Any]] = []
        self._next_id = 1
        for record_type, name, content, ttl, proxied in seed_records:
            self.records.append(self._make_record(record_type, name, content, ttl, proxied))

    def _make_record(
        self, record_type: str, name: str, content: str, ttl: int, proxied: bool
    ) -> dict[str, Any]:
        record = {
            "id": f"{self._next_id:032x}",
            "type": record_type,
            "name": name,
            "content": content,
            "ttl": ttl,
            "proxied": proxied,
        }
        self._next_id += 1
        return record

    @staticmethod
    def _respond(status: int, payload: Mapping[str, Any]) -> HttpResponse:
        return HttpResponse(
            status=status,
            headers={"Content-Type": "application/json"},
            body=json.dumps(payload).encode("utf-8"),
        )

    def _error(self, status: int, code: int, message: str) -> HttpResponse:
        return self._respond(status, {"success": False, "errors": [{"code": code, "message": message}]})

    @staticmethod
    def _read_payload(body: bytes | None) -> dict[str, Any] | None:
        if body is None:
            return None
        try:
            data = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def __call__(
        self, method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float
    ) -> HttpResponse:
        if not headers.get("Authorization", "").startswith("Bearer "):
            return self._error(403, 10000, "Authentication error")
        parts = urllib.parse.urlsplit(url)
        segments = [urllib.parse.unquote(item) for item in parts.path.split("/") if item]
        if (
            len(segments) not in (5, 6)
            or segments[:3] != ["client", "v4", "zones"]
            or segments[4] != "dns_records"
        ):
            return self._error(404, 7000, "No route for that URI")
        if segments[3] != self.zone_id:
            return self._error(404, 7003, "Could not route to the requested zone")
        query = urllib.parse.parse_qs(parts.query)

        if method == "GET" and len(segments) == 5:
            records = list(self.records)
            wanted_type = query.get("type", [None])[0]
            wanted_name = query.get("name", [None])[0]
            if wanted_type is not None:
                records = [item for item in records if item["type"] == wanted_type]
            if wanted_name is not None:
                records = [item for item in records if item["name"].lower() == wanted_name.lower()]
            try:
                page = max(1, int(query.get("page", ["1"])[0]))
                per_page = max(1, int(query.get("per_page", ["100"])[0]))
            except ValueError:
                return self._error(400, 6001, "Invalid pagination parameters")
            start = (page - 1) * per_page
            page_records = [dict(item) for item in records[start : start + per_page]]
            total_pages = max(1, math.ceil(len(records) / per_page))
            return self._respond(
                200,
                {
                    "success": True,
                    "errors": [],
                    "messages": [],
                    "result": page_records,
                    "result_info": {
                        "page": page,
                        "per_page": per_page,
                        "count": len(page_records),
                        "total_count": len(records),
                        "total_pages": total_pages,
                    },
                },
            )

        if method == "POST" and len(segments) == 5:
            payload = self._read_payload(body)
            if payload is None:
                return self._error(400, 6001, "Invalid JSON body")
            try:
                record = self._make_record(
                    str(payload["type"]),
                    str(payload["name"]).lower(),
                    str(payload["content"]),
                    int(payload.get("ttl", 1)),
                    bool(payload.get("proxied", False)),
                )
            except (KeyError, TypeError, ValueError):
                return self._error(400, 6001, "Invalid record payload")
            self.records.append(record)
            return self._respond(200, {"success": True, "errors": [], "result": dict(record)})

        if method == "PATCH" and len(segments) == 6:
            payload = self._read_payload(body)
            if payload is None:
                return self._error(400, 6001, "Invalid JSON body")
            for record in self.records:
                if record["id"] == segments[5]:
                    for key in ("type", "name", "content", "ttl", "proxied"):
                        if key in payload:
                            record[key] = payload[key]
                    return self._respond(200, {"success": True, "errors": [], "result": dict(record)})
            return self._error(404, 81044, "Record does not exist.")

        return self._error(405, 10000, "Method not allowed")


def demo_config() -> Config:
    return Config(
        api_token="demo-token-placeholder",
        zone_id=DEMO_ZONE_ID,
        record_names=("home.example.com", "unchanged.example.com", "new.example.com"),
        record_types=("A", "AAAA"),
        ip_source="static",
        static_ips=(DEMO_DESIRED_A, DEMO_DESIRED_AAAA),
        ttl=DEMO_TTL,
        proxied=False,
    )


def run_demo() -> int:
    setup_logging("INFO")
    logger.info(
        "%s %s demo: offline run with example.com data (no network calls, no real credentials)",
        TOOL_NAME,
        VERSION,
    )
    cfg = demo_config()
    resolver = IpResolver("static", static_ips=cfg.static_ips)
    client = CloudflareClient(
        cfg.api_token, cfg.zone_id, transport=DemoCloudflareTransport()
    )
    code = run(cfg, client=client, resolver=resolver)
    logger.info("Demo finished with exit code %d", code)
    return code


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ddns-updater",
        description=(
            "Keep Cloudflare DNS records (A and/or AAAA) pointed at your current IP address. "
            "Configuration comes from environment variables and an optional .env file."
        ),
        epilog=(
            "Exit codes: 0 success, 1 unexpected error, 2 configuration/usage error, "
            "3 IP lookup error, 4 Cloudflare API error."
        ),
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        metavar="PATH",
        help="Load configuration from PATH instead of the .env file next to the script",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Read the current records and report planned changes without writing anything",
    )
    parser.add_argument(
        "--ip",
        action="append",
        default=[],
        metavar="ADDRESS",
        help="Use ADDRESS instead of looking up the current IP; repeat for A and AAAA",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Run a self-contained offline demo using example.com data (no credentials or network)",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    transport: Transport | None = None,
    lookup_transport: Transport | None = None,
    environ: Mapping[str, str] | None = None,
) -> int:
    args = build_parser().parse_args(argv)
    setup_logging("INFO")
    try:
        if args.demo:
            return run_demo()
        env_file = args.env_file if args.env_file is not None else DEFAULT_ENV_FILE
        env = load_environment(env_file, environ=environ, explicit=args.env_file is not None)
        cfg = build_config(env, dry_run=args.dry_run, cli_ips=args.ip)
        setup_logging(cfg.log_level)
        client = None
        if transport is not None:
            client = CloudflareClient(
                cfg.api_token,
                cfg.zone_id,
                timeout=cfg.timeout,
                retries=cfg.retries,
                backoff=cfg.backoff,
                transport=transport,
            )
        return run(cfg, client=client, lookup_transport=lookup_transport)
    except DdnsError as exc:
        logger.error("%s", exc)
        return exc.exit_code
    except KeyboardInterrupt:
        logger.error("Interrupted")
        return 130
    except Exception as exc:  # pragma: no cover - unexpected failure path
        logger.error("Unexpected error: %s: %s", exc.__class__.__name__, _clean_text(exc, 200))
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
