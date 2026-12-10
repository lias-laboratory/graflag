"""``graflag sweep``: run a matrix of experiments end to end -- run, evaluate, verify.

A sweep is a list of jobs, written out or expanded from a matrix::

    {"methods": ["taddy", "strgnn"], "datasets": ["snap_uci_inj10"],
     "seeds": [0, 1, 2, 3, 4], "params": {"MAX_EPOCH": 100},
     "gpu": true, "exclusive": false, "build": true, "timeout_s": 14400,
     "label": "campaign-1", "method_options": {"dynwalk": {"gpu": false, "exclusive": true}}}

or ``[{"method": ..., "dataset": ..., "params": {"SEED": 0}, "gpu": true, ...}, ...]``.
Every job goes through :class:`graflag.core.GraFlag`, the calls ``graflag run``,
``graflag evaluate`` and ``graflag verify`` make, with ``follow=False`` so that
several run at once; each finished job appends one JSON line to the records file.

The rules, carried over from the campaign driver that ran GraFlag's benchmark:

* **Names are checked before anything starts.** A method or dataset the share
  does not have stops the sweep at once, not one job later.
* **A pair outside the method's** ``SUPPORTED_DATASETS`` is recorded as skipped
  (``skip_reason: "unsupported"``): the runner would refuse it at startup.
* **Per-run limits count running time only.** ``timeout_s`` stops a run once it
  has been *running* that long; time queued for a GPU does not count.
* **A pair's first seed runs first.** When it runs out of time, GPU memory or host
  memory, the pair's other seeds are recorded as skipped: a method that cannot
  finish one seed in the limit will not finish five, and the memory a run needs
  depends on the graph, not the seed.
* **One build per image.** The first job of an image builds it; the image's other
  jobs start once that run's service exists, which Swarm creates only after the
  image is built and pushed.
* **Resume.** ``resume=True`` skips jobs the records file already holds an outcome
  for, and adopts runs an interrupted sweep left on the cluster (same method,
  dataset, device, tag and parameters, created since the sweep began) instead of
  launching them twice. It refuses to start if the share cannot be scanned.
* **Drain.** While ``<records>.drain`` exists, workers take no new job.

A failed job is recorded with its error and the sweep goes on: the point is to
know which runs work, not to stop at the first that does not.
"""

import fnmatch
import json
import queue
import re
import shlex
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional

from .errors import GraFlagError
from .models import SweepSummary

TERMINAL = ("completed", "failed", "stopped")
SKIP_REASONS = {"timeout": "first seed timed out",
                "gpu_memory": "first seed ran out of GPU memory",
                "host_memory": "first seed ran out of host memory",
                "unsupported": "outside the method's SUPPORTED_DATASETS"}
# Checked in this order: torch.OutOfMemoryError contains "MemoryError".
GPU_OOM = ("CUDA out of memory", "OutOfMemoryError", "CUBLAS_STATUS_ALLOC_FAILED")
HOST_OOM = ("DefaultCPUAllocator: can't allocate memory", "MemoryError", "std::bad_alloc")
#: A run whose runner was killed with its node counts as out of host memory when
#: its own memory samples reached this share of the node's RAM.
FULL_NODE = 0.9
STAMP = re.compile(r"\d{8}_\d{6}")
JOB_KEYS = {"method", "dataset", "params", "gpu", "exclusive", "build", "timeout_s",
            "label", "tag", "no_eval", "repeat"}
MATRIX_KEYS = {"methods", "datasets", "seeds", "params", "gpu", "exclusive", "build",
               "timeout_s", "label", "tag", "no_eval", "method_options"}


# --------------------------------------------------------------------------- jobs

