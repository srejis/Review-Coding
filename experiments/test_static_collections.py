"""A finite registry keeps its last value for duplicate keys before first-match dispatch."""
import textwrap
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from connection_index import ConnectionIndex
from connection_flow import ReachingDefinitions
from experiments.static_collections import dispatch_proofs, resolve_dispatch
from experiments.static_methods import resolve_methods
from experiments.static_parameters import ParameterOrigins
from experiments.static_structure import analyze
from experiments.static_wrappers import forwarding_wrappers
from source import index as index_source


class CollectionDispatchTest(unittest.TestCase):
    def test_unverified_dependency_release_has_no_contract(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "pyproject.toml").write_text('[tool.poetry.dependencies]\nasyncer = "^0.1.0"\n', encoding="utf-8")
            self.assertEqual(forwarding_wrappers(root, root), {})

    def test_overwritten_value_cannot_be_selected(self):
        source = textwrap.dedent("""
            class First:
                @classmethod
                def kind(cls): return 'a'
            class Last:
                @classmethod
                def kind(cls): return 'a'
            class Other:
                @classmethod
                def kind(cls): return 'b'

            registered = {}
            registered[First.kind()] = First
            registered[Last.kind()] = Last
            registered[Other.kind()] = Other
            choices = tuple(registered.values())

            def choose(wanted):
                selected = None
                for entry in choices:
                    if entry.kind() == wanted:
                        selected = entry
                        break
                if selected is None:
                    raise LookupError(wanted)
                return selected()
        """)
        path = "dispatch.py"
        index = ConnectionIndex(dict(units=index_source(source, path), files={path: dict(source=source)}))
        node, site = next((node, site) for node, site in index.call_ids.items()
                          if index.calls[site]["expression"] == "selected")
        proofs = dispatch_proofs(index, index.calls[site]["unit"], node)
        self.assertEqual({index.units[uid]["name"] for uid in proofs}, {"Last", "Other"})
        conditions = {index.units[uid]["name"]: cond for uid, cond in proofs.items()}
        self.assertIn("wanted == 'b'", conditions["Other"])

    def test_classmethod_dispatch_conditions_and_closure_state(self):
        source = textwrap.dedent("""
            class Base:
                @classmethod
                def target(cls): return 1
                @classmethod
                def indirect(cls): return cls.target()
            class Child(Base):
                @classmethod
                def target(cls): return 2
            def outer():
                saved = {}
                def store(k):
                    saved[k] = 1
                return store
        """)
        path = "model.py"
        index = ConnectionIndex(dict(units=index_source(source, path), files={path: dict(source=source)}))
        flow = ReachingDefinitions(index)
        rows = {row["id"]: row for row in flow.results()}
        resolve_methods(index, flow, rows)
        row, = [r for r in rows.values() if r["expression"] == "cls.target"]
        self.assertEqual({index.units[t]["scope"] for t in row["conditions"]},
                         {"model.py.Base.target", "model.py.Child.target"})
        self.assertTrue(any(index.units[owner]["name"] == "store" and index.units[target]["name"] == "outer"
                            and kind == "state" for owner, target, _, kind, _ in analyze(index)))

    def test_literal_loop_does_not_witness_an_absent_factory_selector(self):
        source = textwrap.dedent("""
            class Red:
                @classmethod
                def key(cls): return 'red'
            class Blue:
                @classmethod
                def key(cls): return 'blue'
            mapping = {}
            mapping[Red.key()] = Red
            mapping[Blue.key()] = Blue
            kinds = list(mapping.values())
            def factory(key):
                selected = None
                for kind in kinds:
                    if kind.key() == key:
                        selected = kind
                        break
                return selected()
            def use(obj): pass
            def open_input(input_name):
                use(factory(input_name))
            def limited_input():
                for name in ['red']:
                    for sample in [1]:
                        use(factory(name))
        """)
        path = "palette.py"
        index = ConnectionIndex(dict(units=index_source(source, path), files={path: dict(source=source)}))
        rows = {row["id"]: row for row in ReachingDefinitions(index).results()}
        resolve_dispatch(index, rows)
        origins = ParameterOrigins(index, rows)
        use = next(uid for uid, u in index.units.items() if u["name"] == "use")
        proofs = {index.units[uid]["name"]: proof for uid, proof in origins.parameter(use, "obj").items()}
        self.assertEqual(set(proofs), {"Red", "Blue"})
        self.assertIn("literal member at palette.py:", proofs["Red"])
        self.assertIn("input_name equal to 'blue'", proofs["Blue"])
        self.assertNotIn("literal member", proofs["Blue"])

    def test_annotation_without_internal_construction_is_an_open_boundary(self):
        source = textwrap.dedent("""
            class Base:
                def target(self): return 1
            class Child(Base):
                def target(self): return 2
            def consume(x: Base): return x.target()
            def main(): return consume(Child())
        """)
        path = "objects.py"
        index = ConnectionIndex(dict(units=index_source(source, path), files={path: dict(source=source)}))
        flow = ReachingDefinitions(index)
        rows = {row["id"]: row for row in flow.results()}
        resolve_methods(index, flow, rows)
        row, = [r for r in rows.values() if r["expression"] == "x.target"]
        self.assertEqual([index.units[t]["scope"] for t in row["targets"]], ["objects.py.Child.target"])
        self.assertIn("externally supplied", row["boundary"])


if __name__ == "__main__":
    unittest.main()
