# How it is hosted

Anyone can upload a bid at [spec-review-copilot.netlify.app](https://spec-review-copilot.netlify.app), without signing
in. A review costs real money and a stranger's PDF is untrusted, so the limits sit in the service and not in the page.

```mermaid
flowchart LR
  V[Visitor's browser] -->|the page and the sample| N[Website: static files on Netlify]
  V -->|uploads, finished reviews| G[Gateway: public, no AI keys]
  subgraph Azure [Azure Container Apps]
    G -->|inside the environment only| E[Engine: the pipeline]
  end
  E --> FS[(File share: reviews, budget)]
  FS -.->|read-only| G
  E --> AI[Azure OpenAI, AI Search, Document Intelligence]
```

| Part | What it does | What it can't do |
|---|---|---|
| **Website** (`site/`) | Shows the sample and any finished review. A visitor's calls stay in their browser. | It holds no key and no secret. Its security policy lets it talk to the gateway and to nothing else. |
| **Gateway** ([`public/gateway.py`](../spec_review/public/gateway.py)) | Counts what each visitor and everyone together did today, passes an upload on, and serves finished reviews. | It has no AI keys, opens no PDF, and can't write to the folder it serves from. |
| **Engine** ([`public/engine.py`](../spec_review/public/engine.py)) | Checks the files, runs the pipeline, publishes the review, and deletes it on its date. | It has no public address. Its Search key can only ask questions. |

## The limits

| Limit | Value | Why |
|---|---|---|
| One package | 5 PDFs, 25 MB, 40 pages | A bigger one costs more and takes longer than a visitor waits |
| One visitor, each day | 2 reviews, 10 uploads in all, 10 requests for drafts, 100 MB of reviews opened, 150 MB of downloads | So one person can't use up the day |
| Everyone, each day | 60 reviews, 300 uploads in all, 200 requests for drafts, 2 GB of reviews opened, 2 GB of downloads | Each one wakes the engine |
| Waiting | 1 review runs and 2 wait | More would wait longer than the page promises |
| Money | $3 a review, $10 a day, $20 a month | Checked before a review starts, with an estimate for it |
| Kept | 7 days, then deleted | The visitor sees the date on the page |

The numbers are in [`public/limits.py`](../spec_review/public/limits.py). An environment variable changes one, for
example `PUBLIC_PAGES=60`. The money caps are in `scripts/deploy_public.py`.

When a limit is reached, the page says which one and when to come back, and the sample stays open.

- **A visitor is a network address,** and it is never stored. The ledger holds a keyed hash of the day and the address,
  so nobody can read from it who came, or that the same person came back the next day.
- **The money is counted from the log of model calls,** so it survives a restart. The engine refuses to start when a
  paid model has no price, because then every cap would count zero.
- **A review has a long random address.** Whoever has the address can open the review, so access logs are off.
- **A stranger's PDF is opened by a process that has nothing to steal.** Reading it, drawing its pages and writing the
  drafts each run in a process of their own, without keys, with a limit on time and memory. The kernel lets it reach
  that one upload and no other file ([`api/confine.py`](../spec_review/api/confine.py)). The process with the keys gets
  the text and never opens a PDF. A bug in the PDF reader could still give a visitor wrong text for their own review.
- **Storage has a ceiling.** One review keeps at most 60 MB of page pictures and 5 sets of drafts, and nothing new is
  taken when less than 2 GB is left.

## Deploy

```bash
export AZURE_SUBSCRIPTION_ID=<id>
uv run python scripts/deploy_public.py                        # storage, environment, images, engine, gateway
uv run python scripts/deploy_site.py --api https://<gateway> --site <Netlify site id>
```

- **Before the first run,** make the Azure OpenAI, AI Search and Document Intelligence resources by hand, put their
  addresses and keys in `.env`, and run `scripts/deploy_azure.py base` for the resource group and the registry.
- **Each step can be run again.** Nothing is ever deleted, and the keys that are live stay.
- **It starts with the apps' own start-up checks,** so a missing price or key stops it before anything changes.
- **No Docker is needed.** `scripts/build_image.py` puts the two images together from the Dockerfile's own lines and
  the lock file, and pushes them to the registry.
- **It ends by looking from outside:** the gateway must answer, and the engine must not.

To turn uploads off, close the gateway's door. The sample and the site stay up, and the upload page says that uploads
are off:

```bash
az containerapp ingress disable -n ca-specreview-gateway -g <resource group>
```

## What it costs

| Part | Cost |
|---|---|
| Website | Free |
| Engine and gateway | Inside the platform's free monthly allowance at demo use. Both sleep when nobody comes. |
| Private registry | About $5 a month |
| File share | Cents. Filled to its 100 GiB ceiling it would be about $6 a month |
| Model calls | About 5 cents a page, never more than the caps |

Someone who keeps both apps awake for a whole month could cost about $85 more. The caps on model calls would still
hold.

## For one company: the full app with sign-in

The public service has one fictional company's product data and keeps nothing for long. A real company needs its own
data, people who sign in, and decisions that last. `scripts/deploy_azure.py` hosts that version: the Streamlit app
behind a Microsoft sign-in and an allowlist, and the API behind the app. It ran that way from November to December
2026 and is off now.

```bash
AZURE_SUBSCRIPTION_ID=<id> uv run python scripts/deploy_azure.py --allow you@example.com
scripts/grant_access.sh add|remove|list <email>
```

## Lessons from running it

- **A run must outlive the browser tab.** The platform stops an app that gets no traffic, and a run is not traffic. Two
  long runs died that way. Now the engine calls its own address once a minute while a review runs
  ([`api/keepawake.py`](../spec_review/api/keepawake.py)).
- **The container's disk is temporary.** The caches used to live there, so a second run of the same package paid again.
  They moved to the file share.
- **A memory-hungry job should not take the service down.** Jobs run in a child process, so if one is killed the
  service stays up and reports it.
- **Reply limits count against the rate limit.** Azure counts the whole reply allowance of each call before it answers.
  With 16,000 tokens allowed for replies of about 200, four calls at once hit the limit. The judge's allowance is now
  4,000.
- **SQLite over a network share needs one writer,** so the signed-in API runs as a single copy. The public engine
  has no database at all: a status file for each review is enough.
- **A cap that can count to zero is no cap.** With no price set, every model call cost $0 and no limit would ever have
  been reached. The engine now refuses to start like that.
