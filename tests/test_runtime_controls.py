import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import cli, preview


def _recipe():
    return {
        "version": 1,
        "image": "python:3.12-slim",
        "argv": ["python3", "-I", "-m", "http.server", "8000"],
        "port": 8000,
        "health_path": "/",
        "checks": [
            {
                "id": "smoke",
                "category": "static",
                "description": "Check local page availability.",
                "argv": ["python3", "-I", "-c", "pass"],
            }
        ],
    }


class RuntimeControlTests(unittest.TestCase):
    def test_verify_and_serve_require_operator_recipe(self):
        with self.assertRaises(SystemExit):
            cli.build_parser().parse_args(
                ["serve", "--repo", ".", "--run", "a" * 32]
            )
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(
                [
                    "stage",
                    "verify",
                    "--repo",
                    ".",
                    "--run",
                    "a" * 32,
                    "--allow-model-data",
                ]
            )
        self.assertEqual(code, 1)
        self.assertIn("operation_failed", stderr.getvalue())
        self.assertEqual(
            cli.build_parser()
            .parse_args(
                [
                    "serve",
                    "--repo",
                    ".",
                    "--run",
                    "a" * 32,
                    "--recipe",
                    "recipe.json",
                    "--ttl-seconds",
                    "90",
                ]
            )
            .ttl_seconds,
            90,
        )

    def test_serve_ttl_is_bounded_and_expires_proxy(self):
        for invalid in ("0", "86401", "-1", "one"):
            with self.subTest(invalid=invalid), self.assertRaises(SystemExit):
                cli.build_parser().parse_args(
                    [
                        "serve",
                        "--repo",
                        ".",
                        "--run",
                        "a" * 32,
                        "--recipe",
                        "recipe.json",
                        "--ttl-seconds",
                        invalid,
                    ]
                )

        class LiveThread:
            @staticmethod
            def is_alive():
                return True

        deployment = preview.PreviewDeployment.__new__(preview.PreviewDeployment)
        deployment._proxy_thread = LiveThread()
        deployment.start_proxy = lambda _port: "http://127.0.0.1:45678/"
        deployment.stop_proxy = lambda: setattr(deployment, "stopped", True)
        with (
            patch("factory.preview.time.monotonic", side_effect=[0.0, 2.0]),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            url = deployment.serve(ttl_seconds=1)
        self.assertEqual(url, "http://127.0.0.1:45678/")
        self.assertTrue(deployment.stopped)

    def test_container_has_exact_run_and_expiry_labels(self):
        with tempfile.TemporaryDirectory() as temporary:
            deployment = preview.PreviewDeployment.__new__(preview.PreviewDeployment)
            deployment.snapshot = Path(temporary)
            deployment.holdout_snapshot = None
            deployment.recipe = preview.normalize_recipe(_recipe())
            deployment.image_id = "sha256:" + "a" * 64
            deployment.run_id = "b" * 32
            deployment.expires_at = 1_900_000_000
            deployment.container_name = f"dark-factory-preview-{deployment.run_id}-" + "c" * 32
            deployment.container_id = None
            deployment._start_attempted = False
            docker_result = {
                "stdout": "d" * 64,
                "timed_out": False,
                "returncode": 0,
            }
            with patch.object(deployment, "_docker", return_value=docker_result) as docker:
                deployment._start_container()
            args = docker.call_args.args
            self.assertIn("--label", args)
            self.assertIn(f"dark-factory.run_id={deployment.run_id}", args)
            self.assertIn(f"dark-factory.expires_at={deployment.expires_at}", args)

    def test_run_residue_uses_exact_owner_label_and_ignores_lookalikes(self):
        run_id = "a" * 32
        other_id = "a" * 31 + "b"
        output = (
            f"{'1' * 12} {run_id} 1900000000\n"
            f"{'2' * 12} {other_id} 1900000000\n"
        )
        with (
            patch("factory.preview._docker_environment", return_value={}),
            patch(
                "factory.preview._check_local_docker",
                return_value=("default", "unix:///tmp/docker.sock", {}),
            ),
            patch(
                "factory.preview._bounded_process",
                return_value={
                    "stdout": output,
                    "stdout_truncated": False,
                    "returncode": 0,
                    "timed_out": False,
                },
            ),
        ):
            residue = preview.run_residue(run_id)
        self.assertEqual(residue, {"status": "present", "active": 1, "expired": 0})


if __name__ == "__main__":
    unittest.main()
