"""`graflag run --exclusive`: one exclusive run per node, with or without a GPU.

    python3 -m unittest tests.test_exclusive -v

Swarm places a task only where its reservations fit, so a CPU reservation of
one NanoCPU more than half the largest node keeps two exclusive runs off one
node. These tests read what reaches ``services.create``, compute the packing
Swarm would do from that reservation, and check the replay path that records
the choice in ``service_config.json``.
"""
import json
import unittest
from argparse import Namespace
from types import SimpleNamespace
from unittest import mock

from graflag import cli
from graflag.docker_ops import DockerManager
from graflag.errors import GraFlagError

ENV = "METHOD_NAME=m\nCOMMAND=python3 x.py\n_GPU=0\n"
NANO = 10 ** 9


class RecordingSSH:
    def __init__(self):
        self.commands = []

    def execute(self, command, **_kwargs):
        self.commands.append(command)
        out = ENV if command.startswith("cat ") else ""
        return SimpleNamespace(returncode=0, stdout=out, stderr="")


def node(cpus, availability="active"):
    return SimpleNamespace(attrs={"Description": {"Resources": {"NanoCPUs": int(cpus * NANO)}},
                                  "Spec": {"Availability": availability}})


def manager(nodes):
    ssh = RecordingSSH()
    mgr = DockerManager(ssh, SimpleNamespace(remote_shared_dir="/shared", manager_ip="10.0.0.1"))
    mgr._client = mock.Mock()
    mgr._client.nodes.list.return_value = nodes
    mgr._client.services.create.return_value = SimpleNamespace(
        id="svc", name="svc", attrs={}, tasks=lambda: [])
    return mgr, ssh


def created(nodes, **kwargs):
    mgr, ssh = manager(nodes)
    mgr.create_service("exp__m__d__20260101_000000", "m", "d", **kwargs)
    return mgr._client.services.create.call_args.kwargs.get("resources"), ssh


def fits(node_cpus, reservation, count):
    """Whether Swarm could place `count` tasks reserving `reservation` on one node."""
    return count * reservation <= node_cpus * NANO


class Reservation(unittest.TestCase):
    def test_two_exclusive_runs_never_fit_on_one_node_and_one_fits_on_any(self):
        for cpus in ([20, 20, 20], [16, 20, 24], [8], [1, 1]):
            with self.subTest(cpus=cpus):
                want = manager([node(c) for c in cpus])[0].exclusive_cpu_reservation()
                for c in cpus:
                    self.assertTrue(fits(c, want, 1), f"one run must fit a {c}-CPU node")
                    self.assertFalse(fits(c, want, 2), f"two runs fit a {c}-CPU node")

    def test_a_cpu_only_exclusive_run_reserves_cpus_and_no_gpu(self):
        resources, _ = created([node(20)] * 3, gpu_required=False, exclusive=True)
        res = dict(resources)["Reservations"]
        self.assertEqual(res["NanoCPUs"], 10 * NANO + 1)
        self.assertNotIn("GenericResources", res)

    def test_a_gpu_exclusive_run_reserves_both(self):
        resources, _ = created([node(20)] * 3, gpu_required=True, exclusive=True)
        res = dict(resources)["Reservations"]
        self.assertEqual(res["NanoCPUs"], 10 * NANO + 1)
        self.assertEqual(res["GenericResources"][0]["DiscreteResourceSpec"]["Value"], 1)

    def test_without_exclusive_nothing_changes(self):
        resources, _ = created([node(20)] * 3, gpu_required=False)
        self.assertIsNone(resources)
        resources, _ = created([node(20)] * 3, gpu_required=True)
        self.assertNotIn("NanoCPUs", dict(resources)["Reservations"])

    def test_drained_nodes_do_not_count(self):
        mgr, _ = manager([node(20), node(4, availability="drain")])
        self.assertEqual(mgr.exclusive_cpu_reservation(), 10 * NANO + 1)

    def test_a_node_too_small_to_hold_one_is_an_error_before_anything_is_written(self):
        mgr, ssh = manager([node(32), node(8)])
        with self.assertRaisesRegex(GraFlagError, "smallest has 8"):
            mgr.create_service("exp__m__d__20260101_000000", "m", "d", exclusive=True)
        mgr._client.services.create.assert_not_called()
        self.assertFalse([c for c in ssh.commands if "service_config.json" in c],
                         "a config was written for a service that never ran")


class Recorded(unittest.TestCase):
    def recorded_config(self, exclusive):
        _, ssh = created([node(20)], gpu_required=False, exclusive=exclusive)
        written = next(c for c in ssh.commands if "service_config.json" in c)
        return json.loads(written.split("\n", 1)[1].rsplit("\nEOF", 1)[0])

    def test_the_choice_is_recorded(self):
        self.assertIs(self.recorded_config(True)["exclusive"], True)
        self.assertIs(self.recorded_config(False)["exclusive"], False)


class Replay(unittest.TestCase):
    def parse(self, config, **flags):
        args = Namespace(method=None, dataset=None, tag=None, gpu=None, exclusive=None,
                         params=None, from_config="cfg.json", build=False, force_rm=False)
        for k, v in flags.items():
            setattr(args, k, v)
        parser = mock.Mock()
        parser.error.side_effect = SystemExit
        with mock.patch.object(cli, "Path") as path, \
                mock.patch("builtins.open", mock.mock_open(read_data=json.dumps(config))):
            path.return_value.exists.return_value = True
            return cli._parse_run_args(args, parser)

    BASE = {"method_name": "m", "dataset": "d", "tag": "latest", "gpu_required": False,
            "env_contents": {}}

    def test_a_replay_keeps_the_recorded_choice(self):
        self.assertIs(self.parse(dict(self.BASE, exclusive=True))[5], True)
        self.assertIs(self.parse(dict(self.BASE, exclusive=False))[5], False)

    def test_a_config_from_before_the_flag_replays_without_it(self):
        self.assertIs(self.parse(dict(self.BASE))[5], False)

    def test_the_command_line_wins(self):
        self.assertIs(self.parse(dict(self.BASE, exclusive=True), exclusive=False)[5], False)
        self.assertIs(self.parse(dict(self.BASE), exclusive=True)[5], True)


class Flags(unittest.TestCase):
    def test_the_cli_passes_it_to_run(self):
        with mock.patch.object(cli, "GraFlag") as gf_cls, \
                mock.patch("sys.argv", ["graflag", "run", "-m", "m", "-d", "d", "--no-gpu",
                                        "--exclusive"]):
            try:
                cli.main()
            except SystemExit:
                pass
        kwargs = gf_cls.return_value.run.call_args.kwargs
        self.assertIs(kwargs["exclusive"], True)


if __name__ == "__main__":
    unittest.main()
