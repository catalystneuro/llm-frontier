# LLM Frontier

This repository tracks how cheaply a given level of large language model capability can be bought, and how that price changes over time. Every three hours it reads Artificial Analysis's Progress Index and measured cost per Intelligence Index task for every model they benchmark, merges the result into a cumulative history, and rebuilds two artifacts: the JSON that the dashboard at [llm-frontier.catalystneuro.com](https://llm-frontier.catalystneuro.com/) renders, and an Atom feed of frontier advances.

The background, the method, and the argument for why the cheap end of the range matters are in the post [What Happens When the Cost of Intelligence Drops 100x](https://catalystneuro.com/blog/cost-of-intelligence-drops-100x/).

## Outputs

| File | Contents |
|---|---|
| `data/history.json` | Cumulative per-model record: release date, creator, open weights flag, retired flag, Progress Index, and every observed `(date, cost, Intelligence Index)` |
| `data/price-events.json` | Hand-maintained price changes from before nightly observation began |
| `data/overrides.json` | Hand-maintained corrections to upstream fields, currently the open weights flag; applied to the outputs, never to the history |
| `data/decision-history.json` | Cumulative record of the Decision Index contestants, in the same shape as the history; costs are USD per 1,000 tasks |
| `data/eras.json` | Hand-declared index era boundaries: dates on which the source recomposed the Intelligence Index, breaking comparability of measured costs |
| `data/decision-eras.json` | The same for the Decision Index, which is versioned separately |
| `build/llm-frontier.json` | What the dashboard renders: model rows, frontier snapshots, tier records, halving times, and frontier advances |
| `build/feed.xml` | Atom feed of the last 60 frontier advances, on the Progress Index; `build/feed-intelligence.xml` is the same on the Intelligence Index |
| `build/images/advances/` | A 1200x630 social card per advancing model per date, reasoning levels grouped, named `{date}-{base model}.png`; capability advances get theirs under `advances/{capability}/` |
| `build/images/frontier-card.png` | A social card of the current frontier, for the dashboard page's link preview |

The dashboard itself lives in `site/` and is served from this repository via GitHub Pages at [llm-frontier.catalystneuro.com](https://llm-frontier.catalystneuro.com/): a deploy workflow copies `site/` and the `build/` artifacts into the Pages tree on every push that touches them, and the update workflow redeploys after each data commit. Every same-repository pull request gets a live preview of the site at `/previews/pr-<number>/`, linked by a sticky comment on the PR and removed when it closes. The old catalystneuro.com/llm-cost-frontier URLs redirect here.

The dashboard script draws every number from the data file, so the deploy also runs `python -m llm_cost_frontier.prerender` on the assembled site: it writes the metric tabs, the tier tables, and the first page of advances into the pages as plain HTML (the script redraws the same markup on load), stamps the data's date into each page's structured data, writes a static page per model under `/models/` (score, cost, frontier standing, capability scores, price history), and writes `sitemap.xml` from the pages that exist. A reader without JavaScript, such as a crawler or a link preview, then sees the numbers. `site/robots.txt` keeps crawlers out of the pull request previews.

## Method

The [model leaderboard](https://artificialanalysis.ai/leaderboards/models) on artificialanalysis.ai embeds a row for every model they currently list, including `intelligenceIndexCostPerTask`, the average billed cost to run one task from their evaluation suite with the input, reasoning, and answer tokens the run actually used. The updater fetches that page, parses the rows, and merges them into the history. A row has no slug of its own, so a model already in the history is matched by Artificial Analysis's id for it (stored as `aa_id`) or by its name, and a new model's slug and release date are read from its release's page.

The default Overall score is the [Artificial Analysis Progress Index](https://artificialanalysis.ai/methodology/progress-index), which is on one scale for models of any age. It is not on the leaderboard, so the updater reads it from the release pages: a new release's page at once, and every release's page again about every two days, since a refit of the index can move older models. The latest value (`progress_index` in the history) applies to every date. If the scores move by a median of more than 3 points the run stops; after checking that the source released a new version, run once with `--refresh-progress` to read every page and accept the shift.

A switch on the Overall tab changes the score to the [Intelligence Index](https://artificialanalysis.ai/evaluations/artificial-analysis-intelligence-index), and the dropdown beside the switch selects its version. Each version has its own scale, so these scores are kept as they were measured on each date, and the tiers (30, 40, 50 and 60) compare models only within a version. `overall_output` derives both scores' records and advances; the Intelligence Index's are under `intelligence` in the output, in `build/feed-intelligence.xml`, and in `build/images/advances/intelligence/`. The view can be linked as `#intelligence`.

Until November 13, 2026 the updater read the full comparison dataset that every model page embedded, which also covered models Artificial Analysis had deprecated. That dataset has since moved into a separate encrypted file, which the updater does not read. The leaderboard lists only the models that are not deprecated, so a deprecated model is now marked retired.

Beyond the aggregate Progress Index, the updater also records a set of per-capability scores from the same payload, each chosen because it maps onto a class of application better than the aggregate does: Terminal-Bench 2.1 (agentic coding), the Agentic Index (tool use), AA-LCR (long context), IFBench (instruction following), Omniscience (factual recall with hallucinations penalized), GPQA Diamond (scientific reasoning), GDPval-AA (office work products), and MMMU-Pro (multimodal input). The dashboard renders these as tabs that switch the vertical axis of the frontier chart. Capability scores are stored as their latest measured values; only prices are tracked over time. Metrics measured for only a small fraction of models (LiveCodeBench, AIME) are left out.

The Artificial Analysis [Decision Index](https://artificialanalysis.ai/evaluations/artificial-analysis-decision-index) gets a tab of its own. It is not a field of the main payload: its own page lists its own contestants (language models and dedicated decision models, which return a probability for every option in one call) with their own measured cost and time per task. The updater reads that page too, keeps `data/decision-history.json`, and runs the same frontier, record, and advance derivations on it, with costs per 1,000 tasks. Its cost records are kept at fixed tiers of 60, 65, 70 and 75, the band its live contestants occupy. Decision models have no published release dates, so every contestant is dated by its first observation (from October 19, 2026). The Decision Index is versioned separately from the Intelligence Index, so its recompositions are declared in `data/decision-eras.json` (v2.0 began on November 7, 2026; v2.1, observed from November 11, is a point release that continues the same era) and handled like the main eras described below. A failed read of that page does not fail the run: the tab keeps its last good data and the update workflow opens an issue.

Three properties follow from keeping a history instead of a snapshot:

- **Models that leave keep their data.** When a model leaves Artificial Analysis's leaderboard, because they deprecated it or stopped benchmarking it, its observations stay and it is marked retired, so the record only grows.
- **Prices are dated.** An observation is appended whenever a model's cost or index changes, so a price cut is dated to when it was observed instead of being back-dated to the model's release. Frontier snapshots and tier records use the price in effect on each date.
- **Advances are derived, not curated.** A frontier advance is any date on which the Pareto frontier of (higher index, lower cost) changed, whether through a release or a price change. Each one records the index range the model took over, the models it took that range from, any tier cost record it set, and whether it pushed the ceiling.

Observation began on August 19, 2026. Before that date the only value available is a model's price at first observation, indexed by its release date, except for the price events recorded by hand in `data/price-events.json`. Earlier cuts that are not recorded make older points look cheaper than they were, which understates the collapse and dates it too early.

When the source recomposes the Intelligence Index, as it did on September 5, 2026, the tasks that cost is measured on change, so measured costs before and after the change are not comparable. Progress Index scores are not affected. Such a change is declared by hand as an era in `data/eras.json`. Records reset at the boundary, a model's first re-measurement on the new tasks is not reported as an advance, and models never measured on the current tasks compete only in the eras they were measured in. The current view puts every cost on the current version (`rebased_models`): a model measured on both sides of a boundary is scaled by its own cost ratio across it. On the Progress Index, whose scores are comparable over time, models never measured on the current version are converted with the median ratio of those that were, and on dates since that version began they are drawn faded and left off the frontier. Collapse and halving figures come from the same series. A date on which the measured cost moved by more than 10% for a large share of models at once is treated as a re-measurement of the evaluation suite rather than a wave of price changes, and produces no advances. The updater refuses to merge a fetch whose live set shrank by more than 30% or whose median index shift exceeds 2 points unless an era within a week of the run date has been declared, so the next recomposition stops the pipeline for a human decision instead of merging silently. The Decision Index fetch has the same median-shift guard against `data/decision-eras.json`.

Free and promotional endpoints with a measured cost of zero are excluded, since they distort the cost axis.

## Usage

The updater is standard library only, so it needs no dependencies to run:

```bash
PYTHONPATH=src python -m llm_cost_frontier            # fetch, merge, rebuild
PYTHONPATH=src python -m llm_cost_frontier --offline  # rebuild from the stored history
```

Or install it and use the console script:

```bash
pip install git+https://github.com/catalystneuro/llm-frontier
llm-cost-frontier --help
```

Paths and the feed's base URL are options, so the tool can write wherever you want:

```bash
llm-cost-frontier --history data/history.json --out build/llm-frontier.json \
                  --feed build/feed.xml --site https://example.org
```

A run refuses to rewrite the history if it parses fewer than 50 live models, which guards against a change in the source page's layout quietly emptying the dataset.

The test suite runs offline. The unit tests need only pytest and cover the payload parsing, the history merge, the frontier derivations, and the output assembly, checking invariants against the repository's real data so they keep passing as the data grows. A second suite drives the assembled site in a headless browser (`pip install playwright && playwright install chromium`), asserting a clean console, working tab and era switching, and phone-width behavior including rotation; it is skipped when playwright is absent. `.github/workflows/test.yml` runs both on every pull request and push to main.

```bash
pip install pytest
pytest
```

## Advance Cards

Each frontier advance also gets a 1200x630 PNG suitable for social sharing: the scatter of every model as it stood on the advance date, the frontier before and after, and the advancing model highlighted, with the region it took from the previous frontier shaded. Reasoning levels of the same base model that advance on the same date share one card, so a release that lands three variants on the frontier produces one image, not three. The shaded region and the dashed line show the frontier as it would stand without that model's change, so on a date with several advancing models each card credits only its own model. Because the state is reconstructed as of the advance date, a card never changes once rendered, so the renderer skips existing files and only new advances cost anything on the nightly run. This is the one part of the pipeline that needs a dependency:

```bash
pip install matplotlib
PYTHONPATH=src python -m llm_cost_frontier.render           # render new cards
PYTHONPATH=src python -m llm_cost_frontier.render --force   # re-render everything
```

## Schedule

`.github/workflows/update.yml` runs the updater every three hours, at 17 minutes past the hour (GitHub delays scheduled runs most at the top of the hour), commits `data/history.json` and the build artifacts when they change, and then redeploys the site. A failed run opens a `pipeline-failure` issue (or adds to the open one), and the next successful run closes it; while updates are stuck, the dashboard shows a staleness note once its data file was last deployed more than 15 hours ago. The workflow can also be run by hand from the Actions tab.

## Caveats

The Progress Index is one estimate drawn from many evaluations, so two models with the same score may behave differently on a particular task. Cost per task is measured on a reasoning heavy evaluation suite with long prompts; a chat workload with short prompts would scale differently across models. Prices are what buyers pay, which says nothing about what inference costs the provider.

## License

BSD 3-Clause. Data is derived from [Artificial Analysis](https://artificialanalysis.ai/), whose terms govern its use.

## Citing

The site's [about page](https://llm-frontier.catalystneuro.com/about/) has a suggested citation, and `CITATION.cff` carries the same information for GitHub's "Cite this repository" button. Cite the date you read the site, since the numbers change every few hours, and credit Artificial Analysis as the source of the measurements. Events that changed how the numbers should be read (index recompositions, gaps, corrections) are logged in the site's [data notes](https://llm-frontier.catalystneuro.com/notes/), in `site/notes/index.html`; add an entry there when one happens.
