"""Unit tests for DDNS Updater (standard library only, no real network access)."""

from __future__ import annotations

import contextlib
import http.client
import io
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
from dataclasses import replace
from email.message import Message
from email.utils import formatdate
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import ddns_updater as ddns  # noqa: E402

ZONE_ID = "0123456789abcdef0123456789abcdef"
TOKEN = "test-token-placeholder"
RECORD_ID = "a" * 32
BASE_ENV = {
    "CLOUDFLARE_API_TOKEN": TOKEN,
    "CLOUDFLARE_ZONE_ID": ZONE_ID,
    "DDNS_RECORD_NAME": "home.example.com",
}


def json_response(status: int, payload: dict, headers: dict | None = None) -> ddns.HttpResponse:
    return ddns.HttpResponse(
        status=status,
        headers=headers if headers is not None else {"Content-Type": "application/json"},
        body=json.dumps(payload).encode("utf-8"),
    )


def text_response(status: int, text: str, headers: dict | None = None) -> ddns.HttpResponse:
    return ddns.HttpResponse(status=status, headers=headers or {}, body=text.encode("utf-8"))


def ok(result, result_info: dict | None = None) -> ddns.HttpResponse:
    payload: dict = {"success": True, "errors": [], "result": result}
    if result_info is not None:
        payload["result_info"] = result_info
    return json_response(200, payload)


def api_error(status: int, code: int, message: str, headers: dict | None = None) -> ddns.HttpResponse:
    return json_response(
        status,
        {"success": False, "errors": [{"code": code, "message": message}]},
        headers=headers,
    )


def make_record(
    record_id: str,
    record_type: str,
    name: str,
    content: str,
    ttl: int = 1,
    proxied: bool = False,
) -> dict:
    return {
        "id": record_id,
        "type": record_type,
        "name": name,
        "content": content,
        "ttl": ttl,
        "proxied": proxied,
    }


class FakeTransport:
    """Queue or callback driven transport capturing every request."""

    def __init__(self, responses=None, callback=None):
        self.responses = list(responses or [])
        self.callback = callback
        self.calls: list[dict] = []

    def __call__(self, method, url, headers, body, timeout):
        call = {"method": method, "url": url, "headers": dict(headers), "body": body, "timeout": timeout}
        self.calls.append(call)
        if self.callback is not None:
            return self.callback(call)
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class FakeClient:
    def __init__(self, records=None):
        self.records = list(records or [])
        self.list_calls: list[tuple] = []
        self.create_calls: list[tuple] = []
        self.update_calls: list[tuple] = []

    def list_records(self, record_type, record_name):
        self.list_calls.append((record_type, record_name))
        return list(self.records)

    def create_record(self, record_type, record_name, content, ttl, proxied):
        self.create_calls.append((record_type, record_name, content, ttl, proxied))
        return {"id": "b" * 32}

    def update_record(self, record_id, record_type, record_name, content, ttl, proxied):
        self.update_calls.append((record_id, record_type, record_name, content, ttl, proxied))
        return {"id": record_id}


