"""Render social card images for frontier advances and the current frontier.

Each advance gets a 1200x630 PNG showing the scatter of models as they stood on
the advance date, the Pareto frontier before and after, and the advancing model
highlighted. Because the state is reconstructed as of the advance date, a card
never changes once rendered, so existing files are skipped and only new
advances cost anything on the nightly run. A separate card shows the current
frontier, for use as the dashboard page's social preview image.

Unlike the updater, this module needs matplotlib (pip install matplotlib, or
install the package with the [render] extra).
"""
import argparse
import datetime as dt
import json
from pathlib import Path

from .update import (
    DEFAULT_EVENTS,
    DEFAULT_DECISION_ERAS,
    DEFAULT_DECISION_HISTORY,
    DEFAULT_ERAS,
    DEFAULT_HISTORY,
    DEFAULT_OVERRIDES,
    apply_overrides,
    era_index,
    era_opening,
    join_and,
    pareto,
    price_timeline,
    slugify,
    split_variant,
)

DEFAULT_IMAGES = Path("build/images")

# Palette shared with the dashboard at llm-frontier.catalystneuro.com.
C = dict(
    surface="#ffffff", grid="#ecf1f8", axis="#dfe6f1",
    ink="#101642", ink2="#55607a", muted="#68718b", deemph="#c2cbdc",
    old="#9aa4bb", blue="#2a78d6", accent="#eb6834",
)
W_PX, H_PX, DPI = 1200, 630, 100


# Wording and scale for the metric a card is about. main() swaps this per
# capability; the default is the overall Progress Index.
INDEX_METRIC = dict(key=None, term="Progress Index", axis="Artificial Analysis Progress Index", ceiling="the Progress Index ceiling", label=None, percent=False,
                    unit="per task")
METRIC = dict(INDEX_METRIC)


def fmt_cost(c: float) -> str:
    return f"${c:.4f}" if c < 0.01 else f"${c:.3f}" if c < 0.1 else f"${c:.2f}"


def fmt_score(v: float) -> str:
    return f"{v:.1f}%" if METRIC["percent"] else f"{v:.1f}"


def tier_text(t) -> str:
    return f"{METRIC['term']} ≥ {t}" + ("%" if METRIC["percent"] else "")


def long_date(iso: str) -> str:
    d = dt.date.fromisoformat(iso)
    return f"{d.strftime('%B')} {d.day}, {d.year}"


def card_summary(a: dict) -> str:
    """A shorter counterpart of update.describe, sized for two lines on the card."""
    cost = fmt_cost(a["cost_per_task"])
    if f"{a['owns_to']:.1f}" == f"{a['owns_from']:.1f}":
        span = f"{METRIC['term']} {fmt_score(a['owns_to'])}"
    else:
        span = f"{METRIC['term']} {fmt_score(a['owns_from'])} to {fmt_score(a['owns_to'])}"
    if a["kind"] == "price change" and a["previous_cost"]:
        s = f"Price moved from {fmt_cost(a['previous_cost'])} to {cost} {METRIC['unit']}; now the cheapest way to reach {span}."
    elif a.get("ceiling_from") is not None:
        s = f"Pushed {METRIC['ceiling']} from {fmt_score(a['ceiling_from'])} to {fmt_score(a['owns_to'])}, at {cost} {METRIC['unit']}."
    else:
        s = f"Now the cheapest way to reach {span} at {cost} {METRIC['unit']}."
    if a["records"]:
        s += " New cost record for " + join_and([tier_text(t) for t in a["records"]]) + "."
    if a["open_weights"]:
        s += " Open weights."
    return s


def group_table(group: list) -> list:
    """Header and one row per reasoning level, ascending: the level, its cost
    per task (old → new for a price change), and the index range it owns."""
    rows = [("Reasoning level", f"Cost {METRIC['unit']}", f"Owns {METRIC['term']} range")]
    for a in reversed(group):
        cost = fmt_cost(a["cost_per_task"])
        if a["kind"] == "price change" and a["previous_cost"]:
            cost = f"{fmt_cost(a['previous_cost'])} → {cost}"
        rows.append((a["variant"] or a["model"], cost, f"{fmt_score(a['owns_from'])} to {fmt_score(a['owns_to'])}"))
    return rows


