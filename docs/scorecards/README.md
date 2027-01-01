# Scorecards

The dev and test scorecards, kept as they came out. The test run used the frozen config in `docs/FREEZE.md`; since 2026-11-14 every real dev run is saved here and gated on the dev baseline.

| File | What it is |
|---|---|
| `dev-lakeview.json` | Dev set: synthetic Lakeview, the latest `eval dev`. It is run again after every change to the pipeline, and stamped with the digest of the code it was measured on. |
| `dev-baseline.json` | The dev baseline the no-regression check holds every real run to (`tests/test_no_regression.py`) |
| `tuning-2026-11.md` | Every tuning experiment since the test run, with what each one cost and whether it helped |
| `filter-real-books.json` | How much of four development books reaches the model, measured by `scripts/check_filter.py` (reading and filtering only, no accuracy) |
| `test-cedar-falls.json` | Held-out test set: synthetic Cedar Falls, the single test run `20261102T022817Z` on 2026-11-02 |

**Read the test score with this in mind:**
- **Synthetic, same builder:** the test package is synthetic and comes from the same builder as the dev package (owner decision 2026-11-01, spec section 3).
- **Written after the freeze:** it was written after the freeze, and no pipeline ran on it before this run.
- **What it measures:** how well the frozen config generalizes to new synthetic text. It doesn't measure real-world accuracy.
- **Nothing tuned on it:** the fixes below are listed but not applied (Phase 4 rule).

## Results of the test run

