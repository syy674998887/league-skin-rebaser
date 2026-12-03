#!/usr/bin/env python3
"""Helpers for the patch-watch workflow. Standard library only.

Subcommands:
  ddragon    Read Data Dragon's versions.json and print the newest version, its
             major patch (16.23), the newest version of the previous major patch
             and the matching league-skin-version patch name (26.23).
  new-skins  Diff two Data Dragon championFull.json documents, add the skins that
             the league-skin-version catalog lists for this patch, map every skin
             to its champion WAD and print the test selection and the build key.
  live       Read the saved Riot sieve (game) and clientconfig (League client)
             JSON documents and print both manifest URLs and their IDs.
  plan       Read a ManifestDownloader --print-manifest listing, apply the same
             filter the download step uses, print names and sizes and fail when
             an expected file is not selected.
  verify     Check that every selected file exists below --root with the size
             the manifest lists.

Only public metadata (versions, skin IDs and names, manifest IDs, file names and
sizes) is printed. No game data is copied.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit


MANIFEST_PATH_RE = re.compile(
    r"^/channels/public/releases/([0-9A-F]{16})\.manifest$"
)
SIZE_RE = re.compile(r"^(\d+) bytes$")
DDRAGON_VERSION_RE = re.compile(r"^(\d{1,3})\.(\d{1,3})\.(\d{1,4})$")
ALIAS_RE = re.compile(r"^[A-Za-z0-9]{1,40}$")
PATCH_RE = re.compile(r"^(\d{1,3})\.(\d{1,3})$")


def read_json(path: Path) -> object:
    return json.loads(path.read_text(encoding="utf-8"))


def note(message: str) -> None:
    """Human-readable log line; stdout is reserved for GitHub outputs."""
    print(message, file=sys.stderr)


# --- Data Dragon --------------------------------------------------------------


def major_patch(version: str) -> str:
    match = DDRAGON_VERSION_RE.fullmatch(version)
    if match is None:
        raise ValueError(f"not a Data Dragon release version: {version!r}")
    return f"{int(match.group(1))}.{int(match.group(2))}"


def catalog_patch(patch: str) -> str:
    """Client patch 16.23 -> league-skin-version patch 26.23.

    Inverse of cdragon_version_for_patch() in league-skin-version's updater:
    public patches from 25.x on are the client major plus ten; 14.x and older
    are the same number. The catalog writes minors with two digits.
    """
    match = PATCH_RE.fullmatch(patch)
    if match is None:
        raise ValueError(f"not a major patch: {patch!r}")
    major, minor = int(match.group(1)), int(match.group(2))
    return f"{major + 10 if major >= 15 else major}.{minor:02d}"


def ddragon_versions(document: object) -> tuple[str, str, str]:
    """Return (newest version, its major patch, newest version of the patch before).

    Sorted numerically, so the result does not depend on the list order.
    Entries that are not plain release versions (old "lolpatch_*" names) are
    ignored.
    """
    if not isinstance(document, list):
        raise ValueError("versions.json must be a JSON array")
    releases = sorted(
        {
            tuple(int(part) for part in match.groups()): value
            for value in document
            if isinstance(value, str)
            and (match := DDRAGON_VERSION_RE.fullmatch(value)) is not None
        }.items(),
        reverse=True,
    )
    if not releases:
        raise ValueError("versions.json lists no release versions")
    newest = releases[0][1]
    patch = major_patch(newest)
    for _, version in releases[1:]:
        if major_patch(version) != patch:
            return newest, patch, version
    raise ValueError("versions.json lists no earlier major patch")


def cmd_ddragon(args: argparse.Namespace) -> int:
    version, patch, previous = ddragon_versions(read_json(args.versions))
    print(f"version={version}")
    print(f"patch={patch}")
    print(f"previous_version={previous}")
    print(f"catalog_patch={catalog_patch(patch)}")
    note(f"Data Dragon {version} (patch {patch}); previous patch {previous}")
    return 0


def ddragon_champions(document: object) -> dict[int, tuple[str, dict[int, str]]]:
    """championFull.json -> {champion key: (alias, {full skin ID: name})}."""
    data = document.get("data") if isinstance(document, dict) else None
    if not isinstance(data, dict) or not data:
        raise ValueError("championFull.json has no data object")
    champions: dict[int, tuple[str, dict[int, str]]] = {}
    for alias, champion in data.items():
        if (
            not isinstance(champion, dict)
            or champion.get("id") != alias
            or not ALIAS_RE.fullmatch(alias)
            or not str(champion.get("key", "")).isdigit()
            or not isinstance(champion.get("skins"), list)
        ):
            raise ValueError(f"unexpected champion entry {alias!r}")
        key = int(champion["key"])
        skins: dict[int, str] = {}
        for skin in champion["skins"]:
            raw_id = str(skin.get("id", "")) if isinstance(skin, dict) else ""
            if not raw_id.isdigit() or int(raw_id) // 1000 != key:
                raise ValueError(f"unexpected skin entry for {alias}: {skin!r}")
            skins[int(raw_id)] = str(skin.get("name", ""))
        if key in champions:
            raise ValueError(f"champion key {key} appears twice")
        champions[key] = (alias, skins)
    return champions


def catalog_skins(path: Path, patch_name: str) -> set[int]:
    """Skin IDs that league-skin-version's skin_versions.json dates to patch_name."""
    document = read_json(path)
    if not isinstance(document, dict) or len(document) < 100:
        raise ValueError(f"{path} does not look like skin_versions.json")
    return {
        int(skin_id)
        for skin_id, value in document.items()
        if value == patch_name and str(skin_id).isdigit()
    }