def group_notes(group: list) -> str:
    """What the table cannot carry: ceiling pushes, cost records, licensing."""
    notes = []
    ceiling = group[0].get("ceiling_from")
    if ceiling is not None:
        notes.append(f"Pushed {METRIC['ceiling']} from {fmt_score(ceiling)} to {fmt_score(group[0]['owns_to'])}.")
    records = sorted({t for a in group for t in a["records"]})
    if records:
        notes.append("New cost record for " + join_and([tier_text(t) for t in records]) + ".")
    if all(a["open_weights"] for a in group):
        notes.append("Open weights.")
    return " ".join(notes)


def state_at(timeline: list, date: str, before: bool = False, models: dict = None, eras: list = None) -> dict:
    """{slug: (cost, iq)} using the last cost change on or before the date
    (strictly before it when before=True). A model appears only if its last
    change belongs to the same index era as the date, matching the frontier
    logic: values from before a recomposition are not comparable after it.
    Models released before that era count from its start (see era_opening)."""
    state = {}
    last = {}
    for d, cost, slug, iq, _note in timeline:
        if d < date or (d == date and not before):
            state[slug] = (cost, iq)
            last[slug] = d
    if eras:
        e = era_index(date, eras)
        state = {s: v for s, v in state.items() if era_index(last[s], eras) == e}
        if models:
            state = {**era_opening(timeline, models, eras, e), **state}
    return state


def frontier_steps(state: dict, front: set, x_right: float) -> tuple:
    """Staircase (xs, ys) through the frontier members, extended to the right edge."""
    pts = sorted((state[s] for s in front), key=lambda p: p[1])
    xs, ys = [pts[0][0]], [pts[0][1]]
    for cost, iq in pts[1:]:
        xs += [cost, cost]
        ys += [ys[-1], iq]
    xs.append(x_right)
    ys.append(ys[-1])
    return xs, ys


def new_figure(kicker: str, title: str, summary_lines: list, table: list = None):
    import matplotlib.pyplot as plt

    fig = plt.figure(figsize=(W_PX / DPI, H_PX / DPI), dpi=DPI, facecolor=C["surface"])
    fig.text(0.048, 0.945, kicker.upper(), fontsize=12.5, color=C["muted"], va="top")
    # Long variant names would run off the right edge at the full size.
    title_size = 25 if len(title) <= 46 else max(15, int(25 * 46 / len(title)))
    fig.text(0.048, 0.895, title, fontsize=title_size, color=C["ink"], va="top", fontweight="bold")
    y = 0.820
    last = y
    if table:
        cols = (0.048, 0.42, 0.62)
        for r, row in enumerate(table):
            style = dict(fontsize=11, color=C["muted"]) if r == 0 else dict(fontsize=12.5, color=C["ink2"])
            for x, cell in zip(cols, row):
                fig.text(x, y, cell, va="top", **style)
            last = y
            y -= 0.037
        y -= 0.008
    for line in summary_lines[:2]:
        fig.text(0.048, y, line, fontsize=13.5, color=C["ink2"], va="top")
        last = y
        y -= 0.042
    task = f"{METRIC['metric_name']} task" if METRIC.get("own") else "Intelligence Index task"
    fig.text(0.048, 0.028, f"Data: Artificial Analysis · measured cost per {task}",
             fontsize=11.5, color=C["muted"], va="bottom")
    fig.text(0.952, 0.028, "llm-frontier.catalystneuro.com",
             fontsize=12.5, color=C["ink2"], va="bottom", ha="right", fontweight="bold")
    ax = fig.add_axes([0.058, 0.135, 0.894, (last - 0.100) - 0.135])
    return fig, ax


def staircase_y(pts: list, x: float) -> float:
    """Height of the frontier staircase at x: the index of the most capable
    member costing no more than x, or 0 left of the cheapest member."""
    y = 0.0
    for cost, iq in pts:
        if cost <= x:
            y = max(y, iq)
        else:
            break
    return y


