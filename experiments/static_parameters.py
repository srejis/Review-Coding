"""Recover concrete receiver classes from constructor results passed at source call sites."""
import ast

from experiments.static_collections import assigned


def argument(call, definition, name):
    for kw in call.keywords:
        if kw.arg == name:
            return kw.value
    params = [*definition.args.posonlyargs, *definition.args.args]
    for i, arg in enumerate(params):
        if arg.arg == name:
            if i < len(call.args):
                return call.args[i]
            j = i - len(params) + len(definition.args.defaults)
            if j >= 0:
                return definition.args.defaults[j]
    return None


class ParameterOrigins:
    def __init__(self, index, rows):
        self.index = index
        self.rows = rows
        self.parents = {child: node for node in index.owners for child in ast.iter_child_nodes(node)}
        self.calls_to = {}
        self.definitions = {}
        self.returns = {}
        for call, site in index.call_ids.items():
            for target in rows[site]["targets"]:
                self.calls_to.setdefault(target, []).append(call)
        for node, owner in index.owners.items():
            if isinstance(node, ast.Return) and isinstance(node.value, ast.Call):
                self.returns.setdefault(owner, []).append(node.value)
            target, expr = assigned(node)
            if isinstance(target, ast.Name):
                self.definitions.setdefault((owner, target.id), []).append((node.lineno, expr))

    def selector_case(self, owner, actual, value):
        """Return source evidence for this actual argument, or None if the case is ruled out."""
        if actual is None:
            return None
        if isinstance(actual, ast.Constant):
            return repr(value) if actual.value == value else None
        if not isinstance(actual, ast.Name):
            return f"{ast.unparse(actual)} equal to {value!r}"
        child = actual
        path = self.index.units[owner]["file"]
        while (parent := self.parents.get(child)) is not None and self.index.owners.get(parent) == owner:
            if isinstance(parent, ast.For) and child in parent.body and isinstance(parent.target, ast.Name) and parent.target.id == actual.id:
                seq = parent.iter
                if isinstance(seq, (ast.List, ast.Tuple, ast.Set)) and all(isinstance(e, ast.Constant) for e in seq.elts):
                    # A later write can decouple the argument from the loop element.
                    # Do not cite this iteration as a witness in that case.
                    if any(isinstance(n, ast.Name) and n.id == actual.id and
                           isinstance(n.ctx, (ast.Store, ast.Del)) and self.index.owners.get(n) == owner
                           and (n.lineno, n.col_offset) < (actual.lineno, actual.col_offset)
                           for stmt in parent.body for n in ast.walk(stmt)):
                        return None
                    match = next((e for e in seq.elts if e.value == value), None)
                    if match is None:
                        return None
                    return (f"{actual.id} equal to {value!r}, which the loop at {path}:{parent.lineno} "
                            f"takes from its literal member at {path}:{match.lineno}")
                break
            child = parent
        return f"{actual.id} equal to {value!r}"

    def values(self, owner, expr, seen=()):
        if expr is None or (owner, expr) in seen:
            return {}
        seen = (*seen, (owner, expr))
        result = {}
        if isinstance(expr, ast.Name):
            binding = self.index.binding(owner, expr.id)
            for line, value in self.definitions.get((binding, expr.id), ()):
                if line < expr.lineno or owner != binding:
                    result.update(self.values(binding, value, seen))
            return result
        if not isinstance(expr, ast.Call):
            return result
        row = self.rows[self.index.call_ids[expr]]
        for target in row["targets"]:
            function = self.index.definitions[target]
            if isinstance(function, ast.ClassDef):
                result[target] = f"Construction at {row['file']}:{row['line']}"
            for returned in self.returns.get(target, ()):
                constructor = self.rows[self.index.call_ids[returned]]
                for cls, selector in constructor.get("selectors", {}).items():
                    actual = argument(expr, function, selector["name"])
                    case = self.selector_case(owner, actual, selector["value"])
                    if case is None:
                        continue
                    result[cls] = (f"Factory call {row['file']}:{row['line']} with {case}; "
                                   f"returns class {self.index.units[cls]['scope']}")
        return result

    def parameter(self, owner, name):
        result = {}
        for caller in self.calls_to.get(owner, ()):
            source = self.index.owners[caller]
            actual = argument(caller, self.index.definitions[owner], name)
            for cls, condition in self.values(source, actual).items():
                result[cls] = f"{condition}; supplied to {name} at {self.index.units[source]['file']}:{caller.lineno}"
        for _, expr in self.definitions.get((owner, name), ()):
            result.update(self.values(owner, expr))
        return result
