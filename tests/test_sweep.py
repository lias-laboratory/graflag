"""graflag sweep against a fake GraFlag: no cluster, no network.

Each rule in graflag/sweep.py's docstring has a test here: names checked
before anything starts, unsupported pairs skipped, time limits counting
running time only, the first-seed skip after a time limit or running out of
memory, one build per image with the image's other jobs released when its
service exists, resume (and adoption of a run still on the cluster), drain,
and evaluate/verify for completed runs only. Timings are fractions of a
second and every wait in the fake is capped.
"""

import itertools
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from graflag import sweep as sw
from graflag.errors import GraFlagError

POLL = 0.03


class Share:
    """The cluster as the fake sees it: experiments, and what each method does."""

    def __init__(self, behaviour, datasets=("d1", "d2")):
        self.behaviour = behaviour          # method -> {queued, running, final, error, logs, build_s, image, supported}
        self.datasets = list(datasets)
        self.exps = {}
        self.lock = threading.Lock()
        self.runs, self.stops, self.evals, self.verifies = [], [], [], []
        self.counter = itertools.count(1)
        self.service_seen = {}              # name -> monotonic time its service first existed
        self.ended = {}                     # name -> monotonic time its run ended


class FakeSSH:
    def __init__(self, share):
        self.share = share

    def read_file(self, shared, path):
        name = path.split("/")[1]
        with self.share.lock:
            e = self.share.exps.get(name)
        return json.dumps({"status": e["status"], "error": e.get("error")}) if e else ""

    def execute(self, cmd):
        assert "GRAFLAG_SCAN" in cmd and "@ROOT@" not in cmd, cmd[:120]
        with self.share.lock:
            lines = [json.dumps({"name": n, "method": e["method"], "dataset": e["dataset"], "gpu": e["gpu"],
                                 "exclusive": e["exclusive"], "tag": "latest", "status": e["status"],
                                 "status_ts": None, "env": {"_" + k: str(v) for k, v in e["params"].items()}})
                     for n, e in self.share.exps.items()]
        return SimpleNamespace(returncode=0, stdout="\n".join(lines) + "\n", stderr="")


class FakeDocker:
    def __init__(self, share):
        self.share = share

    def service_exists(self, name):
        with self.share.lock:
            e = self.share.exps.get(name)
            return bool(e) and e["status"] in ("queued", "running")


class FakeGraFlag:
    def __init__(self, share):
        self.share = share
        self.ssh, self.docker = FakeSSH(share), FakeDocker(share)
        self.config = SimpleNamespace(remote_shared_dir="/shared")

    def list_methods(self):
        return [SimpleNamespace(name=m, image=b.get("image", ""), supported_data=b.get("supported", ""))
                for m, b in self.share.behaviour.items()]

    def list_datasets(self):
        return [SimpleNamespace(name=d) for d in self.share.datasets]

    def make_experiment_name(self, m, d):
        return f"exp__{m}__{d}__20261210_{next(self.share.counter):06d}"

    def run(self, method, dataset, build=False, gpu=True, method_params=None, exp_name=None,
            follow=True, tag="latest", exclusive=False):
        b = self.share.behaviour[method]
        with self.share.lock:
            self.share.runs.append({"method": method, "dataset": dataset, "build": build,
                                    "params": dict(method_params or {}), "exclusive": exclusive})
        if build:
            time.sleep(b.get("build_s", 0))   # no service until the image is built and pushed
        with self.share.lock:
            self.share.exps[exp_name] = {"method": method, "dataset": dataset, "gpu": gpu,
                                         "exclusive": exclusive, "params": dict(method_params or {}),
                                         "status": "queued"}
            self.share.service_seen[exp_name] = time.monotonic()
        time.sleep(b.get("queued", 0))
        with self.share.lock:
            self.share.exps[exp_name]["status"] = "running"
        end = time.monotonic() + b.get("running", 0)
        for _ in range(10000):
            with self.share.lock:
                if self.share.exps[exp_name].get("stop"):
                    break
            if time.monotonic() >= end:
                break
            time.sleep(0.01)
        with self.share.lock:
            e = self.share.exps[exp_name]
            e["status"] = "stopped" if e.get("stop") else b.get("final", "completed")
            if e["status"] == "failed":
                e["error"] = b.get("error")
            self.share.ended[exp_name] = time.monotonic()
        return exp_name

    def stop(self, name):
        with self.share.lock:
            self.share.stops.append(name)
            self.share.exps[name]["stop"] = True

    def get_experiment(self, name):
        with self.share.lock:
            e = self.share.exps.get(name)
            return SimpleNamespace(status=e["status"]) if e else None

    def get_logs(self, name, tail=100):
        with self.share.lock:
            method = self.share.exps[name]["method"]
        return list(self.share.behaviour[method].get("logs", []))

    def evaluate(self, name, follow=True):
        with self.share.lock:
            self.share.evals.append(name)

    def verify(self, name):
        with self.share.lock:
            self.share.verifies.append(name)
        return SimpleNamespace(failed=0, warned=0, passed=4, findings=[])


