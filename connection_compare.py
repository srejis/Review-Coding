"""Frozen-snapshot experiments for AI, static review, and name-origin tracing."""
from collections import Counter, defaultdict
import json
import sys
import time

from agent import CONNECTION, run_phase, verify_model
from connection_index import ConnectionIndex
from connection_run import log, run_connections, write
from dependency_store import Checkpoints
from name_connections import run_name_connections
from ready_queue import ModelUsage, drain_ready, worker_count
from source import database, digest, encode, snapshot
from source_relations import parse


METHODS = ("ai", "static-review", "names")


async def run_ai_connections(frozen, root, revision, directory, provider, model, effort, workers, *,
                             assigned_units=None, provider_for_unit=None):
    """Execute only the existing connection phase against an isolated database."""
    started = time.monotonic()
    directory.mkdir(parents=True)
    db_path = directory / "review.sqlite3"
    profile = encode(dict(model=model, effort=effort, task="connection_experiment",
                          prompt_hash=digest(CONNECTION.encode())))
    with database(db_path) as db:
        db.execute("INSERT INTO snapshot VALUES(?,?,?)", (revision, str(root), encode(frozen)))
    checkpoints = Checkpoints(db_path, revision, profile)
    pending = dict.fromkeys(frozen["units"] if assigned_units is None else assigned_units)
    assigned_count = len(pending)
    errors = {}
    usage = ModelUsage()

    async def execute(uid, _, worker):
        del pending[uid]

        def record(**event):
            usage.record(event)
            log(directory, worker=worker, **event)

        try:
            unit_provider = provider if provider_for_unit is None else provider_for_unit(uid)
            await run_phase(unit_provider, model, effort, db_path, revision, profile, "connection", uid,
                            {}, {}, {}, (), checkpoints, record, still_current=lambda: True)
        except Exception as exc:
            errors[uid] = dict(code=getattr(exc, "code", type(exc).__name__), message=str(exc)[:2000])
            record(state="unit_failed", unit=uid, **errors[uid])

    await drain_ready(workers, lambda active: (pending, 0), execute)
    _, connections, _, results = checkpoints.read()
    assert not results
    write(directory, "connections.json", connections)
    write(directory, "errors.json", errors)
    summary = dict(state="partial" if errors else "completed", snapshot=revision, workers=workers, model=model,
                   effort=effort, units=assigned_count, submitted_units=len(connections),
                   failed_units=len(errors), unit_errors=dict(Counter(row["code"] for row in errors.values())),
                   elapsed_seconds=time.monotonic() - started, **usage.summary())
    write(directory, "summary.json", summary)
    return summary


async def compare_connections(root, directory, model, effort, workers, create_provider, *, oracle=None):
    worker_count(workers)
    root, directory = root.resolve(strict=True), directory.resolve()
    revision, frozen = snapshot(root, directory)
    index = ConnectionIndex(frozen)
    labeled = compile_oracle(index, json.loads(oracle.read_text(encoding="utf-8-sig"))) if oracle else []
    directory.mkdir(parents=True)
    write(directory, "snapshot.json", dict(root=str(root), revision=revision, **frozen))
    write(directory, "oracle.json", labeled)
    summaries = {}
    for method in METHODS:
        output = directory / method
        parse.cache_clear()
        print(f"[{root.name}] {method} started", file=sys.stderr, flush=True)
        try:
            if method == "static-review":
                result = await run_connections(root, output, model, effort, create_provider,
                                               workers=workers, frozen_snapshot=(revision, frozen))
            else:
                provider = await create_provider()
                async with provider.client:
                    verify_model(await provider.models(), model, effort)
                    if method == "ai":
                        result = await run_ai_connections(frozen, root, revision, output, provider,
                                                          model, effort, workers)
                    else:
                        result = await run_name_connections(frozen, revision, output, provider,
                                                            model, effort, workers)
        except Exception as exc:
            result = dict(state="failed", failure=dict(code=getattr(exc, "code", type(exc).__name__), message=str(exc)))
        summaries[method] = result
        write(directory, "runs.json", summaries)
        print(f"[{root.name}] {method} {result['state']}", file=sys.stderr, flush=True)
    report = compare_predictions(index, directory, labeled)
    report.update(snapshot=revision, model=model, effort=effort, workers=workers, runs=summaries,
                  initial_cache="Fresh local results and conversations per method. Provider-side cache is measured, not reset.")
    write(directory, "comparison.json", report)
    return report


def compile_oracle(index, cases):
    units = {item["scope"]: uid for uid, item in index.units.items() if item["kind"] != "block"}
    seen = set()
    labeled = []
    for case in cases:
        kind = case.get("kind", "call")
        owner = units[case["source"]]
        matches = [row for row in index.calls.values() if row["unit"] == owner and
                   row["expression"] == case.get("expression") and ("line" not in case or row["line"] == case["line"])]
        if kind == "call" and not case.get("no_call") and len(matches) != 1:
            raise ValueError(f"Oracle call must identify one occurrence: {case}")
        if case.get("no_call") and any(row["unit"] == owner for row in index.calls.values()):
            raise ValueError(f"No-call oracle unit contains a call: {case}")
        site = matches[0]["id"] if matches and kind == "call" else None
        key = kind, owner, site
        if key in seen:
            raise ValueError(f"Duplicate oracle case: {case}")
        seen.add(key)
        labeled.append(dict(case, kind=kind, owner=owner, site=site,
                            target_units=[units[target] for target in case["targets"]]))
    return labeled


