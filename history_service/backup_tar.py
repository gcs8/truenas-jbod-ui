"""Strict physical TAR preflight, deterministic streaming write, and streaming read."""
from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
import gzip
import os
from pathlib import Path
import stat
import tarfile
from typing import Any, BinaryIO, Callable, Sequence

_ZERO_BLOCK = b"\0" * 512
_DRAIN_CHUNK_BYTES = 64 * 1024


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


def _parse_header_block(
    header: bytes,
    *,
    pending: tuple[str | None, int | None] | None,
    member_limit: int,
    expanded_limit: int,
    expanded_total: int,
    physical_count: int,
    member_count_limit: int,
) -> tuple[bytes, int, int, int]:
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
    next_expanded_total = expanded_total + member_size
    if next_expanded_total > expanded_limit:
        raise ValueError("Backup bundle archive expanded data exceeds its byte limit.")

    next_physical_count = physical_count + 1
    if next_physical_count > member_count_limit:
        raise ValueError("Backup bundle archive contains too many members.")
    return member_type, member_size, next_expanded_total, next_physical_count


def _decode_header_path(
    header: bytes,
    *,
    pending: tuple[str | None, int | None] | None,
    normalize_path: Callable[[str], str],
) -> str:
    name_bytes = header[0:100].split(b"\0", 1)[0]
    prefix_bytes = header[345:500].split(b"\0", 1)[0]
    try:
        name = name_bytes.decode("utf-8")
        prefix = prefix_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("Backup bundle TAR member name is not valid UTF-8.") from exc
    archive_path = pending[0] if pending and pending[0] is not None else (f"{prefix}/{name}" if prefix else name)
    return normalize_path(archive_path)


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
        if header == _ZERO_BLOCK:
            if cursor + 1024 > len(tar_bytes) or tar_bytes[cursor + 512 : cursor + 1024] != _ZERO_BLOCK:
                raise ValueError("Backup bundle TAR archive trailer is truncated.")
            if any(tar_bytes[cursor + 1024 :]):
                raise ValueError("Backup bundle TAR archive has non-zero trailing data.")
            if pending is not None:
                raise ValueError("Backup bundle TAR PAX metadata has no following member.")
            if not paths:
                raise ValueError("Backup bundle TAR archive contains no members.")
            return paths

        member_type, member_size, expanded_total, physical_count = _parse_header_block(
            header,
            pending=pending,
            member_limit=member_limit,
            expanded_limit=expanded_limit,
            expanded_total=expanded_total,
            physical_count=physical_count,
            member_count_limit=member_count_limit,
        )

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

        paths.append(_decode_header_path(header, pending=pending, normalize_path=normalize_path))
        pending = None
        cursor = next_cursor
    raise ValueError("Backup bundle TAR archive is missing its trailer.")


def deterministic_tar_info(archive_path: str, size: int) -> tarfile.TarInfo:
    """Create a deterministic regular-file TarInfo (zeroed timestamps and ownership)."""
    info = tarfile.TarInfo(name=archive_path)
    info.size = size
    info.mode = 0o644
    info.mtime = 0
    info.uid = 0
    info.gid = 0
    info.uname = ""
    info.gname = ""
    info.type = tarfile.REGTYPE
    return info


@dataclass(frozen=True, slots=True)
class PlannedTarEntry:
    info: tarfile.TarInfo
    header: bytes
    content: bytes | None
    file_path: Path | None
    offset: int
    data_start: int
    data_end: int
    next_offset: int