def sweep(share, jobs, out, **kw):
    kw.setdefault("poll_s", POLL)
    return sw.Sweep(lambda: FakeGraFlag(share), jobs, out, **kw)


def rows(out):
    return [json.loads(l) for l in Path(out).read_text().splitlines()]


class Expand(unittest.TestCase):
    def test_a_matrix_is_methods_by_datasets_by_seeds_with_per_method_options(self):
        jobs = sw.expand({"methods": ["a", "b"], "datasets": ["d1", "d2"], "seeds": [0, 1],
                          "params": {"K": 1}, "gpu": True, "timeout_s": 60, "label": "L",
                          "method_options": {"b": {"gpu": False, "exclusive": True, "params": {"K": 2}}}})
        self.assertEqual(len(jobs), 8)
        b = [j for j in jobs if j["method"] == "b"][0]
        self.assertEqual((b["gpu"], b["exclusive"], b["params"], b["timeout_s"], b["label"]),
                         (False, True, {"K": 2, "SEED": 0}, 60, "L"))
        a = [j for j in jobs if j["method"] == "a"][0]
        self.assertEqual((a["gpu"], a["params"]), (True, {"K": 1, "SEED": 0}))
        self.assertNotIn("exclusive", a)

    def test_unknown_keys_and_missing_names_are_refused(self):
        for spec in ({"methods": ["a"], "datasets": ["d"], "seed": [0]},
                     {"methods": ["a"]},
                     {"methods": ["a"], "datasets": ["d"], "method_options": {"z": {}}},
                     {"methods": ["a"], "datasets": ["d"], "method_options": {"a": {"gpus": 1}}},
                     [{"method": "a"}], [{"method": "a", "dataset": "d", "seeds": [1]}], "a"):
            with self.subTest(spec=spec), self.assertRaises(GraFlagError):
                sw.expand(spec)

    def test_a_job_list_keeps_its_jobs_and_repeats(self):
        jobs = sw.expand([{"method": "a", "dataset": "d", "params": {"SEED": 3}, "repeat": 2}])
        self.assertEqual([(j["params"], j["repeat_index"]) for j in jobs], [({"SEED": 3}, 0), ({"SEED": 3}, 1)])

    def test_supported_datasets_are_fnmatch_patterns(self):
        self.assertTrue(sw.supports("", "x"))
        self.assertTrue(sw.supports("Unknown", "x"))
        self.assertTrue(sw.supports("gady_*, snap_uci_*", "snap_uci_inj10"))
        self.assertFalse(sw.supports("gady_*,snap_uci_*", "snap_digg_inj10"))


