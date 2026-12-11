#!/usr/bin/env python3
"""Fetch PrimeKG's kg.csv into the repo's gitignored .cache/primekg, or check the copy already there.

PrimeKG (Chandak, Huang and Zitnik, Sci Data 2023) is on Harvard Dataverse, doi:10.7910/DVN/IXA7BM;
kg.csv is file 6180620 (981,751,236 bytes, md5 aac8191d4fbc5bf09cdf8c3c78b4e75f). The Dataverse record
gives the dataset the CC0 1.0 licence; the sources PrimeKG was built from have their own terms
(docs/primekg.md). No PrimeKG row is committed to this repo.

    uv run python scripts/fetch_primekg.py            # download only if missing, then check size and md5
    uv run python scripts/fetch_primekg.py --check    # never download; check the existing file

The download goes to kg.csv.part and is renamed to kg.csv only after the size and md5 match. An
existing kg.csv is never overwritten or deleted, even when its md5 is wrong (the script says so and
exits 1).
"""

from __future__ import annotations

import argparse
import shutil
import sys
import urllib.request
from pathlib import Path

from medigraph.primekg import KG_BYTES, KG_DOI, KG_FILE_ID, KG_MD5, KG_URL, md5_file

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DEST = ROOT / ".cache" / "primekg"
USER_AGENT = "medigraph-fetch/0.1"


class FetchError(RuntimeError):
    pass


def verify(path: Path, *, size: int = KG_BYTES, md5: str = KG_MD5) -> dict:
    """Size and md5 of ``path``; raises FetchError on a mismatch."""
    actual = path.stat().st_size
    if actual != size:
        raise FetchError(f"{path}: {actual:,} bytes, expected {size:,}")
    digest = md5_file(path)
    if digest != md5:
        raise FetchError(f"{path}: md5 {digest}, expected {md5}")
    return {"path": str(path), "bytes": actual, "md5": digest}


def download(url: str, dest: Path, *, timeout: float = 60.0) -> None:
    """Stream ``url`` to ``dest`` (Dataverse redirects to its file store; urllib follows)."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp, open(dest, "wb") as out:
        shutil.copyfileobj(resp, out, length=1 << 20)


def fetch(dest_dir: Path = DEFAULT_DEST, *, check_only: bool = False, url: str = KG_URL,
          size: int = KG_BYTES, md5: str = KG_MD5) -> dict:  # fmt: skip
    """Make sure ``dest_dir/kg.csv`` exists and matches; download it only when it is missing."""
    target = dest_dir / "kg.csv"
    if target.exists():
        return {"downloaded": False, **verify(target, size=size, md5=md5)}
    if check_only:
        raise FetchError(f"no {target}; run without --check to download it")
    dest_dir.mkdir(parents=True, exist_ok=True)
    part = dest_dir / "kg.csv.part"
    download(url, part)
    verify(part, size=size, md5=md5)  # a bad download stays as kg.csv.part, never becomes kg.csv
    part.rename(target)
    return {"downloaded": True, **verify(target, size=size, md5=md5)}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--dest", type=Path, default=DEFAULT_DEST, help=f"folder (default: {DEFAULT_DEST})")
    p.add_argument("--check", action="store_true", help="only check an existing kg.csv; never download")
    args = p.parse_args(argv)
    try:
        result = fetch(args.dest, check_only=args.check)
    except (FetchError, OSError) as exc:
        print(f"fetch_primekg: error: {exc}", file=sys.stderr)
        return 1
    print(
        f"{'downloaded' if result['downloaded'] else 'present'}: {result['path']} "
        f"({result['bytes']:,} bytes, md5 {result['md5']} matches Dataverse file {KG_FILE_ID}, {KG_DOI})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
