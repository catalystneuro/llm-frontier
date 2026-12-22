"""Track the Pareto frontier of LLM capability against measured cost per task.

The model leaderboard on artificialanalysis.ai embeds a row for every model it
currently lists, including the measured cost per Intelligence Index task. The
capability score is the Artificial Analysis Progress Index, which is on one
scale for models of any age and is read from each release's own page. This
module fetches those pages, merges them into a cumulative history, applies
known price events, and writes the JSON and Atom feed that the
dashboard at llm-frontier.catalystneuro.com renders.

The history keeps every observed (date, cost, index) per model, appending an
observation whenever a value changes. Snapshots and tier records use the cost in
effect on each date, so price changes that happen after a model's release are
dated to when they were observed instead of being back-dated to the release.
Models that leave the live set keep their observations and are marked retired.

Standard library only, so it runs unattended in GitHub Actions.
"""
import argparse
import datetime as dt
import json
import math
import os
import re
import statistics
import time
import urllib.request
import zlib
from pathlib import Path

DEFAULT_HISTORY = Path("data/history.json")
DEFAULT_EVENTS = Path("data/price-events.json")
DEFAULT_OVERRIDES = Path("data/overrides.json")
DEFAULT_ERAS = Path("data/eras.json")
DEFAULT_DECISION_HISTORY = Path("data/decision-history.json")
DEFAULT_DECISION_ERAS = Path("data/decision-eras.json")
DEFAULT_OUTPUT = Path("build/llm-frontier.json")
DEFAULT_FEED = Path("build/feed.xml")
DEFAULT_SITE = "https://llm-frontier.catalystneuro.com"
FEED_ENTRIES = 60

# The public model leaderboard. Its page data carries one row per model the
# source currently lists, which leaves out the models it has deprecated. Until
# November 2026 any model page embedded the full comparison dataset, deprecated
# models included; the source then moved that dataset into a separate encrypted
# file, which this updater does not read.
SOURCE_PAGE = "https://artificialanalysis.ai/leaderboards/models"
# A release's own page. It lists every reasoning level of the release with its
# id, slug, release date and Progress Index, so it is read once for a release
# that is new, and again in rotation to pick up refits of the Progress Index.
MODEL_PAGE = "https://artificialanalysis.ai/models/"
# The Overall score. The Intelligence Index is recomposed every few months and
# its versions are not comparable; the Progress Index is the source's item
# response theory estimate of capability on one scale over time, and the one
# its own cost-over-time charts set thresholds on. The tiers are those charts'.
PROGRESS_NAME = "Progress Index"
PROGRESS_VERSION = "v1"
PROGRESS_URL = "https://artificialanalysis.ai/evaluations/artificial-analysis-progress-index"
TIERS = [200, 240, 260, 280, 300, 320, 340]
# The other Overall score. Each version is on its own scale, so its tiers
# compare models within a version, not across versions.
INTELLIGENCE_TIERS = [30, 40, 50, 60]
INTELLIGENCE = {"key": "intelligence", "label": "Intelligence Index", "metric": "Intelligence Index", "percent": False,
                "url": "https://artificialanalysis.ai/evaluations/artificial-analysis-intelligence-index",
                "page": "#intelligence"}
# Release pages are re-read in this many groups, one group per three-hourly
# run, so each is read about every two days.
PROGRESS_GROUPS = 16
# A median move this large across the models re-read in one run is a new
# version or a rescaling of the Progress Index, not a refit.
PROGRESS_MAX_SHIFT = 3.0
PROGRESS_MIN_COMPARED = 8
# A capability field that vanishes from the live rows stops the update when at
# least this many live models had it (a rename); below that the source has been
# winding the evaluation down, and the tab keeps its archives.
MIN_CAPABILITY_LIVE = 10
# The Decision Index's cost record tiers are fixed at 60 to 75 in steps of five,
# the band its live contestants occupy (about 58 to 77 under v2.1).
DECISION_TIERS = [60, 65, 70, 75]
SNAPSHOT_COUNT = 8
SNAPSHOT_MONTHS = 2
# A price change on a model already on the frontier is only reported as an
# advance when it moved by at least this much, so sub-cent wiggles from
# nightly cost measurement don't flood the advances list and the feed.
MIN_PRICE_MOVE = 0.02      # a price change on the frontier is news at 2 cents...
MIN_PRICE_MOVE_REL = 0.20  # ...or at 20%, so cheap models' cuts still register
# A date on which the measured cost moved by more than 10% for many models at
# once is a re-measurement of the evaluation suite, not a wave of price
# changes, and produces no price-change advances. September 7, 2026, when 129
# models moved together days after the v4.3 recomposition, is the archetype.
MASS_MOVE_MIN = 6
MASS_MOVE_FRACTION = 0.15
# A new index's measurements settle over its first days (v4.3 was first
# measured on September 5 and revised en masse on September 7). An era's
# baseline snapshot uses the last mass re-measurement within this many days
# of the era's start, so baselines compare against settled values.
SETTLE_DAYS = 7

# Per-capability metrics read from the same payload, each chosen because it
# translates to a class of application better than the aggregate index does.
# "field" names the metric on a leaderboard row: a key of the row itself or of
# its "scores" object.
# "percent" metrics arrive as 0-1 fractions and are stored as 0-100. An "elo"
# metric arrives as a raw rating and is first normalized as
# clamp((Elo - offset) / span), the mapping the source used for its own
# normalized field before dropping it. Metrics
# measured for only a small fraction of models (LiveCodeBench, AIME) are left
# out. The blurb is shown on the dashboard when the capability's tab is active.
CAPABILITIES = [
    dict(key="coding", url="https://artificialanalysis.ai/evaluations/terminalbench-v2-1", field="terminalbench-2-1", label="Coding", metric="Terminal-Bench 2.1", percent=True,
         blurb="Completion rate on Terminal-Bench 2.1: real software engineering tasks run agentically in a terminal. The axis to watch when picking a model for a coding assistant or an autonomous software agent."),
    # agenticIndex was removed when AA recomposed the index (v4.3, September
    # 2026); AutomationBench-AA is its successor for tool use and multi-step
    # task completion. The key stays "agentic" so the tab and links carry over.
    dict(key="agentic", url="https://artificialanalysis.ai/evaluations/automationbench-aa", field="automationbench-aa", label="Agentic Tool Use", metric="AutomationBench-AA", percent=True,
         blurb="Score on AutomationBench-AA, Artificial Analysis's benchmark of tool calling and multi-step task completion, which replaced their Agentic Index in September 2026. Relevant for models that orchestrate tools and workflows rather than answer single prompts."),
    dict(key="longcontext", url="https://artificialanalysis.ai/evaluations/artificial-analysis-long-context-reasoning", field="artificial-analysis-long-context-reasoning", label="Long Context", metric="AA-LCR", percent=True,
         blurb="Accuracy on AA-LCR, Artificial Analysis's long context reasoning suite, which requires answers grounded in roughly 100k tokens of source material. Relevant for document analysis, retrieval pipelines, and codebase-scale prompts."),
    dict(key="instruction", url="https://artificialanalysis.ai/evaluations/ifbench", field="ifbench", label="Instruction Following", metric="IFBench", percent=True,
         blurb="Accuracy on IFBench, which checks precise compliance with constraints on the output. Relevant for structured output, templated generation, and any pipeline that parses what the model returns."),
    dict(key="knowledge", url="https://artificialanalysis.ai/evaluations/omniscience", field="omniscience", label="Factual Recall", metric="AA Omniscience", percent=False,
         blurb="Artificial Analysis's Omniscience index: factual recall with hallucinated answers penalized, on a scale from -100 to 100, where zero means as many hallucinated answers as correct ones. Relevant for question answering and customer-facing assistants, where a made-up answer is worse than no answer."),
    dict(key="science", url="https://artificialanalysis.ai/evaluations/gpqa-diamond", field="gpqa-diamond", label="Scientific Reasoning", metric="GPQA Diamond", percent=True,
         blurb="Accuracy on GPQA Diamond, graduate-level science questions written to resist lookup. Relevant for research assistance and technical question answering."),
    dict(key="knowledgework", url="https://artificialanalysis.ai/evaluations/gdpval-aa", field="gdpval-aa-normalized", elo=(500, 2000), label="Knowledge Work", metric="GDPval-AA", percent=True,
         blurb="Artificial Analysis's automated grading of GDPval deliverables: documents, spreadsheets, slides, and analysis drawn from real occupational tasks. Relevant for office work products beyond chat."),
    dict(key="multimodal", url="https://artificialanalysis.ai/evaluations/mmmu-pro", field="mmmu-pro", label="Multimodal", metric="MMMU-Pro", percent=True,
         blurb="Accuracy on MMMU-Pro, college-level problems that require reading images, diagrams, and figures. Relevant for applications with visual input."),
]

# The Decision Index is not a field on the model rows above: Artificial
# Analysis publishes it on its own page, for its own contestant set (language
# models and dedicated decision models, which answer every question in one
# call with a probability for each option), with its own measured cost and
# time per task. It gets a separate history, its own cost axis, and its own
# eras (data/decision-eras.json: the Decision Index is versioned separately
# from the Intelligence Index), but the same frontier, record, and advance
# derivations as every other tab. Its
# costs are a few thousandths of a cent per task for the cheapest models, too
# small for the six-decimal rounding the rest of the pipeline uses, so they
# are stored and shown per 1,000 tasks.
DECISION_PAGE = "https://artificialanalysis.ai/evaluations/artificial-analysis-decision-index"
DECISION_COST_SCALE = 1000
DECISION_MIN_LIVE = 10
DECISION = dict(key="decision", url=DECISION_PAGE, label="Decisions", metric="Decision Index", percent=False,
                own=True, unit="per 1K tasks",
                blurb="Artificial Analysis's Decision Index, a composite of document decision, tool calling, knowledge, reasoning, and consistency questions answered by choosing from a fixed set of options. It compares language models with dedicated decision models, which return a probability for every option in one call. Unlike the other tabs, the cost axis is the measured cost of Decision Index tasks, per 1,000 tasks, so models that are not language models can compete. Relevant for routing, moderation, triage, and any pipeline step that picks one label from a list.")
