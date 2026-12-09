"""Integration checks for concurrent model turns and FIFO prerequisites."""
import asyncio
import json
from pathlib import Path
import tempfile
import unittest

from agent import analyze
from connection_run import run_connections
from main import register
from ready_queue import drain_ready
from source import encode
from test_dependencies import ScriptedProvider


class ReadyQueueTests(unittest.IsolatedAsyncioTestCase):
    async def test_queue_enqueues_all_ready_work_with_one_worker(self):
        remaining = dict.fromkeys(range(100))
        started = []
        snapshots = []

        async def execute(key, payload, worker):
            self.assertEqual(worker, 1)
            started.append(key)
            del remaining[key]

        await drain_ready(1, lambda active: (remaining, 0), execute,
                          progress=lambda queued, waiting, active: snapshots.append((queued, len(active))))
        self.assertEqual(snapshots[0], (99, 1))
        self.assertEqual(started, list(range(100)))

    async def test_both_phases_overlap_and_worker_changes_reuse_checkpoints(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "source"
            root.mkdir()
            (root / "sample.py").write_text("""def caller(x):
    return dependency(x)
def dependency(x):
    return x + 1
def held(x):
    return x - 1
def other(x):
    return x * 2
""", encoding="utf-8")
            db = root.parent / "data" / "review.sqlite3"
            revision, snapshot = register(db, root)
            caller_ready = asyncio.Event()
            timeline = []

            class Provider(ScriptedProvider):
                async def generate(inner, model, effort, instructions, messages, tools):
                    first = len(messages) == 2
                    response = await super().generate(model, effort, instructions, messages, tools)
                    if first:
                        job = inner.calls[-1]
                        timeline.append(("start", job))
                        if job == ("held", "connection"):
                            await caller_ready.wait()
                        if job == ("caller", "semantic"):
                            caller_ready.set()
                    response["usage"] = dict(input_tokens=12, output_tokens=3,
                                             input_tokens_details=dict(cached_tokens=5))
                    return response

            provider = Provider(snapshot, {"caller": ["dependency"]})
            reports = []
            result = await asyncio.wait_for(analyze(provider, db, revision, recover=True, workers=4,
                progress=lambda queued, waiting, active: reports.append((queued, waiting, active))), 15)
            self.assertEqual(result["state"], "finished")
            self.assertEqual(result["processed"], len(snapshot["units"]))
            self.assertEqual(max(len(active) for _, _, active in reports), 4)
            self.assertEqual(reports[0][:2], (1, len(snapshot["units"])))
            self.assertTrue(any(waiting for _, waiting, _ in reports))
            self.assertTrue(any({phase for phase, _ in active} == {"semantic", "connection"}
                                for _, _, active in reports))
            self.assertLess(timeline.index(("start", ("dependency", "semantic"))),
                            timeline.index(("start", ("caller", "semantic"))))
            self.assertEqual(len(provider.calls), len(set(provider.calls)))
            self.assertEqual(result["usage"]["cached_tokens"], result["model_requests"] * 5)

            reused = ScriptedProvider(snapshot, {"caller": ["dependency"]})
            resumed = await analyze(reused, db, revision, recover=True, workers=1, previous=encode(result["profile"]))
            self.assertEqual(resumed["profile"], result["profile"])
            self.assertEqual(resumed["counts"], result["counts"])
            self.assertEqual(reused.calls, [])

    async def test_connections_batch_workers_and_usage(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "source"
            root.mkdir()
            (root / "sample.py").write_text("def target():\n    pass\n" + "target()\n" * 121, encoding="utf-8")

            class Provider:
                def __init__(inner):
                    inner.client = inner
                    inner.active = inner.peak = 0
                    inner.sites = set()
                    inner.batch_sizes = []

                async def __aenter__(inner):
                    return inner

                async def __aexit__(inner, *exc):
                    pass

                async def generate(inner, model, effort, instructions, messages, tools):
                    rows = json.loads(messages[0]["content"])
                    inner.batch_sizes.append(len(rows))
                    for row in rows:
                        self.assertNotIn(row["site"], inner.sites)
                        inner.sites.add(row["site"])
                    inner.active += 1
                    inner.peak = max(inner.active, inner.peak)
                    await asyncio.sleep(.02)
                    inner.active -= 1
                    relations = [dict(site=row["site"], target=next(iter(row["targets"])),
                                      certainty="confirmed", reason="Local definition.") for row in rows]
                    return dict(output=[dict(type="function_call", name="submit_relations", call_id="submit",
                                  arguments=encode(dict(relations=relations)))],
                                usage=dict(input_tokens=10, output_tokens=5))

            outputs = []
            for workers in (1, 4):
                provider = Provider()

                async def create():
                    return provider

                output = root.parent / str(workers)
                report = await run_connections(root, output, "model", "medium", create, workers=workers)
                self.assertEqual(provider.peak, workers)
                self.assertEqual(provider.batch_sizes, [40, 40, 40, 1])
                self.assertEqual(report["model_requests"], 4)
                self.assertEqual(report["usage"], dict(input_tokens=40, output_tokens=20, cached_tokens=None))
                self.assertEqual(report["usage_unknown_responses"]["cached_tokens"], 4)
                self.assertEqual(report["agent_missing_sites"], 0)
                outputs.append((output / "decisions.json").read_text(encoding="utf-8"))
            self.assertEqual(*outputs)