def counterfactual(state: dict, state_before: dict, models: dict, base: str) -> dict:
    """The state as it would stand on the date without this base model's
    changes: its changed variants reverted to their prior value, or dropped
    when the date introduced them. Other models' same-day changes remain, so
    the shaded push region credits only this model."""
    cf = {}
    for slug, val in state.items():
        if split_variant(models[slug]["name"])[0] == base and val != state_before.get(slug):
            if slug in state_before:
                cf[slug] = state_before[slug]
        else:
            cf[slug] = val
    return cf


def draw_push_region(ax, state: dict, front: set, state_before: dict, front_before: set, x_right: float):
    """Shade the area this advance gained: between the new frontier and the
    previous one, which bounds it left and right by where the frontier moved."""
    if not front_before:
        return
    new_pts = sorted(state[s] for s in front)
    old_pts = sorted(state_before[s] for s in front_before)
    xs = sorted({p[0] for p in new_pts} | {p[0] for p in old_pts}) + [x_right]
    y_new = [staircase_y(new_pts, x) for x in xs]
    y_old = [staircase_y(old_pts, x) for x in xs]
    # The new frontier is at or above the old one everywhere, so filling
    # between the staircases shades exactly the pushed region; a `where` mask
    # would drop single-segment regions, which matplotlib cannot fill.
    ax.fill_between(xs, y_old, y_new, step="post", color=C["accent"], alpha=0.12,
                    linewidth=0, zorder=1)