def expand(spec) -> List[dict]:
    """A matrix (dict) or a job list (list) as a list of jobs; unknown keys are errors."""
    if isinstance(spec, list):
        jobs = []
        for job in spec:
            unknown = set(job) - JOB_KEYS
            if unknown or "method" not in job or "dataset" not in job:
                raise GraFlagError(f"sweep job {job!r}: needs method and dataset"
                                   + (f"; unknown keys {sorted(unknown)}" if unknown else ""))
            for i in range(int(job.get("repeat", 1))):
                jobs.append(dict({k: v for k, v in job.items() if k != "repeat"}, repeat_index=i))
        return jobs
    if not isinstance(spec, dict):
        raise GraFlagError("a sweep file holds a matrix (object) or a job list (array)")
    unknown = set(spec) - MATRIX_KEYS
    if unknown:
        raise GraFlagError(f"sweep matrix: unknown keys {sorted(unknown)}")
    if not spec.get("methods") or not spec.get("datasets"):
        raise GraFlagError("sweep matrix: methods and datasets are required")
    options = spec.get("method_options") or {}
    stray = set(options) - set(spec["methods"])
    if stray:
        raise GraFlagError(f"sweep matrix: method_options for methods not swept: {sorted(stray)}")
    seeds = spec.get("seeds")
    jobs = []
    for method in spec["methods"]:
        opts = options.get(method) or {}
        bad = set(opts) - (JOB_KEYS - {"method", "dataset", "repeat"})
        if bad:
            raise GraFlagError(f"sweep matrix: method_options[{method!r}]: unknown keys {sorted(bad)}")
        for dataset in spec["datasets"]:
            for seed in (seeds if seeds is not None else [None]):
                job = {"method": method, "dataset": dataset, "repeat_index": 0}
                for key in ("gpu", "exclusive", "build", "timeout_s", "label", "tag", "no_eval"):
                    if key in opts:
                        job[key] = opts[key]
                    elif key in spec:
                        job[key] = spec[key]
                params = dict(spec.get("params") or {}, **(opts.get("params") or {}))
                if seed is not None:
                    params["SEED"] = seed
                job["params"] = params
                jobs.append(job)
    return jobs


def pair_key(job: dict) -> tuple:
    """A job's identity without its seed: the seeds of one pair share it."""
    rest = {k: v for k, v in (job.get("params") or {}).items() if k != "SEED"}
    return (job["method"], job["dataset"], job.get("label", ""), json.dumps(rest, sort_keys=True))


def job_key(job: dict) -> tuple:
    """A job's full identity, as resume matches it against recorded rows."""
    return (job["method"], job["dataset"], job.get("label", ""),
            json.dumps(job.get("params") or {}, sort_keys=True), int(job.get("repeat_index", 0)))


def seed_of(job: dict) -> int:
    params = job.get("params") or {}
    return int(params["SEED"]) if "SEED" in params else int(job.get("repeat_index", 0))


def supports(patterns: str, dataset: str) -> bool:
    """SUPPORTED_DATASETS as graflag_runner reads it: fnmatch patterns, empty means any."""
    names = [p.strip() for p in (patterns or "").split(",") if p.strip()]
    if not names or names == ["Unknown"]:
        return True
    return any(fnmatch.fnmatch(dataset, p) for p in names)


def read_rows(out: Path) -> List[dict]:
    rows = []
    for line in (out.read_text().splitlines() if out.is_file() else []):
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


def recorded_keys(rows: List[dict]) -> set:
    """Jobs already holding an outcome (a terminal status, or skipped)."""
    return {job_key(r) for r in rows if r.get("skipped") or r.get("status") in TERMINAL}


# ------------------------------------------------------------- what a run ran out of

