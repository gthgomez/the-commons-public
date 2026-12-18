"""The terminal and the local browser share the same private journals."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory

from ..archive import private_link
from . import lab, panels
from .schema import parse, require


def _read(source):
    if source == "-":
        return sys.stdin.buffer.read(lab.MAX_EXPORT+1)
    with Path(source).open("rb") as stream:
        return stream.read(lab.MAX_EXPORT+1)


def _run(args):
    from ..gui.launcher import workspace_path

    if args.command == "example":
        return panels.example()
    root = workspace_path(args.data_dir)
    if args.command == "start":
        return lab.create(root, panels.example() if args.example else parse(_read(args.input)))
    if args.command == "list":
        return lab.list_programs(root)
    if args.command == "show":
        return lab.get(root, args.id)
    if args.command == "step":
        return lab.apply(root, args.id, args.head, parse(_read(args.input)))
    if args.command == "export":
        require(args.private, "Confirm the private export including supplied data and sealed proposals.")
        raw = lab.export(root, args.id, args.head)
        path = Path(args.output)
        with TemporaryDirectory(dir=path.parent) as staging:
            complete = Path(staging) / "journal"
            with complete.open("xb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            private_link(complete, path)
        return dict(head=args.head, file_sha256=sha256(raw).hexdigest(), size=len(raw))
    return lab.restore(root, _read(args.input), args.head)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="commons recovery", description="Experimental paired investigations with no model calls.")
    parser.add_argument("--data-dir", help="local workspace directory")
    subs = parser.add_subparsers(dest="command", required=True)
    subs.add_parser("example", help="print an editable JSON specimen")
    start = subs.add_parser("start", help="supply two conditions and validation samples")
    data = start.add_mutually_exclusive_group(required=True)
    data.add_argument("--input", help="JSON path, or - for standard input")
    data.add_argument("--example", action="store_true")
    subs.add_parser("list", help="list investigations")
    show = subs.add_parser("show", help="inspect current science, allocation and history")
    step = subs.add_parser("step", help="commit one JSON action")
    export = subs.add_parser("export", help="write a private, complete journal to a new file")
    restore = subs.add_parser("restore", help="check the journal and restore it without overwriting")
    for command in (show, step, export):
        command.add_argument("id")
    for command in (step, export, restore):
        command.add_argument("--head", required=True, help="separately retained journal digest")
    for command in (step, restore):
        command.add_argument("--input", required=True, help="JSON path, or - for standard input")
    export.add_argument("--output", required=True)
    export.add_argument("--private", action="store_true", help="include private data and sealed proposals")
    try:
        result = _run(parser.parse_args(argv))
    except (ValueError, OSError, sqlite3.Error, RuntimeError) as exc:
        print(f"Cannot complete this investigation action. {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True, indent=2))
    return 0
