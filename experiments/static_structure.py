"""Whole-snapshot structural proposals rooted in AST ownership and lexical binding."""
import ast
from collections import defaultdict

from experiments.static_collections import origin
from experiments.static_methods import source_class


def usage_kind(node, parents):
    if not isinstance(node.ctx, ast.Load):
        return "state"
    cur = node
    while (parent := parents.get(cur)) is not None:
        if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            break
        if isinstance(parent, (ast.Subscript, ast.Attribute)) and cur is parent.value and isinstance(parent.ctx, (ast.Store, ast.Del)):
            return "state"
        if isinstance(parent, ast.Attribute) and cur is parent.value and parent.attr in {
            "append", "extend", "clear", "insert", "pop", "remove", "update", "discard",
            "add", "setdefault", "sort", "reverse"
        }:
            call = parents.get(parent)
            if isinstance(call, ast.Call) and call.func is parent:
                return "state"
        if isinstance(parent, (ast.If, ast.While, ast.IfExp, ast.Assert)) and cur is parent.test:
            return "condition"
        cur = parent
    return "data"


def attribute_writers(index, flow, parents, forwarded):
    for node, owner in index.owners.items():
        if not isinstance(node, ast.Attribute) or not isinstance(node.value, ast.Name) or not isinstance(node.ctx, ast.Load):
            continue
        function = index.definitions[owner]
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        args = [*function.args.posonlyargs, *function.args.args, *function.args.kwonlyargs]
        cls = index.units[owner]["parent"]
        if cls not in index.methods or not args or args[0].arg != node.value.id:
            arg = next((a for a in args if a.arg == node.value.id), None)
            if not arg or not isinstance(arg.annotation, ast.Name):
                continue
            cls = source_class(index, owner, arg.annotation.id)
        classes = dict(forwarded.get((owner, node.value.id), {}))
        if cls:
            classes.setdefault(cls, "Declared receiver class")
        for recv, detail in classes.items():
            for base in flow.method_order(recv):
                writes = index.attribute_writes.get((base, node.attr), ())
                if not writes:
                    continue
                for writer in writes:
                    if writer != owner:
                        yield (owner, writer, node.lineno, usage_kind(node, parents),
                               f"{detail}. Receiver {index.units[recv]['scope']} reads {node.attr} written in {index.units[writer]['scope']}.")
                break


def analyze(index, flow=None, forwarded=None):
    specific = {call.func for call in index.call_ids}
    for definition in index.definitions.values():
        if isinstance(definition, ast.ClassDef):
            specific.update(definition.bases)
    parents = {child: node for node in index.owners for child in ast.iter_child_nodes(node)}
    writers = defaultdict(dict)
    reads = []
    for node, owner in index.owners.items():
        if not isinstance(node, ast.Name):
            continue
        binding = index.binding(owner, node.id)
        kind = usage_kind(node, parents)
        if kind == "state" and binding != owner:
            writers[binding, node.id][owner] = node.lineno
        elif kind in ("data", "condition") and isinstance(node.ctx, ast.Load):
            reads.append((owner, binding, node, kind))
    for owner, binding, node, kind in reads:
        for writer, line in writers.get((binding, node.id), {}).items():
            if writer == owner or (owner == binding and node.lineno < index.units[writer]["line"]):
                continue
            path = index.units[writer]["file"]
            statement = index.files[path]["source"].splitlines()[line-1].strip()
            yield (owner, writer, node.lineno, kind,
                   f"Read of shared {node.id}. {index.units[writer]['scope']} writes this same shared "
                   f"binding at {path}:{line} ({statement}). After that writer executes the new value reaches the reader. "
                   "This target identifies the writing function itself.")
    if flow is not None:
        yield from attribute_writers(index, flow, parents, forwarded or {})
    for uid, unit in index.units.items():
        if unit["kind"] in {"block", "module"}:
            continue
        yield unit["parent"], uid, unit["line"], "contains", "Structural declaration in its lexical parent's body."

    for node, owner in index.owners.items():
        module = index.module(owner)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and isinstance(node.ctx, ast.Load):
            cls = source_class(index, owner, node.value.id)
            if cls and owner != cls:
                values = index.symbols.get((cls, node.attr), ())
                if values and all(row["kind"] == "assignment" and "receiver" not in row and row["unit"] == cls for row in values):
                    yield (owner, cls, node.lineno, usage_kind(node, parents),
                           f"The attribute value {node.value.id}.{node.attr} comes from class assignment at "
                           f"{index.units[cls]['file']}:{values[0]['line']}. This attribute expression is distinct "
                           f"from the name read {node.value.id} that denotes the declaration.")
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                binding = alias.asname or alias.name
                resolved = origin(index, owner, binding)
                if not resolved:
                    continue
                scope, definition = resolved
                target = index.definition_ids.get(definition, scope)
                if owner != target:
                    yield owner, target, node.lineno, "reference", f"Explicit import of {alias.name}."
        if not isinstance(node, ast.Name) or node in specific:
            continue
        binding = index.binding(owner, node.id)
        resolved = origin(index, binding, node.id)
        if resolved:
            scope, definition = resolved
            declared = index.definition_ids.get(definition)
            if declared:
                if isinstance(node.ctx, ast.Load):
                    yield owner, declared, node.lineno, "reference", f"{node.id} denotes the structural declaration."
                continue
            if isinstance(definition, (ast.Import, ast.ImportFrom)):
                continue
            binding = scope
        elif binding == module and not index.symbols.get((binding, node.id)):
            continue
        if binding == owner or binding not in index.units:
            continue
        if any(f["kind"] == "import" for f in index.symbols[binding, node.id]) and not resolved:
            continue
        kind = usage_kind(node, parents)
        source_line = index.files[index.units[owner]["file"]]["source"].splitlines()[node.lineno-1].strip()
        reason = (f"{node.id} has its storage in {index.units[binding]['scope']}. "
                  f"Line {node.lineno} ({source_line}) performs a {kind} use of this binding.")
        yield owner, binding, node.lineno, kind, reason
