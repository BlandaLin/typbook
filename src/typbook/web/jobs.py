"""Single-writer job leases, cooperative stop, and live snapshots."""

import json
import os
from collections import deque
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from threading import Condition, Event, Lock, Thread, current_thread
from uuid import uuid4

from fastapi import HTTPException

_TERMINAL = {"succeeded", "failed", "cancelled"}


@dataclass(frozen=True)
class JobError:
    code: str
    message: str
    status: int | None = None
    stage: str | None = None


class JobFailure(Exception):
    def __init__(self, error: JobError):
        super().__init__(error.message)
        self.error = error


class Job:
    def __init__(self, book_id: str, kind: str, concurrency: int):
        self.id = uuid4().hex
        self.book_id = book_id
        self.kind = kind
        self.concurrency = concurrency
        self.cancel = Event()
        self.changed = Condition()
        self.revision = 0
        self.state = "queued"
        self.stage = None
        self.completed = self.total = self.failed = 0
        self.tm_reused_paragraphs = 0
        self.cost_usd = self.cache_hit_rate = 0.0
        self.logs: deque[str] = deque(["Queued"], maxlen=100)
        self.error: JobError | None = None
        self.active: set[int] = set()

    def _notify(self):
        self.revision += 1
        self.changed.notify_all()

    def _snapshot(self):
        return {
            "job_id": self.id, "book_id": self.book_id, "kind": self.kind,
            "state": self.state, "stage": self.stage, "revision": self.revision,
            "cancel_requested": self.cancel.is_set(),
            "progress": {"completed": self.completed, "total": self.total, "failed": self.failed},
            "cost_usd": self.cost_usd, "cache_hit_rate": self.cache_hit_rate,
            "tm_reused_paragraphs": self.tm_reused_paragraphs,
            "logs": list(self.logs),
            "lanes": [{"id": f"W{i + 1}", "active": i in self.active}
                      for i in range(self.concurrency)],
            "error": asdict(self.error) if self.error else None,
        }

    def snapshot(self):
        with self.changed:
            return self._snapshot()

    def request_cancel(self):
        with self.changed:
            if self.state not in _TERMINAL and not self.cancel.is_set():
                self.cancel.set()
                self.logs.append("Stopping after in-flight work is saved")
                self._notify()
            return self._snapshot()

    def started(self):
        with self.changed:
            self.state = "running"
            self.logs.append("Started")
            self._notify()

    def update(
        self, *, stage=None, total=None, completed=None, failed=None, cost_usd=None,
        cache_hit_rate=None, tm_reused_paragraphs=None, log=None,
    ):
        with self.changed:
            if stage is not None:
                self.stage = stage
            if completed is not None:
                self.completed = completed
            self.total = max(self.total if total is None else total, self.completed)
            if failed is not None:
                self.failed = failed
            if cost_usd is not None:
                self.cost_usd = float(cost_usd)
            if cache_hit_rate is not None:
                self.cache_hit_rate = cache_hit_rate
            if tm_reused_paragraphs is not None:
                self.tm_reused_paragraphs = tm_reused_paragraphs
            if log:
                self.logs.append(log)
            self._notify()

    def finished(self, error: JobError | None):
        with self.changed:
            self.error = error
            if error is not None:
                self.state = "failed"
                self.logs.append(error.message)
            elif self.cancel.is_set():
                self.state = "cancelled"
                self.logs.append("Stopped. Saved work is available to resume.")
            else:
                self.state = "succeeded"
                self.logs.append("Finished")
            self._notify()

    @contextmanager
    def activity(self):
        with self.changed:
            lane = next(i for i in range(self.concurrency) if i not in self.active)
            self.active.add(lane)
            self._notify()
        try:
            yield
        finally:
            with self.changed:
                self.active.remove(lane)
                self._notify()

    def events(self):
        revision = -1
        while True:
            with self.changed:
                updated = self.changed.wait_for(lambda last=revision: self.revision != last, timeout=10)
                snapshot = self._snapshot() if updated else None
            if snapshot is None:
                yield ": keep-alive\n\n"
                continue
            revision = snapshot["revision"]
            yield f"id: {revision}\nevent: snapshot\ndata: {json.dumps(snapshot)}\n\n"
            if snapshot["state"] in _TERMINAL:
                break


def _database_keys(path: Path) -> set:
    resolved = path.resolve()
    keys = {os.path.normcase(str(resolved))}
    try:
        info = resolved.stat()
    except FileNotFoundError:
        pass
    else:
        if info.st_ino:
            keys.add((info.st_dev, info.st_ino))
    return keys


class JobManager:
    def __init__(self):
        self._lock = Lock()
        self._busy = set()
        self._jobs: dict[str, Job] = {}
        self._latest: dict[str, Job] = {}
        self._workers: set[Thread] = set()
        self._closing = False

    def _acquire(self, db_path):
        if self._closing:
            raise HTTPException(503, "The workbench is stopping")
        keys = _database_keys(db_path)
        if self._busy.intersection(keys):
            raise HTTPException(409, "This database already has a write operation in progress")
        self._busy.update(keys)
        return keys

    @contextmanager
    def writer(self, db_path: Path):
        with self._lock:
            keys = self._acquire(db_path)
        try:
            yield
        finally:
            with self._lock:
                self._busy.difference_update(keys)

    def start(self, db_path, book_id, kind, concurrency, work) -> Job:
        with self._lock:
            keys = self._acquire(db_path)
            job = Job(book_id, kind, concurrency)
            thread = Thread(target=self._run, args=(job, keys, work), daemon=True)
            self._workers.add(thread)
            try:
                thread.start()
            except RuntimeError:
                self._workers.remove(thread)
                self._busy.difference_update(keys)
                raise HTTPException(503, "Could not start the job thread") from None
            self._jobs[job.id] = self._latest[book_id] = job
            return job

    def _run(self, job, keys, work):
        error = None
        try:
            if not job.cancel.is_set():
                job.started()
                work(job)
        except JobFailure as exc:
            error = replace(exc.error, stage=exc.error.stage or job.stage)
        except Exception:  # noqa: BLE001 - provider and operating-system errors may contain secrets
            error = JobError("job_failed", "The operation failed. Check the input and configuration.",
                             stage=job.stage)
        finally:
            with self._lock:
                self._busy.difference_update(keys)
                job.finished(error)
                self._workers.remove(current_thread())

    def get(self, job_id):
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None:
            raise HTTPException(404, "Unknown job")
        return job

    def latest(self, book_id):
        with self._lock:
            job = self._latest.get(book_id)
        return job.snapshot() if job else None

    def shutdown(self):
        with self._lock:
            self._closing = True
            for job in self._latest.values():
                job.request_cancel()
            workers = tuple(self._workers)
        for thread in workers:
            thread.join()
