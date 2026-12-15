"""Download the Unicode Character Database files the table generator reads.

    python -I tools/unicode/fetch_ucd.py <target-dir> [version]

The files are fetched from the numbered directory of one Unicode version, never
from ``/Public/latest`` or ``/Public/emoji/latest``, which move ahead of the
JavaScript engines without notice. The version must match ``UNICODE_VERSION``
in ``tools/unicode/generate.py``; the generator refuses files that declare any
other version.

Only the standard library is used. Each download is retried a bounded number of
times, because unicode.org sits behind a CDN that intermittently answers 5xx,
and a file that is an HTML error page rather than UCD data is rejected.
"""

from __future__ import annotations

import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_VERSION = "18.0.0"

FILES = (
    "ucd/UnicodeData.txt",
    "ucd/SpecialCasing.txt",
    "ucd/CaseFolding.txt",
    "ucd/Scripts.txt",
    "ucd/ScriptExtensions.txt",
    "ucd/PropList.txt",
    "ucd/DerivedCoreProperties.txt",
    "ucd/DerivedNormalizationProps.txt",
    "ucd/PropertyAliases.txt",
    "ucd/PropertyValueAliases.txt",
    "ucd/extracted/DerivedGeneralCategory.txt",
    "ucd/extracted/DerivedBinaryProperties.txt",
    "ucd/emoji/emoji-data.txt",
    "emoji/emoji-sequences.txt",
    "emoji/emoji-zwj-sequences.txt",
)

ATTEMPTS = 4
TIMEOUT_SECONDS = 120


def fetch(url: str) -> bytes:
    last: Exception | None = None
    for attempt in range(ATTEMPTS):
        try:
            with urllib.request.urlopen(url, timeout=TIMEOUT_SECONDS) as resp:
                data: bytes = resp.read()
        except (urllib.error.URLError, TimeoutError) as e:
            last = e
            time.sleep(5 * (attempt + 1))
            continue
        head = data[:200].lower()
        if b"<!doctype" in head or b"<html" in head:
            raise SystemExit(f"error: {url} returned an HTML page, not UCD data")
        return data
    raise SystemExit(f"error: {url}: {last}")


def main(argv: list[str]) -> int:
    if len(argv) not in (2, 3):
        print(__doc__, file=sys.stderr)
        return 2
    target = Path(argv[1])
    version = argv[2] if len(argv) == 3 else DEFAULT_VERSION
    base = f"https://www.unicode.org/Public/{version}/"
    for rel in FILES:
        out = target / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(fetch(base + rel))
        print(f"  {rel:50} ok")
    print(f"Unicode {version} downloaded to {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
