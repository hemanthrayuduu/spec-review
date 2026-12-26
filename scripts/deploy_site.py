"""Put the website on Netlify, with the address of the review service in it.

    uv run python scripts/deploy_site.py --api https://<gateway address> --site <netlify site id>
    uv run python scripts/deploy_site.py --api http://127.0.0.1:8102 --out /tmp/site     # only prepare it, for a trial

A live copy differs from site/ in two ways. config.json names the review service, and the Content-Security-Policy lets
the page talk to that address and show its pictures, and to no other. In git both are left out, so a clone of the
repository never sends uploads to the owner's service. The exported files under site/data/ are not in git either: the
script stops when they are missing (scripts/export_demo.py and scripts/make_try_files.py write them).
"""

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SITE = REPO_ROOT / "site"
NEEDED = ("data/lakeview/review.json", "data/try/rfp.pdf", "data/try/specs.pdf", "data/try/addendum_1.pdf")
_ADDRESS = re.compile(r"https://[a-z0-9-]+(\.[a-z0-9-]+)+|http://(127\.0\.0\.1|localhost):\d{2,5}")


class NotReady(ValueError):
    """The site would go live broken, or open to an address it must not talk to."""


def check_api(api: str) -> str:
    """The service's address: a scheme and a host and nothing more, because it goes into the security policy."""
    api = api.removesuffix("/")
    if api and not _ADDRESS.fullmatch(api):
        raise NotReady(f"{api!r} is not the address of a review service: it takes https:// and a host name")
    return api


def with_service(headers: str, api: str) -> str:
    """The headers, with a policy that also lets the page ask the service and show its pictures."""
    for directive in ("connect-src 'self'", "img-src 'self' data:"):
        if headers.count(directive) != 1:
            raise NotReady(f"_headers has no {directive!r} to add the service to")
        headers = headers.replace(directive, f"{directive} {api}")
    return headers


def stage(site: Path, out: Path, api: str) -> Path:
    """The site as it goes live, in the new folder out."""
    api = check_api(api)
    if missing := [name for name in NEEDED if not (site / name).is_file()]:
        raise NotReady(f"these exported files are missing: {', '.join(missing)}")
    shutil.copytree(site, out, ignore=lambda _, names: [n for n in names if n == "README.md" or n.startswith(".")])
    (out / "config.json").write_text(json.dumps({"api": api}) + "\n", encoding="utf-8")
    if api:
        (out / "_headers").write_text(with_service((site / "_headers").read_text(encoding="utf-8"), api), encoding="utf-8")
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--api", required=True, help='the review service; "" for a site without one')
    where = ap.add_mutually_exclusive_group(required=True)
    where.add_argument("--site", help="the Netlify site's id: publish it there")
    where.add_argument("--out", type=Path, help="only prepare the site in this new folder")
    args = ap.parse_args()
    try:
        if args.out:
            print(f"ready in {stage(SITE, args.out, args.api)}")
            return
        with tempfile.TemporaryDirectory(prefix="site-") as tmp:
            folder = stage(SITE, Path(tmp) / "site", args.api)
            subprocess.run(["netlify", "deploy", "--prod", "--dir", str(folder), "--site", args.site], check=True, cwd=tmp)
    except NotReady as why:
        sys.exit(f"not deployed: {why}")


if __name__ == "__main__":
    main()
