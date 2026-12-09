"""Run the occurrence-origin experiment over assigned source ranges."""
from collections import defaultdict
import ast
from functools import partial
import json
from pathlib import Path
import shutil

from agent import verify_model
from connection_flow import ReachingDefinitions
from connection_run import write
from experiments.exam_runtime import create_provider
from experiments.static_collections import dispatch_proofs, origin, resolve_dispatch
from experiments.static_methods import resolve_methods
from experiments.static_structure import analyze as structural_bindings
from name_connections import NameIndex, NameTools, compact_fact, investigate, run_name_connections
from source import snapshot
from source_relations import module_name


def node_name(unit):
    path = unit["file"]
    if unit["kind"] == "module":
        return path
    return path + "::" + unit["scope"].removeprefix(path + ".")


class RoleIndex(NameIndex):
    """Track names used directly as callees or explicit class bases."""

    def __init__(self, frozen):
        self.specific = set()
        super().__init__(frozen)

    def visit(self, node, owner, scope):
        if isinstance(node, ast.Call):
            self.specific.add(node.func)
        if isinstance(node, ast.ClassDef):
            self.specific.update(node.bases)
        super().visit(node, owner, scope)

    def add_fact(self, owner, node, kind, name=None, scope=None, **details):
        if kind == "reference" and node in self.specific:
            kind = "operand_reference"
        return super().add_fact(owner, node, kind, name, scope, **details)


ORIGIN_SUBJECTS = {f"{kind}_origin" for kind in ("data", "state", "condition", "reference", "call")}


class DependencyIndex(RoleIndex):
    """Record typed binding proposals for the name model to verify with the source."""

    def __init__(self, frozen):
        super().__init__(frozen)
        seen = set()
        for owner, target, line, kind, explanation in structural_bindings(self):
            if kind == "contains" or (owner, target, line, kind) in seen:
                continue
            seen.add((owner, target, line, kind))
            self.add_origin(owner, target, line, kind, explanation)
        flow = ReachingDefinitions(self)
        sites = {row["id"]: row for row in flow.results()}
        resolve_dispatch(self, sites)
        resolve_methods(self, flow, sites)
        for site, row in sites.items():
            for target, guard in row.get("conditions", {}).items():
                self.add_origin(row["unit"], target, row["line"], "call", guard, site=site)

    def add_origin(self, owner, target, line, kind, explanation, **extra):
        self.facts.append(dict(id=f"fact:{len(self.facts)}", unit=owner, file=self.units[owner]["file"],
                               kind=f"{kind}_origin", scope=owner, binding=None, name=kind,
                               line=line, col=0, end_line=line, end_col=0, proposal=target,
                               explanation=explanation, **extra))