def memory_use(gf, name: str, node: str):
    """(peak MiB the runner sampled, the node's RAM in MiB), in one remote call."""
    csv = shlex.quote(f"{gf.config.remote_shared_dir}/experiments/{name}/resources.csv")
    # csv.writer ends lines with \r\n: strip the \r, or the last header field is "memory_mb\r".
    cmd = (f"awk -F, '{{sub(/\\r$/, \"\")}} NR==1{{for(i=1;i<=NF;i++) if($i==\"memory_mb\") c=i; next}} "
           f"c && $c+0>m{{m=$c+0}} END{{printf \"PEAK %.1f\\n\", m}}' {csv}; "
           f"echo NODE $(docker node inspect --format '{{{{.Description.Resources.MemoryBytes}}}}' "
           f"{shlex.quote(node)})")
    out = gf.ssh.execute(cmd).stdout or ""
    peak = re.search(r"^PEAK (\d+(?:\.\d+)?)$", out, re.M)
    total = re.search(r"^NODE (\d+)$", out, re.M)
    return (float(peak.group(1)) if peak else None,
            int(total.group(1)) / 2 ** 20 if total else None)


def resource_limit(gf, name: str) -> Optional[str]:
    """Whether a failed run ran out of memory: "gpu_memory", "host_memory" or None.

    The kernel's OOM killer ends a run with SIGKILL (exit 137) and leaves no
    traceback, so status.json is read first; a run stopped on purpose ends
    "stopped", not "failed". Otherwise the method's log names the allocator that
    gave up. A node can also thrash until Swarm shuts the task down, killing the
    runner with its method: status.json still says "running" and nothing is
    logged, so such a run counts as out of host memory when the runner's own
    samples reached FULL_NODE of its node's RAM.
    """
    try:
        status = json.loads(gf.ssh.read_file(gf.config.remote_shared_dir,
                                             f"experiments/{name}/status.json") or "{}")
    except ValueError:
        status = {}
    if "exit code 137" in str(status.get("error", "")):
        return "host_memory"
    text = "\n".join(gf.get_logs(name, tail=80) or [])
    if any(s in text for s in GPU_OOM):
        return "gpu_memory"
    if any(s in text for s in HOST_OOM):
        return "host_memory"
    if status.get("status") not in TERMINAL and status.get("node"):
        peak, total = memory_use(gf, name, status["node"])
        if peak and total and peak >= FULL_NODE * total:
            return "host_memory"
    return None


# ------------------------------------------------------------------- adoption scan

SCAN = r'''
import glob, json, os
root, since = @ROOT@, @SINCE@
for d in sorted(glob.glob(os.path.join(root, "experiments", "exp__*"))):
    name = os.path.basename(d)
    if name.rsplit("__", 1)[-1] < since:
        continue
    try:
        cfg = json.load(open(os.path.join(d, "service_config.json")))
    except Exception:
        continue
    try:
        st = json.load(open(os.path.join(d, "status.json")))
    except Exception:
        st = {}
    env = cfg.get("env_contents") or {}
    if not isinstance(env, dict):
        env = {}
    print(json.dumps({"name": name, "method": cfg.get("method_name"),
                      "dataset": cfg.get("dataset"), "gpu": cfg.get("gpu_required"),
                      "exclusive": cfg.get("exclusive"), "tag": cfg.get("tag"),
                      "status": st.get("status"), "status_ts": st.get("timestamp"),
                      "env": {k: v for k, v in env.items() if k.startswith("_")}}))
'''


def scan_experiments(gf, since: str) -> List[dict]:
    """Every experiment on the share named at or after `since`, in one remote call."""
    if not STAMP.fullmatch(since):
        raise GraFlagError(f"not an experiment timestamp: {since!r}")
    script = SCAN.replace("@ROOT@", json.dumps(gf.config.remote_shared_dir)).replace("@SINCE@", json.dumps(since))
    result = gf.ssh.execute(f"python3 - <<'GRAFLAG_SCAN'\n{script}\nGRAFLAG_SCAN")
    if result.returncode != 0:
        raise GraFlagError(f"scan exited {result.returncode}: {(result.stderr or '')[:300]}")
    found = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
    return [c for c in found if c["name"].rsplit("__", 1)[-1] >= since]


