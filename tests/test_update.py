"""Tests for the update pipeline: payload parsing, history merging, and the
frontier derivations the dashboard renders.

Everything runs offline. Synthetic fixtures are kept small enough to verify by
hand; the tests against the repository's real data check invariants only, so
they keep passing as the data grows.
"""
import datetime as dt
import io
import json
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from llm_cost_frontier.update import (
    CAPABILITIES, DECISION, DECISION_TIERS, FEED_ENTRIES, MIN_PRICE_MOVE, SNAPSHOT_COUNT, TIERS,
    add_months, apply_overrides, assign_slugs, build_output, capability_models, check_decision_set,
    cost_changes, decision_frontier_models, extract_decision, merge_decision,
    describe, enclosing_object, extract_models, fetch_payload,
    frontier_advances, join_and, main, merge, parse_object_at, pareto,
    price_timeline, snapshots, split_variant, taken_clause, tier_records,
    tier_summary, write_feed,
)

REPO = Path(__file__).resolve().parents[1]


def model(name, release, iq, cost, open_weights=False, retired=False, caps=None, obs=None, last_seen="2026-09-01"):
    return dict(
        name=name, creator="Lab", release_date=release, intelligence_index=iq,
        cost_per_task=cost, open_weights=open_weights, capabilities=caps or {},
        retired=retired, first_seen=release, last_seen=last_seen,
        observations=obs if obs is not None else [[release, cost, iq]],
    )


# ---- payload parsing ----

def payload_for(objects):
    return "".join(json.dumps(o) for o in objects)


def source_object(id="id-1", name="Test Model (high)", cost=0.123456, iq=50.06, release="test-model", scores=None, **extra):
    """A leaderboard row. Scores sit under "scores" and the cost is a plain number."""
    o = dict(
        id=id, release=dict(slug=release, name="Test Model"), name=name,
        intelligenceIndex=iq, isOpenWeights=False, deprecated=False,
        modelCreatorName="Lab", scores=scores or {},
        intelligenceIndexCostPerTask=cost,
    )
    o.update(extra)
    return o


def release_object(slug="test-model", date="2026-01-05"):
    """An entry of the list of releases the leaderboard page embeds."""
    return dict(slug=slug, name="Test Model", deprecated=False, releaseDate=date, modelNames=[], creator=dict(slug="lab", name="Lab"))


def test_parse_object_at_handles_nesting_and_strings():
    s = 'x{"a": {"b": "}{"}, "c": [1, 2]}y'
    assert parse_object_at(s, 1) == {"a": {"b": "}{"}, "c": [1, 2]}


def test_enclosing_object_returns_outer_object():
    o = source_object()
    s = payload_for([{"other": 1}, o])
    idx = s.index('"intelligenceIndexCostPerTask"')
    assert enclosing_object(s, idx)["id"] == "id-1"


def test_fetch_payload_joins_escaped_chunks(monkeypatch):
    html = ('<script>self.__next_f.push([1,"{\\"x\\": "])</script>'
            '<script>self.__next_f.push([1,"42}"])</script>')
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout: io.BytesIO(html.encode()))
    assert fetch_payload("https://example.org") == '{"x": 42}'


def test_fetch_payload_rejects_pages_without_chunks(monkeypatch):
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout: io.BytesIO(b"<html></html>"))
    with pytest.raises(RuntimeError):
        fetch_payload("https://example.org")


def test_extract_models_reads_fields_and_capabilities():
    o = source_object(scores={"terminalbench-2-1": 0.789, "automationbench-aa": 0.444}, omniscience=-10.76,
                      intelligenceIndexTimePerTask=224.867, outputSpeed=136.72, timeToFirstToken=5.2024)
    got = extract_models(payload_for([release_object(), o]))["id-1"]
    assert got["aa_id"] == "id-1"
    assert got["release"] == "test-model"
    assert got["name"] == "Test Model (high)"
    assert got["creator"] == "Lab"
    assert got["release_date"] == "2026-01-05"
    assert got["intelligence_index"] == 50.1
    assert got["cost_per_task"] == 0.123456
    assert got["capabilities"] == {"coding": 78.9, "knowledge": -10.8, "agentic": 44.4}
    assert (got["time_per_task"], got["speed_tps"], got["ttft"]) == (224.87, 136.7, 5.2)


def test_extract_models_normalizes_elo_metrics():
    # GDPval-AA arrives as a raw Elo; clamp((Elo - 500) / 2000) as a percent.
    objs = [release_object()] + [source_object(id=i, scores={"gdpval-aa-normalized": elo})
                                 for i, elo in (("a", 1866.27), ("b", 300.0), ("c", 2600.0))]
    got = extract_models(payload_for(objs))
    assert [got[i]["capabilities"]["knowledgework"] for i in "abc"] == [68.3, 0.0, 100.0]


def test_extract_models_skips_invalid_entries():
    objs = [
        release_object(),
        source_object(id="free-model", cost=0.0),
        source_object(id="unmeasured", cost=None),
        source_object(id="undated", release="release-without-a-date"),
        source_object(id="kept"),
    ]
    assert set(extract_models(payload_for(objs))) == {"kept"}


def leaderboard_row(aa_id, name, release="rel"):
    return dict(live_record(name, "2026-01-01", 50.0, 1.0), aa_id=aa_id, release=release)


def test_assign_slugs_keeps_known_slugs_by_id_then_name():
    models = {
        "by-id": dict(model("Old Name", "2026-01-01", 50.0, 1.0), aa_id="id-a"),
        "by-name": model("Named", "2026-01-01", 50.0, 1.0),
        "gone": model("Returning", "2026-01-01", 50.0, 1.0, retired=True),
    }
    rows = {"id-a": leaderboard_row("id-a", "New Name"), "id-b": leaderboard_row("id-b", "Named"),
            "id-c": leaderboard_row("id-c", "Returning")}

    def no_fetch(url):
        raise AssertionError("known models need no page")

    got = assign_slugs(rows, models, no_fetch)
    assert set(got) == {"by-id", "by-name", "gone"}
    assert got["by-id"]["name"] == "New Name"  # a rename upstream keeps its history
    assert "release" not in got["by-id"]


def test_assign_slugs_reads_new_slugs_from_the_release_page():
    # The default variant's slug is the bare release slug, which the name does not give away.
    page = payload_for([dict(id="id-max", slug="rel", name="Rel (Max)"), dict(id="id-low", slug="rel-low", name="Rel (Low)")])
    fetched = []

    def fetch(url):
        fetched.append(url)
        return page

    rows = {"id-max": leaderboard_row("id-max", "Rel (Max)"), "id-low": leaderboard_row("id-low", "Rel (Low)")}
    got = assign_slugs(rows, {}, fetch)
    assert {slug: rec["name"] for slug, rec in got.items()} == {"rel": "Rel (Max)", "rel-low": "Rel (Low)"}
    assert fetched == ["https://artificialanalysis.ai/models/rel"]  # one read per release


def test_assign_slugs_falls_back_to_the_name(capsys):
    def broken(url):
        raise OSError("page gone")

    got = assign_slugs({"id-x": leaderboard_row("id-x", "Rel 2.5 (High)")}, {}, broken)
    assert set(got) == {"rel-2-5-high"}
    assert "::warning::" in capsys.readouterr().out


def test_assign_slugs_refuses_two_rows_on_one_slug():
    models = {"m": dict(model("M", "2026-01-01", 50.0, 1.0), aa_id="id-a")}
    rows = {"id-a": leaderboard_row("id-a", "M (renamed)"), "id-b": leaderboard_row("id-b", "M")}
    with pytest.raises(RuntimeError):
        assign_slugs(rows, models, lambda url: "")


def test_assign_slugs_never_hands_a_known_models_slug_to_a_new_model(capsys):
    # The source moved Step 5 Preview off the step-5 page when it released Step 5.
    models = {"step-5": dict(model("Step 5 Preview", "2026-09-18", 28.5, 3.9), aa_id="id-preview")}
    page = payload_for([dict(id="id-step5", slug="step-5", name="Step 5"),
                        dict(id="id-preview", slug="step-5-preview", name="Step 5 Preview")])
    preview = leaderboard_row("id-preview", "Step 5 Preview", release="step-5")
    step5 = leaderboard_row("id-step5", "Step 5", release="step-5")
    for rows in ({"id-preview": preview, "id-step5": step5}, {"id-step5": step5, "id-preview": preview}):
        got = assign_slugs(rows, models, lambda url: page)
        assert {slug: rec["name"] for slug, rec in got.items()} == {"step-5": "Step 5 Preview", "step-5-2026-01-01": "Step 5"}
    assert "the slug step-5 belongs to Step 5 Preview" in capsys.readouterr().out


def test_assign_slugs_keeps_a_retired_models_slug_and_history_apart():
    models = {
        "rel": dict(model("Rel", "2026-01-01", 40.0, 1.0, retired=True), aa_id="id-old"),
        "rel-2026-01-01": dict(model("Rel (other)", "2026-01-01", 40.0, 1.0, retired=True), aa_id="id-other"),
    }
    page = payload_for([dict(id="id-new", slug="rel", name="Rel 2")])
    got = assign_slugs({"id-new": leaderboard_row("id-new", "Rel 2")}, models, lambda url: page)
    assert set(got) == {"rel-2026-01-01-2"}


def test_assign_slugs_still_matches_a_slug_stored_before_ids_were_recorded():
    # Before ids were recorded the source's slug was the identity, so a model returning on it is the same model.
    models = {"rel": model("Rel (old name)", "2026-01-01", 40.0, 1.0, retired=True)}
    page = payload_for([dict(id="id-new", slug="rel", name="Rel")])
    got = assign_slugs({"id-new": leaderboard_row("id-new", "Rel")}, models, lambda url: page)
    assert set(got) == {"rel"}


def test_merge_records_the_source_id_and_keeps_it():
    history = {"updated": "2026-09-01", "models": {"m": model("M", "2026-01-01", 50.0, 1.0)}}
    merge(history, {"m": dict(live_record("M", "2026-01-01", 50.0, 1.0), aa_id="id-a")}, "2026-09-02")
    assert history["models"]["m"]["aa_id"] == "id-a"
    merge(history, {"m": live_record("M", "2026-01-01", 50.0, 1.0)}, "2026-09-03")
    assert history["models"]["m"]["aa_id"] == "id-a"
    merge(history, {"n": live_record("N", "2026-01-01", 50.0, 1.0)}, "2026-09-04")
    assert "aa_id" not in history["models"]["n"]


# ---- history merging ----

def live_record(name, release, iq, cost, caps=None):
    return dict(name=name, creator="Lab", release_date=release, intelligence_index=iq,
                cost_per_task=cost, open_weights=False, capabilities=caps or {})


def test_merge_appends_observation_only_on_change():
    history = {"updated": "2026-09-01", "models": {"m": model("M", "2026-01-01", 50.0, 1.0)}}
    merge(history, {"m": live_record("M", "2026-01-01", 50.0, 1.0)}, "2026-09-02")
    m = history["models"]["m"]
    assert m["observations"] == [["2026-01-01", 1.0, 50.0]]
    assert m["last_seen"] == "2026-09-02"
    merge(history, {"m": live_record("M", "2026-01-01", 50.0, 0.8)}, "2026-09-03")
    m = history["models"]["m"]  # merge rebuilds the record
    assert m["observations"] == [["2026-01-01", 1.0, 50.0], ["2026-09-03", 0.8, 50.0]]


