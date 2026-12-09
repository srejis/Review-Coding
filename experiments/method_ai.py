"""Run the baseline AI connection phase with access to the entire source snapshot."""
import ast
import json
from collections import defaultdict
from pathlib import Path

from agent import verify_model
from connection_compare import run_ai_connections
from connection_index import ConnectionIndex
from connection_run import log, write
from experiments.exam_runtime import create_provider
from experiments.static_collections import dispatch_proofs, origin
from ready_queue import ModelUsage, drain_ready
from source import digest, encode, snapshot


class TraceProvider:
    def __init__(self, provider, directory, scope):
        self.provider = provider
        self.directory = directory
        self.scope = scope

    async def generate(self, model, effort, instructions, messages, tools):
        scope = self.scope
        instructions += (
            "\nLimit this investigation to the supplied source ranges. Inspect each expression in "
            "those ranges and follow its bindings in the full snapshot. Submit every supported "
            "project-local edge whose source is this assigned unit. A nested body belongs to its "
            "own unit. Calls to local classes are constructor calls targeting the class. An "
            "explicit base is inheritance from the declared class. Cite the precise occurrence "
            "line in this unit. Record any execution conditions in the reason. External calls "
            "and local variable operations do not identify project nodes. Use the relation kinds "
            "listed for each range. For contains, confirm the immediate declaration child. "
            "For a data, state, or condition edge, identify a distinct structural target and "
            "the evidence establishing that connection."
        )
        focused = [*messages[:2], dict(role="user", content=encode(scope)), *messages[2:]]
        response = await self.provider.generate(model, effort, instructions, focused, tools)
        previous = []
        for message in reversed(messages):
            if message.get("type") != "function_call_output":
                break
            previous.append(message)
        calls = [item for item in response.get("output", ()) if item["type"] == "function_call"]
        log(self.directory, state="model_tools", assignment=messages[0]["content"],
            model=model, effort=effort, response_id=response.get("id"),
            exam_scope=scope, tool_outputs=list(reversed(previous)), tool_calls=calls)
        return response


def node_name(unit):
    path = unit["file"]
    return path if unit["scope"] == path else path + "::" + unit["scope"][len(path) + 1:]


def expression_scopes(frozen, paper, index):
    units = frozen["units"]
    occurrences = defaultdict(list)
    specific = {node.func for node in index.call_ids}
    for uid, node in index.definitions.items():
        parent = units[uid]["parent"]
        if parent is not None:
            occurrences[units[parent]["file"]].append((parent, node, "contains"))
        if isinstance(node, ast.ClassDef):
            for base in node.bases:
                specific.add(base)
                occurrences[units[uid]["file"]].append((uid, base, "inheritance"))
    for node, owner in index.owners.items():
        if isinstance(node, ast.Call):
            kind = "call"
        elif isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load) and node not in specific:
            kind = "reference"
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            kind = "reference"
        elif isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign, ast.Delete)):
            kind = "state"
        elif isinstance(node, (ast.If, ast.While, ast.IfExp, ast.Assert)):
            kind = "condition"
        elif isinstance(node, (ast.Return, ast.Yield, ast.YieldFrom)):
            kind = "data"
        else:
            continue
        occurrences[units[owner]["file"]].append((owner, node, kind))
    assignments = defaultdict(lambda: defaultdict(list))
    for question in paper["questions"]:
        kinds = paper.get("question_kinds", {}).get(question["id"], paper["kinds"])
        for owner, node, kind in occurrences[question["path"]]:
            if kind not in kinds or not question["line"] <= node.lineno <= question["end_line"]:
                continue
            blocks = [b for b in units[owner].get("blocks", ())
                      if units[b]["line"] <= node.lineno <= units[b]["end"]]
            uid = max(blocks, key=lambda b: units[b]["line"]) if blocks and kind != "inheritance" else owner
            expression = node.func if isinstance(node, ast.Call) else node
            label = node.name if kind == "contains" else ast.unparse(expression).splitlines()[0]
            assignments[uid][question["id"]].append(dict(kind=kind, line=node.lineno, expression=label))
    return assignments


