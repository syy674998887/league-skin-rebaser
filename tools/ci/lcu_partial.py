#!/usr/bin/env python3
"""Fetch only the LCU game-data the rebaser reads, as sparse WAD files.

The client's rcp-be-lol-game-data WADs are about 6 GB, but the rebaser only
reads a few JSON entries from them (champion-summary.json, skins.json and
champions/<id>.json). This script reads the client's RMAN release manifest,
then uses HTTP range requests on Riot's bundle CDN to fetch only

  1. the chunks that hold each WAD's header and table of contents, and
  2. the chunks that hold those JSON entries,

and writes them at their real offsets into full-size sparse files. The rest
of each file stays zero (sparse on NTFS). The table of contents is the real
one, so the rebaser's own WAD reader, its "exactly one source WAD" rule and
the entries' checksums all work as on an installed client. Every entry this
script fetched is decoded and checksum-checked before it exits.

Only metadata (file names, sizes, counts) is printed. Exit 0 on success,
2 on any failure.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import struct
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import zstandard

REPO_SRC = Path(__file__).resolve().parents[2] / "src"
if (REPO_SRC / "rebaser").is_dir():
    sys.path.insert(0, str(REPO_SRC))

from rebaser.wad_access import (  # noqa: E402
    decode_wad_chunk,
    parse_wad_index,
    wad_path_hash,
)

BUNDLE_URL = "https://lol.dyn.riotcdn.net/channels/public/bundles/{:016X}.bundle"
MANIFEST_URL_RE = re.compile(
    r"^https://[a-z0-9.-]+\.riotcdn\.net/channels/public/releases/[0-9A-F]{16}\.manifest$"
)
LCU_PREFIX = "plugins/rcp-be-lol-game-data/global/default/v1/"
WAD_HEADER_PREFIX = 4 + 256 + 8  # magic+version, ECDSA signature, checksum
WAD_TOC_ENTRY = 32
MERGE_GAP = 256 * 1024  # join range requests that are this close in a bundle
USER_AGENT = "league-skin-rebaser-ci"


def log(message: str) -> None:
    print(message, flush=True)


# --- HTTP --------------------------------------------------------------------


class Fetcher:
    def __init__(self) -> None:
        self.bytes = 0
        self.requests = 0

    def get(self, url: str, byte_range: tuple[int, int] | None = None) -> bytes:
        headers = {"User-Agent": USER_AGENT}
        if byte_range is not None:
            headers["Range"] = f"bytes={byte_range[0]}-{byte_range[1] - 1}"
        last: Exception | None = None
        for attempt in range(5):
            try:
                request = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(request, timeout=60) as response:
                    data = response.read()
                    status = response.status
                if byte_range is not None:
                    want = byte_range[1] - byte_range[0]
                    if status != 206 or len(data) != want:
                        raise OSError(
                            f"range request returned status {status}, "
                            f"{len(data)} bytes, expected 206 and {want}"
                        )
                self.bytes += len(data)
                self.requests += 1
                return data
            except Exception as exc:  # noqa: BLE001 - retried, then re-raised
                last = exc
                time.sleep(2**attempt)
        raise OSError(f"GET {url} failed: {last}")


# --- RMAN manifest (layout as parsed by CommunityDragon CDTB) ------------------


@dataclass(frozen=True)
class Chunk:
    chunk_id: int
    bundle_id: int
    bundle_offset: int
    compressed_size: int
    size: int


@dataclass(frozen=True)
class ManifestFile:
    name: str
    size: int
    flags: tuple[str, ...]
    chunks: tuple[Chunk, ...]


class Reader:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.pos = 0

    def unpack(self, fmt: str) -> tuple:
        values = struct.unpack_from(fmt, self.data, self.pos)
        self.pos += struct.calcsize(fmt)
        return values

    def string(self) -> str:
        (length,) = self.unpack("<L")
        value = self.data[self.pos : self.pos + length].decode("utf-8")
        self.pos += length
        return value

    def table(self):
        """Yield the absolute position of each entry of an offset table."""
        (count,) = self.unpack("<l")
        start = self.pos
        for index in range(count):
            pos = start + 4 * index
            (offset,) = struct.unpack_from("<l", self.data, pos)
            yield pos + offset

    def fields(self, entry: int, spec: tuple) -> dict[str, object]:
        """Read a flatbuffer table: spec lists (name, fmt) per field or None."""
        (vtable_back,) = struct.unpack_from("<l", self.data, entry)
        vtable = entry - vtable_back
        vtable_size, _ = struct.unpack_from("<HH", self.data, vtable)
        count = (vtable_size - 4) // 2
        offsets = struct.unpack_from(f"<{count}H", self.data, vtable + 4)
        out: dict[str, object] = {}
        for index, field in enumerate(spec):
            if field is None:
                continue
            name, fmt = field
            if index >= count or offsets[index] == 0:
                out[name] = None
                continue
            pos = entry + offsets[index]
            if fmt == "offset":
                out[name] = pos + struct.unpack_from("<l", self.data, pos)[0]
            elif fmt == "str":
                self.pos = pos + struct.unpack_from("<l", self.data, pos)[0]
                out[name] = self.string()
            else:
                out[name] = struct.unpack_from(fmt, self.data, pos)[0]
        return out


def parse_manifest(raw: bytes) -> list[ManifestFile]:
    magic, major, minor = struct.unpack_from("<4sBB", raw, 0)
    if magic != b"RMAN" or (major, minor) not in ((2, 0), (2, 1)):
        raise ValueError(f"not a supported RMAN manifest: {magic!r} {major}.{minor}")
    _flags, offset, length, _manifest_id, body_length = struct.unpack_from("<HLLQL", raw, 6)
    body = zstandard.ZstdDecompressor().decompress(
        raw[offset : offset + length], max_output_size=max(body_length, 1)
    )
    r = Reader(body)
    (skip,) = r.unpack("<l")
    r.pos += skip
    base = r.pos
    tables = [base + 4 * i + v for i, v in enumerate(r.unpack("<6l"))]

    chunks: dict[int, Chunk] = {}
    r.pos = tables[0]
    for entry in list(r.table()):
        bundle = r.fields(entry, (("bundle_id", "<Q"), ("chunks", "offset")))
        r.pos = bundle["chunks"]
        bundle_offset = 0
        for chunk_entry in list(r.table()):
            c = r.fields(
                chunk_entry,
                (("chunk_id", "<Q"), ("compressed", "<L"), ("size", "<L")),
            )
            chunks[c["chunk_id"]] = Chunk(
                c["chunk_id"], bundle["bundle_id"], bundle_offset, c["compressed"], c["size"]
            )
            bundle_offset += c["compressed"]

    flag_names: dict[int, str] = {}
    r.pos = tables[1]
    for entry in list(r.table()):
        r.pos = entry + 4
        flag_id, offset = r.unpack("<xxxBl")
        r.pos += offset - 4
        flag_names[flag_id] = r.string()

    file_spec = (
        ("file_id", "<Q"),
        ("directory_id", "<Q"),
        ("size", "<L"),
        ("name", "str"),
        ("flags", "<Q"),
        None,
        None,
        ("chunks", "offset"),
    )
    raw_files = []
    r.pos = tables[2]
    for entry in list(r.table()):
        f = r.fields(entry, file_spec)
        (count,) = struct.unpack_from("<L", body, f["chunks"])
        ids = struct.unpack_from(f"<{count}Q", body, f["chunks"] + 4)
        raw_files.append((f, ids))

    directories: dict[int, tuple[str, int | None]] = {}
    r.pos = tables[3]
    for entry in list(r.table()):
        d = r.fields(entry, (("id", "<Q"), ("parent", "<Q"), ("name", "str")))
        directories[d["id"]] = (d["name"], d["parent"])

    files = []
    for f, ids in raw_files:
        name = f["name"]
        directory = f["directory_id"]
        while directory:
            dir_name, directory = directories[directory]
            if dir_name:
                name = f"{dir_name}/{name}"
        mask = f["flags"] or 0
        flags = tuple(flag_names.get(i + 1, "") for i in range(64) if mask & (1 << i))
        files.append(ManifestFile(name, f["size"], flags, tuple(chunks[i] for i in ids)))
    return files


def is_locale(flags: tuple[str, ...]) -> bool:
    # Same rule as CDTB and ManifestDownloader --no-langs: ll_CC flags.
    return any("_" in flag and len(flag) == 5 for flag in flags)


# --- sparse WAD assembly ------------------------------------------------------


def _set_sparse_nt(handle) -> None:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    returned = wintypes.DWORD()
    ok = kernel32.DeviceIoControl(
        wintypes.HANDLE(msvcrt.get_osfhandle(handle.fileno())),
        0x000900C4,  # FSCTL_SET_SPARSE
        None, 0, None, 0, ctypes.byref(returned), None,
    )
    if not ok:
        print(f"::warning title=lcu_partial::could not mark file sparse (error {ctypes.get_last_error()})")


def allocated_size(path: Path) -> int:
    """Bytes the file takes on disk (less than its size when sparse)."""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCompressedFileSizeW.restype = wintypes.DWORD
        high = wintypes.DWORD()
        low = kernel32.GetCompressedFileSizeW(str(path), ctypes.byref(high))
        return (high.value << 32) + low
    return path.stat().st_blocks * 512


class SparseFile:
    def __init__(self, path: Path, entry: ManifestFile) -> None:
        self.path = path
        self.entry = entry
        self.starts = []
        position = 0
        for chunk in entry.chunks:
            self.starts.append(position)
            position += chunk.size
        if position != entry.size:
            raise ValueError(f"{entry.name}: chunk sizes {position} != file size {entry.size}")
        self.have: set[int] = set()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb"):
            pass
        with path.open("r+b") as handle:
            if os.name == "nt" and entry.size:
                # Without the sparse flag NTFS zero-fills the gaps on write, and
                # truncate() writes zeros itself (MSVC _chsize_s), so extend the
                # file by writing its last byte instead.
                _set_sparse_nt(handle)
                handle.seek(entry.size - 1)
                handle.write(b"\0")
            else:
                handle.truncate(entry.size)

    def chunks_for(self, start: int, end: int) -> list[int]:
        """Indexes of the manifest chunks covering file bytes [start, end)."""
        if end > self.entry.size:
            raise ValueError(f"{self.entry.name}: range {start}-{end} beyond file size")
        return [
            index
            for index, (first, chunk) in enumerate(zip(self.starts, self.entry.chunks))
            if first < end and first + chunk.size > start and index not in self.have
        ]

    def write(self, index: int, data: bytes) -> None:
        with self.path.open("r+b") as handle:
            handle.seek(self.starts[index])
            handle.write(data)
        self.have.add(index)


def fetch_chunks(fetcher: Fetcher, wanted: list[tuple[SparseFile, int]]) -> None:
    """Fetch and write chunks, grouping neighbours in a bundle into one range."""
    by_bundle: dict[int, list[tuple[Chunk, SparseFile, int]]] = {}
    seen = set()
    for sparse, index in wanted:
        if (id(sparse), index) in seen or index in sparse.have:
            continue
        seen.add((id(sparse), index))
        chunk = sparse.entry.chunks[index]
        by_bundle.setdefault(chunk.bundle_id, []).append((chunk, sparse, index))

    jobs = []
    for bundle_id, items in by_bundle.items():
        items.sort(key=lambda item: item[0].bundle_offset)
        group = [items[0]]
        for item in items[1:]:
            last = group[-1][0]
            if item[0].bundle_offset - (last.bundle_offset + last.compressed_size) <= MERGE_GAP:
                group.append(item)
            else:
                jobs.append((bundle_id, group))
                group = [item]
        jobs.append((bundle_id, group))

    def run(job):
        bundle_id, group = job
        start = group[0][0].bundle_offset
        end = max(c.bundle_offset + c.compressed_size for c, _, _ in group)
        data = fetcher.get(BUNDLE_URL.format(bundle_id), (start, end))
        out = []
        for chunk, sparse, index in group:
            raw = data[chunk.bundle_offset - start : chunk.bundle_offset - start + chunk.compressed_size]
            plain = zstandard.ZstdDecompressor().decompress(raw, max_output_size=chunk.size)
            if len(plain) != chunk.size:
                raise ValueError(f"chunk {chunk.chunk_id:016X}: {len(plain)} != {chunk.size} bytes")
            out.append((sparse, index, plain))
        return out

    with ThreadPoolExecutor(max_workers=8) as pool:
        for results in pool.map(run, jobs):
            for sparse, index, plain in results:
                sparse.write(index, plain)


def read_prefix(sparse: SparseFile, length: int) -> bytes:
    with sparse.path.open("rb") as handle:
        return handle.read(length)


# --- main ---------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--manifest-url", required=True)
    parser.add_argument("--root", type=Path, required=True, help="League root (files land at root/<manifest path>)")
    parser.add_argument("--filter", required=True, help="regex on manifest paths, as for ManifestDownloader -f")
    parser.add_argument("--summary", type=Path)
    args = parser.parse_args(argv)

    if not MANIFEST_URL_RE.fullmatch(args.manifest_url):
        print(f"::error::unexpected manifest URL: {args.manifest_url!r}")
        return 2
    fetcher = Fetcher()
    try:
        files = parse_manifest(fetcher.get(args.manifest_url))
        pattern = re.compile(args.filter, re.IGNORECASE)
        selected = [f for f in files if pattern.search(f.name) and not is_locale(f.flags)]
        if not selected:
            raise ValueError("filter selected no files")
        sparse_files = [SparseFile(args.root / f.name, f) for f in selected]
        full_size = sum(f.size for f in selected)

        # 1. Header (entry count), then the whole table of contents.
        fetch_chunks(fetcher, [(s, i) for s in sparse_files for i in s.chunks_for(0, WAD_HEADER_PREFIX + 4)])
        toc_wanted = []
        for s in sparse_files:
            head = read_prefix(s, WAD_HEADER_PREFIX + 4)
            if head[:2] != b"RW" or head[2] != 3:
                raise ValueError(f"{s.entry.name}: not a WAD v3 file (header {head[:4]!r})")
            (count,) = struct.unpack_from("<L", head, WAD_HEADER_PREFIX)
            toc_end = WAD_HEADER_PREFIX + 4 + count * WAD_TOC_ENTRY
            toc_wanted += [(s, i) for i in s.chunks_for(0, toc_end)]
        fetch_chunks(fetcher, toc_wanted)
        indexes = {s: parse_wad_index(s.path) for s in sparse_files}

        def locate(path: str):
            path_hash = wad_path_hash(path)
            found = [(s, idx.chunks_by_hash[path_hash]) for s, idx in indexes.items() if path_hash in idx.chunks_by_hash]
            if len(found) != 1:
                raise ValueError(f"{path}: found in {len(found)} WADs, expected 1")
            return found[0]

        def fetch_entries(paths: list[str]) -> dict[str, bytes]:
            located = {path: locate(path) for path in paths}
            wanted = []
            for s, chunk in located.values():
                wanted += [(s, i) for i in s.chunks_for(chunk.offset, chunk.offset + chunk.compressed_size)]
            fetch_chunks(fetcher, wanted)
            out = {}
            for path, (s, chunk) in located.items():
                with s.path.open("rb") as handle:
                    handle.seek(chunk.offset)
                    raw = handle.read(chunk.compressed_size)
                out[path] = decode_wad_chunk(raw, chunk, wad_path=s.path)  # checks the checksum
            return out

        # 2. The JSON the rebaser reads: the summary first, for the champion IDs.
        summary_path = LCU_PREFIX + "champion-summary.json"
        summary = json.loads(fetch_entries([summary_path])[summary_path])
        ids = sorted({int(item["id"]) for item in summary if int(item["id"]) > 0})
        paths = [LCU_PREFIX + "skins.json"] + [f"{LCU_PREFIX}champions/{i}.json" for i in ids]
        entries = fetch_entries(paths)
        entries[summary_path] = b""

        fetched = sum(len(s.have) for s in sparse_files)
        total_chunks = sum(len(s.entry.chunks) for s in sparse_files)
        lines = [
            f"LCU game-data: {len(selected)} WADs, full size {full_size / 2**20:.1f} MiB",
            f"  fetched {fetcher.bytes / 2**20:.1f} MiB in {fetcher.requests} requests "
            f"({fetched} of {total_chunks} chunks)",
            f"  space used on disk: {sum(allocated_size(s.path) for s in sparse_files) / 2**20:.1f} MiB",
            f"  entries read and checksum-checked: {len(entries)} "
            f"(champion-summary, skins, {len(ids)} champions)",
        ]
        for line in lines:
            log(line)
        if args.summary is not None:
            with args.summary.open("a", encoding="utf-8") as handle:
                on_disk = sum(allocated_size(s.path) for s in sparse_files) / 2**20
                handle.write(
                    f"\n### Client game-data download\n\n"
                    f"- Fetched {fetcher.bytes / 2**20:.1f} MiB of {full_size / 2**20:.1f} MiB "
                    f"({len(selected)} WADs, {fetcher.requests} requests), {on_disk:.1f} MiB on disk\n"
                    f"- {len(entries)} entries read and checksum-checked\n"
                )
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"::error title=lcu_partial::{type(exc).__name__}: {exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
