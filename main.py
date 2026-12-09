"""CLI for registering, analyzing and exporting a Python snapshot."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import sys

# The product may be analyzing this directory itself.
sys.dont_write_bytecode = True

from source import database, encode, load_snapshot, snapshot
from ready_queue import DEFAULT_WORKERS, worker_count


def data_directory():
    return Path(os.environ.get("LOCALAPPDATA", Path.home() / ".local/share")).resolve() / "PythonCodeReview"


def register(db_path, root):
    revision, data = snapshot(root, db_path.parent)
    from dependency_store import inherit
    root = str(root.resolve())
    with database(db_path) as db:
        inserted = db.execute("INSERT OR IGNORE INTO snapshot VALUES(?,?,?)",
                              (revision, root, encode(data)))
        if inserted.rowcount:
            inherit(db, revision, root, data)
        db.execute("INSERT OR REPLACE INTO snapshot_history(snapshot,registered) "
                   "VALUES(?,CURRENT_TIMESTAMP)", (revision,))
    return revision, data


def export(db_path, revision):
    with database(db_path) as db:
        root, snap = load_snapshot(db, revision)
        return dict(snapshot=revision, root=root, source=snap, tasks=[
            dict(profile=json.loads(profile), unit=uid, state=state, metadata=json.loads(metadata))
            for profile, uid, state, metadata in db.execute(
                "SELECT profile,unit,state,metadata FROM analysis_task WHERE snapshot=?", (revision,))],
            connections=[dict(profile=json.loads(profile), unit=uid, **json.loads(data))
                         for profile, uid, data in db.execute(
                             "SELECT profile,unit,data FROM analysis_connection WHERE snapshot=?", (revision,))],
            dependencies=[dict(profile=json.loads(profile), unit=uid, target=target)
                          for profile, uid, target in db.execute(
                              "SELECT profile,unit,target FROM analysis_dependency WHERE snapshot=?", (revision,))],
            results=[
            dict(profile=json.loads(profile), unit=uid, **json.loads(data))
            for profile, uid, data in db.execute(
                "SELECT profile,unit,data FROM result WHERE snapshot=? ORDER BY profile,unit", (revision,))],
            events=[dict(profile=json.loads(profile), time=time, event=json.loads(data))
                    for profile, time, data in db.execute(
                        "SELECT profile,time,data FROM event WHERE snapshot=? ORDER BY rowid", (revision,))],
            retries=[dict(profile=json.loads(profile), unit=uid, attempt=attempt, phase=phase, **json.loads(data))
                     for profile, uid, attempt, phase, data in db.execute(
                         "SELECT profile,unit,attempt,phase,data FROM analysis_retry WHERE snapshot=?", (revision,))],
            runs=[dict(profile=json.loads(profile), time=time, **{
                key: value for key, value in json.loads(data).items() if key != "profile"})
                  for profile, time, data in db.execute(
                      "SELECT profile,time,data FROM analysis_run WHERE snapshot=?", (revision,))],
            feedback=[dict(profile=json.loads(profile), unit=uid, time=time, **json.loads(data))
                      for profile, uid, time, data in db.execute(
                          "SELECT profile,unit,time,data FROM feedback WHERE snapshot=?", (revision,))])


async def run_cancellable(operation, stop_file):
    if stop_file is None:
        return await operation
    task = asyncio.create_task(operation)
    try:
        while not task.done():
            if stop_file.exists():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                return {"state": "cancelled"} if task.cancelled() else task.result()
            await asyncio.sleep(0.5)
        return {"state": "cancelled"} if task.cancelled() else task.result()
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=data_directory())
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status")
    sub.add_parser("login")
    add = sub.add_parser("register")
    add.add_argument("root", type=Path)
    run = sub.add_parser("analyze")
    run.add_argument("snapshot")
    run.add_argument("--unit", help="Analyze one selected unit ID.")
    run.add_argument("--full", action="store_true", help="Process all units continuously, preserving per-unit safety limits.")
    run.add_argument("--recover", action="store_true", help="Analyze and repair retryable results with saved limits.")
    run.add_argument("--previous-profile", type=Path, help="Read a saved source or recovery profile from a JSON file.")
    run.add_argument("--model")
    run.add_argument("--effort")
    run.add_argument("--workers", type=lambda value: worker_count(int(value)), default=DEFAULT_WORKERS)
    run.add_argument("--limit", type=int, default=12, choices=range(1, 101), metavar="1..100")
    run.add_argument("--seconds", type=int, default=300, choices=range(1, 1801), metavar="1..1800")
    run.add_argument("--cancel-file", type=Path, help=argparse.SUPPRESS)
    connections = sub.add_parser("connections", help="Analyze connections in a fresh, independent output directory.")
    connections.add_argument("root", type=Path)
    connections.add_argument("--output", type=Path, required=True)
    connections.add_argument("--static-only", action="store_true")
    connections.add_argument("--method", choices=("static-review", "names"), default="static-review")
    connections.add_argument("--model")
    connections.add_argument("--effort")
    connections.add_argument("--workers", type=lambda value: worker_count(int(value)), default=DEFAULT_WORKERS)
    comparison = sub.add_parser("compare-connections", help="Compare three connection-only methods on one snapshot.")
    comparison.add_argument("root", type=Path)
    comparison.add_argument("--output", type=Path, required=True)
    comparison.add_argument("--oracle", type=Path, help="JSON list of source-reviewed call or inheritance cases.")
    comparison.add_argument("--model")
    comparison.add_argument("--effort")
    comparison.add_argument("--workers", type=lambda value: worker_count(int(value)), default=DEFAULT_WORKERS)
    out = sub.add_parser("export")
    out.add_argument("snapshot")
    ui = sub.add_parser("review")
    ui.add_argument("--port", type=int, default=8765)
    ui.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    if args.command == "analyze" and args.previous_profile and not args.recover:
        parser.error("--previous-profile requires --recover")
    if args.command == "connections" and args.method == "names" and args.static_only:
        parser.error("--static-only requires --method static-review")
    data = args.data.resolve()
    db_path = data / "review.sqlite3"
    from agent import analyze
    from chatgpt_auth import ChatGPTAuth
    from responses import DEFAULT_EFFORT, DEFAULT_MODEL, Responses
    from review_server import account_models, serve

    auth = ChatGPTAuth(data / "chatgpt")

    async def connection_provider():
        account = (await asyncio.to_thread(auth.status)).get("active")

        async def refresh():
            return await asyncio.to_thread(auth.token, account)

        return Responses(await refresh(), refresh=refresh)

    async def run_analysis():
        account = (await asyncio.to_thread(auth.status)).get("active")

        async def refresh():
            return await asyncio.to_thread(auth.token, account)

        provider = Responses(await refresh(), refresh=refresh)
        async with provider.client:
            return await analyze(provider, db_path, args.snapshot, args.model or DEFAULT_MODEL,
                                 args.effort or DEFAULT_EFFORT, args.limit, args.seconds, args.unit, full=args.full,
                                 recover=args.recover, previous=encode(json.loads(args.previous_profile.read_text(
                                     encoding="utf-8-sig"))) if args.previous_profile else None,
                                 workers=args.workers)

    async def run_names():
        from connection_run import write
        from name_connections import run_name_connections
        revision, frozen = snapshot(args.root, args.output)
        provider = await connection_provider()
        async with provider.client:
            result = await run_name_connections(frozen, revision, args.output, provider,
                                                args.model or DEFAULT_MODEL, args.effort or DEFAULT_EFFORT,
                                                args.workers)
        write(args.output, "snapshot.json", dict(root=str(args.root.resolve()), revision=revision, **frozen))
        return result
    try:
        match args.command:
            case "status":
                value = asyncio.run(account_models(auth))
            case "login":
                serve(data, 0, signin=True)
                return
            case "register":
                revision, snap = register(db_path, args.root)
                value = dict(snapshot=revision, units=len(snap["units"]), issues=snap["issues"],
                             excluded=snap["excluded"], database=str(db_path))
            case "analyze":
                value = asyncio.run(run_cancellable(run_analysis(), args.cancel_file))
            case "connections":
                if args.method == "names":
                    value = asyncio.run(run_names())
                else:
                    from connection_run import run_connections
                    value = asyncio.run(run_connections(args.root, args.output, args.model or DEFAULT_MODEL,
                                                        args.effort or DEFAULT_EFFORT,
                                                        None if args.static_only else connection_provider,
                                                        workers=args.workers))
            case "compare-connections":
                from connection_compare import compare_connections
                value = asyncio.run(compare_connections(args.root, args.output, args.model or DEFAULT_MODEL,
                                                          args.effort or DEFAULT_EFFORT, args.workers,
                                                          connection_provider, oracle=args.oracle))
            case "export":
                value = export(db_path, args.snapshot)
            case "review":
                serve(data, args.port, not args.no_browser)
                return
        print(json.dumps(value, ensure_ascii=False, indent=2))
        if args.command == "connections" and value["state"] in {"agent_failed", "cancelled"}:
            raise SystemExit(1 if value["state"] == "agent_failed" else 130)
    except KeyboardInterrupt:
        print("Cancelled. Saved results are available for resume.", file=sys.stderr)
        raise SystemExit(130)
    except Exception as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    main()
