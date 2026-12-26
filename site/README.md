# The public website

Two things for a visitor, both without signing in:

- **The sample review.** A finished review to click through. It needs no model and no server: the page reads the files
  under `data/`.
- **Your own bid.** Upload a small public bid and get the same screen for it. The browser sends the files to the review
  service (`spec_review/public/`), which holds the limits. A visitor's calls stay in their browser until they ask for
  drafts with them.

It is plain HTML, CSS and JavaScript with no build step.

## Its data

The files under `data/` come from two scripts and are not in git.

```
KNOWLEDGE_DIR=data/packs/larkmere uv run specreview run data/raw/dev/lakeview --run-id demo-lakeview
uv run python scripts/export_demo.py runs/demo-lakeview --slug lakeview --title "Lakeview plant upgrade" \
    --kind synthetic --about "A fictional wastewater plant upgrade."
uv run python scripts/make_try_files.py     # the 16 pages a visitor without a bid can upload
```

The export writes the review, the pages it cites and the drafted outputs. It never writes logs, local paths, knowledge
files or brochure pages. It stops, and writes nothing, when:

- the run was made for a company that isn't fictional, or a verdict rests on a source that isn't synthetic;
- any file, including the text inside the Word, Excel and PDF drafts, holds a path from this machine.

## Run it here

```
python3 -m http.server --directory site      # then open http://localhost:8000
```

This copy has the sample only. `config.json` names no review service in git, so the upload page says that uploads are
off, and a clone of this repository never sends anything to the owner's service.

## Publish it

```
uv run python scripts/deploy_site.py --api https://<the gateway> --site <Netlify site id>
```

It writes the service's address into `config.json` and into the Content-Security-Policy in `_headers`, which lets the
page talk to that address and to no other. With `--out <new folder>` it only prepares the site.

## What it sends, and where

The sample makes no request to any other site: the fonts are in `fonts/` (Barlow and Barlow Condensed, SIL Open Font
License, see `fonts/OFL.txt`). Only the upload pages talk to the review service.