class Runs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name) / "runs.jsonl"

    def tearDown(self):
        self.tmp.cleanup()

    def test_names_the_share_lacks_stop_the_sweep_before_any_run(self):
        share = Share({"fast": {"running": 0.05}})
        for job in ({"method": "nope", "dataset": "d1"}, {"method": "fast", "dataset": "nowhere"}):
            with self.subTest(job=job), self.assertRaisesRegex(GraFlagError, "not on the share"):
                sweep(share, [dict(job, params={"SEED": 0})], self.out).run()
        self.assertEqual(share.runs, [])

    def test_a_pair_outside_supported_datasets_is_recorded_skipped_not_run(self):
        share = Share({"fast": {"running": 0.05, "supported": "d1"}})
        summary = sweep(share, sw.expand({"methods": ["fast"], "datasets": ["d1", "d2"], "seeds": [0]}),
                        self.out).run()
        self.assertEqual([r["dataset"] for r in share.runs], ["d1"])
        skipped = [r for r in rows(self.out) if r.get("skipped")]
        self.assertEqual([(r["dataset"], r["skip_reason"]) for r in skipped], [("d2", "unsupported")])
        self.assertEqual((summary.run, summary.completed, summary.skipped), (1, 1, 1))

    def test_completed_runs_are_evaluated_and_verified_failed_ones_are_not(self):
        share = Share({"fast": {"running": 0.05}, "broken": {"running": 0.05, "final": "failed", "error": "boom"}})
        sweep(share, sw.expand({"methods": ["fast", "broken"], "datasets": ["d1"], "seeds": [0]}),
              self.out, workers=2).run()
        by = {r["method"]: r for r in rows(self.out)}
        self.assertEqual(by["fast"]["verify"]["failed"], 0)
        self.assertNotIn("verify", by["broken"])
        self.assertEqual(share.evals, [by["fast"]["experiment"]])
        self.assertFalse(by["broken"]["run_ok"])
        self.assertIsNone(by["broken"]["resource_limit"])

    def test_the_time_limit_counts_running_time_only(self):
        # "queued" waits 0.5 s for its GPU and runs 0.1 s: under a 0.3 s limit it completes.
        share = Share({"queued": {"queued": 0.5, "running": 0.1}, "slow": {"running": 5.0}})
        sweep(share, sw.expand({"methods": ["queued", "slow"], "datasets": ["d1"], "seeds": [0]}),
              self.out, workers=2, timeout_s=0.3).run()
        by = {r["method"]: r for r in rows(self.out)}
        self.assertEqual((by["queued"]["status"], by["queued"]["timed_out"]), ("completed", False))
        self.assertEqual((by["slow"]["status"], by["slow"]["timed_out"]), ("stopped", True))
        self.assertIn("time limit", by["slow"]["run_error"])
        self.assertEqual(share.stops, [by["slow"]["experiment"]])

    def test_a_first_seed_out_of_time_or_memory_skips_the_pairs_other_seeds(self):
        share = Share({"slow": {"running": 5.0},
                       "oomgpu": {"running": 0.02, "final": "failed", "error": "exit code 1",
                                  "logs": ["torch.OutOfMemoryError: CUDA out of memory."]},
                       "oomhost": {"running": 0.02, "final": "failed",
                                   "error": "RuntimeError: Method execution failed with exit code 137"},
                       "fast": {"running": 0.02}})
        sweep(share, sw.expand({"methods": ["slow", "oomgpu", "oomhost", "fast"], "datasets": ["d1"],
                                "seeds": [0, 1, 2]}), self.out, workers=3, timeout_s=0.2).run()
        launched = {(r["method"], r["params"]["SEED"]) for r in share.runs}
        self.assertEqual(launched, {("slow", 0), ("oomgpu", 0), ("oomhost", 0), ("fast", 0), ("fast", 1), ("fast", 2)})
        reasons = {(r["method"], r["params"]["SEED"]): r["skip_reason"] for r in rows(self.out) if r.get("skipped")}
        self.assertEqual(reasons, {("slow", 1): "timeout", ("slow", 2): "timeout",
                                   ("oomgpu", 1): "gpu_memory", ("oomgpu", 2): "gpu_memory",
                                   ("oomhost", 1): "host_memory", ("oomhost", 2): "host_memory"})

    def test_an_images_other_jobs_start_once_its_service_exists_not_when_its_run_ends(self):
        # Two methods share one image; the first job builds it and then runs for 1.5 s.
        share = Share({"m1": {"build_s": 0.3, "running": 1.5, "image": "base"},
                       "m2": {"running": 0.05, "image": "base"}})
        sweep(share, sw.expand({"methods": ["m1", "m2"], "datasets": ["d1"], "seeds": [0], "build": True}),
              self.out, workers=2).run()
        self.assertEqual([(r["method"], r["build"]) for r in share.runs], [("m1", True), ("m2", False)])
        by = {r["method"]: r["experiment"] for r in rows(self.out)}
        self.assertLess(share.service_seen[by["m2"]], share.ended[by["m1"]])
        self.assertGreaterEqual(share.service_seen[by["m2"]], share.service_seen[by["m1"]])

    def test_records_are_never_appended_to_without_resume(self):
        self.out.write_text(json.dumps({"method": "fast", "dataset": "d1", "status": "completed"}) + "\n")
        with self.assertRaisesRegex(GraFlagError, "already holds records"):
            sweep(Share({"fast": {"running": 0.02}}), [{"method": "fast", "dataset": "d1"}], self.out).run()

    def test_resume_skips_what_is_recorded_and_adopts_a_run_still_going(self):
        share = Share({"fast": {"running": 0.02}})
        jobs = sw.expand({"methods": ["fast"], "datasets": ["d1"], "seeds": [0, 1, 2]})
        # Seed 0 finished and was recorded; seed 1 was launched by a driver that then died.
        self.out.write_text(json.dumps({"method": "fast", "dataset": "d1", "label": "", "params": {"SEED": 0},
                                        "repeat_index": 0, "status": "completed",
                                        "experiment": "exp__fast__d1__20261210_000001"}) + "\n")
        share.exps["exp__fast__d1__20261210_000002"] = {"method": "fast", "dataset": "d1", "gpu": True,
                                                        "exclusive": False, "params": {"SEED": 1},
                                                        "status": "completed"}
        summary = sweep(share, jobs, self.out, resume=True).run()
        self.assertEqual([r["params"]["SEED"] for r in share.runs], [2])
        new = rows(self.out)[1:]
        self.assertEqual(sorted((r["params"]["SEED"], bool(r.get("adopted"))) for r in new), [(1, True), (2, False)])
        self.assertEqual((summary.already_recorded, summary.adopted, summary.run), (1, 1, 2))

    def test_a_drain_file_stops_new_jobs(self):
        share = Share({"fast": {"running": 0.02}})
        Path(str(self.out) + ".drain").write_text("")
        summary = sweep(share, sw.expand({"methods": ["fast"], "datasets": ["d1"], "seeds": [0, 1]}),
                        self.out).run()
        self.assertEqual((share.runs, summary.run), ([], 0))

    def test_exclusive_reaches_run(self):
        share = Share({"cpu": {"running": 0.02}})
        sweep(share, sw.expand({"methods": ["cpu"], "datasets": ["d1"], "seeds": [0], "gpu": False,
                                "exclusive": True}), self.out).run()
        self.assertEqual(share.runs[0]["exclusive"], True)
        self.assertTrue(rows(self.out)[0]["exclusive"])


if __name__ == "__main__":
    unittest.main()
