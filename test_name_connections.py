"""Name provenance uses source evidence and retains exact direct call sites."""
import json
from pathlib import Path
import tempfile
import unittest

from connection_compare import compare_connections, compare_predictions, compile_oracle
from connection_flow import ReachingDefinitions
from connection_run import write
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
