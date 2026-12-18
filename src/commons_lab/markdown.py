"""Render supplied data as inline text without enabling active Markdown."""
from __future__ import annotations

import re

_MARKUP = re.compile(r"[!#&()*+<=>@\[\\\]^`_{|}~\x00-\x1f\x7f]|:(?=//)|(?i:(?<=www)\.)|^-(?= )")


def literal(value):
    """For display only. Keep original bytes separately in the private record."""
    return _MARKUP.sub(lambda m: f"&#{ord(m.group())};", " ".join(str(value).split()))
