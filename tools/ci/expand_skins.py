#!/usr/bin/env python3
"""Turn the detect job's new-skin IDs into per-champion rebaser runs.

Reads only the downloaded client, through the rebaser's own catalog code, so
the chroma list and the champion WAD come from the live client's LCU game-data
rather than from Data Dragon or a third-party catalog. For every ID it

  - keeps the skin when the client's champion JSON lists it and adds every
    chroma whose parent is that skin (quest-skin tier forms are not added);
  - warns, without failing, about IDs the client does not list (a source that
    is ahead of the client, or a typo in a manual input);
  - leaves skin0 (the base skin of a new champion) to the WAD checks, since
    skin0 is never a rebase target;
  - skips champions that already get a full --champion run.

Writes one line per champion, "<WAD base name> <ID>,<ID>,...", to --plan.
Exit codes: 0 = plan written (it may be empty), 2 = client data unreadable.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO_SRC = Path(__file__).resolve().parents[2] / "src"
if (REPO_SRC / "rebaser").is_dir():
    sys.path.insert(0, str(REPO_SRC))

from rebaser import app  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--league-root", type=Path, required=True)
    parser.add_argument("--skin", type=int, action="append", default=[])
    parser.add_argument("--skip-champion", action="append", default=[])
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--summary", type=Path)
    args = parser.parse_args(argv)

    champions_dir = args.league_root / app.LOL_CHAMPIONS_REL
    try:
        # The rebaser reports lookup failures with sys.exit(message).
        app.load_official_champion_identities(champions_dir)
    except SystemExit as exc:
        print(f"::error title=new skins::cannot read the client's LCU game-data: {exc}")
        return 2

    skip = {name.casefold() for name in args.skip_champion}
    requested = set(args.skin)
    plan: dict[str, set[int]] = {}
    lines = ["### New skins found in the downloaded client", ""]
    for skin_id in sorted(set(args.skin)):
        champion_id, number = divmod(skin_id, 1000)
        try:
            champion, _wad = app.find_official_champion_wad(champion_id, champions_dir)
            catalog = app.load_official_name_catalog(champion, champions_dir)
        except SystemExit as exc:
            print(f"::warning title=new skin {skin_id}::not testable: {exc}")
            lines.append(f"- {skin_id}: not testable ({exc})")
            continue
        if number == 0:
            lines.append(f"- {skin_id}: new champion {champion}; WAD checks only")
            continue
        parent = catalog.chroma_parents.get(number)
        if parent is not None and champion_id * 1000 + parent in requested:
            # Listed with its skin below, which brings all of that skin's chromas.
            continue
        name = catalog.names_by_skin_number.get(number)
        if name is None:
            print(
                f"::warning title=new skin {skin_id}::the client's champion data "
                f"for {champion} does not list it; not tested"
            )
            lines.append(f"- {skin_id}: not in the client's {champion} data")
            continue
        chromas = sorted(
            champion_id * 1000 + chroma
            for chroma, parent in catalog.chroma_parents.items()
            if parent == number
        )
        if champion.casefold() in skip:
            lines.append(f"- {skin_id} {name}: covered by the {champion} baseline run")
            continue
        plan.setdefault(champion, set()).update([skin_id, *chromas])
        lines.append(f"- {skin_id} {name} ({champion}): skin + {len(chromas)} chromas")

    with args.plan.open("w", encoding="utf-8", newline="\n") as handle:
        for champion in sorted(plan):
            handle.write(f"{champion} {','.join(map(str, sorted(plan[champion])))}\n")
    total = sum(len(ids) for ids in plan.values())
    lines.append(f"\nRebaser runs: {len(plan)} champions, {total} skins and chromas")
    text = "\n".join(lines) + "\n"
    print(text)
    if args.summary is not None:
        with args.summary.open("a", encoding="utf-8") as handle:
            handle.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
