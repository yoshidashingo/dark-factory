"""Keyed authorization for replaying an approved preview artifact.

The key is stored in a per-user configuration directory, outside both the
target repository and its Git state.  The state database contains only a
versioned HMAC and artifact identities, never the key itself.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import stat
from pathlib import Path
from typing import Any


class RuntimeAuthError(ValueError):
    """Raised when a preview artifact cannot be authenticated safely."""


def supported() -> bool:
    """Tell whether this platform can prove that only the operator reads the key.

    Windows reports made-up POSIX modes and no owner. Skipping the check there
    would accept a key that other users can read, so previews stay unavailable.
    """
    return hasattr(os, "getuid")


_KEY_BYTES = 32
_AUTH_VERSION = 1


def _json_bytes(value: Any) -> bytes:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8", "strict")
    except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
        raise RuntimeAuthError("Preview authorization payload is invalid") from exc


def default_key_path() -> Path:
    """Return the current user's local configuration key path."""
    configured_dir = os.environ.get("FACTORY_AUTH_DIR")
    if configured_dir is None:  # the name before the rename
        configured_dir = os.environ.get("DARK_FACTORY_AUTH_DIR")
    if configured_dir is not None:
        base = Path(configured_dir)
        if not base.is_absolute():
            raise RuntimeAuthError("Runtime authorization directory is not absolute")
        return base / "runtime-auth.key"
    home = Path.home().resolve()
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local"))
        if not base.is_absolute():
            raise RuntimeAuthError("Runtime authorization directory is not absolute")
        return base / "dark-factory" / "runtime-auth.key"
    if os.sys.platform == "darwin":
        return home / ".config" / "dark-factory" / "runtime-auth.key"
    configured = os.environ.get("XDG_CONFIG_HOME")
    base = Path(configured) if configured else home / ".config"
    if not base.is_absolute():
        raise RuntimeAuthError("Runtime authorization directory is not absolute")
    return base / "dark-factory" / "runtime-auth.key"


def _outside(path: Path, protected: Path, label: str) -> None:
    try:
        path.relative_to(protected.resolve(strict=False))
    except ValueError:
        return
    raise RuntimeAuthError(f"Runtime authorization key must be outside {label}")


def _checked_path(
    key_path: Path | str | None,
    *,
    repo_root: Path,
    state_dir: Path,
    protected: tuple[Path | None, ...] = (),
) -> Path:
    path = default_key_path() if key_path is None else Path(key_path)
    if not path.is_absolute():
        raise RuntimeAuthError("Runtime authorization key path must be absolute")
    if path.name != "runtime-auth.key":
        raise RuntimeAuthError("Runtime authorization key filename is invalid")
    parent = path.parent.resolve(strict=False)
    resolved = parent / path.name
    _outside(resolved, repo_root, "the target repository")
    _outside(resolved, state_dir, "the run state directory")
    _outside(resolved, state_dir.parent, "the run state directory")
    for path_ in protected:
        if path_ is not None:
            _outside(resolved, path_, "the target repository and Git metadata")
    if path.exists() and path.is_symlink():
        raise RuntimeAuthError("Runtime authorization key must not be a symlink")
    return resolved


def load_key(
    *,
    repo_root: Path,
    state_dir: Path,
    key_path: Path | str | None = None,
    create: bool = False,
    protected: tuple[Path | None, ...] = (),
) -> bytes | None:
    """Load the per-user key, optionally creating it atomically for preview.

    Read-only status paths use ``create=False`` and report missing keys without
    changing local state. Existing keys with broad permissions, wrong type,
    wrong owner, or unexpected length fail closed.
    """
    if not supported():
        raise RuntimeAuthError("Runtime authorization key access cannot be checked on this platform")
    path = _checked_path(key_path, repo_root=repo_root, state_dir=state_dir, protected=protected)
    parent = path.parent
    if not parent.exists():
        if not create:
            return None
        try:
            parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError as exc:
            raise RuntimeAuthError("Runtime authorization directory could not be created") from exc
    if parent.is_symlink() or not parent.is_dir():
        raise RuntimeAuthError("Runtime authorization directory is invalid")
    try:
        mode = stat.S_IMODE(parent.stat().st_mode)
    except OSError as exc:
        raise RuntimeAuthError("Runtime authorization directory is unavailable") from exc
    if mode & 0o077:
        raise RuntimeAuthError("Runtime authorization directory permissions are too broad")

    flags = os.O_RDONLY
    flags |= getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_CLOEXEC", 0)
    try:
        descriptor = os.open(path, flags)
    except FileNotFoundError:
        if not create:
            return None
        create_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        create_flags |= getattr(os, "O_NOFOLLOW", 0)
        create_flags |= getattr(os, "O_CLOEXEC", 0)
        try:
            descriptor = os.open(path, create_flags, 0o600)
        except FileExistsError:
            return load_key(
                repo_root=repo_root,
                state_dir=state_dir,
                key_path=path,
                create=False,
                protected=protected,
            )
        except OSError as exc:
            raise RuntimeAuthError("Runtime authorization key could not be created") from exc
        try:
            key = secrets.token_bytes(_KEY_BYTES)
            stream = os.fdopen(descriptor, "wb", closefd=True)
            descriptor = -1
            with stream:
                stream.write(key)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(path, 0o600)
            return key
        except OSError as exc:
            if descriptor >= 0:
                os.close(descriptor)
            path.unlink(missing_ok=True)
            raise RuntimeAuthError("Runtime authorization key could not be saved") from exc
    except OSError as exc:
        raise RuntimeAuthError("Runtime authorization key could not be opened") from exc

    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise RuntimeAuthError("Runtime authorization key is not a regular file")
        if info.st_uid != os.getuid():
            raise RuntimeAuthError("Runtime authorization key has a different owner")
        if stat.S_IMODE(info.st_mode) & 0o077:
            raise RuntimeAuthError("Runtime authorization key permissions are too broad")
        stream = os.fdopen(descriptor, "rb", closefd=True)
        descriptor = -1
        with stream:
            key = stream.read(_KEY_BYTES + 1)
    except OSError as exc:
        if descriptor >= 0:
            os.close(descriptor)
        raise RuntimeAuthError("Runtime authorization key could not be read") from exc
    except RuntimeAuthError:
        if descriptor >= 0:
            os.close(descriptor)
        raise
    if len(key) != _KEY_BYTES:
        raise RuntimeAuthError("Runtime authorization key has an invalid length")
    return key