# Every page beside the overall index: the capabilities, then the Decision Index.
METRIC_PAGES = CAPABILITIES + [DECISION]


def flight_payload(html: str) -> str:
    chunks = re.findall(r'self\.__next_f\.push\(\[1,"((?:[^"\\]|\\.)*)"\]\)', html)
    if not chunks:
        raise RuntimeError("no Next.js payload found on page; the site layout may have changed")
    return "".join(json.loads('"' + c + '"') for c in chunks)


def fetch_payload(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (catalystneuro.com llm-frontier updater)"})
    return flight_payload(urllib.request.urlopen(req, timeout=120).read().decode("utf-8"))


def parse_object_at(s: str, start: int) -> dict:
    depth = 0
    in_str = False
    esc = False
    k = start
    while k < len(s):
        ch = s[k]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return json.loads(s[start : k + 1])
        k += 1
    raise ValueError("unterminated object")


def enclosing_object(s: str, idx: int) -> dict:
    depth = 0
    j = idx
    while j >= 0:
        c = s[j]
        if c == "}":
            depth += 1
        elif c == "{":
            if depth == 0:
                return parse_object_at(s, j)
            depth -= 1
        j -= 1
    raise ValueError("no enclosing object")


def extract_models(payload: str) -> dict:
    """The leaderboard's rows as {source id: record}, in the shape merge()
    takes plus the slug of each row's release. A row carries no slug of its
    own and no release date; assign_slugs() supplies both. Until December 14,
    2026 the page also embedded a list of releases with their dates, which is
    still used if it is there."""
    released = {}
    for m in re.finditer(r'"releaseDate":\s*"', payload):
        o = enclosing_object(payload, m.start())
        if o.get("slug") and "intelligenceIndex" not in o:
            released[o["slug"]] = o["releaseDate"][:10]
    models = {}
    for m in re.finditer(r'"intelligenceIndexCostPerTask"', payload):
        o = enclosing_object(payload, m.start())
        cost = o.get("intelligenceIndexCostPerTask")
        iq = o.get("intelligenceIndex")
        release = (o.get("release") or {}).get("slug")
        if cost is None or iq is None or not o.get("id") or not o.get("name") or not release:
            continue
        if float(cost) <= 0:
            continue  # free or promotional endpoints distort the cost axis
        scores = o.get("scores") or {}
        caps = {}
        for cap in CAPABILITIES:
            v = o.get(cap["field"], scores.get(cap["field"]))
            if v is not None and "elo" in cap:
                offset, span = cap["elo"]
                v = min(max((float(v) - offset) / span, 0.0), 1.0)
            if v is not None:
                caps[cap["key"]] = round(float(v) * 100, 1) if cap["percent"] else round(float(v), 1)
        tpt = o.get("intelligenceIndexTimePerTask")
        models[o["id"]] = dict(
            aa_id=o["id"],
            release=release,
            name=o["name"],
            creator=o.get("modelCreatorName") or "",
            release_date=released.get(release),
            intelligence_index=round(float(iq), 1),
            cost_per_task=round(float(cost), 6),
            open_weights=bool(o.get("isOpenWeights")),
            capabilities=caps,
            time_per_task=round(float(tpt), 2) if tpt else None,
            speed_tps=round(float(o["outputSpeed"]), 1) if o.get("outputSpeed") else None,
            ttft=round(float(o["timeToFirstToken"]), 2) if o.get("timeToFirstToken") else None,
        )
    return models


def release_rows(payload: str) -> dict:
    """The models a release's page lists, as {source id: {slug, release,
    release_date, progress_index}}. The page also lists the models it
    compares the release with, and those rows are just as good."""
    out = {}
    for m in re.finditer(r'"releaseDate":\s*"', payload):
        try:
            o = enclosing_object(payload, m.start())
        except ValueError:  # a fragment that is not plain JSON
            continue
        if not o.get("id") or not o.get("slug"):
            continue
        p = o.get("progressIndex")
        out[o["id"]] = dict(slug=o["slug"], release=(o.get("release") or {}).get("slug"), release_date=o["releaseDate"][:10],
                            progress_index=round(float(p), 1) if isinstance(p, (int, float)) else None)
    return out


def progress_due(models: dict, slot: int) -> list:
    """The releases whose pages this run reads: one group of them in rotation,
    and any with a live model that has no Progress Index yet. A model whose
    release is not recorded has no page to read."""
    due = set()
    for m in models.values():
        release = m.get("release")
        if release and (zlib.crc32(release.encode()) % PROGRESS_GROUPS == slot % PROGRESS_GROUPS
                        or (not m.get("retired") and m.get("progress_index") is None)):
            due.add(release)
    return sorted(due)


def refresh_progress(models: dict, slot: int, fetch=None, pause: float = 0.5) -> int:
    """Read the due release pages and record each model's Progress Index.

    Only the latest value is kept: the source fits all models jointly, so a
    refit moves old models too, and the newest fit is the best estimate for
    every date. Rows are matched by the source's id. A model stored before ids
    were recorded is matched by slug and release date together, since the
    source hands a slug on to a successor (DeepSeek V4.1 Flash's went to its
    December update). A page that cannot be read leaves its
    models' values as they were. Refuses a refresh in which the scores moved
    together, before changing any of them."""
    fetch = fetch or fetch_payload
    rows, failed = {}, []
    for i, release in enumerate(progress_due(models, slot)):
        if i and pause:
            time.sleep(pause)
        try:
            rows.update(release_rows(fetch(MODEL_PAGE + release)))
        except Exception as err:  # noqa: BLE001
            failed.append(f"{release} ({' '.join(str(err).split())})")
    if failed:
        print(f"::warning::could not read the Progress Index of {len(failed)} releases: {', '.join(failed)}")
    by_slug = {r["slug"]: r for r in rows.values()}
    new = {}
    for slug, m in models.items():
        row = rows.get(m["aa_id"]) if m.get("aa_id") else by_slug.get(slug)
        if row and not m.get("aa_id") and row["release_date"] != m["release_date"]:
            continue
        if row and row["progress_index"] is not None:
            new[slug] = row["progress_index"]
    shifts = sorted(abs(v - models[s]["progress_index"]) for s, v in new.items() if models[s].get("progress_index") is not None)
    if len(shifts) >= PROGRESS_MIN_COMPARED and shifts[len(shifts) // 2] > PROGRESS_MAX_SHIFT:
        raise RuntimeError(
            f"median Progress Index shift is {shifts[len(shifts) // 2]:.1f} points across {len(shifts)} models; if the source "
            f"released a new version, every model must be re-read at once (--refresh-progress)")
    for slug, v in new.items():
        models[slug]["progress_index"] = v
    return len(new)


def progress_models(models: dict) -> dict:
    """The models with the Progress Index standing in for the Intelligence
    Index, so the frontier machinery applies unchanged. Like a capability
    score it is the latest value on every date. Eras still matter: the cost
    is measured on the Intelligence Index's tasks, which each recomposition
    changes. A model with no Progress Index is left out."""
    out = {}
    for slug, m in models.items():
        v = m.get("progress_index")
        if v is None:
            continue
        mm = dict(m)
        mm["intelligence_index"] = v
        mm["observations"] = [[o[0], o[1], v] + list(o[3:]) for o in (m.get("observations") or [])]
        out[slug] = mm
    return out


def assign_slugs(rows: dict, models: dict, fetch=None) -> dict:
    """Key the leaderboard rows by the slugs the history uses, and date them.

    A model the history already has keeps its slug: it is matched by the
    source's id for the model, which the source documents as stable, or, for
    a model stored before ids were recorded, by its name. A model that is new
    gets the source's own slug for it, read from its release's page, which
    lists each variant with its id and slug. The default variant's slug is the
    bare release slug, so it cannot be derived from the name; a slug made
    from the name is only the fallback when that page cannot be read.

    A new model never takes a slug the history already gives to a model with
    another id. The source can hand a page over to a successor, as it moved
    Step 5 Preview off the step-5 page when it released Step 5, and taking
    that slug would merge the new model into the older model's history. The
    new model then gets the slug with its release date appended. Known models
    are keyed before new ones, so the result does not depend on row order.

    A known model keeps its release date and a new one takes the date on its
    release's page. A new model with no date is left out with a warning until
    a later run finds one, since every derivation is by date."""
    fetch = fetch or fetch_payload
    by_id = {m["aa_id"]: slug for slug, m in models.items() if m.get("aa_id")}
    by_name = {}
    for slug, m in models.items():
        if m["name"] not in by_name or not m.get("retired"):
            by_name[m["name"]] = slug
    out = {}
    new = []
    for aa_id, row in rows.items():
        rec = dict(row)
        slug = by_id.get(aa_id) or by_name.get(rec["name"])
        if slug is None:
            new.append((aa_id, row["release"], rec))
            continue
        if slug in out:
            raise RuntimeError(f"{out[slug]['name']} and {rec['name']} both resolve to the slug {slug}; refusing to update")
        rec["release_date"] = rec["release_date"] or models[slug]["release_date"]
        out[slug] = rec
    pages = {}
    dates = {}
    for aa_id, release, rec in new:
        if release not in pages:
            try:
                page = fetch(MODEL_PAGE + release)
                pages[release] = dict(re.findall(r'\{"id":\s*"([^"]+)",\s*"slug":\s*"([^"]+)"', page))
                dates.update({i: r["release_date"] for i, r in release_rows(page).items()})
            except Exception as err:  # noqa: BLE001
                print(f"::warning::could not read the page of release {release}: {' '.join(str(err).split())}")
                pages[release] = {}
        rec["release_date"] = rec["release_date"] or dates.get(aa_id)
        if not rec["release_date"]:
            print(f"::warning::no release date found for {rec['name']}; leaving it out until one is")
            continue
        slug = pages[release].get(aa_id)
        if slug is None:
            slug = slugify(rec["name"])
            print(f"::warning::no slug found for {rec['name']} on its release page; using {slug}")
        if slug in out or (slug in models and models[slug].get("aa_id") not in (None, aa_id)):
            taken, holder = slug, (out.get(slug) or models[slug])["name"]
            base = slug = f"{taken}-{rec['release_date']}"
            n = 1
            while slug in out or slug in models:
                n += 1
                slug = f"{base}-{n}"
            print(f"::warning::the slug {taken} belongs to {holder}; giving {rec['name']} the slug {slug}")
        out[slug] = rec
    return out


def extract_decision(payload: str) -> dict:
    """The Decision Index contestants from the evaluation page's payload, in
    the record shape merge() takes. Release dates are not published there,
    so merge_decision() dates each contestant by its first observation."""
    at = payload.find('{"contestants":')
    if at < 0:
        raise RuntimeError("no Decision Index contestants found on page; the site layout may have changed")
    out = {}
    contestants = parse_object_at(payload, at)["contestants"]
    for c in contestants:
        score, cost = c.get("indexScore"), c.get("costPerTaskUsd")
        if score is None or cost is None or not c.get("slug") or not c.get("name"):
            continue
        if float(cost) <= 0:
            continue
        tpt = c.get("timePerTaskMs")
        out[c["slug"]] = dict(
            name=c["name"],
            creator=c.get("creatorName") or c.get("hostName") or "",
            host=c.get("hostName") or "",
            kind="decision" if c.get("kind") == "decisionModel" else "llm",
            release_date=None,
            intelligence_index=round(float(score), 1),
            cost_per_task=round(float(cost) * DECISION_COST_SCALE, 6),
            open_weights=False,
            capabilities={},
            time_per_task=round(float(tpt) / 1000, 3) if tpt else None,
            speed_tps=None,
            ttft=None,
        )
    if not out:
        # Say what the page holds now, so a failed run's log says what to
        # change here.
        if not contestants:
            lists = payload.count('{"contestants":')
            raise RuntimeError(f"the first of {lists} Decision Index contestant lists on the page is empty")
        raise RuntimeError(
            f"none of the {len(contestants)} Decision Index contestants has a slug, name, indexScore and positive "
            f"costPerTaskUsd; the first one's fields are {', '.join(sorted(contestants[0]))}")
    return out


def merge_decision(history: dict, live: dict, today: str) -> dict:
    """merge() for the Decision Index history, keeping each contestant's kind
    and host, and dating a new contestant by its first observation."""
    models = history.setdefault("models", {})
    for slug, rec in live.items():
        rec["release_date"] = (models.get(slug) or {}).get("release_date") or today
    merge(history, live, today)
    for slug, rec in live.items():
        models[slug]["kind"] = rec["kind"]
        models[slug]["host"] = rec["host"]
    return history


def check_decision_set(live: dict, history: dict, eras: list = None, today: str = None) -> None:
    """Refuse a Decision Index fetch that looks broken: too few contestants,
    a live set that lost most of what the history has, or scores that moved
    together. The last is the source recomposing the Decision Index, which
    must be declared as an era in data/decision-eras.json before the updater
    will merge it, as check_live_set() demands for the Intelligence Index."""
    if len(live) < DECISION_MIN_LIVE:
        raise RuntimeError(f"only {len(live)} Decision Index contestants parsed; refusing to update")
    models = history.get("models") or {}
    prev_live = sum(1 for m in models.values() if not m.get("retired"))
    if prev_live and len(live) < 0.5 * prev_live:
        raise RuntimeError(f"Decision Index contestants dropped from {prev_live} to {len(live)}; refusing to update")
    if today and any(abs((dt.date.fromisoformat(today) - dt.date.fromisoformat(e["start"])).days) <= 7 for e in eras or []):
        return
    shifts = sorted(abs(rec["intelligence_index"] - models[s]["intelligence_index"])
                    for s, rec in live.items() if s in models and not models[s].get("retired"))
    if len(shifts) >= DECISION_MIN_LIVE and shifts[len(shifts) // 2] > 2.0:
        raise RuntimeError(
            f"median Decision Index shift is {shifts[len(shifts) // 2]:.1f} points across {len(shifts)} contestants; "
            f"if the source recomposed the index, declare an era in data/decision-eras.json before updating")


def decision_frontier_models(decision_history: dict, models: dict) -> dict:
    """The Decision Index contestants ready for the frontier machinery.

    Every contestant is dated by its first Decision Index observation, not by
    its release. The decision models' release dates are not published, and
    back-dating only the language models would credit the decision models
    with a collapse in cost that is really the start of observation. A
    language model the main history also tracks (matched by slug without the
    host prefix, or else by name) takes its open weights flag from there,
    overrides applied; every other contestant's weights are unknown (None)."""
    by_name = {m["name"]: m for m in models.values()}
    out = {}
    for slug, m in (decision_history or {}).get("models", {}).items():
        mm = dict(m)
        main = None
        if m.get("kind") == "llm":
            main = models.get(slug.split("_", 1)[-1]) or by_name.get(m["name"])
        mm["open_weights"] = main["open_weights"] if main is not None else None
        out[slug] = mm
    return out


def merge(history: dict, live: dict, today: str) -> dict:
    models = history["models"]
    for slug, rec in live.items():
        prev = models.get(slug, {})
        obs = list(prev.get("observations") or [])
        if not obs and prev.get("cost_per_task") is not None:
            obs = [[prev.get("last_seen", today), prev["cost_per_task"], prev["intelligence_index"]]]
        last = obs[-1] if obs else None
        tpt = rec.get("time_per_task")
        last_t = (last[3] if last and len(last) > 3 else None) or prev.get("time_per_task")
        time_moved = tpt and last_t and abs(tpt - last_t) / last_t > 0.2
        if last is None or abs(last[1] - rec["cost_per_task"]) > 1e-9 or abs(last[2] - rec["intelligence_index"]) > 0.049 or time_moved:
            row = [today, rec["cost_per_task"], rec["intelligence_index"]]
            if tpt:
                row.append(tpt)
            obs.append(row)
        models[slug] = dict(
            name=rec["name"],
            creator=rec["creator"] or prev.get("creator", ""),
            release_date=rec["release_date"],
            intelligence_index=rec["intelligence_index"],
            cost_per_task=rec["cost_per_task"],
            open_weights=rec["open_weights"],
            capabilities=rec.get("capabilities") or prev.get("capabilities") or {},
            time_per_task=tpt or prev.get("time_per_task"),
            **({"time_history": prev["time_history"]} if prev.get("time_history") else {}),
            **{k: rec.get(k) or prev[k] for k in ("aa_id", "release", "progress_index") if rec.get(k) or prev.get(k)},
            speed_tps=rec.get("speed_tps") or prev.get("speed_tps"),
            ttft=rec.get("ttft") or prev.get("ttft"),
            retired=False,
            first_seen=prev.get("first_seen", today),
            last_seen=today,
            observations=obs,
        )
    for slug, rec in models.items():
        if slug not in live:
            rec["retired"] = True
            if not rec.get("observations"):
                rec["observations"] = [[rec.get("last_seen", today), rec["cost_per_task"], rec["intelligence_index"]]]
    history["updated"] = today
    return history


def apply_overrides(models: dict, overrides: dict) -> None:
    """Hand-maintained corrections for fields the upstream data gets wrong.

    Applied to the in-memory models when building the outputs, never to the
    stored history, which stays a faithful record of what the source reports.
    """
    for field, cast in (("open_weights", bool), ("release_date", str)):
        for slug, fix in (overrides.get(field) or {}).items():
            if slug in models:
                models[slug][field] = cast(fix["value"])
            else:
                print(f"warning: {field} override for unknown slug {slug!r}")


def add_months(d: dt.date, months: int) -> dt.date:
    y = d.year + (d.month - 1 + months) // 12
    m = (d.month - 1 + months) % 12 + 1
    day = min(d.day, [31, 29 if y % 4 == 0 and (y % 100 != 0 or y % 400 == 0) else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1])
    return dt.date(y, m, day)


def snapshots(today: dt.date) -> list:
    """Pareto frontier snapshots on the first of every second month, ending with
    the current frontier on the update date."""
    first = today.replace(day=1)
    if first == today:
        first = add_months(first, -1)
    out = []
    for i in range(SNAPSHOT_COUNT - 2, -1, -1):
        d = add_months(first, -SNAPSHOT_MONTHS * i)
        out.append([d.isoformat(), d.strftime("%b %-d, %Y")])
    out.append([today.isoformat(), "today"])
    return out


def era_snapshots(eras: list, today: dt.date, models: dict = None, events: list = None) -> list:
    """Per era, the bi-monthly snapshot dates falling inside it, ending with
    the era's last day (labeled with its date) or with today for the current
    era. The dashboard renders one frontier chart per era from these, since
    index scores are only comparable within an era.

    Each era after the first opens with a baseline snapshot: the day its
    measurement basis settled. That is the era's start, unless a mass
    re-measurement followed within SETTLE_DAYS (a new suite's first values
    are often revised en masse days later), in which case the last such
    re-measurement is the baseline, so the current frontier is compared
    against settled values rather than a basis that no longer exists."""
    starts = [dt.date.fromisoformat(e["start"]) for e in eras or []]
    mass = mass_move_dates(models, events or [], eras) if models else []
    out = []
    for i in range(len(starts) + 1):
        if i == len(starts):
            # The current era gets the full bi-monthly history: the dashboard
            # reconstructs earlier frontiers on the current basis from release
            # dates, current scores, and each model's own price ratios.
            out.append(snapshots(today))
            continue
        end = today if i == len(starts) else starts[i] - dt.timedelta(days=1)
        first = end.replace(day=1)
        if first == end:
            first = add_months(first, -1)
        snaps = []
        base = None
        if i > 0:
            base = starts[i - 1]
            for d in mass:
                dd = dt.date.fromisoformat(d)
                if starts[i - 1] <= dd <= min(end, starts[i - 1] + dt.timedelta(days=SETTLE_DAYS)):
                    base = dd
            if base < end:
                snaps.append([base.isoformat(), base.strftime("%b %-d, %Y")])
        for k in range(SNAPSHOT_COUNT - 2, -1, -1):
            d = add_months(first, -SNAPSHOT_MONTHS * k)
            if d > end or (base is not None and d <= base):
                continue
            snaps.append([d.isoformat(), d.strftime("%b %-d, %Y")])
        if snaps and snaps[-1][0] == end.isoformat():
            snaps.pop()
        snaps.append([end.isoformat(), "today" if i == len(starts) else end.strftime("%b %-d, %Y")])
        out.append(snaps)
    return out


def era_index(date: str, eras: list) -> int:
    """Number of era boundaries at or before the date; 0 means before the first.

    An era begins when the source recomposes the Intelligence Index (or
    otherwise breaks comparability); eras are declared by hand in eras.json.
    Scores and measured costs are only comparable within one era.
    """
    return sum(1 for e in eras or [] if e["start"] <= date)


def model_era(m: dict, eras: list) -> int:
    """The era a model's current scores belong to: the era of its last
    observation. A model retired before a boundary keeps pre-boundary scores
    forever, so it never competes in later eras."""
    obs = m.get("observations") or []
    last = obs[-1][0] if obs else m.get("last_seen", m["release_date"])
    return era_index(last, eras)


def cost_changes(slug: str, m: dict, events: list, eras: list = None) -> list:
    """Dated changes for one model: [[date, cost, iq, note], ...], starting at
    release. An entry is added whenever the cost or the index moves, so the
    index a model had on a given date is recoverable.

    The first observation is dated to the release, unless an era boundary
    lies between them: that cost was measured on the later era's tasks, so it
    starts at the observation and never competes in the era of the release."""
    obs = sorted(m.get("observations") or [[m.get("last_seen", m["release_date"]), m["cost_per_task"], m["intelligence_index"]]])
    first_cost, first_iq = obs[0][1], obs[0][2]
    first_t = obs[0][3] if len(obs[0]) > 3 else None
    out = []
    ev = next((e for e in events if slug.startswith(e["slug_prefix"])), None)
    if era_index(obs[0][0], eras) > era_index(m["release_date"], eras):
        out.append([obs[0][0], first_cost, first_iq, first_t, None])
    elif ev and m["release_date"] < ev["cut_date"]:
        out.append([m["release_date"], first_cost * ev["multiplier_before"], first_iq, first_t, "at launch price"])
        out.append([ev["cut_date"], first_cost, first_iq, first_t, f"price cut (released {m['release_date']})"])
    else:
        out.append([m["release_date"], first_cost, first_iq, first_t, None])
    for o in obs[1:]:
        date, cost, iq = o[0], o[1], o[2]
        t = o[3] if len(o) > 3 else None
        prev_t = out[-1][3]
        if abs(cost - out[-1][1]) > 1e-9 or abs(iq - out[-1][2]) > 0.049 or (t and prev_t and abs(t - prev_t) / prev_t > 0.2) or (t and not prev_t):
            note = f"price change observed (released {m['release_date']})" if abs(cost - out[-1][1]) > 1e-9 else None
            out.append([date, cost, iq, t or prev_t, note])
    return out


def price_timeline(models: dict, events: list, eras: list = None) -> list:
    """All dated changes across models as (date, cost, slug, iq, note), with
    the cost and index in effect on each date."""
    out = []
    for slug, m in models.items():
        for date, cost, iq, _t, note in cost_changes(slug, m, events, eras):
            out.append([date, cost, slug, iq, note])
    out.sort(key=lambda e: (e[0], e[1]))
    return out


def tier_records(models: dict, events: list, tiers: list = None, eras: list = None) -> dict:
    """Running cost minimums per tier. The minimum resets at each era boundary,
    since neither the scores nor the measured costs are comparable across one.

    An era's records open on its first fetch. If the updater was down when
    the source recomposed, models released in the gap would otherwise hold
    the era's minimum alone until every live model is re-measured, and that
    re-measurement would count as a cost decline."""
    timeline = price_timeline(models, events, eras)
    starts = [e["start"] for e in eras or []]
    obs_dates = sorted({o[0] for m in models.values() for o in m.get("observations") or []})
    for s in starts:
        opened = next((d for d in obs_dates if d >= s), s)
        for e in timeline:
            if s <= e[0] < opened:
                e[0] = opened
    timeline.sort(key=lambda e: (e[0], e[1]))
    out = {}
    for t in TIERS if tiers is None else tiers:
        best = math.inf
        pending = list(starts)
        recs = []
        for date, cost, slug, iq, note in timeline:
            while pending and date >= pending[0]:
                best = math.inf
                pending.pop(0)
            if iq >= t and cost < best:
                best = cost
                recs.append([date, round(cost, 6), models[slug]["name"], iq] + ([note] if note else []))
        out[str(t)] = recs
    return out


def split_variant(name: str):
    """'GPT-5.6 Luna (xhigh)' -> ('GPT-5.6 Luna', 'xhigh'); names without a suffix return variant None."""
    m = re.match(r"^(.*?)\s*\(([^()]*)\)\s*$", name)
    if not m:
        return name, None
    return m.group(1), m.group(2)


def pareto(state: dict) -> set:
    """Slugs on the Pareto frontier of (max index, min cost) for the given {slug: (cost, iq)}."""
    out = set()
    items = list(state.items())
    for slug, (cost, iq) in items:
        dominated = any(o_iq >= iq and o_cost <= cost and (o_iq > iq or o_cost < cost) for o_slug, (o_cost, o_iq) in items if o_slug != slug)
        if not dominated:
            out.add(slug)
    return out


def mass_move_dates(models: dict, events: list, eras: list = None) -> list:
    """Dates on which the measured cost moved by more than 10% for many models
    at once: at least MASS_MOVE_MIN of them and MASS_MOVE_FRACTION of the
    models measured at that point. These are re-measurements of the evaluation
    suite, not waves of price changes."""
    timeline = price_timeline(models, events, eras)
    by_date = {}
    for date, cost, slug, iq, note in timeline:
        by_date.setdefault(date, []).append((cost, slug))
    state = {}
    cur_era = 0
    out = []
    for date in sorted(by_date):
        ev_era = era_index(date, eras)
        if ev_era > cur_era:
            state = {}
            cur_era = ev_era
        movers = sum(1 for cost, slug in by_date[date]
                     if slug in state and state[slug] > 0 and abs(cost - state[slug]) / state[slug] > 0.10)
        if movers >= max(MASS_MOVE_MIN, MASS_MOVE_FRACTION * len(state)):
            out.append(date)
        for cost, slug in by_date[date]:
            state[slug] = cost
    return out


def era_opening(timeline: list, models: dict, eras: list, era: int) -> dict:
    """{slug: (cost, iq)} at the start of an era: every model released before
    the boundary, at its first measurement inside the era. The source can take
    days to publish that measurement, and a model released in the gap would
    otherwise be compared against an empty frontier."""
    if not era:
        return {}
    start = eras[era - 1]["start"]
    state = {}
    for date, cost, slug, iq, _note in timeline:
        if slug not in state and models[slug]["release_date"] < start and era_index(date, eras) == era:
            state[slug] = (cost, iq)
    return state


def frontier_advances(models: dict, events: list, records: dict, eras: list = None) -> list:
    """Dates on which the Pareto frontier changed, newest first.

    At an era boundary, models whose scores were never re-measured under the
    new index are dropped from the frontier, and each surviving model's first
    post-boundary observation is treated as a re-measurement, not an advance:
    it moves the frontier because the yardstick changed, which is not news
    about the model.
    """
    timeline = price_timeline(models, events, eras)
    mass_days = set(mass_move_dates(models, events, eras))
    record_keys = {(r[0], r[2]): t for t, recs in records.items() for r in recs}
    state = {}
    current = set()
    advances = []
    by_date = {}
    for date, cost, slug, iq, note in timeline:
        by_date.setdefault(date, []).append((cost, slug, iq, note))
    cur_era = 0
    seen_era = {}
    for date in sorted(by_date):
        ev_era = era_index(date, eras)
        if ev_era > cur_era:
            # Everything measured so far predates the boundary, so nothing in
            # the state is comparable in the new era.
            state = era_opening(timeline, models, eras, ev_era)
            current = pareto(state)
            cur_era = ev_era
        changed = {}
        state_before = dict(state)
        base_of = lambda o: split_variant(models[o]["name"])[0]
        mass = date in mass_days
        for cost, slug, iq, note in by_date[date]:
            prev = state.get(slug)
            state[slug] = (cost, iq)
            rebase = ev_era > 0 and seen_era.get(slug, -1) < ev_era and models[slug]["release_date"] < (eras or [])[ev_era - 1]["start"]
            seen_era[slug] = ev_era
            if prev is not None and prev == (cost, iq) and not note:
                continue  # a time-only observation row is not a frontier event
            if rebase or (mass and prev is not None):
                continue
            changed[slug] = ("price change" if note and ("cut" in note or "change" in note) else "new model", prev[0] if prev else None)
        prev_front = current
        new_front = pareto(state)
        def news_move(s):
            prev_cost = changed[s][1]
            if changed[s][0] != "price change" or prev_cost is None:
                return False
            drop = prev_cost - state[s][0]
            return drop >= MIN_PRICE_MOVE or (prev_cost > 0 and drop / prev_cost >= MIN_PRICE_MOVE_REL)
        entered = [s for s in new_front if s in changed and (s not in current or news_move(s))]
        # A model "leaves the frontier" only when none of its reasoning variants remains on it.
        remaining_bases = {base_of(o) for o in new_front}
        left_bases = {}
        for o in current - new_front:
            b = base_of(o)
            if b not in remaining_bases:
                left_bases.setdefault(b, []).append(o)
        # Attribute each departed base model to the entering model just above its highest variant in index.
        entered_sorted = sorted(entered, key=lambda s: state[s][1])
        attribution = {}
        for b, variants in left_bases.items():
            top_iq = max(state[o][1] for o in variants)
            above = [e for e in entered_sorted if state[e][1] >= top_iq]
            owner = above[0] if above else (entered_sorted[-1] if entered_sorted else None)
            if owner:
                attribution.setdefault(owner, []).append(b)
        for slug in sorted(entered, key=lambda s: -state[s][1]):
            cost, iq = state[slug]
            kind, prev_cost = changed[slug]
            tiers = [t for (d, name), t in record_keys.items() if d == date and name == models[slug]["name"]]
            # index range this model now owns: from its index down to the next frontier model below it
            below = [state[o][1] for o in new_front if state[o][1] < iq]
            lower = max(below) if below else 0.0
            # Which models covered the gained range before today. On the previous frontier, a target
            # index t was served by the member with the smallest index >= t; collect those for the range
            # (prev_lower, iq], excluding this model's own variants.
            my_base = base_of(slug)
            prev_cover = []
            prev_members = sorted([o for o in prev_front if base_of(o) != my_base], key=lambda o: -state[o][1])
            prev_own_range_lower = None
            if slug in prev_front:
                pb = [state[o][1] for o in prev_front if state[o][1] < state_before.get(slug, (None, iq))[1]]
                prev_own_range_lower = max(pb) if pb else 0.0
            gained_lower = lower
            gained_upper = iq if prev_own_range_lower is None else prev_own_range_lower
            for o in prev_members:
                o_iq = state[o][1]
                o_below = [state[q][1] for q in prev_front if state[q][1] < o_iq]
                o_lower = max(o_below) if o_below else 0.0
                if o_iq > gained_lower and o_lower < gained_upper:
                    b = base_of(o)
                    if b not in prev_cover:
                        prev_cover.append(b)
            taken_from = prev_cover
            prev_ceiling = max((state[o][1] for o in prev_front), default=None)
            ceiling_from = round(prev_ceiling, 1) if prev_ceiling is not None and iq > prev_ceiling else None
            base, variant = split_variant(models[slug]["name"])
            advances.append(dict(
                date=date, model=models[slug]["name"], base=base, variant=variant, creator=models[slug]["creator"], slug=slug,
                intelligence_index=iq, cost_per_task=round(cost, 6), previous_cost=round(prev_cost, 6) if prev_cost else None,
                kind=kind, open_weights=models[slug]["open_weights"],
                owns_from=round(lower, 1), owns_to=round(iq, 1),
                records=sorted(int(t) for t in tiers),
                taken_from=taken_from,
                ceiling_from=ceiling_from,
                displaced=sorted(attribution.get(slug, [])),
            ))
        current = new_front
    advances.sort(key=lambda a: (a["date"], a["intelligence_index"]), reverse=True)
    return advances


def settled_date(models: dict, events: list, eras: list) -> str:
    """The day the current era's measurement basis settled: its first fetch
    (later than its start if the updater was down at the boundary), or the
    last mass re-measurement within SETTLE_DAYS of the start."""
    if not eras:
        return ""
    boundary = eras[-1]["start"]
    settled = min((o[0] for m in models.values() for o in m.get("observations") or [] if o[0] >= boundary), default=boundary)
    limit = (dt.date.fromisoformat(boundary) + dt.timedelta(days=SETTLE_DAYS)).isoformat()
    for d in mass_move_dates(models, events, eras):
        if boundary <= d <= limit:
            settled = d
    return settled


def era_costs(models: dict, eras: list) -> tuple:
    """Each model's settled observations by era, {slug: {era: [obs, ...]}}, and
    the median cost ratio across each boundary among the models measured on
    both sides. Measurements from an era's unsettled window are dropped, since
    they were revised en masse, unless a model has no others in that era."""
    settled = [""] + [settled_date(models, [], eras[:e + 1]) for e in range(len(eras))]
    by_era = {}
    for slug, m in models.items():
        groups = {}
        for o in sorted(m.get("observations") or [[m.get("last_seen", m["release_date"]), m["cost_per_task"], m["intelligence_index"]]]):
            if o[1] > 0:
                groups.setdefault(era_index(o[0], eras), []).append(o)
        by_era[slug] = {e: [o for o in obs if o[0] >= settled[e]] or obs[-1:] for e, obs in groups.items()}
    ratios = []
    for e in range(len(eras)):
        rs = [g[e + 1][0][1] / g[e][-1][1] for g in by_era.values() if e in g and e + 1 in g]
        ratios.append(statistics.median(rs) if rs else None)
    return by_era, ratios


def rebased_models(models: dict, eras: list, convert: bool = False) -> dict:
    """Models projected onto the current era's basis, so history is drawable
    in one continuous series: scores are the current measurements, and costs
    from earlier eras are scaled onto the current tasks. At each boundary a
    model measured on both sides is scaled by its own cost ratio across it, so
    its price changes within an era carry over and suite changes never leak in.

    A model never measured on the current basis is left out, unless convert is
    set: then the boundaries after its last era are crossed with the median
    ratio of the models measured on both sides, and it is marked `converted`.
    That needs a score that means the same in every era, as the Progress Index
    does."""
    if not eras:
        return models
    by_era, ratios = era_costs(models, eras)
    out = {}
    for slug, m in models.items():
        groups = by_era[slug]
        if not groups:
            continue
        last = max(groups)
        missing = ratios[last:]
        if missing and (not convert or None in missing):
            continue
        factor = {last: math.prod(missing)}
        order = sorted(groups)
        for before, after in reversed(list(zip(order, order[1:]))):
            factor[before] = factor[after] * groups[after][0][1] / groups[before][-1][1]
        obs = [[o[0], round(o[1] * factor[e], 6), m["intelligence_index"]] for e in order for o in groups[e]]
        out[slug] = dict(m, observations=obs, cost_per_task=obs[-1][1], converted=bool(missing))
    return out


def cost_basis(rebased: dict, events: list) -> dict:
    """{name: [[date, cost], ...]}: each model's cost on the current basis from
    its release on, which the current view draws."""
    return {m["name"]: [[c[0], round(c[1], 6)] for c in cost_changes(slug, m, events)] for slug, m in rebased.items()}


def time_models(models: dict, eras: list) -> dict:
    """Models on the time-per-task axis: the current-basis (rebased) models
    with the cost column carrying seconds instead of dollars. Dated time
    observations are used where the history has recorded them; before the
    first one, the earliest known time stands across the model's life, the
    same latest-measured convention capability scores use."""
    base = rebased_models(models, eras)
    out = {}
    for slug, m in base.items():
        t_latest = models[slug].get("time_per_task")
        # Times measured under an earlier index composition belong to that
        # era's archive; only current-era measurements feed the current basis.
        dated = {d: t for d, t in dated_times(models[slug]).items()
                 if era_index(d, eras) == len(eras or [])}
        if not t_latest and not dated:
            continue
        robs = []
        last_t = None
        for o in m["observations"]:
            t = dated.get(o[0]) or last_t or t_latest or sorted(dated.values())[0]
            last_t = t
            robs.append([o[0], round(t, 3), o[2]])
        mm = dict(m)
        mm["observations"] = robs
        mm["cost_per_task"] = robs[-1][1]
        out[slug] = mm
    return out


def era_time_models(models: dict, eras: list, era: int) -> dict:
    """Models with dated time measurements in one archived era, the time
    standing in the cost column and the score in effect on each date kept.
    Rows exist only at measurement dates, and the release date moves to the
    first measurement, so era speed records begin when measuring began
    instead of pretending to reach back before it."""
    out = {}
    for slug, m in models.items():
        obs = sorted(m.get("observations") or [[m.get("last_seen", m["release_date"]), m["cost_per_task"], m["intelligence_index"]]])
        def iq_at(date):
            v = obs[0][2]
            for o in obs:
                if o[0] > date:
                    break
                v = o[2]
            return v
        robs = [[d, round(t, 3), iq_at(d)] for d, t in sorted(dated_times(m).items())
                if era_index(d, eras) == era]
        if not robs:
            continue
        mm = dict(m)
        mm["observations"] = robs
        mm["release_date"] = robs[0][0]
        mm["cost_per_task"] = robs[-1][1]
        mm["intelligence_index"] = robs[-1][2]
        out[slug] = mm
    return out


def dated_times(m: dict) -> dict:
    """All dated time-per-task measurements for a model: the fourth element
    of observation rows, plus the separately stored time_history rows for
    dates the cost history has no row on (backfilled from archived
    snapshots, which must not disturb the cost timeline)."""
    out = {d: t for d, t in m.get("time_history") or []}
    for o in m.get("observations") or []:
        if len(o) > 3 and o[3]:
            out[o[0]] = o[3]
    return out


def backfill_time_series(history: dict, series: dict, cutoff: str) -> int:
    """Fold dated time-per-task measurements harvested from archived
    snapshots of the source into the history. `series` maps date ->
    {slug: seconds}. A date with an observation row gets its time recorded
    on that row; other dates go to the model's time_history, so the cost
    timeline that advances and price events derive from is never touched.
    A model's first value is kept and later values only when they moved by
    more than 20%, the same threshold the live updater uses; dates at or
    after `cutoff` (the current era) are never touched, and dates that
    already carry a time keep it, so re-runs are idempotent. Returns the
    number of measurements written."""
    by_model = {}
    for date in sorted(series):
        if date >= cutoff:
            continue
        for slug, tpt in (series[date] or {}).items():
            if slug in history["models"] and tpt:
                by_model.setdefault(slug, []).append((date, float(tpt)))
    written = 0
    for slug, points in by_model.items():
        m = history["models"][slug]
        obs = sorted([list(o) for o in m.get("observations") or []])
        by_date = {o[0]: o for o in obs}
        extra = {d: t for d, t in m.get("time_history") or []}
        last_t = None
        for date, tpt in points:
            row = by_date.get(date)
            if row is not None and len(row) > 3 and row[3]:
                last_t = row[3]
                continue
            if date in extra:
                last_t = extra[date]
                continue
            if last_t and abs(tpt - last_t) / last_t <= 0.2:
                continue
            if date < m["release_date"]:
                continue
            last_t = tpt
            if row is not None:
                row.append(round(tpt, 2))
            else:
                extra[date] = round(tpt, 2)
            written += 1
        m["observations"] = obs
        if extra:
            m["time_history"] = sorted([d, t] for d, t in extra.items())
    return written


def capability_models(models: dict, key: str) -> dict:
    """The models measured on one capability, with the capability score standing
    in for the intelligence index so the frontier machinery applies unchanged.
    Observations are rewritten with the constant capability score, since only
    the index is versioned in the history; the cost history is kept."""
    out = {}
    for slug, m in models.items():
        v = (m.get("capabilities") or {}).get(key)
        if v is None:
            continue
        mm = dict(m)
        mm["intelligence_index"] = v
        mm["observations"] = [[o[0], o[1], v] + list(o[3:]) for o in (m.get("observations") or [])]
        out[slug] = mm
    return out


def tier_summary(records: dict, end: str, eras: list = None) -> dict:
    """Collapse and halving time per tier, using the full record history.

    A cost ratio is only ever taken within one era, since a recomposition
    changes the cost basis; each era contributes its own decline (in log2)
    and its own span of days, and the contributions are pooled. The collapse
    is the product of the within-era ratios, and the halving time is the
    pooled days per pooled halving, so older eras keep informing the estimate
    without a cost ever being compared across a boundary.

    A span runs to `end`, the date of the data (or to its era's last day), not
    to the last record: the days since a record that nothing has beaten are
    days in which the cost did not fall."""
    out = {}
    for t, recs in records.items():
        if not recs:
            out[t] = None
            continue
        first, last = recs[0], recs[-1]
        groups = {}
        for r in recs:
            groups.setdefault(era_index(r[0], eras), []).append(r)
        days = 0
        log_drop = 0.0
        for e, g in groups.items():
            stop = dt.date.fromisoformat(end)
            if eras and e < len(eras):
                stop = min(stop, dt.date.fromisoformat(eras[e]["start"]) - dt.timedelta(days=1))
            days += (stop - dt.date.fromisoformat(g[0][0])).days
            log_drop += math.log2(g[0][1] / g[-1][1])
        out[t] = dict(
            first_date=first[0], first_model=first[2], first_cost=first[1],
            last_date=last[0], last_model=last[2], last_cost=last[1],
            collapse=round(2 ** log_drop, 1),
            halving_days=round(days / log_drop) if log_drop > 0 and days else None,
        )
    return out


def decision_output(dmodels: dict, eras: list = None, today: dt.date = None) -> dict:
    """The Decision Index's dashboard entries, in the same shapes as a
    capability's: model rows (with the contestant's kind appended), tiers,
    cost and speed records, and advances. There are no price events on this
    axis. Its eras are its own (the source versions the Decision Index
    separately from the Intelligence Index), and they are handled exactly as
    the Overall view handles the main ones: the scores are versioned in the
    observations, records reset at a boundary, the current view is rebased
    onto the current version, and each earlier version is an archive."""
    eras = eras or []
    rows = []
    for slug, m in sorted(dmodels.items(), key=lambda kv: (kv[1]["release_date"], kv[1]["name"])):
        real_t = dated_times(m)
        changes = [[d, round(c, 6), iq] + ([real_t[d]] if real_t.get(d) else []) for d, c, iq, _t, _n in cost_changes(slug, m, [], eras)]
        ow = m.get("open_weights")
        rows.append([m["name"], m["creator"], m["release_date"], m["intelligence_index"], m["cost_per_task"], int(m["retired"]),
                     None if ow is None else int(ow), changes if len(changes) > 1 else 0, [], model_era(m, eras),
                     m.get("time_per_task"), None, None, m.get("kind", "llm")])
    live = [m for m in dmodels.values() if not m["retired"] and model_era(m, eras) == len(eras)]
    if not live:
        return dict(rows=rows)
    tiers = list(DECISION_TIERS)
    # open_weights stays unknown (None) on the rows; the derivations want a bool.
    fm = {s: dict(m, open_weights=bool(m.get("open_weights"))) for s, m in dmodels.items()}
    recs = tier_records(fm, [], tiers, eras=eras)
    on_basis = rebased_models(fm, eras)
    recs_r = tier_records(on_basis, [], tiers)
    tm = time_models(fm, eras)
    recs_t = tier_records(tm, [], tiers)
    era_tier_time, era_time_advances = [], []
    for e in range(len(eras)):
        etm = era_time_models(fm, eras, e)
        recs_e = tier_records(etm, [], tiers)
        era_tier_time.append(recs_e)
        era_time_advances.append(frontier_advances(etm, [], recs_e))
    if today is None:
        today = dt.date.fromisoformat(max(m.get("last_seen") or m["release_date"] for m in dmodels.values()))
    # The last day this page was read: a failed fetch is not a day without a decline.
    end = max(m.get("last_seen") or m["release_date"] for m in dmodels.values())
    return dict(rows=rows, tiers=tiers, cost_basis=cost_basis(on_basis, []), tier_cost=recs, tier_summary=tier_summary(recs, end, eras=eras),
                tier_cost_rebased=recs_r, tier_summary_rebased=tier_summary(recs_r, end),
                advances=frontier_advances(fm, [], recs, eras=eras),
                tier_time=recs_t, tier_time_summary=tier_summary(recs_t, end),
                time_advances=frontier_advances(tm, [], recs_t),
                era_tier_time=era_tier_time, era_time_advances=era_time_advances,
                eras=[[e["start"], e.get("note", ""), e.get("label", ""), e.get("label_before", ""), settled_date(fm, [], eras)] for e in eras],
                era_snapshots=era_snapshots(eras, today, fm, []),
                counts=dict(total=len(rows), live=len(live),
                            decision=sum(1 for m in live if m.get("kind") == "decision"),
                            llm=sum(1 for m in live if m.get("kind") != "decision")))


def model_rows(models: dict, events: list, eras: list) -> list:
    """The dashboard's row per model, oldest release first."""
    rows = []
    for slug, m in sorted(models.items(), key=lambda kv: (kv[1]["release_date"], kv[1]["name"])):
        # Change rows carry a time only on dates it was actually measured;
        # cost_changes forward-fills times, which must not cross era
        # boundaries, so the dashboard forward-fills within an era itself.
        # Backfilled measurements on dates without a change row are added as
        # display-only rows carrying the cost and index then in effect.
        real_t = dated_times(m)
        cc = cost_changes(slug, m, events, eras)
        changes = [[d, round(c, 6), iq] + ([real_t[d]] if real_t.get(d) else []) for d, c, iq, _t, _n in cc]
        for d in sorted(set(real_t) - {r[0] for r in changes}):
            eff = [r for r in cc if r[0] <= d]
            if eff:
                changes.append([d, round(eff[-1][1], 6), eff[-1][2], real_t[d]])
        changes.sort(key=lambda r: r[0])
        caps = m.get("capabilities") or {}
        row = [m["name"], m["creator"], m["release_date"], m["intelligence_index"], m["cost_per_task"], int(m["retired"]), int(m["open_weights"]),
               changes if len(changes) > 1 or changes[0][0] != m["release_date"] else 0,
               [caps.get(c["key"]) for c in CAPABILITIES],
               model_era(m, eras),
               m.get("time_per_task"), m.get("speed_tps"), m.get("ttft")]
        rows.append(row)
    return rows


def overall_output(models: dict, events: list, eras: list, tiers: list, end: str, convert: bool = False) -> dict:
    """One Overall score's dashboard entries. The Progress Index's are the
    file's top-level keys; the Intelligence Index's are the same keys under
    `intelligence`. Given the stored models as they are, every score is the one
    measured at the time, so an earlier index version shows its own scores.
    `convert` is for a score on one scale over time (see rebased_models)."""
    eras = eras or []
    records = tier_records(models, events, tiers, eras=eras)
    on_basis = rebased_models(models, eras, convert)
    rebased = tier_records(on_basis, events, tiers)
    tmodels = time_models(models, eras)
    tier_time = tier_records(tmodels, [], tiers)
    era_tier_time, era_time_advances = [], []
    for e in range(len(eras)):
        etm = era_time_models(models, eras, e)
        recs = tier_records(etm, [], tiers)
        era_tier_time.append(recs)
        era_time_advances.append(frontier_advances(etm, [], recs))
    return dict(tiers=list(tiers), models=model_rows(models, events, eras), cost_basis=cost_basis(on_basis, events),
                advances=frontier_advances(models, events, records, eras=eras),
                tier_cost=records, tier_summary=tier_summary(records, end, eras=eras),
                tier_cost_rebased=rebased, tier_summary_rebased=tier_summary(rebased, end),
                tier_time=tier_time, tier_time_summary=tier_summary(tier_time, end),
                time_advances=frontier_advances(tmodels, [], tier_time),
                era_tier_time=era_tier_time, era_time_advances=era_time_advances)


def build_output(history: dict, events: list, overrides: dict | None = None, eras: list | None = None,
                 decision: dict | None = None, decision_eras: list | None = None) -> dict:
    today = dt.date.fromisoformat(history["updated"])
    if overrides:
        apply_overrides(history["models"], overrides)
    models = progress_models(history["models"])
    overall = overall_output(models, events, eras, TIERS, history["updated"], convert=True)
    rebased = rebased_models(models, eras or [])
    # Per-capability tiers are derived from each metric's range: the top four
    # multiples of ten at or below the highest score among models whose
    # measurements are current-era.
    cap_tiers, cap_tier_cost, cap_tier_summary, cap_advances = {}, {}, {}, {}
    cap_tier_cost_rebased, cap_tier_summary_rebased = {}, {}
    cap_tier_time, cap_tier_time_summary, cap_time_advances = {}, {}, {}
    tmodels = time_models(models, eras or [])
    for c in CAPABILITIES:
        cm = capability_models(models, c["key"])
        # A metric with no model on the current cost basis keeps its archives,
        # with tiers from the last era it was measured in.
        last_era = max((model_era(m, eras) for m in cm.values()), default=None)
        if last_era is None:
            continue
        current = [m for m in cm.values() if model_era(m, eras) == last_era]
        hi = int(max(m["intelligence_index"] for m in current) // 10) * 10
        tiers = [t for t in (hi - 30, hi - 20, hi - 10, hi) if t > 0]
        recs = tier_records(cm, events, tiers, eras=eras)
        cap_tiers[c["key"]] = tiers
        cap_tier_cost[c["key"]] = recs
        cap_tier_summary[c["key"]] = tier_summary(recs, history["updated"], eras=eras)
        cap_advances[c["key"]] = frontier_advances(cm, events, recs, eras=eras)
        cmr = capability_models(rebased, c["key"])
        recs_r = tier_records(cmr, events, tiers)
        cap_tier_cost_rebased[c["key"]] = recs_r
        cap_tier_summary_rebased[c["key"]] = tier_summary(recs_r, history["updated"])
        cmt = capability_models(tmodels, c["key"])
        recs_t = tier_records(cmt, [], tiers)
        cap_tier_time[c["key"]] = recs_t
        cap_tier_time_summary[c["key"]] = tier_summary(recs_t, history["updated"])
        cap_time_advances[c["key"]] = frontier_advances(cmt, [], recs_t)
    era_cap_tier_time = {k: [] for k in cap_tiers}
    era_cap_time_advances = {k: [] for k in cap_tiers}
    for e in range(len(eras or [])):
        etm = era_time_models(models, eras or [], e)
        for k, tiers_k in cap_tiers.items():
            cet = capability_models(etm, k)
            recs_ek = tier_records(cet, [], tiers_k)
            era_cap_tier_time[k].append(recs_ek)
            era_cap_time_advances[k].append(frontier_advances(cet, [], recs_ek))
    caps_meta = [{k: c[k] for k in ("key", "label", "metric", "percent", "blurb", "url")} for c in CAPABILITIES]
    # The Decision Index rides the capability keys, so the dashboard's tab
    # code reads it like any other metric; its own model rows replace the
    # main ones while its tab is active.
    extra = {}
    d = decision_output(decision_frontier_models(decision, models), decision_eras, today) if decision and decision.get("models") else {}
    if "tiers" in d:
        k = DECISION["key"]
        caps_meta.append({f: DECISION[f] for f in ("key", "label", "metric", "percent", "blurb", "url", "own", "unit")})
        cap_tiers[k] = d["tiers"]
        cap_tier_cost[k] = d["tier_cost"]
        cap_tier_summary[k] = d["tier_summary"]
        cap_tier_cost_rebased[k] = d["tier_cost_rebased"]
        cap_tier_summary_rebased[k] = d["tier_summary_rebased"]
        cap_advances[k] = d["advances"]
        cap_tier_time[k] = d["tier_time"]
        cap_tier_time_summary[k] = d["tier_time_summary"]
        cap_time_advances[k] = d["time_advances"]
        # Indexed by the Decision Index's own eras, not the main ones.
        era_cap_tier_time[k] = d["era_tier_time"]
        era_cap_time_advances[k] = d["era_time_advances"]
        extra = dict(decision_models=d["rows"], decision_cost_basis=d["cost_basis"], decision_counts=d["counts"],
                     decision_eras=d["eras"], decision_era_snapshots=d["era_snapshots"])
    return dict(
        **extra,
        **overall,
        intelligence=dict(overall_output(history["models"], events, eras, INTELLIGENCE_TIERS, history["updated"]),
                          score={k: INTELLIGENCE[k] for k in ("metric", "url")}),
        cap_advances=cap_advances,
        cap_tiers=cap_tiers,
        cap_tier_cost=cap_tier_cost,
        cap_tier_summary=cap_tier_summary,
        eras=[[e["start"], e.get("note", ""), e.get("label", ""), e.get("label_before", ""), settled_date(models, events, eras or [])] for e in eras or []],
        era_snapshots=era_snapshots(eras, today, models, events),
        updated=history["updated"],
        updated_at=history.get("updated_at"),
        source="Artificial Analysis (artificialanalysis.ai), Progress Index and measured cost per Intelligence Index task",
        score=dict(metric=PROGRESS_NAME, version=PROGRESS_VERSION, url=PROGRESS_URL),
        snapshots=snapshots(today),
        capabilities=caps_meta,
        cap_tier_cost_rebased=cap_tier_cost_rebased,
        cap_tier_summary_rebased=cap_tier_summary_rebased,
        cap_tier_time=cap_tier_time,
        cap_tier_time_summary=cap_tier_time_summary,
        era_cap_tier_time=era_cap_tier_time,
        cap_time_advances=cap_time_advances,
        era_cap_time_advances=era_cap_time_advances,
        price_events=events,
        counts=dict(total=len(models), live=sum(1 for m in models.values() if not m["retired"]), retired=sum(1 for m in models.values() if m["retired"])),
    )


def join_and(items: list) -> str:
    items = list(items)
    if len(items) <= 1:
        return "".join(items)
    if len(items) == 2:
        return f"{items[0]} and {items[1]}"
    return ", ".join(items[:-1]) + f", and {items[-1]}"


def taken_clause(taken: list, departed: list) -> str:
    """', taking it from A and B, both of which left the frontier' style clause."""
    out = ""
    if taken:
        out += ", taking it from " + join_and(taken)
        gone = [t for t in taken if t in departed]
        if gone and len(gone) == len(taken):
            out += ", which left the frontier" if len(taken) == 1 else (", both of which left the frontier" if len(taken) == 2 else ", all of which left the frontier")
        elif gone:
            out += "; " + join_and(gone) + (" left the frontier" if len(gone) > 1 else " left the frontier")
    extra = [d for d in departed if d not in taken]
    if extra:
        out += ("; " if out else "; ") + join_and(extra) + " left the frontier"
    return out


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def xml_escape(t: str) -> str:
    return t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def describe(a: dict, cap: dict | None = None) -> str:
    unit = (cap or {}).get("unit", "per task")
    term = cap["metric"] if cap else PROGRESS_NAME
    pct = "%" if cap and cap["percent"] else ""
    ceiling = f"the {term} ceiling"
    cost = f"${a['cost_per_task']:.4f}" if a["cost_per_task"] < 0.01 else f"${a['cost_per_task']:.3f}" if a["cost_per_task"] < 0.1 else f"${a['cost_per_task']:.2f}"
    if f"{a['owns_to']:.1f}" == f"{a['owns_from']:.1f}":
        span = f"{term} {a['owns_to']:.1f}{pct}"
    else:
        span = f"{term} {a['owns_from']:.1f}{pct} to {a['owns_to']:.1f}{pct}"
    if a["kind"] == "price change" and a["previous_cost"]:
        parts = [f"{a['model']}: price moved from ${a['previous_cost']:.3f} to {cost} {unit}; now the cheapest way to reach {span}."]
    elif a.get("ceiling_from") is not None:
        parts = [f"{a['model']}: pushed {ceiling} from {a['ceiling_from']:.1f}{pct} to {a['owns_to']:.1f}{pct}, at {cost} {unit}."]
    else:
        parts = [f"{a['model']}: now the cheapest way to reach {span} at {cost} {unit}."]
    parts[0] = parts[0][:-1] + taken_clause(a.get("taken_from") or [], a.get("displaced") or []) + "."
    if a["records"]:
        parts.append("New cost record for " + join_and([f"{term} \u2265 {t}{pct}" for t in a["records"]]) + ".")
    if cap and cap.get("own"):
        pass  # weights are unknown for most Decision Index contestants
    else:
        parts.append("Open weights." if a["open_weights"] else "Proprietary.")
    return " ".join(parts)


def write_feed(out: dict, feed_path: Path, site: str, cap: dict | None = None) -> None:
    """The Atom feed of frontier advances; with a capability, that metric's
    own feed, served beside its page (feed-<key>.xml)."""
    key = cap["key"] if cap else None
    source = out["intelligence"]["advances"] if key == INTELLIGENCE["key"] else out["cap_advances"].get(key, []) if cap else out["advances"]
    entries = source[:FEED_ENTRIES]
    updated = out["updated"] + "T06:00:00Z"
    page = f"{site}/{cap.get('page') or key + '/'}" if cap else f"{site}/"
    anchor = page if "#" in page else page + "#advances"
    self_name = f"feed-{key}.xml" if cap else "feed.xml"
    what = cap["metric"] if cap else "frontier"
    measure = cap["metric"] if cap else "the Artificial Analysis Progress Index"
    pct = "%" if cap and cap["percent"] else ""
    lines = ['<?xml version="1.0" encoding="utf-8"?>', '<feed xmlns="http://www.w3.org/2005/Atom">',
             f"  <title>LLM Frontier: {what} advances</title>",
             f'  <link href="{page}" />',
             f'  <link rel="self" href="{site}/{self_name}" />',
             f"  <id>{site}/{self_name}</id>",
             f"  <updated>{updated}</updated>",
             "  <author><name>CatalystNeuro</name></author>",
             f"  <subtitle>Each entry is a date on which a model became the cheapest way to reach some level of {measure}, through a release or a price change.</subtitle>"]
    for a in entries:
        term = cap["metric"] if cap else PROGRESS_NAME
        title = f"{a['date']}: {a['model']} ({'price change' if a['kind'] == 'price change' else 'new model'}, {term} {a['intelligence_index']:.1f}{pct})"
        # The advance's social card, rendered per (date, base model) group.
        card = f"{site}/images/advances/{key + '/' if cap else ''}{a['date']}-{slugify(a['base'])}.png"
        lines += ["  <entry>", f"    <title>{xml_escape(title)}</title>",
                  f'    <link href="{anchor}" />',
                  f'    <link rel="enclosure" type="image/png" href="{card}" />',
                  f"    <id>{site}/{key + '/' if cap else ''}advance/{a['date']}/{a['slug']}</id>",
                  f"    <updated>{a['date']}T00:00:00Z</updated>",
                  f"    <summary>{xml_escape(describe(a, cap))}</summary>", "  </entry>"]
    lines.append("</feed>")
    feed_path.parent.mkdir(parents=True, exist_ok=True)
    feed_path.write_text("\n".join(lines) + "\n")


def check_live_set(live: dict, history: dict, eras: list, today: str) -> None:
    """Refuse suspicious fetches. A hard floor guards against page breakage;
    a relative floor and a median index shift check guard against the source
    recomposing its index, which must be declared as an era by hand before
    the updater will merge it."""
    if len(live) < 50:
        raise RuntimeError(f"only {len(live)} live models parsed; refusing to update")
    # A capability that history has scores for but no live model reports means
    # the source renamed or dropped its field; merging would erase the scores.
    for cap in CAPABILITIES:
        had = sum(1 for m in history["models"].values() if not m.get("retired") and cap["key"] in (m.get("capabilities") or {}))
        if had and not any(cap["key"] in (rec.get("capabilities") or {}) for rec in live.values()):
            if had < MIN_CAPABILITY_LIVE:
                print(f"::warning::no live model reports {cap['metric']} any more ({had} did); its tab keeps only its archives")
                continue
            raise RuntimeError(
                f"no live model reports {cap['metric']} (field {cap['field']!r}); "
                f"the source may have renamed the field")
    recent_era = any(abs((dt.date.fromisoformat(today) - dt.date.fromisoformat(e["start"])).days) <= 7 for e in eras)
    if recent_era:
        return
    prev_live = sum(1 for m in history["models"].values() if not m.get("retired"))
    if prev_live and len(live) < 0.7 * prev_live:
        raise RuntimeError(
            f"live set dropped from {prev_live} to {len(live)} models; if the source recomposed "
            f"its index, declare an era in data/eras.json before updating")
    shifts = sorted(abs(rec["intelligence_index"] - history["models"][s]["intelligence_index"])
                    for s, rec in live.items() if s in history["models"])
    if shifts and shifts[len(shifts) // 2] > 2.0:
        raise RuntimeError(
            f"median index shift is {shifts[len(shifts) // 2]:.1f} points across {len(shifts)} models; "
            f"if the source recomposed its index, declare an era in data/eras.json before updating")


def parse_args(argv=None):
    p = argparse.ArgumentParser(prog="llm-cost-frontier", description=__doc__.splitlines()[0])
    p.add_argument("--history", type=Path, default=DEFAULT_HISTORY, help="cumulative per-model history (read and rewritten)")
    p.add_argument("--events", type=Path, default=DEFAULT_EVENTS, help="hand-maintained price events")
    p.add_argument("--overrides", type=Path, default=DEFAULT_OVERRIDES, help="hand-maintained corrections to upstream fields")
    p.add_argument("--eras", type=Path, default=DEFAULT_ERAS, help="hand-declared index era boundaries")
    p.add_argument("--out", type=Path, default=DEFAULT_OUTPUT, help="dashboard JSON to write")
    p.add_argument("--feed", type=Path, default=DEFAULT_FEED, help="Atom feed to write")
    p.add_argument("--site", default=DEFAULT_SITE, help="base URL used for links in the feed")
    p.add_argument("--source", default=SOURCE_PAGE, help="Artificial Analysis leaderboard page to read the models from")
    p.add_argument("--decision-history", type=Path, default=DEFAULT_DECISION_HISTORY, help="cumulative Decision Index history (read and rewritten)")
    p.add_argument("--decision-source", default=DECISION_PAGE, help="Artificial Analysis page to read the Decision Index from")
    p.add_argument("--decision-eras", type=Path, default=DEFAULT_DECISION_ERAS, help="hand-declared Decision Index era boundaries")
    p.add_argument("--refresh-progress", action="store_true",
                   help="re-read every release's Progress Index, accepting any shift; for a new version of the index")
    p.add_argument("--offline", action="store_true", help="rebuild the outputs from the stored history without fetching")
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    history = json.loads(args.history.read_text())
    events = json.loads(args.events.read_text())
    overrides = json.loads(args.overrides.read_text()) if args.overrides.exists() else {}
    eras = json.loads(args.eras.read_text()) if args.eras.exists() else []
    decision = json.loads(args.decision_history.read_text()) if args.decision_history.exists() else {"models": {}}
    decision_eras = json.loads(args.decision_eras.read_text()) if args.decision_eras.exists() else []
    if not args.offline:
        today = dt.date.today().isoformat()
        pages = {}

        def fetch_once(url):  # a new release's page serves both its slugs and its scores
            if url not in pages:
                pages[url] = fetch_payload(url)
            return pages[url]

        live = assign_slugs(extract_models(fetch_payload(args.source)), history["models"], fetch_once)
        check_live_set(live, history, eras, today)
        before = json.dumps({k: v for k, v in history.items() if k != "updated_at"}, sort_keys=True)
        history = merge(history, live, today)
        if args.refresh_progress:
            kept = {s: m.pop("progress_index", None) for s, m in history["models"].items()}
            scored = sum(refresh_progress(history["models"], slot, fetch_once) for slot in range(PROGRESS_GROUPS))
            for s, v in kept.items():  # a page that has gone keeps its last value
                if v is not None:
                    history["models"][s].setdefault("progress_index", v)
        else:
            now = dt.datetime.now(dt.timezone.utc)
            scored = refresh_progress(history["models"], now.toordinal() * 8 + now.hour // 3, fetch_once)
        missing = [m["name"] for m in history["models"].values() if not m["retired"] and m.get("progress_index") is None]
        if missing:
            print(f"::warning::live models without a {PROGRESS_NAME}, left off the site: {', '.join(missing)}")
        # The moment the data last changed, shown on the dashboard. A run that
        # changes nothing leaves it alone, so it never forces a commit.
        if json.dumps({k: v for k, v in history.items() if k != "updated_at"}, sort_keys=True) != before:
            history["updated_at"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        args.history.write_text(json.dumps(history, indent=1, sort_keys=True) + "\n")
        print(f"merged {len(live)} live models and read {scored} {PROGRESS_NAME} scores; history now {len(history['models'])} models")
        # The Decision Index comes from a second page. A failure there must not
        # hold back the main update, so the stored Decision Index history is
        # kept and the failure is reported: as a GitHub Actions warning
        # annotation, and as a step output the update workflow turns into an
        # issue, since a refused fetch leaves the tab stale until someone acts.
        decision_error = ""
        try:
            dlive = extract_decision(fetch_payload(args.decision_source))
            check_decision_set(dlive, decision, decision_eras, today)
            decision = merge_decision(decision, dlive, today)
            args.decision_history.write_text(json.dumps(decision, indent=1, sort_keys=True) + "\n")
            print(f"merged {len(dlive)} Decision Index contestants; history now {len(decision['models'])}")
        except Exception as err:  # noqa: BLE001
            decision_error = " ".join(str(err).split())
            print(f"::warning::Decision Index not updated: {decision_error}")
        if os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a") as fh:
                fh.write(f"decision_error={decision_error}\n")
    out = build_output(history, events, overrides, eras, decision, decision_eras)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(out, separators=(",", ":")) + "\n")
    write_feed(out, args.feed, args.site)
    write_feed(out, args.feed.parent / f"feed-{INTELLIGENCE['key']}.xml", args.site, cap=INTELLIGENCE)
    for c in METRIC_PAGES:
        if c["key"] in out["cap_advances"] or not c.get("own"):
            write_feed(out, args.feed.parent / f"feed-{c['key']}.xml", args.site, cap=c)
    print(f"wrote {args.out}, {args.feed}, and {len(METRIC_PAGES) + 1} metric feeds ({out['counts']}) as of {out['updated']}")
    for t, s in out["tier_summary_rebased"].items():
        if s:
            print(f"  {PROGRESS_NAME} >= {t}: {s['collapse']}x from {s['first_date']} to {s['last_date']}, halving ~{s['halving_days']} d")
    return 0
