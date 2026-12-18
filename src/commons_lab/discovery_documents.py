"""Turn untrusted documents into inert, bounded text and descriptive metadata."""
from __future__ import annotations

from html.parser import HTMLParser
import re
import subprocess
import sys
import tempfile
from urllib.parse import quote

from . import strict_json
from .research_sources import _parse_url


def _line(value, limit=256):
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:limit].encode().decode()


class _HTML(HTMLParser):
    """No renderer, linked requests, executable markup or nested document processing."""
    skip = {"script", "noscript", "style", "iframe", "template", "svg", "object"}
    breaks = {"p", "br", "div", "li", "tr", "article", "section", "h1", "h2", "h3", "title"}
    labels = {"article:published_time": "published", "citation_publication_date": "published",
              "citation_author": "author", "author": "author", "citation_title": "title",
              "citation_doi": "study", "og:site_name": "publisher", "citation_publisher": "publisher"}

    def __init__(self):
        super().__init__()
        self.ignored = []
        self.pieces = []
        self.meta = {}
        self.in_title = False

    def handle_starttag(self, tag, attrs):
        if tag in self.skip:
            self.ignored.append(tag)
        if self.ignored:
            return
        if tag == "meta":
            attrs = dict(attrs)
            name = self.labels.get(_line(attrs.get("name") or attrs.get("property")).lower())
            if name:
                self.meta.setdefault(name, _line(attrs.get("content")))
        if tag == "title":
            self.in_title = True
        if tag in self.breaks:
            self.pieces.append("\n")

    def handle_endtag(self, tag):
        if self.ignored:
            if tag == self.ignored[-1]:
                self.ignored.pop()
        elif tag in self.breaks:
            self.pieces.append("\n")
        if tag == "title":
            self.in_title = False

    def handle_data(self, data):
        if not self.ignored:
            self.pieces.append(data)
            if self.in_title:
                self.meta.setdefault("title", _line(data))


def _pdf(raw):
    if sys.platform != "linux" or not raw.startswith(b"%PDF-"):
        raise ValueError("PDF isolation unavailable")
    # Never fall back to an unsandboxed parser. No workspace, home, proc, network
    # or writable host directory. CPU, memory, output file and page ceilings.
    command = [
        "/usr/bin/prlimit", "--cpu=3", "--as=268435456", "--fsize=1048576", "--core=0", "--",
        "/usr/bin/bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--cap-drop", "ALL",
        "--ro-bind", "/lib", "/lib", "--ro-bind-try", "/lib64", "/lib64",
        "--ro-bind", "/usr/lib", "/usr/lib", "--ro-bind-try", "/usr/share/poppler", "/usr/share/poppler",
        "--ro-bind", "/usr/bin/pdftotext", "/bin/pdftotext", "--",
        "/bin/pdftotext", "-enc", "UTF-8", "-l", "25", "-", "-"]
    with tempfile.TemporaryFile() as out:
        try:
            subprocess.run(command, input=raw, stdout=out, stderr=subprocess.DEVNULL,
                           cwd="/", env={}, timeout=5, check=True)
        except (OSError, subprocess.SubprocessError):
            raise ValueError("PDF unavailable or invalid") from None
        out.seek(0)
        return out.read(1_048_576).decode("utf-8")


def extract(mime, raw):
    meta = {}
    if mime == "application/pdf":
        text = _pdf(raw)
    elif mime == "text/html":
        page = _HTML()
        page.feed(raw.decode("utf-8-sig"))
        page.close()
        text = "".join(page.pieces)
        meta = page.meta
    elif mime == "text/plain":
        text = raw.decode("utf-8-sig")
    else:
        raise ValueError("Unsupported document type")
    if "\0" in text:
        raise ValueError("Binary data")
    return meta, text


def _crossref(row):
    doi = _line(row.get("DOI"), 512)
    if not re.fullmatch(r"10\.[0-9]{4,9}/\S+", doi) or doi != row.get("DOI"):
        raise ValueError("Invalid DOI")
    published = (row.get("published") or {}).get("date-parts") or [[]]
    date = "-".join(str(int(x)).zfill(2) for x in published[0][:3])
    authors = [_line(a.get("name")) or _line(" ".join([_line(a.get("given")), _line(a.get("family"))]))
               for a in (row.get("author") or [])[:5]]
    return {"url": "https://doi.org/" + quote(doi, safe="/"),
            "title": _line((row.get("title") or [doi])[0], 300),
            "author": _line(", ".join(authors)), "published": date[:10],
            "publisher": _line(row.get("publisher")), "study": doi}


def candidates(provider, raw):
    value = strict_json.loads(raw.decode())
    if provider == "crossref":
        if value.get("status") != "ok" or value.get("message-type") != "work-list":
            raise ValueError("Unexpected Crossref response")
        rows = value["message"]["items"]
    else:
        rows = value["web"]["results"]
    if not isinstance(rows, list) or len(rows) > 5:
        raise ValueError("Unexpected search size")
    found, excluded, seen = [], 0, set()
    for i, item in enumerate(rows):
        try:
            if provider == "crossref":
                lead = _crossref(item)
            else:
                lead = {"url": item["url"], "title": _line(item.get("title"), 300),
                        "publisher": "", "author": "", "published": "", "study": ""}
            host = _parse_url(lead["url"]).hostname
            if lead["url"] in seen:
                raise ValueError("Duplicate lead")
            seen.add(lead["url"])
            found.append({**lead, "host": host, "rank": i + 1})
        except (ValueError, TypeError, IndexError, KeyError, AttributeError, OverflowError):
            excluded += 1
    if rows and not found:
        raise ValueError("No usable results")
    return found, excluded


def diverse(leads):
    """Use provider relevance order, then prefer distinct named publishers/hosts."""
    chosen, seen = [], set()
    for i, row in enumerate(leads):
        group = (row["publisher"] or row["host"]).casefold().removeprefix("www.")
        if group not in seen:
            chosen.append(i)
            seen.add(group)
    return chosen[:3]


def metadata_text(lead):
    return "\n".join(f"{key.title()}: {lead[key]}" for key in
                     ("title", "author", "publisher", "published", "study") if lead[key])


def passages(text):
    normalized = "\n".join(" ".join(line.split()) for line in text.splitlines() if line.strip())
    if not normalized:
        raise ValueError("No extractable text")
    rows = []
    for line in normalized[:6000].splitlines():
        rows.extend(line[i:i+750] for i in range(0, len(line), 750))
    joined = "\n".join(rows)
    return joined[:6000].splitlines(), len(normalized) > 6000 or len(joined) > 6000
