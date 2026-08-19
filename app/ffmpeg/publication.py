"""Collision-safe publication of validated capture artifacts."""

from __future__ import annotations

import os
from pathlib import Path


class ArtifactPublicationError(OSError):
    """Raised when a staged artifact cannot be published safely."""


def publish_no_replace(source: Path, destination: Path) -> Path:
    """Publish *source* at *destination* without replacing an existing file.

    Windows ``os.rename`` is an atomic no-replace operation. POSIX rename
    replaces its destination, so use a hard link there and remove the staging
    name only after the link succeeds. Capture artifacts are staged beside
    their final names, keeping both operations on one volume.
    """

    source = Path(source)
    destination = Path(destination)
    if not source.is_file():
        raise ArtifactPublicationError(f"Staged artifact is missing: {source}")
    if destination.exists():
        raise FileExistsError(
            f"Artifact appeared after preflight; refusing to overwrite: {destination}"
        )
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        if os.name == "nt":
            os.rename(source, destination)
        else:
            os.link(source, destination)
            try:
                source.unlink()
            except OSError as exc:
                raise ArtifactPublicationError(
                    f"Published {destination}, but could not remove staging name "
                    f"{source}: {exc}"
                ) from exc
    except FileExistsError:
        raise
    except OSError as exc:
        raise ArtifactPublicationError(
            f"Could not publish {source} as {destination}: {exc}"
        ) from exc
    return destination
