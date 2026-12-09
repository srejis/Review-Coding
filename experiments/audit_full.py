"""Compare whole-file submissions to independently checked source evidence."""
import argparse
import json
from pathlib import Path

from experiments.grade_exam import adjudicated_empty_call, edge, external_input_boundary, grade, percent, read, read_attempt


def align_whole_file_answers(paper, reference_paper, rows):
    def span(q):
        return q["path"], q["line"], q["end_line"]

    reference = {span(q): q["id"] for q in reference_paper["questions"] if q["id"].startswith("F")}
    if len(paper["questions"]) != len(reference) or {span(q) for q in paper["questions"]} != set(reference):
        raise ValueError("Whole-file analysis did not cover the examined source ranges")
    ids = {q["id"]: reference[span(q)] for q in paper["questions"]}
    return [dict(row, id=ids[row["id"]]) for row in rows]


def compare(key, runs, paper=None, verdicts=None):
    full = {qid: q for qid, q in key["questions"].items() if qid.startswith("F")}
    positives = {edge(r) for q in full.values() for r in q["expected"]}
    negatives = {edge(r) for q in full.values() for r in q.get("rejected", [])}
    if verdicts:
        if verdicts["key_version"] != key["version"] or verdicts["snapshot"] != key["snapshot"]:
            raise ValueError("Additional source verdicts refer to a different key or snapshot")
        negatives.update(map(edge, verdicts["rejected"]))
    if positives & negatives:
        raise ValueError("Examiner key assigns conflicting verdicts")
    complete_kinds = set(key.get("exhaustively_reviewed_kinds", ()))
    found, result = {}, {}
    for method, (rows, summary) in runs.items():
        if summary["snapshot"] != key["snapshot"] or not summary.get("model_requests"):
            raise ValueError("Run does not match the examined snapshot or lacks model calls")
        if (summary["model"], summary["effort"], summary["workers"]) != ("gpt-6-luna", "medium", 4):
            raise ValueError("Run configuration differs from the exam")
        confirmed, candidates, unresolved, checked_empty = set(), set(), [], []
        boundary_answers = []
        for r in rows:
            if r["id"] not in full:
                continue
            if not r["target"]:
                if external_input_boundary(r, key):
                    boundary_answers.append(r)
                elif r["status"] not in ("external",):
                    if adjudicated_empty_call(r, full[r["id"]]):
                        checked_empty.append(r)
                    else:
                        unresolved.append(r)
                continue
            if r["source"].split("::")[0] != full[r["id"]]["path"]:
                raise ValueError(f"Answer has inconsistent source ownership: {r}")
            if r["status"] == "confirmed":
                confirmed.add(edge(r))
            elif r["status"] == "candidate":
                candidates.add(edge(r))
        correct = confirmed & positives
        wrong = (confirmed & negatives) | {t for t in confirmed - positives if t[2] in complete_kinds}
        unreviewed = confirmed - positives - wrong
        wrong_candidates = (candidates & negatives) | {t for t in candidates - positives if t[2] in complete_kinds}
        found[method] = correct
        result[method] = dict(
            key_version=key["version"], paper_version=key["paper_version"], snapshot=summary["snapshot"],
            supplemental_verdicts_version=verdicts["version"] if verdicts else None,
            state=summary["state"], confirmed=len(confirmed), candidates=len(candidates),
            verified_correct=len(correct), verified_confirmed=sorted(correct), verified_wrong=sorted(wrong),
            false_confirmation_lower_bound_percent=percent(len(wrong), len(confirmed)),
            false_confirmation_percent=None if unreviewed else percent(len(wrong), len(confirmed)),
            all_confirmations_reviewed=not unreviewed,
            missing_verified=sorted(positives - correct),
            verified_key_recall_percent=percent(len(correct), len(positives)),
            candidate_only_verified=sorted((candidates & positives) - correct),
            candidate_known_wrong=sorted(wrong_candidates),
            candidate_unreviewed=sorted(candidates - positives - wrong_candidates),
            unreviewed_confirmed=sorted(unreviewed), unresolved_answers=unresolved,
            unresolved_with_verified_empty_local_set=checked_empty,
            external_input_boundaries=key.get("external_boundaries", []), external_input_answers=boundary_answers,
            graph_matches_reviewed_key=confirmed == positives, passed=None,
        )
    for method, row in result.items():
        others = [v for m, v in found.items() if m != method]
        peers = set().union(*others)
        row["verified_peer_only"] = sorted(peers - found[method]) if len(others) == 2 else None
        row["relative_missed_on_verified_percent"] = percent(len(peers - found[method]), len(peers)) if len(others) == 2 else None
    if paper is not None and not key.get("review_pending"):
        cumulative = grade(paper, key, {m: rows for m, (rows, _) in runs.items()})
        for m, row in result.items():
            row["passed"] = cumulative[m]["passed"] and row["state"] == "completed"
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("key", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--reference-paper", type=Path, help="Compare a paper-free whole-project control run")
    parser.add_argument("--verdicts", type=Path, help="Additional examiner reviews of submitted edges")
    for name in ("ai", "names", "static"):
        parser.add_argument("--" + name, type=Path)
    args = parser.parse_args()
    key = read(args.key)
    runs = {}
    common_paper = None
    reference = read(args.reference_paper) if args.reference_paper else None
    if reference and (not reference.get("final") or reference["version"] != key["paper_version"]):
        parser.error("Reference paper must match the final key")
    for name in ("ai", "names", "static"):
        attempt = getattr(args, name)
        if attempt:
            paper, summary, rows = read_attempt(attempt)
            if reference is not None:
                if paper["version"] != "whole-project-1":
                    raise ValueError("Expected a whole-project control run")
                rows = align_whole_file_answers(paper, reference, rows)
            elif not paper.get("final") or paper["version"] != key["paper_version"]:
                raise ValueError(f"Attempt for {name} did not execute the final paper")
            if common_paper is not None and paper != common_paper:
                raise ValueError("Attempts used different papers")
            common_paper = paper
            runs[name] = rows, summary
    if not runs:
        parser.error("Supply an attempt directory")
    result = compare(key, runs, None if reference else common_paper, read(args.verdicts) if args.verdicts else None)
    with args.output.open("x", encoding="utf-8") as file:
        json.dump(result, file, indent=2, ensure_ascii=False)
