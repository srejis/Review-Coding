"""Offline grader. Only this process reads the examiner's key and peer answers."""
import argparse
import json
from pathlib import Path


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def edge(row):
    return row["source"], row["target"], row["kind"]


def percent(numerator, denominator):
    return 100 * numerator / denominator if denominator else None


def adjudicated_empty_call(row, question):
    if row["kind"] != "call" or row["target"]:
        return False
    locations = question.get("call_sites", ())
    if row.get("site"):
        matched = [s for s in locations if s["site"] == row["site"]]
    else:
        matched = [s for s in locations if s["line"] == row.get("line")]
    return bool(matched) and all(not s["local_targets"] for s in matched)


def external_input_boundary(row, key):
    if row["kind"] != "call" or row["target"] is not None:
        return False
    for boundary in key.get("external_boundaries", ()):
        if row.get("site"):
            if row["site"] == boundary.get("site"):
                return True
        elif (boundary.get("unique_call_on_line") and row.get("line") == boundary["line"]
              and row["source"] == boundary["source"]):
            return True
    return False


def read_attempt(directory):
    summaries = list(directory.rglob("summary.json"))
    if len(summaries) != 1:
        raise ValueError(f"Missing or ambiguous summary in {directory}")
    summary = read(summaries[0])
    if (summary["state"] not in ("partial", "completed") or not summary.get("model_requests")
            or (summary["model"], summary["effort"], summary["workers"]) != ("gpt-6-luna", "medium", 4)):
        raise ValueError(f"Run has no usable real-model results in {directory}")
    if (directory / "paper.json").exists():
        paper = read(directory / "paper.json")
    elif (directory / "run.json").exists():
        paper = read(directory / "run.json")["paper"]
    else:
        archived = [path for path in directory.glob("grade*.json")
                    if path.stem.removeprefix("grade").isdigit()]
        if len(archived) != 1:
            raise ValueError(f"Cannot identify executed paper in {directory}")
        paper = read(archived[0])
    return paper, summary, read(directory / "answers.json")


def grade(paper, key, submissions):
    questions = {q["id"] for q in paper["questions"]}
    if key["paper_version"] != paper["version"] or questions != key["questions"].keys():
        raise ValueError("Paper and key differ")
    if key.get("review_pending"):
        raise ValueError("The key has unresolved source evidence")
    expected = {qid: {edge(row) for row in q["expected"]} for qid, q in key["questions"].items()}
    scopes = {q["id"]: paper.get("question_kinds", {}).get(q["id"], paper["kinds"])
              for q in paper["questions"]}
    whole_files = {q["path"]: q for q in key["questions"].values() if "call_sites" in q}
    site_reviews = {q["id"]: whole_files.get(q.get("path"), key["questions"][q["id"]])
                    for q in paper["questions"]}
    reports, discovered = {}, {}
    for method, rows in submissions.items():
        answers = {qid: {"confirmed": set(), "candidate": set()} for qid in questions}
        open_answers = []
        for row in rows:
            answer = answers[row["id"]]
            if (row["kind"] in scopes[row["id"]] and row["status"] in ("unresolved", "candidate")
                    and not adjudicated_empty_call(row, site_reviews[row["id"]])):
                if not external_input_boundary(row, key):
                    open_answers.append(row)
            if row["kind"] in scopes[row["id"]] and row["target"] and row["status"] in answer:
                answer[row["status"]].add(edge(row))
        details, correct, incorrect, confirmed, candidates, exact = {}, set(), set(), set(), set(), 0
        for qid in sorted(questions):
            found = answers[qid]["confirmed"]
            missing, wrong = expected[qid] - found, found - expected[qid]
            details[qid] = dict(missing=sorted(missing), wrong=sorted(wrong),
                                candidates=sorted(answers[qid]["candidate"]))
            exact += not missing and not wrong
            correct.update(expected[qid] & found)
            incorrect.update(wrong)
            confirmed.update(found)
            candidates.update(answers[qid]["candidate"])
        accuracy = percent(exact, len(questions))
        all_expected = set.union(*expected.values())
        scoped_recall = percent(sum(len(e) - len(details[q]["missing"]) for q, e in expected.items()),
                                sum(map(len, expected.values())))
        reports[method] = dict(paper_version=paper["version"], key_version=key.get("version"),
                               exact_question_percent=accuracy, confirmed=len(confirmed),
                               candidate=len(candidates), wrong_confirmed=len(incorrect),
                               false_confirmation_percent=percent(len(incorrect), len(confirmed)),
                               candidate_expected=len(candidates & all_expected),
                               candidate_outside_key=len(candidates - all_expected),
                               recall_percent=percent(len(correct), len(all_expected)),
                               question_edge_recall_percent=scoped_recall,
                               passed=accuracy >= paper["pass"]["exact_question_percent"]
                               and len(incorrect) <= paper["pass"]["wrong_confirmed"]
                               and (not paper.get("final") or not open_answers), questions=details)
        discovered[method] = correct
        if paper.get("final"):
            reports[method]["open_answers"] = open_answers
            full = [qid for qid in expected if "call_sites" in key["questions"][qid]]
            if full:
                graph = set().union(*(expected[qid] for qid in full))
                submitted = set().union(*(answers[qid]["confirmed"] for qid in full))
                discovered[method] = graph & submitted
                reports[method]["whole_graph"] = dict(expected=len(graph), confirmed=len(submitted),
                                                      correct=len(graph & submitted), missing=len(graph - submitted),
                                                      wrong=len(submitted - graph),
                                                      recall_percent=percent(len(graph & submitted), len(graph)))
    for method, report in reports.items():
        others = [s for m, s in discovered.items() if m != method]
        peers = set().union(*others)
        report["relative_missed_percent"] = percent(len(peers - discovered[method]), len(peers)) if len(others) == 2 else None
        report["peer_discoveries"] = len(peers) if len(others) == 2 else None
    return reports


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("paper", "key", "output"):
        parser.add_argument(name, type=Path)
    for name in ("ai", "static", "names"):
        parser.add_argument("--" + name, type=Path, help="Completed attempt directory")
    args = parser.parse_args()
    runs, states, snapshots = {}, {}, set()
    paper, key = read(args.paper), read(args.key)
    for name in ("ai", "static", "names"):
        directory = getattr(args, name)
        if directory is None:
            continue
        executed, summary, runs[name] = read_attempt(directory)
        if executed != paper or ("snapshot" in key and summary["snapshot"] != key["snapshot"]):
            raise ValueError(f"Run for {name} does not match the paper or source key")
        states[name] = summary["state"]
        snapshots.add(summary["snapshot"])
    if not runs or len(snapshots) != 1:
        raise ValueError("Supply attempts on the same snapshot")
    result = grade(paper, key, runs)
    for name, state in states.items():
        result[name]["snapshot"] = next(iter(snapshots))
        result[name]["attempt"] = getattr(args, name).name
        result[name]["state"] = state
        result[name]["passed"] &= state == "completed"
    with args.output.open("x", encoding="utf-8") as out:
        json.dump(result, out, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
