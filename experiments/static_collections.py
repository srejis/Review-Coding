"""Resolve finite collection dispatch from source bindings and literal-valued class methods."""
import ast
from pathlib import PurePosixPath


def assigned(stmt):
    if isinstance(stmt, ast.AnnAssign):
        return stmt.target, stmt.value
    if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
        return stmt.targets[0], stmt.value
    return None, None


def origin(index, uid, name, seen=()):
    """Follow unconditional names and explicit from-imports, including package re-exports."""
    if (uid, name) in seen:
        return None
    unit = index.units[uid]
    node = index.file(unit["file"]).binding(uid, name)
    if isinstance(node, ast.ImportFrom):
        package = PurePosixPath(unit["file"]).parent.parts
        prefix = package[:len(package)+1-node.level] if node.level else ()
        module = ".".join((*prefix, *((node.module,) if node.module else ())))
        files = index.modules.get(module, ())
        if len(files) != 1:
            return None
        for alias in node.names:
            if (alias.asname or alias.name) == name:
                return origin(index, index.module_ids[files[0]], alias.name, (*seen, (uid, name)))
    if node is not None:
        return uid, node
    # FileRelations records Store nodes for variable assignments. Require exactly
    # one top-level assignment rather than accepting a conditional or nested write.
    facts = index.file(unit["file"])
    writes = facts.bindings[uid].get(name, [])
    if len(writes) == 1 and uid not in facts.wildcards:
        for stmt in index.definitions[uid].body:
            if assigned(stmt)[0] is writes[0]:
                return uid, stmt
    # Multiple plain stores within one owner can have different runtime values,
    # yet still have the very same structural source owner.
    if writes and all(isinstance(w, ast.Name) and isinstance(w.ctx, ast.Store) for w in writes):
        return uid, writes[0]
    return None


def constant_method(index, cls, name):
    definition = index.file(index.units[cls]["file"]).binding(cls, name)
    if not isinstance(definition, ast.FunctionDef):
        return None
    if any(not isinstance(d, ast.Name) or d.id not in {"classmethod", "staticmethod"}
           for d in definition.decorator_list):
        return None
    body = definition.body
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
        body = body[1:]
    if len(body) == 1 and isinstance(body[0], ast.Return) and isinstance(body[0].value, ast.Constant):
        return body[0].value.value
    return None


def registry_values(index, owner, source):
    if not isinstance(source, ast.Name):
        return
    resolved = origin(index, index.binding(owner, source.id), source.id)
    if not resolved:
        return
    module, assignment = resolved
    _, collect = assigned(assignment)
    if not (isinstance(collect, ast.Call) and isinstance(collect.func, ast.Name)
            and collect.func.id in {"list", "tuple"} and len(collect.args) == 1 and not collect.keywords):
        return
    values = collect.args[0]
    if not (isinstance(values, ast.Call) and isinstance(values.func, ast.Attribute) and
            values.func.attr == "values" and isinstance(values.func.value, ast.Name)):
        return
    mapping = values.func.value.id
    registered = mapping_values(index, module, mapping, assignment)
    return list(registered.values()) if registered is not None else None


def mapping_values(index, module, mapping, stop=None):
    registered = None
    for stmt in index.definitions[module].body:
        if stmt is stop:
            break
        target, value = assigned(stmt)
        if isinstance(target, ast.Name) and target.id == mapping:
            registered = {} if isinstance(value, ast.Dict) and not value.keys else None
        elif isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name) and target.value.id == mapping:
            if registered is None or not isinstance(value, ast.Name):
                return
            source_class = origin(index, module, value.id)
            if not source_class or not isinstance(source_class[1], ast.ClassDef) or source_class[1].decorator_list:
                return
            cls = index.definition_ids[source_class[1]]
            key = target.slice
            literal = None
            if isinstance(key, ast.Constant):
                literal = key.value
            elif (isinstance(key, ast.Call) and isinstance(key.func, ast.Attribute) and
                  isinstance(key.func.value, ast.Name) and key.func.value.id == value.id and not key.args and not key.keywords):
                literal = constant_method(index, cls, key.func.attr)
            if literal is None:
                return
            registered[literal] = cls
        elif registered is not None and any(isinstance(n, ast.Name) and n.id == mapping for n in ast.walk(stmt)):
            # Reading keys before collecting values does not mutate the mapping.
            reads = [n for n in ast.walk(stmt) if isinstance(n, ast.Name) and n.id == mapping]
            read_only = {n.value for n in ast.walk(stmt) if isinstance(n, ast.Attribute) and n.attr in {"keys", "values", "items"}}
            if any(n not in read_only for n in reads):
                return
    return registered


def dispatch_proofs(index, owner, call, selectors=None):
    if not isinstance(call.func, ast.Name):
        return {}
    variable = call.func.id
    # Follow a simple first-match selection. Do not combine alternatives from
    # independent assignments to the variable outside this pattern.
    facts = [f for f in index.by_symbol[variable] if f["binding"] == owner and f["kind"] in
             {"assignment", "definition", "import", "parameter", "deletion"}]
    if len(facts) != 2:
        return {}
    for loop in index.definitions[owner].body:
        if (not isinstance(loop, ast.For) or loop.lineno >= call.lineno or not isinstance(loop.target, ast.Name)
                or len(loop.body) != 1 or not isinstance(loop.body[0], ast.If) or loop.orelse):
            continue
        guard = loop.body[0]
        if guard.orelse or len(guard.body) != 2 or not isinstance(guard.body[1], ast.Break):
            continue
        target, value = assigned(guard.body[0])
        if not (isinstance(target, ast.Name) and target.id == variable and isinstance(value, ast.Name)
                and value.id == loop.target.id):
            continue
        test = guard.test
        if not (isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], ast.Eq)
                and isinstance(test.comparators[0], ast.Name)):
            continue
        left = test.left
        if not (isinstance(left, ast.Call) and isinstance(left.func, ast.Attribute)
                and isinstance(left.func.value, ast.Name) and left.func.value.id == value.id and not left.args and not left.keywords):
            continue
        classes = registry_values(index, owner, loop.iter)
        if not classes:
            continue
        alternatives, seen = {}, set()
        for cls in classes:
            key = constant_method(index, cls, left.func.attr)
            if key is None:
                return {}
            if key not in seen:
                alternatives[cls] = f"{test.comparators[0].id} == {key!r} and execution reaches line {call.lineno}"
                if selectors is not None:
                    selectors[cls] = dict(name=test.comparators[0].id, value=key)
                seen.add(key)
        return alternatives
    return {}


def resolve_dispatch(index, rows):
    for call, site in index.call_ids.items():
        row = rows[site]
        if row["status"] not in {"unresolved", "candidate"}:
            continue
        selectors = {}
        proofs = dispatch_proofs(index, row["unit"], call, selectors)
        if not proofs:
            continue
        if set(row["targets"]) - proofs.keys():
            continue
        row.update(status="confirmed", targets=sorted(proofs), conditions=proofs, selectors=selectors,
                   observations=[dict(kind="local", target=target, reason=condition, receiver=None,
                                      value_path=[], program_path=[]) for target, condition in proofs.items()])
