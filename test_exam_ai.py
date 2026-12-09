import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from connection_index import ConnectionIndex
from experiments.ai_evidence import claims
from experiments.method_ai import expression_scopes, project
from source import snapshot


class AIExamOwnershipTests(unittest.TestCase):
    def test_binding_witness_with_optional_explanation(self):
        unit = dict(kind="function", file="pkg.py", scope="pkg.py.f")
        index = SimpleNamespace(units={"f": unit, "g": dict(unit, scope="pkg.py.g")})
        call = dict(file="pkg.py", unit="f", expression="g", line=2, targets=["g"], status="confirmed",
                    observations=[dict(target="g", reason=None)])
        item, = claims(index, {"site": call}, [])
        self.assertEqual(item["target"], "pkg.py::g")
        self.assertTrue(item["reason"])

    def test_nested_body_and_constructor_belong_to_different_units(self):
        source = """def outer():
    def helper():
        return 4
    class Handler:
        def visit(self):
            return helper()
    return Handler()
"""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "project"
            root.mkdir()
            (root / "nested.py").write_text(source, encoding="utf-8")
            _, frozen = snapshot(root, Path(temp) / "output")
        paper = dict(kinds=["call"], questions=[
            dict(id="inner", path="nested.py", line=6, end_line=6),
            dict(id="outer", path="nested.py", line=7, end_line=7),
        ])
        units = frozen["units"]
        scopes = expression_scopes(frozen, paper, ConnectionIndex(frozen))
        self.assertEqual({units[uid]["scope"]: set(questions) for uid, questions in scopes.items()}, {
            "nested.py.outer.Handler.visit": {"inner"}, "nested.py.outer": {"outer"},
        })
        ids = {u["scope"]: uid for uid, u in units.items()}
        outer = ids["nested.py.outer"]
        wrong_owner = dict(target=ids["nested.py.outer.helper"], kind="call", certainty="confirmed",
                           reason="Nested expression", evidence=[dict(unit=outer, line=6)])
        self.assertEqual(project(units, scopes, {outer: dict(relations=[wrong_owner])}, paper), [])