def test_merge_ignores_index_noise_below_threshold():
    history = {"updated": "2026-09-01", "models": {"m": model("M", "2026-01-01", 50.0, 1.0)}}
    merge(history, {"m": live_record("M", "2026-01-01", 50.04, 1.0)}, "2026-09-02")
    assert len(history["models"]["m"]["observations"]) == 1
    merge(history, {"m": live_record("M", "2026-01-01", 50.1, 1.0)}, "2026-09-03")
    assert len(history["models"]["m"]["observations"]) == 2


def test_merge_retires_missing_models_and_keeps_their_data():
    history = {"updated": "2026-09-01", "models": {
        "m": model("M", "2026-01-01", 50.0, 1.0),
        "gone": model("Gone", "2025-06-01", 30.0, 0.5),
    }}
    merge(history, {"m": live_record("M", "2026-01-01", 50.0, 1.0)}, "2026-09-02")
    gone = history["models"]["gone"]
    assert gone["retired"]
    assert gone["observations"] == [["2025-06-01", 0.5, 30.0]]


def test_merge_carries_capabilities_forward_when_absent_from_live():
    history = {"updated": "2026-09-01", "models": {
        "m": model("M", "2026-01-01", 50.0, 1.0, caps={"coding": 80.0}),
    }}
    merge(history, {"m": live_record("M", "2026-01-01", 50.0, 1.0)}, "2026-09-02")
    assert history["models"]["m"]["capabilities"] == {"coding": 80.0}
    merge(history, {"m": live_record("M", "2026-01-01", 50.0, 1.0, caps={"coding": 81.0})}, "2026-09-03")
    assert history["models"]["m"]["capabilities"] == {"coding": 81.0}


def test_merge_seeds_observations_for_legacy_records():
    legacy = model("M", "2026-01-01", 50.0, 1.0)
    del legacy["observations"]
    legacy["last_seen"] = "2026-08-01"
    history = {"updated": "2026-09-01", "models": {"m": legacy}}
    merge(history, {"m": live_record("M", "2026-01-01", 50.0, 1.0)}, "2026-09-02")
    assert history["models"]["m"]["observations"] == [["2026-08-01", 1.0, 50.0]]


def test_apply_overrides_sets_flag_and_tolerates_unknown_slugs(capsys):
    models = {"m": model("M", "2026-01-01", 50.0, 1.0)}
    apply_overrides(models, {"open_weights": {"m": {"value": True}, "ghost": {"value": True}}})
    assert models["m"]["open_weights"] is True
    assert "ghost" in capsys.readouterr().out


# ---- dates and snapshots ----

def test_add_months_clamps_day_and_wraps_year():
    assert add_months(dt.date(2026, 1, 31), 1) == dt.date(2026, 2, 28)
    assert add_months(dt.date(2024, 1, 31), 1) == dt.date(2024, 2, 29)
    assert add_months(dt.date(2026, 11, 15), 3) == dt.date(2027, 2, 15)
    assert add_months(dt.date(2026, 1, 15), -2) == dt.date(2025, 11, 15)


def test_snapshots_end_today_and_step_two_months():
    out = snapshots(dt.date(2026, 9, 4))
    assert len(out) == SNAPSHOT_COUNT
    assert out[-1] == ["2026-09-04", "today"]
    dates = [dt.date.fromisoformat(d) for d, _ in out[:-1]]
    assert dates[-1] == dt.date(2026, 9, 1)
    assert all((b.year - a.year) * 12 + b.month - a.month == 2 for a, b in zip(dates, dates[1:]))


def test_snapshots_on_the_first_use_the_previous_month():
    out = snapshots(dt.date(2026, 9, 1))
    assert out[-2][0] == "2026-08-01"


# ---- price timeline and events ----

def test_cost_changes_applies_price_events_before_the_cut():
    events = [{"slug_prefix": "alpha", "cut_date": "2026-02-15", "multiplier_before": 5.0}]
    m = model("Alpha", "2026-01-01", 40.0, 1.0)
    assert cost_changes("alpha", m, events) == [
        ["2026-01-01", 5.0, 40.0, None, "at launch price"],
        ["2026-02-15", 1.0, 40.0, None, "price cut (released 2026-01-01)"],
    ]
    late = model("Alpha 2", "2026-03-01", 40.0, 1.0)
    assert cost_changes("alpha-2", late, events) == [["2026-03-01", 1.0, 40.0, None, None]]


def test_cost_changes_dates_observed_changes():
    m = model("M", "2026-01-01", 50.0, 0.4,
              obs=[["2026-01-01", 0.5, 50.0], ["2026-06-01", 0.4, 50.0]])
    changes = cost_changes("m", m, [])
    assert [c[:2] for c in changes] == [["2026-01-01", 0.5], ["2026-06-01", 0.4]]
    assert "price change observed" in changes[1][4]


def test_cost_changes_records_index_moves_without_cost_moves():
    m = model("M", "2026-01-01", 45.0, 0.5,
              obs=[["2026-01-01", 0.5, 50.0], ["2026-09-05", 0.5, 45.0]])
    changes = cost_changes("m", m, [])
    assert [(c[0], c[2]) for c in changes] == [("2026-01-01", 50.0), ("2026-09-05", 45.0)]
    assert changes[1][4] is None  # an index move alone is not a price change


def test_price_timeline_is_sorted_by_date():
    models = {
        "a": model("A", "2026-02-01", 40.0, 1.0),
        "b": model("B", "2026-01-01", 50.0, 2.0),
    }
    dates = [e[0] for e in price_timeline(models, [])]
    assert dates == sorted(dates)


# ---- frontier machinery ----

def test_pareto_keeps_undominated_and_ties():
    state = {"a": (1.0, 40.0), "b": (2.0, 50.0), "dom": (2.5, 45.0), "tie": (1.0, 40.0)}
    assert pareto(state) == {"a", "b", "tie"}


def test_split_variant():
    assert split_variant("GPT-6 Astra (xhigh)") == ("GPT-6 Astra", "xhigh")
    assert split_variant("GLM-5.3-Flash") == ("GLM-5.3-Flash", None)


def test_tier_records_track_the_running_minimum():
    models = {
        "a": model("A", "2026-01-01", 45.0, 1.0),
        "b": model("B", "2026-02-01", 50.0, 2.0),
        "c": model("C", "2026-03-01", 46.0, 0.5),
    }
    recs = tier_records(models, events=[], tiers=[40])["40"]
    assert [(r[0], r[1], r[2]) for r in recs] == [
        ("2026-01-01", 1.0, "A"), ("2026-03-01", 0.5, "C")]


def three_model_history():
    return {
        "alpha": model("Alpha", "2026-01-01", 40.0, 1.0),
        "beta": model("Beta", "2026-02-01", 50.0, 2.0),
        "gamma": model("Gamma", "2026-03-01", 45.0, 0.5),
    }


def test_frontier_advances_for_releases():
    models = three_model_history()
    advances = frontier_advances(models, [], tier_records(models, []))
    by_model = {a["model"]: a for a in advances}
    assert list(by_model) == ["Gamma", "Beta", "Alpha"]  # newest first

    beta = by_model["Beta"]
    assert beta["kind"] == "new model"
    assert beta["ceiling_from"] == 40.0
    assert (beta["owns_from"], beta["owns_to"]) == (40.0, 50.0)

    gamma = by_model["Gamma"]
    assert gamma["taken_from"] == ["Beta", "Alpha"]
    assert gamma["displaced"] == ["Alpha"]
    assert gamma["ceiling_from"] is None
    assert 40 in gamma["records"]


def test_frontier_advances_reports_large_price_drops():
    models = three_model_history()
    models["gamma"]["observations"].append(["2026-06-01", 0.4, 45.0])
    models["gamma"]["cost_per_task"] = 0.4
    advances = frontier_advances(models, [], {})
    cut = [a for a in advances if a["kind"] == "price change"]
    assert len(cut) == 1
    assert cut[0]["model"] == "Gamma"
    assert cut[0]["date"] == "2026-06-01"
    assert cut[0]["previous_cost"] == 0.5


def test_frontier_advances_ignores_price_wiggles_below_threshold():
    models = three_model_history()
    wiggle = 0.5 - MIN_PRICE_MOVE / 2
    models["gamma"]["observations"].append(["2026-06-01", wiggle, 45.0])
    models["gamma"]["cost_per_task"] = wiggle
    advances = frontier_advances(models, [], {})
    assert not [a for a in advances if a["kind"] == "price change"]


def test_frontier_advances_ignores_price_increases():
    models = three_model_history()
    models["gamma"]["observations"].append(["2026-06-01", 0.8, 45.0])
    models["gamma"]["cost_per_task"] = 0.8
    advances = frontier_advances(models, [], {})
    assert not [a for a in advances if a["kind"] == "price change"]


def test_variant_departure_is_not_a_displacement():
    models = {
        "big": model("Big (high)", "2026-01-01", 50.0, 2.0),
        "big-low": model("Big (low)", "2026-01-01", 40.0, 1.0),
        "rival": model("Rival", "2026-02-01", 45.0, 0.5),
    }
    advances = frontier_advances(models, [], {})
    rival = next(a for a in advances if a["model"] == "Rival")
    # Big (low) leaves the frontier, but Big (high) remains, so the base model
    # is not displaced.
    assert rival["displaced"] == []


def test_tier_summary_collapse_and_halving():
    recs = {"40": [["2026-01-01", 1.0, "A", 45.0], ["2026-03-02", 0.25, "C", 46.0]],
            "60": [["2026-01-01", 1.0, "A", 60.0]],
            "70": []}
    out = tier_summary(recs)
    assert out["40"]["collapse"] == 4.0
    assert out["40"]["halving_days"] == 30  # 60 days / log2(4)
    assert out["60"]["collapse"] == 1.0 and out["60"]["halving_days"] is None
    assert out["70"] is None


def test_tier_summary_pools_declines_across_eras():
    # Old era: 1.0 -> 0.25 over 60 days (two halvings). New era: the cost
    # basis resets to 0.6, then falls to 0.3 over 40 days (one halving).
    # The ratio 0.25 -> 0.6 across the boundary must contribute nothing.
    recs = {"40": [["2026-01-01", 1.0, "A", 45.0], ["2026-03-02", 0.25, "C", 46.0],
                   ["2026-09-05", 0.6, "C", 41.0], ["2026-10-15", 0.3, "D", 42.0]]}
    out = tier_summary(recs, eras=ERAS)["40"]
    assert out["first_date"] == "2026-01-01" and out["last_date"] == "2026-10-15"
    assert out["collapse"] == 8.0  # 4x within the old era times 2x within the new
    assert out["halving_days"] == 33  # (60 + 40) days per 3 halvings


