"""Small auditable CLI; paid activity is opt-in."""
from __future__ import annotations
import argparse
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory

from .collective import Collective
from .markdown import literal
from .portable import PortableBroker
from .providers import CodexBroker, MockBroker, OpenRouterBroker
from .schema import load_config
from .store import CommonsStore

ROOT = Path(__file__).resolve().parents[2]
_SOURCE_CONFIG = ROOT / "config" / "researchers.json"
DEFAULT_CONFIG = _SOURCE_CONFIG if _SOURCE_CONFIG.is_file() else Path(__file__).resolve().parent / "resources" / "researchers.json"


def _visible_report(result):
    rd = result["round"]
    expected = {a["id"] for a in rd["agents"]}
    proposals = [a["author"] for a in result["artifacts"] if a["kind"] == "proposal"]
    if expected == set(proposals) and len(expected) == len(proposals):
        return result
    return {**result, "artifacts": [],
            "omissions": "Artifacts sealed until every independent proposal is committed."}


def markdown_report(result: dict) -> str:
    result = _visible_report(result)
    rd = result["round"]
    demo = rd["mode"] == "demo"
    lines = [f"# The Commons — Round {literal(rd['id'])}", "",
             f"**Status:** {literal(rd['status'])} | **Mode:** {literal(rd['mode'])} | **Created:** {literal(rd['created_at'])}", ""]
    if demo:
        lines += ["**SIMULATED ONLY — no AI research, real browsing, experiments, or verification occurred.**", ""]
    elif rd["mode"] == "imported":
        lines += ["**Imported research records. The runtime replayed operator-supplied artifacts.**", ""]
    else:
        lines += ["**Agent-reported claims are UNVERIFIED until externally reproduced.**", ""]
    if result.get("omissions"):
        lines += [literal(result["omissions"]), ""]
    lines += ["## Charter", "", literal(rd["charter"]), "", "## Independent research agendas", ""]
    for row in result["artifacts"]:
        if row["kind"] == "proposal":
            p = row["payload"]
            lines += [f"### {literal(row['author'])} — {literal(p['title'])}", f"Question: {literal(p['question'])}",
                      f"Hypothesis: {literal(p['hypothesis'])}", f"Why worthy: {literal(p['why_worthy'])}",
                      f"Falsification: {literal(p['falsification_test'])}", f"Next: {literal(p['next_step'])}", ""]
    lines += ["## Peer challenges", ""]
    for row in result["artifacts"]:
        if row["kind"] == "critique":
            c = row["payload"]
            lines += [f"### {literal(row['author'])} critiques proposal {literal(row['target'])}",
                      f"Objection: {literal(c['strongest_objection'])}", f"Missing evidence: {literal(c['missing_evidence'])}",
                      f"Discriminating test: {literal(c['discriminating_test'])}",
                      f"Alternative: {literal(c['alternative_explanation'])}", ""]
    lines += ["## Self-directed investigations", ""]
    for row in result["artifacts"]:
        if row["kind"] == "finding":
            f = row["payload"]
            lines += [f"### {literal(row['author'])} (UNVERIFIED)",
                      f"Summary: {literal(f['summary'])}", f"Method: {literal(f['method'])}",
                      f"Reported result: {literal(f['result'])}", f"Limitations: {literal(f['limitations'])}",
                      f"Next question: {literal(f['next_question'])}", ""]
            for source in f["sources"]:
                lines.append(f"- Agent-reported, unchecked source: {literal(source['url'])} — {literal(source['supports'])}")
    attempts = result["attempts"]
    total_reported = sum(a["reported_cost_usd"] for a in attempts if a["reported_cost_usd"] is not None)
    missing_cost = sum(a["reported_cost_usd"] is None and not demo for a in attempts)
    reported_any = any(a["reported_cost_usd"] is not None for a in attempts)
    if missing_cost and not reported_any:
        cost_line = "Provider-reported cost: unknown (no attempt reported a cost)"
    elif missing_cost:
        cost_line = f"Provider-reported cost subtotal: ${total_reported:.6f} (some attempts missing)"
    else:
        cost_line = f"Provider-reported cost total: ${total_reported:.6f}"
    lines += ["", "## Execution accounting", "",
              f"Attempts: {len(attempts)} ({literal(rd['mode'])})", cost_line,
              f"Attempts missing a provider-reported cost: {missing_cost}",
              "Web-tool invocations and their costs may not be independently countable from this record."]
    return "\n".join(lines).rstrip() + "\n"


