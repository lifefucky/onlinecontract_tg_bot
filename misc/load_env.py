"""Load the project ``.env`` once. Variables already set in the process stay as they are.

The root ``.env`` is the only source: a legacy ``docs/research/.env`` is no longer read.
"""

from os import environ

from dotenv import load_dotenv

from misc.paths import project_root

_loaded = False
_dotenv_keys: frozenset[str] = frozenset()


def load_project_env() -> None:
    global _loaded, _dotenv_keys
    if _loaded:
        return
    _loaded = True
    root = project_root()
    inherited = set(environ)
    load_dotenv(root / ".env", override=False)
    _dotenv_keys = frozenset(environ.keys() - inherited)


def env_source(key: str) -> str:
    load_project_env()
    if key not in environ:
        return "missing"
    return "dotenv" if key in _dotenv_keys else "process"
