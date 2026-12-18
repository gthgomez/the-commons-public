"""Discovery network boundary. One GET, no redirects, retries, cookies or ambient auth."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from urllib.parse import urlencode

from .research_sources import _CaptureFailure, _parse_url, _read_url

LIMIT = 1_000_000
SECONDS = 12
TYPES = {
    "crossref": ("application/json", "application/vnd.crossref-api-message+json"),
    "brave": ("application/json",),
    "article": ("text/html", "text/plain", "application/pdf"),
}


def endpoint(provider, query):
    if provider == "crossref":
        return "https://api.crossref.org/works?" + urlencode({"query": query, "rows": 5})
    if provider == "brave":
        return "https://api.search.brave.com/res/v1/web/search?" + urlencode(
            {"q": query, "count": 5, "result_filter": "web", "text_decorations": "false"})
    raise ValueError("Unknown search provider")


def key_path(workspace):
    path = Path(os.environ.get("COMMONS_BRAVE_KEY_FILE", ""))
    if not path.is_absolute() or path.drive.startswith("\\") or path.is_symlink():
        raise ValueError("Configure a private Brave key file.")
    path = path.resolve(strict=True)
    info = path.stat()
    if (path.is_relative_to(workspace.resolve()) or not stat.S_ISREG(info.st_mode)
            or not 1 <= info.st_size <= 512 or info.st_nlink != 1
            or os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077)):
        raise ValueError("Check Brave key file location and permissions.")
    return path


def _request(url, provider, key):
    parts = _parse_url(url)
    if provider != "article":
        expected = _parse_url(endpoint(provider, "test"))
        if (parts.netloc, parts.path) != (expected.netloc, expected.path):
            raise _CaptureFailure("invalid_search_origin")
    headers = {"Accept": ", ".join(TYPES[provider])}
    if provider == "brave":
        if not key or not key.isascii() or not key.isprintable():
            raise _CaptureFailure("invalid_key")
        headers["X-Subscription-Token"] = key
    return _read_url(url, limit=LIMIT, accepted=TYPES[provider], extra_headers=headers)


def fetch(url, provider, workspace):
    # A clock limit must also bound name resolution and slow response streams.
    # No key, query or URL on the command line. Forward only system transport settings.
    env = {k: v for k, v in os.environ.items()
           if k.upper() in {"WINDIR", "SYSTEMROOT", "HTTPS_PROXY", "NO_PROXY",
                            "SSL_CERT_FILE", "SSL_CERT_DIR"}}
    if any("@" in v for k, v in env.items() if k.upper() == "HTTPS_PROXY"):
        raise _CaptureFailure("unsupported_proxy")
    key = ""
    if provider == "brave":
        try:
            with key_path(workspace).open("rb") as f:
                key = f.read(513).decode("ascii").strip()
        except (OSError, ValueError):
            raise _CaptureFailure("key_unavailable") from None
    script = ("import runpy,sys; sys.path.insert(0,sys.argv[1]); "
              "runpy.run_module('commons_lab.discovery_transport',run_name='__main__')")
    proc = subprocess.run(
        [sys.executable, "-I", "-c", script, str(Path(__file__).resolve().parents[1])],
        input=json.dumps([url, provider, key]).encode(), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=SECONDS)
    if proc.returncode == 2:
        error, status = json.loads(proc.stdout)
        raise _CaptureFailure(error, http_status=status)
    if proc.returncode:
        raise OSError("Unknown retrieval outcome")
    mime, data = proc.stdout.split(b"\n", 1)
    return mime.decode("ascii"), data


if __name__ == "__main__":
    try:
        mime, data = _request(*json.load(sys.stdin.buffer))
        sys.stdout.buffer.write(mime.encode("ascii") + b"\n" + data)
    except _CaptureFailure as exc:
        print(json.dumps([exc.status, exc.http_status]))
        sys.exit(2)
