"""Static receiver provenance for methods and finite sets of local implementation classes."""
import ast
from experiments.static_collections import assigned, constant_method, mapping_values, origin, registry_values
from experiments.static_parameters import ParameterOrigins


def source_class(index, owner, name):
    resolved = origin(index, index.binding(owner, name), name)
    if resolved and isinstance(resolved[1], ast.ClassDef):
        return index.definition_ids.get(resolved[1])


def receiver_classes(index, flow, call, owner, super_entries, witnesses, origins):
    func = call.func
    receiver = func.value
    if isinstance(receiver, ast.Attribute) and receiver.attr == "__class__":
        receiver = receiver.value
    if not isinstance(receiver, ast.Name):
        return ()
    name = receiver.id
    cls = source_class(index, owner, name)
    if cls:
        return (cls,)
    function = index.definitions[owner]
    cls = index.units[owner]["parent"]
    classes = [uid for uid, node in index.definitions.items() if isinstance(node, ast.ClassDef)]
    if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
        arguments = [*function.args.posonlyargs, *function.args.args]
        if cls in classes and arguments and arguments[0].arg == name and not any(
            isinstance(d, ast.Name) and d.id == "staticmethod" for d in function.decorator_list
        ):
            possible = []
            for uid in classes:
                order = flow.method_order(uid)
                if cls not in order:
                    continue
                implementation = next((index.methods[base][function.name] for base in order
                                       if function.name in index.methods[base]), None)
                if implementation == owner or (implementation, owner) in super_entries:
                    possible.append(uid)
            return possible
        for arg in arguments:
            if arg.arg != name or not arg.annotation:
                continue
            annotation = arg.annotation
            if isinstance(annotation, ast.Subscript) and ast.unparse(annotation.value).split(".")[-1] == "Optional":
                annotation = annotation.slice
            if isinstance(annotation, ast.Name):
                base = source_class(index, owner, annotation.id)
                if base:
                    known = origins.parameter(owner, name)
                    witnesses.update(known)
                    site = index.call_ids[call]
                    origins.rows[site]["boundary"] = (
                        f"The receiver parameter {name} admits externally supplied implementations. "
                        "Conditional local targets require constructor provenance in the source snapshot.")
                    return list(known)
    for node, context in index.owners.items():
        if context != owner or not isinstance(node, ast.stmt):
            continue
        if isinstance(node, ast.For) and node.lineno <= call.lineno <= node.end_lineno:
            if isinstance(node.target, ast.Name) and node.target.id == name:
                members = registry_values(index, owner, node.iter) or ()
                for i, uid in enumerate(members):
                    detail = f"Iteration {i+1} of the finite collection {ast.unparse(node.iter)} selects {index.units[uid]['scope']}"
                    key = constant_method(index, uid, func.attr)
                    witnesses[uid] = detail + (f", returning distinct selection key {key!r}" if key is not None else "")
                return members
        if node.lineno >= call.lineno:
            continue
        target, value = assigned(node)
        if (not isinstance(target, ast.Name) or target.id != name or not isinstance(value, ast.Call)
                or not isinstance(value.func, ast.Attribute) or value.func.attr != "get"
                or not isinstance(value.func.value, ast.Name)):
            continue
        variable = value.func.value.id
        resolved = origin(index, index.binding(owner, variable), variable)
        if resolved:
            m, decl = resolved
            target, _ = assigned(decl)
            if isinstance(target, ast.Name):
                members = mapping_values(index, m, target.id)
                if members:
                    key = ast.unparse(value.args[0]) if value.args else "the lookup key"
                    for literal, uid in members.items():
                        witnesses[uid] = (f"{key} == {literal!r}, selecting {index.units[uid]['scope']} "
                                          f"from {index.units[m]['file']}:{target.lineno} at lookup line {node.lineno}")
                    return list(members.values())
    return ()


def resolve_methods(index, flow, rows):
    origins = ParameterOrigins(index, rows)
    super_entries = {(r["unit"], t) for r in rows.values() if r["expression"].startswith("super().")
                     and r["status"] == "confirmed" for t in r["targets"]}
    for call, site in index.call_ids.items():
        if not isinstance(call.func, ast.Attribute):
            continue
        row = rows[site]
        witnesses = {}
        classes = receiver_classes(index, flow, call, row["unit"], super_entries, witnesses, origins)
        conditions = {}
        for cls in classes:
            for base in flow.method_order(cls):
                definition = index.file(index.units[base]["file"]).binding(base, call.func.attr)
                if definition:
                    if not isinstance(definition, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        break
                    if any(ast.unparse(d) not in ("staticmethod", "classmethod") for d in definition.decorator_list):
                        break
                    target = index.definition_ids[definition]
                    condition = witnesses.get(cls, f"{ast.unparse(call.func.value)} has source runtime class {index.units[cls]['scope']}")
                    conditions.setdefault(target, []).append(condition)
                    break
                if base in index.dynamic_bases:
                    break
        if not conditions or (set(row["targets"]) - conditions.keys() and not witnesses):
            continue
        proofs = {target: " or ".join(paths) for target, paths in conditions.items()}
        row.update(status="confirmed", targets=sorted(proofs), conditions=proofs,
                   observations=[dict(kind="local", target=t, reason=c, receiver=None, value_path=[], program_path=[])
                                 for t, c in proofs.items()])