def match_adoptions(jobs: List[dict], candidates: List[dict], known: set) -> int:
    """Mark each pending job whose run is already on the cluster with job["_adopt"].

    A candidate matches when method, dataset, device, exclusivity, tag and every
    one of the job's parameters agree; the newest match wins, and each experiment
    is adopted by one job at most.
    """
    free = sorted((c for c in candidates if c["name"] not in known), key=lambda c: c["name"])
    used = set()
    for job in jobs:
        params = job.get("params") or {}
        for c in reversed(free):
            if c["name"] in used or (c["method"], c["dataset"]) != (job["method"], job["dataset"]):
                continue
            if bool(c.get("gpu")) != bool(job.get("gpu", True)):
                continue
            if bool(c.get("exclusive")) != bool(job.get("exclusive")):
                continue
            if (c.get("tag") or "latest") != job.get("tag", "latest"):
                continue
            if any(str((c.get("env") or {}).get("_" + k)) != str(v) for k, v in params.items()):
                continue
            job["_adopt"] = c
            used.add(c["name"])
            break
    return len(used)


def _epoch(ts):
    try:
        return datetime.fromisoformat(ts).timestamp()
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------------ watchers

class DeployWatch(threading.Thread):
    """Call `callback` once the run's Swarm service exists (its image is pushed).

    Polls with its own GraFlag instance; stops when `done` is set or after max_polls.
    """

    def __init__(self, make_gf, name: str, callback, poll_s: float = 30.0, max_polls: int = 20000):
        super().__init__(daemon=True)
        self.make_gf, self.name, self.callback = make_gf, name, callback
        self.poll_s, self.max_polls = min(poll_s, 15.0), max_polls
        self.done = threading.Event()

    def run(self):
        gf = None
        for _ in range(self.max_polls):
            try:
                gf = gf or self.make_gf()
                if gf.docker.service_exists(self.name):
                    self.callback()
                    return
            except Exception:
                gf = None
            if self.done.wait(self.poll_s):
                return


class Watchdog(threading.Thread):
    """Stop a run that has been running, not queued, for longer than limit_s.

    Polls with its own GraFlag instance, so it never shares a Docker connection
    with the worker blocked in run(); its poll count is capped, so it cannot
    outlive its job by more than a week even if `done` is never set.
    """

    def __init__(self, make_gf, name: str, limit_s: float, poll_s: float = 30.0,
                 running_since: float = None):
        super().__init__(daemon=True)
        self.make_gf, self.name, self.limit_s, self.poll_s = make_gf, name, limit_s, poll_s
        self.running_since = running_since   # an adopted run: when it began running
        self.done = threading.Event()
        self.fired = False
        self.error = None
        self.max_polls = int((limit_s + 7 * 24 * 3600) / poll_s) + 1

    def run(self):
        gf, started = None, None
        for _ in range(self.max_polls):
            if self.done.wait(self.poll_s):
                return
            try:
                gf = gf or self.make_gf()
                info = gf.get_experiment(self.name)
            except Exception:
                continue
            status = getattr(info, "status", None)
            if status in TERMINAL:
                return
            if status != "running":
                continue
            if started is None:
                ran = max(0.0, time.time() - self.running_since) if self.running_since else 0.0
                started = time.monotonic() - ran
            if time.monotonic() - started > self.limit_s:
                try:
                    gf.stop(self.name)
                    self.fired = True
                except Exception as exc:
                    self.error = f"{type(exc).__name__}: {exc}"
                return


# ----------------------------------------------------------------------- the sweep

