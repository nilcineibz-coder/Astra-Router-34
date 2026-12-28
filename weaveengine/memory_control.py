"""Decisions from system-wide physical memory and Windows commit measurements."""
from dataclasses import asdict
from threading import Lock
import time

from weaveengine import resources


POLL = .5


class Pressure:
    """One policy instance per run, independent of processes and routing."""

    def __init__(self):
        self.reduced = None
        self.recovery = None
        self.mode = None
        self.stopped = False
        self.samples = 0
        self.peak_fraction = None
        self.peak_by_variant = {}
        self.checkpoints_lock = Lock()
        self.retained_checkpoints = set()

    def observe(self, sample, rows):
        self.samples += 1
        used = sample.used_fraction
        if used is not None:
            self.peak_fraction = max(self.peak_fraction or 0, used)
        for row in rows:
            peaks = self.peak_by_variant.setdefault(row["variant"], {})
            for key in ("private_bytes", "working_set_bytes"):
                if row[key] is not None:
                    peaks[key] = max(peaks.get(key, 0), row[key])

    def update(self, sample, now, rounds, scores, *, trimmed=True):
        used = sample.used_fraction
        if self.stopped:
            return None
        commit_risk = sample.commit_limit and sample.commit >= .98 * sample.commit_limit
        physical_risk = used is not None and used >= .995
        if commit_risk or physical_risk:
            self.stopped = True
            return "safety", None, "windows_commit_limit" if commit_risk else "physical_limit"
        if used is None or not rounds:
            return None
        if self.reduced is not None:
            when, victim, previous = self.reduced
            if victim in rounds:
                if len(rounds) > 1:
                    return None
                when = now - 60
            if when is None:
                when, previous = now, rounds.copy()
                self.reduced = when, victim, previous
            if now < when + 60 and all(n < previous.get(i, n) + 2 for i, n in rounds.items()):
                return None
            self.reduced = None
        if used > .85 and len(rounds) > 1:
            victim = min(rounds, key=lambda i: (*scores.get(i, (-1, 0, 0)), -i))
            self.reduced = None, victim, rounds.copy()
            return "reduce", victim, "physical_above_85"
        if len(rounds) == 1 and used > .95:
            worker = next(iter(rounds))
            if self.mode is None:
                self.mode, self.recovery = "trim", now
                return "trim", worker, "physical_above_95"
            if self.mode == "trim" and trimmed and now >= self.recovery + 2 * POLL:
                self.mode = "spill"
                return "spill", worker, "physical_above_95_after_trim"
        return None


class WorkerMemory:
    """Picklable endpoints shared by the search processes and the validator."""

    def __init__(self, manager, folder):
        self.workers = manager.dict()
        self.commands = manager.dict()
        self.updates = manager.list()
        self.folder = folder

    def begin(self, variant, pid):
        self.workers[variant] = (pid, 0)

    def end(self, variant):
        worker = self.workers.pop(variant, None)
        if worker is not None and getattr(self, "regional", None) is not None:
            self.regional.worker(worker[0], False)


def monitor(runtime, validated, policy, finished, events):
    """The sampler keeps running while the controller validates copper."""
    while not finished.wait(POLL):
        now = time.monotonic()
        sample = resources.memory_info()
        workers = dict(runtime.workers)
        rows = []
        for i, (pid, rounds) in sorted(workers.items()):
            private, resident = resources.process_memory(pid)
            rows.append(dict(variant=i, pid=pid, round=rounds, private_bytes=private,
                             working_set_bytes=resident))
        data = dict(at=time.time(), system=asdict(sample), used_fraction=sample.used_fraction,
                    workers=rows)
        policy.observe(sample, rows)
        events.put(dict(type="memory_sample", **data))
        ready = runtime.commands.get("ready")
        rounds = {i: row[1] for i, row in workers.items()} if ready else {}
        with policy.checkpoints_lock:
            scores = validated.copy()
            decision = policy.update(sample, now, rounds, {i: row[0] for i, row in scores.items()},
                                     trimmed=runtime.commands.get("trimmed", False))
            if decision is None:
                continue
            action, victim, reason = decision
            fallback = (None, runtime.commands.get("baseline"))
            if action == "safety":
                score, path = max(scores.values(), key=lambda value: value[0], default=fallback)
            else:
                score, path = scores.get(victim, fallback)
            if path and action in ("reduce", "safety"):
                policy.retained_checkpoints.add(path)
        if action == "safety":
            runtime.commands["safety"] = reason
        elif action == "reduce":
            runtime.commands["retire"] = victim
        else:
            runtime.commands[victim] = action
        events.put(dict(type="variant_memory", action=action, variant=victim, reason=reason,
                        quality=score, checkpoint=path, **data))
