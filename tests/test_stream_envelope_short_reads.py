from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class StreamEnvelopeShortReadTests(unittest.TestCase):
    """TJBENC02 reads must reassemble records when the raw stream returns short reads."""

    def setUp(self) -> None:
        from history_service.backup_archive import stream_envelope

        self.env = stream_envelope
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.fast = patch.object(stream_envelope, "DEFAULT_SCRYPT", (14, 8, 1))
        self.fast.start()
        self.addCleanup(self.fast.stop)

    def test_read_header_and_decrypt_file_survive_short_raw_reads_over_1mib(self) -> None:
        import io

        class ShortReadRawIO(io.RawIOBase):
            """Simulates FUSE/NFS RawIOBase.read returning fewer bytes than requested."""

            def __init__(self, inner: io.FileIO, max_read: int) -> None:
                self._inner = inner
                self._max_read = max_read

            def readable(self) -> bool:
                return True

            def read(self, size: int = -1) -> bytes:
                if size is None or size < 0:
                    return self._inner.read()
                return self._inner.read(min(size, self._max_read))

            def readinto(self, buffer) -> int:
                data = self.read(len(buffer))
                buffer[: len(data)] = data
                return len(data)

            def close(self) -> None:
                try:
                    self._inner.close()
                finally:
                    super().close()

        # Default chunk_log2=20 produces 1,048,592-byte records (>1 MiB).
        payload = os.urandom((2 << 20) + 12345)
        source = self.root / "over-1mib.bin"
        source.write_bytes(payload)
        sealed = self.root / "over-1mib.tjbenc02"
        self.env.encrypt_file(source, sealed, "pw")

        # read_header() must reassemble the 48-byte header across short raw reads.
        with ShortReadRawIO(io.FileIO(sealed, "rb"), max_read=13) as raw_header_stream:
            header, chunk_size, *_rest = self.env.read_header(raw_header_stream)
        self.assertEqual(len(header), self.env.HEADER_BYTES)
        self.assertEqual(chunk_size, 1 << 20)

        # decrypt_file() must reassemble >1 MiB records across 64 KiB short raw reads.
        original_path_open = Path.open

        def short_read_open(path_obj: Path, mode: str = "r", *args, **kwargs):
            if path_obj == sealed and "rb" in mode:
                return ShortReadRawIO(io.FileIO(path_obj, "rb"), max_read=65536)
            return original_path_open(path_obj, mode, *args, **kwargs)

        out = self.root / "decrypted-over-1mib.bin"
        with patch.object(Path, "open", autospec=True, side_effect=short_read_open):
            written = self.env.decrypt_file(sealed, out, "pw", max_output_bytes=len(payload) + 1024)
        self.assertEqual(written, len(payload))
        self.assertEqual(out.read_bytes(), payload)

        # Genuine truncation must still fail authentication/integrity and leave no output.
        truncated = self.root / "truncated-over-1mib.tjbenc02"
        truncated.write_bytes(sealed.read_bytes()[:-17])
        out_truncated = self.root / "decrypted-truncated.bin"

        def short_read_truncated_open(path_obj: Path, mode: str = "r", *args, **kwargs):
            if path_obj == truncated and "rb" in mode:
                return ShortReadRawIO(io.FileIO(path_obj, "rb"), max_read=65536)
            return original_path_open(path_obj, mode, *args, **kwargs)

        with patch.object(Path, "open", autospec=True, side_effect=short_read_truncated_open):
            with self.assertRaises(self.env.StreamEnvelopeError):
                self.env.decrypt_file(truncated, out_truncated, "pw", max_output_bytes=len(payload) + 1024)
        self.assertFalse(out_truncated.exists())


if __name__ == "__main__":
    unittest.main()