class Sweep:
    """Run `jobs` with `workers` threads, appending one record per job to `out`.

    `make_gf` builds a fresh :class:`GraFlag` (one per worker and per watcher, so
    that no Docker connection is shared); `progress(event, **fields)` is told of
    each start, skip and finished job and prints nothing itself.
    """

    def __init__(self, make_gf: Callable, jobs: List[dict], out, workers: int = 1,
                 timeout_s: float = 0, resume: bool = False, since: str = None,
                 drain=None, poll_s: float = 30.0,
                 progress: Callable = None):
        if workers < 1:
            raise GraFlagError("a sweep needs at least one worker")
        if since and not STAMP.fullmatch(since):
            raise GraFlagError(f"--since {since!r} is not a YYYYmmdd_HHMMSS stamp")
        self.make_gf, self.jobs, self.out = make_gf, jobs, Path(out)
        self.workers, self.timeout_s, self.resume, self.since = workers, timeout_s, resume, since
        self.drain = Path(drain) if drain else self.out.with_name(self.out.name + ".drain")
        self.poll_s = poll_s
        self.progress = progress or (lambda event, **fields: None)
        self._lock = threading.Lock()
        self._name_lock = threading.Lock()
        self._last_name = None
        self.counts = {"run": 0, "completed": 0, "failed": 0, "skipped": 0, "adopted": 0}

    # -- helpers
    def _record(self, row: dict):
        with self._lock:
            with self.out.open("a") as fh:
                fh.write(json.dumps(row, sort_keys=True) + "\n")

    def _unique_name(self, gf, method: str, dataset: str) -> str:
        """A fresh experiment name; names carry a timestamp to the second."""
        with self._name_lock:
            while True:
                name = gf.make_experiment_name(method, dataset)
                if name != self._last_name:
                    self._last_name = name
                    return name
                time.sleep(0.3)

    def _skip_row(self, job, reason, worker=None):
        row = {"method": job["method"], "dataset": job["dataset"], "params": job.get("params") or {},
               "label": job.get("label", ""), "repeat_index": job.get("repeat_index", 0),
               "skipped": SKIP_REASONS[reason], "skip_reason": reason}
        if worker is not None:
            row["worker"] = worker
        return row

    # -- one job
    def run_job(self, gf, job: dict, build: bool, on_deployed=None) -> dict:
        row = {"method": job["method"], "dataset": job["dataset"],
               "params": job.get("params") or {}, "gpu": job.get("gpu", True),
               "build": build, "label": job.get("label", "")}
        if job.get("exclusive"):
            row["exclusive"] = True
        limit_s = float(job.get("timeout_s") or self.timeout_s or 0)
        if limit_s:
            row["timeout_s"] = limit_s
        t0 = time.time()
        adopt = job.get("_adopt")
        name = adopt["name"] if adopt else self._unique_name(gf, job["method"], job["dataset"])
        row["experiment"] = name
        if adopt:
            row["adopted"] = True
        dog, deployed = None, None
        if on_deployed is not None:
            if adopt:
                on_deployed()          # an adopted run's image exists already
            else:
                deployed = DeployWatch(self.make_gf, name, on_deployed, poll_s=self.poll_s)
                deployed.start()
        if limit_s:
            since = _epoch(adopt.get("status_ts")) if adopt and adopt.get("status") == "running" else None
            dog = Watchdog(self.make_gf, name, limit_s, poll_s=self.poll_s, running_since=since)
            dog.start()
        try:
            if adopt:
                status = self._wait_terminal(gf, name, limit_s)
                row["run_ok"] = status == "completed"
                if status != "completed":
                    row["run_error"] = f"adopted run ended {status}"
            else:
                gf.run(job["method"], job["dataset"], build=build, gpu=job.get("gpu", True),
                       method_params=row["params"] or None, exp_name=name, follow=False,
                       tag=job.get("tag", "latest"), exclusive=bool(job.get("exclusive")))
                row["run_ok"] = True
        except Exception as exc:  # recorded, not raised: see the module docstring
            row["run_ok"] = False
            row["run_error"] = f"{type(exc).__name__}: {exc}"
        finally:
            if deployed is not None:
                deployed.done.set()
            if dog is not None:
                dog.done.set()
                dog.join(timeout=5)
                row["timed_out"] = dog.fired
                if dog.error:
                    row["timeout_error"] = dog.error
        row["run_wall_s"] = round(time.time() - t0, 1)

        try:
            row["status"] = getattr(gf.get_experiment(name), "status", None)
        except Exception as exc:
            row["status_error"] = str(exc)
        # run() returns normally for a run that ended stopped, which is what the
        # watchdog's stop looks like from here: only a completed run is ok.
        if row.get("status") in TERMINAL and row["status"] != "completed":
            row["run_ok"] = False
            if row.get("timed_out"):
                row.setdefault("run_error", f"stopped at the {limit_s:.0f} s time limit")
        if row.get("status") == "failed":
            try:
                row["resource_limit"] = resource_limit(gf, name)
            except Exception as exc:
                row["resource_limit_error"] = f"{type(exc).__name__}: {exc}"

        if row["run_ok"] and row.get("status") == "completed" and not job.get("no_eval"):
            t1 = time.time()
            try:
                gf.evaluate(name, follow=False)
                row["eval_ok"] = True
            except Exception as exc:
                row["eval_ok"] = False
                row["eval_error"] = f"{type(exc).__name__}: {exc}"
            row["eval_wall_s"] = round(time.time() - t1, 1)
            try:
                report = gf.verify(name)
                row["verify"] = {"failed": report.failed, "warned": report.warned,
                                 "passed": report.passed, "findings": report.findings}
            except Exception as exc:
                row["verify_error"] = f"{type(exc).__name__}: {exc}"
        return row

    def _wait_terminal(self, gf, name: str, limit_s: float) -> str:
        """Wait for an adopted run to end; capped like the watchdog."""
        for _ in range(int((limit_s + 7 * 24 * 3600) / self.poll_s) + 1):
            try:
                status = getattr(gf.get_experiment(name), "status", None)
            except Exception:
                status = None
            if status in TERMINAL:
                return status
            time.sleep(self.poll_s)
        raise GraFlagError(f"{name} did not end within the wait cap")

    # -- the whole sweep
    def run(self) -> SweepSummary:
        gf0 = self.make_gf()
        methods = {m.name: m for m in gf0.list_methods()}
        datasets = {d.name for d in gf0.list_datasets()}
        unknown_m = sorted({j["method"] for j in self.jobs} - set(methods))
        unknown_d = sorted({j["dataset"] for j in self.jobs} - datasets)
        if unknown_m or unknown_d:
            raise GraFlagError("not on the share: "
                               + "; ".join(p for p in (f"methods {unknown_m}" if unknown_m else "",
                                                       f"datasets {unknown_d}" if unknown_d else "") if p))

        jobs = [dict(j) for j in self.jobs]
        lowest, size = {}, {}
        for job in jobs:
            pk = pair_key(job)
            lowest[pk] = min(lowest.get(pk, seed_of(job)), seed_of(job))
        for job in jobs:
            job["_first"] = seed_of(job) == lowest[pair_key(job)]
            size[pair_key(job)] = size.get(pair_key(job), 0) + 1
        jobs.sort(key=lambda j: not j["_first"])

        self.out.parent.mkdir(parents=True, exist_ok=True)
        rows = read_rows(self.out)
        done = recorded_keys(rows) if self.resume else set()
        if rows and not self.resume:
            raise GraFlagError(f"{self.out} already holds records: pass resume to continue it, "
                               "or name another file")
        limited: Dict[tuple, str] = {}
        already = sum(1 for j in jobs if job_key(j) in done)
        resumed_first = {pair_key(j) for j in jobs if j["_first"] and job_key(j) in done}
        jobs = [j for j in jobs if job_key(j) not in done]

        # Unsupported pairs never reach the cluster.
        runnable = []
        for job in jobs:
            if supports(methods[job["method"]].supported_data, job["dataset"]):
                runnable.append(job)
            else:
                self._record(self._skip_row(job, "unsupported"))
                self.counts["skipped"] += 1
                self.progress("skip", job=job, reason=SKIP_REASONS["unsupported"])
        jobs = runnable

        adopted = 0
        if self.resume:
            pending = {pair_key(j) for j in jobs}
            for row in rows:
                pk = pair_key(row)
                if pk not in pending or pk in limited or seed_of(row) != lowest.get(pk):
                    continue
                if row.get("timed_out"):
                    limited[pk] = "timeout"
                elif row.get("resource_limit"):
                    limited[pk] = row["resource_limit"]
                elif row.get("status") == "failed" and row.get("experiment"):
                    reason = resource_limit(gf0, row["experiment"])
                    if reason:
                        limited[pk] = reason
            known = {r.get("experiment") for r in rows if r.get("skipped") or r.get("status") in TERMINAL}
            stamps = [r["experiment"].rsplit("__", 1)[-1] for r in rows
                      if r.get("experiment") and STAMP.fullmatch(r["experiment"].rsplit("__", 1)[-1])]
            if self.since:
                stamps.append(self.since)
            if jobs and stamps:
                try:
                    candidates = scan_experiments(gf0, min(stamps))
                except Exception as exc:
                    raise GraFlagError(f"resume: cannot scan the share for runs to adopt "
                                       f"({type(exc).__name__}: {exc}); not starting, so that "
                                       f"no run is launched twice")
                adopted = match_adoptions(jobs, candidates, known)
                jobs.sort(key=lambda j: (not j.get("_adopt"), not j["_first"]))
        if self.resume:
            self.progress("resume", recorded=already, adopted=adopted)

        first_done = {pk: threading.Event() for pk, n in size.items() if n > 1}
        for pk in resumed_first:
            if pk in first_done:
                first_done[pk].set()
        builders, first = {}, {}       # image -> Event once built; image -> index of its builder
        for idx, job in enumerate(jobs):
            key = methods[job["method"]].image or job["method"]
            job["_image"] = key
            if job.get("build", False) and key not in first:
                first[key] = idx
                builders[key] = threading.Event()

        q = queue.Queue()
        for idx, job in enumerate(jobs):
            q.put((idx, job))

        def worker(n):
            gf = self.make_gf()
            while True:
                if self.drain.exists():
                    self.progress("drain", worker=n, path=str(self.drain))
                    return
                try:
                    idx, job = q.get_nowait()
                except queue.Empty:
                    return
                pk = pair_key(job)
                if not job["_first"] and pk in first_done:
                    if not first_done[pk].is_set():
                        q.put((idx, job))          # its first seed is still running
                        time.sleep(min(self.poll_s, 30.0))
                        continue
                    if pk in limited:
                        self._record(self._skip_row(job, limited[pk], worker=n))
                        with self._lock:
                            self.counts["skipped"] += 1
                        self.progress("skip", job=job, reason=SKIP_REASONS[limited[pk]])
                        continue
                key = job["_image"]
                build = first.get(key) == idx
                if key in builders and not build:
                    builders[key].wait()
                self.progress("start", worker=n, job=job, build=build)
                try:
                    row = self.run_job(gf, job, build, on_deployed=builders[key].set if build else None)
                except Exception:
                    row = {"method": job["method"], "dataset": job["dataset"],
                           "params": job.get("params") or {}, "label": job.get("label", ""),
                           "run_ok": False, "run_error": traceback.format_exc()}
                finally:
                    if build:
                        builders[key].set()
                if job["_first"]:
                    if row.get("timed_out"):
                        limited[pk] = "timeout"
                    elif row.get("resource_limit"):
                        limited[pk] = row["resource_limit"]
                if job["_first"] and pk in first_done:
                    first_done[pk].set()
                row["repeat_index"] = job.get("repeat_index", 0)
                row["worker"] = n
                self._record(row)
                with self._lock:
                    self.counts["run"] += 1
                    self.counts["adopted"] += bool(row.get("adopted"))
                    self.counts["completed" if row.get("status") == "completed" else "failed"] += 1
                self.progress("done", worker=n, row=row)

        threads = [threading.Thread(target=worker, args=(n,), daemon=True) for n in range(self.workers)]
        for t in threads:
            t.start()
            time.sleep(min(2.0, self.poll_s))
        for t in threads:
            t.join()
        return SweepSummary(records=str(self.out), jobs=len(self.jobs), already_recorded=already,
                            **self.counts)
