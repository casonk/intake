"""Where the drop inbox lives inside the intake folder (``receipt_dir``)."""

from __future__ import annotations

from pathlib import Path

from intake.media import iter_supported_receipt_files

INBOX_DIRNAME = "inbox"
# The inbox's old name, still watched so that saved upload locations on a phone keep working.
LEGACY_INBOX_DIRNAME = "intake"
INBOX_DIRNAMES = (INBOX_DIRNAME, LEGACY_INBOX_DIRNAME)
# Top-level folders that do not hold filed documents.
UNFILED_DIRNAMES = (*INBOX_DIRNAMES, "exhaust")


def inbox_dirs(root: Path) -> list[Path]:
    """The inbox folders that exist under *root*."""
    return [root / name for name in INBOX_DIRNAMES if (root / name).is_dir()]


def inbox_files(root: Path) -> list[Path]:
    """Supported files waiting in any inbox folder under *root*."""
    return [path for folder in inbox_dirs(root) for path in iter_supported_receipt_files(folder)]
