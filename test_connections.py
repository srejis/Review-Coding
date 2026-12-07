"""Regression cases for the isolated connection-only workflow."""
import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from connection_flow import ReachingDefinitions
from connection_index import ConnectionIndex
from connection_run import run_connections
from connection_tools import ConnectionTools, public_relations
from source import snapshot


LIBRARY = """
def normalize(data=None): return data
def resize(data=None): return data
class Base:
    def work(self): return normalize()
    def forward(self): return self.work()
handler = normalize
def change_handler():
    global handler
    handler = resize
"""

PROJECT = """
from lib import normalize as norm, resize
import lib as library

def direct(): return norm()
def qualified(): return library.resize()
def after_module_mutation():
    library.change_handler()
    return library.handler()
def copied():
    handler = norm
    alias = handler
    return alias()

def shadow():
    def norm(): pass
    return norm()

def unbound():
    norm()
    norm = resize

def conditional(mode):
    handler = norm
    if mode:
        handler = resize
    return handler()

def loop(items):
    handler = norm
    for item in items:
        handler = resize
    return handler()

def early(mode):
    handler = norm
    if mode:
        return
    handler = resize
    return handler()

def handler_argument(callback):
    return callback()
def callback_entry():
    return handler_argument(norm)
def factory():
    return resize
def returned():
    callback = factory()
    return callback()

class Child(library.Base):
    def __init__(self):
        self.handler = norm
    def replace(self):
        self.handler = resize
    def overwritten(self, data):
        self.handler = resize
        return self.handler(data)
    def via_method(self):
        self.replace()
        return self.handler()
    def work(self): return resize()

def constructed():
    instance = Child()
    return instance.work()

def inherited_dispatch():
    return Child().forward()

def distinct_instances():
    left = Child()
    right = Child()
    left.replace()
    return right.handler()

def set_and_raise(instance):
    instance.handler = resize
    raise RuntimeError()
def handle_exception():
    instance = Child()
    try:
        set_and_raise(instance)
    except RuntimeError:
        return instance.handler()

def final():
    handler = norm
    try:
        return
    finally:
        handler = resize
        handler()

def dynamic(instance, name):
    return getattr(instance, name)()

def on_one_line(): return norm(), resize()
"""

class ConnectionTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.location = Path(temp.name)
        self.root = self.location / "src"
        self.root.mkdir()
        (self.root / "lib.py").write_text(LIBRARY, encoding="utf-8")
        (self.root / "project.py").write_text(PROJECT, encoding="utf-8")
        def many_lines():
            return "\n".join(["from lib import normalize", "def partitioned():", *["    normalize()"] * 36])
        (self.root / "long.py").write_text(many_lines(), encoding="utf-8")
        _, frozen = snapshot(self.root, self.location / "results")
        self.index = ConnectionIndex(frozen)
        self.rows = ReachingDefinitions(self.index).results()
        self.calls = {row["id"]: row for row in self.rows}

    def find(self, unit, expression):
        return next(row for row in self.rows if self.index.units[row["unit"]]["name"] == unit
                    and row["expression"] == expression)

    def targets(self, row):
        return {self.index.units[uid]["scope"] for uid in row["targets"]}

    def test_bindings_and_state(self):
        for owner, expression, target in [
            ("direct", "norm", "lib.py.normalize"),
            ("qualified", "library.resize", "lib.py.resize"),
            ("after_module_mutation", "library.handler", "lib.py.resize"),
            ("copied", "alias", "lib.py.normalize"),
            ("shadow", "norm", "project.py.shadow.norm"),
            ("early", "handler", "lib.py.resize"),
            ("returned", "callback", "lib.py.resize"),
            ("overwritten", "self.handler", "lib.py.resize"),
            ("via_method", "self.handler", "lib.py.resize"),
            ("constructed", "instance.work", "project.py.Child.work"),
            ("distinct_instances", "right.handler", "lib.py.normalize"),
            ("final", "handler", "lib.py.resize"),
        ]:
            with self.subTest(owner=owner):
                row = self.find(owner, expression)
                self.assertEqual(self.targets(row), {target})
                self.assertEqual(row["status"], "confirmed")
        self.assertEqual(self.find("unbound", "norm")["status"], "unresolved")
        self.assertEqual(self.find("dynamic", "getattr(instance, name)")["status"], "unresolved")
        inherited = self.find("forward", "self.work")
        self.assertEqual(self.targets(inherited), {"lib.py.Base.work", "project.py.Child.work"})
        self.assertEqual(inherited["status"], "candidate")

    def test_conditional_paths_and_cross_function_evidence(self):
        for owner in ("conditional", "loop"):
            row = self.find(owner, "handler")
            self.assertEqual(row["status"], "candidate")
            self.assertEqual(self.targets(row), {"lib.py.normalize", "lib.py.resize"})
            kinds = {step["kind"] for obs in row["observations"] for step in obs["program_path"]}
            self.assertTrue(({"true", "false"} if owner == "conditional" else {"item", "exhausted"}) <= kinds)
        overwritten = self.find("overwritten", "self.handler")
        trail = overwritten["observations"][0]["value_path"]
        self.assertIn("overwritten_binding", {step["kind"] for step in trail})
        self.assertIn("reassignment", {step["kind"] for step in trail})
        callback = self.find("handler_argument", "callback")
        self.assertEqual(self.targets(callback), {"lib.py.normalize"})
        self.assertEqual(callback["status"], "candidate")
        trail = next(obs["value_path"] for obs in callback["observations"] if obs["target"])
        self.assertIn("argument", {step["kind"] for step in trail})
        caught = self.find("handle_exception", "instance.handler")
        self.assertEqual(self.targets(caught), {"lib.py.normalize", "lib.py.resize"})
        self.assertTrue(any(step["kind"] == "raise_to_caller" for obs in caught["observations"]
                            for step in obs["program_path"]))

    def test_submission_validation_and_partition_ownership(self):
        row = self.find("overwritten", "self.handler")
        candidate = self.find("conditional", "handler")
        same_line = self.find("on_one_line", "norm")
        other_call = self.find("on_one_line", "resize")
        tools = ConnectionTools(self.index, self.calls, [row["id"], candidate["id"], same_line["id"], other_call["id"]])
        self.assertNotEqual(same_line["id"], other_call["id"])
        valid = dict(site=row["id"], certainty="confirmed", target=row["targets"][0], reason="strong update")
        invalid = dict(valid, target=same_line["targets"][0])
        speculative = dict(valid, site=candidate["id"])
        reference = dict(valid, site=next(fact["id"] for fact in self.index.facts if fact["kind"] == "reference"))
        result = tools.submit([invalid, speculative, reference, valid])
        self.assertEqual(result["accepted"], 1)
        self.assertEqual(len(result["rejected"]), 3)
        self.assertEqual(len(tools.omissions()), 3)
        self.assertTrue(any(fact["kind"] == "assignment" and fact["binding"] for fact in
                            tools.execute("lookup_symbol", {"name": "handler"})["items"]))
        sites = [dict(site=row["id"], certainty=row["status"], target=row["targets"][0])
                 for row in self.rows if self.index.units[row["unit"]]["name"] == "partitioned"]
        edges = [edge for edge in public_relations(self.index, sites, self.calls) if edge["kind"] == "call"]
        self.assertEqual(len(edges), 1)
        self.assertEqual(len(edges[0]["sites"]), 36)
        self.assertEqual(self.index.units[edges[0]["source"]]["kind"], "function")

    def test_static_execution_persists_independent_artifacts(self):
        output = self.location / "results"
        report = asyncio.run(run_connections(self.root, output, None, None))
        self.assertEqual(report["state"], "static_only")
        self.assertEqual(report["model_requests"], 0)
        self.assertEqual(len(json.loads((output / "calls.json").read_text(encoding="utf-8"))), report["call_sites"])
        self.assertEqual(list(output.glob("*.sqlite3")), [])

    def test_agent_execution_reports_missing_and_invalid_submissions(self):
        directory = self.location / "small"
        directory.mkdir()
        (directory / "simple.py").write_text("def local(): pass\nlocal()\nprint()\nlen([])\n", encoding="utf-8")

        class Provider:
            @asynccontextmanager
            async def client(self):
                yield

            async def generate(self, model, effort, instructions, messages, tools):
                rows = json.loads(messages[0]["content"])
                if len(messages) == 1:
                    name, args = "lookup_symbol", {"name": "local", "kind": "definition"}
                else:
                    name = "submit_relations"
                    args = {"relations": [
                        dict(site=rows[0]["site"], target=next(iter(rows[0]["targets"])),
                             certainty="confirmed", reason="module-local function"),
                        dict(site=rows[1]["site"], target="invented", certainty="confirmed", reason="invalid"),
                    ]}
                return {"output": [{"type": "function_call", "call_id": name, "name": name,
                                    "arguments": json.dumps(args)}]}

        async def factory():
            provider = Provider()
            provider.client = provider.client()
            return provider

        output = self.location / "agent-run"
        report = asyncio.run(run_connections(directory, output, "mock", "none", factory))
        self.assertEqual(report["state"], "completed")
        self.assertEqual(report["model_requests"], 2)
        self.assertEqual(report["agent_confirmed_edges"], 1)
        self.assertEqual(report["agent_rejections"], 1)
        self.assertEqual(report["agent_missing_sites"], 2)
        self.assertEqual(report["total_tool_calls"], 2)


if __name__ == "__main__":
    unittest.main()
