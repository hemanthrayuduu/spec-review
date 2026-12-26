# Scorecards

The dev and test scorecards, kept as they came out. The test run used the frozen config in `docs/FREEZE.md`; since 2026-11-14 every real dev run is saved here and gated on the dev baseline.

| File | What it is |
|---|---|
| `dev-lakeview.json` | Dev set: synthetic Lakeview, the latest `eval dev`. It is run again after every change to the pipeline, and stamped with the digest of the code it was measured on. |
| `dev-baseline.json` | The dev baseline the no-regression check holds every real run to (`tests/test_no_regression.py`) |
| `tuning-2026-11.md` | Every tuning experiment since the test run, with what each one cost and whether it helped |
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