def test_tier_summary_ignores_a_cost_rise_at_the_boundary_only():
    # A single new-era record after an old-era decline: the higher new-suite
    # cost is not a regression, and the old decline still sets the estimate.
    recs = {"40": [["2026-01-01", 1.0, "A", 45.0], ["2026-03-02", 0.25, "C", 46.0],
                   ["2026-09-05", 0.6, "C", 41.0]]}
    out = tier_summary(recs, eras=ERAS)["40"]
    assert out["collapse"] == 4.0
    assert out["halving_days"] == 30
    assert out["last_cost"] == 0.6  # the current record is still the new-era one


def test_capability_models_substitutes_scores():
    models = {
        "a": model("A", "2026-01-01", 40.0, 1.0, caps={"coding": 80.0}),
        "b": model("B", "2026-02-01", 50.0, 2.0),
    }
    cm = capability_models(models, "coding")
    assert set(cm) == {"a"}
    assert cm["a"]["intelligence_index"] == 80.0
    assert models["a"]["intelligence_index"] == 40.0  # original untouched


# ---- index eras ----

ERAS = [{"start": "2026-09-05", "note": "index recomposed"}]


def era_history():
    """Two old-era models; one re-scored under the new index, one not."""
    return {
        "stale": model("Stale", "2026-01-01", 55.0, 0.10),
        "fresh": model("Fresh", "2026-02-01", 50.0, 0.20,
                       obs=[["2026-02-01", 0.20, 50.0], ["2026-09-05", 0.30, 42.0]]),
    }


def test_model_era_follows_the_last_observation():
    models = era_history()
    from llm_cost_frontier.update import model_era
    assert model_era(models["stale"], ERAS) == 0
    assert model_era(models["fresh"], ERAS) == 1


def test_tier_records_reset_at_the_era_boundary():
    models = era_history()
    recs = tier_records(models, [], tiers=[40], eras=ERAS)["40"]
    # Old era: Stale set the record at 0.10. New era: only Fresh competes,
    # and its higher new-suite cost is a fresh record, not compared to 0.10.
    assert [(r[0], r[1], r[2]) for r in recs] == [
        ("2026-01-01", 0.10, "Stale"), ("2026-09-05", 0.30, "Fresh")]


def test_era_records_open_on_the_first_fetch():
    # The updater was down from the boundary until 09-08. Gap is released on
    # 09-06 but first measured on 09-08 with everyone else; it must not hold
    # the new era's record alone before Fresh's cheaper re-measurement lands.
    models = era_history()
    models["fresh"]["observations"][-1][0] = "2026-09-08"
    models["gap"] = model("Gap", "2026-09-06", 45.0, 0.50, obs=[["2026-09-08", 0.50, 45.0]])
    recs = tier_records(models, [], tiers=[40], eras=ERAS)["40"]
    assert [(r[0], r[1], r[2]) for r in recs] == [
        ("2026-01-01", 0.10, "Stale"), ("2026-09-08", 0.30, "Fresh")]



def test_settled_date_waits_for_the_first_fetch():
    # The updater was down from the boundary until 09-08; the basis is
    # unmeasured until then, so it cannot have settled on 09-05.
    from llm_cost_frontier.update import settled_date
    models = era_history()
    models["fresh"]["observations"][-1][0] = "2026-09-08"
    assert settled_date(models, [], ERAS) == "2026-09-08"
    assert settled_date(era_history(), [], ERAS) == "2026-09-05"

def test_stale_models_cannot_hold_new_era_records():
    models = era_history()
    recs = tier_records(models, [], tiers=[50], eras=ERAS)["50"]
    # Stale's 55.0 is an old-era score; Fresh's new score is 42. Nothing
    # reaches new-50, so the tier has no record after the boundary.
    assert [r[2] for r in recs] == ["Stale"]


def test_rebase_observations_produce_no_advances():
    models = era_history()
    advances = frontier_advances(models, [], {}, eras=ERAS)
    assert all(a["date"] < "2026-09-05" for a in advances)


def test_models_released_after_the_boundary_still_advance():
    models = era_history()
    models["newcomer"] = model("Newcomer", "2026-09-06", 45.0, 0.05,
                               obs=[["2026-09-06", 0.05, 45.0]])
    advances = frontier_advances(models, [], {}, eras=ERAS)
    new = [a for a in advances if a["date"] >= "2026-09-05"]
    assert [a["model"] for a in new] == ["Newcomer"]
    # It competes only against re-scored models: Stale's old 55 does not
    # block it from the ceiling.
    assert new[0]["ceiling_from"] == 42.0


def test_post_boundary_price_cut_still_advances():
    models = era_history()
    models["fresh"]["observations"].append(["2026-09-10", 0.25, 42.0])
    advances = frontier_advances(models, [], {}, eras=ERAS)
    cut = [a for a in advances if a["kind"] == "price change"]
    assert [(a["date"], a["previous_cost"]) for a in cut] == [("2026-09-10", 0.30)]


def test_readded_models_do_not_leak_old_scores_into_the_new_era():
    # "Readded" is dropped at the boundary and only re-measured on Sep 7, so
    # between the boundary and its re-measurement it must not sit on the
    # frontier at its old score, and its re-measurement is not an advance.
    models = era_history()
    models["readded"] = model("Readded", "2026-03-01", 60.0, 0.05,
                              obs=[["2026-03-01", 0.05, 60.0], ["2026-09-07", 0.40, 45.0]])
    models["newcomer"] = model("Newcomer", "2026-09-06", 44.0, 0.10,
                               obs=[["2026-09-06", 0.10, 44.0]])
    advances = frontier_advances(models, [], {}, eras=ERAS)
    new = {a["model"]: a for a in advances if a["date"] >= "2026-09-05"}
    assert set(new) == {"Newcomer"}
    # Newcomer pushed the ceiling above Fresh's 42; Readded's old 60 is gone.
    assert new["Newcomer"]["ceiling_from"] == 42.0


def test_mass_move_dates_detects_correlated_shifts():
    from llm_cost_frontier.update import mass_move_dates
    models = {}
    for i in range(10):
        models[f"m{i}"] = model(f"M{i}", "2026-01-01", 30.0 + i, 1.0,
                                obs=[["2026-01-01", 1.0, 30.0 + i], ["2026-06-01", 1.2, 30.0 + i]])
    assert mass_move_dates(models, []) == ["2026-06-01"]


def test_past_era_baseline_settles_after_a_mass_remeasurement():
    from llm_cost_frontier.update import era_snapshots
    # A frozen past era's baseline moves to its settled measurements when a
    # mass re-measurement follows its start within the settling window.
    models = {}
    for i in range(10):
        models[f"m{i}"] = model(f"M{i}", "2026-01-01", 40.0 + i, 1.0,
                                obs=[["2026-01-01", 1.0, 50.0 + i], ["2026-05-01", 1.5, 40.0 + i],
                                     ["2026-05-03", 2.0, 40.0 + i], ["2026-09-05", 2.5, 40.0 + i]])
    eras = [{"start": "2026-05-01"}, {"start": "2026-09-05"}]
    out = era_snapshots(eras, dt.date(2026, 9, 9), models, [])
    assert out[1][0] == ["2026-05-03", "May 3, 2026"]
    assert out[1][-1] == ["2026-09-04", "Sep 4, 2026"]


def test_mass_cost_moves_are_not_price_changes():
    # Ten models re-measured 20% more expensive on one day is a suite change;
    # one model's lone deep cut on another day is a price change.
    models = {}
    for i in range(10):
        models[f"m{i}"] = model(f"M{i}", "2026-01-01", 30.0 + i, 1.0,
                                obs=[["2026-01-01", 1.0, 30.0 + i], ["2026-06-01", 1.2, 30.0 + i]])
    models["m9"]["observations"].append(["2026-07-01", 0.5, 39.0])
    advances = frontier_advances(models, [], {})
    kinds = [(a["date"], a["kind"]) for a in advances if a["kind"] == "price change"]
    assert kinds == [("2026-07-01", "price change")]


def test_rebased_models_scale_history_onto_the_current_basis():
    from llm_cost_frontier.update import rebased_models
    models = era_history()
    # Fresh: old obs 0.20 at score 50 (v-old), current 0.30 at 42. A pre-era
    # price of 0.10 (half the era-end 0.20) rebases to half of today's 0.30.
    models["fresh"]["observations"] = [["2026-02-01", 0.10, 50.0], ["2026-06-01", 0.20, 50.0],
                                       ["2026-09-05", 0.30, 42.0]]
    models["fresh"]["cost_per_task"] = 0.30
    models["fresh"]["intelligence_index"] = 42.0
    out = rebased_models(models, ERAS)
    assert "stale" not in out  # never measured on the current basis
    robs = out["fresh"]["observations"]
    assert robs[0] == ["2026-02-01", 0.15, 42.0]
    assert robs[1] == ["2026-06-01", 0.30, 42.0]
    assert robs[2] == ["2026-09-05", 0.30, 42.0]
    recs = tier_records(out, [], tiers=[40])["40"]
    assert [(r[0], r[1]) for r in recs] == [("2026-02-01", 0.15)]  # continuous, no reset


def test_time_rides_observations_and_big_moves_append():
    history = {"updated": "2026-09-01", "models": {"m": model("M", "2026-01-01", 50.0, 1.0)}}
    live = live_record("M", "2026-01-01", 50.0, 0.8)
    live["time_per_task"] = 120.0
    merge(history, {"m": live}, "2026-09-02")
    m = history["models"]["m"]
    assert m["observations"][-1] == ["2026-09-02", 0.8, 50.0, 120.0]
    assert m["time_per_task"] == 120.0
    # A 25% speedup with unchanged price and score appends its own row.
    live2 = live_record("M", "2026-01-01", 50.0, 0.8)
    live2["time_per_task"] = 90.0
    merge(history, {"m": live2}, "2026-09-03")
    m = history["models"]["m"]
    assert m["observations"][-1] == ["2026-09-03", 0.8, 50.0, 90.0]
    # A small wiggle does not.
    live3 = live_record("M", "2026-01-01", 50.0, 0.8)
    live3["time_per_task"] = 95.0
    merge(history, {"m": live3}, "2026-09-04")
    assert history["models"]["m"]["observations"][-1][0] == "2026-09-03"


def test_time_models_project_onto_the_time_axis():
    from llm_cost_frontier.update import time_models
    models = {
        "a": model("A", "2026-01-01", 45.0, 1.0),
        "b": model("B", "2026-02-01", 50.0, 2.0,
                   obs=[["2026-02-01", 2.0, 50.0], ["2026-06-01", 2.0, 50.0, 300.0]]),
    }
    models["a"]["time_per_task"] = 60.0
    models["b"]["time_per_task"] = 300.0
    tm = time_models(models, [])
    # A has no dated times: its latest time stands across its life.
    assert [o[1] for o in tm["a"]["observations"]] == [60.0]
    # B's dated time is used from its date; earlier rows fall back to it.
    assert [o[1] for o in tm["b"]["observations"]] == [300.0, 300.0]
    recs = tier_records(tm, [], tiers=[40])["40"]
    assert [(r[0], r[1]) for r in recs] == [("2026-01-01", 60.0)]