def compare_predictions(index, directory, oracle):
    def read(method, name, default):
        path = directory / method / name
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default

    rows = {method: [] for method in METHODS}
    legacy_ambiguous = []
    for assigned, data in read("ai", "connections.json", {}).items():
        unit = index.units[assigned]
        uid = unit.get("partition_parent", assigned)
        for edge in data["relations"]:
            kind = edge["kind"]
            if kind not in {"call", "inheritance", "reference"}:
                continue
            owner_lines = {ref["line"] for ref in edge["evidence"] if ref["unit"] == assigned}
            matched = [site for site, call in index.calls.items() if call["unit"] == uid and
                       any(call["line"] <= line <= call["end_line"] for line in owner_lines)] if kind == "call" else []
            if kind == "call" and len(matched) != 1:
                legacy_ambiguous.append(dict(unit=assigned, sites=matched, edge=edge))
            rows["ai"].append(dict(kind=kind, owner=uid, site=matched[0] if len(matched) == 1 else None,
                                   target=edge["target"], certainty=edge["certainty"], reason=edge["reason"]))
    for row in read("static-review", "decisions.json", {}).get("accepted", ()):
        rows["static-review"].append(dict(kind="call", owner=index.calls[row["site"]]["unit"], **row))
    for edge in read("static-review", "relations.json", []):
        if edge["kind"] == "inheritance":
            rows["static-review"].append(dict(kind="inheritance", owner=edge["source"], site=None,
                                              target=edge["target"], certainty=edge["certainty"], reason=edge["reason"]))
    facts = {row["id"]: row for row in read("names", "facts.json", [])}
    for row in read("names", "findings.json", {}).get("accepted", ()):
        fact = facts[row["fact"]]
        kind = {"call": "call", "base": "inheritance", "reference": "reference"}.get(fact["kind"])
        if kind:
            rows["names"].append(dict(kind=kind, owner=fact["unit"], site=fact.get("site"), target=row["target"],
                                      certainty=row["certainty"], reason=row["reason"], condition=row["condition"]))
    write(directory, "predictions.json", dict(methods=rows, ai_calls_without_unique_site=legacy_ambiguous))

    scored = {method: [] for method in METHODS}
    metrics = {}
    edge_sets = {}
    for method, predictions in rows.items():
        by_site = defaultdict(list)
        by_owner = defaultdict(list)
        for row in predictions:
            by_site[row["kind"], row["owner"], row["site"]].append(row)
            by_owner[row["kind"], row["owner"]].append(row)
        for case in oracle:
            key = case["kind"], case["owner"]
            selected = by_owner[key] if case.get("no_call") else by_site[(*key, case["site"])]
            expected = set(case["target_units"])
            confirmed = {row["target"] for row in selected if row["certainty"] == "confirmed"}
            candidates = {row["target"] for row in selected if row["certainty"] == "candidate" and row["target"]}
            wrong_certainty = {row["target"] for row in selected if row["certainty"] == "confirmed"
                               and row["target"] in expected and not row.get("condition")} if case.get("conditional") else set()
            scored[method].append(dict(case=case.get("label", case.get("expression", case["source"])),
                                       source=case["source"], site=case["site"],
                                       correct_confirmed=sorted((confirmed & expected) - wrong_certainty),
                                       correct_candidates=sorted(candidates & expected),
                                       wrong_confirmed=sorted((confirmed - expected) | wrong_certainty),
                                       wrong_candidates=sorted(candidates - expected) if not case.get("open_targets") else [],
                                       additional_candidates_for_review=sorted(candidates - expected) if case.get("open_targets") else [],
                                       missing=sorted(expected - confirmed - candidates),
                                       expected_boundary=case.get("boundary"),
                                       boundary_matched=any(row["certainty"] == case["boundary"] for row in selected)
                                       if case.get("boundary") else None,
                                       reported=[dict(certainty=row["certainty"], target=row["target"],
                                                      reason=row["reason"], condition=row.get("condition"))
                                                 for row in selected]))
        score_fields = ("correct_confirmed", "correct_candidates", "wrong_confirmed", "wrong_candidates", "missing")
        edge_sets[method] = {(row["kind"], row["owner"], row["target"]) for row in predictions
                             if row["kind"] in {"call", "inheritance"} and row["certainty"] == "confirmed" and row["target"]}
        metrics[method] = dict({key: sum(len(case[key]) for case in scored[method]) for key in score_fields},
                               labeled_cases=len(oracle), labeled_cases_with_findings=sum(bool(case["reported"]) for case in scored[method]),
                               matched_boundaries=sum(case["boundary_matched"] is True for case in scored[method]),
                               confirmed_call_and_inheritance_edges=len(edge_sets[method]),
                               decisions=dict(Counter(row["certainty"] for row in predictions)))
    all_edges = set().union(*edge_sets.values())
    disagreements = [dict(kind=kind, source=owner, target=target,
                          methods=[method for method in METHODS if (kind, owner, target) in edge_sets[method]])
                     for kind, owner, target in sorted(all_edges) if
                     not all((kind, owner, target) in edges for edges in edge_sets.values())]
    return dict(metrics=metrics, cases=scored, confirmed_edge_disagreements=disagreements,
                ai_calls_without_unique_site=len(legacy_ambiguous))
