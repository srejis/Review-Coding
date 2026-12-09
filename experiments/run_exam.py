"""Run one isolated connection method. The worker process only accepts a public paper."""
import argparse
import asyncio
import hashlib
from importlib import import_module
import json
from pathlib import Path
import shutil
import subprocess
import sys

from source import snapshot


def load_paper(path, frozen):
    paper = json.loads(path.read_text(encoding="utf-8-sig"))
    ids = set()
    if not paper["questions"]:
        raise ValueError("The exam paper contains no source ranges")
    for q in paper["questions"]:
        if set(q) != {"id", "path", "line", "end_line"} or q["id"] in ids:
            raise ValueError("Invalid question or duplicate ID")
        lines = frozen["files"][q["path"]]["source"].splitlines()
        if not 1 <= q["line"] <= q["end_line"] <= max(1, len(lines)):
            raise ValueError(f"Question outside source: {q['id']}")
        ids.add(q["id"])
    return paper


def whole_project(frozen):
    if not frozen["files"]:
        raise ValueError("The snapshot contains no Python source files to analyze")
    questions = []
    for number, (path, file) in enumerate(sorted(frozen["files"].items()), 1):
        questions.append(dict(id=f"F{number:02}", path=path, line=1,
                              end_line=max(1, len(file["source"].splitlines()))))
    return dict(version="whole-project-1", kinds=["call", "reference", "inheritance", "contains",
                                                  "data", "state", "condition"], questions=questions,
                scope="Identify direct, repository-proven outgoing relations in the whole source. "
                      "Map temporary analysis blocks to their owning declaration. Cite the source "
                      "and runtime conditions, and report externally injected bindings separately. "
                      "Include lexical containment, class inheritance, calls, named references and "
                      "cross-node dependencies on values, shared mutations and conditions.")


async def execute(args):
    root, directory = args.root.resolve(strict=True), args.output.resolve()
    if directory.exists() or directory.is_relative_to(root):
        raise ValueError("Use a new output directory outside the source tree")
    revision, frozen = snapshot(root, directory)
    paper = load_paper(args.paper, frozen) if args.paper else whole_project(frozen)
    base = Path(__file__).resolve().parents[1]
    bundle = directory.parent / (directory.name + "-provenance")
    bundle.mkdir(parents=True)
    program = bundle / "program"
    hashes = {}
    for src in [*base.glob("*.py"), *base.joinpath("experiments").glob("*.py")]:
        dest = bundle / "program" / src.relative_to(base)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest)
        hashes[src.relative_to(base).as_posix()] = hashlib.sha256(dest.read_bytes()).hexdigest()
    saved_paper = bundle / "paper.json"
    if args.paper:
        shutil.copyfile(args.paper, saved_paper)
    else:
        saved_paper.write_text(json.dumps(paper, indent=2), encoding="utf-8")
    manifest = dict(revision=revision, paper_sha256=hashlib.sha256(saved_paper.read_bytes()).hexdigest(),
                    git_head=subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=base, text=True).strip(),
                    model="gpt-6-luna", effort="medium", workers=4, method=args.method, program_files=hashes)
    (bundle / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    worker = await asyncio.create_subprocess_exec(
        sys.executable, "-B", "-m", "experiments.run_exam", args.method, str(root),
        str(bundle / "paper.json"), str(directory), "--frozen-worker", cwd=program,
    )
    if await worker.wait():
        raise RuntimeError(f"Exam worker failed. Retained artifacts in {directory}")


async def execute_frozen(args):
    from experiments.exam_runtime import trace_directory

    manifest = json.loads((args.paper.parent / "manifest.json").read_text(encoding="utf-8"))
    revision, frozen = snapshot(args.root, args.output)
    if revision != manifest["revision"] or args.method != manifest["method"]:
        raise ValueError("Source or method changed after freezing")
    if hashlib.sha256(args.paper.read_bytes()).hexdigest() != manifest["paper_sha256"]:
        raise ValueError("Exam paper changed after freezing")
    method = import_module("experiments.method_" + args.method)
    token = trace_directory.set(args.paper.parent)
    try:
        return await method.run(args.root, load_paper(args.paper, frozen), args.output)
    except (Exception, asyncio.CancelledError) as exc:
        failure = dict(type=type(exc).__name__, code=getattr(exc, "code", None), message=str(exc)[:1200])
        (args.paper.parent / "failure.json").write_text(json.dumps(failure, indent=2), encoding="utf-8")
        raise
    finally:
        trace_directory.reset(token)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("method", choices=("ai", "names", "static"))
    parser.add_argument("root", type=Path)
    parser.add_argument("paper", type=Path, nargs="?", help="Public exam paper. Omit to analyze the whole project.")
    parser.add_argument("output", type=Path)
    parser.add_argument("--frozen-worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.frozen_worker:
        print(json.dumps(asyncio.run(execute_frozen(args)), ensure_ascii=True, indent=2))
    else:
        asyncio.run(execute(args))