def test_backfill_time_series_records_times_and_respects_cutoff():
    from llm_cost_frontier.update import backfill_time_series, dated_times
    m = model("M", "2026-07-01", 50.0, 1.0,
              obs=[["2026-07-01", 1.0, 50.0], ["2026-08-15", 0.8, 50.0], ["2026-09-11", 0.8, 45.0, 200.0]])
    history = {"updated": "2026-09-11", "models": {"m": m}}
    series = {
        "2026-07-10": {"m": 100.0},   # no row that day: goes to time_history
        "2026-07-20": {"m": 105.0},   # within 20% of the last record: skipped
        "2026-08-15": {"m": 140.0},   # annotates the existing row
        "2026-09-06": {"m": 90.0},    # at/after the cutoff: never touched
    }
    n = backfill_time_series(history, series, cutoff="2026-09-05")
    m = history["models"]["m"]
    assert n == 2
    # The cost timeline gained no rows; only the annotation and the side record.
    assert [o[0] for o in m["observations"]] == ["2026-07-01", "2026-08-15", "2026-09-11"]
    assert m["observations"][1] == ["2026-08-15", 0.8, 50.0, 140.0]
    assert m["time_history"] == [["2026-07-10", 100.0]]
    assert dated_times(m) == {"2026-07-10": 100.0, "2026-08-15": 140.0, "2026-09-11": 200.0}
    # A second run writes nothing.
    assert backfill_time_series(history, series, cutoff="2026-09-05") == 0


def test_backfill_never_disturbs_the_price_event_timeline():
    from llm_cost_frontier.update import backfill_time_series
    events = [{"slug_prefix": "m", "cut_date": "2026-07-30", "multiplier_before": 5.0}]
    m = model("M", "2026-06-01", 50.0, 1.0, obs=[["2026-08-19", 1.0, 50.0]])
    history = {"updated": "2026-09-11", "models": {"m": m}}
    before = cost_changes("m", m, events)
    n = backfill_time_series(history, {"2026-07-08": {"m": 60.0}}, "2026-09-05")
    assert n == 1
    m = history["models"]["m"]
    assert m["time_history"] == [["2026-07-08", 60.0]]
    # The reconstructed price timeline is identical: the hand-recorded cut
    # keeps its date and the launch price stays backdated to release.
    assert cost_changes("m", m, events) == before


def test_era_time_models_scopes_times_to_one_era():
    from llm_cost_frontier.update import era_time_models
    m = model("M", "2026-02-01", 50.0, 1.0,
              obs=[["2026-02-01", 1.0, 55.0], ["2026-07-10", 1.0, 55.0, 100.0],
                   ["2026-08-15", 0.8, 55.0, 140.0], ["2026-09-11", 0.8, 45.0, 200.0]])
    m["time_history"] = [["2026-07-20", 130.0]]
    out = era_time_models({"m": m}, ERAS, 0)
    assert out["m"]["observations"] == [["2026-07-10", 100.0, 55.0], ["2026-07-20", 130.0, 55.0], ["2026-08-15", 140.0, 55.0]]
    # Era records begin when measuring began, not at the model's release.
    assert out["m"]["release_date"] == "2026-07-10"
    assert out["m"]["intelligence_index"] == 55.0
    # A model with no era measurements is absent.
    assert era_time_models({"m": model("N", "2026-02-01", 50.0, 1.0)}, ERAS, 0) == {}


def test_time_models_ignore_old_era_measurements():
    from llm_cost_frontier.update import time_models
    m = model("M", "2026-02-01", 50.0, 1.0,
              obs=[["2026-02-01", 1.0, 55.0], ["2026-07-10", 1.0, 55.0, 100.0], ["2026-09-12", 0.8, 50.0]])
    m["time_per_task"] = None
    # Only a v4.1 time exists: the model has no time on the current basis.
    assert time_models({"m": m}, ERAS) == {}
    # With a current-era time, the old-era measurement still never leaks in.
    m2 = model("M", "2026-02-01", 50.0, 1.0,
               obs=[["2026-02-01", 1.0, 55.0], ["2026-07-10", 1.0, 55.0, 100.0], ["2026-09-12", 0.8, 50.0, 300.0]])
    m2["time_per_task"] = 300.0
    tm = time_models({"m": m2}, ERAS)
    assert all(o[1] == 300.0 for o in tm["m"]["observations"])


def test_backfilled_rows_are_not_frontier_events():
    a = model("A", "2026-01-01", 50.0, 1.0, obs=[["2026-01-01", 1.0, 50.0], ["2026-02-10", 1.0, 50.0, 90.0]])
    b = model("B", "2026-02-10", 48.0, 2.0)
    models = {"a": a, "b": b}
    records = tier_records(models, [])
    advs = frontier_advances(models, [], records)
    assert all(not (x["model"] == "A" and x["date"] == "2026-02-10") for x in advs)


def test_cheap_end_price_cuts_register_as_advances():
    # A one-cent absolute move is invisible under the flat threshold, but a
    # 33% cut on a cheap frontier model is news; a 2% wiggle still is not.
    a = model("A", "2026-01-01", 50.0, 0.03,
              obs=[["2026-01-01", 0.03, 50.0], ["2026-02-01", 0.02, 50.0]])
    models = {"a": a}
    advs = frontier_advances(models, [], tier_records(models, []))
    assert any(x["kind"] == "price change" and x["date"] == "2026-02-01" for x in advs)
    b = model("B", "2026-01-01", 50.0, 0.03,
              obs=[["2026-01-01", 0.03, 50.0], ["2026-02-01", 0.0295, 50.0]])
    models = {"b": b}
    advs = frontier_advances(models, [], tier_records(models, []))
    assert not any(x["kind"] == "price change" for x in advs)


def test_metric_pages_stay_in_sync_with_the_template():
    from llm_cost_frontier import pages
    for path, content in pages.generate().items():
        assert path.exists(), f"{path} missing; run python -m llm_cost_frontier.pages"
        assert path.read_text() == content, (
            f"{path} is stale; site/index.html changed without re-running "
            "python -m llm_cost_frontier.pages")


def test_capability_feed_speaks_the_metric():
    import tempfile
    from pathlib import Path as P
    from llm_cost_frontier.update import CAPABILITIES, write_feed
    cap = CAPABILITIES[0]
    out = {"updated": "2026-09-11", "advances": [],
           "cap_advances": {cap["key"]: [dict(
               date="2026-09-03", model="M (high)", base="M", variant="high", slug="m-high",
               creator="X", intelligence_index=89.9, cost_per_task=1.72, previous_cost=None,
               kind="new model", open_weights=False, owns_from=80.0, owns_to=89.9,
               records=[80], taken_from=[], ceiling_from=None, displaced=[])]}}
    with tempfile.TemporaryDirectory() as td:
        fp = P(td) / f"feed-{cap['key']}.xml"
        write_feed(out, fp, "https://example.com", cap=cap)
        t = fp.read_text()
    assert f"LLM Frontier: {cap['metric']} advances" in t
    assert f"https://example.com/feed-{cap['key']}.xml" in t
    assert f"{cap['key']}/advance/2026-09-03/m-high" in t
    assert f"{cap['metric']} 89.9%" in t
    assert f"New cost record for {cap['metric']} \u2265 80%" in t


def test_release_date_override_moves_the_advance():
    from llm_cost_frontier.update import apply_overrides
    models = {"m": model("M", "2026-09-17", 50.0, 1.0, obs=[["2026-09-22", 1.0, 50.0]])}
    apply_overrides(models, {"release_date": {"m": {"value": "2026-09-22", "note": "listed early"}}})
    assert models["m"]["release_date"] == "2026-09-22"
    advances = frontier_advances(models, [], tier_records(models, []))
    assert [a["date"] for a in advances] == ["2026-09-22"]


def test_check_live_set_guards():
    from llm_cost_frontier.update import check_live_set
    history = {"models": {f"m{i}": model(f"M{i}", "2026-01-01", 50.0, 1.0) for i in range(100)}}
    live_same = {f"m{i}": live_record(f"M{i}", "2026-01-01", 50.0, 1.0) for i in range(100)}
    check_live_set(live_same, history, [], "2026-09-06")  # no complaint

    with pytest.raises(RuntimeError, match="only 30 live models"):
        check_live_set(dict(list(live_same.items())[:30]), history, [], "2026-09-06")

    with pytest.raises(RuntimeError, match="live set dropped"):
        check_live_set(dict(list(live_same.items())[:60]), history, [], "2026-09-06")

    # A capability field that vanishes from every live model is refused.
    scored = {"models": {s: dict(m, capabilities={"coding": 50.0}) for s, m in history["models"].items()}}
    with pytest.raises(RuntimeError, match="Terminal-Bench 2.1"):
        check_live_set(live_same, scored, [], "2026-09-06")

    shifted = {s: live_record(r["name"], "2026-01-01", 45.0, 1.0) for s, r in live_same.items()}
    with pytest.raises(RuntimeError, match="median index shift"):
        check_live_set(shifted, history, [], "2026-09-06")

    # A declared era within a week waives the relative checks.
    check_live_set(shifted, history, ERAS, "2026-09-06")
    check_live_set(dict(list(live_same.items())[:60]), history, ERAS, "2026-09-06")


def test_era_snapshots_split_at_the_boundary():
    from llm_cost_frontier.update import era_snapshots
    out = era_snapshots(ERAS, dt.date(2026, 9, 6))
    assert len(out) == 2
    old, new = out
    # The old era ends the day before the boundary, labeled with its date.
    assert old[-1] == ["2026-09-04", "Sep 4, 2026"]
    assert all(d < "2026-09-05" for d, _ in old)
    # The current era carries the full bi-monthly history: the dashboard
    # reconstructs earlier frontiers on the current basis.
    assert new == snapshots(dt.date(2026, 9, 6))
    # Without eras there is a single list equivalent to snapshots().
    assert era_snapshots([], dt.date(2026, 9, 6)) == [snapshots(dt.date(2026, 9, 6))]


def test_build_output_with_eras():
    history = {"updated": "2026-09-06", "models": era_history()}
    out = build_output(history, events=[], eras=ERAS)
    assert out["eras"] == [["2026-09-05", "index recomposed", "", "", "2026-09-05"]]
    by_name = {r[0]: r for r in out["models"]}
    assert by_name["Stale"][9] == 0 and by_name["Fresh"][9] == 1
    assert all(a["date"] < "2026-09-05" for a in out["advances"])
    s = out["tier_summary"]["40"]
    # First crossed in the old era, current record in the new; the collapse
    # pools within-era declines, which are both flat here.
    assert s["first_date"] == "2026-01-01" and s["last_date"] == "2026-09-05"
    assert s["collapse"] == 1.0 and s["halving_days"] is None


# ---- output assembly ----

