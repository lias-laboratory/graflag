"""MANAGER_LOCAL: a client running on the manager reaches it without ssh.

The campaign driver could only run on a workstation, because GraFlag reaches
the manager over ssh and running it on the manager would need a key
authorised for the manager itself. With MANAGER_LOCAL the same commands run
through the local login shell, copies are local rsyncs, the Docker SDK uses
the local socket and logs are followed with docker directly. Every test here
puts a fake ``ssh`` on PATH that records any call, and checks that none came.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from graflag import ssh as ssh_module  # noqa: E402
from graflag.ssh import SSHManager  # noqa: E402


class LocalTestCase(unittest.TestCase):
    """A temp dir as cwd, and an ssh on PATH that records that it ran."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        cwd = os.getcwd()
        os.chdir(self.tmp)
        self.addCleanup(os.chdir, cwd)
        bindir = self.tmp / "bin"
        bindir.mkdir()
        self.ssh_calls = self.tmp / "ssh-calls"
        fake = bindir / "ssh"
        fake.write_text(f'#!/bin/sh\necho "$@" >> "{self.ssh_calls}"\nexit 0\n')
        fake.chmod(0o755)
        old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{bindir}:{old_path}"
        self.addCleanup(os.environ.__setitem__, "PATH", old_path)
        self.local = SSHManager("10.0.0.1", local=True)

    def assertNoSsh(self):
        self.assertFalse(self.ssh_calls.exists(),
                         f"ssh was started: {self.ssh_calls.read_text() if self.ssh_calls.exists() else ''}")


class LocalExecute(LocalTestCase):
    def test_the_command_runs_here_without_ssh(self):
        self.local.execute("printf '%s' $((2 + 3)) > out")
        self.assertEqual((self.tmp / "out").read_text(), "5")
        self.assertNoSsh()

    def test_a_quoted_heredoc_stays_literal(self):
        result = self.local.execute("cat <<'EOF'\n$HOME $(echo expanded)\nEOF")
        self.assertEqual(result.stdout, "$HOME $(echo expanded)\n")

    def test_it_goes_through_the_login_shell(self):
        # sshd runs a command with the account's login shell; so does local mode.
        marker = self.tmp / "login-shell-ran"
        shell = self.tmp / "fake-login-shell"
        shell.write_text(f'#!/bin/sh\ntouch "{marker}"\nexec /bin/sh "$@"\n')
        shell.chmod(0o755)
        with mock.patch.object(ssh_module, "login_shell", return_value=str(shell)):
            self.assertEqual(self.local.execute("echo hi").stdout, "hi\n")
        self.assertTrue(marker.exists())

    def test_exit_255_is_the_command_s_not_an_unreachable_manager(self):
        # Over ssh, 255 is ssh's own failure; locally nothing stands between.
        self.assertEqual(self.local.execute("exit 255").returncode, 255)

    def test_stdin_is_not_inherited(self):
        code = ("from graflag.ssh import SSHManager\n"
                "print(repr(SSHManager('10.0.0.1', local=True).execute('cat').stdout))\n")
        out = subprocess.run([sys.executable, "-c", code], input=b"protocol bytes\n",
                             capture_output=True, timeout=30, check=True,
                             env=dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1])))
        self.assertEqual(out.stdout.decode().strip(), "''")


class LocalCopies(LocalTestCase):
    def setUp(self):
        super().setUp()
        if shutil.which("rsync") is None:
            self.skipTest("rsync is not installed")
        (self.tmp / "src").mkdir()
        (self.tmp / "src" / "a.txt").write_text("payload")

    def test_a_copy_to_the_manager_is_a_local_copy(self):
        self.local.copy_files(["src/"], str(self.tmp / "share" / "methods" / "m"))
        self.assertEqual((self.tmp / "share" / "methods" / "m" / "a.txt").read_text(), "payload")
        self.assertNoSsh()

    def test_a_copy_from_the_manager_is_a_local_copy(self):
        self.local.copy_files([str(self.tmp / "src")], str(self.tmp / "back"), from_remote=True)
        self.assertEqual((self.tmp / "back" / "src" / "a.txt").read_text(), "payload")
        self.assertNoSsh()

    def test_a_colon_in_a_relative_path_does_not_name_a_host(self):
        # rsync reads "with:colon/x" as host "with"; locally it is a path.
        self.local.copy_files(["src/"], "with:colon/x")
        self.assertEqual((self.tmp / "with:colon" / "x" / "a.txt").read_text(), "payload")
        self.assertNoSsh()


class LocalDocker(LocalTestCase):
    def manager(self):
        from graflag.docker_ops import DockerManager
        return DockerManager(self.local, config=None)

    def test_the_sdk_uses_the_local_socket_and_starts_no_tunnel(self):
        from graflag import docker_ops
        with mock.patch.object(docker_ops.docker, "DockerClient") as client, \
                mock.patch.object(docker_ops.subprocess, "Popen") as popen:
            self.assertIs(self.manager().client, client.return_value)
        self.assertEqual(client.call_args.kwargs["base_url"], "unix:///var/run/docker.sock")
        popen.assert_not_called()

    def test_a_socket_that_does_not_answer_is_an_error(self):
        from graflag import docker_ops
        with mock.patch.object(docker_ops.docker, "DockerClient") as client:
            client.return_value.ping.side_effect = ConnectionError("no daemon")
            with self.assertRaisesRegex(RuntimeError, "MANAGER_LOCAL"):
                self.manager().client

    def test_logs_are_followed_with_docker_itself(self):
        from graflag import docker_ops
        m = self.manager()
        with mock.patch.object(m, "service_exists", return_value=True), \
                mock.patch.object(docker_ops.subprocess, "Popen") as popen:
            popen.return_value.poll.return_value = 0        # the follower ended
            m.follow_service_logs("exp__a__b__c")
        self.assertEqual(popen.call_args.args[0], ["docker", "service", "logs", "-f", "exp__a__b__c"])


class Config(unittest.TestCase):
    def config(self, value):
        from graflag.config import GraflagConfig
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        f = d / "config.env"
        f.write_text("MANAGER_IP=10.0.0.1\n" + (f"MANAGER_LOCAL={value}\n" if value is not None else ""))
        return str(f)

    def local(self, value):
        from graflag.config import GraflagConfig
        return GraflagConfig(self.config(value)).manager_local

    def test_true_and_false_spellings(self):
        for v in ("true", "1", "yes", "TRUE"):
            self.assertTrue(self.local(v), v)
        for v in (None, "", "false", "0", "no"):
            self.assertFalse(self.local(v), v)

    def test_anything_else_is_an_error_not_a_guess(self):
        with self.assertRaises(ValueError):
            self.local("maybe")

    def test_the_client_refuses_it_and_passes_the_flag_on(self):
        from graflag.core import GraFlag
        from graflag.errors import GraFlagError
        with self.assertRaises(GraFlagError):
            GraFlag(config_file=self.config("maybe"), interactive=False)
        self.assertTrue(GraFlag(config_file=self.config("true"), interactive=False).ssh.local)
        self.assertFalse(GraFlag(config_file=self.config(None), interactive=False).ssh.local)


if __name__ == "__main__":
    unittest.main()
