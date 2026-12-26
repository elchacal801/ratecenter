"""Where the config, the warehouse, and the cache live on disk.

The project was published as `phonenum-osint` through 0.4.0. An operator who
synced under that name has a few hundred megabytes of warehouse and a config
file with keys in it, and a rename must not make either vanish. So the old
locations keep being used for as long as they are the only ones that exist;
moving the directory is all it takes to adopt the new name.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)

LEGACY_NAME = "phonenum-osint"
LEGACY_DB_ENV = "PHONENUM_OSINT_DB_PATH"
DB_ENV = "RATECENTER_DB_PATH"


def _prefer_new(new: Path, old: Path) -> Path:
    if not new.exists() and old.exists():
        logger.debug("Using %s from before the rename; move it to %s to adopt the new name", old, new)
        return old
    return new


def config_dir() -> Path:
    home = Path.home()
    return _prefer_new(home / ".ratecenter", home / f".{LEGACY_NAME}")


def cache_dir() -> Path:
    base = Path.home() / ".cache"
    return _prefer_new(base / "ratecenter", base / LEGACY_NAME)


def db_path_from_env() -> Path | None:
    """The warehouse path an environment variable names, new name first."""
    for name in (DB_ENV, LEGACY_DB_ENV):
        if value := os.environ.get(name):
            return Path(value).expanduser()
    return None
