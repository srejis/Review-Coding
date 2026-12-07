"""Connection-only tools. Reuse source reading and the existing tool vocabulary."""
from mcp_tools import INTEGER, STRING, TOOLS, array, object_type, read_source, schema


CONNECTION_TOOLS = {
    "read_unit": TOOLS["read_unit"],
    "lookup_symbol": schema("Find exact-name AST facts scoped by binding, structural unit, or fact kind.",
                            ("name",), name=STRING, unit=STRING, binding=STRING, kind=STRING, page=INTEGER),
    "get_relations": schema("Read reaching definitions and their program paths for one exact call site.",
                            ("site",), site=STRING, page=INTEGER),
    "submit_relations": schema(
        "Submit a decision for each assigned call site using the listed local target IDs and their evidence.",
        ("relations",), relations=array(object_type(
            site=STRING, target={"type": ["string", "null"]},
            certainty={"type": "string", "enum": ["confirmed", "candidate", "external", "unresolved"]},
            reason=STRING))),
}

PAGE_SIZE = 20


class ConnectionTools:
    def __init__(self, index, rows, scope):
        self.index = index
        self.units = index.units
        self.rows = rows
        self.scope = set(scope)
        self.edges = {}
        self.rejections = []
        self.submitted = False

    def execute(self, tool, args):
        if tool not in CONNECTION_TOOLS or not isinstance(args, dict):
            raise ValueError("Invalid connection tool.")
        definition = CONNECTION_TOOLS[tool]["inputSchema"]
        if set(args) - definition["properties"].keys() or set(definition["required"]) - args.keys():
            raise ValueError("Invalid tool arguments.")
        for key, value in args.items():
            kind = definition["properties"][key]["type"]
            if kind == "string" and (not isinstance(value, str) or not value or len(value) > 4000):
                raise ValueError("Invalid string argument.")
            if kind == "integer" and (type(value) is not int or value < 1):
                raise ValueError("Invalid page or source line.")
        if tool == "read_unit":
            return read_source(self.units, self.index.files, args["unit"], args.get("start"))
        if tool == "lookup_symbol":
            matches = [row for row in self.index.by_symbol.get(args["name"], ())
                       if all(row[key] == args[key] for key in ("unit", "binding", "kind") if key in args)]
            return self.page(matches, args.get("page", 1), PAGE_SIZE)
        if tool == "get_relations":
            row = self.rows[args["site"]]
            support = self.page(row["observations"], args.get("page", 1), 2)
            evidence = []
            for observation in support["items"]:
                events = []
                for event in observation["program_path"]:
                    new = dict(event)
                    if "node" in event:
                        _, stmt, _ = self.index.graphs[event["unit"]].nodes[event["node"]]
                        new["line"] = stmt.lineno if stmt is not None else None
                    events.append(new)
                evidence.append({**observation, "program_path": events})
            return {**row, "observations": {**support, "items": evidence}}
        return self.submit(args["relations"])

    @staticmethod
    def page(items, page, size):
        start = (page - 1) * size
        return dict(total=len(items), page=page, items=items[start:start + size])

    def submit(self, relations):
        if self.submitted or not isinstance(relations, list) or len(relations) > 150:
            raise ValueError("Invalid or duplicate submission.")
        self.submitted = True
        for edge in relations:
            try:
                self.validate(edge)
            except (KeyError, TypeError, ValueError) as exc:
                self.rejections.append(dict(submission=edge, reason=str(exc)))
                continue
            site = edge["site"]
            self.edges.setdefault(site, []).append(edge)
        return dict(accepted=sum(map(len, self.edges.values())), rejected=self.rejections)

    def validate(self, edge):
        if not isinstance(edge, dict) or set(edge) != {"site", "target", "certainty", "reason"}:
            raise ValueError("Invalid relation fields.")
        site, target, certainty, reason = (edge[key] for key in ("site", "target", "certainty", "reason"))
        if not isinstance(site, str) or site not in self.scope:
            raise ValueError("Site is not an exact AST call assigned to this batch.")
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 4000:
            raise ValueError("A short reason is required.")
        call = self.rows[site]
        if call["unit"] not in self.units or self.units[call["unit"]]["kind"] == "block":
            raise ValueError("Call has no structural owner.")
        previous = self.edges.get(site, ())
        if any(row["target"] == target or row["target"] is None or target is None for row in previous):
            raise ValueError("Duplicate or conflicting decision for this call site.")
        if certainty in ("confirmed", "candidate"):
            if (not isinstance(target, str) or target not in self.units or target not in call["targets"]
                    or not any(row["target"] == target for row in call["observations"])):
                raise ValueError("Target has no reaching binding at the owned call expression.")
            if certainty == "confirmed" and call["status"] != "confirmed":
                raise ValueError("Other paths or analysis limits prevent confirmation.")
        elif certainty == "external":
            if target is not None or call["status"] != "external":
                raise ValueError("No exclusive external binding was established.")
        elif certainty != "unresolved" or target is not None:
            raise ValueError("Invalid certainty or target.")

    def omissions(self):
        omitted = []
        for site in sorted(self.scope):
            decisions = self.edges.get(site, [])
            submitted = {edge["target"] for edge in decisions}
            remaining = sorted(set(self.rows[site]["targets"]) - submitted)
            if not decisions or remaining:
                omitted.append(dict(site=site, missing_site=not decisions, missing_targets=remaining))
        return omitted


def public_relations(index, decisions, calls):
    """One displayed edge per structural owner and target, with exact site evidence."""
    edges = {}
    for uid, unit in index.units.items():
        if unit["kind"] == "block":
            continue
        parent = unit["parent"]
        if parent is not None:
            key = ("contains", parent, uid)
            edges[key] = dict(kind="contains", source=parent, target=uid, certainty="confirmed")
        if unit["kind"] == "class":
            for row in index.confirmed_bases(uid):
                edges["inheritance", uid, row["target"]] = dict(source=uid, **row)
    for decision in decisions:
        if decision["certainty"] != "confirmed":
            continue
        site = calls[decision["site"]]
        key = ("call", site["unit"], decision["target"])
        edge = edges.setdefault(key, dict(kind="call", source=key[1], target=key[2],
                                         certainty="confirmed", sites=[]))
        edge["sites"].append(site["id"])
    return list(edges.values())
