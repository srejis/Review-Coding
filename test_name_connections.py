"""Name provenance uses source evidence and retains exact direct call sites."""
import json
from pathlib import Path
import tempfile
import unittest
import zipfile

from connection_compare import compare_connections, compare_predictions, compile_oracle
from connection_flow import ReachingDefinitions
from connection_run import write
from experiments.method_names import DependencyIndex, RoleIndex, StructuralTools
from experiments.name_ledger import check_decisions, forwarded_argument_paths, inventory, review_tool, wrapper_boundaries
from name_connections import NameIndex, NameTools, direct_relations
from source import snapshot
from test_dependencies import ScriptedProvider


class NameConnectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        root = Path(__file__).parent / "experiments" / "connection_cases"
        _, frozen = snapshot(root, self.directory)
        self.index = NameIndex(frozen)
        self.oracle = compile_oracle(self.index, json.loads((root / "oracle.json").read_text(encoding="utf-8")))
        self.facts = {row["id"]: row for row in self.index.facts}

    def fact(self, scope, kind, name):
        return next(row for row in self.facts.values() if self.index.units[row["unit"]]["scope"] == scope and
                    row["kind"] == kind and row["name"] == name)

    def test_source_grounding_allows_targets_missing_from_static_candidates(self):
        row = self.fact("sample.py.dispatch", "call", "fn")
        other = self.fact("sample.py.entry", "call", "dispatch")
        definition = self.fact("library.py", "definition", "increment")
        static = {entry["id"]: entry for entry in ReachingDefinitions(self.index).results()}
        self.assertNotIn(definition["target"], static[row["site"]]["targets"])
        tools = NameTools(self.index, self.facts, row["unit"], [row])
        finding = dict(ids=[row["id"]], classification="related", target=definition["target"],
                       certainty="candidate", evidence=[definition["id"]],
                       condition="When a caller supplies increment as fn.", reason="fn binds the callable argument.")
        self.index.lines = {path: file["source"].splitlines() for path, file in self.index.files.items()}
        self.assertEqual(tools.submit([finding])["covered"], 0)
        tools.invoke("lookup_name", dict(name="increment", kind="definition"))
        self.assertEqual(tools.submit([{**finding, "ids": [other["id"]]}])["covered"], 0)
        self.assertEqual(tools.submit([finding])["outstanding"], [])
        accepted = tools.accepted[row["id"]]
        edges = direct_relations(self.facts, accepted)
        self.assertEqual([(edge["source"], edge["target"], edge["sites"][0]["site"]) for edge in edges],
                         [(row["unit"], definition["target"], row["site"])])

    def test_reference_does_not_become_call_and_nested_calls_remain_distinct(self):
        reference = self.fact("sample.py.stored_only", "reference", "step")
        definition = self.fact("library.py", "definition", "increment")
        finding = dict(fact=reference["id"], target=definition["target"], certainty="confirmed",
                       evidence=[definition["id"]], condition="", reason="Imported alias.")
        self.assertEqual([row["kind"] for row in direct_relations(self.facts, [finding])], ["reference"])
        inner = self.fact("sample.py.indirect", "call", "factory")
        outer = self.fact("sample.py.indirect", "call", "factory()")
        self.assertEqual(inner["line"], outer["line"])
        self.assertNotEqual(inner["site"], outer["site"])

    def test_callee_and_stored_callable_have_distinct_roles(self):
        root = self.directory / "role_fixture"
        root.mkdir()
        (root / "example.py").write_text(
            "class Base: pass\nclass Child(Base): pass\ndef factory(): pass\n"
            "def run():\n    result = factory()\n    return factory\n", encoding="utf-8")
        _, frozen = snapshot(root, self.directory / "output")
        index = RoleIndex(frozen)
        roles = [(r["name"], r["line"], r["kind"]) for r in index.facts]
        self.assertIn(("Base", 2, "operand_reference"), roles)
        self.assertIn(("factory", 5, "operand_reference"), roles)
        self.assertIn(("factory", 6, "reference"), roles)
        self.assertIn(("factory", 5, "call"), roles)

    def test_assignment_owner_is_insufficient_evidence_of_a_function_reference(self):
        reference = self.fact("sample.py.stored_only", "reference", "step")
        other = self.fact("sample.py.entry", "call", "dispatch")
        tools = StructuralTools(self.index, self.facts, reference["unit"], [reference])
        tools.observed.add(other["id"])
        finding = dict(ids=[reference["id"]], classification="related", target=other["unit"],
                       certainty="confirmed", evidence=[other["id"]], condition="", reason="Binding source.")
        self.assertEqual(tools.submit([finding])["covered"], 0)

    def test_structural_origins_preserve_guard_write_and_value_use(self):
        root = self.directory / "binding_fixture"
        root.mkdir()
        (root / "bindings.py").write_text(
            "def outer(flag, result):\n    def inner():\n        nonlocal result\n"
            "        if flag:\n            result = 2\n        return result\n    return inner\n",
            encoding="utf-8")
        _, frozen = snapshot(root, self.directory / "output")
        index = DependencyIndex(frozen)
        proposals = {(r["kind"], r["line"], index.units[r["proposal"]]["name"])
                     for r in index.facts if "proposal" in r}
        for kind, line in [("condition_origin", 4), ("state_origin", 5), ("data_origin", 6)]:
            self.assertIn((kind, line, "outer"), proposals)

    def test_grouped_review_keeps_distinct_source_ranges_and_requires_full_decisions(self):
        root = self.directory / "repeat_fixture"
        root.mkdir()
        (root / "source.py").write_text("def run():\n    len([])\n    len(())\n", encoding="utf-8")
        _, frozen = snapshot(root, self.directory / "output")
        index = NameIndex(frozen)
        rows = {row["id"]: row for row in ReachingDefinitions(index).results()}
        paper = dict(kinds=["call"], questions=[
            dict(id="all", path="source.py", line=1, end_line=3),
            dict(id="first", path="source.py", line=2, end_line=2)])
        bundles, _, _ = inventory(index, index, rows, [], paper)
        calls = [p for groups in bundles.values() for p in groups.values()]
        self.assertEqual({tuple(p["questions"]) for p in calls}, {("all", "first"), ("all",)})
        proposals = {"a": calls[0], "b": calls[1]}
        with self.assertRaises(ValueError):
            check_decisions(dict(decisions=[dict(id="a", verdict="external")]), proposals)

    def test_empty_inventory_and_external_returned_wrapper(self):
        self.assertEqual(review_tool({})["parameters"]["required"], ["additional"])
        self.assertEqual(check_decisions({"additional": []}, {}), {})
        root = self.directory / "wrapper_fixture"
        root.mkdir()
        (root / "example.py").write_text(
            "from worker import background\ndef callback(): pass\n"
            "def entry():\n    return background(callback)()\n",
            encoding="utf-8")
        _, frozen = snapshot(root, self.directory / "output")
        index = NameIndex(frozen)
        entry = next(uid for uid, u in index.units.items() if u["name"] == "entry")
        boundaries = wrapper_boundaries(index, {"worker.background": {"source": "worker.py", "line": 10}})
        self.assertIn((4, "example.py::callback"), boundaries[entry])

    def test_forwarded_argument_retains_actual_callers_type(self):
        root = self.directory / "forwarding"
        root.mkdir()
        (root / "sample.py").write_text(
            "from worker import background\n"
            "class Form: pass\nclass Upload: pass\n"
            "def consume(payload: Form): return payload.value\n"
            "def submit(body: Upload):\n    return background(consume)(body)\n",
            encoding="utf-8")
        _, frozen = snapshot(root, self.directory / "output")
        index = NameIndex(frozen)
        with zipfile.ZipFile(self.directory / "worker.whl", "w") as archive:
            archive.writestr("worker.py", "def background(fn):\n    return lambda *a: fn(*a)\n")
        contract = dict(source="worker.py", line=1, url="https://example.invalid/worker.whl")
        boundaries = wrapper_boundaries(index, {"worker.background": contract})
        paths = forwarded_argument_paths(index, boundaries, self.directory)
        by_name = {u["name"]: uid for uid, u in index.units.items()}
        actual, = paths[by_name["consume"], by_name["Upload"]]
        self.assertEqual((actual["formal"], actual["actual"], actual["invocation_line"]),
                         ("payload", "body", 6))
        self.assertEqual(actual["forwarding_body"][-1], "    return lambda *a: fn(*a)")
        self.assertNotIn((by_name["consume"], by_name["Form"]), paths)

    def test_score_conditional_target_and_external_boundary(self):
        directory = self.directory / "static-review"
        directory.mkdir()
        branch = next(row for row in self.oracle if row.get("label") == "two conditional bindings")
        external = next(row for row in self.oracle if row.get("boundary") == "external")
        write(directory, "decisions.json", dict(accepted=[
            dict(site=branch["site"], target=branch["target_units"][0], certainty="confirmed", reason="test"),
            dict(site=external["site"], target=None, certainty="external", reason="builtin"),
        ]))
        result = compare_predictions(self.index, self.directory, self.oracle)["metrics"]["static-review"]
        self.assertEqual(result["wrong_confirmed"], 1)
        self.assertEqual(result["matched_boundaries"], 1)