def draw_chart(ax, state: dict, models: dict, front: set, state_before: dict = None,
               front_before: set = None, highlights: set = frozenset(), removed: set = frozenset(), y_min: float | None = 0):
    import matplotlib.ticker as mticker

    costs = [c for c, _iq in state.values()]
    iqs = [iq for _c, iq in state.values()]
    xlo, xhi = min(costs) * 0.66, max(costs) * 1.5
    if METRIC["percent"]:
        yhi = min(100, ((int(max(iqs)) + 3) // 10 + 1) * 10)
    else:
        yhi = max(66, ((int(max(iqs)) + 3) // 10 + 1) * 10)
    # The Progress Index has no meaningful zero, so its cards (y_min None)
    # start just below the lowest model.
    if y_min is None or min(iqs) < y_min:
        y_min = (int(min(iqs)) - 3) // 10 * 10

    ax.set_xscale("log")
    ax.set_xlim(xlo, xhi)
    ax.set_ylim(y_min, yhi)
    ax.set_facecolor(C["surface"])
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(C["axis"])
    ax.grid(True, which="major", color=C["grid"], linewidth=1)
    ax.set_axisbelow(True)
    ax.tick_params(colors=C["muted"], labelsize=11, length=0)
    decades = []
    d = 0.0001
    while d <= xhi:
        if d >= xlo:
            decades.append(d)
        d *= 10
    if not decades:  # a very narrow early range can contain no power of ten
        decades = [min(costs)]
    ax.xaxis.set_major_locator(mticker.FixedLocator(decades))
    ax.xaxis.set_major_formatter(mticker.FuncFormatter(
        lambda v, _p: f"${v:.0f}" if v >= 1 else f"${v:.2f}" if v >= 0.01 else f"${v:.4g}"))
    ax.xaxis.set_minor_locator(mticker.NullLocator())
    ax.yaxis.set_major_locator(mticker.MultipleLocator(10 if METRIC["key"] else 20))
    ax.set_xlabel(f"Cost {METRIC['unit']} (log)", fontsize=12, color=C["ink2"])
    ax.set_ylabel(METRIC["axis"], fontsize=12, color=C["ink2"])

    def dots(slugs, color, size, z):
        filled = [state[s] for s in slugs if not models[s]["open_weights"]]
        hollow = [state[s] for s in slugs if models[s]["open_weights"]]
        if filled:
            ax.scatter(*zip(*filled), s=size, color=color, edgecolors=C["surface"], linewidths=1, zorder=z)
        if hollow:
            ax.scatter(*zip(*hollow), s=size, facecolors=C["surface"], edgecolors=color, linewidths=1.6, zorder=z)

    dots([s for s in state if s not in front and s not in highlights and s not in removed], C["deemph"], 26, 2)

    if front_before:
        xs, ys = frontier_steps(state_before, front_before, xhi)
        ax.plot(xs, ys, color=C["old"], linewidth=1.8, linestyle=(0, (5, 4)), zorder=3)
        draw_push_region(ax, state, front, state_before, front_before, xhi)
    xs, ys = frontier_steps(state, front, xhi)
    ax.plot(xs, ys, color=C["blue"], linewidth=2.6, solid_joinstyle="round", zorder=4)
    dots(sorted(removed), C["old"], 42, 5)
    dots([s for s in front if s not in highlights], C["blue"], 42, 5)
    return xlo, xhi


def draw_highlights(ax, group: list, state: dict, xlo: float, xhi: float):
    import math

    def label_left(cost):
        # Above and left of a frontier point is empty by Pareto optimality, so
        # prefer that side unless the dot is too close to the left edge.
        frac = (math.log10(cost) - math.log10(xlo)) / (math.log10(xhi) - math.log10(xlo))
        return frac > 0.25

    for i, a in enumerate(group):
        cost, iq = state[a["slug"]]
        if a["kind"] == "price change" and a["previous_cost"]:
            ax.scatter([a["previous_cost"]], [iq], s=70, facecolors="none",
                       edgecolors=C["accent"], linewidths=1.6, linestyle="--", zorder=6)
            ax.annotate("", xy=(cost, iq), xytext=(a["previous_cost"], iq),
                        arrowprops=dict(arrowstyle="->", color=C["accent"], linewidth=1.6,
                                        linestyle="--", shrinkA=8, shrinkB=8), zorder=6)
        if a["open_weights"]:
            ax.scatter([cost], [iq], s=120, facecolors=C["surface"], edgecolors=C["accent"], linewidths=2.6, zorder=7)
        else:
            ax.scatter([cost], [iq], s=120, color=C["accent"], edgecolors=C["surface"], linewidths=1.6, zorder=7)
        left = label_left(cost)
        if i == 0:  # the highest-index variant carries the model label
            label = a["base"] if len(group) > 1 else a["model"]
            ax.annotate(label, xy=(cost, iq), xytext=(-14 if left else 14, 10),
                        textcoords="offset points", ha="right" if left else "left",
                        fontsize=12.5, color=C["accent"], fontweight="bold", zorder=7)
        if len(group) > 1 and a["variant"] and max(len(g["variant"] or "") for g in group) <= 10:
            # Left of the dot is empty: the staircase rises at the dot's cost
            # and any price arrow sits to its right. Long variant names would
            # collide, so they stay in the subtitle only.
            ax.annotate(a["variant"], xy=(cost, iq), xytext=(-12, -3.5),
                        textcoords="offset points", ha="right", va="center",
                        fontsize=10.5, color=C["accent"], zorder=7)


def draw_removed(ax, removed: set, state: dict, models: dict, xlo: float, xhi: float):
    """Name the models this advance pushed off the frontier: one label per base
    model, on its highest-scoring departed variant. Departed models cluster
    along the old frontier, so each label takes the first slot around its dot
    that does not overlap a dot or a label already placed, and a leader line
    ties it back to its dot."""
    import math

    by_base = {}
    for s in removed:
        b = split_variant(models[s]["name"])[0]
        if b not in by_base or state[s][1] > state[by_base[b]][1]:
            by_base[b] = s
    fs = 10.5
    px = ax.figure.dpi / 72  # points to pixels
    placed = []  # occupied boxes in pixels: (x0, y0, x1, y1)
    for s in by_base.values():  # keep labels off the departed dots themselves
        dx, dy = ax.transData.transform(state[s])
        placed.append((dx - 6 * px, dy - 6 * px, dx + 6 * px, dy + 6 * px))

    def overlaps(box):
        return any(box[0] < q[2] and q[0] < box[2] and box[1] < q[3] and q[1] < box[3] for q in placed)

    for b, s in sorted(by_base.items(), key=lambda kv: state[kv[1]][0]):
        cost, iq = state[s]
        dx, dy = ax.transData.transform((cost, iq))
        w, h = len(b) * fs * 0.58 * px, fs * 1.25 * px
        frac = (math.log10(cost) - math.log10(xlo)) / (math.log10(xhi) - math.log10(xlo))
        # Right of the dot is preferred: departed dots sit on the old frontier
        # to the right of the advance, so a label on the left would cross the
        # shaded push region or the new staircase. Near the right edge the
        # label goes left instead. Slots step downwards on the preferred side,
        # so neighbouring labels stack into a column, and only then switch sides.
        sides = [True, False] if frac > 0.75 else [False, True]  # True: label sits left of the dot
        slots = [(left, drop) for left in sides for drop in (-14, -28, -42, -56, -70)]
        for left, drop in slots:
            ox = -12 if left else 12
            x0 = dx + ox * px - (w if left else 0)
            y0 = dy + drop * px - h
            box = (x0, y0, x0 + w, y0 + h)
            if not overlaps(box):
                break
        placed.append(box)
        ax.annotate(b, xy=(cost, iq), xytext=(ox, drop),
                    textcoords="offset points", ha="right" if left else "left", va="top",
                    fontsize=fs, color=C["ink2"], zorder=6,
                    arrowprops=dict(arrowstyle="-", color=C["muted"], linewidth=0.8, shrinkA=4, shrinkB=3))


def add_legend(ax, price_change: bool, removed: bool = False):
    from matplotlib.lines import Line2D

    handles = [
        Line2D([], [], color=C["blue"], linewidth=2.6, label="frontier after"),
        Line2D([], [], color=C["old"], linewidth=1.8, linestyle=(0, (5, 4)), label="frontier before"),
        Line2D([], [], marker="o", color="none", markerfacecolor=C["accent"],
               markeredgecolor=C["surface"], markersize=9, label="this advance"),
        Line2D([], [], marker="o", color="none", markerfacecolor=C["surface"],
               markeredgecolor=C["ink2"], markeredgewidth=1.6, markersize=8, label="open weights"),
    ]
    if removed:
        handles.insert(3, Line2D([], [], marker="o", color="none", markerfacecolor=C["old"],
                                 markeredgecolor=C["surface"], markersize=9, label="left the frontier"))
    if price_change:
        handles.insert(3, Line2D([], [], marker="o", color="none", markerfacecolor="none",
                                 markeredgecolor=C["accent"], markeredgewidth=1.6, markersize=9,
                                 label="previous price"))
    ax.legend(handles=handles, loc="lower right", frameon=False, fontsize=10.5,
              labelcolor=C["ink2"], handletextpad=0.5, borderaxespad=0.2)


def save(fig, path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=DPI, facecolor=C["surface"], metadata={"Software": "llm-cost-frontier"})
    import matplotlib.pyplot as plt

    plt.close(fig)


def wrap(text: str, width: int = 108) -> list:
    import textwrap

    return textwrap.wrap(text, width=width)


def render_group(group: list, models: dict, timeline: list, path: Path, eras: list = None):
    """One card for all of a base model's advances on one date. The group is
    ordered by descending intelligence index, matching the advances list."""
    a0 = group[0]
    date, base = a0["date"], a0["base"]
    state = state_at(timeline, date, models=models, eras=eras)
    front = pareto(state)
    state_cf = counterfactual(state, state_at(timeline, date, before=True, models=models, eras=eras), models, base)
    front_cf = pareto(state_cf)
    kinds = {a["kind"] for a in group}
    what = (METRIC["label"] + " frontier advance") if METRIC["label"] else "Frontier advance"
    parts = [what, long_date(date)] + (sorted(kinds) if len(kinds) == 1 else []) + [a0["creator"]]
    if len(group) > 1:
        title = base
        table = group_table(group)
        summary_lines = wrap(group_notes(group)) if group_notes(group) else []
    else:
        title = a0["model"]
        table = None
        summary_lines = wrap(card_summary(a0))
    fig, ax = new_figure(" · ".join(parts), title, summary_lines, table)
    highlights = {a["slug"] for a in group}
    removed = frozenset(front_cf - front - highlights)
    xlo, xhi = draw_chart(ax, state, models, front, state_cf, front_cf, highlights=highlights, removed=removed,
                          y_min=None if METRIC["key"] is None else 0)
    draw_highlights(ax, group, state, xlo, xhi)
    draw_removed(ax, removed, state, models, xlo, xhi)
    add_legend(ax, price_change=any(a["kind"] == "price change" and a["previous_cost"] for a in group),
               removed=bool(removed))
    save(fig, path)


def render_current(out: dict, models: dict, timeline: list, path: Path, eras: list = None, cap: dict = None):
    """The site's social card: the current frontier picture. With a
    capability, that metric's own card for its page. A metric no longer
    measured on the current cost basis keeps the last card it had."""
    state = state_at(timeline, out["updated"], models=models, eras=eras)
    if not state:
        return
    front = pareto(state)
    live = sum(1 for m in models.values() if not m["retired"])
    if cap:
        summary = f"The cheapest way to reach each level of {cap['metric']}, across {live} measured models."
        summaries = (out.get("cap_tier_summary") or {}).get(cap["key"]) or {}
        pct = "%" if cap["percent"] else ""
        # The headline stat comes from the tier with the longest record, so a
        # tier crossed two weeks ago cannot put a 5-day halving on the card.
        def span(t):
            r = summaries[t]
            return (dt.date.fromisoformat(r["last_date"]) - dt.date.fromisoformat(r["first_date"])).days
        candidates = [t for t in summaries if summaries.get(t) and summaries[t].get("halving_days")]
        top_tier = max(candidates, key=span) if candidates else None
        if top_tier:
            top = summaries[top_tier]
            first = dt.date.fromisoformat(top["first_date"])
            summary += (f" {cap['metric']} ≥ {top_tier}{pct} cost has fallen {top['collapse']:g}x since "
                        f"{first.strftime('%B %Y')}, halving about every {top['halving_days']} days.")
        title = f"LLM Frontier: {cap['label']}"
    else:
        summary = (f"The cheapest way to reach each level of the Artificial Analysis "
                   f"Progress Index, across {live} live models.")
        top = (out.get("tier_summary_rebased") or {}).get("300")
        if top and top.get("halving_days"):
            first = dt.date.fromisoformat(top["first_date"])
            summary += (f" Progress Index ≥ 300 cost has fallen {top['collapse']:g}x since "
                        f"{first.strftime('%B %Y')}, halving about every {top['halving_days']} days.")
        title = "The LLM Frontier"
    fig, ax = new_figure(f"Updated {long_date(out['updated'])}", title, wrap(summary))
    draw_chart(ax, state, models, front, y_min=0 if cap else None)
    save(fig, path)


def parse_args(argv=None):
    p = argparse.ArgumentParser(prog="llm-cost-frontier-render", description=__doc__.splitlines()[0])
    p.add_argument("--history", type=Path, default=DEFAULT_HISTORY, help="cumulative per-model history to read")
    p.add_argument("--events", type=Path, default=DEFAULT_EVENTS, help="hand-maintained price events")
    p.add_argument("--overrides", type=Path, default=DEFAULT_OVERRIDES, help="hand-maintained corrections to upstream fields")
    p.add_argument("--eras", type=Path, default=DEFAULT_ERAS, help="hand-declared index era boundaries")
    p.add_argument("--decision-history", type=Path, default=DEFAULT_DECISION_HISTORY, help="cumulative Decision Index history to read")
    p.add_argument("--decision-eras", type=Path, default=DEFAULT_DECISION_ERAS, help="hand-declared Decision Index era boundaries")
    p.add_argument("--out", type=Path, default=DEFAULT_IMAGES, help="directory to write images into")
    p.add_argument("--force", action="store_true", help="re-render advance cards that already exist")
    return p.parse_args(argv)


def main(argv=None):
    try:
        import matplotlib
    except ImportError:
        raise SystemExit("rendering needs matplotlib: pip install matplotlib")
    matplotlib.use("Agg")
    # Dollar amounts in the card text would otherwise be parsed as TeX math.
    matplotlib.rcParams["text.parse_math"] = False

    args = parse_args(argv)
    from .update import build_output

    history = json.loads(args.history.read_text())
    events = json.loads(args.events.read_text())
    overrides = json.loads(args.overrides.read_text()) if args.overrides.exists() else {}
    eras = json.loads(args.eras.read_text()) if args.eras.exists() else []
    decision = json.loads(args.decision_history.read_text()) if args.decision_history.exists() else {"models": {}}
    decision_eras = json.loads(args.decision_eras.read_text()) if args.decision_eras.exists() else []
    out = build_output(history, events, overrides, eras, decision, decision_eras)

    from .update import CAPABILITIES, DECISION, INTELLIGENCE, capability_models, decision_frontier_models, progress_models

    models = progress_models(history["models"])

    global METRIC
    # One card set per metric: the overall index in advances/, and each
    # capability in advances/<key>/, matching the paths the dashboard links.
    metric_sets = [(dict(INDEX_METRIC), models, out["advances"], args.out / "advances")]
    # The other Overall score, in advances/intelligence/. It has no page of its
    # own, so it gets no summary card.
    met = dict(key=INTELLIGENCE["key"], term=INTELLIGENCE["metric"], axis=f"Artificial Analysis {INTELLIGENCE['metric']}",
               ceiling=f"the {INTELLIGENCE['metric']} ceiling", label=INTELLIGENCE["label"], percent=False, unit="per task", no_page=True)
    metric_sets.append((met, history["models"], out["intelligence"]["advances"], args.out / "advances" / INTELLIGENCE["key"]))
    for c in CAPABILITIES:
        advs = (out.get("cap_advances") or {}).get(c["key"]) or []
        if advs:
            met = dict(key=c["key"], term=c["metric"], axis=c["metric"],
                       ceiling=f"the {c['metric']} ceiling", label=c["label"], percent=c["percent"], unit="per task")
            metric_sets.append((met, capability_models(models, c["key"]), advs, args.out / "advances" / c["key"]))
    # The Decision Index has its own models, cost axis, and eras, and no
    # price events; its cards go in advances/decision/.
    d = DECISION
    advs = (out.get("cap_advances") or {}).get(d["key"]) or []
    if advs:
        met = dict(key=d["key"], term=d["metric"], axis=d["metric"], ceiling=f"the {d['metric']} ceiling",
                   label=d["label"], percent=d["percent"], unit=d["unit"], own=True, metric_name=d["metric"])
        dm = {s: dict(m, open_weights=bool(m["open_weights"])) for s, m in decision_frontier_models(decision, models).items()}
        metric_sets.append((met, dm, advs, args.out / "advances" / d["key"]))

    rendered = skipped = 0
    timeline = price_timeline(models, events, eras)
    for met, mset, advs, outdir in metric_sets:
        METRIC = met
        ev = [] if met.get("own") else events
        er = decision_eras if met.get("own") else eras
        tl = timeline if met["key"] is None else price_timeline(mset, ev, er)
        groups = {}
        for a in advs:
            groups.setdefault((a["date"], a["base"]), []).append(a)
        for (date, base), group in groups.items():
            path = outdir / f"{date}-{slugify(base)}.png"
            if path.exists() and not args.force:
                skipped += 1
                continue
            render_group(group, mset, tl, path, er)
            rendered += 1
    for met, mset, advs, outdir in metric_sets[1:]:
        if met.get("no_page"):
            continue
        METRIC = met
        c = next(cc for cc in CAPABILITIES + [DECISION] if cc["key"] == met["key"])
        own = met.get("own")
        render_current(out, mset, price_timeline(mset, [] if own else events, decision_eras if own else eras), args.out / f"{met['key']}-card.png",
                       decision_eras if own else eras, cap=c)
    METRIC = dict(INDEX_METRIC)
    render_current(out, models, timeline, args.out / "frontier-card.png", eras)
    print(f"rendered {rendered} advance cards ({skipped} already existed) and {sum(1 for ms in metric_sets if not ms[0].get('no_page'))} summary cards in {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
