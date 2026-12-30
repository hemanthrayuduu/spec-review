# Company packs

A pack is everything the tool knows about one manufacturer. Point the tool at a pack and it checks a bid against that
company's products, and puts the company's name on the letter.

| File | What it holds |
|---|---|
| `company.json` | `name`, `about`, and `fictional` (true for demo companies: the letter then says so). Required: without it the tool refuses the folder. |
| `capabilities.csv` | one row per product line and parameter: the value, its `basis` (`guaranteed`, `typical` or `claim`), and the sheet it comes from |
| `past_exceptions.csv` | past bid exceptions and how they were answered |
| `product_map.yaml` | optional: the company's product lines, and the spec sections and words that belong to each. Without it the built-in lines apply: screens, clarifiers, aeration, biological treatment, membranes and PFAS treatment. In a large book the words also decide which paragraphs of other sections are read, so list every name your equipment goes by. |

```
KNOWLEDGE_DIR=data/packs/larkmere uv run specreview run <package_dir>
```

The product map decides which sections of a bid are read, so a company outside those six lines needs one. For a
generator maker:

```yaml
product_lines:
  generators:
    section_prefixes: ["26 32"]
    keywords: ["engine generator", "standby power"]
```

The sections every supplier must read (instructions to bidders, bid forms, submittals, warranties) are always included.
Check a pack with `KNOWLEDGE_DIR=<folder> uv run specreview knowledge check`. The accuracy figures in this repository
were measured on the built-in lines only.

- **`larkmere/`** is a fictional company: 64 fictional capability rows and 20 fictional past exceptions, taken from the
  fictional rows of `data/knowledge/`. No row comes from a real manufacturer.
- **Your own:** copy `larkmere/`, replace the rows with your data, add a product map if you need one, and set
  `"fictional": false`. A comply needs a `guaranteed` row; a `typical` value gives a clarification that states it.
- Packs hold one company's data. Keep a real company's pack out of this repository (CLAUDE.md rule 1).
- With `PROVIDER_SEARCH=azure` a pack has an Azure AI Search index of its own, named after its folder (`idx-larkmere`).
  Build it with `KNOWLEDGE_DIR=<folder> uv run specreview knowledge build`, and again after any change to the rows. If
  the index is missing or out of date the pack is searched in memory, which finds the same rows, and the run says so.