class PlannedTarArchive:
    """Exact precomputed TAR layout readable by ``preflight()`` without staging a .tar file."""

    __slots__ = ("entries", "_offsets", "body_end", "trailer_len", "tar_size")

    def __init__(
        self,
        entries: tuple[PlannedTarEntry, ...],
        *,
        body_end: int,
        trailer_len: int,
    ) -> None:
        self.entries = entries
        self._offsets = tuple(entry.offset for entry in entries)
        self.body_end = body_end
        self.trailer_len = trailer_len
        self.tar_size = body_end + trailer_len

    def __len__(self) -> int:
        return self.tar_size

    def __bool__(self) -> bool:
        return self.tar_size > 0

    def __getitem__(self, key: slice) -> bytes:
        if not isinstance(key, slice) or key.step not in (None, 1):
            raise TypeError("PlannedTarArchive only supports contiguous slices.")
        start, stop, _ = key.indices(self.tar_size)
        if stop <= start:
            return b""
        if start >= self.body_end:
            return b"\0" * (stop - start)
        index = bisect_right(self._offsets, start) - 1
        if index < 0:
            raise IndexError("PlannedTarArchive slice precedes first entry.")
        entry = self.entries[index]
        if stop <= entry.data_start:
            local_start = start - entry.offset
            local_stop = stop - entry.offset
            return entry.header[local_start:local_stop]
        raise ValueError("PlannedTarArchive preflight must only inspect TAR headers and trailer.")