def export_report(result: dict, output: Path) -> Path:
    json_path = output.with_suffix(".json")
    if output.suffix.lower() == ".json":
        raise ValueError("choose a Markdown output path distinct from the JSON companion")
    result = _visible_report(result)
    data = json.dumps(result, indent=2, ensure_ascii=False).encode("utf-8")
    markdown = markdown_report(result) + f"\nExport JSON SHA-256: {hashlib.sha256(data).hexdigest()}\n"
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".commons-export-", dir=output.parent) as stage:
        temporary = Path(stage)
        for name, content in (("report.json", data), ("report.md", markdown.encode("utf-8"))):
            with (temporary / name).open("wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
        (temporary / "report.json").replace(json_path)
        (temporary / "report.md").replace(output)
    return json_path


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["recovery"]:
        from .recovery.cli import main as recovery_main

        return recovery_main(argv[1:])
    if argv[:1] == ["project"]:
        from .project_cli import main as project_main

        return project_main(argv[1:])
    if argv[:1] == ["study"]:
        from .study import main as study_main

        return study_main(argv[1:])
    parser = argparse.ArgumentParser(prog="commons", description="A local-first equal-status AI research collective")
    subs = parser.add_subparsers(dest="command", required=True)
    subs.add_parser("recovery", help="inspect experimental paired results and reconsider deferred work")
    subs.add_parser("project", help="run and recover a bounded research project")
    subs.add_parser("study", help="manage assignments for external research workers")
    cycle = subs.add_parser("cycle", help="run one autonomous research cycle")
    cycle.add_argument("--config", default=str(DEFAULT_CONFIG))
    cycle.add_argument("--db", default=".commons/commons.sqlite")
    mode = cycle.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true", help="explicitly permit paid OpenRouter model requests")
    mode.add_argument("--codex", action="store_true", help="use the existing ChatGPT Codex app-server login")
    mode.add_argument("--artifacts", help="import staged artifacts from a portable study directory")
    cycle.add_argument("--web-search", action="store_true", help="paid web tools during investigation; may execute multiple searches per request")
    cycle.add_argument("--codex-home", help="isolated Codex profile for --codex (or set COMMONS_CODEX_HOME)")
    cycle.add_argument("--codex-executable", help="Codex executable for --codex")
    cycle.add_argument("--codex-model", help="use one advertised Codex model for every configured researcher")
    cycle.add_argument("--codex-effort", default="low", help="Codex reasoning effort for --codex")
    cycle.add_argument("--max-calls", type=int, default=12, help="hard max HTTP requests per round, including attempts before resuming")
    cycle.add_argument("--rounds", type=int, default=1, help="complete this many self-directed research rounds (default 1)")
    cycle.add_argument("--max-total-calls", type=int, default=12, help="hard cap on model calls made by this command across rounds")
    cycle.add_argument("--resume", action="store_true", help="continue an incomplete round; requires same configuration")
    cycle.add_argument("--stop-after", choices=("propose", "debate", "full"), default="full")
    status = subs.add_parser("status", help="show latest persistent research round")
    status.add_argument("--db", default=".commons/commons.sqlite")
    close = subs.add_parser("close", help="non-destructively close the open round with a recorded reason")
    close.add_argument("--db", default=".commons/commons.sqlite")
    close.add_argument("--reason", required=True)
    export = subs.add_parser("export", help="write markdown and machine-readable report")
    export.add_argument("--db", default=".commons/commons.sqlite")
    export.add_argument("--round", help="round id; defaults to latest")
    export.add_argument("--output", default="commons-report.md")
    args = parser.parse_args(argv)
    if args.command == "cycle" and (args.rounds < 1 or args.max_total_calls < 1):
        parser.error("--rounds and --max-total-calls must be positive")
    if args.command == "cycle" and args.codex_model is not None and not args.codex:
        parser.error("--codex-model requires --codex")
    if args.command == "cycle" and args.rounds > 1 and args.stop_after != "full":
        parser.error("multiple rounds require --stop-after full")
    if args.command == "cycle" and args.artifacts and args.rounds != 1:
        parser.error("portable import accepts one study per command")
    if args.command == "cycle" and args.web_search and not args.live:
        parser.error("--web-search requires --live; demo and Codex modes never browse")
    if args.command == "cycle" and args.web_search:
        print("WARNING: Web search is paid and may run multiple times per model request. "
              "--max-calls does not cap searches or dollars.", file=sys.stderr)
    if args.command in {"status", "export"} and not Path(args.db).expanduser().is_file():
        print(f"Error: database does not exist: {args.db}", file=sys.stderr)
        return 2
    try:
        store = CommonsStore(args.db, read_only=args.command in {"status", "export"})
    except (RuntimeError, ValueError, OSError, sqlite3.Error) as exc:
        detail = str(exc)
        if isinstance(exc, sqlite3.Error):
            detail += ". Stop old writers before retrying; use a consistent backup or checkpoint if WAL data is present."
        print(f"Error: {detail}", file=sys.stderr)
        return 2
    try:
        operation_lock = store.runner_lock() if args.command in {"cycle", "close"} else None
        if args.command == "cycle":
            charter, agents = load_config(args.config)
            if args.artifacts:
                broker = PortableBroker(args.artifacts, charter)
                execution_mode, identity = "imported", broker.identity
            elif args.live:
                broker = OpenRouterBroker()
                execution_mode, identity = "live", None
            elif args.codex:
                home = args.codex_home or os.environ.get("COMMONS_CODEX_HOME")
                if not home:
                    raise ValueError("--codex requires --codex-home or COMMONS_CODEX_HOME")
                resolved = Path(home).expanduser().resolve()
                if resolved == (Path.home() / ".codex").resolve():
                    raise ValueError("Use an isolated Codex profile, not the interactive ~/.codex profile")
                if args.codex_model is not None:
                    from dataclasses import replace
                    agents = [replace(agent, model=args.codex_model) for agent in agents]
                if any(not a.model.strip() or "/" in a.model for a in agents):
                    raise ValueError("Codex requires native model IDs. Choose --codex-model from Settings "
                                     "or supply --config with advertised Codex IDs.")
                broker = CodexBroker(codex_home=resolved, executable=args.codex_executable or "codex",
                                     effort=args.codex_effort)
                execution_mode, identity = "live", "codex-app-server:" + args.codex_effort
            else:
                broker = MockBroker()
                execution_mode, identity = "demo", None
            # A command-level cap prevents --rounds from multiplying model spending invisibly.
            needed = len(agents) * (2 if len(agents) == 1 else 3)
            if args.stop_after == "propose":
                needed = len(agents)
            elif args.stop_after == "debate":
                needed = len(agents) * (1 if len(agents) == 1 else 2)
            pending = needed
            if args.resume:
                open_round = store.latest_open_round()
                if open_round is None:
                    raise ValueError("no open round to resume")
                stages = ["proposal"]
                if args.stop_after != "propose" and len(agents) > 1:
                    stages.append("critique")
                if args.stop_after == "full":
                    stages.append("finding")
                pending = sum(not store.has_artifact(open_round["id"], kind, agent.id)
                              for kind in stages for agent in agents)
            total_needed = pending + needed * (args.rounds - 1)
            if args.max_total_calls < total_needed:
                raise ValueError(f"requested work requires {total_needed} calls ({pending} to finish the open round, "
                                 f"{needed} per fresh round); raise --max-total-calls")
            used = 0
            for index in range(args.rounds):
                remaining = args.max_total_calls - used
                c = Collective(store, broker, charter, agents, mode=execution_mode, input_identity=identity,
                               max_calls=args.max_calls, web_search=args.web_search,
                               invocation_allowance=remaining)
                rid = c.run_locked(resume=args.resume and index == 0, stop_after=args.stop_after)
                used += c.invocation_calls
                report = store.report(rid)
                print(f"Round {rid}: {report['round']['status']} ({report['round']['mode']})")
                print(f"Proposals={sum(a['kind']=='proposal' for a in report['artifacts'])}, "
                      f"Critiques={sum(a['kind']=='critique' for a in report['artifacts'])}, "
                      f"Investigations={sum(a['kind']=='finding' for a in report['artifacts'])}")
            print(f"Calls initiated by this command: {used}/{args.max_total_calls}")
            print("Run 'commons export' to review all findings and uncertainties.")
        elif args.command == "status":
            rd = store.latest_round()
            if rd is None:
                print("No research rounds yet. Run: commons cycle")
            else:
                result = store.report(rd["id"])
                print(json.dumps({"id": rd["id"], "status": result["round"]["status"], "mode": rd["mode"],
                                  "agents": len(result["round"]["agents"]),
                                  "proposals": sum(a["kind"] == "proposal" for a in result["artifacts"]),
                                  "critiques": sum(a["kind"] == "critique" for a in result["artifacts"]),
                                  "findings": sum(a["kind"] == "finding" for a in result["artifacts"]),
                                  "attempts": len(result["attempts"])}, indent=2))
        elif args.command == "export":
            rd = store.round(args.round) if args.round else store.latest_round()
            if rd is None:
                raise ValueError("no round to export")
            result = store.report(rd["id"])
            output = Path(args.output)
            companion = export_report(result, output)
            print(f"Wrote {output} and {companion}")
        elif args.command == "close":
            open_round = store.latest_open_round()
            if open_round is None:
                raise ValueError("no open round to close")
            store.close_round_locked(open_round["id"], args.reason)
            print("Closed the open round; artifacts, attempts, and history were retained.")
        return 0
    except (RuntimeError, ValueError, OSError, sqlite3.Error) as exc:
        detail = str(exc)
        if isinstance(exc, sqlite3.Error):
            detail += ". If SQLite reports a locked or WAL error, stop old writers first and use a consistent backup/checkpoint before retrying."
        print(f"Error: {detail}", file=sys.stderr)
        return 2
    finally:
        if "operation_lock" in locals() and operation_lock is not None:
            store.release_runner_lock(operation_lock)
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