async def investigate_with_hierarchy(provider, tools, unit, model, effort, record, *, scope):
    unit["analysis_scope"] = scope
    unit["reference_instruction"] = ("A direct reference must evaluate to the target node itself. An assignment "
                                     "or parameter in another function identifies a binding site, not a reference "
                                     "to that function. Cite the target's definition fact for a structural reference.")
    index = tools.index
    first_line = min(r["line"] for r in tools.batch)
    start = max(index.units[tools.uid]["line"], first_line - 8)
    page = tools.invoke("read_unit", {"unit": tools.uid, "start": start})
    unit["source_page"] = page
    record(state="initial_source_page", unit_id=tools.uid, start=page["start"], end=page["end"])
    origins = [r for r in tools.batch if r["kind"] in ORIGIN_SUBJECTS]
    if origins:
        unit["origin_evidence"] = []
        for row in origins:
            target = row["proposal"]
            target_unit = index.units[target]
            candidates = [r for r in index.by_file_facts[target_unit["file"]]
                          if r.get("target") == target or (r["unit"] == target and r["kind"] in
                                                           {"parameter", "assignment", "definition", "import"})]
            matches = [r for r in candidates if r["name"] and r["name"] in row["explanation"]]
            evidence = (matches or candidates)[:4]
            tools.observed.update(r["id"] for r in evidence)
            unit["origin_evidence"].append(dict(fact=row["id"],
                source_line=index.lines[row["file"]][row["line"] - 1],
                target_facts=[compact_fact(r, include_owner=True) for r in evidence]))
        unit["origin_instruction"] = (
            "Verify each typed origin proposal separately. Data reads an enclosing or imported value. Condition "
            "uses the value in a guard. State writes or mutates it. Reference imports or evaluates a structural "
            "node. For a call_origin, check whether this specific conditional receiver can enter the caller "
            "body and dispatch to the indicated declaration. Record the actual enabling condition when verified. "
            "Verify the binding scope, source line, identity and access before submitting a related "
            "finding. Use unresolved if the indicated relationship cannot be established.")
        record(state="origin_context", items=unit["origin_evidence"])
    if any(row["kind"] == "definition" for row in tools.batch):
        unit["declaration_instruction"] = (
            "Each definition occurrence represents direct structural containment. Inspect its exact target in "
            "the inventory. Submit a separate related, confirmed finding for each declared unit, cite the "
            "definition's own fact and use its target ID, even when the declaration is nested in this unit.")
    calls = {index.call_ids[node]: node for node in index.call_ids}
    dispatch = {}
    for row in tools.batch:
        if row["kind"] != "call":
            continue
        choices = dispatch_proofs(index, row["unit"], calls[row["site"]])
        if not choices:
            continue
        items = []
        for target, condition in choices.items():
            definition = next(f for f in index.by_symbol[index.units[target]["name"]]
                              if f.get("target") == target)
            tools.observed.add(definition["id"])
            items.append(dict(target=target, definition=definition["id"], condition=condition))
        dispatch[row["id"]] = items
    if dispatch:
        unit["finite_collection_flow"] = dispatch
        unit["conditional_dispatch_instruction"] = (
            "Inspect this source-derived finite binding trace and the call site. For each reachable target of "
            "a traced occurrence, submit an individual finding (the same occurrence may have several) with "
            "the actual enabling guard and cited declaration. A fully established conditional edge is confirmed. "
            "Include every verified alternative in one submit_findings call before finishing the assignment.")
        record(state="finite_collection_context", items=dispatch)
    symbols = {row["name"] for row in tools.batch if row["kind"] in {"reference", "call", "base"}}
    declarations = []
    for symbol in sorted(symbols):
        for row in index.by_symbol.get(symbol, ()):
            if row["kind"] not in {"definition", "import"}:
                continue
            declaration = compact_fact(row, include_owner=True)
            definition = index.definitions.get(row.get("target"))
            if definition is not None and getattr(definition, "decorator_list", None):
                declaration["decorators"] = [ast.unparse(d) for d in definition.decorator_list]
            declarations.append(declaration)
            tools.observed.add(row["id"])
    unit["matching_declarations_and_imports"] = declarations
    unit["binding_instruction"] = ("Look for bindings in enclosing lexical scopes and exported imports in project "
                                   "modules. A sibling or nested definition with a different unit ID is related, "
                                   "including local classes constructed by their enclosing function. Name matches "
                                   "are search leads only. Establish visibility and import provenance from source. "
                                   "At a call, verify the final decorated binding: a command object or registered "
                                   "callback can have a different direct callee than its original definition.")
    unit["reference_instruction"] += (" Attribute ownership and the class of a receiver are not the value of an "
                                      "attribute. To return a class as the target of an attribute reference, "
                                      "verify that the attribute value is the class object.")
    record(state="declaration_context", declarations=declarations)
    owner = index.units[unit["id"]].get("parent")
    if owner and index.units[owner]["kind"] == "class":
        pending = [owner]
        hierarchy = {}
        names = {row.get("name") for row in tools.batch}
        for row in tools.batch:
            if row.get("site") and row["kind"] == "call":
                names.add(index.calls[row["site"]]["expression"].rsplit(".", 1)[-1])
        while pending:
            uid = pending.pop()
            if uid in hierarchy:
                continue
            methods = [row for row in index.by_file_facts[index.units[uid]["file"]]
                       if row["unit"] == uid and row["kind"] == "definition" and row["name"] in names]
            tools.observed.update(row["id"] for row in methods)
            hierarchy[uid] = dict(bases=index.bases[uid], unknown_bases=uid in index.dynamic_bases,
                                  matching_members=[compact_fact(row, include_owner=True) for row in methods])
            pending.extend(index.bases[uid])
        unit["lexical_class_and_bases"] = hierarchy
        unit["receiver_instruction"] = ("Use these declarations as source evidence. Check the actual receiver and "
                                        "overrides before attributing a call to an inherited method.")
        record(state="hierarchy_context", hierarchy=hierarchy)
    return await investigate(provider, tools, unit, model, effort, record, request_limit=24, transport_attempts=3)