def plan_tar_archive(
    members: Sequence[tuple[str, bytes | None, Path | None]],
) -> PlannedTarArchive:
    """Build a deterministic TAR layout with exact byte size before writing any payload."""
    entries: list[PlannedTarEntry] = []
    offset = 0
    for archive_path, content, file_path in members:
        if file_path is not None:
            metadata = file_path.stat(follow_symlinks=False)
            if not stat.S_ISREG(metadata.st_mode):
                raise ValueError("Backup bundle archive source must be a regular file.")
            size = metadata.st_size
            entry_content: bytes | None = None
        else:
            entry_content = content or b""
            size = len(entry_content)
        info = deterministic_tar_info(archive_path, size)
        header = info.tobuf(
            format=tarfile.DEFAULT_FORMAT,
            encoding=tarfile.ENCODING,
            errors="surrogateescape",
        )
        data_start = offset + len(header)
        data_end = data_start + size
        padded_size = ((size + tarfile.BLOCKSIZE - 1) // tarfile.BLOCKSIZE) * tarfile.BLOCKSIZE
        next_offset = data_start + padded_size
        entries.append(
            PlannedTarEntry(
                info=info,
                header=header,
                content=entry_content,
                file_path=file_path,
                offset=offset,
                data_start=data_start,
                data_end=data_end,
                next_offset=next_offset,
            )
        )
        offset = next_offset

    trailer_len = tarfile.BLOCKSIZE * 2
    remainder = (offset + trailer_len) % tarfile.RECORDSIZE
    if remainder:
        trailer_len += tarfile.RECORDSIZE - remainder
    return PlannedTarArchive(tuple(entries), body_end=offset, trailer_len=trailer_len)


def stream_planned_tar(
    plan: PlannedTarArchive,
    destination: BinaryIO,
    *,
    chunk_size: int,
) -> int:
    """Write a ``PlannedTarArchive`` byte-for-byte directly into ``destination``."""
    written = 0
    open_flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    for entry in plan.entries:
        destination.write(entry.header)
        written += len(entry.header)
        expected_size = entry.info.size
        if entry.file_path is None:
            payload = entry.content or b""
            if len(payload) != expected_size:
                raise ValueError("Backup bundle member changed while writing archive.")
            if payload:
                destination.write(payload)
                written += len(payload)
        else:
            descriptor = os.open(entry.file_path, open_flags)
            try:
                opened = os.fstat(descriptor)
                if not stat.S_ISREG(opened.st_mode) or opened.st_size != expected_size:
                    raise ValueError("Backup bundle member changed while writing archive.")
                with os.fdopen(descriptor, "rb", closefd=False) as source:
                    copied = 0
                    while chunk := source.read(chunk_size):
                        copied += len(chunk)
                        if copied > expected_size:
                            raise ValueError("Backup bundle member changed while writing archive.")
                        destination.write(chunk)
                        written += len(chunk)
                    if copied != expected_size:
                        raise ValueError("Backup bundle member changed while writing archive.")
            finally:
                os.close(descriptor)
        padding = (-expected_size) % tarfile.BLOCKSIZE
        if padding:
            destination.write(b"\0" * padding)
            written += padding

    destination.write(b"\0" * plan.trailer_len)
    written += plan.trailer_len
    if written != plan.tar_size:
        raise ValueError("Backup bundle TAR stream size did not match its plan.")
    return written


class StreamingTarReader:
    """Single-pass strict USTAR/PAX TAR reader over a sequential byte stream."""

    def __init__(
        self,
        stream: Any,
        *,
        member_limit: int,
        expanded_limit: int,
        allow_large_pax: bool,
        normalize_path: Callable[[str], str],
        member_count_limit: int,
        metadata_limit: int,
    ) -> None:
        self._stream = stream
        self._member_limit = member_limit
        self._expanded_limit = expanded_limit
        self._allow_large_pax = allow_large_pax
        self._normalize_path = normalize_path
        self._member_count_limit = member_count_limit
        self._metadata_limit = metadata_limit
        self.bytes_read = 0
        self.paths: list[str] = []
        self._expanded_total = 0
        self._metadata_total = 0
        self._physical_count = 0
        self._pending: tuple[str | None, int | None] | None = None
        self._finished = False

    def _read_some(self, limit: int) -> bytes:
        chunk = self._stream.read(limit)
        if chunk:
            self.bytes_read += len(chunk)
        return chunk

    def _read_exact(self, size: int, *, truncated_message: str) -> bytes:
        if size == 0:
            return b""
        chunks: list[bytes] = []
        remaining = size
        while remaining:
            chunk = self._read_some(remaining)
            if not chunk:
                raise ValueError(truncated_message)
            chunks.append(chunk)
            remaining -= len(chunk)
        return chunks[0] if len(chunks) == 1 else b"".join(chunks)

    def _skip_padding(self, member_size: int) -> None:
        padding = (-member_size) % tarfile.BLOCKSIZE
        if padding:
            self._read_exact(padding, truncated_message="Backup bundle TAR member data is truncated.")

    def next_member(self) -> tuple[str, int] | None:
        if self._finished:
            return None
        while True:
            first = self._read_some(512)
            if not first:
                raise ValueError("Backup bundle TAR archive is missing its trailer.")
            if len(first) < 512:
                rest = self._read_exact(
                    512 - len(first),
                    truncated_message="Backup bundle TAR archive framing is invalid.",
                )
                header = first + rest
            else:
                header = first

            if header == _ZERO_BLOCK:
                second = self._read_exact(
                    512,
                    truncated_message="Backup bundle TAR archive trailer is truncated.",
                )
                if second != _ZERO_BLOCK:
                    raise ValueError("Backup bundle TAR archive trailer is truncated.")
                while trailing := self._read_some(_DRAIN_CHUNK_BYTES):
                    if any(trailing):
                        raise ValueError("Backup bundle TAR archive has non-zero trailing data.")
                if self.bytes_read % 512:
                    raise ValueError("Backup bundle TAR archive framing is invalid.")
                if self._pending is not None:
                    raise ValueError("Backup bundle TAR PAX metadata has no following member.")
                if not self.paths:
                    raise ValueError("Backup bundle TAR archive contains no members.")
                self._finished = True
                return None

            member_type, member_size, self._expanded_total, self._physical_count = _parse_header_block(
                header,
                pending=self._pending,
                member_limit=self._member_limit,
                expanded_limit=self._expanded_limit,
                expanded_total=self._expanded_total,
                physical_count=self._physical_count,
                member_count_limit=self._member_count_limit,
            )

            if member_type == b"x":
                if self._pending is not None:
                    raise ValueError("Backup bundle TAR archive has stacked PAX metadata.")
                self._metadata_total += member_size
                if self._metadata_total > self._metadata_limit:
                    raise ValueError("Backup bundle TAR metadata exceeds its byte limit.")
                payload = self._read_exact(
                    member_size,
                    truncated_message="Backup bundle TAR member data is truncated.",
                )
                self._skip_padding(member_size)
                self._pending = _parse_pax(payload, self._allow_large_pax)
                continue

            archive_path = _decode_header_path(
                header,
                pending=self._pending,
                normalize_path=self._normalize_path,
            )
            self._pending = None
            self.paths.append(archive_path)
            return archive_path, member_size

    def read_member_bytes(self, size: int, *, limit: int) -> bytes:
        if size > limit:
            raise ValueError("Backup bundle manifest exceeds its size limit.")
        data = self._read_exact(
            size,
            truncated_message="Backup bundle TAR member data is truncated.",
        )
        self._skip_padding(size)
        return data

    def extract_member_to_file(
        self,
        size: int,
        target_path: Path,
        *,
        chunk_size: int,
    ) -> Path:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(target_path, flags, 0o600)
        try:
            with os.fdopen(descriptor, "wb") as output:
                remaining = size
                while remaining:
                    chunk = self._read_some(min(chunk_size, remaining))
                    if not chunk:
                        raise ValueError("Backup bundle TAR member data is truncated.")
                    output.write(chunk)
                    remaining -= len(chunk)
                output.flush()
                os.fsync(output.fileno())
            self._skip_padding(size)
        except BaseException:
            target_path.unlink(missing_ok=True)
            raise
        return target_path


class BoundedZstdStream:
    """Single-frame, ratio- and size-bounded sequential zstd decompression stream."""

    def __init__(
        self,
        source: BinaryIO,
        *,
        decompressor: Any,
        output_limit: int,
        expanded_limit: int,
        input_chunk_bytes: int,
        zstd_error: type[BaseException],
    ) -> None:
        self._source = source
        self._decompressor = decompressor
        self._output_limit = output_limit
        self._expanded_limit = expanded_limit
        self._input_chunk_bytes = input_chunk_bytes
        self._zstd_error = zstd_error
        self._buffer = bytearray()
        self._pos = 0
        self._eof = False
        self.total_out = 0

    def _append_checked(self, chunk: bytes) -> None:
        if not chunk:
            return
        next_total = self.total_out + len(chunk)
        if next_total > self._output_limit:
            if self._output_limit < self._expanded_limit:
                raise ValueError("Backup bundle archive compression ratio exceeds its limit.")
            raise ValueError("Backup bundle archive expanded data exceeds its byte limit.")
        self.total_out = next_total
        self._buffer.extend(chunk)

    def _fill(self, target_bytes: int) -> None:
        while (len(self._buffer) - self._pos) < target_bytes and not self._eof:
            compressed = self._source.read(self._input_chunk_bytes)
            if not compressed:
                raise ValueError("Backup bundle tar.zst archive is corrupted.")
            try:
                chunk = self._decompressor.decompress(compressed)
            except self._zstd_error as exc:
                raise ValueError("Backup bundle tar.zst archive is corrupted.") from exc
            self._append_checked(chunk)
            if self._decompressor.eof:
                if self._decompressor.unused_data or self._source.read(1):
                    raise ValueError(
                        "Backup bundle tar.zst archive contains concatenated zstd data."
                    )
                try:
                    flushed = self._decompressor.flush()
                except self._zstd_error as exc:
                    raise ValueError("Backup bundle tar.zst archive is corrupted.") from exc
                self._append_checked(flushed)
                self._eof = True

    def read(self, size: int) -> bytes:
        if size <= 0:
            return b""
        available = len(self._buffer) - self._pos
        if available < size and not self._eof:
            if self._pos > 0:
                if available:
                    del self._buffer[: self._pos]
                else:
                    self._buffer.clear()
                self._pos = 0
            self._fill(size)
        available = len(self._buffer) - self._pos
        if available <= 0:
            return b""
        take = min(size, available)
        start = self._pos
        self._pos += take
        out = bytes(self._buffer[start : self._pos])
        if self._pos == len(self._buffer):
            self._buffer.clear()
            self._pos = 0
        return out


def stream_extract_manifest_first_tar(
    stream: Any,
    *,
    expected_tar_size: int,
    extract_dir: Path,
    max_manifest_bytes: int,
    member_count_limit: int,
    metadata_limit: int,
    chunk_size: int,
    normalize_path: Callable[[str], str],
    safe_child_path: Callable[[Path, Path, str], Path],
    admit_manifest: Callable[[bytes, int], tuple[dict[str, Any], dict[str, tuple[str, int]]]],
    finalize_listing: Callable[[list[str], list[dict[str, str]], dict[str, Any]], None],
) -> tuple[dict[str, Any], dict[str, Path]] | None:
    """Stream-extract a manifest-first TAR without staging a temporary .tar file."""
    if expected_tar_size <= 0 or expected_tar_size % 512:
        raise ValueError("Backup bundle TAR archive framing is invalid.")
    tar_reader = StreamingTarReader(
        stream,
        member_limit=expected_tar_size,
        expanded_limit=expected_tar_size,
        allow_large_pax=True,
        normalize_path=normalize_path,
        member_count_limit=member_count_limit,
        metadata_limit=metadata_limit,
    )
    first = tar_reader.next_member()
    if first is None:
        raise ValueError("Backup bundle TAR archive contains no members.")
    first_path, first_size = first
    if first_path != "manifest.json":
        return None
    manifest_bytes = tar_reader.read_member_bytes(first_size, limit=max_manifest_bytes)
    manifest, expected_by_path = admit_manifest(manifest_bytes, first_size)
    extracted: dict[str, Path] = {}
    seen_paths: set[str] = {"manifest.json"}
    listed_members: list[dict[str, str]] = [
        {"Path": "manifest.json", "Size": str(first_size)}
    ]
    while (item := tar_reader.next_member()) is not None:
        member_path, member_size = item
        if member_path in seen_paths:
            raise ValueError(
                f"Backup bundle contains duplicate physical archive member {member_path!r}."
            )
        seen_paths.add(member_path)
        expected = expected_by_path.get(member_path)
        if expected is None:
            raise ValueError(
                "Backup bundle archive contains a member not declared in its manifest."
            )
        member_key, expected_size = expected
        if member_size != expected_size:
            raise ValueError(
                f"Backup bundle archive member {member_path!r} size does not match manifest."
            )
        target_path = safe_child_path(extract_dir, Path(member_path), member_path)
        extracted[member_key] = tar_reader.extract_member_to_file(
            member_size,
            target_path,
            chunk_size=chunk_size,
        )
        listed_members.append({"Path": member_path, "Size": str(member_size)})
    if getattr(stream, "total_out", expected_tar_size) != expected_tar_size or tar_reader.bytes_read != expected_tar_size:
        raise ValueError("Backup bundle TAR size does not match its zstd frame.")
    finalize_listing(tar_reader.paths, listed_members, manifest)
    return manifest, extracted


def write_compressed_tar_atomically(
    plan: PlannedTarArchive,
    output_path: Path,
    *,
    packaging: str,
    chunk_size: int,
    zstd_module: Any = None,
    stream_encrypted: bool = False,
    passphrase: str | None = None,
    sealer_factory: Callable[[BinaryIO, str], Any] | None = None,
    zstd_stream_level: int = 3,
    zstd_stream_threads: int = 2,
    validate_stream_ratio: Callable[[int, int], None] | None = None,
) -> int:
    """Stream a validated ``PlannedTarArchive`` straight to a compressed file and publish atomically."""
    tmp_output = output_path.with_name(f".{output_path.name}.tmp")
    out_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(tmp_output, out_flags, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as output:
            if packaging == "tar.gz":
                with gzip.GzipFile(fileobj=output, mode="wb", compresslevel=9, mtime=0) as compressed:
                    stream_planned_tar(plan, compressed, chunk_size=chunk_size)
            elif stream_encrypted:
                assert zstd_module is not None and passphrase and sealer_factory is not None
                sealer = sealer_factory(output, passphrase)
                compressor = zstd_module.ZstdCompressor(
                    level=zstd_stream_level,
                    threads=zstd_stream_threads,
                    write_content_size=True,
                )
                compressed = compressor.stream_writer(sealer, size=plan.tar_size, closefd=False)
                stream_planned_tar(plan, compressed, chunk_size=chunk_size)
                compressed.close()
                if validate_stream_ratio is not None:
                    validate_stream_ratio(sealer.bytes_in, plan.tar_size)
                sealer.close()
            else:
                assert zstd_module is not None
                compressed = zstd_module.ZstdCompressor(level=9).stream_writer(
                    output, size=plan.tar_size, closefd=False
                )
                stream_planned_tar(plan, compressed, chunk_size=chunk_size)
                compressed.close()
            output.flush()
            os.fsync(output.fileno())
        os.replace(tmp_output, output_path)
    except BaseException:
        tmp_output.unlink(missing_ok=True)
        raise
    return plan.tar_size