CHROMA_NAME_RE = re.compile(r"(.+) \(([^()]+)\)")


def build_key(*parts: str) -> str:
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:24]


def cmd_new_skins(args: argparse.Namespace) -> int:
    new = ddragon_champions(read_json(args.new))
    old = ddragon_champions(read_json(args.old))
    aliases = {key: alias for key, (alias, _) in new.items()}
    names = {sid: name for _, skins in new.values() for sid, name in skins.items()}
    old_ids = {sid for _, skins in old.values() for sid in skins}

    sources: dict[int, set[str]] = {}
    for sid in names.keys() - old_ids:
        sources.setdefault(sid, set()).add("ddragon")
    catalog_name = catalog_patch(args.patch)
    if args.catalog is not None:
        try:
            for sid in catalog_skins(args.catalog, catalog_name):
                sources.setdefault(sid, set()).add("catalog")
        except (OSError, ValueError) as exc:
            print(f"::warning title=skin catalog::not used: {exc}", file=sys.stderr)
    for sid in args.extra_skin:
        sources.setdefault(sid, set()).add("input")

    by_champion: dict[str, list[int]] = {}
    unmapped = []
    for sid in sorted(sources):
        alias = aliases.get(sid // 1000)
        if alias is None:
            unmapped.append(sid)
        else:
            by_champion.setdefault(alias, []).append(sid)
    if unmapped:
        print(
            "::warning title=new skins::no Data Dragon champion for skin IDs "
            + " ".join(map(str, unmapped)),
            file=sys.stderr,
        )

    known = {alias.casefold(): alias for alias in aliases.values()}
    baseline = []
    for name in args.baseline:
        alias = known.get(name.casefold())
        if alias is None:
            raise ValueError(f"baseline champion {name!r} is not in Data Dragon")
        if alias not in baseline:
            baseline.append(alias)
    new_champions = sorted(alias for alias in by_champion if alias not in baseline)
    tested = new_champions[: args.max_new_champions]
    skipped = new_champions[args.max_new_champions :]
    champions = baseline + tested
    new_ids = sorted(sid for alias in tested for sid in by_champion[alias])
    # New skins of a baseline champion are covered by its --champion run.
    covered = sorted(sid for alias in baseline for sid in by_champion.get(alias, []))

    key = build_key(
        args.patch,
        args.code_hash,
        " ".join(champions),
        " ".join(map(str, new_ids + covered)),
    )
    print(f"champions={' '.join(champions)}")
    print(f"baseline={' '.join(baseline)}")
    print(f"new_skins={' '.join(map(str, new_ids))}")
    print(f"skipped_champions={' '.join(skipped)}")
    print(f"build_key={key}")

    lines = [
        f"### New skins in Patch {args.patch} (catalog {catalog_name})",
        "",
    ]
    if sources:
        # Data Dragon lists chromas as skins named "<skin> (<chroma>)". Show them as a
        # count on their skin's row; the new-skin run tests them with it.
        chroma_of: dict[int, int] = {}
        for alias, ids in by_champion.items():
            by_name = {names.get(sid): sid for sid in ids}
            for sid in ids:
                match = CHROMA_NAME_RE.fullmatch(names.get(sid, ""))
                parent = by_name.get(match.group(1)) if match else None
                if parent is not None and parent != sid:
                    chroma_of[sid] = parent
        lines += [
            "| Skin ID | Champion | Name | New chromas | Source | Test |",
            "|---|---|---|---|---|---|",
        ]
        for sid in sorted(sources):
            if sid in chroma_of:
                continue
            alias = aliases.get(sid // 1000, "?")
            if alias in baseline:
                test = "baseline run"
            elif alias in tested:
                test = "new-skin run" if sid % 1000 else "WAD checks only"
            else:
                test = "not tested" if alias != "?" else "no champion"
            chromas = sum(1 for parent in chroma_of.values() if parent == sid)
            lines.append(
                f"| {sid} | {alias} | {names.get(sid, '(not in Data Dragon)')} "
                f"| {chromas or ''} | {', '.join(sorted(sources[sid]))} | {test} |"
            )
    else:
        lines.append("No new skins found; only the baseline runs.")
    if skipped:
        lines.append(f"\nOver the limit of {args.max_new_champions} champions, not tested: {' '.join(skipped)}")
    lines.append(f"\nChampion WADs to download: {' '.join(champions)}")
    summary = "\n".join(lines) + "\n"
    note(summary)
    if args.summary is not None:
        with args.summary.open("a", encoding="utf-8") as handle:
            handle.write(summary)
    return 0


# --- Riot patcher -------------------------------------------------------------


def manifest_id(url: str) -> str:
    """Return the 16-hex-digit manifest ID of a Riot CDN manifest URL."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if (
        parts.scheme != "https"
        or not host.endswith(".riotcdn.net")
        or parts.query
        or parts.fragment
    ):
        raise ValueError(f"unexpected manifest URL: {url!r}")
    match = MANIFEST_PATH_RE.match(parts.path)
    if match is None:
        raise ValueError(f"unexpected manifest URL: {url!r}")
    return match.group(1)


def game_manifest_url(sieve: object) -> str:
    """Shape used by CommunityDragon CDTB (cdtb/patcher.py)."""
    if not isinstance(sieve, dict):
        raise ValueError("sieve response must be an object")
    releases = sieve.get("releases")
    if not isinstance(releases, list) or len(releases) != 1:
        raise ValueError("sieve response must list exactly one release")
    url = releases[0]["download"]["url"]
    if not isinstance(url, str):
        raise ValueError("sieve release download URL must be a string")
    return url


def client_manifest_url(clientconfig: object, patchline: str, region: str) -> str:
    """Shape used by CommunityDragon CDTB (cdtb/patcher.py)."""
    if not isinstance(clientconfig, dict):
        raise ValueError("clientconfig response must be an object")
    key = f"keystone.products.league_of_legends.patchlines.{patchline}"
    for config in clientconfig[key]["platforms"]["win"]["configurations"]:
        if config.get("id") == region:
            url = config["patch_url"]
            if not isinstance(url, str):
                raise ValueError("client patch_url must be a string")
            return url
    raise ValueError(f"no {patchline} client configuration for region {region}")


def cmd_live(args: argparse.Namespace) -> int:
    game_url = game_manifest_url(read_json(args.sieve))
    client_url = client_manifest_url(
        read_json(args.clientconfig), args.patchline, args.region
    )
    print(f"game_manifest_url={game_url}")
    print(f"game_manifest_id={manifest_id(game_url)}")
    print(f"client_manifest_url={client_url}")
    print(f"client_manifest_id={manifest_id(client_url)}")
    return 0


def load_listing(path: Path) -> list[tuple[str, int, tuple[str, ...]]]:
    document = read_json(path)
    if not isinstance(document, dict) or not isinstance(document.get("files"), list):
        raise ValueError(f"{path} is not a ManifestDownloader listing")
    listing = []
    for item in document["files"]:
        match = SIZE_RE.match(str(item["file_size"]))
        if match is None:
            raise ValueError(f"unexpected file_size: {item['file_size']!r}")
        languages = tuple(str(name) for name in item.get("languages", ()))
        listing.append((str(item["path"]), int(match.group(1)), languages))
    return listing


def select(
    listing: list[tuple[str, int, tuple[str, ...]]],
    pattern: str,
    no_langs: bool,
) -> list[tuple[str, int]]:
    # ManifestDownloader matches with PCRE2 (caseless, unanchored search);
    # the workflow passes anchored patterns that mean the same in Python re.
    regex = re.compile(pattern, re.IGNORECASE)
    return [
        (name, size)
        for name, size, languages in listing
        if regex.search(name) and not (no_langs and languages)
    ]


def cmd_plan(args: argparse.Namespace) -> int:
    selected = select(load_listing(args.listing), args.filter, args.no_langs)
    total = 0
    for name, size in selected:
        total += size
        print(f"{size / 2**20:10.1f} MiB  {name}")
    print(f"{total / 2**20:10.1f} MiB  total ({len(selected)} files)")
    chosen = {name.casefold() for name, _ in selected}
    missing = [name for name in args.expect if name.casefold() not in chosen]
    if missing:
        print(f"::error::manifest does not contain expected files: {missing}")
        return 2
    if not selected:
        print("::error::filter selected no files")
        return 2
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    selected = select(load_listing(args.listing), args.filter, args.no_langs)
    problems = []
    for name, size in selected:
        path = args.root / name
        if not path.is_file():
            problems.append(f"missing {name}")
        elif path.stat().st_size != size:
            problems.append(
                f"size mismatch {name}: {path.stat().st_size} != {size}"
            )
    for problem in problems:
        print(f"::error::{problem}")
    if not selected:
        print("::error::filter selected no files")
        return 2
    return 2 if problems else 0


# --- command line -------------------------------------------------------------


def arg_skin_id(value: str) -> int:
    if not value.isdigit() or int(value) <= 0 or str(int(value)) != value:
        raise argparse.ArgumentTypeError(f"not a full skin ID: {value!r}")
    return int(value)


def arg_alias(value: str) -> str:
    if not ALIAS_RE.fullmatch(value):
        raise argparse.ArgumentTypeError(f"not a champion alias: {value!r}")
    return value


def arg_patch(value: str) -> str:
    if not PATCH_RE.fullmatch(value):
        raise argparse.ArgumentTypeError(f"not a major patch: {value!r}")
    return value


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)

    ddragon = sub.add_parser("ddragon")
    ddragon.add_argument("--versions", type=Path, required=True)
    ddragon.set_defaults(func=cmd_ddragon)

    new_skins = sub.add_parser("new-skins")
    new_skins.add_argument("--patch", type=arg_patch, required=True)
    new_skins.add_argument("--new", type=Path, required=True, help="championFull.json of this patch")
    new_skins.add_argument("--old", type=Path, required=True, help="championFull.json of the patch before")
    new_skins.add_argument("--catalog", type=Path, help="league-skin-version skin_versions.json")
    new_skins.add_argument("--baseline", type=arg_alias, action="append", default=[])
    new_skins.add_argument("--extra-skin", type=arg_skin_id, action="append", default=[])
    new_skins.add_argument("--max-new-champions", type=int, default=10)
    new_skins.add_argument("--code-hash", default="")
    new_skins.add_argument("--summary", type=Path)
    new_skins.set_defaults(func=cmd_new_skins)

    live = sub.add_parser("live")
    live.add_argument("--sieve", type=Path, required=True)
    live.add_argument("--clientconfig", type=Path, required=True)
    live.add_argument("--patchline", default="live")
    live.add_argument("--region", default="EUW")
    live.set_defaults(func=cmd_live)

    for name, func in (("plan", cmd_plan), ("verify", cmd_verify)):
        command = sub.add_parser(name)
        command.add_argument("--listing", type=Path, required=True)
        command.add_argument("--filter", required=True)
        command.add_argument("--no-langs", action="store_true")
        command.set_defaults(func=func)
        if name == "plan":
            command.add_argument("--expect", action="append", default=[])
        else:
            command.add_argument("--root", type=Path, required=True)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        return args.func(args)
    except (OSError, ValueError, KeyError, TypeError, IndexError) as exc:
        print(f"::error title=league_subset {args.command}::{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
