"""Strict physical TAR preflight before the general tarfile reader sees any headers."""
from __future__ import annotations

from typing import Any, Callable


def _parse_tar_octal(field: bytes, *, label: str) -> int:
    if field and field[0] & 0x80:
        raise ValueError(f"Backup bundle TAR {label} uses unsupported binary metadata.")
    stripped = field.rstrip(b"\0 ").lstrip(b" ")
    if not stripped:
        return 0
    if any(byte not in b"01234567" for byte in stripped):
        raise ValueError(f"Backup bundle TAR {label} is invalid.")
    return int(stripped, 8)


def _parse_pax(payload: bytes, allow_large_pax: bool) -> tuple[str | None, int | None]:
    attributes: dict[str, str] = {}
    cursor = 0
    while cursor < len(payload):
        separator = payload.find(b" ", cursor)
        if separator <= cursor:
            raise ValueError("Backup bundle TAR PAX metadata is malformed.")
        raw_length = payload[cursor:separator]
        if (
            not raw_length.isdigit()
            or len(raw_length) > 20
            or (len(raw_length) > 1 and raw_length.startswith(b"0"))
        ):
            raise ValueError("Backup bundle TAR PAX metadata is malformed.")
        record_length = int(raw_length)
        record_end = cursor + record_length
        if record_length <= separator - cursor + 2 or record_end > len(payload):
            raise ValueError("Backup bundle TAR PAX metadata is malformed.")
        record = payload[separator + 1 : record_end]
        if not record.endswith(b"\n") or b"=" not in record:
            raise ValueError("Backup bundle TAR PAX metadata is malformed.")
        raw_key, raw_value = record[:-1].split(b"=", 1)
        try:
            key = raw_key.decode("ascii")
            value = raw_value.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("Backup bundle TAR PAX metadata is not valid UTF-8.") from exc
        if key != "path" and not (allow_large_pax and key == "size"):
            raise ValueError(f"Backup bundle TAR PAX metadata key is unsupported: {key}")
        if key in attributes:
            raise ValueError("Backup bundle TAR PAX metadata contains a duplicate key.")
        attributes[key] = value
        cursor = record_end
    if not attributes:
        raise ValueError("Backup bundle TAR PAX metadata is empty.")
    size = attributes.get("size")
    # tarfile writes a local decimal size and a zero USTAR size field when
    # the payload no longer fits in the 11 octal digits. No other overrides.
    if size is not None and (not size.isascii() or not size.isdecimal() or
                             len(size) > 20 or size.startswith("0") or int(size) < 8**11):
        raise ValueError("Backup bundle TAR PAX size is invalid.")
    return attributes.get("path"), int(size) if size is not None else None


def preflight(
    tar_bytes: Any,
    *,
    member_limit: int, expanded_limit: int, allow_large_pax: bool,
    normalize_path: Callable[[str], str], member_count_limit: int, metadata_limit: int,
) -> list[str]:
    if not tar_bytes or len(tar_bytes) % 512:
        raise ValueError("Backup bundle TAR archive framing is invalid.")
    paths: list[str] = []
    expanded_total = 0
    metadata_total = 0
    physical_count = 0
    pending: tuple[str | None, int | None] | None = None
    cursor = 0
    while cursor + 512 <= len(tar_bytes):
        header = tar_bytes[cursor : cursor + 512]
        if header == b"\0" * 512:
            if cursor + 1024 > len(tar_bytes) or tar_bytes[cursor + 512 : cursor + 1024] != b"\0" * 512:
                raise ValueError("Backup bundle TAR archive trailer is truncated.")
            if any(tar_bytes[cursor + 1024 :]):
                raise ValueError("Backup bundle TAR archive has non-zero trailing data.")
            if pending is not None:
                raise ValueError("Backup bundle TAR PAX metadata has no following member.")
            if not paths:
                raise ValueError("Backup bundle TAR archive contains no members.")
            return paths

        if header[257:263] != b"ustar\0" or header[263:265] != b"00":
            raise ValueError("Backup bundle TAR archive is not strict USTAR format.")
        stored_checksum = _parse_tar_octal(header[148:156], label="checksum")
        checksum_header = bytearray(header)
        checksum_header[148:156] = b" " * 8
        if sum(checksum_header) != stored_checksum:
            raise ValueError("Backup bundle TAR archive checksum is invalid.")
        member_type = header[156:157]
        if member_type not in {b"0", b"\0", b"x"}:
            raise ValueError("Backup bundle TAR archive contains an unsupported member type.")

        member_size = _parse_tar_octal(header[124:136], label="member size")
        if pending is not None and pending[1] is not None:
            if member_type == b"x" or member_size != 0:
                raise ValueError("Backup bundle TAR PAX size conflicts with its member header.")
            member_size = pending[1]
        if member_size > member_limit:
            raise ValueError("Backup bundle archive member exceeds its expanded byte limit.")
        expanded_total += member_size
        if expanded_total > expanded_limit:
            raise ValueError("Backup bundle archive expanded data exceeds its byte limit.")

        physical_count += 1
        if physical_count > member_count_limit:
            raise ValueError("Backup bundle archive contains too many members.")

        padded_size = ((member_size + 511) // 512) * 512
        member_data_start = cursor + 512
        member_data_end = member_data_start + member_size
        next_cursor = member_data_start + padded_size
        if next_cursor > len(tar_bytes):
            raise ValueError("Backup bundle TAR member data is truncated.")

        if member_type == b"x":
            if pending is not None:
                raise ValueError("Backup bundle TAR archive has stacked PAX metadata.")
            metadata_total += member_size
            if metadata_total > metadata_limit:
                raise ValueError("Backup bundle TAR metadata exceeds its byte limit.")
            pending = _parse_pax(tar_bytes[member_data_start:member_data_end], allow_large_pax)
            cursor = next_cursor
            continue

        name_bytes = header[0:100].split(b"\0", 1)[0]
        prefix_bytes = header[345:500].split(b"\0", 1)[0]
        try:
            name = name_bytes.decode("utf-8")
            prefix = prefix_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("Backup bundle TAR member name is not valid UTF-8.") from exc
        archive_path = pending[0] if pending and pending[0] is not None else (f"{prefix}/{name}" if prefix else name)
        paths.append(normalize_path(archive_path))
        pending = None
        cursor = next_cursor
    raise ValueError("Backup bundle TAR archive is missing its trailer.")
