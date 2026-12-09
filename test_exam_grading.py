import unittest
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from experiments.grade_exam import grade, read_attempt


class ExamGrading(unittest.TestCase):
    def setUp(self):
        self.paper = dict(version="1", kinds=["call"], questions=[dict(id="a"), dict(id="b")],
                          **{"pass": dict(exact_question_percent=100, wrong_confirmed=0)})
        self.edge = dict(source="p.py::a", target="p.py::b", kind="call")
        self.key = dict(paper_version="1", questions={"a": dict(expected=[self.edge]), "b": dict(expected=[])})

    def test_candidates_and_duplicate_confirmations(self):
        ok = dict(self.edge, id="a", status="confirmed")
        bad = dict(self.edge, id="b", target="p.py::c", status="confirmed")
        candidate = dict(ok, status="candidate")
        scores = grade(self.paper, self.key, {"one": [ok, ok, bad], "two": [candidate], "three": []})
        self.assertEqual(scores["one"]["false_confirmation_percent"], 50)
        self.assertIsNone(scores["one"]["relative_missed_percent"])
        self.assertEqual(scores["two"]["candidate_expected"], 1)
        self.assertEqual(scores["two"]["relative_missed_percent"], 100)
        self.assertEqual(scores["three"]["recall_percent"], 0)
        self.assertFalse(any(row["passed"] for row in scores.values()))

    def test_unverified_key_cannot_certify(self):
        with self.assertRaises(ValueError):
            grade(self.paper, dict(self.key, review_pending=["dynamic dispatch"]), {})

    def test_historical_attempt_with_paper_and_grade_report(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            summary = dict(state="completed", model_requests=1, model="gpt-6-luna", effort="medium", workers=4)
            for filename, value in (("summary.json", summary), ("grade2.json", self.paper),
                                    ("grade.json", {"passed": True}), ("answers.json", [])):
                (root / filename).write_text(json.dumps(value), encoding="utf-8")
            self.assertEqual(read_attempt(root), (self.paper, summary, []))

    def test_final_exam_keeps_unresolved_submission_open(self):
        rows = [dict(self.edge, id="a", status="confirmed"),
                dict(self.edge, id="b", target=None, status="unresolved")]
        score = grade(dict(self.paper, final=True), self.key, {"one": rows})["one"]
        self.assertEqual(score["exact_question_percent"], 100)
        self.assertFalse(score["passed"])
