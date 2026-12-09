"""Verify public dependency contracts from immutable distribution bytes, without executing them."""
import ast
from email.parser import BytesParser
import hashlib
import io
import tomllib
import urllib.request
import zipfile

from experiments.static_collections import origin
from experiments.static_methods import source_class
from experiments.static_parameters import argument


# This verified distribution delegates run_sync to AnyIO in both supported version branches.
DISTRIBUTIONS = {
    "asyncer": ("0.0.12",
                "https://files.pythonhosted.org/packages/54/f6/ebdca24b43151ed2a7dcf98bab4b61fdfc50dbd7224b9b4de195099fa65e/asyncer-0.0.12-py3-none-any.whl",
                "2eb8bb255bdecf04a81df2d47cf168401df1f65a5f62e1bccc1f86ba375c9913")
}


def forwarding_wrappers(root, directory):
    manifest = root / "pyproject.toml"
    if not manifest.exists():
        return {}
    deps = tomllib.loads(manifest.read_text(encoding="utf-8")).get("tool", {}).get("poetry", {}).get("dependencies", {})
    contracts = {}
    for package, (version, url, stamp) in DISTRIBUTIONS.items():
        required = deps.get(package)
        if isinstance(required, dict):
            required = required.get("version")
        single_release_specs = {version, "=" + version, "==" + version}
        if version.startswith("0.0."):
            single_release_specs.add("^" + version)
        if required not in single_release_specs:
            continue
        with urllib.request.urlopen(url, timeout=20) as stream:
            data = stream.read()
        if hashlib.sha256(data).hexdigest() != stamp:
            raise ValueError("Dependency source hash mismatch")
        (directory / url.rsplit("/", 1)[1]).write_bytes(data)
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            meta, = [path for path in archive.namelist() if path.endswith(".dist-info/METADATA")]
            distribution = BytesParser().parsebytes(archive.read(meta))
            if distribution["Name"].casefold() != package or distribution["Version"] != version:
                raise ValueError("Dependency distribution metadata differs from the supported release")
            impl = {}
            aliases = []
            for path in archive.namelist():
                if not path.endswith(".py"):
                    continue
                module = path[:-3].replace("/", ".").removesuffix(".__init__")
                tree = ast.parse(archive.read(path))
                for node in tree.body:
                    if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module:
                        prefix = (module if path.endswith("__init__.py") else module.rpartition(".")[0]) + "." + node.module
                        aliases.extend((module + "." + (a.asname or a.name), prefix + "." + a.name) for a in node.names)
                    if not isinstance(node, ast.FunctionDef) or not node.args.args:
                        continue
                    callback = node.args.args[0].arg
                    for wrapper in node.body:
                        if not isinstance(wrapper, ast.AsyncFunctionDef) or not wrapper.args.vararg or not wrapper.args.kwarg:
                            continue
                        vararg, kwarg = wrapper.args.vararg.arg, wrapper.args.kwarg.arg
                        if len(wrapper.body) != 2 or not isinstance(wrapper.body[0], ast.Assign):
                            continue
                        bind, ret = wrapper.body
                        if (ast.unparse(bind.value) != f"functools.partial({callback}, *{vararg}, **{kwarg})"
                                or not isinstance(ret, ast.Return) or not isinstance(ret.value, ast.Await)):
                            continue
                        run = ret.value.value
                        if (isinstance(run, ast.Call) and ast.unparse(run.func) == "run_sync" and run.args
                                and ast.unparse(run.args[0]) == ast.unparse(bind.targets[0])
                                and isinstance(node.body[-1], ast.Return) and ast.unparse(node.body[-1].value) == wrapper.name):
                            impl[module + "." + node.name] = dict(source=path, line=wrapper.lineno, sha256=stamp,
                                                                package=package, version=version, url=url,
                                                                declared_requirement=required)
            contracts.update(impl)
            contracts.update((alias, impl[target]) for alias, target in aliases if target in impl)
    return contracts


def forwarded_parameters(index, contracts):
    values = {}
    for outer in index.call_ids:
        wrapper = outer.func
        if (not isinstance(wrapper, ast.Call) or not isinstance(wrapper.func, ast.Name) or not wrapper.args
                or not isinstance(wrapper.args[0], ast.Name)):
            continue
        caller = index.owners[outer]
        name = wrapper.func.id
        fact = index.file(index.units[caller]["file"]).binding(index.binding(caller, name), name)
        if not isinstance(fact, ast.ImportFrom):
            continue
        imported = next((a.name for a in fact.names if (a.asname or a.name) == name), None)
        contract = contracts.get(f"{fact.module}.{imported}")
        if not contract:
            continue
        fn = wrapper.args[0].id
        resolved = origin(index, index.binding(caller, fn), fn)
        if not resolved or resolved[1] not in index.definition_ids:
            continue
        fnode = resolved[1]
        caller_def = index.definitions[caller]
        if not isinstance(caller_def, (ast.FunctionDef, ast.AsyncFunctionDef)) or not isinstance(fnode, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for param in [*fnode.args.posonlyargs, *fnode.args.args, *fnode.args.kwonlyargs]:
            actual = argument(outer, fnode, param.arg)
            if not isinstance(actual, ast.Name):
                continue
            annotation = next((a.annotation for a in [*caller_def.args.posonlyargs, *caller_def.args.args, *caller_def.args.kwonlyargs]
                               if a.arg == actual.id), None)
            if not isinstance(annotation, ast.Name):
                continue
            cls = source_class(index, caller, annotation.id)
            if cls:
                reason = (f"Parameter {actual.id}: {annotation.id} at call line {outer.lineno}, passed unchanged "
                          f"to {fn} by {fact.module}.{imported} ({contract['source']}:{contract['line']}).")
                values.setdefault((index.definition_ids[fnode], param.arg), {})[cls] = reason
    return values