def test_build_output_shape():
    history = {"updated": "2026-09-04", "models": three_model_history()}
    history["models"]["gamma"]["observations"].append(["2026-06-01", 0.4, 45.0])
    history["models"]["gamma"]["capabilities"] = {"coding": 85.0}
    out = build_output(history, events=[])
    assert out["counts"] == {"total": 3, "live": 3, "retired": 0}
    assert len(out["snapshots"]) == SNAPSHOT_COUNT
    assert [c["key"] for c in out["capabilities"]] == [c["key"] for c in CAPABILITIES]
    names = [r[0] for r in out["models"]]
    assert names == ["Alpha", "Beta", "Gamma"]  # sorted by release date
    for row in out["models"]:
        assert len(row) == 13
        assert len(row[8]) == len(CAPABILITIES)
        assert row[9] == 0  # no eras declared
    alpha, gamma = out["models"][0], out["models"][2]
    assert alpha[7] == 0  # no price changes
    assert [c[:2] for c in gamma[7]] == [["2026-03-01", 0.5], ["2026-06-01", 0.4]]
    assert out["cap_tiers"]["coding"] == [50, 60, 70, 80]
    json.dumps(out)  # everything must be serializable


# ---- posting advances to Bluesky and Mastodon ----

def social_out(*groups):
    """A dashboard output holding only advances; each argument is one advance."""
    return {"advances": list(groups)}


class FakeSocialHttp:
    """Stands in for the network: records every request and answers the
    Bluesky and Mastodon endpoints the poster uses."""

    def __init__(self, fail=()):
        self.calls, self.fail = [], tuple(fail)

    def __call__(self, method, url, headers, body=None):
        self.calls.append((method, url, headers, body))
        if any(f in url for f in self.fail):
            return 500, b'{"error":"InternalServerError","message":"boom"}'
        if "createSession" in url:
            return 200, b'{"accessJwt":"jwt-1","did":"did:plc:poster"}'
        if "resolveHandle" in url:
            return 200, b'{"did":"did:plc:lab"}'
        if "uploadBlob" in url:
            return 200, b'{"blob":{"$type":"blob","ref":{"$link":"bafy"},"mimeType":"image/png","size":3}}'
        if "createRecord" in url:
            return 200, b'{"uri":"at://did:plc:poster/app.bsky.feed.post/1","cid":"c"}'
        if url.endswith("/api/v2/media"):
            return 200, b'{"id":"m1"}'
        if url.endswith("/api/v1/statuses"):
            return 200, b'{"id":"s1","url":"https://social.example/@frontier/1"}'
        return 404, b"{}"

    def records(self):
        return [json.loads(b)["record"] for m, u, h, b in self.calls if "createRecord" in u]

    def statuses(self):
        return [json.loads(b) for m, u, h, b in self.calls if u.endswith("/api/v1/statuses")]


SOCIAL_ENV = {"BLUESKY_HANDLE": "frontier.example.com", "BLUESKY_APP_PASSWORD": "app-pass-123",
              "MASTODON_BASE_URL": "https://social.example", "MASTODON_ACCESS_TOKEN": "tok-456"}


def social_run(tmp_path, out, env=SOCIAL_ENV, http=None, state=None, **kw):
    from llm_cost_frontier.social import run
    path = tmp_path / "posted.json"
    if state is not None:
        path.write_text(json.dumps(state))
    http = http or FakeSocialHttp()
    kw.setdefault("today", dt.date(2026, 11, 10))
    done = run(out, path, tmp_path / "images", {}, env, http=http, sleep=lambda s: None, **kw)
    return done, http, (json.loads(path.read_text()) if path.exists() else None)


def test_social_groups_follow_the_cards():
    from llm_cost_frontier.social import advance_groups, card_path, link_for
    out = social_out(
        advance(date="2026-11-09", model="Zeta (Max)", base="Zeta", variant="Max", intelligence_index=60.0),
        advance(date="2026-11-09", model="Zeta (Low)", base="Zeta", variant="Low", intelligence_index=50.0),
        advance(date="2026-11-01", model="Gamma", intelligence_index=45.0))
    groups = advance_groups(out)
    # One post per base model per date, oldest first, named as its card is.
    assert [g["id"] for g in groups] == ["2026-11-01/gamma", "2026-11-09/zeta"]
    assert [a["variant"] for a in groups[1]["advances"]] == ["Max", "Low"]
    assert card_path(groups[1], Path("build/images")) == Path("build/images/advances/2026-11-09-zeta.png")
    assert link_for(groups[1], "https://example.org/") == "https://example.org/#index~zeta-max"


def test_social_text_says_what_the_card_says():
    from llm_cost_frontier.social import advance_groups, compose
    one = advance_groups(social_out(advance(model="Gamma (High)", base="Gamma", variant="High", owns_from=40.0, records=[40],
                                            taken_from=["Beta"], displaced=["Beta"], open_weights=True)))[0]
    post = compose(one, "mastodon", "https://example.org")
    assert post["text"] == ("Gamma (High): now the cheapest way to reach index 40.0 to 45.0 at $0.40 per task, taking it from Beta, "
                            "which left the frontier. New cost record for index ≥ 40. Open weights.\n"
                            "https://example.org/#index~gamma-high")
    assert post["alt"].startswith("Gamma (High): now the cheapest way") and "Pareto frontier before and after" in post["alt"]
    # Bluesky shows the host and carries the address in a facet.
    assert compose(one, "bluesky", "https://example.org")["text"].endswith("Open weights.\nexample.org")
    # Reasoning levels share one post, and a qualifier they all carry is said once.
    levels = advance_groups(social_out(
        advance(model="Zeta (Max, Default Fallback)", base="Zeta", variant="Max, Default Fallback", intelligence_index=64.0,
                cost_per_task=26.5, owns_from=62.0, owns_to=64.0, ceiling_from=60.0),
        advance(model="Zeta (High, Default Fallback)", base="Zeta", variant="High, Default Fallback", intelligence_index=62.0,
                cost_per_task=9.08, owns_from=60.0, owns_to=62.0, ceiling_from=60.0)))[0]
    post = compose(levels, "mastodon", "https://example.org")
    assert post["text"].startswith("Zeta (High and Max; Default Fallback): now on the cost frontier at 2 reasoning levels, "
                                   "from $9.08 to $26.50 per task. Pushed the intelligence ceiling from 60.0 to 64.0.")
    assert "By reasoning level: High, Default Fallback, $9.08 per task, index 60.0 to 62.0; Max" in post["alt"]
    # A price change too small to print is not worded as a move from $x to $x.
    tiny = advance_groups(social_out(advance(kind="price change", previous_cost=0.067929, cost_per_task=0.067654)))[0]
    assert "price moved" not in compose(tiny, "mastodon")["text"]
    real = advance_groups(social_out(advance(kind="price change", previous_cost=0.8, cost_per_task=0.4)))[0]
    assert "price moved from $0.80 to $0.40 per task" in compose(real, "mastodon")["text"]


def test_social_text_drops_clauses_to_fit_and_never_cuts_a_word():
    from llm_cost_frontier.social import BLUESKY_LIMIT, MASTODON_LIMIT, advance_groups, compose, truncate_words
    long_names = [f"Competitor Model Number {i} Extended" for i in range(5)]
    g = advance_groups(social_out(advance(model="Gamma (High)", base="Gamma", variant="High", records=[30, 40],
                                          taken_from=long_names, displaced=long_names, open_weights=True)))[0]
    handles = {"Lab": {"bluesky": "lab.example.com", "mastodon": "@lab@social.example"}}
    blue = compose(g, "bluesky", "https://example.org", handles)
    assert len(blue["text"]) <= BLUESKY_LIMIT
    # The long "taking it from" clause is what goes; the record and the mention stay.
    assert "taking it from" not in blue["text"] and "New cost record for index ≥ 30 and index ≥ 40." in blue["text"]
    assert blue["mention"] == "@lab.example.com" and "From @lab.example.com." in blue["text"]
    assert blue["text"].split("\n")[0].endswith(".") and blue["text"].endswith("\nexample.org")
    masto = compose(g, "mastodon", "https://example.org", handles)
    assert len(masto["text"]) - len(masto["link"]) + 23 <= MASTODON_LIMIT
    assert "taking it from Competitor Model Number 0 Extended" in masto["text"]
    # The last resort cuts between words and says so.
    cut = truncate_words("alpha beta gamma delta", 14)
    assert cut == "alpha beta…" and len(cut) <= 14
    assert truncate_words("alpha beta", 10) == "alpha beta"
    # Every advance in the repository's own data fits both networks whole.
    if (REPO / "build/llm-frontier.json").exists():
        for group in advance_groups(json.loads((REPO / "build/llm-frontier.json").read_text())):
            b, m = compose(group, "bluesky"), compose(group, "mastodon")
            assert len(b["text"]) <= BLUESKY_LIMIT and "…" not in b["text"]
            assert len(m["text"]) - len(m["link"]) + 23 <= MASTODON_LIMIT


def test_social_facets_use_utf8_byte_offsets(tmp_path):
    from llm_cost_frontier.social import byte_span
    out = social_out(advance(date="2026-11-09", model="Zêta-β (Max)", base="Zêta-β", variant="Max", creator="Lab"))
    (tmp_path / "images/advances").mkdir(parents=True)
    (tmp_path / "images/advances/2026-11-09-z-ta.png").write_bytes(b"png")
    from llm_cost_frontier.social import run
    http = FakeSocialHttp()
    (tmp_path / "posted.json").write_text('{"bluesky": []}')
    run(out, tmp_path / "posted.json", tmp_path / "images", {"Lab": {"bluesky": "@lab.example.com"}},
        {k: v for k, v in SOCIAL_ENV.items() if k.startswith("BLUESKY")}, site="https://example.org",
        today=dt.date(2026, 11, 10), http=http)
    record = http.records()[0]
    raw = record["text"].encode("utf-8")
    link, mention = record["facets"]
    assert raw[link["index"]["byteStart"]:link["index"]["byteEnd"]].decode() == "example.org"
    assert link["features"][0] == {"$type": "app.bsky.richtext.facet#link", "uri": "https://example.org/#index~z-ta-max"}
    assert raw[mention["index"]["byteStart"]:mention["index"]["byteEnd"]].decode() == "@lab.example.com"
    assert mention["features"][0] == {"$type": "app.bsky.richtext.facet#mention", "did": "did:plc:lab"}
    # The offsets are bytes, not characters: the accented name pushes them out.
    assert link["index"]["byteStart"] > record["text"].rindex("example.org")
    assert byte_span("é x", "x") == (3, 4)
    # The card went up as a blob with alt text, and the session token never leaves the headers.
    image = record["embed"]["images"][0]
    assert image["image"]["ref"]["$link"] == "bafy" and image["alt"].startswith("Zêta-β (Max): now the cheapest way")
    upload = next(c for c in http.calls if "uploadBlob" in c[1])
    assert upload[3] == b"png" and upload[2]["Authorization"] == "Bearer jwt-1"