Both columns use the setup frozen on 2026-11-01. The dev numbers have moved since: see [the last section](#2026-11-15-a-stronger-judge-and-the-baseline-since-then).

| Metric | Test (Cedar Falls) | Dev (Lakeview), same setup | Target (spec §9) |
|---|---|---|---|
| Pages | 120 (6 documents) | 154 (4 documents) | |
| Golden requirements | 140 | 232 | |
| Section filter recall | 1.0 | 1.0 | 100% |
| Pages an engineer still reads | 58% | 18% | |
| Silent drops | 0 | 0 | zero |
| Addendum changes applied / unparsed | 7 / 0 (3 addenda, including a reissued section) | 3 / 0 | |
| Candidate recall | 0.993 (1 miss) | 1.0 | |
| Requirement recall | 0.950 | 0.966 | |
| Mandatory requirement recall | **0.948** | 0.964 | at least 95% |
| Requirement precision | **0.162** | 0.702 | |
| Citation accuracy | 1.0 | 1.0 | at least 98% |
| Deadline / required form recall | 1.0 / 1.0 | 1.0 / 1.0 | 100% |
| Red flag recall | **0.857** (6 of 7) | 1.0 | |
| Traps caught | 7 of 7 (trap 5 is needs_engineer) | 7 of 7 | |
| Status accuracy, matched / all / grouped | 0.797 / 0.757 / 0.820 | 0.826 / 0.797 / 0.826 | |
| LLM calls, cost | 1,172 calls, $1.14 | 398 calls, $0 cached ($0.44 uncached) | |

**Two eval gates failed on the test run:** candidate recall (0.993, not 1.0) and red flag recall (0.857, not 1.0). The run exited non-zero, and the scorecard was saved before the gates were checked.

**Mandatory recall** is 0.948, just under the 95% target. The other targets were met.

## What the test run shows

1. **Precision collapses when filler sections mention the equipment.** 820 requirements were extracted against 140 golden ones. 461 of the extra ones come from three spec sections the filter kept but that are outside the manufacturer's scope:
   - 40 05 13 Process Piping and Valves: 184 extracted. It was kept because "clarifier" appears 27 times.
   - 31 23 00 Excavation and Fill: 146 extracted. "Clarifier" appears 24 times.
   - 46 71 33 Submersible Non-Clog Pumps: 131 extracted. It was kept by the process-division default (recall first, rule 8).

   On Lakeview the filler sections rarely named the equipment, so dev precision never showed this. RFP sections 1 and 2 (project description) add 47 more. Inside relevant sections, extraction still splits or keeps descriptive sentences: 129 against 51 golden in 46 61 23.
2. **Recall holds up.** Seven golden requirements were missed:
   - RFP 4.3, both halves: electronic submittal and one printed original;
   - RFP 8.3 (payment) and 8.4 (insurance);
   - 00 21 13 4.3 (approved-equal request content);
   - 00 73 00 1.1 (liquidated damages);
   - the reissued 46 43 13 2.02.C (drive motors).

   The single candidate miss is in the reissued section too (46 43 13 2.05.A).
3. **Addenda held.** Three addenda were applied with nothing unparsed: two date changes, a replacement, a deletion, a revision, an added paragraph, and a reissued section.
4. **Status accuracy is within the dev range.** It is 0.797 over matched requirements; dev is 0.826, with run-to-run variation of about ±0.03.

   Of the 34 wrong statuses, the most common are needs_engineer predicted as not_applicable (5) and clarifications predicted as needs_engineer (3). Trap 5, the nitrogen limit that only public claims cover, came out needs_engineer as designed.
5. **A red flag was missed:** a sole-source clause ("no substitutions will be considered") matches none of the named-manufacturer patterns.

## Suggested fixes (not applied; for after Phase 4)

1. **Filter:** a section that only mentions a product line in its body should count for less than one that names it in its title or in Part 2. Weight mentions by section length, or keep such sections for the engineer to see but leave them out of extraction. A section kept only by the process-division default should get the same treatment.
2. **Extraction:** skip project-description and scope statements in RFP introductions, and tighten the splitting rule inside equipment sections. This is the same precision gap dev showed at 0.70.
3. **Reissued sections:** find out why 46 43 13 2.05.A was not a candidate and why 2.02.C was not extracted in the reissued section.
4. **Red flags:** add "no substitution(s)" and "sole source" to the named-manufacturer patterns.
5. **Status:** look at the needs_engineer and not_applicable boundary for RFP procedural requirements, such as proposal format and listing installations.

## 2026-11-14: re-baseline under the comply rule

The owner's comply rule (design 2026-11-14, section 6.1): a draft says "comply" only when a guaranteed capability row settles it, and a typical value drafts "comply with clarification" that states the value. Four Lakeview dev labels changed under it: 46 21 00 2.01.B and 2.01.C, and 46 61 00 2.04.D and 2.05.E.

| Run | Judge prompt | Status accuracy (224 matched) | Wrong "comply" calls | Cost |
|---|---|---|---|---|
| `20261101T203016Z` (Phase 4, old rule and labels) | `judge_v4` | 0.8259 | 2 | $0 (cached) |
| `20261114T214719Z` | `judge_v5` (the rule in the prompt), fresh replies | 0.7545 | 7 | $0.33 |
| `20261114T215143Z`, then `20261114T215331Z` (the baseline) | `judge_v4`, the rule enforced in code | 0.8259 | 2 | $0 (cached) |

- **The rule in code.** With `judge_v4`, `enforce()` turned 5 "comply" results resting only on typical rows into "comply with clarification", each stating the value and its source ("Typical value, not a guarantee: …"). The 3 of them that are labeled match their labels (46 21 00 2.01.B and 2.01.C, 46 61 00 2.04.D); the other 2 are extracted sentences in 46 61 00 1.05.B with no label.
- **`judge_v5`.** 18 items turned wrong and 2 turned right, in every direction. Wrong "comply" calls rose from 2 to 7, which is 17% of its comply calls; the design's target is at most 5% overturned. The code downgrade never fired, because the prompt already answered "comply with clarification".
- **The decision (plan 1, Task 6 ruling; the owner can override).** `judge_v4` stays active, and the rule lives in `settles_comply()` and `enforce()`. `judge_v5.md` stays in the repo, measured and not adopted. Its replies are cached, so switching costs $0.
- **Caveat.** The `judge_v4` numbers come from cached replies, while `judge_v5` ran on fresh replies. A fresh `judge_v4` run would show how much of the gap is sampling variance.

## 2026-11-15: a stronger judge, and the baseline since then

The judge moved to gpt-5.1 with `judge_v9`. On Lakeview, status accuracy went from 0.8259 to **0.8929** with three votes per requirement (0.8839 with one, which is what the app uses). That is the dev baseline every later change is held to. The held-out test was not run again, so its 0.797 still describes the earlier setup. [The tuning log](tuning-2026-11.md) has every round.

## 2026-12-29: reading less of what is not ours

The first finding of the test run was that sections about something else are read in full when they mention the equipment, or by default when they sit in a process division. Real plant books show the same, mostly through the default. Since this change such a section is read only in the paragraphs that name the company's equipment ([spec section 8.5](../PROJECT_SPEC.md)). It was built on the development books below, never on Cedar Falls.

| Book | Sections | Read in full | Read in part | Not read | Sentences to the model before | After |
|---|---|---|---|---|---|---|
| Tulsa Haikey Creek, 559 pages, real | 40 | 4 | 36 | 0 | 10,623 | 792 |
| Wheeling, 341 pages, real | 49 | 30 | 5 | 14 | 4,196 | 3,034 |
| Mountain Regional, 577 pages, real, one membrane purchase | 56 | 54 | 0 | 2 | 11,370 | 11,370 |
| Lakeview, 154 pages, the scored practice bid | 19 | 16 | 0 | 3 | 349 | 349 |

- **These are amounts read, not accuracy.** The real books have no labels. Every Lakeview metric is the same as before.
- **What was skipped was read by hand (by Claude, not by an engineer):** 40 random skipped sentences from Tulsa and 40 from Wheeling. None was one a supplier of our equipment has to answer.
- **A second look, at the 59 skipped sentences that speak of "all equipment",** found one that covers the whole plant: Tulsa 40 90 00, 2.06.A, a label with a tag number on every device. It is still skipped, and the brief names that section as read in part.
- **One gap was closed because of this reading:** a section whose title says it is general to all equipment ("Equipment General Provisions") is now read in full. None of the four books has one.
- **An independent code review then found seven gaps, all closed before any real check ran.** Four could have hidden a requirement: a section mostly about our equipment under an unfamiliar name, a title that runs over two lines, a paragraph that names our equipment only by its section number, and a heading or lead-in that names it above the list. One would have put a false promise in the bid letter: it accepted "all other requirements" of sections nobody had read. The letter now lists those sections as not covered.
- **The check's "no problems" is not independent evidence.** `scripts/check_filter.py` finds our sections with the same functions as the rule itself. It catches a section of ours that is not read in full, not a section the rule fails to recognize as ours.
- **What still lists too much:** inside the sections that are ours, the tool splits and keeps descriptive sentences (Lakeview precision 0.70), and Wheeling's bidding terms are 2,157 of its 3,034 sentences.

## 2026-12-30: the first check on real bids

The City of San Luis, Arizona published two purchase requests and the manufacturers' written exceptions to them. A clause a manufacturer objected to or commented on is a clause the tool has to list, so the answer key comes from the manufacturers and not from us. The key ([san_luis.json](../../data/golden/real/san_luis.json), 14 clauses) was fixed before the run. Each request ran once, on the pipeline at the tag `real-check-freeze`. The raw result is in [real-checks.json](real-checks.json).

| Request | Pages | Clauses in the key | Listed | Items listed in all | Cost |
|---|---|---|---|---|---|
| Headworks (screens and grit) | 24 | 12 | 11 | 411 | $1.93 |
| Membranes | 32 | 2 | 2 | 497 | $1.00 |

- **Read 13 of 14 with care.** Fourteen clauses are few. The tool also turned about 70% of the flagged sentences into items, so a clause would often be listed by chance alone. This shows that it rarely loses a clause, not that it picks well.
- **The missed one was cut in half.** The PDF breaks "Performance data provided shall / be guaranteed for the duration of the warranty period" over two lines of different width, and the tool did not join them. It listed the first half, which says nothing. At least 21 of the 908 items stop in the middle of a sentence like this. A fix was built afterwards on the development books, not on this result ([below](#2026-12-30-sentences-cut-in-two)). The requests were not run again, so whether this clause is whole now is not known.
- **The statuses were not scored.** They were judged against an invented company's data. The spending limit also stopped the judging of the second request: 321 of its 497 items were left for an engineer. Finding the clauses comes before judging and was complete.

### The Manor plant book: which sections it reads

The second check asks whether the tool picks the right sections of a real 660-page book, the wastewater plant expansion of Manor, Texas. It reads and filters only, so it cost nothing. The labels ([manor_sections.csv](../../data/golden/real/manor_sections.csv)) were set by Claude from the titles in the book's own table of contents, and the owner approved them before the run. In November the reader and the section splitter had been tried on this book. What the filter decides on it had never been looked at.

| Label | Sections | Read in full | Read in part | Not read | Not in the book |
|---|---|---|---|---|---|
| Ours | 4 | 3 | **1** | 0 | 0 |
| Unsure | 2 | 0 | 2 | 0 | 0 |
| Not ours | 66 | 4 | 20 | 41 | 1 |

- **One of our four sections was not read in full: Gravity Thickener Equipment (46 71 13).** Only 3% of its text was read. The product words include "thickener mechanism", and this title says "thickener equipment", so the tool took it for a section about something else. **Before the December change it would have been read in full.** The brief and the letter name it as read in part, so an engineer can see it, but the tool did not list its requirements.
- **Four sections that are not ours were read in full.** Air barriers have "membrane" in the title. Disc cloth filters and airlift pumps have section numbers that the product map gives to membranes and aeration. The blower section is named by the airlift pump section.
- **Sentences to the model: 8,524 before the December change, 4,252 in this check.**
- The 26 bidding and general sections are counted apart, because every supplier reads them. All were read in full; nine of them are documents inside the front pages, which the tool keeps as one section.
- **Fixed the same day, by the owner's decision.** Division 46, water and wastewater equipment, is now always read in full when the company has a product there. The numbers above stay as the result of the check. Manor is a practice book from now on, so what it shows after the fix is no test: all four sections of ours in full, and 5,603 sentences. The fix costs 170 more sentences on Tulsa and 579 on Wheeling, which the first table of this change already includes.

## 2026-12-30: sentences cut in two

A new paragraph starts where the space above a line is clearly wider than the page's normal line spacing. That spacing was the tightest gap on the page, so one odd pair of lines was enough to spoil it: two labels side by side in a form, the parts of a formula, or a side note in another font. On such a page every wrapped line became its own item. Now only lines that really stand under each other count, and of those the ones as tall as the page's running text.

Counted on the development books: places where a line stops without punctuation and the next piece starts with a small letter.

| Book | Before | After |
|---|---|---|
| Tulsa Haikey Creek | 19 | 3 |
| Wheeling | 26 | 23 |
| Mountain Regional, specs | 2 | 2 |
| Mountain Regional, contract and specs | 64 | 18 |
| Manor | 9 | 9 |
| Lakeview, the scored practice bid | 0 | 0 |
| All | 120 | 55 |

- **The 55 left were read one by one (by Claude, not by an engineer).** None is an ordinary specification sentence. They are blanks in forms, scanned bond and insurance pages, page footers, drawing labels and one two-column checklist (Manor page 169).
- **Nothing that was whole is split now.** Some short labels on drawings and forms are joined that used to stand alone.
- **The count is a lower bound.** It does not see a sentence cut before a capital letter or across two pages.
- **Lakeview's blocks did not change,** so its accuracy is the same. The sentence counts of the real books moved by one or none: Tulsa 10,622 and Mountain Regional 11,369 before the reading rule, 792 and 3,034 still reach the model from Tulsa and Wheeling.

## 2026-12-31: a shorter list

An engineer who opens a review wants the requirements for the company's own equipment. Two things stood in the way: contract terms and project rules in the same list, and background text listed as requirements.

**The first is solved by sorting, not by dropping.** Every item now carries the part of the bid it comes from, and the review opens on "Our equipment". These sections are also judged first, so a spending limit is reached in the contract terms and not in the equipment. Sentences that reach the model:

| Book | All | Our equipment | Other sections | Project rules | Bid and contract |
|---|---|---|---|---|---|
| Tulsa Haikey Creek | 792 | 201 | 589 | 0 | 2 |
| Wheeling | 2,923 | 270 | 607 | 832 | 1,214 |
| Manor | 5,603 | 1,171 | 1,677 | 2,324 | 431 |
| Mountain Regional | 11,369 | 2,198 | 7,137 | 892 | 1,142 |

- **Wheeling was given as 3,034 above.** That count includes 111 lines of tables of contents, which are set aside before the model sees them.
- **"Our equipment" follows the product words, and those miss some titles.** On Manor it leaves out the Gravity Thickener section (218 sentences), which is ours, and holds two sections that are not, disc cloth filters and airlift pumps (607 of its 1,171). So the first page names every other water equipment section (Division 46) that was read in full, as one that may also be ours: eight on Manor, two on Wheeling, one on Tulsa. Counting them all as ours would have made Wheeling's first page three times as long.

On Lakeview 238 of the 319 items are in "Our equipment", and 186 of those (78%) are in the answer key. For the whole list it is 224 of 319 (70%). Nothing is removed: the accuracy of the pipeline is the same as before.

**The second is not solved.** The model was told what is a requirement and what is background, in three wordings. The rule was set before the first run: adopt one only if recall and mandatory recall do not drop and precision reaches 0.85.

| Wording | Items | Precision | Recall | Mandatory recall | Result |
|---|---|---|---|---|---|
| `extract_v2`, in use | 319 | 0.702 | 0.9655 | 0.9638 | stays |
| 1. A list of the kinds that are no requirement | 180 | 0.956 | **0.741** | **0.742** | rejected |
| 2. "Shall", instructions and values always count, only informing text goes | 258 | 0.864 | **0.9612** | **0.9593** | rejected, by one requirement |
| 3. The same, placed under the rule about dispositions | 304 | **0.740** | 0.9698 | 0.9683 | rejected |

- **Wording 1 used the list as an excuse.** "Shall be Type 316 stainless steel" was set aside as "a standard".
- **Wording 2 set aside no labeled requirement.** It lost two matches because it filled in a value or a unit differently ("1 hp, 460 volts, 3 phase" without a value) and found one more. That is within what any new wording changes by chance, but the rule was the rule. It is the place to start if this is tried again, with more than one scored bid to judge it on.
- **Only the listing step ran, on Lakeview alone.** The three runs cost $0.36. No real bid was read with the new wordings.
- **A rule in code for the lines of a standards list was looked at and not built.** They are about 20 of Lakeview's 95 extra items, but under 2% of the sentences in our sections of four real books. It would have raised this score and changed little on a real bid.