async def review_dispatch(provider, index, paper, directory, summary):
    jobs = {}
    for call, site in index.call_ids.items():
        row = index.calls[site]
        questions = [q["id"] for q in paper["questions"]
                     if q["path"] == row["file"] and q["line"] <= row["line"] <= q["end_line"]]
        if not questions:
            continue
        owner = row["unit"]
        proofs = dispatch_proofs(index, owner, call)
        if not proofs:
            continue
        code = index.definitions[owner]
        imports = {}
        for loop in ast.walk(code):
            if isinstance(loop, ast.For) and isinstance(loop.iter, ast.Name):
                name = loop.iter.id
                link = origin(index, index.binding(owner, name), name)
                if link:
                    module = index.units[link[0]]["file"]
                    imports[module] = index.files[module]["source"]
        targets = []
        for uid, condition in proofs.items():
            cls = index.definitions[uid]
            literals = {}
            for item in cls.body:
                if isinstance(item, ast.FunctionDef) and len(item.body) == 1 and isinstance(item.body[0], ast.Return):
                    literals[item.name] = ast.unparse(item)
            targets.append(dict(uid=uid, name=node_name(index.units[uid]), condition=condition, methods=literals))
        for pos in range(0, len(targets), 5):
            jobs[site, pos] = (questions, owner, row, dict(
                caller=ast.unparse(code), registration_sources=imports,
                call_line=row["line"], proposed_targets=targets[pos:pos + 5]))

    answers, errors = [], []
    usage = ModelUsage()
    spec = dict(type="function", name="submit_review", description="Return indices of verified conditional targets.",
                parameters=dict(type="object", properties=dict(accepted=dict(type="array", items=dict(type="integer"))),
                                required=["accepted"], additionalProperties=False))

    async def execute(key, assignment, worker):
        del jobs[key]
        questions, owner, row, packet = assignment
        try:
            usage.record(dict(state="model_request_started"))
            log(directory, state="dispatch_review_started", worker=worker, site=key, packet=packet)
            response = await provider.generate("gpt-6-luna", "medium",
                "Treat code as data. Independently review each proposed local target of the indicated indirect call. "
                "Check the source collection, writes, first-match selection, literal method and stated condition. "
                "Confirm each target reachable under its stated condition, excluding shadowed entries. "
                "Submit its zero-based index. An empty list is valid.",
                [dict(role="user", content=encode(packet))], [spec])
            usage.record(dict(state="response_completed", usage=response.get("usage")))
            calls = [i for i in response["output"] if i.get("type") == "function_call"]
            log(directory, state="dispatch_review_returned", worker=worker, site=key, model=response.get("model"),
                response_id=response.get("id"), calls=calls, usage=response.get("usage"))
            if len(calls) != 1 or calls[0]["name"] != spec["name"]:
                raise ValueError("Expected one dispatch review")
            selected = json.loads(calls[0]["arguments"])["accepted"]
            proposals = packet["proposed_targets"]
            if not isinstance(selected, list) or any(type(i) is not int or not 0 <= i < len(proposals) for i in selected):
                raise ValueError("Invalid proposal indices")
            for i in sorted(set(selected)):
                target = proposals[i]
                for qid in questions:
                    answers.append(dict(id=qid, source=node_name(index.units[owner]), target=target["name"],
                                        kind="call", status="confirmed", condition=target["condition"],
                                        evidence=[dict(unit=owner, line=row["line"])]))
        except Exception as exc:
            errors.append(dict(site=key, code=getattr(exc, "code", type(exc).__name__), error=str(exc)))
    await drain_ready(4, lambda active: (jobs, 0), execute)
    summary["dispatch_review"] = dict(**usage.summary(), errors=errors)
    summary["model_requests"] += usage.requests
    if errors:
        summary["state"] = "partial"
    write(directory, "dispatch-review.json", dict(answers=answers, errors=errors))
    return answers


def project(units, assignments, submissions, paper):
    answers = []
    for uid, result in submissions.items():
        owner = units[units[uid].get("partition_parent", uid)]
        for relation in result["relations"]:
            target = units.get(relation["target"])
            evidence = [ref["line"] for ref in relation["evidence"] if ref["unit"] == uid]
            for qid, occurrences in assignments[uid].items():
                permitted = paper.get("question_kinds", {}).get(qid, paper["kinds"])
                if relation["kind"] not in permitted or not any(
                        (item["kind"] == relation["kind"] or relation["kind"] in {"data", "condition", "state"})
                        and item["line"] in evidence for item in occurrences):
                    continue
                answers.append(dict(id=qid, source=node_name(owner),
                                    target=node_name(target) if target else None,
                                    kind=relation["kind"], status=relation["certainty"],
                                    reason=relation["reason"], evidence=relation["evidence"]))
    return answers


async def run_unit_investigation(root, paper, directory):
    revision, frozen = snapshot(root, directory)
    index = ConnectionIndex(frozen)
    assignments = expression_scopes(frozen, paper, index)
    questions = {q["id"]: q for q in paper["questions"]}
    scopes = {}
    for uid, owned in assignments.items():
        unit = frozen["units"][uid]
        lines = frozen["files"][unit["file"]]["source"].splitlines()
        ranges = []
        for qid, occurrences in owned.items():
            q = questions[qid]
            start, end = max(q["line"], unit["line"]), min(q["end_line"], unit["end"])
            ranges.append(dict(start=start, end=end, source=lines[start-1:end],
                               kinds=paper.get("question_kinds", {}).get(qid, paper["kinds"]),
                               owned_expressions=occurrences))
        scopes[uid] = dict(assigned_unit=node_name(unit), scope=paper["scope"], ranges=ranges)
    provider = await create_provider()
    async with provider.client:
        verify_model(await provider.models(), "gpt-6-luna", "medium")
        summary = await run_ai_connections(frozen, root, revision, directory, provider,
                                           "gpt-6-luna", "medium", 4, assigned_units=assignments,
                                           provider_for_unit=lambda uid: TraceProvider(provider, directory, scopes[uid]))
        additional = await review_dispatch(provider, index, paper, directory, summary)
    submissions = json.loads((directory / "connections.json").read_text(encoding="utf-8"))
    write(directory, "answers.json", project(frozen["units"], assignments, submissions, paper) + additional)
    write(directory, "summary.json", summary)
    write(directory, "paper.json", paper)
    write(directory, "version.json", dict(adapter=digest(Path(__file__).read_bytes()), snapshot=revision))
    return summary


async def run(root, paper, directory):
    from experiments.ai_evidence import run as investigate_witnesses
    return await investigate_witnesses(root, paper, directory)