def test_social_first_run_marks_history_and_posts_nothing(tmp_path):
    out = social_out(advance(date="2026-11-09", model="Zeta", base="Zeta"), advance(date="2026-06-01"))
    done, http, state = social_run(tmp_path, out)
    assert http.calls == []
    assert state == {"bluesky": ["2026-06-01/gamma", "2026-11-09/zeta"], "mastodon": ["2026-06-01/gamma", "2026-11-09/zeta"]}
    # The next advance is the first one posted, once to each network.
    out["advances"].append(advance(date="2026-11-10", model="Eta", base="Eta"))
    done, http, state = social_run(tmp_path, out)
    assert done == {"bluesky": ["2026-11-10/eta"], "mastodon": ["2026-11-10/eta"]}
    assert len(http.records()) == len(http.statuses()) == 1
    assert http.statuses()[0]["status"].startswith("Eta: now the cheapest way")
    assert "2026-11-10/eta" in state["bluesky"] and "2026-11-10/eta" in state["mastodon"]
    # And only once.
    done, http, state = social_run(tmp_path, out)
    assert done == {"bluesky": [], "mastodon": []} and http.calls == []
    # A network switched on later starts from its own first run.
    done, http, state = social_run(tmp_path, out, state={"bluesky": []}, env=dict(SOCIAL_ENV, BLUESKY_APP_PASSWORD=""))
    assert http.calls == [] and state["bluesky"] == [] and len(state["mastodon"]) == 3


def test_social_age_window_and_per_run_cap(tmp_path):
    out = social_out(*[advance(date=f"2026-11-{d:02d}", model=f"M{d}", base=f"M{d}") for d in (1, 6, 7, 8, 9, 10)])
    empty = {"bluesky": [], "mastodon": []}
    # Nov 1 and Nov 6 are past the three-day window on Nov 10; the rest go oldest first.
    done, http, state = social_run(tmp_path, out, state=empty)
    assert done["bluesky"] == done["mastodon"] == ["2026-11-07/m7", "2026-11-08/m8", "2026-11-09/m9", "2026-11-10/m10"]
    assert "2026-11-01/m1" not in state["bluesky"] and "2026-11-06/m6" not in state["bluesky"]
    # The cap holds a burst back; what is left goes on the next run.
    done, http, state = social_run(tmp_path, out, state=empty, max_posts=2)
    assert done["bluesky"] == ["2026-11-07/m7", "2026-11-08/m8"]
    done, http, state = social_run(tmp_path, out, max_posts=2)
    assert done["bluesky"] == ["2026-11-09/m9", "2026-11-10/m10"]
    done, http, state = social_run(tmp_path, out, state=empty, max_age_days=0)
    assert done["mastodon"] == ["2026-11-10/m10"]


def test_social_records_only_what_a_network_accepted(tmp_path, capsys):
    out = social_out(advance(date="2026-11-09", model="Zeta", base="Zeta"), advance(date="2026-11-10", model="Eta", base="Eta"))
    empty = {"bluesky": [], "mastodon": []}
    # Bluesky refuses the record; Mastodon is unaffected, and nothing is raised.
    done, http, state = social_run(tmp_path, out, state=empty, http=FakeSocialHttp(fail=["createRecord"]))
    assert done == {"bluesky": [], "mastodon": ["2026-11-09/zeta", "2026-11-10/eta"]}
    assert state == {"bluesky": [], "mastodon": ["2026-11-09/zeta", "2026-11-10/eta"]}
    printed = capsys.readouterr().out
    assert "::warning::bluesky: could not post 2026-11-09/zeta" in printed and "returned 500: boom" in printed
    assert "app-pass-123" not in printed and "tok-456" not in printed and "jwt-1" not in printed
    # It stops at the first refusal, so the order of posts is kept for the retry.
    assert len([c for c in http.calls if "createRecord" in c[1]]) == 1
    # The other way round: a bad Mastodon login leaves Bluesky posting.
    done, http, state = social_run(tmp_path, out, state=empty, http=FakeSocialHttp(fail=["/api/v1/statuses"]))
    assert done == {"bluesky": ["2026-11-09/zeta", "2026-11-10/eta"], "mastodon": []}
    # The retry posts what was refused, with the same idempotency key as before.
    first_key = next(c[2]["Idempotency-Key"] for c in http.calls if c[1].endswith("/api/v1/statuses"))
    done, http, state = social_run(tmp_path, out)
    assert done == {"bluesky": [], "mastodon": ["2026-11-09/zeta", "2026-11-10/eta"]}
    assert next(c[2]["Idempotency-Key"] for c in http.calls if c[1].endswith("/api/v1/statuses")) == first_key
    # A missing card image costs the picture, not the post.
    assert "media_ids" not in http.statuses()[0]


def test_social_without_credentials_does_nothing(tmp_path, capsys):
    out = social_out(advance(date="2026-11-10", model="Eta", base="Eta"))
    done, http, state = social_run(tmp_path, out, env={})
    assert done == {} and http.calls == [] and state is None
    assert "nothing to do" in capsys.readouterr().out
    # Half a credential pair is no credentials.
    done, http, state = social_run(tmp_path, out, env={"BLUESKY_HANDLE": "frontier.example.com"})
    assert http.calls == [] and state is None


def test_social_dry_run_prints_and_writes_nothing(tmp_path, capsys):
    from llm_cost_frontier.social import main
    out = social_out(advance(date="2026-11-09", model="Zeta", base="Zeta"), advance(date="2026-11-10", model="Eta", base="Eta"))
    (tmp_path / "out.json").write_text(json.dumps(out))
    state = tmp_path / "posted.json"
    state.write_text('{"bluesky": ["2026-11-09/zeta"], "mastodon": []}')
    before = state.read_text()
    args = ["--data", str(tmp_path / "out.json"), "--state", str(state), "--images", str(tmp_path / "images"),
            "--handles", str(tmp_path / "handles.json"), "--site", "https://example.org", "--today", "2026-11-10"]
    assert main(args + ["--dry-run"]) == 0
    printed = capsys.readouterr().out
    assert "bluesky: 1 advance(s) to post" in printed and "mastodon: 2 advance(s) to post" in printed
    assert printed.count("Eta: now the cheapest way to reach index 0.0 to 45.0 at $0.40 per task.") >= 2
    assert "[link] https://example.org/#index~eta" in printed and "(missing; the post goes out without it)" in printed
    assert state.read_text() == before
    # With no state file a dry run reports the first-run rule and still writes nothing.
    state.unlink()
    assert main(args + ["--dry-run"]) == 0
    assert "first run; would mark 2 existing advances as posted" in capsys.readouterr().out and not state.exists()
    # --preview shows the latest posts whatever the state says.
    assert main(args + ["--preview", "1"]) == 0
    printed = capsys.readouterr().out
    assert "--- bluesky: 2026-11-10/eta" in printed and "--- mastodon: 2026-11-10/eta" in printed and not state.exists()


def test_social_mastodon_upload_waits_for_processing():
    from llm_cost_frontier.social import Mastodon
    calls, naps = [], []
    def http(method, url, headers, body=None):
        calls.append((method, url, headers, body))
        if method == "POST":
            return 202, b'{"id":"m9"}'
        return (206, b"{}") if len(calls) < 3 else (200, b'{"id":"m9"}')
    m = Mastodon({"MASTODON_BASE_URL": "social.example/", "MASTODON_ACCESS_TOKEN": "tok"}, http, sleep=naps.append)
    assert m.base == "https://social.example" and m.upload(b"png", "alt text") == "m9"
    assert [c[0] for c in calls] == ["POST", "GET", "GET"] and len(naps) == 2
    body = calls[0][3]
    assert b'name="description"\r\n\r\nalt text\r\n' in body and b"Content-Type: image/png\r\n\r\npng\r\n" in body
    assert calls[0][2]["Content-Type"].startswith("multipart/form-data; boundary=")


def test_join_and_and_taken_clause():
    assert join_and(["A"]) == "A"
    assert join_and(["A", "B"]) == "A and B"
    assert join_and(["A", "B", "C"]) == "A, B, and C"
    assert taken_clause(["A"], ["A"]) == ", taking it from A, which left the frontier"
    assert taken_clause(["A", "B"], ["A", "B"]) == ", taking it from A and B, both of which left the frontier"
    assert taken_clause([], ["C"]) == "; C left the frontier"


def advance(**over):
    a = dict(date="2026-06-01", model="Gamma", base="Gamma", variant=None, creator="Lab",
             slug="gamma", intelligence_index=45.0, cost_per_task=0.4, previous_cost=None,
             kind="new model", open_weights=False, owns_from=0.0, owns_to=45.0,
             records=[], taken_from=[], ceiling_from=None, displaced=[])
    a.update(over)
    return a


def test_describe_price_change_and_records():
    text = describe(advance(kind="price change", previous_cost=0.5, records=[40],
                            taken_from=["Beta"], displaced=["Beta"]))
    assert "price moved from $0.500 to $0.40 per task" in text
    assert "taking it from Beta, which left the frontier" in text
    assert "New cost record for index ≥ 40." in text
    assert text.endswith("Proprietary.")


def test_write_feed_is_valid_atom(tmp_path):
    out = dict(updated="2026-09-04", advances=[advance(), advance(date="2026-05-01", slug="beta", model="Beta", base="Beta")])
    feed = tmp_path / "feed.xml"
    write_feed(out, feed, "https://example.org")
    root = ET.parse(feed).getroot()
    ns = "{http://www.w3.org/2005/Atom}"
    entries = root.findall(f"{ns}entry")
    assert len(entries) == 2
    ids = [e.find(f"{ns}id").text for e in entries]
    assert len(set(ids)) == 2
    enclosures = [l for e in entries for l in e.findall(f"{ns}link") if l.get("rel") == "enclosure"]
    assert len(enclosures) == 2


# ---- static rendering for readers without JavaScript ----

def prerender_fixture(tmp_path):
    """A copy of site/ and a small data file with one capability measured."""
    import shutil
    site = tmp_path / "site"
    shutil.copytree(REPO / "site", site)
    models = {
        "alpha": model("Alpha", "2026-01-01", 40.0, 1.0, caps={"coding": 55.0}),
        "beta": model("Beta (High)", "2026-02-01", 50.0, 2.0, caps={"coding": 72.5}),
        "gamma": model("Gamma", "2026-03-01", 45.0, 0.5, caps={"coding": 61.0}, open_weights=True),
    }
    data = build_output({"updated": "2026-09-04", "updated_at": "2026-09-04T13:05:00Z", "models": models}, events=[])
    return site, json.loads(json.dumps(data))


