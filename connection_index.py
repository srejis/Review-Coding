"""Scoped AST facts and exact call sites for the connection-only analyzer."""
import ast
from collections import defaultdict

from connection_cfg import ControlFlow, DEFINITIONS, FUNCTIONS, header, location
from source_relations import SourceRelations, parse


class ConnectionIndex(SourceRelations):
    def __init__(self, snapshot):
        super().__init__(snapshot["units"], snapshot["files"])
        self.graphs = {}
        self.definitions = {}
        self.definition_ids = {}
        self.owners = {}
        self.call_ids = {}
        self.calls = {}
        self.symbols = defaultdict(list)
        self.facts = []
        self.by_symbol = defaultdict(list)
        self.locals = defaultdict(set)
        self.globals = defaultdict(set)
        self.nonlocals = defaultdict(set)
        self.methods = defaultdict(dict)
        self.bases = defaultdict(list)
        self.dynamic_bases = set()
        self.module_ids = {}
        self.attribute_writes = defaultdict(set)
        for filename in self.by_file:
            facts = self.file(filename)
            tree = parse(self.files[filename]["source"])
            uid = facts.module
            self.module_ids[filename] = uid
            self.register(uid, tree)
        for uid, node in self.definitions.items():
            if isinstance(node, ast.ClassDef):
                self.bases[uid] = [edge["target"] for edge in self.confirmed_bases(uid)]
                if len(self.bases[uid]) != len(node.bases):
                    self.dynamic_bases.add(uid)
        self.finish()

    def register(self, uid, node):
        self.definitions[uid] = node
        self.definition_ids[node] = uid
        self.graphs[uid] = ControlFlow(uid, node.body)
        if isinstance(node, FUNCTIONS):
            for arg in ast.iter_child_nodes(node.args):
                if isinstance(arg, ast.arg):
                    self.locals[uid].add(arg.arg)
                    self.add_fact(uid, arg, "parameter", arg.arg)
        for stmt in node.body:
            self.visit(stmt, uid, uid)

    def add_fact(self, owner, node, kind, name=None, scope=None, **details):
        row = dict(id=f"fact:{len(self.facts)}", unit=owner, scope=scope or owner,
                   file=self.units[owner]["file"], kind=kind, name=name, binding=None,
                   **location(node), **details)
        self.facts.append(row)
        if name:
            self.by_symbol[name].append(row)
        return row

    def visit(self, node, owner, scope):
        self.owners[node] = owner
        if isinstance(node, DEFINITIONS):
            self.locals[scope].add(node.name)
            start = min([node.lineno, *(item.lineno for item in node.decorator_list)])
            facts = self.file(self.units[owner]["file"])
            target = facts.definitions[owner, start, node.name]
            self.add_fact(owner, node, "definition", node.name, scope, target=target)
            if self.units[owner]["kind"] == "class":
                self.methods[owner][node.name] = target
            for part in header(node):
                self.visit(part, owner, scope)
            self.register(target, node)
            return
        if isinstance(node, (ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            if isinstance(node, ast.Lambda):
                for part in [*node.args.defaults, *(p for p in node.args.kw_defaults if p is not None)]:
                    self.visit(part, owner, scope)
                children = [node.body]
            else:
                first, *rest = node.generators
                self.visit(first.iter, owner, scope)
                children = [first.target, *first.ifs, *rest]
                children.extend([node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt])
            self.add_fact(owner, node, "expression_scope", type(node).__name__, scope)
            scope = f"{owner}@{node.lineno}:{node.col_offset}"
            if isinstance(node, ast.Lambda):
                for arg in ast.iter_child_nodes(node.args):
                    if isinstance(arg, ast.arg):
                        self.locals[scope].add(arg.arg)
                        self.add_fact(owner, arg, "parameter", arg.arg, scope)
            for child in children:
                self.visit(child, owner, scope)
            return
        if isinstance(node, ast.Call):
            key = f"{self.units[owner]['file']}:{node.lineno}:{node.col_offset}:{node.end_lineno}:{node.end_col_offset}"
            self.call_ids[node] = key
            site = dict(id=key, unit=owner, scope=scope, file=self.units[owner]["file"],
                        expression=ast.unparse(node.func), **location(node))
            self.calls[key] = site
            self.add_fact(owner, node, "call", site["expression"], scope, site=key)
            for arg in node.args:
                self.add_fact(owner, arg, "argument", ast.unparse(arg), scope, site=key)
            for kw in node.keywords:
                self.add_fact(owner, kw.value, "argument", ast.unparse(kw.value), scope, site=key, keyword=kw.arg)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                name = alias.asname or alias.name.split(".")[0]
                self.locals[scope].add(name)
                self.add_fact(owner, alias, "import", name, scope, imported=alias.name,
                              module=getattr(node, "module", None), level=getattr(node, "level", 0))
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            declarations = self.globals if isinstance(node, ast.Global) else self.nonlocals
            declarations[scope].update(node.names)
        elif isinstance(node, ast.Name):
            kind = "reference" if isinstance(node.ctx, ast.Load) else (
                "deletion" if isinstance(node.ctx, ast.Del) else "assignment")
            if kind != "reference":
                self.locals[scope].add(node.id)
            self.add_fact(owner, node, kind, node.id, scope)
        elif isinstance(node, ast.Attribute):
            kind = "reference" if isinstance(node.ctx, ast.Load) else (
                "deletion" if isinstance(node.ctx, ast.Del) else "assignment")
            self.add_fact(owner, node, kind, node.attr, scope, expression=ast.unparse(node),
                          receiver=ast.unparse(node.value))
            if kind != "reference":
                cls = self.units[owner]["parent"]
                self.attribute_writes[cls, node.attr].add(owner)
        elif isinstance(node, ast.Return):
            self.add_fact(owner, node, "return", ast.unparse(node.value) if node.value else None, scope)
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar, ast.MatchMapping)):
            name = node.rest if isinstance(node, ast.MatchMapping) else node.name
            if name:
                self.locals[scope].add(name)
                self.add_fact(owner, node, "assignment", name, scope)
        for child in ast.iter_child_nodes(node):
            self.visit(child, owner, scope)

    def module(self, uid):
        return self.module_ids[self.units[uid]["file"]]

    def binding(self, uid, name):
        module = self.module(uid)
        if name in self.globals[uid]:
            return module
        if name in self.locals[uid] and name not in self.nonlocals[uid]:
            return uid
        parent = self.units[uid]["parent"]
        while parent and parent != module:
            if self.units[parent]["kind"] != "class" and name in self.locals[parent]:
                if name not in self.nonlocals[parent] and name not in self.globals[parent]:
                    return parent
            parent = self.units[parent]["parent"]
        return module

    def finish(self):
        for fact in self.facts:
            name, owner, scope = fact["name"], fact["unit"], fact["scope"]
            if fact["kind"] not in {"assignment", "reference", "deletion", "definition", "parameter", "import"}:
                continue
            if "receiver" in fact:
                parent = self.units[owner]["parent"]
                node = self.definitions[owner]
                if isinstance(node, FUNCTIONS) and parent in self.definitions:
                    args = [*node.args.posonlyargs, *node.args.args]
                    if isinstance(self.definitions[parent], ast.ClassDef) and args and fact["receiver"] == args[0].arg:
                        fact["binding"] = parent
                continue
            fact["binding"] = (scope if name in self.locals[scope] else self.binding(owner, name)
                               ) if scope != owner else self.binding(owner, name)
        for fact in self.facts:
            if fact["kind"] in {"assignment", "definition", "import", "parameter"} and fact["binding"]:
                self.symbols[fact["binding"], fact["name"]].append(fact)
        for fact in self.facts:
            if fact["kind"] == "assignment" and fact["binding"]:
                sites = self.symbols[fact["binding"], fact["name"]]
                fact["other_binding_sites"] = [item["id"] for item in sites if item is not fact]
