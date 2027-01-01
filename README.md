# Spec Review Copilot

[![tests](https://github.com/hemanthrayuduu/spec-review/actions/workflows/ci.yml/badge.svg)](https://github.com/hemanthrayuduu/spec-review/actions/workflows/ci.yml)

It reads a whole bid package, quotes the requirements it finds with their pages, checks each one against what a
manufacturer can build, and drafts the reply. An engineer approves every item.

A solo project in Python: FastAPI, Streamlit, Azure OpenAI and Azure AI Search, with an accuracy check that every change
has to pass.

**[Try it in your browser](https://spec-review-copilot.netlify.app)**. Look through a finished review, or upload a small
public bid and get your own. There is no sign-in.

![The review screen: a requirement boxed on its page, with the verdict, the reason and the evidence beside it](docs/images/review.png)

## The problem

A city that needs new treatment equipment sends out hundreds of pages: instructions, specifications, a permit, and
addenda that change the rest. A supplier's engineer reads all of it to answer three questions. What applies to us?
Can we meet it? What must we say in the bid? One missed line can cost money after the contract is signed, or get the
bid thrown out.

## What it does

1. **Reads** text, tables and scanned pages, splits the specifications into sections, and merges the addenda. The
   newest text wins, and every change is logged.
2. **Extracts** each requirement as a record: the exact words, the value and unit, whether it is mandatory, and the
   page.
3. **Checks** each one against the company's product data. Unit-aware rules go first, then a search for evidence, then
   a model that must give a reason and name the evidence it used.
4. **Drafts** a compliance matrix (Excel), a marked-up PDF, an exceptions letter (Word), a list of clarification
   questions and an addenda report.
5. **Waits for an engineer.** Nothing is final until a person decides. The decision is kept with their name and the
   time.

## Worth a look in the code

Getting a model to answer is the easy part. Most of the work went into making its answers checkable.

| Idea | Where |
|---|---|
| A quote that isn't on its cited page is rejected, and so is a number that isn't in the quote. | [`extract/verify.py`](spec_review/extract/verify.py) |
| Every sentence that could be a requirement ends as one, or as "not a requirement" with a reason. Gaps are counted and shown. | [`extract/candidates.py`](spec_review/extract/candidates.py), [`extract/requirements.py`](spec_review/extract/requirements.py) |
| "Complies" needs a guaranteed value. A typical value gives "complies with a clarification", and a brochure claim settles nothing. Code enforces this, not the prompt. | [`match/judge.py`](spec_review/match/judge.py) |
| When the numbers settle it, no model is asked. | [`match/rules.py`](spec_review/match/rules.py), [`match/units.py`](spec_review/match/units.py) |
| Evidence search joins keyword and vector results by rank. | [`match/evidence.py`](spec_review/match/evidence.py), [`knowledge/index.py`](spec_review/knowledge/index.py) |
| A change to the pipeline that lowers accuracy fails the tests. | [`tests/test_no_regression.py`](tests/test_no_regression.py) |
| Every model call is logged with its tokens and cost, cached, and held under a daily and a monthly cap. | [`llm/client.py`](spec_review/llm/client.py), [`api/spend.py`](spec_review/api/spend.py) |
| Anyone may upload, so the part on the internet has no AI keys and opens no PDF. It counts what each visitor used without storing who they are. | [`public/gateway.py`](spec_review/public/gateway.py), [`public/visitors.py`](spec_review/public/visitors.py) |
| A new company is a folder of its own data: products, guarantees, past exceptions, standard terms. | [`data/packs/`](data/packs/README.md) |

## How accurate is it?

Measured on two fictional packages whose right answers are known. In short: it found about 95% of the requirements,
every quote was on the page it named, and it listed too much that does not belong.

| | Development package | Held-out package, run once |
|---|---|---|
| Pages | 154 | 120 |
| Requirements in the answer key | 232 | 140 |
| Requirements found | 96.6% | 95.0% |
| Mandatory requirements found (target: 95%) | 96.4% | **94.8%** |
| Quotes that are really on the cited page | 100% | 100% |
| Listed items that are in the answer key | 70% of 319 | **16% of 820** |
| Right verdict on the requirements it found | 89.3% | **79.7%** |
| Red flags found | 100% | **86%** (6 of 7) |
| Planted traps caught | 7 of 7 | 7 of 7 |

- **On two real bids it listed 13 of the 14 clauses that manufacturers objected to or commented on.** The City of San
  Luis, Arizona published its requests and the manufacturers' written replies, so the answers are theirs, not ours. It
  ran once. Fourteen clauses are few, and the tool listed 908 items on those 56 pages, so this shows that it rarely
  loses a clause, not that it picks well. Its verdicts were not scored there.
- **On a real 660-page plant book it read three of the four sections about the equipment whole.** It took the fourth,
  "Gravity Thickener Equipment", for a section about something else and read 3% of it, because its product words say
  "thickener mechanism". Since that check, every water and wastewater equipment section (Division 46) is read whole.
- **The table is from fictional packages.** Both were written by the same person, so expect lower numbers on real bids.
- **It lists too much.** On the held-out package, five in six listed items were not in the answer key, and an engineer
  has to dismiss them. The main cause was that three sections outside the supplier's scope were read in full. Since
  December 2026 such a section is read only where it names the company's equipment. On a real 559-page plant book that
  cut the sentences read from 10,622 to 792, and on a 341-page one from 4,196 to 3,034. The 16% is from before this
  change and has not been measured again, because the held-out package runs only once. Since December 31 a review also
  opens on the sections about the company's own equipment, with the project rules and contract terms one click away: 270
  of those 3,034 sentences, and on the development package 238 of the 319 items. A water equipment section whose title
  names none of the company's products is pointed out there, because it may still be theirs. Telling the model to leave out
  background text was tried in three wordings and not adopted: the first lost real requirements, the second missed the
  limit for recall by one, and the third removed too little.
- **It cut sentences in two** where the PDF breaks a line: at least 21 of the 908 items above stop in the middle. A
  cause was found and fixed on the practice books on December 30, 2026. Sentences can still be cut in scanned forms
  and two-column checklists. The San Luis requests ran only once, so their numbers are from before the fix.
- **The held-out package was run once,** in November 2026, with the setup frozen before the package was written. The
  development number for verdicts has risen since then, from 83% to 89%, mostly from a stronger judging model. The
  held-out number has not been measured again.
- **The 89.3% uses three votes per requirement.** The app uses one, which scored 88.4%.

The [scorecards](docs/scorecards/README.md) have every number, and the
[tuning log](docs/scorecards/tuning-2026-11.md) has each experiment, including the ones that failed.

## How it is built

```mermaid
flowchart TB
  V[Visitor] --> W[Website: static files]
  W --> G[Gateway: the limits]
  G --> EN[Engine: one review at a time]
  EN --> Pipeline
  U[Company engineer] --> S[Review app: Streamlit]
  S --> API[API: FastAPI, background jobs]
  API --> DB[(SQLite: decisions)]
  API --> Pipeline
  subgraph Pipeline [The pipeline: spec_review]
    A[Read text, tables and scans] --> B[Split sections, merge addenda]
    B --> C[Keep what applies]
    C --> D[Extract requirements]
    D --> E[Check quotes and numbers]
    E --> F[Brief: dates, forms, red flags]
    E --> G[Rules, evidence search, judge]
  end
  A -.->|scanned pages| DI[Document Intelligence or Tesseract]
  D --> AOAI[Azure OpenAI]
  G --> AOAI
  G --> AIS[Azure AI Search]
```

- **Two ways in, one pipeline.** The website is open to anyone and keeps a review for 7 days. The review app is for one
  company: its own product data, sign-in, and decisions that last.
- **One package per stage.** The contract between them is a set of Pydantic models (`spec_review/models.py`). Every
  stage writes its result to `runs/<run_id>/<stage>.json`, so each step can be inspected.
- **Models:** gpt-5-mini extracts and gpt-5.1 judges, both on Azure OpenAI. Prompts are versioned files, and a new
  version is a new file.
- **Three providers:** mock (the default, for tests), local (Tesseract and an in-memory index) and Azure.
- **Cost:** a real public bid of 151 pages and 1,387 requirements cost $7.67 to run, nearly all of it judging. (It was
  not scored: nobody has written its answer key.) Running it again costs $0, because the replies are cached.

## Run it

You need Python 3.11 and [uv](https://docs.astral.sh/uv/). Tesseract is only for scanned pages.

```bash
uv sync
uv run pytest          # about 1,400 tests, with no network and no keys
scripts/demo.sh        # builds the sample package and runs every stage, with a stand-in for the model
```

The stand-in proves that the stages work together. It finds no requirements, on purpose. For real results, copy
`.env.example` to `.env`, fill in the Azure settings, and run:

```bash
uv run python scripts/make_lakeview.py           # the sample package and its answer key
uv run specreview run data/raw/dev/lakeview      # writes runs/<run_id>/
uv run specreview outputs <run_id>               # the five drafts
uv run specreview eval dev                       # the scorecard
```

For the review app, start the API and then the app. `docker compose up --build` starts both.

```bash
uv run specreview serve                          # port 8000
uv run streamlit run app/streamlit_app.py        # port 8501
```

The website is on Netlify, and the gateway and the engine are on Azure Container Apps.
[How it is hosted](docs/DEPLOYMENT.md) has the limits, the cost and the commands.

## What is in the repository

```
spec_review/     the pipeline, the model client, the API, the drafts, the evaluation;
                 public/ is the open service: the gateway, the engine and their limits
app/             the review app
site/            the website: plain HTML, CSS and JavaScript, with no build step
data/packs/      company packs; Larkmere is a fictional manufacturer
data/knowledge/  the reference product data
data/golden/     the answer keys
scripts/         sample package builders, downloads, export, deployment
docs/            the spec, the scorecards, the freeze record, deployment
tests/           mock mode, no network
CLAUDE.md        the rules this project is built under, for people and for the coding assistant
```

This is a copy of a private repository, so its history starts here.

## Limits

- It is built for water and wastewater equipment. Another industry needs its own product map, its own data and its own
  test packages, and none of that has been measured.
- It does not size equipment, price anything or decide whether to bid.
- In a large book, a section about something else is read only where it names the company's equipment. The brief and
  the letter list those sections, so an engineer can check the rest.
- The product data here is public or invented, so "complies" is never a promise. A real company would load its own
  guaranteed values.
- One review runs at a time, in the open service and in the API. More users would need a queue, workers and Postgres.
- Before real use it needs real packages labeled by proposal engineers, single sign-on with roles, and an audit trail
  kept outside the app.

## License and sources

All rights reserved. You may read the code and run it on your own computer to evaluate it. See [LICENSE](LICENSE).

The sample bids and Larkmere Process Equipment are fictional. The reference product data in `data/knowledge/` quotes
public literature, each row with its address and page, next to rows marked as synthetic. This project is not affiliated
with or endorsed by any manufacturer, city or engineering firm named in it.

Built by Hemanth Rayudu.
