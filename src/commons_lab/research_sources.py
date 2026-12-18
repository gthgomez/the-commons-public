"""Capture bounded primary evidence from an immutable, owner-supplied list."""

from __future__ import annotations

from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import http.client
import ipaddress
import json
from pathlib import Path
import re
import socket
import ssl
import subprocess
import sys
import time
from urllib.parse import urlsplit
from urllib.request import getproxies, proxy_bypass

from .evidence import MAX_SOURCE_BYTES
from .study import _id

MAX_SOURCES = 8
MAX_MIRRORS = 3
SOCKET_TIMEOUT_SECONDS = 4
DOWNLOAD_DEADLINE_SECONDS = 12
MAX_RETRY_DELAY_SECONDS = 5
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_TUNNEL_FAILURE = re.compile(r"Tunnel connection failed: (\d{3})\b")
PROVENANCE = ("document", "version", "publisher", "study", "dataset", "effective", "rights")
_SOURCE_FIELDS = {"id", "urls", "sha256", "text", *PROVENANCE}


def _provenance(row):
    result = {key: row[key] for key in PROVENANCE if key in row}
    for key, value in result.items():
        if (not isinstance(value, str) or not 1 <= len(value) <= 256
                or value.strip() != value or not value.isprintable()):
            raise ValueError("invalid source provenance")
        if key == "effective" and date.fromisoformat(value).isoformat() != value:
            raise ValueError("expected YYYY-MM-DD effective date")
    return result


def _parse_url(url):
    if (not isinstance(url, str) or not 1 <= len(url) <= 2048
            or any(ord(char) <= 32 or ord(char) >= 127 or char in "\\#" for char in url)):
        raise ValueError("source URL must be a public HTTPS URL without credentials or fragments")
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        raise ValueError("invalid source URL") from None
    labels = host.split(".")
    if (parts.scheme != "https" or port not in (None, 443)
            or parts.username is not None or parts.password is not None
            or len(labels) < 2 or not labels[-1][0:1].isalpha()
            or not all(_DNS_LABEL.fullmatch(label) for label in labels)
            or host.endswith((".localhost", ".local", ".internal", ".home.arpa"))
            or host == "home.arpa"):
        raise ValueError("source URL must be a public HTTPS URL without credentials or fragments")
    return parts


def _parse_source(row):
    if (not isinstance(row, dict) or row.keys() - _SOURCE_FIELDS
            or not _id(row.get("id")) or not isinstance(row.get("sha256"), str)
            or not _DIGEST.fullmatch(row["sha256"])):
        raise ValueError("every registered source needs an ID and lowercase SHA-256 pin")
    urls = row.get("urls")
    if not isinstance(urls, list) or not 1 <= len(urls) <= 1 + MAX_MIRRORS:
        raise ValueError("every registered source needs a primary HTTPS URL and up to three mirrors")
    for url in urls:
        _parse_url(url)
    if len(set(urls)) != len(urls):
        raise ValueError("registered source URLs must be unique")
    parsed = {"id": row["id"], "urls": list(urls), "sha256": row["sha256"]}
    parsed.update(_provenance(row))
    if "text" in row:
        value = row["text"]
        if not isinstance(value, str) or not value:
            raise ValueError("registered text source must be nonempty UTF-8")
        try:
            data = value.encode("utf-8")
        except UnicodeError:
            raise ValueError("registered text source must be nonempty UTF-8") from None
        if len(data) > MAX_SOURCE_BYTES or hashlib.sha256(data).hexdigest() != row["sha256"]:
            raise ValueError("registered text source exceeds the byte limit or does not match its pin")
        parsed["text"] = value
    return parsed


def parse_sources(rows) -> list[dict]:
    """Copy and validate an owner registration without reading any source."""
    if not isinstance(rows, list) or len(rows) > MAX_SOURCES:
        raise ValueError(f"sources must be a list of up to {MAX_SOURCES} registered records")
    parsed = [_parse_source(row) for row in rows]
    if len({row["id"] for row in parsed}) != len(parsed):
        raise ValueError("registered source IDs must be unique")
    return parsed