def test_prerender_writes_what_the_script_writes(tmp_path):
    from llm_cost_frontier import prerender
    site, data = prerender_fixture(tmp_path)
    out = prerender.prerender(site, data)
    home = out[site / "index.html"]
    # The tier table: one row per tier, newest tier first, with its record.
    tiers = home[home.index('id="pfc-tier-table"'):home.index("</tbody>", home.index('id="pfc-tier-table"'))]
    assert tiers.count("<tr>") == len(TIERS)
    assert "\u2265 50" in tiers and "$2.00" in tiers and "February 1, 2026" in tiers and "Beta (High)" in tiers
    assert "not yet reached" in tiers  # nothing has reached index 60
    # The advances, in the dashboard's sentences, grouped under their dates.
    adv = home[home.index('id="pfc-advances"'):home.index('id="pfc-adv-pager"')]
    assert adv.count('class="pfc-adv-day"') == 3
    assert "Now the cheapest way to reach index 0.0 to 45.0 at $0.50 per task" in adv
    assert '<span class="pfc-adv-variant">High: </span>' in adv
    assert "images/advances/2026-02-01-beta.png" in adv and "open weights" in adv
    # The tabs are real links, so the metric pages are reachable without the script.
    assert '<span class="pfc-tab" role="tab" aria-selected="true">Overall</span>' in home
    assert '<a class="pfc-tab" role="tab" aria-selected="false" href="coding/">Coding</a>' in home
    assert "September 4, 2026 at 1:05 PM UTC" in home and '<span class="pfc-count">3</span>' in home
    assert '"dateModified":"2026-09-04"' in home
    # A metric page gets its own data: its tiers, its table, its lead.
    coding = out[site / "coding" / "index.html"]
    assert "\u2265 70%" in coding and "72.5%" in coding and "index 0.0" not in coding
    assert 'id="pfc-cap-table-wrap" hidden' not in coding and 'id="pfc-cap-table-wrap" hidden' in home
    assert "Measured for 3 of 3 tracked models." in coding
    assert 'href="../">Overall</a>' in coding and '<span class="pfc-tab" role="tab" aria-selected="true">Coding</span>' in coding
    assert "../images/advances/coding/" in coding
    # Text from the data is escaped on its way into the page.
    data["models"][0][0] = "A<b>&"
    assert "A<b>&" not in prerender.prerender(site, data)[site / "index.html"]


def test_prerender_is_idempotent_and_lists_the_pages(tmp_path):
    import re
    from llm_cost_frontier import prerender
    site, data = prerender_fixture(tmp_path)
    (site / "images" / "advances").mkdir(parents=True)
    (site / "images" / "advances" / "index.html").write_text("not a page")
    (site / "previews" / "pr-1").mkdir(parents=True)
    (site / "previews" / "pr-1" / "index.html").write_text("a preview")
    first = prerender.prerender(site, data)
    for path, text in first.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    assert prerender.prerender(site, data) == first
    locs = re.findall(r"<loc>([^<]+)</loc>", first[site / "sitemap.xml"])
    root = "https://llm-frontier.catalystneuro.com/"
    assert locs[0] == root and root + "coding/" in locs and root + "methodology/" in locs
    # home, methodology, each metric, the Decision Index, the models index, and each model
    assert len(locs) == len(set(locs)) == 2 + len(CAPABILITIES) + 1 + 1 + 3 + 2
    assert root + "about/" in locs and root + "notes/" in locs
    assert root + "models/" in locs and root + "models/beta-high/" in locs
    assert not any("previews" in u or "images" in u or "404" in u for u in locs)
    assert "<lastmod>2026-09-04</lastmod>" in first[site / "sitemap.xml"]
    ET.fromstring(first[site / "sitemap.xml"])
    # A preview is not the canonical site and gets no sitemap.
    assert site / "sitemap.xml" not in prerender.prerender(site, data, with_sitemap=False)
    # The command writes the same files in place.
    (tmp_path / "data.json").write_text(json.dumps(data))
    assert prerender.main(["--site", str(site), "--data", str(tmp_path / "data.json")]) == 0
    assert (site / "index.html").read_text() == first[site / "index.html"]


def test_prerender_writes_a_page_per_model(tmp_path):
    import re
    from llm_cost_frontier import prerender
    site, data = prerender_fixture(tmp_path)
    data["models"][0][5] = 1  # Alpha is retired
    out = prerender.prerender(site, data)
    index = out[site / "models" / "index.html"]
    assert index.count("<tr><td><a href=") == 3 and 'href="beta-high/"' in index and "<h1>Models</h1>" in index
    beta = out[site / "models" / "beta-high" / "index.html"]
    assert "<h1>Beta (High)</h1>" in beta and "<title>Beta (High): cost per task and Intelligence Index" in beta
    assert 'rel="canonical" href="https://llm-frontier.catalystneuro.com/models/beta-high/"' in beta
    assert 'content="Beta (High) by Lab: Intelligence Index score 50.0 at a measured $2.00 per task' in beta
    # The top of the frontier: cheapest above the next model down, and the ceiling.
    assert "cheapest way to reach any Intelligence Index level above 45.0 and up to 50.0" in beta
    assert "highest-scoring model measured" in beta
    assert 'href="../../#index~beta-high"' in beta and 'href="../../coding/#coding~beta-high"' in beta and "72.5%" in beta
    assert "cheapest model at Intelligence Index \u2265 50, at $2.00 per task" in beta and "(the current record)" in beta
    # The chrome is the home page's, lifted two levels, with the model as the h1.
    assert '<div class="site-title"><a href="../../">' in beta and beta.count("<h1") == 1
    assert 'href="../../models/" aria-current="page"' in beta and 'href="../../style.css"' in beta
    # A dominated model names what beats it; a retired one says so.
    alpha = out[site / "models" / "alpha" / "index.html"]
    assert "is not on the current Pareto frontier" in alpha and '<a href="../gamma/">Gamma</a> reaches Intelligence Index 45.0 for $0.50' in alpha
    assert "retired from live benchmarking" in alpha
    gamma = out[site / "models" / "gamma" / "index.html"]
    assert "open weights" in gamma and "Other Lab models" in gamma
    # Slugs are unique even when two names collapse to the same one.
    data["models"][1][0] = "Gamma!"
    assert {"gamma", "gamma-2", "alpha"} <= {p.parent.name for p in prerender.prerender(site, data)}
    assert not re.search(r"<h1>[^<]*<b>", beta)


def test_prerender_formats_numbers_as_javascript_does():
    from llm_cost_frontier.prerender import fixed, fmt_cost, number, set_inner
    assert fixed(0.125, 2) == "0.13" and f"{0.125:.2f}" == "0.12"  # toFixed rounds the exact half up
    assert fmt_cost(26.54) == "$26.54" and fmt_cost(0.0684) == "$0.068" and fmt_cost(0.003157) == "$0.0032"
    assert number(1.0) == "1" and number(14.6) == "14.6" and number(9) == "9"
    # Replacing an element's contents skips over nested elements of the same
    # tag, and a page without the element is left alone.
    page = '<div id="x"><div>old</div><div>older</div></div><div id="y">keep</div>'
    assert set_inner(page, 'id="x"', "<div>new</div>") == '<div id="x"><div>new</div></div><div id="y">keep</div>'
    assert set_inner(page, 'id="missing"', "new") == page
    assert set_inner('<b class="u">a</b> <b class="u">b</b>', 'class="u"', "c", every=True) == '<b class="u">c</b> <b class="u">c</b>'


@pytest.mark.skipif(not (REPO / "build/llm-frontier.json").exists(), reason="no built data")
def test_prerender_covers_every_page_of_the_real_site(tmp_path):
    import re
    import shutil
    from llm_cost_frontier import prerender
    site = tmp_path / "site"
    shutil.copytree(REPO / "site", site)
    data = json.loads((REPO / "build/llm-frontier.json").read_text())
    out = prerender.prerender(site, data)
    assert len(out) == 2 + len(data["capabilities"]) + 1 + len(data["models"])
    for path, text in out.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.name != "index.html" or "models" in path.parts:
            path.write_text(text)
            continue
        assert re.search(r'<tbody id="pfc-tier-table"><tr>', text), path
        assert 'class="pfc-adv-day"' in text, path
        assert 'class="pfc-updated">&hellip;' not in text and 'class="pfc-count">&hellip;' not in text, path
        assert json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', text).group(1))["@graph"][1]["dateModified"] == data["updated"]
        path.write_text(text)
    assert prerender.prerender(site, data) == out


def test_pages_carry_search_and_link_preview_metadata():
    import re
    from llm_cost_frontier import pages
    home = (REPO / "site/index.html").read_text()
    assert f"<title>{pages.HOME_TITLE}</title>" in home and len(pages.HOME_TITLE) <= 60
    assert pages.json_ld() in home
    for tag in ('name="twitter:card" content="summary_large_image"', 'property="og:url"', 'property="og:site_name"',
                'property="og:image:width" content="1200"', 'property="og:image:alt"'):
        assert tag in home, tag
    titles = set()
    for path, content in pages.generate().items():
        cap = next(c for c in CAPABILITIES + [DECISION] if c["key"] == path.parent.name)
        title = re.search(r"<title>(.*?)</title>", content).group(1)
        assert title.startswith("Cheapest LLMs for ") and cap["metric"] in title
        titles.add(title)
        ld = json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', content).group(1))
        dataset = ld["@graph"][1]
        assert dataset["@type"] == "Dataset" and dataset["url"].endswith(f"/{cap['key']}/") and "license" not in dataset
        assert f'property="og:url" content="https://llm-frontier.catalystneuro.com/{cap["key"]}/"' in content
        assert f"images/{cap['key']}-card.png" in content and "frontier-card.png" not in content
    assert len(titles) == len(CAPABILITIES) + 1
    robots = (REPO / "site/robots.txt").read_text()
    assert "Disallow: /previews/" in robots and "Sitemap: https://llm-frontier.catalystneuro.com/sitemap.xml" in robots
    missing = (REPO / "site/404.html").read_text()
    assert 'content="noindex"' in missing and 'href="/"' in missing and "../" not in missing


# ---- end to end, offline ----

def test_main_offline_writes_outputs(tmp_path):
    (tmp_path / "history.json").write_text(json.dumps(
        {"updated": "2026-09-04", "models": three_model_history()}))
    (tmp_path / "events.json").write_text("[]")
    rc = main(["--offline",
               "--history", str(tmp_path / "history.json"),
               "--events", str(tmp_path / "events.json"),
               "--overrides", str(tmp_path / "overrides.json"),
               "--decision-history", str(tmp_path / "decision-history.json"),
               "--decision-eras", str(tmp_path / "decision-eras.json"),
               "--out", str(tmp_path / "out.json"),
               "--feed", str(tmp_path / "feed.xml")])
    assert rc == 0
    out = json.loads((tmp_path / "out.json").read_text())
    assert out["counts"]["total"] == 3
    ET.parse(tmp_path / "feed.xml")


def test_dashboard_carries_the_update_time():
    history = {"updated": "2026-09-04", "updated_at": "2026-09-04T13:13:00Z", "models": three_model_history()}
    assert build_output(history, events=[])["updated_at"] == "2026-09-04T13:13:00Z"
    del history["updated_at"]
    assert build_output(history, events=[])["updated_at"] is None


# ---- the Decision Index ----

def contestant(slug, name, score, cost, kind="decisionModel", ms=100, creator="Lab"):
    return dict(slug=slug, kind=kind, name=name, hostName="Host", creatorName=creator,
                indexScore=score, costPerTaskUsd=cost, timePerTaskMs=ms, scores={}, calibrationBins=[])


def decision_payload(contestants):
    return 'x:["$","$L3d",null,' + json.dumps({"contestants": contestants, "defaultSlugs": []}) + "]"


