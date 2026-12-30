"""Atomic single-file publication and call-local proof of a completed write."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path
from typing import Iterator


def _digest(path: Path) -> str:
    digest = sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass
class ExportCommit:
    page_id: str
    format_id: str
    target: Path
    digest: str = ""

    def verified(self) -> bool:
        """Existence alone never proves that this call published the file."""
        if not self.digest:
            return False
        try:
            return (not self.target.is_symlink() and self.target.is_file()
                    and _digest(self.target) == self.digest)
        except OSError:
            return False


_ACTIVE: ContextVar[ExportCommit | None] = ContextVar("export_commit", default=None)


@contextmanager
def observe_commit(page_id: str, format_id: str, target: Path) -> Iterator[ExportCommit]:
    receipt = ExportCommit(page_id, format_id, target.absolute())
    token = _ACTIVE.set(receipt)
    try:
        yield receipt
    finally:
        _ACTIVE.reset(token)


def publish_file(temporary: str, target: str, *, overwrite: bool,
                 page_id: str, format_id: str) -> None:
    """Publish a completed sibling file without a check-then-replace race."""
    active = _ACTIVE.get()
    match = (active is not None and active.page_id == page_id
             and active.format_id == format_id and active.target == Path(target).absolute())
    digest = _digest(Path(temporary)) if match else ""
    if overwrite:
        os.replace(temporary, target)
    elif os.name == "nt":
        # Windows rename fails if another writer created target first.
        os.rename(temporary, target)
    else:
        os.link(temporary, target)
    if match:
        active.digest = digest
    if not overwrite and os.name != "nt":
        os.unlink(temporary)
