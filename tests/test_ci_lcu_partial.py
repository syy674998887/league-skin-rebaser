from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import struct
import sys
import tempfile
import unittest
from pathlib import Path

import zstandard

from helpers.synthetic_wad import SyntheticChunk, write_synthetic_wad
from rebaser.wad_access import decode_wad_chunk, parse_wad_index, wad_path_hash


MODULE_PATH = Path(__file__).resolve().parents[1] / "tools" / "ci" / "lcu_partial.py"
SPEC = importlib.util.spec_from_file_location("lcu_partial", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
lcu_partial = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = lcu_partial  # dataclasses look the module up
SPEC.loader.exec_module(lcu_partial)

PREFIX = lcu_partial.LCU_PREFIX
MANIFEST_URL = (
    "https://lol.dyn.riotcdn.net/channels/public/releases/0123456789ABCDEF.manifest"
)
FILTER = r"^Plugins/rcp-be-lol-game-data/[^/]+\.wad$"


class _Body:
    """Tiny writer for the flatbuffer layout of an RMAN body."""

    def __init__(self) -> None:
        self.data = bytearray()

    def here(self) -> int:
        return len(self.data)

    def patch_rel(self, at: int, target: int) -> None:
        struct.pack_into("<l", self.data, at, target - at)

    def table(self, fields: list[tuple[str, object]]) -> tuple[int, dict[int, int]]:
        """Write vtable + table; return table position and pending offsets."""
        layout = []
        size = 4
        for fmt, _ in fields:
            layout.append(size)
            size += struct.calcsize("<l" if fmt in ("offset", "str") else fmt)
        vtable = self.here()
        self.data += struct.pack(f"<HH{len(fields)}H", 4 + 2 * len(fields), size, *layout)
        entry = self.here()
        self.data += struct.pack("<l", entry - vtable)
        pending = {}
        for (fmt, value), offset in zip(fields, layout):
            if fmt in ("offset", "str"):
                pending[entry + offset] = value
                self.data += b"\0\0\0\0"
            else:
                self.data += struct.pack(fmt, value)
        return entry, pending

    def string(self, at: int, value: str) -> None:
        self.patch_rel(at, self.here())
        encoded = value.encode()
        self.data += struct.pack("<L", len(encoded)) + encoded

    def vector(self, at: int, entries: list) -> list[int]:
        self.patch_rel(at, self.here())
        self.data += struct.pack("<l", len(entries))
        slots = []
        for _ in entries:
            slots.append(self.here())
            self.data += b"\0\0\0\0"
        return slots


def build_rman(files: list[tuple[str, int, int, list[int]]], bundles: dict[int, list[tuple[int, int, int]]], flags: dict[int, str]) -> bytes:
    """files: (name, size, flag mask, chunk ids); bundles: id -> [(chunk id, csize, size)]."""
    body = _Body()
    body.data += struct.pack("<l", 0)
    tables_at = body.here()
    body.data += b"\0" * 24
    table_slots = [tables_at + 4 * i for i in range(6)]

    bundle_slots = body.vector(table_slots[0], list(bundles))
    for slot, (bundle_id, chunks) in zip(bundle_slots, bundles.items()):
        entry, pending = body.table([("<Q", bundle_id), ("offset", None)])
        body.patch_rel(slot, entry)
        (chunks_at,) = pending
        for chunk_slot, (chunk_id, csize, size) in zip(body.vector(chunks_at, chunks), chunks):
            chunk_entry, _ = body.table([("<Q", chunk_id), ("<L", csize), ("<L", size)])
            body.patch_rel(chunk_slot, chunk_entry)

    for slot, (flag_id, name) in zip(body.vector(table_slots[1], list(flags)), flags.items()):
        # CDTB layout: soffset, 3 pad bytes, flag id, relative string offset.
        entry = body.here()
        body.patch_rel(slot, entry)
        body.data += struct.pack("<l3xBl", 0, flag_id, 4)
        encoded = name.encode()
        body.data += struct.pack("<L", len(encoded)) + encoded

    dir_id = 7
    for slot, (name, size, mask, chunk_ids) in zip(body.vector(table_slots[2], files), files):
        directory, base = name.rsplit("/", 1)
        entry, pending = body.table(
            [("<Q", 1), ("<Q", dir_id), ("<L", size), ("str", base), ("<Q", mask),
             ("<B", 0), ("<B", 0), ("offset", None)]
        )
        body.patch_rel(slot, entry)
        name_at, chunks_at = pending
        body.string(name_at, base)
        body.patch_rel(chunks_at, body.here())
        body.data += struct.pack(f"<L{len(chunk_ids)}Q", len(chunk_ids), *chunk_ids)

    parts = directory.split("/")
    dirs = [(dir_id + i, dir_id + i + 1 if i + 1 < len(parts) else 0, parts[len(parts) - 1 - i]) for i in range(len(parts))]
    for slot, (did, parent, name) in zip(body.vector(table_slots[3], dirs), dirs):
        entry, pending = body.table([("<Q", did), ("<Q", parent), ("str", name)])
        body.patch_rel(slot, entry)
        body.string(next(iter(pending)), name)
    for slot in table_slots[4:]:
        body.patch_rel(slot, body.here())
        body.data += struct.pack("<l", 0)

    compressed = zstandard.ZstdCompressor().compress(bytes(body.data))
    header = struct.pack("<4sBBHLLQL", b"RMAN", 2, 0, 1 << 9, 28, len(compressed), 0x0123456789ABCDEF, len(body.data))
    return header + compressed


class LcuPartialTests(unittest.TestCase):
    def test_fetches_only_toc_and_read_entries_into_sparse_wads(self) -> None:
        docs = {
            PREFIX + "champion-summary.json": json.dumps([{"id": -1}, {"id": 1}, {"id": 22}]).encode(),
            PREFIX + "skins.json": b'{"1000": {}}',
            PREFIX + "champions/1.json": b'{"id": 1}',
            PREFIX + "champions/22.json": b'{"id": 22}',
        }
        filler = bytes(range(256)) * 1200  # ~300 KB per filler entry
        with tempfile.TemporaryDirectory() as temp_name:
            temp = Path(temp_name)
            spec_a = [SyntheticChunk(wad_path_hash(f"x/a{i}"), filler, 0) for i in range(8)]
            spec_a.insert(4, SyntheticChunk(wad_path_hash(PREFIX + "champion-summary.json"), docs[PREFIX + "champion-summary.json"], 3))
            spec_b = [SyntheticChunk(wad_path_hash(f"x/b{i}"), filler, 0) for i in range(8)]
            for index, key in enumerate(list(docs)[1:]):
                spec_b.insert(2 + 3 * index, SyntheticChunk(wad_path_hash(key), docs[key], 3))
            sources = {"default-assets.wad": spec_a, "default-assets2.wad": spec_b}

            bundles: dict[int, bytearray] = {}
            bundle_chunks: dict[int, list[tuple[int, int, int]]] = {}
            files = []
            chunk_id = 100
            for name, spec in sources.items():
                write_synthetic_wad(temp / name, spec, version_minor=4)
                data = (temp / name).read_bytes()
                ids = []
                for offset in range(0, len(data), 64 * 1024):
                    piece = data[offset : offset + 64 * 1024]
                    packed = zstandard.ZstdCompressor().compress(piece)
                    bundle_id = 0xB0 + chunk_id % 3
                    bundles.setdefault(bundle_id, bytearray()).extend(packed)
                    bundle_chunks.setdefault(bundle_id, []).append((chunk_id, len(packed), len(piece)))
                    ids.append(chunk_id)
                    chunk_id += 1
                files.append((f"Plugins/rcp-be-lol-game-data/{name}", len(data), 0, ids))
            files.append(("Plugins/rcp-be-lol-game-data/fr_FR.wad", 0, 1, []))
            manifest = build_rman(files, bundle_chunks, {1: "fr_FR"})

            def fake_get(self, url, byte_range=None):
                if byte_range is None:
                    self.bytes += len(manifest)
                    return manifest
                bundle_id = int(url.rsplit("/", 1)[1].split(".")[0], 16)
                data = bytes(bundles[bundle_id][byte_range[0] : byte_range[1]])
                self.bytes += len(data)
                self.requests += 1
                return data

            original = lcu_partial.Fetcher.get
            lcu_partial.Fetcher.get = fake_get
            try:
                root = temp / "league"
                code = lcu_partial.main(["--manifest-url", MANIFEST_URL, "--root", str(root), "--filter", FILTER])
            finally:
                lcu_partial.Fetcher.get = original

            self.assertEqual(code, 0)
            out_dir = root / "Plugins" / "rcp-be-lol-game-data"
            self.assertFalse((out_dir / "fr_FR.wad").exists())
            found = 0
            for name in sources:
                out = out_dir / name
                self.assertEqual(out.stat().st_size, (temp / name).stat().st_size)
                index = parse_wad_index(out)
                for key, payload in docs.items():
                    chunk = index.chunks_by_hash.get(wad_path_hash(key))
                    if chunk is None:
                        continue
                    found += 1
                    with out.open("rb") as handle:
                        handle.seek(chunk.offset)
                        raw = handle.read(chunk.compressed_size)
                    self.assertEqual(decode_wad_chunk(raw, chunk), payload)
                # A filler entry was not fetched: its bytes are still zero.
                filler_chunk = index.chunks_by_hash[wad_path_hash("x/" + ("a7" if name == "default-assets.wad" else "b7"))]
                with out.open("rb") as handle:
                    handle.seek(filler_chunk.offset)
                    self.assertEqual(handle.read(64), bytes(64))
            self.assertEqual(found, len(docs))

    def test_rejects_unexpected_manifest_url(self) -> None:
        # Capture stdout: an "::error::" line printed in a GitHub Actions log
        # becomes an error annotation on the run, although this test passes.
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as temp_name, contextlib.redirect_stdout(output):
            code = lcu_partial.main(
                ["--manifest-url", "https://example.com/x.manifest", "--root", temp_name, "--filter", FILTER]
            )
        self.assertEqual(code, 2)
        self.assertIn("unexpected manifest URL", output.getvalue())


if __name__ == "__main__":
    unittest.main()