def test_extract_decision_reads_contestants_per_1k_tasks():
    got = extract_decision(decision_payload([
        contestant("lab_d1", "d1", 50.33, 1.5144e-05),
        contestant("openai_gpt-x", "GPT-X (Low)", 60.0, 0.0002, kind="llm", ms=1500),
        contestant("lab_free", "Free", 40.0, 0.0),
    ]))
    assert set(got) == {"lab_d1", "openai_gpt-x"}
    assert got["lab_d1"]["cost_per_task"] == 0.015144  # dollars per 1,000 tasks
    assert got["lab_d1"]["intelligence_index"] == 50.3
    assert got["lab_d1"]["kind"] == "decision" and got["openai_gpt-x"]["kind"] == "llm"
    assert got["lab_d1"]["time_per_task"] == 0.1 and got["openai_gpt-x"]["time_per_task"] == 1.5
    with pytest.raises(RuntimeError):
        extract_decision("no contestants here")


def test_extract_decision_names_the_fields_when_none_parse():
    renamed = [{("costPerMillionTasksUsd" if k == "costPerTaskUsd" else k): v
                for k, v in contestant("lab_d1", "d1", 50.0, 2e-05).items()}]
    with pytest.raises(RuntimeError, match="fields are .*costPerMillionTasksUsd"):
        extract_decision(decision_payload(renamed))
    with pytest.raises(RuntimeError, match="first of 2 .* is empty"):
        extract_decision(decision_payload([]) + decision_payload([contestant("lab_d1", "d1", 50.0, 2e-05)]))


def test_merge_decision_dates_by_first_observation_and_keeps_kind():
    live = extract_decision(decision_payload([contestant("lab_d1", "d1", 50.0, 2e-05)]))
    h = merge_decision({"models": {}}, live, "2026-10-19")
    live = extract_decision(decision_payload([contestant("lab_d1", "d1", 50.0, 1e-05)]))
    h = merge_decision(h, live, "2026-10-25")
    m = h["models"]["lab_d1"]
    assert m["release_date"] == "2026-10-19"
    assert m["kind"] == "decision"
    assert [o[:2] for o in m["observations"]] == [["2026-10-19", 0.02], ["2026-10-25", 0.01]]


def test_check_decision_set_refuses_broken_fetches():
    few = {f"s{i}": {} for i in range(3)}
    with pytest.raises(RuntimeError):
        check_decision_set(few, {"models": {}})
    many = {f"s{i}": {} for i in range(12)}
    check_decision_set(many, {"models": {}})
    prev = {"models": {f"s{i}": {"retired": False} for i in range(30)}}
    with pytest.raises(RuntimeError):
        check_decision_set(many, prev)


def test_check_decision_set_refuses_a_recomposition_until_an_era_is_declared():
    prev = {"models": {f"s{i}": {"retired": False, "intelligence_index": 50.0 + i} for i in range(12)}}
    same = {f"s{i}": {"intelligence_index": 50.0 + i} for i in range(12)}
    check_decision_set(same, prev, [], "2026-11-07")
    # Every score moving together is the source re-scoring on a new composition.
    moved = {f"s{i}": {"intelligence_index": 60.0 + i} for i in range(12)}
    with pytest.raises(RuntimeError, match="decision-eras.json"):
        check_decision_set(moved, prev, [], "2026-11-07")
    check_decision_set(moved, prev, [{"start": "2026-11-07"}], "2026-11-08")
    # An era declared long ago does not excuse a new shift.
    with pytest.raises(RuntimeError, match="decision-eras.json"):
        check_decision_set(moved, prev, [{"start": "2026-09-01"}], "2026-11-07")


def test_decision_eras_split_the_tab_at_a_recomposition():
    history = {"updated": "2026-11-10", "models": three_model_history()}
    live = extract_decision(decision_payload([
        contestant("lab_d1", "d1", 62.0, 2e-05),
        contestant("lab_d2", "d2", 45.0, 3e-05),
        contestant("openai_big", "Big (Max)", 79.0, 0.05, kind="llm"),
    ]))
    decision = merge_decision({"models": {}}, live, "2026-10-19")
    # d1 halves its price under v1.0. Then v2.0 re-scores d1 and Big on a
    # costlier suite and drops d2.
    live["lab_d1"]["cost_per_task"] = 0.01
    decision = merge_decision(decision, live, "2026-10-25")
    live = extract_decision(decision_payload([
        contestant("lab_d1", "d1", 73.0, 4e-05),
        contestant("openai_big", "Big (Max)", 77.0, 0.15, kind="llm"),
    ]))
    decision = merge_decision(decision, live, "2026-11-07")
    eras = [{"start": "2026-11-07", "label": "v2.0", "label_before": "v1.0"}]
    out = build_output(history, events=[], decision=decision, decision_eras=eras)
    assert out["decision_eras"] == [["2026-11-07", "", "v2.0", "v1.0", "2026-11-07"]]
    assert [s[-1] for s in out["decision_era_snapshots"]] == [["2026-11-06", "Nov 6, 2026"], ["2026-11-10", "today"]]
    # Each contestant belongs to the version it was last measured under, and
    # only the current version's contestants count as live.
    assert {r[0]: r[9] for r in out["decision_models"]} == {"d1": 1, "d2": 0, "Big (Max)": 1}
    assert out["decision_counts"] == {"total": 3, "live": 2, "decision": 1, "llm": 1}
    # Cost records reset at the boundary instead of reading v2.0's costlier
    # suite as a price rise, or its higher scores as a tier newly crossed.
    recs = out["cap_tier_cost"]["decision"]
    assert [(r[0], r[1]) for r in recs["60"]] == [("2026-10-19", 0.02), ("2026-10-25", 0.01), ("2026-11-07", 0.04)]
    assert [(r[0], r[3]) for r in recs["70"]] == [("2026-10-19", 79.0), ("2026-11-07", 73.0)]
    # The current view is one series on the v2.0 basis: current scores, with
    # d1's own price cut carried back as a ratio.
    reb = out["cap_tier_cost_rebased"]["decision"]["60"]
    assert [(r[0], r[1], r[3]) for r in reb] == [("2026-10-19", 0.08, 73.0), ("2026-10-25", 0.04, 73.0)]
    assert out["cap_tier_summary_rebased"]["decision"]["60"]["collapse"] == 2.0
    # A first measurement under the new version is not an advance.
    assert not [a for a in out["cap_advances"]["decision"] if a["date"] >= "2026-11-07"]
    # Speed archives are indexed by the Decision Index's own eras.
    assert len(out["era_cap_tier_time"]["decision"]) == len(out["era_cap_time_advances"]["decision"]) == 1
    # The Intelligence Index's eras are separate, and are untouched.
    assert out["eras"] == [] and out["models"] == build_output(history, events=[])["models"]
    json.dumps(out)


def test_decision_models_join_open_weights_but_not_release_dates():
    main_models = {"gpt-x": model("GPT-X (Low)", "2026-01-01", 50.0, 0.1, open_weights=True)}
    live = extract_decision(decision_payload([
        contestant("openai_gpt-x", "GPT-X (Low)", 60.0, 0.0002, kind="llm"),
        contestant("lab_d1", "d1", 50.0, 2e-05),
    ]))
    h = merge_decision({"models": {}}, live, "2026-10-19")
    dm = decision_frontier_models(h, main_models)
    assert dm["openai_gpt-x"]["open_weights"] is True
    assert dm["openai_gpt-x"]["release_date"] == "2026-10-19"
    assert dm["lab_d1"]["open_weights"] is None


def test_build_output_adds_the_decision_tab():
    history = {"updated": "2026-10-25", "models": three_model_history()}
    live = extract_decision(decision_payload([
        contestant("lab_d1", "d1", 62.0, 2e-05),
        contestant("lab_d2", "d2", 45.0, 3e-05),
        contestant("openai_big", "Big (Max)", 79.0, 0.05, kind="llm"),
    ]))
    decision = merge_decision({"models": {}}, live, "2026-10-19")
    live["lab_d1"]["cost_per_task"] = 0.01
    decision = merge_decision(decision, live, "2026-10-25")
    out = build_output(history, events=[], decision=decision)
    assert [c["key"] for c in out["capabilities"]] == [c["key"] for c in CAPABILITIES] + ["decision"]
    assert out["capabilities"][-1]["own"] and out["capabilities"][-1]["unit"] == DECISION["unit"]
    assert len(out["decision_models"]) == 3
    assert {r[13] for r in out["decision_models"]} == {"decision", "llm"}
    assert out["decision_counts"] == {"total": 3, "live": 3, "decision": 2, "llm": 1}
    assert out["cap_tiers"]["decision"] == DECISION_TIERS == [60, 65, 70, 75]
    # d1's price cut is a dated advance on the Decision Index's own axis.
    cut = [a for a in out["cap_advances"]["decision"] if a["date"] == "2026-10-25"]
    assert [(a["model"], a["kind"]) for a in cut] == [("d1", "price change")]
    assert out["cap_tier_summary"]["decision"]["60"]["collapse"] == 2.0
    # The main outputs are untouched by the decision data.
    assert out["models"] == build_output(history, events=[])["models"]
    feed_text = describe(cut[0], DECISION)
    assert "per 1K tasks" in feed_text and "Proprietary" not in feed_text
    json.dumps(out)


# ---- citation metadata ----

def test_citation_file_names_the_site_and_no_person():
    lines = (REPO / "CITATION.cff").read_text().splitlines()
    fields = dict(line.split(": ", 1) for line in lines if line and not line.startswith((" ", "-")) and ": " in line)
    assert fields["cff-version"] == "1.2.0"
    assert fields["title"] == '"LLM Frontier"'
    assert fields["url"] == '"https://llm-frontier.catalystneuro.com/"'
    assert fields["repository-code"] == '"https://github.com/catalystneuro/llm-frontier"'
    assert fields["license"] == "BSD-3-Clause"
    assert fields["message"].startswith('"') and "Artificial Analysis" in fields["message"]
    # One author, an organization: an entity has a name, a person has given and family names.
    start = lines.index("authors:")
    block = []
    for line in lines[start + 1:]:
        if not line.startswith((" ", "-")):
            break
        block.append(line.strip())
    assert block[0] == '- name: "CatalystNeuro"'
    assert sum(1 for b in block if b.startswith("- ")) == 1
    assert not any("given-names" in b or "family-names" in b for b in block)


# ---- invariants on the real repository data ----

@pytest.mark.skipif(not (REPO / "data/history.json").exists(), reason="repository data not present")
def test_real_history_rebuild_invariants():
    history = json.loads((REPO / "data/history.json").read_text())
    events = json.loads((REPO / "data/price-events.json").read_text())
    out = build_output(history, events)
    assert out["counts"]["total"] == len(out["models"]) >= 50
    names = {r[0] for r in out["models"]}
    dates = [a["date"] for a in out["advances"]]
    assert dates == sorted(dates, reverse=True)
    for a in out["advances"]:
        assert a["model"] in names
        assert a["owns_from"] <= a["owns_to"]
    for records in [out["tier_cost"]] + list(out["cap_tier_cost"].values()):
        for recs in records.values():
            costs = [r[1] for r in recs]
            assert costs == sorted(costs, reverse=True)
            assert all(a[0] <= b[0] for a, b in zip(recs, recs[1:]))
    for key, advs in out["cap_advances"].items():
        for a in advs:
            assert a["model"] in names
    json.dumps(out)
