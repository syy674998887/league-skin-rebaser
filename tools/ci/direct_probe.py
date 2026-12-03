#!/usr/bin/env python3
"""Pure-Python real-data probe of the Direct backend. Needs no ritobin/wad-make.

For each requested champion WAD: parse the TOC, find every standard skin BIN
(hashes.game records present in the TOC, plus the main unit's computed paths
skin0..skin999), decode them with the Direct reader and parse them with
SkinBin. Exit codes: 0 = all good, 2 = a format assumption broke.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from collections import Counter
from pathlib import Path

REPO_SRC = Path(__file__).resolve().parents[2] / "src"
if (REPO_SRC / "rebaser").is_dir():
    sys.path.insert(0, str(REPO_SRC))

from rebaser.hash_skin_index import ensure_hash_skin_index  # noqa: E402
from rebaser.skin_bin import SkinBin, SkinBinError  # noqa: E402
from rebaser.wad_access import (  # noqa: E402
    PreparedChampionWad,
    WadError,
    wad_path_hash,
)

CHAMPIONS_REL = Path("Game") / "DATA" / "FINAL" / "Champions"


def probe_champion(champion: str, league_root: Path, index) -> dict[str, object]:
    wad_path = league_root / CHAMPIONS_REL / f"{champion}.wad.client"
    result: dict[str, object] = {"champion": champion, "problems": []}
    problems: list[str] = result["problems"]  # type: ignore[assignment]
    if not wad_path.is_file():
        problems.append(f"WAD not found: {wad_path}")
        return result
    try:
        wad = PreparedChampionWad(wad_path)
    except (WadError, OSError) as exc:
        problems.append(f"cannot open WAD: {type(exc).__name__}: {exc}")
        return result

    main_unit = champion.casefold()
    computed = {
        wad_path_hash(f"data/characters/{main_unit}/skins/skin{n}.bin"): (main_unit, n)
        for n in range(1000)
    }
    wanted: dict[int, tuple[str, int]] = {}
    for record in index.records:
        if record.path_hash in wad.chunks_by_hash:
            wanted[record.path_hash] = (record.unit, record.skin_number)
    dictionary_gaps = sorted(
        number
        for path_hash, (_, number) in computed.items()
        if path_hash in wad.chunks_by_hash and path_hash not in wanted
    )
    for path_hash, key in computed.items():
        if path_hash in wad.chunks_by_hash:
            wanted.setdefault(path_hash, key)

    result["wadVersion"] = str(wad.version)
    result["tocEntries"] = len(wad.chunks_by_hash)
    result["units"] = sorted({unit for unit, _ in wanted.values()})
    result["skinBins"] = len(wanted)
    result["dictionaryGaps"] = dictionary_gaps
    result["skinBinCompression"] = dict(
        sorted(
            Counter(
                str(wad.chunks_by_hash[path_hash].compression_type)
                for path_hash in wanted
            ).items()
        )
    )
    if (main_unit, 0) not in wanted.values():
        problems.append(f"main unit skin0 missing: data/characters/{main_unit}/skins/skin0.bin")

    prop_versions: Counter[str] = Counter()
    for path_hash, (unit, number) in sorted(wanted.items(), key=lambda item: item[1]):
        label = f"data/characters/{unit}/skins/skin{number}.bin"
        try:
            payload = wad.read_hash(path_hash, validate_bin=True)
            SkinBin.parse(payload)
            prop_versions[str(int.from_bytes(payload[4:8], "little"))] += 1
        except (WadError, SkinBinError, OSError) as exc:
            problems.append(f"{label}: {type(exc).__name__}: {exc}")
    result["propVersions"] = dict(sorted(prop_versions.items()))
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--league-root", type=Path, required=True)
    parser.add_argument("--hashes-game", type=Path, required=True)
    parser.add_argument("--champion", action="append", required=True)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args(argv)

    with tempfile.TemporaryDirectory(prefix="direct-probe-") as temporary:
        loaded = ensure_hash_skin_index(
            args.hashes_game, Path(temporary) / "hash-skin-index.json"
        )
    index = loaded.index
    results = [
        probe_champion(champion, args.league_root, index)
        for champion in args.champion
    ]
    failed = False
    for item in results:
        problems = item["problems"]
        status = "FAIL" if problems else "ok"
        failed = failed or bool(problems)
        print(
            f"{status:4} {item['champion']}: wad={item.get('wadVersion')} "
            f"skinBins={item.get('skinBins')} units={len(item.get('units', []))} "
            f"compression={item.get('skinBinCompression')} "
            f"prop={item.get('propVersions')} "
            f"dictionaryGaps={len(item.get('dictionaryGaps', []))}"
        )
        for problem in problems:  # type: ignore[union-attr]
            print(f"::error title=Direct probe {item['champion']}::{problem}")
        if item.get("dictionaryGaps"):
            print(
                f"::warning title=hashes.game gap {item['champion']}::"
                f"skin numbers in the WAD but not in hashes.game: {item['dictionaryGaps']}"
            )
    if args.report is not None:
        args.report.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    return 2 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
