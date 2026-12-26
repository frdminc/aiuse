"""Paths and declarations for aiuse-managed SecretSpec values.

The manifest is user configuration, not package data: an installed CLI must
not depend on a source checkout being present.  Its companion ``.env`` is
managed by SecretSpec and remains outside version control.
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Mapping
from pathlib import Path

from aiuse.config import default_config_dir

_MANIFEST_NAME = "secretspec.toml"
_MANIFEST_CONTENT = """[project]
name = \"aiuse\"
revision = \"1.0\"

# Declarations only — SecretSpec stores values in its configured provider.
# https://secretspec.dev

[profiles.default]
OPENCODE_ZEN_COOKIE = { description = \"OpenCode console-session Cookie header for direct Zen balance collection; the Zen API key alone cannot read this balance.\", required = false }
OPENROUTER_MANAGEMENT_KEY = { description = \"OpenRouter management key for fetching account-level prepaid credit balances.\", required = false }
DEEPSEEK_API_KEY = { description = \"DeepSeek API key for the read-only prepaid balance endpoint (GET /user/balance); costs no tokens.\", required = false }
RFAB_API_KEY = { description = \"Reality Fabricator (rfab.ai) API key for the prepaid token balance endpoint (GET /api/tokens/balance, X-API-Key).\", required = false }
MUSE_COOKIE = { description = \"Meta Model API (dev.meta.ai) Cookie header for Muse free-credit balance via GraphQL; refresh with aiuse credential refresh muse --from chrome.\", required = false }
MUSE_API_KEY = { description = \"Optional Muse / Meta Model API Bearer key (same as muse login providers.meta.api_key).\", required = false }
ANTHROPIC_ADMIN_KEY = { description = \"Anthropic Admin API key (sk-ant-admin...) for `aiuse refresh-credits omp`, read through sudo-secretspec run only; reads the org cost report.\", required = false }
OPENAI_ADMIN_KEY = { description = \"OpenAI organization Admin API key for aiuse refresh-credits pi; injected through sudo-secretspec run only; reads organization costs, not a prepaid balance.\", required = false }
"""

# Keys that older manifests may lack; ensure_manifest appends any missing lines.
_OPTIONAL_SECRET_LINES = {
    "OPENROUTER_MANAGEMENT_KEY": (
        'OPENROUTER_MANAGEMENT_KEY = { description = "OpenRouter management key for fetching '
        'account-level prepaid credit balances.", required = false }\n'
    ),
    "DEEPSEEK_API_KEY": (
        'DEEPSEEK_API_KEY = { description = "DeepSeek API key for the read-only prepaid balance endpoint '
        '(GET /user/balance); costs no tokens.", required = false }\n'
    ),
    "RFAB_API_KEY": (
        'RFAB_API_KEY = { description = "Reality Fabricator (rfab.ai) API key for the prepaid token balance endpoint '
        '(GET /api/tokens/balance, X-API-Key).", required = false }\n'
    ),
    "MUSE_COOKIE": (
        'MUSE_COOKIE = { description = "Meta Model API (dev.meta.ai) Cookie header for Muse '
        'free-credit balance via GraphQL; refresh with aiuse credential refresh muse --from chrome.", '
        "required = false }\n"
    ),
    "MUSE_API_KEY": (
        'MUSE_API_KEY = { description = "Optional Muse / Meta Model API Bearer key '
        '(same as muse login providers.meta.api_key).", required = false }\n'
    ),
    "ANTHROPIC_ADMIN_KEY": (
        'ANTHROPIC_ADMIN_KEY = { description = "Anthropic Admin API key (sk-ant-admin...) for '
        '`aiuse refresh-credits claude-api`, read through sudo-secretspec run only; reads the org cost report.", '
        "required = false }\n"
    ),
    "OPENAI_ADMIN_KEY": (
        'OPENAI_ADMIN_KEY = { description = "OpenAI organization Admin API key for aiuse refresh-credits openai-api; '
        'injected through sudo-secretspec run only; reads organization costs, not a prepaid balance.", '
        "required = false }\n"
    ),
}


def default_manifest_path() -> Path:
    """Return the standard per-user manifest path for installed aiuse."""
    return default_config_dir() / _MANIFEST_NAME


def _safe_is_file(path: Path) -> bool:
    """Return whether *path* is a regular file, treating path errors as absent."""
    try:
        return path.is_file()
    except (OSError, ValueError):
        return False


def _atomic_write_0600(path: Path, content: str) -> None:
    """Atomically replace *path* with *content* using mode 0600."""
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    fd_owned = True
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd_owned = False
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        if fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def resolve_manifest_path(environ: Mapping[str, str] | None = None) -> Path:
    """Respect an explicit path, then prefer user config over a source checkout."""
    env = os.environ if environ is None else environ
    if explicit := str(env.get("SECRETSPEC_FILE") or "").strip():
        path = Path(explicit)
        try:
            return path.expanduser()
        except RuntimeError:
            return path
    user_path = default_manifest_path()
    if _safe_is_file(user_path):
        return user_path
    # Keeps existing source-checkout users working while directing new installs
    # to the durable XDG location above. This path does not exist in a wheel.
    source_path = Path(__file__).resolve().parents[2] / _MANIFEST_NAME
    return source_path if _safe_is_file(source_path) else user_path


def ensure_manifest(path: Path) -> None:
    """Create or upgrade an aiuse declaration manifest without removing keys."""
    if path.is_symlink():
        raise OSError(f"SecretSpec manifest path must not be a symlink: {path}")
    if path.exists():
        if not path.is_file():
            raise OSError(f"SecretSpec manifest path is not a file: {path}")
        text = path.read_text(encoding="utf-8")
        missing = [line for name, line in _OPTIONAL_SECRET_LINES.items() if name not in text]
        if missing:
            addition = "".join(missing)
            if not text.endswith("\n"):
                addition = "\n" + addition
            _atomic_write_0600(path, text + addition)
        return
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        return
    fd_owned = True
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd_owned = False
            handle.write(_MANIFEST_CONTENT)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        if fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
