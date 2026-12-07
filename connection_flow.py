"""Bounded reaching definitions over statement control-flow graphs."""
import ast
import builtins
from collections import defaultdict, deque
from dataclasses import dataclass, replace
from itertools import islice
from pathlib import PurePosixPath

from connection_cfg import DEFINITIONS, FUNCTIONS, header

STATE_LIMIT = 20
DEPTH_LIMIT = 5
PATH_LIMIT = 48
TRACE_LIMIT = 20
OBSERVATION_LIMIT = 20


def append(items, event, limit):
    return items if event in items else (*items, event)[-limit:]


@dataclass(frozen=True)
class Value:
    kind: str
    key: str
    receiver: str = ""
    trace: tuple = ()

    def via(self, event):
        return replace(self, trace=append(self.trace, event, TRACE_LIMIT))


def unknown(reason):
    return Value("unknown", reason)


NONE = Value("literal", "None")


@dataclass
class State:
    values: dict
    path: tuple = ()
    result: Value = NONE

    def event(self, event):
        return replace(self, path=append(self.path, event, PATH_LIMIT))

    def write(self, key, value):
        return replace(self, values={**self.values, key: value})


class ReachingDefinitions:
    def __init__(self, index):
        self.index = index
        self.units = index.units
        self.module_states = {}
        self.module_stack = set()
        self.observed = defaultdict(dict)
        self.limits = defaultdict(set)
        self.contexts = defaultdict(int)
        self.orders = {}
        self.exceptions = []
        self.suspended = {owner for node, owner in index.owners.items()
                          if isinstance(node, (ast.Yield, ast.YieldFrom))}
        self.global_changes = defaultdict(set)
        for fact in index.facts:
            if (fact["kind"] in {"assignment", "deletion", "import", "definition"} and
                    "receiver" not in fact and fact["binding"] in index.module_ids.values() and
                    fact["binding"] != fact["unit"]):
                self.global_changes[fact["binding"], fact["name"]].add(fact["unit"])
        self.execute_roots()

    def execute_roots(self):
        for uid in self.index.module_ids.values():
            self.load_module(uid)
        for uid, node in self.index.definitions.items():
            if not isinstance(node, FUNCTIONS):
                continue
            self.contexts[uid] = 0
            state = State(self.module_states[self.index.module(uid)])
            parent = self.units[uid]["parent"]
            args = [unknown("argument supplied by caller") for _ in self.parameters(node)]
            if self.units[parent]["kind"] == "class" and args and not node.decorator_list:
                identity = f"entry:{uid}"
                args[0] = Value("object", parent, identity)
                init = self.method(state, parent, "__init__")
                entries = [state]
                if init and init.kind == "function" and init.key != uid:
                    params = self.parameters(self.index.definitions[init.key])
                    inputs = [args[0], *(unknown("constructor argument") for _ in params[1:])]
                    entries = [end for end, _ in self.invoke(init.key, state, inputs, {}, (), None)]
                for entry in entries:
                    for key in entry.values:
                        if key[0] == identity and self.index.attribute_writes[parent, key[1]] - {
                            init.key if init else None
                        }:
                            original = entry.values[key]
                            entry = entry.write(key, replace(original, kind="unknown",
                                                             key="receiver may have changed before method entry",
                                                             receiver=""))
                    self.invoke_root(uid, entry, args)
            else:
                self.invoke_root(uid, state, args)

    def invoke_root(self, uid, state, args):
        list(self.invoke(uid, state, args, {}, (), None))
        changes = {key: unknown("global can be changed by another entry point")
                   for key, owners in self.global_changes.items() if owners - {uid} and key in state.values}
        if changes:
            list(self.invoke(uid, replace(state, values={**state.values, **changes}), args, {}, (), None))

    @staticmethod
    def parameters(node):
        return [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]

    def load_module(self, uid):
        if uid in self.module_states:
            return self.module_states[uid]
        if uid in self.module_stack:
            self.limits[uid].add("cyclic module initialization")
            return {}
        self.module_stack.add(uid)
        states, _ = self.run(uid, State({}), ())
        final = {}
        for key in set().union(*(end.values.keys() for end in states)):
            values = [end.values.get(key, unknown("binding missing on a module path")) for end in states]
            def identity(value):
                return (value.kind, value.key, value.receiver) if isinstance(value, Value) else value
            final[key] = values[0] if len({identity(v) for v in values}) == 1 else unknown(
                "module exit bindings differ by path")
        self.module_stack.remove(uid)
        self.module_states[uid] = final
        return final

    @staticmethod
    def event(uid, node, action, name=""):
        return uid, node.lineno, node.col_offset, action, name

    def resolve(self, uid, state, name):
        scope = self.index.binding(uid, name)
        value = state.values.get((scope, name))
        if value is None and self.units[uid]["kind"] == "class":
            value = state.values.get((self.index.module(uid), name))
        if value is not None:
            return value
        if scope == self.index.module(uid) and name in vars(builtins):
            return Value("external", f"builtins.{name}")
        return unknown(f"no reaching binding for {name}")

    def store(self, uid, state, key, value, node, action, name):
        old = state.values.get(key)
        if isinstance(old, Value):
            prior = next((item for item in reversed(old.trace) if item[3] in {
                "assignment", "definition", "import", "parameter", "reassignment"}), None)
            if prior and prior[:3] != (uid, node.lineno, node.col_offset):
                value = value.via((*prior[:3], "overwritten_binding", name))
            if action == "assignment":
                action = "reassignment"
        return state.write(key, value.via(self.event(uid, node, action, name)))

    def assign(self, uid, state, target, value, stack):
        if isinstance(target, ast.Name):
            key = self.index.binding(uid, target.id), target.id
            yield self.store(uid, state, key, value, target, "assignment", target.id)
        elif isinstance(target, ast.Attribute):
            for current, receiver in self.expr(uid, state, target.value, stack):
                if receiver.kind in {"module", "class", "object"}:
                    key = receiver.receiver or receiver.key, target.attr
                    if receiver.kind == "module":
                        files = self.index.modules.get(receiver.key, ())
                        if len(files) == 1:
                            key = self.index.module_ids[files[0]], target.attr
                    yield self.store(uid, current, key, value, target, "assignment", ast.unparse(target))
                else:
                    self.limits[uid].add("attribute write with unknown receiver")
                    yield self.invalidate(current, "unknown attribute mutation", attribute=target.attr)
        elif isinstance(target, (ast.List, ast.Tuple)):
            states = [state]
            for item in target.elts:
                states = [end for current in states for end in self.assign(
                    uid, current, item, unknown("unpacked value"), stack)]
            yield from states
        elif isinstance(target, ast.Starred):
            yield from self.assign(uid, state, target.value, unknown("starred target"), stack)
        elif isinstance(target, ast.Subscript):
            for end, _ in self.sequence(uid, state, [target.value, target.slice], stack):
                yield end
        else:
            yield state

    def imported(self, state, module, name=None):
        path = f"{module}.{name}" if module and name else module or name
        files = self.index.modules.get(module, ())
        if len(files) > 1:
            return state, unknown(f"ambiguous snapshot module {module}")
        if len(files) == 1:
            owner = self.index.module_ids[files[0]]
            if owner in self.module_stack and owner not in {key[0] for key in state.values}:
                self.limits[owner].add("cyclic module initialization")
            elif owner not in self.module_stack and (owner, "") not in state.values:
                loaded = self.load_module(owner)
                state = replace(state, values={**loaded, **state.values, (owner, ""): NONE})
            found = state.values.get((owner, name))
            if name and found:
                return state, found
        if len(self.index.modules.get(path, ())) == 1 or any(
            part.startswith(path + ".") for part in self.index.modules
        ):
            return state, Value("module", path)
        return state, (unknown(f"unresolved snapshot export {path}") if files else Value("external", path))

    def method_order(self, cls):
        if cls in self.orders:
            return self.orders[cls]
        self.orders[cls] = [cls]
        bases = self.index.bases[cls]
        pending = [self.method_order(base)[:] for base in bases] + [bases[:]]
        order = [cls]
        while pending := [items for items in pending if items]:
            head = next((items[0] for items in pending if not any(
                items[0] in other[1:] for other in pending)), None)
            if head is None or head in order:
                self.index.dynamic_bases.add(cls)
                break
            order.append(head)
            for items in pending:
                if items[0] == head:
                    items.pop(0)
        self.orders[cls] = order
        return order

    def method(self, state, cls, name):
        for current in self.method_order(cls):
            found = state.values.get((current, name))
            if found and found.kind != "deleted":
                return found
            if current in self.index.dynamic_bases:
                return unknown("method resolution has an unresolved base class")
        return None

    def attribute(self, state, base, attr):
        if base.kind == "module":
            return self.imported(state, base.key, attr)
        if base.kind == "external":
            return state, Value("external", f"{base.key}.{attr}", trace=base.trace)
        if base.kind in {"object", "class"}:
            found = state.values.get((base.receiver, attr)) if base.kind == "object" else None
            method = self.method(state, base.key, attr)
            if base.kind == "object" and (self.method(state, base.key, "__getattribute__") is not None
                                          or method is not None and method.kind == "unknown"):
                return state, unknown("custom descriptor or unresolved attribute lookup")
            if found is not None and found.kind != "deleted":
                return state, found
            if method is not None:
                if method.kind == "function" and base.kind == "object":
                    method = replace(method, receiver=base.receiver + "|" + base.key)
                return state, method
            return state, unknown(f"no reaching attribute {attr} on {base.key}")
        return state, unknown(f"receiver of {attr}: {base.key}")

    @staticmethod
    def truth(value):
        if value.kind == "guarded":
            return value.key == "True"
        if value.kind == "literal":
            return value.key not in {"False", "None", "0", "0.0", "0j", "''", "b''"}
        return None

    def cap(self, uid, alternatives, reason):
        rows = list(islice(alternatives, STATE_LIMIT + 1))
        if len(rows) > STATE_LIMIT:
            self.limits[uid].add(reason)
            rows.pop()
        return rows

    def sequence(self, uid, state, nodes, stack):
        rows = [(state, [])]
        for node in nodes:
            rows = self.cap(uid, ((end, [*values, value]) for current, values in rows
                                  for end, value in self.expr(uid, current, node, stack)),
                            "expression alternatives limit")
        yield from rows

    def expr(self, uid, state, node, stack):
        if node is None:
            yield state, NONE
        elif isinstance(node, ast.Name):
            yield state, self.resolve(uid, state, node.id).via(self.event(uid, node, "read", node.id))
        elif isinstance(node, ast.Attribute):
            for current, base in self.expr(uid, state, node.value, stack):
                end, value = self.attribute(current, base, node.attr)
                if base.kind in {"object", "class", "module"}:
                    value = value.via(self.event(uid, node, "receiver", base.receiver or base.key))
                yield end, value.via(self.event(uid, node, "attribute_read", ast.unparse(node)))
        elif isinstance(node, ast.Constant):
            yield state, Value("literal", repr(node.value)[:120], trace=(self.event(uid, node, "literal"),))
        elif isinstance(node, ast.Call):
            yield from self.call(uid, state, node, stack)
        elif isinstance(node, ast.IfExp):
            for current, condition in self.expr(uid, state, node.test, stack):
                for truth, branch in ((True, node.body), (False, node.orelse)):
                    if self.truth(condition) in (None, truth):
                        yield from self.expr(uid, self.guard(uid, current, node.test, truth), branch, stack)
        elif isinstance(node, ast.BoolOp):
            yield from self.boolean(uid, state, node.values, isinstance(node.op, ast.And), stack)
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            for current, value in self.expr(uid, state, node.operand, stack):
                truth = self.truth(value)
                yield current, unknown("unknown truth value") if truth is None else Value("literal", str(not truth))
        elif isinstance(node, ast.NamedExpr):
            for current, value in self.expr(uid, state, node.value, stack):
                for end in self.assign(uid, current, node.target, value, stack):
                    yield end, value
        else:
            parts = [child for child in ast.iter_child_nodes(node) if isinstance(child, ast.expr)]
            if isinstance(node, ast.Lambda):
                parts = [*node.args.defaults, *(p for p in node.args.kw_defaults if p is not None)]
            elif isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                parts = [node.generators[0].iter]
            elif isinstance(node, ast.Dict):
                parts = [part for pair in zip(node.keys, node.values) for part in pair if part is not None]
            for current, _ in self.sequence(uid, state, parts, stack):
                yield current, unknown(f"value of {type(node).__name__} is not modeled")

    def guard(self, uid, state, node, truth):
        return state.event(self.event(uid, node, "expression_true" if truth else
                                      "expression_false", ast.unparse(node)))

    def boolean(self, uid, state, nodes, need, stack):
        head, *tail = nodes
        for current, value in self.expr(uid, state, head, stack):
            truth = self.truth(value)
            if not tail:
                yield current, value
                continue
            for branch in (True, False):
                if truth is not None and truth != branch:
                    continue
                guarded = self.guard(uid, current, head, branch)
                if branch == need:
                    yield from self.boolean(uid, guarded, tail, need, stack)
                else:
                    yield guarded, value if truth is not None else Value("guarded", str(branch), trace=value.trace)

    def invalidate(self, state, reason, identities=(), attribute=None):
        selected = set(identities)
        affected = {key: unknown(reason).via(value.trace[-1]) if value.trace else unknown(reason)
                    for key, value in state.values.items() if isinstance(value, Value) and (
                        key[0] in selected and key[1] or
                        attribute and key[1] == attribute and key[0] not in self.units)}
        return replace(state, values={**state.values, **affected}) if affected else state

    def export_event(self, item):
        if len(item) == 4:
            owner, node, target, kind = item
            edge = next(edge for edge in self.index.graphs[owner].edges[node]
                        if edge["target"] == target and edge["kind"] == kind)
            return dict(unit=owner, node=node, next=target, kind=kind, condition=edge["condition"])
        owner, line, col, kind, symbol = item
        return dict(unit=owner, line=line, col=col, kind=kind, symbol=symbol)

    def observe(self, site, value, state):
        bucket = self.observed[site]
        target = value.key if value.kind in {"function", "class"} else None
        kind = "local" if target else "external" if value.kind == "external" else "unresolved"
        reason = value.key if not target else None
        key = (kind, target, reason, value.receiver, value.trace, state.path)
        if key in bucket:
            return
        if len(bucket) >= OBSERVATION_LIMIT:
            self.limits[self.index.calls[site]["unit"]].add("call evidence alternatives limit")
            return
        bucket[key] = dict(target=target, kind=kind, reason=reason, receiver=value.receiver or None,
                           value_path=[self.export_event(item) for item in value.trace],
                           program_path=[self.export_event(item) for item in state.path])

    @staticmethod
    def identities(args):
        return [arg.receiver or arg.key for arg in args if arg.kind in {"object", "class", "module"}]

    def call(self, uid, state, node, stack):
        site = self.index.call_ids[node]
        args = [*node.args, *(keyword.value for keyword in node.keywords)]
        for current, value in self.expr(uid, state, node.func, stack):
            for end, arguments in self.sequence(uid, current, args, stack):
                self.observe(site, value, end)
                tagged = [arg.via(self.event(uid, expr, "argument", site)) for arg, expr in zip(arguments, args)]
                positional = tagged[:len(node.args)]
                named = {kw.arg: arg for kw, arg in zip(node.keywords, tagged[len(node.args):])}
                dynamic = None in named or any(isinstance(arg, ast.Starred) for arg in node.args)
                if value.kind == "class":
                    identity = f"allocation:{site}"
                    instance = Value("object", value.key, identity, value.trace).via(
                        self.event(uid, node, "object_creation", value.key))
                    if (identity, "") in end.values:
                        end = self.invalidate(end, "allocation site may represent multiple instances", [identity])
                        yield end, unknown("repeated object allocation is ambiguous")
                        continue
                    end = end.write((identity, ""), NONE)
                    init = self.method(end, value.key, "__init__")
                    new = self.method(end, value.key, "__new__")
                    if new is not None:
                        yield end, unknown("custom or unresolved __new__")
                    elif init and init.kind == "function" and not dynamic:
                        for result, _ in self.invoke(init.key, end, [instance, *positional], named, stack, site):
                            yield result, instance
                    elif init is None and not dynamic:
                        yield end, instance
                    else:
                        yield end, unknown("constructor effects could not be resolved")
                elif value.kind == "function" and not dynamic:
                    if value.receiver:
                        identity, cls = value.receiver.split("|", 1)
                        positional = [Value("object", cls, identity, value.trace), *positional]
                    yield from self.invoke(value.key, end, positional, named, stack, site)
                else:
                    identities = self.identities(arguments)
                    if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
                        identities += self.identities([self.resolve(uid, end, node.func.value.id)])
                    if value.receiver:
                        identities.append(value.receiver.split("|", 1)[0])
                    # Common reflective writes can create a previously absent binding.
                    if value.key in {"builtins.setattr", "builtins.delattr"} and len(arguments) >= 2:
                        base, name = arguments[:2]
                        if base.kind in {"object", "class", "module"} and name.kind == "literal":
                            try:
                                attr = ast.literal_eval(name.key)
                            except (ValueError, SyntaxError):
                                attr = None
                            if isinstance(attr, str):
                                scope = base.receiver or base.key
                                if base.kind == "module":
                                    files = self.index.modules.get(base.key, ())
                                    if len(files) == 1:
                                        scope = self.index.module_ids[files[0]]
                                end = end.write((scope, attr), unknown("reflective attribute mutation"))
                    end = self.invalidate(end, "state may change in unresolved invocation", identities)
                    yield end, unknown("return from external or unresolved invocation")

    def invoke(self, uid, state, positional, named, stack, site):
        node = self.index.definitions[uid]
        if site:
            origin = self.index.calls[site]
            at = (origin["unit"], origin["line"], origin["col"])
            state = state.event((*at, "enter_call", uid))
        if isinstance(node, ast.AsyncFunctionDef) or uid in self.suspended:
            self.limits[uid].add("async/generator execution is not modeled")
            yield state, unknown("suspended invocation")
            return
        if uid in stack or len(stack) >= DEPTH_LIMIT or self.contexts[uid] >= STATE_LIMIT:
            self.limits[uid].add("interprocedural bound reached")
            end = self.invalidate(state, "callee effects could not be followed",
                                  self.identities([*positional, *named.values()]))
            for name in self.index.globals[uid] | self.index.nonlocals[uid]:
                end = end.write((self.index.binding(uid, name), name), unknown("callee may change binding"))
            yield end, unknown("callee was not evaluated")
            return
        self.contexts[uid] += 1
        saved = {key: val for key, val in state.values.items() if key[0] == uid}
        initial = replace(state, values={key: val for key, val in state.values.items() if key[0] != uid}, result=NONE)
        params = self.parameters(node)
        positional_params = [*node.args.posonlyargs, *node.args.args]
        defaults = saved.get((uid, "<defaults>"), ())
        defaults = dict(defaults) if isinstance(defaults, tuple) else {}
        for index, arg in enumerate(params):
            if index < min(len(positional), len(positional_params)):
                value = positional[index]
            elif arg.arg in named and index >= len(node.args.posonlyargs):
                value = named[arg.arg]
            else:
                value = defaults.get(arg.arg, unknown("argument is unbound in this context"))
            initial = self.store(uid, initial, (uid, arg.arg), value, arg, "parameter", arg.arg)
        for arg in (node.args.vararg, node.args.kwarg):
            if arg is not None:
                initial = self.store(uid, initial, (uid, arg.arg), unknown("variadic parameter"),
                                     arg, "parameter", arg.arg)
        exits, errors = self.run(uid, initial, stack)
        for end, failed in [*((end, False) for end in exits), *((end, True) for end in errors)]:
            value = end.result
            if value.kind == "function" and self.units[value.key]["parent"] == uid:
                value = unknown("returned closure requires its own frame").via(self.event(uid, node, "closure"))
            restored = {key: val for key, val in end.values.items() if key[0] != uid}
            result = replace(end, values={**restored, **saved}, result=state.result)
            if site and failed:
                result = result.event((*at, "raise_to_caller", uid))
                self.exceptions[-1].append(result)
                continue
            if failed:
                continue
            if site:
                result = result.event((*at, "return_to_caller", uid))
                value = value.via((*at, "call_result", uid))
            yield result, value

    def run(self, uid, initial, stack):
        graph = self.index.graphs[uid]
        queue = deque([(graph.entry, initial)])
        seen = defaultdict(set)
        exits, errors = [], []
        evaluations = 0
        stack = (*stack, uid)
        while queue:
            key, state = queue.popleft()
            if key == graph.normal:
                if len(exits) < STATE_LIMIT:
                    exits.append(state)
                else:
                    self.limits[uid].add("exit alternatives limit")
                continue
            if key == graph.error:
                if len(errors) < STATE_LIMIT:
                    errors.append(state)
                else:
                    self.limits[uid].add("exception alternatives limit")
                continue
            if evaluations >= 1800:
                self.limits[uid].add("CFG evaluation budget")
                break
            guards = frozenset(event for event in state.path if event[0] == uid and (
                len(event) == 5 and event[3].startswith("expression_") or
                len(event) == 4 and event[3] not in {"next", "return"}))
            signature = tuple(sorted(state.values.items())), state.result, guards
            if signature in seen[key]:
                continue
            if len(seen[key]) >= STATE_LIMIT:
                self.limits[uid].add("CFG state alternatives limit")
                continue
            seen[key].add(signature)
            evaluations += 1
            kind, node, data = graph.nodes[key]
            self.exceptions.append([])
            try:
                outcomes = self.cap(uid, self.transfer(uid, state, kind, node, data, stack),
                                    "statement alternatives limit")
                raised = self.exceptions[-1]
            finally:
                self.exceptions.pop()
            for edge in graph.edges[key]:
                label = edge["kind"]
                candidates = outcomes
                if label == "exception":
                    candidates = [(end, None) for end in raised]
                    if edge["target"] != graph.error and not isinstance(node, (ast.Constant, ast.Pass)):
                        candidates.append((state, None))
                for end, truth in candidates:
                    if label in {"true", "false"} and truth is not None and truth != (label == "true"):
                        continue
                    reached = end.event((uid, key, edge["target"], label))
                    if label == "item":
                        self.exceptions.append([])
                        try:
                            updates = self.cap(uid, self.assign(uid, reached, node.target,
                                                               unknown("iteration item"), stack),
                                               "iteration target alternatives limit")
                            errors.extend(self.exceptions[-1][:max(0, STATE_LIMIT - len(errors))])
                        finally:
                            self.exceptions.pop()
                        for updated in updates:
                            queue.append((edge["target"], updated))
                    else:
                        queue.append((edge["target"], reached))
        return exits, errors

    def transfer(self, uid, state, kind, node, data, stack):
        if kind in {"entry", "iterate", "exception_dispatch", "Try", "TryStar", "Break", "Continue"}:
            yield state, None
        elif kind == "except_cleanup":
            yield (state.write((self.index.binding(uid, data), data), Value("deleted", "exception binding deleted"))
                   if data else state), None
        elif kind == "except":
            for current, _ in self.expr(uid, state, node.type, stack):
                if node.name:
                    current = self.store(uid, current, (self.index.binding(uid, node.name), node.name),
                                         unknown("caught exception"), node, "assignment", node.name)
                yield current, None
        elif kind == "case":
            current = state
            for part in ast.walk(data.pattern):
                name = getattr(part, "name", None) or getattr(part, "rest", None)
                if name:
                    current = self.store(uid, current, (self.index.binding(uid, name), name),
                                         unknown("pattern capture"), part, "assignment", name)
            for end, value in self.expr(uid, current, data.guard, stack):
                if data.guard is None or self.truth(value) is not False:
                    yield end, None
        elif isinstance(node, DEFINITIONS):
            target = self.index.definition_ids[node]
            parts = list(header(node))
            for end, values in self.sequence(uid, state, parts, stack):
                key = self.index.binding(uid, node.name), node.name
                value = Value("class" if isinstance(node, ast.ClassDef) else "function", target)
                if node.decorator_list or isinstance(node, ast.ClassDef) and node.keywords:
                    value = unknown("decorator or metaclass may replace the definition")
                if isinstance(node, ast.ClassDef):
                    exits, errors = self.run(target, replace(end, result=NONE), stack)
                    self.exceptions[-1].extend(errors)
                    for result in exits:
                        yield self.store(uid, replace(result, result=end.result), key, value, node,
                                         "definition", node.name), None
                else:
                    positional = [*node.args.posonlyargs, *node.args.args]
                    defaults = zip(positional[len(positional) - len(node.args.defaults):], node.args.defaults)
                    keyword = zip(node.args.kwonlyargs, node.args.kw_defaults)
                    pairs = tuple((arg.arg, values[parts.index(expr)]) for arg, expr in [*defaults, *keyword]
                                  if expr is not None)
                    if pairs:
                        end = end.write((target, "<defaults>"), pairs)
                    yield self.store(uid, end, key, value, node, "definition", node.name), None
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            current = state
            for alias in node.names:
                name = alias.asname or alias.name.split(".")[0]
                if isinstance(node, ast.Import):
                    current, value = self.imported(current, alias.name)
                    if not alias.asname and "." in alias.name:
                        current, value = self.imported(current, name)
                else:
                    parent = PurePosixPath(self.units[uid]["file"]).parent.parts
                    prefix = parent[:len(parent) + 1 - node.level] if node.level else ()
                    module = ".".join([*prefix, *([node.module] if node.module else [])])
                    current, value = self.imported(current, module, alias.name)
                if name == "*":
                    self.limits[uid].add("wildcard import bindings are unknown")
                    current = self.invalidate(current, "wildcard import may replace a name", [uid])
                    continue
                key = self.index.binding(uid, name), name
                current = self.store(uid, current, key, value, alias, "import", name)
            yield current, None
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Delete)):
            targets = node.targets if isinstance(node, (ast.Assign, ast.Delete)) else [node.target]
            if isinstance(node, ast.AnnAssign) and node.value is None:
                yield state, None
                return
            parts = [node.target, node.value] if isinstance(node, ast.AugAssign) else [getattr(node, "value", None)]
            for current, values in self.sequence(uid, state, parts, stack):
                value = Value("deleted", "deleted binding") if isinstance(node, ast.Delete) else (
                    unknown("augmented assignment result") if isinstance(node, ast.AugAssign) else values[0])
                states = [current]
                for target in targets:
                    states = self.cap(uid, (end for before in states for end in self.assign(
                        uid, before, target, value, stack)), "assignment alternatives limit")
                for end in states:
                    yield end, None
        elif isinstance(node, ast.Return):
            for end, value in self.expr(uid, state, node.value, stack):
                yield replace(end, result=value.via(self.event(uid, node, "return_value"))), None
        elif isinstance(node, (ast.If, ast.While, ast.Assert)):
            for end, value in self.expr(uid, state, node.test, stack):
                truth = self.truth(value)
                if isinstance(node, ast.Assert) and node.msg is not None and truth is not True:
                    for raised, _ in self.expr(uid, end, node.msg, stack):
                        yield raised, False
                    if truth is None:
                        yield end, True
                else:
                    yield end, truth
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            states = [state]
            for item in node.items:
                next_states = []
                for base in states:
                    for current, value in self.expr(uid, base, item.context_expr, stack):
                        current = self.invalidate(current, "context manager effects unknown", self.identities([value]))
                        if item.optional_vars:
                            next_states.extend(self.assign(uid, current, item.optional_vars,
                                                           unknown("context manager result"), stack))
                        else:
                            next_states.append(current)
                states = self.cap(uid, iter(next_states), "context manager alternatives limit")
            for end in states:
                yield end, None
        elif node is not None:
            for end, _ in self.sequence(uid, state, list(header(node)), stack):
                yield end, None
        else:
            yield state, None

    def results(self):
        rows = []
        for site, info in self.index.calls.items():
            observations = list(self.observed[site].values())
            targets = sorted({row["target"] for row in observations if row["target"]})
            limits = sorted(self.limits[info["unit"]])
            other = [row for row in observations if row["kind"] != "local"]
            if len(targets) == 1 and not other and not limits:
                status = "confirmed"
            elif targets:
                status = "candidate"
            elif observations and all(row["kind"] == "external" for row in observations) and not limits:
                status = "external"
            else:
                status = "unresolved"
            if not observations:
                limits = [*limits, "site not evaluated on a modeled path"]
            rows.append(dict(**info, status=status, targets=targets, observations=observations, limits=limits))
        return rows
