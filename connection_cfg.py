"""Statement control-flow graphs for immutable Python source."""
import ast


FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
DEFINITIONS = (*FUNCTIONS, ast.ClassDef)


def location(node):
    return dict(line=node.lineno, col=node.col_offset, end_line=node.end_lineno, end_col=node.end_col_offset)


def header(node):
    if isinstance(node, DEFINITIONS):
        yield from node.decorator_list
        if isinstance(node, ast.ClassDef):
            yield from node.bases
            yield from (keyword.value for keyword in node.keywords)
        else:
            yield from node.args.defaults
            yield from (value for value in node.args.kw_defaults if value is not None)
            for arg in ast.iter_child_nodes(node.args):
                if isinstance(arg, ast.arg) and arg.annotation is not None:
                    yield arg.annotation
            if node.returns is not None:
                yield node.returns
    elif isinstance(node, (ast.If, ast.While, ast.Assert)):
        yield node.test
        if isinstance(node, ast.Assert) and node.msg is not None:
            yield node.msg
    elif isinstance(node, (ast.For, ast.AsyncFor)):
        yield node.iter
        yield node.target
    elif isinstance(node, (ast.With, ast.AsyncWith)):
        yield from node.items
    elif isinstance(node, ast.Match):
        yield node.subject
    elif isinstance(node, ast.ExceptHandler):
        if node.type is not None:
            yield node.type
    else:
        yield from (child for child in ast.iter_child_nodes(node) if not isinstance(child, ast.stmt))


class ControlFlow:
    def __init__(self, uid, body):
        self.uid = uid
        self.nodes = {}
        self.edges = {}
        self.normal = self.node("exit")
        self.error = self.node("exception_exit")
        first = self.suite(body, self.normal, self.normal, self.error, self.normal, self.normal)
        self.entry = self.node("entry")
        self.link(self.entry, first)

    def node(self, kind, syntax=None, value=None):
        key = f"{self.uid}/{len(self.nodes)}"
        self.nodes[key] = (kind, syntax, value)
        self.edges[key] = []
        return key

    def link(self, start, end, kind="next", condition=None):
        self.edges[start].append(dict(target=end, kind=kind, condition=condition))

    def suite(self, body, after, returned, raised, broken, continued):
        for statement in reversed(body):
            after = self.statement(statement, after, returned, raised, broken, continued)
        return after

    def statement(self, stmt, after, returned, raised, broken, continued):
        node = self.node(type(stmt).__name__, stmt)
        if isinstance(stmt, ast.Return):
            self.link(node, returned, "return")
        elif isinstance(stmt, ast.Raise):
            self.link(node, raised, "raise")
            return node
        elif isinstance(stmt, ast.Break):
            self.link(node, broken, "break")
            return node
        elif isinstance(stmt, ast.Continue):
            self.link(node, continued, "continue")
            return node
        elif isinstance(stmt, ast.If):
            self.link(node, self.suite(stmt.body, after, returned, raised, broken, continued),
                      "true", ast.unparse(stmt.test))
            self.link(node, self.suite(stmt.orelse, after, returned, raised, broken, continued),
                      "false", ast.unparse(stmt.test))
        elif isinstance(stmt, (ast.While, ast.For, ast.AsyncFor)):
            loop = node
            if not isinstance(stmt, ast.While):
                loop = self.node("iterate", stmt)
                self.link(node, loop)
            body = self.suite(stmt.body, loop, returned, raised, after, loop)
            end = self.suite(stmt.orelse, after, returned, raised, broken, continued)
            expr = ast.unparse(stmt.test if isinstance(stmt, ast.While) else stmt.iter)
            self.link(loop, body, "true" if loop == node else "item", expr)
            self.link(loop, end, "false" if loop == node else "exhausted", expr)
            if loop != node:
                self.link(loop, raised, "exception")
        elif isinstance(stmt, (ast.Try, ast.TryStar)):
            targets = {}
            for target in (after, returned, raised, broken, continued):
                if target not in targets:
                    targets[target] = self.suite(stmt.finalbody, target, returned, raised, broken, continued)
            final, ret, err, brk, cont = (targets[t] for t in (after, returned, raised, broken, continued))
            dispatch = self.node("exception_dispatch", stmt)
            for handler in stmt.handlers:
                entry = self.node("except", handler)
                self.link(dispatch, entry, "handler", ast.unparse(handler.type) if handler.type else "bare except")
                # Exception bindings are deleted when the handler completes.
                cleanup = {}
                for target in (final, ret, err, brk, cont):
                    if target not in cleanup:
                        cleanup[target] = self.node("except_cleanup", handler, handler.name)
                        self.link(cleanup[target], target)
                self.link(entry, self.suite(handler.body, *(cleanup[t] for t in (final, ret, err, brk, cont))))
                self.link(entry, err, "exception")
            if not stmt.handlers or all(handler.type for handler in stmt.handlers):
                self.link(dispatch, err, "unhandled")
            success = self.suite(stmt.orelse, final, ret, err, brk, cont)
            self.link(node, self.suite(stmt.body, success, ret, dispatch, brk, cont))
            return node
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            self.link(node, self.suite(stmt.body, after, returned, raised, broken, continued))
        elif isinstance(stmt, ast.Match):
            for case in stmt.cases:
                entry = self.node("case", case.pattern, case)
                self.link(node, entry, "case", ast.unparse(case.pattern))
                self.link(entry, self.suite(case.body, after, returned, raised, broken, continued))
                self.link(entry, raised, "exception")
            self.link(node, after, "no_match")
        elif isinstance(stmt, ast.Assert):
            self.link(node, after, "true", ast.unparse(stmt.test))
            self.link(node, raised, "false", ast.unparse(stmt.test))
        else:
            self.link(node, after)
        if not isinstance(stmt, (ast.Pass, ast.Global, ast.Nonlocal)):
            self.link(node, raised, "exception")
        return node

    def export(self):
        return dict(entry=self.entry, nodes=[
            dict(id=key, kind=kind, location=location(stmt) if stmt is not None else None,
                 successors=self.edges[key])
            for key, (kind, stmt, _) in self.nodes.items()])
