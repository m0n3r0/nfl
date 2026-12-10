"""Download official 32 NFL team PNG logos into data/logos/nfl_<TEAM>.png.

Served locally by nfl-webd at /logos/nfl_<TEAM>.png (zero external browser
requests at runtime). Idempotent: skips files that already exist and are valid
PNGs unless --force is passed.
"""
from __future__ import annotations

import argparse
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "data" / "logos"

# Map nflverse 32 team abbreviations -> ESPN logo slug.
NFL_TO_ESPN: dict[str, str] = {
    "ARI": "ari", "ATL": "atl", "BAL": "bal", "BUF": "buf",
    "CAR": "car", "CHI": "chi", "CIN": "cin", "CLE": "cle",
    "DAL": "dal", "DEN": "den", "DET": "det", "GB": "gb",
    "HOU": "hou", "IND": "ind", "JAX": "jax", "KC": "kc",
    "LA": "lar",  "LAC": "lac", "LV": "lv",   "MIA": "mia",
    "MIN": "min", "NE": "ne",   "NO": "no",   "NYG": "nyg",
    "NYJ": "nyj", "PHI": "phi", "PIT": "pit", "SEA": "sea",
    "SF": "sf",   "TB": "tb",   "TEN": "ten", "WAS": "wsh",
}

PNG_SIG = b"\x89PNG\r\n\x1a\n"
URL_TMPL = "https://a.espncdn.com/i/teamlogos/nfl/500/{slug}.png"


def sync_nfl_logos(out_dir: Path = OUT_DIR, force: bool = False) -> tuple[int, list[str]]:
    out_dir.mkdir(parents=True, exist_ok=True)
    ok = 0
    failed: list[str] = []
    for team, slug in sorted(NFL_TO_ESPN.items()):
        dest = out_dir / f"nfl_{team}.png"
        if not force and dest.is_file() and dest.read_bytes()[:8] == PNG_SIG:
            ok += 1
            continue
        url = URL_TMPL.format(slug=slug)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "nfl-toolkit/1.0"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = resp.read()
            if data[:8] != PNG_SIG:
                raise ValueError(f"not a PNG ({len(data)} bytes)")
            tmp = dest.with_suffix(".png.tmp")
            tmp.write_bytes(data)
            tmp.replace(dest)
            ok += 1
        except Exception as exc:
            failed.append(f"{team}: {exc}")
    return ok, failed


def main() -> int:
    ap = argparse.ArgumentParser(description="Download 32 NFL team PNG logos locally.")
    ap.add_argument("--force", action="store_true", help="Re-download existing logos.")
    args = ap.parse_args()
    ok, failed = sync_nfl_logos(force=args.force)
    print(f"nfl logos synced: {ok}/{len(NFL_TO_ESPN)} ok")
    if failed:
        for err in failed:
            print(f"  FAIL {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