class ComparisonTests(unittest.IsolatedAsyncioTestCase):
    async def test_same_frozen_snapshot_through_all_three_connection_only_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "src"
            root.mkdir()
            (root / "sample.py").write_text("def target():\n    return 1\ndef caller():\n    return target()\n",
                                            encoding="utf-8")
            output = root.parent / "output"
            _, frozen = snapshot(root, output)
            oracle = root.parent / "oracle.json"
            oracle.write_text(json.dumps([dict(source="sample.py.caller", expression="target",
                                               targets=["sample.py.target"])]), encoding="utf-8")

            class Provider(ScriptedProvider):
                def __init__(self):
                    super().__init__(frozen, {"caller": ["target"]})
                    self.client = self

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *exc):
                    pass

                async def generate(self, model, effort, instructions, messages, tools):
                    content = messages[0]["content"]
                    if content.startswith("["):
                        row, = json.loads(content)
                        return self.call("submit_relations", relations=[dict(site=row["site"],
                            target=self.ids["target"], certainty="confirmed", reason="Local function.")])
                    if not content.startswith("{"):
                        return await super().generate(model, effort, instructions, messages, tools)
                    occurrences = json.loads(content)["occurrences"]
                    calls = [row for row in occurrences if row["kind"] == "call"]
                    if calls and len(messages) == 1:
                        return self.call("lookup_name", name="target", kind="definition")
                    non_calls = [row["id"] for row in occurrences if row["kind"] != "call"]
                    findings = [dict(ids=non_calls, classification="local", target=None, certainty="confirmed",
                                     evidence=non_calls[:1], reason="In-scope occurrence.", condition="")]
                    if calls:
                        definition, = json.loads(messages[-1]["output"])["items"]
                        findings.append(dict(ids=[row["id"] for row in calls], classification="related",
                                             target=definition["target"], certainty="confirmed", evidence=[definition["id"]],
                                             reason="The name refers to the local function definition.", condition=""))
                    return self.call("submit_findings", findings=findings)

            async def create():
                return Provider()

            report = await compare_connections(root, output, "gpt-6-luna", "medium", 4, create, oracle=oracle)
            self.assertEqual({run["snapshot"] for run in report["runs"].values()}, {report["snapshot"]})
            self.assertEqual({run["state"] for run in report["runs"].values()}, {"completed"})
            self.assertEqual([item["correct_confirmed"] for item in report["metrics"].values()], [1, 1, 1])