def repository_identity(repo_root: Path, git_common_dir: Path) -> str:
    """Hash local repository locations so the HMAC cannot be replayed elsewhere."""
    payload = {
        "root": str(repo_root.resolve(strict=True)),
        "git_common_dir": str(git_common_dir.resolve(strict=True)),
    }
    return hashlib.sha256(_json_bytes(payload)).hexdigest()


def _artifact_digest(artifact: dict[str, Any]) -> str:
    unsigned = {key: value for key, value in artifact.items() if key != "preview_auth"}
    return hashlib.sha256(_json_bytes(unsigned)).hexdigest()


def _payload(
    artifact: dict[str, Any],
    *,
    run_id: str,
    repo_id: str,
    base_revision: str,
    attempt: int,
) -> dict[str, Any]:
    health = artifact.get("health")
    image_id = health.get("image_id") if isinstance(health, dict) else None
    return {
        "version": _AUTH_VERSION,
        "run_id": run_id,
        "repo_id": repo_id,
        "base_revision": base_revision,
        "candidate_commit": artifact.get("commit"),
        "preview_attempt": attempt,
        "artifact_sha256": _artifact_digest(artifact),
        "recipe_sha256": artifact.get("recipe_digest"),
        "snapshot_sha256": artifact.get("snapshot_digest"),
        "image_id": image_id,
    }


def sign_preview_artifact(
    artifact: dict[str, Any],
    *,
    key: bytes,
    run_id: str,
    repo_id: str,
    base_revision: str,
    attempt: int,
) -> dict[str, Any]:
    """Return a copy bound to its immutable run/repo/base/candidate identities."""
    if not isinstance(artifact, dict) or "preview_auth" in artifact:
        raise RuntimeAuthError("Preview artifact cannot be authorized")
    if not isinstance(key, bytes) or len(key) != _KEY_BYTES:
        raise RuntimeAuthError("Runtime authorization key is invalid")
    payload = _payload(
        artifact,
        run_id=run_id,
        repo_id=repo_id,
        base_revision=base_revision,
        attempt=attempt,
    )
    mac = hmac.new(key, _json_bytes(payload), hashlib.sha256).hexdigest()
    result = dict(artifact)
    result["preview_auth"] = {"version": _AUTH_VERSION, "mac": mac}
    return result


def verify_preview_artifact(
    artifact: dict[str, Any],
    *,
    key: bytes,
    run_id: str,
    repo_id: str,
    base_revision: str,
    attempt: int,
) -> bool:
    """Verify a keyed preview identity without mutating any input."""
    if not isinstance(artifact, dict) or not isinstance(key, bytes) or len(key) != _KEY_BYTES:
        return False
    auth = artifact.get("preview_auth")
    if (
        not isinstance(auth, dict)
        or set(auth) != {"version", "mac"}
        or type(auth.get("version")) is not int
        or auth.get("version") != _AUTH_VERSION
        or not isinstance(auth.get("mac"), str)
        or len(auth["mac"]) != 64
        or any(char not in "0123456789abcdef" for char in auth["mac"])
    ):
        return False
    try:
        payload = _payload(
            artifact,
            run_id=run_id,
            repo_id=repo_id,
            base_revision=base_revision,
            attempt=attempt,
        )
        expected = hmac.new(key, _json_bytes(payload), hashlib.sha256).hexdigest()
    except RuntimeAuthError:
        return False
    return hmac.compare_digest(auth["mac"], expected)