class ConfigFileTests(unittest.TestCase):
    def test_parse_env_file_supports_comments_export_quotes_and_equals(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text(
                "\n".join(
                    [
                        "# comment",
                        "",
                        "CLOUDFLARE_API_TOKEN=your_cloudflare_api_token",
                        "export DDNS_RECORD_NAME = 'home.example.com' ",
                        'DDNS_STATIC_IP="203.0.113.25,2001:db8::25"',
                        "ODD_VALUE=a=b=c",
                        "HASH_VALUE=abc#def",
                    ]
                ),
                encoding="utf-8",
            )
            values = ddns.parse_env_file(path)
        self.assertEqual(values["CLOUDFLARE_API_TOKEN"], "your_cloudflare_api_token")
        self.assertEqual(values["DDNS_RECORD_NAME"], "home.example.com")
        self.assertEqual(values["DDNS_STATIC_IP"], "203.0.113.25,2001:db8::25")
        self.assertEqual(values["ODD_VALUE"], "a=b=c")
        self.assertEqual(values["HASH_VALUE"], "abc#def")

    def test_parse_env_file_rejects_malformed_lines(self):
        for content in ("NO_EQUALS_SIGN", "1BAD=value", "=value"):
            with self.subTest(content=content), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / ".env"
                path.write_text(content + "\n", encoding="utf-8")
                with self.assertRaises(ddns.ConfigError):
                    ddns.parse_env_file(path)

    def test_environment_overrides_file_and_explicit_missing_file_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text("DDNS_RECORD_NAME=file.example.com\nDDNS_TTL=120\n", encoding="utf-8")
            merged = ddns.load_environment(path, environ={"DDNS_TTL": "300"}, explicit=True)
            self.assertEqual(merged["DDNS_RECORD_NAME"], "file.example.com")
            self.assertEqual(merged["DDNS_TTL"], "300")
            missing = Path(tmp) / "missing.env"
            with self.assertRaises(ddns.ConfigError):
                ddns.load_environment(missing, environ={}, explicit=True)
            self.assertEqual(ddns.load_environment(missing, environ={"A": "B"}), {"A": "B"})

    def test_default_env_file_path_is_next_to_script(self):
        self.assertEqual(ddns.DEFAULT_ENV_FILE, ROOT / ".env")


class BuildConfigTests(unittest.TestCase):
    def test_defaults(self):
        cfg = ddns.build_config(dict(BASE_ENV))
        self.assertEqual(cfg.record_names, ("home.example.com",))
        self.assertEqual(cfg.record_types, ("A",))
        self.assertEqual(cfg.ip_source, "public")
        self.assertEqual(cfg.static_ips, ())
        self.assertEqual(cfg.ttl, 1)
        self.assertFalse(cfg.proxied)
        self.assertFalse(cfg.dry_run)
        self.assertEqual(cfg.timeout, 10.0)
        self.assertEqual(cfg.retries, 3)
        self.assertEqual(cfg.backoff, 1.0)
        self.assertEqual(cfg.log_level, "INFO")
        self.assertEqual(cfg.ipv4_lookup_urls, ddns.DEFAULT_IPV4_LOOKUP_URLS)
        self.assertEqual(cfg.ipv6_lookup_urls, ddns.DEFAULT_IPV6_LOOKUP_URLS)

    def test_normalizes_names_types_and_booleans(self):
        env = dict(
            BASE_ENV,
            DDNS_RECORD_NAME=" Home.Example.COM. , home.example.com,www.example.com ",
            DDNS_RECORD_TYPES="aaaa, a, A",
            DDNS_TTL="120",
            DDNS_PROXIED="Yes",
            DDNS_DRY_RUN="true",
            DDNS_LOG_LEVEL="debug",
            DDNS_RETRIES="5",
            DDNS_RETRY_BACKOFF_SECONDS="0.5",
            DDNS_HTTP_TIMEOUT="3.5",
        )
        cfg = ddns.build_config(env)
        self.assertEqual(cfg.record_names, ("home.example.com", "www.example.com"))
        self.assertEqual(cfg.record_types, ("A", "AAAA"))
        self.assertEqual(cfg.ttl, 120)
        self.assertTrue(cfg.proxied)
        self.assertTrue(cfg.dry_run)
        self.assertEqual(cfg.log_level, "DEBUG")
        self.assertEqual(cfg.retries, 5)
        self.assertEqual(cfg.backoff, 0.5)
        self.assertEqual(cfg.timeout, 3.5)

    def test_invalid_settings_raise_config_error(self):
        cases = [
            ({"CLOUDFLARE_API_TOKEN": ""}, "CLOUDFLARE_API_TOKEN"),
            ({"CLOUDFLARE_API_TOKEN": "has space"}, "CLOUDFLARE_API_TOKEN"),
            ({"CLOUDFLARE_ZONE_ID": "short"}, "CLOUDFLARE_ZONE_ID"),
            ({"DDNS_RECORD_NAME": ""}, "DDNS_RECORD_NAME"),
            ({"DDNS_RECORD_NAME": "*.example.com"}, "Wildcard"),
            ({"DDNS_RECORD_NAME": "bad_name.example.com"}, "invalid DNS name"),
            ({"DDNS_RECORD_NAME": "localhost"}, "invalid DNS name"),
            ({"DDNS_RECORD_TYPES": "CNAME"}, "DDNS_RECORD_TYPES"),
            ({"DDNS_RECORD_TYPES": " , "}, "DDNS_RECORD_TYPES"),
            ({"DDNS_TTL": "30"}, "DDNS_TTL"),
            ({"DDNS_TTL": "abc"}, "DDNS_TTL"),
            ({"DDNS_TTL": "90000"}, "DDNS_TTL"),
            ({"DDNS_PROXIED": "maybe"}, "DDNS_PROXIED"),
            ({"DDNS_DRY_RUN": "sometimes"}, "DDNS_DRY_RUN"),
            ({"DDNS_IP_SOURCE": "magic"}, "DDNS_IP_SOURCE"),
            ({"DDNS_IP_SOURCE": "static"}, "DDNS_STATIC_IP"),
            ({"DDNS_IP_SOURCE": "static", "DDNS_STATIC_IP": "not-an-ip"}, "DDNS_STATIC_IP"),
            (
                {
                    "DDNS_IP_SOURCE": "static",
                    "DDNS_STATIC_IP": "203.0.113.25",
                    "DDNS_RECORD_TYPES": "AAAA",
                },
                "IPv6",
            ),
            ({"DDNS_IPV4_LOOKUP_URLS": "http://insecure.example.test"}, "https"),
            ({"DDNS_HTTP_TIMEOUT": "0"}, "DDNS_HTTP_TIMEOUT"),
            ({"DDNS_RETRIES": "-1"}, "DDNS_RETRIES"),
            ({"DDNS_RETRY_BACKOFF_SECONDS": "-1"}, "DDNS_RETRY_BACKOFF_SECONDS"),
            ({"DDNS_LOG_LEVEL": "LOUD"}, "DDNS_LOG_LEVEL"),
        ]
        for overrides, fragment in cases:
            with self.subTest(overrides=overrides):
                env = dict(BASE_ENV)
                env.update(overrides)
                with self.assertRaises(ddns.ConfigError) as ctx:
                    ddns.build_config(env)
                if fragment is not None:
                    self.assertIn(fragment, str(ctx.exception))

    def test_cli_ip_overrides_source_and_must_cover_every_type(self):
        env = dict(BASE_ENV, DDNS_IP_SOURCE="interface", DDNS_RECORD_TYPES="A,AAAA")
        cfg = ddns.build_config(env, cli_ips=["203.0.113.25", "2001:0db8::25"])
        self.assertEqual(cfg.ip_source, "static")
        self.assertEqual(cfg.static_ips, ("203.0.113.25", "2001:db8::25"))
        with self.assertRaises(ddns.ConfigError) as ctx:
            ddns.build_config(env, cli_ips=["203.0.113.25"])
        self.assertIn("AAAA", str(ctx.exception))
        with self.assertRaises(ddns.ConfigError) as ctx:
            ddns.build_config(env, cli_ips=["not-an-ip"])
        self.assertIn("--ip", str(ctx.exception))

    def test_config_errors_never_echo_the_api_token(self):
        secret_marker = "SUPER_SECRET_TOKEN_VALUE_123"
        env = dict(BASE_ENV, CLOUDFLARE_API_TOKEN=secret_marker, CLOUDFLARE_ZONE_ID="bad")
        with self.assertRaises(ddns.ConfigError) as ctx:
            ddns.build_config(env)
        self.assertNotIn(secret_marker, str(ctx.exception))


class IpParsingTests(unittest.TestCase):
    def test_accepts_plain_text_json_and_whitespace(self):
        self.assertEqual(str(ddns.parse_ip_response("203.0.113.25\n", 4)), "203.0.113.25")
        self.assertEqual(
            str(ddns.parse_ip_response('{"ip": "2001:0DB8::25"}', 6)), "2001:db8::25"
        )
        self.assertEqual(str(ddns.parse_ip_response("  198.51.100.7  ", 4)), "198.51.100.7")

    def test_rejects_invalid_and_mismatched_responses(self):
        bad_inputs = [
            ("", 4),
            ("not-an-ip", 4),
            ("2001:db8::1", 4),
            ("203.0.113.5", 6),
            ('["203.0.113.5"]', 4),
            ('{"address": "203.0.113.5"}', 4),
            ('{"ip": 5}', 4),
            ("203.0.113.5 198.51.100.7", 4),
        ]
        for text, version in bad_inputs:
            with self.subTest(text=text, version=version):
                with self.assertRaises(ValueError):
                    ddns.parse_ip_response(text, version)


class IpResolverTests(unittest.TestCase):
    def test_public_lookup_falls_back_across_urls(self):
        urls = [f"https://lookup{n}.example.test/ip" for n in range(1, 5)]
        transport = FakeTransport(
            [
                ddns.TransportError("dns failure"),
                text_response(503, "unavailable"),
                text_response(200, "10.0.0.5"),
                text_response(200, "93.184.216.34"),
            ]
        )
        resolver = ddns.IpResolver("public", ipv4_lookup_urls=urls, transport=transport)
        self.assertEqual(resolver.resolve("A"), "93.184.216.34")
        self.assertEqual(len(transport.calls), 4)
        for call in transport.calls:
            self.assertEqual(call["method"], "GET")
            self.assertNotIn("Authorization", call["headers"])
            self.assertIn("ddns-updater/", call["headers"]["User-Agent"])

    def test_public_lookup_falls_back_on_wrong_family(self):
        transport = FakeTransport(
            [text_response(200, "2001:db8::1"), text_response(200, '{"ip": "93.184.216.34"}')]
        )
        resolver = ddns.IpResolver(
            "public",
            ipv4_lookup_urls=("https://a.example.test", "https://b.example.test"),
            transport=transport,
        )
        self.assertEqual(resolver.resolve("A"), "93.184.216.34")

    def test_public_lookup_reports_all_failures(self):
        transport = FakeTransport(
            [text_response(200, "192.0.2.10"), ddns.TransportError("timed out")]
        )
        resolver = ddns.IpResolver(
            "public",
            ipv6_lookup_urls=("https://a.example.test", "https://b.example.test"),
            transport=transport,
        )
        with self.assertRaises(ddns.IpLookupError) as ctx:
            resolver.resolve("AAAA")
        message = str(ctx.exception)
        self.assertIn("public IPv6", message)
        self.assertIn("a.example.test", message)
        self.assertIn("b.example.test", message)
        self.assertNotIn("192.0.2.10", message)

    def test_interface_source_uses_probe_for_each_family(self):
        seen: list[int] = []

        def probe(version: int) -> str:
            seen.append(version)
            return "192.168.1.20" if version == 4 else "2001:db8::5"

        resolver = ddns.IpResolver("interface", interface_probe=probe)
        self.assertEqual(resolver.resolve("A"), "192.168.1.20")
        self.assertEqual(resolver.resolve("AAAA"), "2001:db8::5")
        self.assertEqual(seen, [4, 6])

    def test_interface_probe_result_is_validated(self):
        resolver = ddns.IpResolver("interface", interface_probe=lambda version: "2001:db8::5")
        with self.assertRaises(ddns.IpLookupError):
            resolver.resolve("A")
        broken = ddns.IpResolver("interface", interface_probe=lambda version: "garbage")
        with self.assertRaises(ddns.IpLookupError):
            broken.resolve("AAAA")

    def test_static_source_selects_address_by_family(self):
        resolver = ddns.IpResolver("static", static_ips=("203.0.113.25", "2001:db8::25"))
        self.assertEqual(resolver.resolve("A"), "203.0.113.25")
        self.assertEqual(resolver.resolve("AAAA"), "2001:db8::25")
        only_v4 = ddns.IpResolver("static", static_ips=("203.0.113.25",))
        with self.assertRaises(ddns.IpLookupError):
            only_v4.resolve("AAAA")


class CloudflareClientTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(ddns.logger, "handlers", [logging.NullHandler()])
        patcher.start()
        self.addCleanup(patcher.stop)

    def make_client(self, transport, sleeps=None, retries=3, backoff=1.0):
        recorded = sleeps if sleeps is not None else []

        def fake_sleep(seconds):
            recorded.append(seconds)

        client = ddns.CloudflareClient(
            TOKEN,
            ZONE_ID,
            api_base="https://api.cloudflare.com/client/v4",
            timeout=7.5,
            retries=retries,
            backoff=backoff,
            transport=transport,
            sleep=fake_sleep,
        )
        return client, recorded

    def test_list_records_builds_query_and_never_puts_token_in_url(self):
        transport = FakeTransport(
            [ok([make_record(RECORD_ID, "A", "home.example.com", "203.0.113.25")], {"total_pages": 1})]
        )
        client, _ = self.make_client(transport)
        records = client.list_records("A", "home.example.com")
        self.assertEqual(len(records), 1)
        self.assertEqual(len(transport.calls), 1)
        call = transport.calls[0]
        self.assertEqual(call["method"], "GET")
        self.assertIsNone(call["body"])
        self.assertEqual(call["timeout"], 7.5)
        self.assertEqual(call["headers"]["Authorization"], f"Bearer {TOKEN}")
        self.assertEqual(call["headers"]["Content-Type"] if "Content-Type" in call["headers"] else None, None)
        self.assertNotIn(TOKEN, call["url"])
        parts = urllib_split(call["url"])
        self.assertEqual(parts.path, f"/client/v4/zones/{ZONE_ID}/dns_records")
        self.assertEqual(
            parse_query(parts.query),
            {"type": ["A"], "name": ["home.example.com"], "per_page": ["100"], "page": ["1"]},
        )

    def test_list_records_follows_pagination(self):
        transport = FakeTransport(
            [
                ok([make_record("1" * 32, "A", "home.example.com", "203.0.113.25")], {"total_pages": 2}),
                ok([make_record("2" * 32, "A", "home.example.com", "203.0.113.26")], {"total_pages": 2}),
            ]
        )
        client, _ = self.make_client(transport)
        records = client.list_records("A", "home.example.com")
        self.assertEqual([item["id"] for item in records], ["1" * 32, "2" * 32])
        pages = [parse_query(urllib_split(call["url"]).query)["page"][0] for call in transport.calls]
        self.assertEqual(pages, ["1", "2"])

    def test_retries_429_and_5xx_then_succeeds(self):
        transport = FakeTransport(
            [
                api_error(429, 10000, "Rate limited", {"Retry-After": "2"}),
                api_error(503, 10000, "Service unavailable"),
                ok([], {"total_pages": 1}),
            ]
        )
        client, sleeps = self.make_client(transport, retries=2, backoff=1.0)
        self.assertEqual(client.list_records("A", "home.example.com"), [])
        self.assertEqual(len(transport.calls), 3)
        self.assertEqual(sleeps, [2.0, 2.0])

    def test_retry_after_is_capped(self):
        transport = FakeTransport(
            [
                api_error(429, 10000, "Rate limited", {"retry-after": "3600"}),
                ok([], {"total_pages": 1}),
            ]
        )
        client, sleeps = self.make_client(transport, retries=1, backoff=1.0)
        client.list_records("A", "home.example.com")
        self.assertEqual(sleeps, [ddns.MAX_RETRY_AFTER])

    def test_retries_exhausted_raise_cloudflare_error(self):
        transport = FakeTransport([api_error(500, 10000, "Internal error"), api_error(500, 10000, "Internal error")])
        client, sleeps = self.make_client(transport, retries=1, backoff=0.5)
        with self.assertRaises(ddns.CloudflareError) as ctx:
            client.list_records("A", "home.example.com")
        self.assertIn("after 2 attempts", str(ctx.exception))
        self.assertIn("HTTP 500", str(ctx.exception))
        self.assertEqual(sleeps, [0.5])

    def test_client_errors_are_not_retried_and_token_is_not_logged(self):
        transport = FakeTransport([api_error(401, 10000, "Invalid API Token")])
        client, sleeps = self.make_client(transport, retries=3)
        with self.assertRaises(ddns.CloudflareError) as ctx:
            client.list_records("A", "home.example.com")
        message = str(ctx.exception)
        self.assertIn("HTTP 401", message)
        self.assertIn("Invalid API Token", message)
        self.assertNotIn(TOKEN, message)
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(sleeps, [])

    def test_success_false_and_invalid_json_raise(self):
        transport = FakeTransport(
            [
                json_response(200, {"success": False, "errors": [{"code": 1004, "message": "DNS Validation Error"}]}),
                ddns.HttpResponse(status=200, headers={}, body=b"<html>oops</html>"),
            ]
        )
        client, _ = self.make_client(transport)
        with self.assertRaises(ddns.CloudflareError) as ctx:
            client.list_records("A", "home.example.com")
        self.assertIn("DNS Validation Error", str(ctx.exception))
        with self.assertRaises(ddns.CloudflareError) as ctx:
            client.list_records("A", "home.example.com")
        self.assertIn("invalid JSON", str(ctx.exception))

    def test_transport_error_is_retried_for_get(self):
        transport = FakeTransport([ddns.TransportError("connection reset"), ok([], {"total_pages": 1})])
        client, sleeps = self.make_client(transport, retries=3, backoff=1.0)
        client.list_records("A", "home.example.com")
        self.assertEqual(len(transport.calls), 2)
        self.assertEqual(sleeps, [1.0])

    def test_transport_error_is_not_retried_for_create(self):
        transport = FakeTransport([ddns.TransportError("connection reset"), ok({})])
        client, sleeps = self.make_client(transport, retries=3)
        with self.assertRaises(ddns.CloudflareError) as ctx:
            client.create_record("A", "home.example.com", "203.0.113.25", 1, False)
        self.assertIn("1 attempt", str(ctx.exception))
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(sleeps, [])
        self.assertEqual(transport.calls[0]["method"], "POST")
        self.assertEqual(json.loads(transport.calls[0]["body"].decode()), {
            "type": "A",
            "name": "home.example.com",
            "content": "203.0.113.25",
            "ttl": 1,
            "proxied": False,
        })

    def test_create_and_update_send_expected_payloads(self):
        transport = FakeTransport(
            [
                ok(make_record(RECORD_ID, "AAAA", "home.example.com", "2001:db8::25", 120, False)),
                ok(make_record(RECORD_ID, "AAAA", "home.example.com", "2001:db8::26", 120, False)),
            ]
        )
        client, _ = self.make_client(transport)
        client.create_record("AAAA", "home.example.com", "2001:db8::25", 120, False)
        client.update_record(RECORD_ID, "AAAA", "home.example.com", "2001:db8::26", 120, False)
        create_call, update_call = transport.calls
        self.assertEqual(create_call["method"], "POST")
        self.assertEqual(urllib_split(create_call["url"]).path, f"/client/v4/zones/{ZONE_ID}/dns_records")
        self.assertEqual(update_call["method"], "PATCH")
        self.assertEqual(
            urllib_split(update_call["url"]).path,
            f"/client/v4/zones/{ZONE_ID}/dns_records/{RECORD_ID}",
        )
        self.assertEqual(update_call["headers"]["Content-Type"], "application/json")
        self.assertEqual(
            json.loads(update_call["body"].decode()),
            {
                "type": "AAAA",
                "name": "home.example.com",
                "content": "2001:db8::26",
                "ttl": 120,
                "proxied": False,
            },
        )

    def test_update_rejects_invalid_record_id_without_calling_transport(self):
        transport = FakeTransport([])
        client, _ = self.make_client(transport)
        with self.assertRaises(ddns.CloudflareError):
            client.update_record("../bad", "A", "home.example.com", "203.0.113.25", 1, False)
        self.assertEqual(transport.calls, [])

    def test_invalid_zone_id_is_rejected(self):
        with self.assertRaises(ddns.ConfigError):
            ddns.CloudflareClient(TOKEN, "not-a-zone", transport=FakeTransport([]))

    def test_parse_retry_after_variants(self):
        self.assertEqual(ddns._parse_retry_after("5"), 5.0)
        self.assertEqual(ddns._parse_retry_after("0"), 0.0)
        self.assertEqual(ddns._parse_retry_after("-3"), 0.0)
        self.assertIsNone(ddns._parse_retry_after("soon"))
        self.assertIsNone(ddns._parse_retry_after(None))
        future = formatdate(time.time() + 30, usegmt=True)
        parsed = ddns._parse_retry_after(future)
        self.assertIsNotNone(parsed)
        self.assertGreater(parsed, 20.0)
        self.assertLessEqual(parsed, 40.0)


class UrllibTransportTests(unittest.TestCase):
    URL = f"https://api.cloudflare.com/client/v4/zones/{ZONE_ID}/dns_records"

    def test_successful_response_is_returned(self):
        response = mock.MagicMock()
        response.status = 200
        response.headers = {"Content-Type": "application/json"}
        response.read.return_value = b'{"success": true}'
        response.__enter__.return_value = response
        with mock.patch("urllib.request.urlopen", return_value=response) as urlopen:
            result = ddns.urllib_transport("GET", self.URL, {"Authorization": f"Bearer {TOKEN}"}, None, 5.0)
        self.assertEqual(result.status, 200)
        self.assertEqual(result.body, b'{"success": true}')
        request = urlopen.call_args.args[0]
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.full_url, self.URL)
        self.assertEqual(urlopen.call_args.kwargs["timeout"], 5.0)

    def test_http_error_is_converted_to_response(self):
        headers = Message()
        headers["Retry-After"] = "3"
        error = urllib.error.HTTPError(
            self.URL, 429, "Too Many Requests", headers, io.BytesIO(b'{"success": false}')
        )
        with mock.patch("urllib.request.urlopen", side_effect=error):
            result = ddns.urllib_transport("GET", self.URL, {}, None, 5.0)
        self.assertEqual(result.status, 429)
        self.assertEqual(result.headers["Retry-After"], "3")
        self.assertEqual(result.body, b'{"success": false}')

    def test_network_errors_become_transport_errors(self):
        failures = [
            urllib.error.URLError("name resolution failed"),
            TimeoutError("timed out"),
            http.client.BadStatusLine("garbage"),
        ]
        for failure in failures:
            with self.subTest(failure=type(failure).__name__):
                with mock.patch("urllib.request.urlopen", side_effect=failure):
                    with self.assertRaises(ddns.TransportError):
                        ddns.urllib_transport("GET", self.URL, {}, None, 5.0)


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        self.cfg = ddns.build_config(dict(BASE_ENV))

    def test_unchanged_record_is_not_written(self):
        client = FakeClient([make_record(RECORD_ID, "A", "home.example.com", "203.0.113.25")])
        action = ddns.reconcile_record(client, self.cfg, "home.example.com", "A", "203.0.113.25")
        self.assertEqual(action, "unchanged")
        self.assertEqual(client.update_calls, [])
        self.assertEqual(client.create_calls, [])

    def test_ipv6_addresses_are_compared_numerically(self):
        cfg = replace(self.cfg, record_types=("AAAA",))
        client = FakeClient(
            [make_record(RECORD_ID, "AAAA", "home.example.com", "2001:0db8:0000:0000:0000:0000:0000:0025")]
        )
        action = ddns.reconcile_record(client, cfg, "home.example.com", "AAAA", "2001:db8::25")
        self.assertEqual(action, "unchanged")
        self.assertEqual(client.update_calls, [])

    def test_changed_ip_is_updated(self):
        cfg = replace(self.cfg, ttl=120)
        client = FakeClient([make_record(RECORD_ID, "A", "home.example.com", "198.51.100.10", ttl=120)])
        action = ddns.reconcile_record(client, cfg, "home.example.com", "A", "203.0.113.25")
        self.assertEqual(action, "updated")
        self.assertEqual(
            client.update_calls,
            [(RECORD_ID, "A", "home.example.com", "203.0.113.25", 120, False)],
        )

    def test_missing_record_is_created(self):
        client = FakeClient([])
        action = ddns.reconcile_record(client, self.cfg, "home.example.com", "A", "203.0.113.25")
        self.assertEqual(action, "created")
        self.assertEqual(
            client.create_calls, [("A", "home.example.com", "203.0.113.25", 1, False)]
        )
        self.assertEqual(client.update_calls, [])

    def test_ttl_and_proxy_differences_are_applied(self):
        client = FakeClient([make_record(RECORD_ID, "A", "home.example.com", "203.0.113.25", ttl=120)])
        cfg = replace(self.cfg, ttl=300)
        action = ddns.reconcile_record(client, cfg, "home.example.com", "A", "203.0.113.25")
        self.assertEqual(action, "updated")
        self.assertEqual(client.update_calls, [(RECORD_ID, "A", "home.example.com", "203.0.113.25", 300, False)])

        client = FakeClient([make_record(RECORD_ID, "A", "home.example.com", "203.0.113.25", ttl=120)])
        cfg = replace(self.cfg, ttl=300, proxied=True)
        action = ddns.reconcile_record(client, cfg, "home.example.com", "A", "203.0.113.25")
        self.assertEqual(action, "updated")
        self.assertEqual(client.update_calls, [(RECORD_ID, "A", "home.example.com", "203.0.113.25", 1, True)])

        client = FakeClient([make_record(RECORD_ID, "A", "home.example.com", "203.0.113.25", ttl=1, proxied=True)])
        action = ddns.reconcile_record(client, cfg, "home.example.com", "A", "203.0.113.25")
        self.assertEqual(action, "unchanged")
        self.assertEqual(client.update_calls, [])

    def test_dry_run_plans_without_writing(self):
        cfg = replace(self.cfg, ttl=120, dry_run=True)
        client = FakeClient([make_record(RECORD_ID, "A", "home.example.com", "198.51.100.10", ttl=120)])
        action = ddns.reconcile_record(client, cfg, "home.example.com", "A", "203.0.113.25")
        self.assertEqual(action, "would-update")

        client = FakeClient([])
        action = ddns.reconcile_record(client, cfg, "home.example.com", "A", "203.0.113.25")
        self.assertEqual(action, "would-create")

        client = FakeClient([make_record(RECORD_ID, "A", "home.example.com", "203.0.113.25", ttl=120)])
        action = ddns.reconcile_record(client, cfg, "home.example.com", "A", "203.0.113.25")
        self.assertEqual(action, "unchanged")

        self.assertEqual(client.update_calls, [])
        self.assertEqual(client.create_calls, [])

    def test_multiple_matching_records_are_refused(self):
        client = FakeClient(
            [
                make_record("1" * 32, "A", "home.example.com", "198.51.100.10"),
                make_record("2" * 32, "A", "home.example.com", "198.51.100.11"),
            ]
        )
        with self.assertRaises(ddns.CloudflareError) as ctx:
            ddns.reconcile_record(client, self.cfg, "home.example.com", "A", "203.0.113.25")
        self.assertIn("multiple A records", str(ctx.exception))
        self.assertEqual(client.update_calls, [])
        self.assertEqual(client.create_calls, [])

    def test_non_matching_records_are_ignored(self):
        matching = make_record("3" * 32, "A", "home.example.com", "198.51.100.10")
        client = FakeClient(
            [
                make_record("1" * 32, "A", "other.example.com", "198.51.100.10"),
                make_record("2" * 32, "AAAA", "home.example.com", "2001:db8::10"),
                matching,
            ]
        )
        action = ddns.reconcile_record(client, self.cfg, "home.example.com", "A", "203.0.113.25")
        self.assertEqual(action, "updated")
        self.assertEqual(client.update_calls[0][0], "3" * 32)

    def test_record_without_id_is_an_error(self):
        client = FakeClient([{"type": "A", "name": "home.example.com", "content": "198.51.100.10"}])
        with self.assertRaises(ddns.CloudflareError):
            ddns.reconcile_record(client, self.cfg, "home.example.com", "A", "203.0.113.25")


class RunAndCliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.empty_env = self.tmp / "empty.env"
        self.empty_env.write_text("", encoding="utf-8")

    def run_main(self, argv, **kwargs):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = ddns.main(argv, **kwargs)
        return code, out.getvalue() + err.getvalue()

    def test_run_dual_stack_updates_creates_and_reports_success(self):
        cfg = replace(
            ddns.build_config(dict(BASE_ENV)),
            record_names=("home.example.com", "unchanged.example.com", "new.example.com"),
            record_types=("A", "AAAA"),
            ip_source="static",
            static_ips=(ddns.DEMO_DESIRED_A, ddns.DEMO_DESIRED_AAAA),
            ttl=ddns.DEMO_TTL,
        )
        transport = ddns.DemoCloudflareTransport()
        client = ddns.CloudflareClient(cfg.api_token, cfg.zone_id, transport=transport)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = ddns.run(cfg, client=client)
        self.assertEqual(code, ddns.EXIT_OK)
        text = out.getvalue()
        self.assertIn("Updated home.example.com A", text)
        self.assertIn("Updated home.example.com AAAA", text)
        self.assertIn("Created new.example.com A", text)
        self.assertIn("Created new.example.com AAAA", text)
        self.assertIn("Summary: updated=2, created=2, unchanged=2, failed=0", text)
        contents = {(item["type"], item["name"]): item["content"] for item in transport.records}
        self.assertEqual(contents[("A", "home.example.com")], "203.0.113.25")
        self.assertEqual(contents[("AAAA", "home.example.com")], "2001:db8::25")
        self.assertEqual(contents[("A", "new.example.com")], "203.0.113.25")
        self.assertEqual(contents[("AAAA", "new.example.com")], "2001:db8::25")
        self.assertEqual(contents[("A", "unchanged.example.com")], "203.0.113.25")
        self.assertEqual(len(transport.records), 6)

    def test_run_continues_after_one_family_lookup_fails(self):
        env = dict(
            BASE_ENV,
            DDNS_RECORD_TYPES="A,AAAA",
            DDNS_IPV4_LOOKUP_URLS="https://v4.example.test/ip",
            DDNS_IPV6_LOOKUP_URLS="https://v6.example.test/ip",
        )
        cfg = ddns.build_config(env)

        def lookup(call):
            if "v4." in call["url"]:
                return text_response(200, "93.184.216.34")
            raise ddns.TransportError("no IPv6 route")

        lookup_transport = FakeTransport(callback=lookup)
        api_transport = ddns.DemoCloudflareTransport(seed_records=())
        client = ddns.CloudflareClient(cfg.api_token, cfg.zone_id, transport=api_transport)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = ddns.run(cfg, client=client, lookup_transport=lookup_transport)
        self.assertEqual(code, ddns.EXIT_IP)
        text = out.getvalue()
        self.assertIn("public IPv6", text)
        self.assertIn("Created home.example.com A -> 93.184.216.34", text)
        self.assertNotIn("home.example.com AAAA", text)
        self.assertEqual(
            [(item["type"], item["name"], item["content"]) for item in api_transport.records],
            [("A", "home.example.com", "93.184.216.34")],
        )
        self.assertEqual([call["url"] for call in lookup_transport.calls], [
            "https://v4.example.test/ip",
            "https://v6.example.test/ip",
        ])

    def test_run_returns_api_exit_code_when_cloudflare_fails(self):
        cfg = replace(
            ddns.build_config(dict(BASE_ENV)),
            ip_source="static",
            static_ips=("203.0.113.25",),
            retries=0,
        )
        transport = FakeTransport([api_error(403, 10000, "Authentication error")])
        client = ddns.CloudflareClient(cfg.api_token, cfg.zone_id, retries=0, transport=transport)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = ddns.run(cfg, client=client)
        self.assertEqual(code, ddns.EXIT_API)

    def test_run_skips_api_when_no_address_can_be_resolved(self):
        cfg = ddns.build_config(
            dict(
                BASE_ENV,
                DDNS_RECORD_TYPES="A,AAAA",
                DDNS_IPV4_LOOKUP_URLS="https://v4.example.test",
                DDNS_IPV6_LOOKUP_URLS="https://v6.example.test",
            )
        )
        lookup_transport = FakeTransport([ddns.TransportError("offline"), ddns.TransportError("offline")])
        client = FakeClient([])
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = ddns.run(cfg, client=client, lookup_transport=lookup_transport)
        self.assertEqual(code, ddns.EXIT_IP)
        self.assertEqual(client.list_calls, [])
        self.assertEqual(len(lookup_transport.calls), 2)

    def test_demo_mode_runs_offline(self):
        code, text = self.run_main(["--demo"], environ={})
        self.assertEqual(code, ddns.EXIT_OK)
        self.assertIn("offline run with example.com data", text)
        self.assertIn("Updated home.example.com A: 198.51.100.10 -> 203.0.113.25", text)
        self.assertIn("Created new.example.com AAAA -> 2001:db8::25", text)
        self.assertIn("Summary: updated=2, created=2, unchanged=2, failed=0", text)

    def test_cli_dry_run_and_apply_with_ip_override(self):
        env = dict(BASE_ENV, DDNS_RECORD_TYPES="AAAA")
        existing = make_record(RECORD_ID, "AAAA", "home.example.com", "2001:db8::10")

        def api(call):
            if call["method"] == "GET":
                return ok([existing], {"total_pages": 1})
            payload = json.loads(call["body"].decode())
            return ok(make_record(RECORD_ID, "AAAA", payload["name"], payload["content"], payload["ttl"], payload["proxied"]))

        transport = FakeTransport(callback=api)
        code, text = self.run_main(
            ["--env-file", str(self.empty_env), "--dry-run", "--ip", "2001:db8::25"],
            environ=env,
            transport=transport,
        )
        self.assertEqual(code, ddns.EXIT_OK)
        self.assertIn("[dry-run] Would update home.example.com AAAA: 2001:db8::10 -> 2001:db8::25", text)
        self.assertEqual([call["method"] for call in transport.calls], ["GET"])

        transport = FakeTransport(callback=api)
        code, text = self.run_main(
            ["--env-file", str(self.empty_env), "--ip", "2001:db8::25"],
            environ=env,
            transport=transport,
        )
        self.assertEqual(code, ddns.EXIT_OK)
        self.assertEqual([call["method"] for call in transport.calls], ["GET", "PATCH"])
        self.assertIn("Updated home.example.com AAAA", text)

    def test_cli_never_prints_token_when_api_rejects_it(self):
        secret_marker = "SUPER_SECRET_TOKEN_VALUE_456"
        env = dict(BASE_ENV, CLOUDFLARE_API_TOKEN=secret_marker, DDNS_IP_SOURCE="static", DDNS_STATIC_IP="203.0.113.25", DDNS_RETRIES="0")
        transport = FakeTransport([api_error(401, 10000, "Invalid API Token")])
        code, text = self.run_main(
            ["--env-file", str(self.empty_env)], environ=env, transport=transport
        )
        self.assertEqual(code, ddns.EXIT_API)
        self.assertIn("HTTP 401", text)
        self.assertNotIn(secret_marker, text)

    def test_cli_missing_configuration_and_missing_env_file_exit_2(self):
        code, text = self.run_main(["--env-file", str(self.empty_env)], environ={})
        self.assertEqual(code, ddns.EXIT_CONFIG)
        self.assertIn("CLOUDFLARE_API_TOKEN", text)

        missing = self.tmp / "missing.env"
        code, text = self.run_main(["--env-file", str(missing)], environ=dict(BASE_ENV))
        self.assertEqual(code, ddns.EXIT_CONFIG)
        self.assertIn("Environment file not found", text)

    def test_cli_rejects_bad_arguments_with_exit_2(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                ddns.main(["--not-a-real-flag"], environ={})
        self.assertEqual(ctx.exception.code, 2)


class SubprocessTests(unittest.TestCase):
    def run_script(self, *args, env=None):
        return subprocess.run(
            [sys.executable, str(ROOT / "ddns_updater.py"), *args],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_demo_runs_as_script(self):
        result = self.run_script("--demo")
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertIn("Created new.example.com A -> 203.0.113.25", result.stdout)
        self.assertIn("unchanged=2", result.stdout)

    def test_version_flag(self):
        result = self.run_script("--version")
        self.assertEqual(result.returncode, 0)
        self.assertIn(ddns.VERSION, result.stdout)

    def test_missing_configuration_exits_with_code_2(self):
        env = {key: value for key, value in os.environ.items() if not key.startswith(("CLOUDFLARE_", "DDNS_"))}
        with tempfile.TemporaryDirectory() as tmp:
            empty = Path(tmp) / "empty.env"
            empty.write_text("", encoding="utf-8")
            result = self.run_script("--env-file", str(empty), env=env)
        self.assertEqual(result.returncode, 2)
        self.assertIn("CLOUDFLARE_API_TOKEN", result.stderr)


def urllib_split(url: str):
    from urllib.parse import urlsplit

    return urlsplit(url)


def parse_query(query: str):
    from urllib.parse import parse_qs

    return parse_qs(query, keep_blank_values=True)


if __name__ == "__main__":
    unittest.main()
