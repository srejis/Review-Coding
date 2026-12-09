"""FIFO dispatch and run metrics for the two independent analyzers."""
import asyncio
from collections import Counter, deque


DEFAULT_WORKERS = 4


def worker_count(value):
    if type(value) is not int or value < 1:
        raise ValueError("Workers must be a positive integer.")
    return value


async def drain_ready(workers, ready, execute, *, progress=None, limit=None):
    """Refresh eligible jobs on completion, then fill any free worker slots."""
    queue = deque()
    running = {}
    dispatched = 0
    try:
        while True:
            eligible, waiting = ready({key for key, _ in running.values()})
            queued = set(queue)
            queue = deque(key for key in queue if key in eligible)
            queue.extend(key for key in eligible if key not in queued)
            slots = {worker for _, worker in running.values()}
            free = (worker for worker in range(1, workers + 1) if worker not in slots)
            while queue and len(running) < workers and (limit is None or dispatched < limit):
                key = queue.popleft()
                worker = next(free)
                task = asyncio.create_task(execute(key, eligible[key], worker))
                running[task] = key, worker
                dispatched += 1
            if progress:
                progress(len(queue), waiting, dict(running.values()))
            if not running:
                return dispatched
            done, _ = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                del running[task]
                task.result()
    finally:
        for task in running:
            task.cancel()
        if running:
            await asyncio.gather(*running, return_exceptions=True)
        if progress:
            progress(0, 0, {})


class ModelUsage:
    def __init__(self):
        self.requests = 0
        self.tokens = Counter()
        self.unknown = Counter()
        self.errors = Counter()

    def record(self, event):
        state = event.get("state")
        if state == "model_request_started":
            self.requests += 1
        elif state in {"model_request_failed", "model_request_cancelled"}:
            self.errors[event.get("code", "cancelled")] += 1
        elif state == "response_completed":
            usage = event.get("usage") or {}
            counts = dict(input_tokens=usage.get("input_tokens"), output_tokens=usage.get("output_tokens"),
                          cached_tokens=(usage.get("input_tokens_details") or {}).get("cached_tokens"))
            for key, value in counts.items():
                if type(value) is int:
                    self.tokens[key] += value
                else:
                    self.unknown[key] += 1

    def summary(self):
        keys = ("input_tokens", "output_tokens", "cached_tokens")
        return dict(model_requests=self.requests, request_errors=dict(self.errors),
                    usage={key: self.tokens.get(key) for key in keys},
                    usage_unknown_responses={key: self.unknown[key] for key in keys})
