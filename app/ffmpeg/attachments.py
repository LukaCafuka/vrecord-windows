"""Plan and validate Matroska capture-log attachments."""

from __future__ import annotations

import json
import mimetypes
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Sequence


@dataclass(frozen=True)
class AttachmentSpec:
    path: Path
    description: str
    mime_type: str = ""
    name: str | None = None

    @property
    def file_name(self) -> str:
        return self.name or self.path.name

    @property
    def resolved_mime_type(self) -> str:
        if self.mime_type:
            return self.mime_type
        guessed, _ = mimetypes.guess_type(self.file_name)
        return guessed or "application/octet-stream"


@dataclass(frozen=True)
class AttachmentInventoryItem:
    id: int
    file_name: str
    mime_type: str
    description: str = ""
    size: int = 0


@dataclass(frozen=True)
class AttachmentValidation:
    valid: bool
    errors: tuple[str, ...] = field(default_factory=tuple)
    items: tuple[AttachmentInventoryItem, ...] = field(default_factory=tuple)


def _validate_text(value: str, *, field_name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} cannot be empty")
    if any(ord(character) < 32 for character in value):
        raise ValueError(f"{field_name} cannot contain control characters")


def build_mkvpropedit_attachment_command(
    mkvpropedit_path: str | Path,
    master_path: str | Path,
    attachments: Sequence[AttachmentSpec],
) -> list[str]:
    """Build one argv-only command that adds all requested attachments."""
    if not attachments:
        raise ValueError("At least one attachment is required")
    command = [str(mkvpropedit_path), str(master_path)]
    for attachment in attachments:
        _validate_text(attachment.file_name, field_name="attachment name")
        _validate_text(attachment.description, field_name="attachment description")
        _validate_text(
            attachment.resolved_mime_type, field_name="attachment MIME type"
        )
        command.extend(
            [
                "--attachment-name",
                attachment.file_name,
                "--attachment-mime-type",
                attachment.resolved_mime_type,
                "--attachment-description",
                attachment.description,
                "--add-attachment",
                str(attachment.path),
            ]
        )
    return command


def build_mkvmerge_inventory_command(
    mkvmerge_path: str | Path,
    master_path: str | Path,
) -> list[str]:
    return [str(mkvmerge_path), "--identification-format", "json", "--identify", str(master_path)]


def parse_mkvmerge_inventory(text: str) -> tuple[AttachmentInventoryItem, ...]:
    """Parse the attachment inventory from ``mkvmerge -J`` JSON."""
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid mkvmerge JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("mkvmerge inventory must be a JSON object")
    attachments = payload.get("attachments", [])
    if not isinstance(attachments, list):
        raise ValueError("mkvmerge attachments must be a list")
    items: list[AttachmentInventoryItem] = []
    for item in attachments:
        if not isinstance(item, dict):
            raise ValueError("mkvmerge attachment entries must be objects")
        try:
            identifier = int(item.get("id", -1))
            size = int(item.get("size", 0))
        except (TypeError, ValueError) as exc:
            raise ValueError("Invalid attachment id or size") from exc
        items.append(
            AttachmentInventoryItem(
                id=identifier,
                file_name=str(item.get("file_name", "")),
                mime_type=str(item.get("content_type", "")),
                description=str(item.get("description", "")),
                size=size,
            )
        )
    return tuple(items)


def validate_attachment_inventory(
    items: Iterable[AttachmentInventoryItem],
    expected: Sequence[AttachmentSpec],
) -> AttachmentValidation:
    inventory = tuple(items)
    by_name: dict[str, list[AttachmentInventoryItem]] = {}
    for item in inventory:
        by_name.setdefault(item.file_name.casefold(), []).append(item)
    errors: list[str] = []
    for attachment in expected:
        matches = by_name.get(attachment.file_name.casefold(), [])
        if not matches:
            errors.append(f"Missing attachment: {attachment.file_name}")
            continue
        match = matches[-1]
        if match.mime_type.casefold() != attachment.resolved_mime_type.casefold():
            errors.append(
                f"Attachment {attachment.file_name} has MIME type "
                f"{match.mime_type!r}; expected {attachment.resolved_mime_type!r}"
            )
        if match.description != attachment.description:
            errors.append(
                f"Attachment {attachment.file_name} has an unexpected description"
            )
    return AttachmentValidation(not errors, tuple(errors), inventory)


def capture_log_attachments(
    input_log: str | Path,
    options_log: str | Path,
    *,
    qctools_xml: str | Path | None = None,
    qctools_report: str | Path | None = None,
) -> tuple[AttachmentSpec, ...]:
    """Return vrecord-compatible attachment descriptions and MIME types."""
    attachments = [
        AttachmentSpec(
            Path(options_log),
            "Capture options selected by user during vrecord process",
            "text/plain",
        ),
        AttachmentSpec(
            Path(input_log),
            "Full FFmpeg output from vrecord capture process",
            "text/plain",
        ),
    ]
    if qctools_xml is not None:
        attachments.append(
            AttachmentSpec(
                Path(qctools_xml),
                "QCTools report from vrecord capture process (zipped XML)",
                "application/gzip",
            )
        )
    if qctools_report is not None:
        attachments.append(
            AttachmentSpec(
                Path(qctools_report),
                "QCTools report from vrecord capture process (Matroska report)",
                "video/x-matroska",
            )
        )
    return tuple(attachments)
