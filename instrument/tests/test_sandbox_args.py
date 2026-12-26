import pathlib
import unittest

from instrument.harness.sandbox import build_docker_args


class SandboxArgumentTests(unittest.TestCase):
    def test_docker_run_attaches_stdin_with_dash_i(self):
        args = build_docker_args(
            workdir=pathlib.Path("/work"),
            tools_dir=pathlib.Path("/tools"),
            argv=["python3", "solution.py"],
            docker="docker",
            image="phase02-sandbox:local",
            name="phase02-test",
            timeout=15,
        )
        self.assertEqual(args[:3], ["docker", "run", "--rm"])
        self.assertIn("-i", args)
        self.assertIn("--network", args)
        self.assertEqual(args[args.index("--network") + 1], "none")
        self.assertIn("--read-only", args)
        self.assertIn("--cap-drop", args)
        self.assertIn("no-new-privileges", args)
        self.assertEqual(args[-3:], ["phase02-sandbox:local", "python3", "solution.py"])
        self.assertFalse(any("OPENROUTER" in a or "BLOOD_HIDDEN" in a for a in args))

    def test_docker_run_does_not_mount_host_workspace_or_secrets(self):
        args = build_docker_args(
            workdir=pathlib.Path("/tmp/w"),
            tools_dir=pathlib.Path("/tmp/t"),
            argv=["./solution"],
            docker="docker",
            image="phase02-sandbox:local",
            name="phase02-test",
            timeout=15,
        )
        mounts = [a for a in args if a.startswith("type=bind")]
        self.assertEqual(len(mounts), 2)
        self.assertIn("dst=/work", mounts[0])
        self.assertIn("dst=/tools,readonly", mounts[1])


if __name__ == "__main__":
    unittest.main()
