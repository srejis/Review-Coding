"""Build a cumulative ledger from immutable attempt directories and sealed grade keys."""
import argparse
from collections import defaultdict
import json
from pathlib import Path
import re

from experiments.grade_exam import grade, read, read_attempt


def history(root, suite):
    by_grade = defaultdict(dict)
    failed = []
    for attempt in sorted(root.iterdir()):
        match = re.fullmatch(r"g(\d+)-(ai|static|names)-(\d+)", attempt.name)
        if not match:
            continue
        number, method, sequence = match.groups()
        summaries = list(attempt.rglob("summary.json"))
        if len(summaries) != 1 or not (attempt / "answers.json").is_file():
            bundle = attempt.with_name(attempt.name + "-provenance")
            failure = next((p for p in (bundle / "failure.json", attempt / "failure.txt") if p.exists()), None)
            if failure is not None:
                failed.append(dict(grade=int(number), method=method, attempt=int(sequence), directory=attempt.name,
                                   state="failed", passed=False, scored=False, failure=str(failure)))
            continue
        key_path = suite / "keys" / f"grade{number}.json"
        if not key_path.exists():
            continue
        executed, summary, answers = read_attempt(attempt)
        paper = read(suite / "exams" / f"grade{number}.json")
        if executed != paper:
            raise ValueError(f"Paper mismatch in {attempt}")
        by_grade[number][method, int(sequence)] = (attempt, summary, answers)
    records = []
    for number, attempts in sorted(by_grade.items(), key=lambda item: int(item[0])):
        paper = read(suite / "exams" / f"grade{number}.json")
        key = read(suite / "keys" / f"grade{number}.json")
        if key.get("review_pending"):
            continue
        if len({s["snapshot"] for _, s, _ in attempts.values()}) != 1:
            raise ValueError("Different source snapshots")
        # Anchor each repair to the first submission of both peers for a stable denominator.
        peers = {m: data for (m, seq), data in attempts.items() if seq == 1}
        for (method, sequence), (attempt, summary, answers) in sorted(attempts.items()):
            comparison = {m: rows for m, (_, _, rows) in peers.items()}
            comparison[method] = answers
            score = grade(paper, key, comparison)[method]
            score["passed"] &= summary["state"] == "completed"
            records.append(dict(grade=int(number), method=method, attempt=sequence,
                                directory=attempt.name, state=summary["state"], requests=summary["model_requests"],
                                snapshot=summary["snapshot"], model=summary["model"],
                                effort=summary["effort"], workers=summary["workers"],
                                peer_attempts=[d.name for m, (d, _, _) in peers.items() if m != method],
                                **score))
    return sorted(records + failed, key=lambda r: (r["grade"], r["method"], r["attempt"]))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    records = history(args.runs, Path(__file__).parent)
    with args.output.open("x", encoding="utf-8") as file:
        json.dump(records, file, indent=2, ensure_ascii=False)
