"""Export the submitted node graph from a full run, without access to a grading key."""
import argparse
import hashlib
import json
from pathlib import Path

from experiments.grade_exam import read_attempt
from source import snapshot


def export(root, attempt, output):
    paper, run, answers = read_attempt(attempt)
    revision, frozen = snapshot(root, output.parent)
    if run["snapshot"] != revision:
        raise ValueError("Run and current source snapshot differ")
    files = frozen["files"]
    whole = {q["id"]: q["path"] for q in paper["questions"] if q["id"].startswith("F")
             and q["line"] == 1 and q["end_line"] == max(1, len(files[q["path"]]["source"].splitlines()))}
    if set(whole.values()) != set(files):
        raise ValueError("A full-source attempt is required")
    nodes = {}
    for unit in frozen["units"].values():
        if unit["kind"] == "block":
            continue
        path = unit["file"]
        name = path if unit["kind"] == "module" else path + "::" + unit["scope"].removeprefix(path + ".")
        nodes[name] = dict(kind=unit["kind"], path=path, line=unit["line"], end_line=unit["end"])
    edges, boundaries = {}, []
    for index, row in enumerate(answers):
        if row["id"] not in whole:
            continue
        source, target = row["source"], row["target"]
        if source not in nodes or nodes[source]["path"] != whole[row["id"]]:
            raise ValueError(f"Unknown source at answer {index}")
        if target is None:
            boundaries.append(index)
            continue
        if target not in nodes:
            raise ValueError(f"Unknown target at answer {index}")
        key = source, target, row["kind"], row["status"]
        entry = edges.setdefault(key, dict(source=source, target=target, kind=row["kind"], status=row["status"],
                                           answer_indices=[]))
        entry["answer_indices"].append(index)
    document = dict(snapshot=revision, attempt=attempt.name, model=run["model"], effort=run["effort"],
                    workers=run["workers"], execution_state=run["state"],
                    answers_sha256=hashlib.sha256((attempt / "answers.json").read_bytes()).hexdigest(),
                    nodes=nodes, edges=[edges[k] for k in sorted(edges)], no_target_answer_indices=boundaries)
    with output.open("x", encoding="utf-8") as handle:
        json.dump(document, handle, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("root", "attempt", "output"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    export(args.root, args.attempt, args.output)
