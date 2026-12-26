"""Automatic database backups: listing, safe lookup and retention.

Files live in ``<database folder>/backups`` and are written by
``src.db.migrations.create_db_snapshot``. Pure stdlib (zero AI imports).
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

logger = logging.getLogger("lemon.backups")

BACKUP_DIR_NAME = "backups"
KEEP_NEWEST_PER_REASON = 10
KEEP_DAYS = 30

REASON_LABELS: dict[str, str] = {
    "pre_migration": "Before a Lemon update",
    "before_reset": "Before a reset",
    "before_erase": "Before erasing everything",
    "pre_restore": "Before restoring a backup",
    "before_recheck": "Before checking your bills again",
    "before_sample_refresh": "Before reloading the sample brand",
    "before_remove_sample": "Before removing sample entries",
}


class BackupFailedError(ValueError):
    """An automatic backup could not be written, so the change must not happen."""


@dataclass(frozen=True)
class AutoBackup:
    name: str
    path: Path
    reason: str
    created_at: datetime
    modified_at: datetime
    size_bytes: int

    @property
    def reason_label(self) -> str:
        return REASON_LABELS.get(self.reason, "Automatic backup")


def list_auto_backups(db_path: Path) -> list[AutoBackup]:
    """Return this database's automatic backups, newest first."""
    folder = db_path.parent / BACKUP_DIR_NAME
    if not folder.is_dir():
        return []
    pattern = re.compile(
        re.escape(db_path.stem)
        + r"\.(?P<reason>[A-Za-z0-9_-]+?)_v\d+_to_v\d+_(?P<ts>\d{8}T\d{6}Z)_[0-9a-f]{6}\.db"
    )
    found: list[tuple[datetime, int, AutoBackup]] = []
    with os.scandir(folder) as entries:
        for entry in entries:
            match = pattern.fullmatch(entry.name)
            if match is None or not entry.is_file(follow_symlinks=False):
                continue
            try:
                created = datetime.strptime(match["ts"], "%Y%m%dT%H%M%SZ").replace(
                    tzinfo=timezone.utc
                )
            except ValueError:
                continue
            stat = entry.stat(follow_symlinks=False)
            backup = AutoBackup(
                name=entry.name,
                path=Path(entry.path),
                reason=match["reason"],
                created_at=created,
                modified_at=datetime.fromtimestamp(stat.st_mtime_ns // 1_000_000_000, timezone.utc),
                size_bytes=stat.st_size,
            )
            found.append((created, stat.st_mtime_ns, backup))
    found.sort(key=lambda item: (item[0], item[1], item[2].name), reverse=True)
    return [backup for _, _, backup in found]


def find_auto_backup(db_path: Path, name: str) -> AutoBackup | None:
    """Look a backup up by exact file name, so a request can never point outside the folder."""
    return next((item for item in list_auto_backups(db_path) if item.name == name), None)


def prune_auto_backups(db_path: Path, *, now: datetime | None = None) -> list[str]:
    """Keep the newest 10 per reason and everything from the last 30 days; delete the rest."""
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=KEEP_DAYS)
    seen: dict[str, int] = {}
    removed: list[str] = []
    for backup in list_auto_backups(db_path):
        seen[backup.reason] = seen.get(backup.reason, 0) + 1
        if seen[backup.reason] <= KEEP_NEWEST_PER_REASON:
            continue
        if backup.created_at >= cutoff or backup.modified_at >= cutoff:
            continue
        try:
            backup.path.unlink()
        except OSError as exc:
            logger.warning("Could not remove old backup %s (%s)", backup.name, type(exc).__name__)
            continue
        removed.append(backup.name)
    return removed