def validate_source_record(descriptor, record):
    """Bind a captured record to the immutable registration before reusing it."""
    descriptor = _parse_source(descriptor)
    urls = descriptor["urls"]
    if not isinstance(record, dict) or record.get("origin") not in urls:
        raise ValueError("captured source origin is outside its registration")
    if _provenance(record) != _provenance(descriptor):
        raise ValueError("captured source provenance differs from its registration")
    if record.get("trusted") is False:
        if (record.get("status") != "unavailable" or record.get("origin_status") != "unretrieved"
                or record.get("text") is not None or record.get("sha256") is not None
                or record["origin"] != urls[0] or "text" in descriptor):
            raise ValueError("invalid captured evidence gap")
        return
    if "text" in descriptor:
        expected_origin = "owner_supplied"
        if record["origin"] != urls[0]:
            raise ValueError("owner-supplied source must retain its registered origin")
    else:
        expected_origin = "https_retrieved"
    if (record.get("trusted") is not True or record.get("status") != "captured"
            or record.get("origin_status") != expected_origin or record.get("sha256") != descriptor["sha256"]
            or not isinstance(record.get("text"), str) or not 1 <= len(record["text"]) <= MAX_SOURCE_BYTES):
        raise ValueError("captured source identity differs from its registration")
    data = record["text"].encode("utf-8")
    if not data or len(data) > MAX_SOURCE_BYTES or hashlib.sha256(data).hexdigest() != descriptor["sha256"]:
        raise ValueError("captured source bytes differ from their registered pin")


class _CaptureFailure(Exception):
    def __init__(self, status, *, http_status=None, retry_after=None):
        self.status = status
        self.http_status = http_status
        self.retry_after = retry_after
        super().__init__(status)


def _public_addresses(host):
    try:
        records = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        status = "temporary_failure" if exc.errno == socket.EAI_AGAIN else "unresolved_host"
        raise _CaptureFailure(status) from None
    addresses = set()
    for record in records:
        address = ipaddress.ip_address(record[4][0])
        if (not address.is_global or address.is_multicast or address.is_reserved
                or (address.version == 6 and (address.is_site_local or address.ipv4_mapped
                                               or address.sixtofour or address.teredo))):
            raise _CaptureFailure("non_public_address")
        addresses.add(address)
    if not addresses:
        raise _CaptureFailure("unresolved_host")
    return sorted(addresses, key=lambda address: (address.version, int(address)))


def _connection(host, *, single=False):
    # Resolve once and use only those checked addresses. Preserve the URL host
    # for TLS authentication and HTTP Host even when tunnelling via a proxy.
    addresses = _public_addresses(host)
    proxy_url = None if proxy_bypass(host) else getproxies().get("https")
    proxy = None
    if proxy_url:
        try:
            proxy = urlsplit(proxy_url)
            proxy_port = proxy.port or 80
        except ValueError:
            raise _CaptureFailure("unsupported_proxy") from None
        if proxy.scheme != "http" or not proxy.hostname or proxy.username is not None:
            raise _CaptureFailure("unsupported_proxy")
    context = ssl.create_default_context()
    for address in addresses[:1 if single else 4]:
        if proxy:
            connection = http.client.HTTPConnection(proxy.hostname, proxy_port, timeout=SOCKET_TIMEOUT_SECONDS)
            target = f"[{address}]" if address.version == 6 else str(address)
            connection.set_tunnel(target, 443)
        else:
            connection = http.client.HTTPConnection(str(address), 443, timeout=SOCKET_TIMEOUT_SECONDS)
        try:
            connection.connect()
            connection.sock = context.wrap_socket(connection.sock, server_hostname=host)
            return connection
        except ssl.SSLCertVerificationError:
            connection.close()
            raise _CaptureFailure("tls_verification_failed") from None
        except OSError as exc:
            connection.close()
            # http.client reports an HTTP CONNECT rejection as an OSError.
            rejected = _TUNNEL_FAILURE.match(str(exc)) if proxy else None
            if rejected and int(rejected[1]) in {401, 403, 407}:
                raise _CaptureFailure("permission_denied", http_status=int(rejected[1])) from None
            if single and rejected:
                raise _CaptureFailure("proxy_refused", http_status=int(rejected[1])) from None
        except http.client.HTTPException:
            connection.close()
    raise _CaptureFailure("temporary_failure")


