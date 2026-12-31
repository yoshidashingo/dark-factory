import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import runtime_auth


class RuntimeAuthorizationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        self.git_common = root / "git-common"
        self.git_common.mkdir()
        self.state = self.git_common / "dark-factory"
        self.key_dir = root / "operator-config"
        self.key = self.key_dir / "runtime-auth.key"

    def artifact(self):
        return {
            "branch": "factory/" + "a" * 32,
            "commit": "b" * 40,
            "revision": "c" * 40,
            "tree": "d" * 40,
            "snapshot_digest": "e" * 64,
            "recipe": {"version": 1, "image": "python:3.12-slim"},
            "recipe_digest": "f" * 64,
            "health": {"image_id": "sha256:" + "1" * 64},
        }

    def load_key(self, *, create=False):
        return runtime_auth.load_key(
            repo_root=self.repo,
            state_dir=self.state,
            key_path=self.key,
            create=create,
        )

    def test_the_new_auth_variable_wins_and_the_old_one_still_works(self):
        new, old = self.root_dir() / "new", self.root_dir() / "old"
        for environment, expected in (
            ({"FACTORY_AUTH_DIR": str(new), "DARK_FACTORY_AUTH_DIR": str(old)}, new),
            ({"DARK_FACTORY_AUTH_DIR": str(old)}, old),
        ):
            with self.subTest(expected=expected.name), mock.patch.dict("os.environ", environment, clear=True):
                self.assertEqual(runtime_auth.default_key_path(), expected / "runtime-auth.key")
        with mock.patch.dict("os.environ", {"FACTORY_AUTH_DIR": "", "DARK_FACTORY_AUTH_DIR": str(old)}):
            with self.assertRaisesRegex(runtime_auth.RuntimeAuthError, "not absolute"):
                runtime_auth.default_key_path()

    def test_the_default_key_stays_where_earlier_releases_wrote_it(self):
        with mock.patch.dict("os.environ", {"HOME": str(self.root_dir())}, clear=True):
            self.assertEqual(runtime_auth.default_key_path().parent.name, "dark-factory")

    @staticmethod
    def root_dir():
        return Path(tempfile.gettempdir()).resolve()

    def test_key_is_created_outside_repo_with_private_mode_and_stable_read(self):
        self.assertIsNone(self.load_key())
        key = self.load_key(create=True)
        self.assertEqual(len(key), 32)
        self.assertEqual(self.load_key(), key)
        self.assertEqual(stat.S_IMODE(self.key_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.key.stat().st_mode), 0o600)

    def test_key_is_refused_where_its_access_cannot_be_checked(self):
        with mock.patch.object(runtime_auth, "supported", return_value=False):
            with self.assertRaisesRegex(runtime_auth.RuntimeAuthError, "cannot be checked"):
                self.load_key(create=True)
        self.assertFalse(self.key_dir.exists())

    def test_key_path_inside_repository_or_git_state_is_rejected(self):
        for path in (
            self.repo / "runtime-auth.key",
            self.state / "runtime-auth.key",
            self.git_common / "runtime-auth.key",
        ):
            with self.subTest(path=path), self.assertRaises(runtime_auth.RuntimeAuthError):
                runtime_auth.load_key(
                    repo_root=self.repo,
                    state_dir=self.state,
                    key_path=path,
                    create=True,
                )

    def test_key_rejects_symlinks_broad_permissions_and_wrong_length(self):
        self.key_dir.mkdir(mode=0o700)
        target = self.key_dir / "other"
        target.write_bytes(b"x" * 32)
        self.key.symlink_to(target)
        with self.assertRaises(runtime_auth.RuntimeAuthError):
            self.load_key()
        self.key.unlink()
        self.key.write_bytes(b"x" * 32)
        self.key.chmod(0o644)
        with self.assertRaises(runtime_auth.RuntimeAuthError):
            self.load_key()
        self.key.chmod(0o600)
        self.key.write_bytes(b"short")
        self.key.chmod(0o600)
        with self.assertRaises(runtime_auth.RuntimeAuthError):
            self.load_key()

    def test_preview_mac_binds_run_repo_base_attempt_and_artifact(self):
        key = b"k" * 32
        run_id = "a" * 32
        repo_id = runtime_auth.repository_identity(self.repo, self.git_common)
        artifact = self.artifact()
        signed = runtime_auth.sign_preview_artifact(
            artifact,
            key=key,
            run_id=run_id,
            repo_id=repo_id,
            base_revision="c" * 40,
            attempt=2,
        )
        self.assertTrue(
            runtime_auth.verify_preview_artifact(
                signed,
                key=key,
                run_id=run_id,
                repo_id=repo_id,
                base_revision="c" * 40,
                attempt=2,
            )
        )
        for overrides in (
            {"run_id": "0" * 32},
            {"repo_id": "0" * 64},
            {"base_revision": "0" * 40},
            {"attempt": 3},
        ):
            with self.subTest(overrides=overrides):
                params = {
                    "run_id": run_id,
                    "repo_id": repo_id,
                    "base_revision": "c" * 40,
                    "attempt": 2,
                }
                params.update(overrides)
                self.assertFalse(runtime_auth.verify_preview_artifact(signed, key=key, **params))
        tampered = dict(signed)
        tampered["recipe_digest"] = "0" * 64
        self.assertFalse(
            runtime_auth.verify_preview_artifact(
                tampered,
                key=key,
                run_id=run_id,
                repo_id=repo_id,
                base_revision="c" * 40,
                attempt=2,
            )
        )


if __name__ == "__main__":
    unittest.main()