class StructuralTools(NameTools):
    def validate(self, row):
        super().validate(row)
        target = row["target"]
        for uid in row["ids"]:
            fact = self.facts[uid]
            if fact["kind"] == "definition" and (target != fact["target"] or row["certainty"] != "confirmed"):
                raise ValueError("For a declaration cite its own definition fact and submit the declared "
                                 "target ID as related/confirmed, separately from other definitions.")
            if target == self.uid and fact["kind"] == "call":
                if not any(self.facts[key].get("target") == target for key in row["evidence"]):
                    raise ValueError("A call to the current unit is a recursive call. Cite its own declaration "
                                     "and verify the callable, separately from the values of its arguments.")
            if (target and fact["kind"] == "reference" and not fact.get("receiver")
                    and fact.get("binding") in self.index.units and self.index.units[target]["kind"] == "module"):
                binding = fact["binding"]
                resolved = origin(self.index, binding, fact["name"])
                if resolved and self.index.definition_ids.get(resolved[1]):
                    raise ValueError("The imported expression resolves to a declaration within a module. "
                                     "Inspect and cite that declaration as the reference target.")
                if resolved and isinstance(resolved[1], (ast.Assign, ast.AnnAssign)) and binding == target:
                    raise ValueError("The referenced value is bound in the module. The module is only its "
                                     "binding scope. Establish a module-valued expression before submitting.")
                imports = [r for r in self.index.symbols[binding, fact["name"]] if r["kind"] == "import"]
                if len(imports) == 1 and not imports[0]["module"] and not imports[0]["level"]:
                    imported = imports[0]["imported"]
                    bound = fact["name"] if fact["name"] == imported.split(".")[0] else imported
                    if module_name(self.index.units[target]["file"]) != bound:
                        raise ValueError("The referenced import denotes a different module than the target.")
        if not target or target == self.uid or self.index.units[target]["kind"] == "module":
            return
        if any(self.facts[uid]["kind"] == "reference" for uid in row["ids"]):
            if not any(self.facts[key].get("target") == target for key in row["evidence"]):
                raise ValueError("A reference to a structural value requires evidence of its declaration. "
                                 "Inspect the definition by name. Reading an attribute written in a function "
                                 "does not reference that function.")


async def run(root, paper, directory, *, baseline=False, grouped=True):
    revision, frozen = snapshot(root, directory)
    directory.mkdir(parents=True)
    for path in (Path(__file__), Path(__file__).resolve().parents[1] / "name_connections.py"):
        shutil.copyfile(path, directory / path.name)
    model, effort, workers = "gpt-6-luna", "medium", 4
    write(directory, "run.json", dict(snapshot=revision, model=model, effort=effort,
                                     workers=workers, paper=paper))
    if grouped and not baseline and {"data", "state", "condition"} & set(paper["kinds"]):
        from experiments.name_ledger import run_grouped
        return await run_grouped(root, paper, directory, revision, frozen)
    ranges = defaultdict(list)
    for question in paper["questions"]:
        ranges[question["path"]].append(question)

    def questions_at(path, line):
        return [q for q in ranges[path] if q["line"] <= line <= q["end_line"]]

    raw = directory / "names"
    provider = await create_provider()
    async with provider.client:
        verify_model(await provider.models(), model, effort)
        options = {} if baseline else dict(index_class=RoleIndex,
                                           investigate_batch=partial(investigate_with_hierarchy, scope=paper["scope"]),
                                           tools_class=StructuralTools, declaration_edges=True)
        if not baseline and {"data", "state", "condition"} & set(paper["kinds"]):
            # Binding sites remain searchable as evidence for every model decision.
            # Assign only occurrences capable of producing an outgoing node relation.
            options.update(index_class=DependencyIndex, subjects={"call", "base", "reference", "definition"}
                           | ORIGIN_SUBJECTS)
        summary = await run_name_connections(
            frozen, revision, raw, provider, model, effort, workers,
            assigned=lambda row: bool(questions_at(row["file"], row["line"])), **options)

    edges = json.loads((raw / "relations.json").read_text(encoding="utf-8"))
    units = frozen["units"]
    answers = {}
    for edge in edges:
        owner = units[edge["source"]]
        for site in edge["sites"]:
            for question in questions_at(owner["file"], site["line"]):
                kinds = paper.get("question_kinds", {}).get(question["id"], paper["kinds"])
                if edge["kind"] not in kinds:
                    continue
                row = dict(id=question["id"], source=node_name(owner), target=node_name(units[edge["target"]]),
                           kind=edge["kind"], status=edge["certainty"])
                answer = answers.setdefault(tuple(row.values()), dict(row, conditions=[]))
                if site["condition"] and site["condition"] not in answer["conditions"]:
                    answer["conditions"].append(site["condition"])
    submitted = list(answers.values())
    facts = {row["id"]: row for row in json.loads((raw / "facts.json").read_text(encoding="utf-8"))}
    decisions = json.loads((raw / "findings.json").read_text(encoding="utf-8"))
    unresolved = {r["fact"]: r["reason"] for r in decisions["accepted"] if r["certainty"] == "unresolved"}
    unresolved.update({key: "No finding submitted for the assigned occurrence" for key in decisions["omitted"]})
    for key, reason in unresolved.items():
        fact = facts[key]
        kind = fact["kind"].removesuffix("_origin") if fact["kind"] in ORIGIN_SUBJECTS else {
            "call": "call", "base": "inheritance", "reference": "reference", "definition": "contains",
        }.get(fact["kind"])
        for question in questions_at(fact["file"], fact["line"]):
            if kind in paper.get("question_kinds", {}).get(question["id"], paper["kinds"]):
                submitted.append(dict(id=question["id"], kind=kind, source=node_name(units[fact["unit"]]),
                                      target=None, status="unresolved", fact=key, line=fact["line"], reason=reason))
    write(directory, "answers.json", submitted)
    return summary