def _retry_seconds(value):
    if not value:
        return None
    if value.isascii() and value.isdecimal():
        digits = value.lstrip("0") or "0"
        return int(digits) if len(digits) <= 12 else 10**12
    try:
        then = parsedate_to_datetime(value)
        if then.tzinfo is not None:
            return max(0, (then - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        pass
    return None


def _read_url(url, *, limit=MAX_SOURCE_BYTES, accepted=None, extra_headers=None):
    parts = _parse_url(url)
    target = parts.path or "/"
    if parts.query:
        target += "?" + parts.query
    connection = _connection(parts.hostname, single=True) if accepted else _connection(parts.hostname)
    try:
        connection.request("GET", target, headers={
            **(extra_headers or {}), "Host": parts.hostname, "Accept-Encoding": "identity", "Connection": "close",
            "User-Agent": "The-Commons-evidence-capture/1",
        })
        with connection.getresponse() as response:
            status = response.status
            if 300 <= status < 400:
                raise _CaptureFailure("redirect_refused", http_status=status)
            if status in {404, 410}:
                raise _CaptureFailure("missing", http_status=status)
            if status in {401, 403, 407}:
                raise _CaptureFailure("permission_denied", http_status=status)
            if status in {408, 425, 429, 500, 502, 503, 504}:
                raise _CaptureFailure("temporary_failure", http_status=status,
                                      retry_after=_retry_seconds(response.getheader("Retry-After")))
            if status != 200:
                raise _CaptureFailure("unexpected_http_status", http_status=status)
            if response.getheader("Content-Encoding", "identity").lower() != "identity":
                raise _CaptureFailure("unsupported_encoding")
            if accepted:
                mime = response.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
                if mime not in accepted:
                    raise _CaptureFailure("unsupported_media_type", http_status=status)
            expected_size = response.length
            if expected_size is not None and expected_size > limit:
                raise _CaptureFailure("size_limit")
            data = response.read(limit + 1)
            if expected_size is not None and len(data) != expected_size:
                raise _CaptureFailure("temporary_failure")
    except (OSError, http.client.HTTPException):
        raise _CaptureFailure("temporary_failure") from None
    finally:
        connection.close()
    if len(data) > limit:
        raise _CaptureFailure("size_limit")
    return (mime, data) if accepted else data


def _download(url):
    # A socket inactivity timeout does not bound DNS or a slow response that
    # keeps delivering bytes. The child has no persistent side effects.
    package_root = Path(__file__).resolve().parent.parent
    entrypoint = ("import runpy\nimport sys\nsys.path.insert(0, sys.argv[1])\n"
                  "runpy.run_module('commons_lab.research_sources', run_name='__main__')")
    try:
        result = subprocess.run([sys.executable, "-I", "-c", entrypoint, str(package_root)],
                                input=url.encode("ascii"), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=DOWNLOAD_DEADLINE_SECONDS, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise _CaptureFailure("temporary_failure") from None
    if result.returncode == 0:
        return result.stdout
    if result.returncode == 1:
        status, http_status, retry_after = json.loads(result.stdout)
        raise _CaptureFailure(status, http_status=http_status, retry_after=retry_after)
    raise _CaptureFailure("capture_failure")


def _capture_url(url, pin):
    start = time.monotonic()
    attempt = {"url": url, "sha256": None}
    source_text = None
    try:
        data = _download(url)
        attempt["sha256"] = hashlib.sha256(data).hexdigest()
        if attempt["sha256"] != pin:
            attempt["status"] = "pin_mismatch"
        elif data:
            source_text = data.decode("utf-8")
            attempt["status"] = "captured"
        else:
            attempt["status"] = "empty_source"
    except UnicodeError:
        attempt["status"] = "invalid_utf8"
    except _CaptureFailure as exc:
        attempt.update(status=exc.status, http_status=exc.http_status, retry_after_seconds=exc.retry_after)
    attempt["elapsed_ms"] = round((time.monotonic() - start) * 1000)
    return attempt, source_text


def capture_source(row, *, retrieve=None) -> dict:
    """Retrieve an authorized immutable input or retain the evidence gap."""
    row = _parse_source(row)
    primary = row["urls"][0]
    pin = row["sha256"]
    attempts = []
    if "text" in row:
        return {**_provenance(row), "sha256": pin, "origin": primary, "text": row["text"], "trusted": True,
                "status": "captured", "origin_status": "owner_supplied", "attempts": attempts}
    def capture(url):
        if retrieve is None:
            return _capture_url(url, pin)
        return retrieve(row, url, len(attempts), _capture_url)

    deferred_hosts = set()
    for url in row["urls"]:
        host = _parse_url(url).hostname
        if host in deferred_hosts:
            attempts.append({"url": url, "status": "retry_deferred", "sha256": None})
            continue
        attempt, source_text = capture(url)
        attempts.append(attempt)
        delay = attempt.get("retry_after_seconds")
        if attempt["status"] == "temporary_failure" and (delay is None or delay <= MAX_RETRY_DELAY_SECONDS):
            time.sleep(1 if delay is None else delay)
            attempt, source_text = capture(url)
            attempts.append(attempt)
        if attempt["status"] in {"unknown", "paused"}:
            break  # never repeat a request after a crash, even on a mirror
        if source_text is not None:
            return {**_provenance(row), "sha256": pin, "origin": url, "text": source_text, "trusted": True,
                    "status": "captured", "origin_status": "https_retrieved", "attempts": attempts}
        if (attempt.get("retry_after_seconds") or 0) > 0:
            deferred_hosts.add(host)
    return {**_provenance(row), "sha256": None, "origin": primary, "text": None, "trusted": False,
            "status": "unavailable", "origin_status": "unretrieved", "attempts": attempts}


def capture_sources(rows) -> dict[str, dict]:
    """Capture every registered source, including gaps for failed sources."""
    return {row["id"]: capture_source(row) for row in parse_sources(rows)}


if __name__ == "__main__":
    try:
        url = sys.stdin.buffer.read(2049).decode("ascii")
        sys.stdout.buffer.write(_read_url(url))
    except _CaptureFailure as failure:
        print(json.dumps([failure.status, failure.http_status, failure.retry_after]))
        sys.exit(1)
    except (OSError, ValueError):
        sys.exit(2)


def inspect_local(item, provenance=None):
    """Freeze a local UTF-8 input. Never interpret embedded actions or fetch links."""
    from . import analysis
    text = item["text"]
    raw = text.encode()
    if not 0 < len(raw) <= 24000 or "\0" in text:
        raise ValueError("Choose a nonempty UTF-8 excerpt of at most 24 KB.")
    name = item["name"]
    fmt = name.rsplit(".", 1)[-1].lower()
    record = {"name": name, "text": text, "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest(),
              "origin": "local supply", "parser": "commons-local/1", "format": "text",
              "rights": "private", "coverage": "all supplied bytes"}
    if fmt == "csv":
        table = analysis._parse_csv(text, "local CSV")
        if not table.rows:
            raise ValueError("CSV needs at least one data row.")
        transformed = analysis.canonical_bytes([table.header, *table.rows])
        record.update(format="csv", columns=table.header, rows=table.rows)
    elif fmt == "json":
        value = analysis._parse_json_text(text, "local JSON")
        transformed = analysis.canonical_bytes(value)
        record.update(format="json")
    else:
        transformed = text.replace("\r\n", "\n").replace("\r", "\n").encode()
    record["transformed_sha256"] = hashlib.sha256(transformed).hexdigest()
    for key in ("publisher", "document", "study", "dataset", "effective", "version", "host"):
        v = (provenance or {}).get(key, "")
        if not isinstance(v, str) or len(v) > 128:
            raise ValueError("Invalid source provenance.")
        record[key] = v.strip()
    return record


def discover(query, *, destinations, grant, search, fetch, capture_grant=None, retrieve=None):
    """Bounded discovery adapter. No default network client or implicit opt-in.

    The transport must resolve safe public addresses and reject redirects.
    Metadata results remain leads until captured under a separate byte pin.
    """
    if not isinstance(query, str) or not 1 <= len(query.strip()) <= 300:
        raise ValueError("Supply a bounded search query.")
    if not isinstance(destinations, list) or not 1 <= len(destinations) <= 5:
        raise ValueError("Review one to five destinations.")
    if grant != {"purpose": "discover", "query": query, "urls": destinations, "max_results": 5}:
        raise ValueError("Review exact search scope before discovery.")
    for url in destinations:
        _parse_url(url)
    if not isinstance(fetch, dict) or any(u not in destinations for u in fetch):
        raise ValueError("Capture requested outside the reviewed search.")
    if fetch:
        consent = {"purpose": "capture", "pins": fetch, "max_requests": len(fetch),
                   "max_bytes_each": MAX_SOURCE_BYTES}
        if (json.dumps(capture_grant, sort_keys=True) != json.dumps(consent, sort_keys=True)
                or not callable(retrieve)):
            raise ValueError("Authorize the exact capture pins and transport separately.")
        for url, pin in fetch.items():
            _parse_source({"id": "lead", "urls": [url], "sha256": pin})
    from itertools import islice
    rows, seen = [], set()
    for index, lead in enumerate(islice(search(query, tuple(destinations)), 5)):
        if not isinstance(lead, dict):
            rows.append({"state": "excluded", "reason": "malformed lead"})
            continue
        url = lead.get("url")
        if url not in destinations or url in seen:
            rows.append({"state": "excluded", "reason": "duplicate or outside approved scope"})
            continue
        seen.add(url)
        row = {"state": "lead", "url": url, "title": str(lead.get("title", ""))[:300]}
        # Only caller-supplied pins authorize capture. Search text cannot grant access.
        if url in fetch:
            pin = fetch[url]
            try:
                # The caller supplies a single-request transport. No hidden retry,
                # credential fallback, mirror selection or live network default.
                origin, raw = retrieve(url, MAX_SOURCE_BYTES)
                if origin != url or not isinstance(raw, bytes) or not 1 <= len(raw) <= MAX_SOURCE_BYTES:
                    raise ValueError("Invalid capture response.")
                if hashlib.sha256(raw).hexdigest() != pin:
                    row.update(state="changed", reason="content differs from reviewed pin")
                else:
                    text = raw.decode("utf-8")
                    if "\0" in text:
                        raise ValueError("Binary input.")
                    row.update(state="captured", capture={"sha256": pin, "text": text,
                               "origin": url, "bytes": len(raw), "trusted": False,
                               "admission": "requires contextual review"})
            except (ValueError, OSError):
                row.update(state="unavailable", reason="invalid pin or unavailable origin")
        rows.append(row)
    return {"grant": grant, "leads": rows, "cost": None}
