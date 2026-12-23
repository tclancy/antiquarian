"""Antiquarian broadsheet — hand-rolled SVG renderer (the canonical visual output).

Promoted from ``viz-playground/hand-svg/build.py`` per issue #40 after the
playground feel-test settled the visual-stack question. This is what
``antiquarian render`` produces.

Visual identity: **antiquarian broadsheet** — large serif masthead,
small-caps dateline, drop caps, double-rule borders, woodblock-style
hatched textures for lossy regions, italic side-note glyphs in the margins.
EB Garamond is the preferred face; the page degrades gracefully through
Iowan Old Style → Palatino → Georgia when it can't load.

The full design commitments (Tufte's data-ink discipline, Dürer's
mark-making language for the hatch, 19th-century broadsheet page idiom)
live in ``docs/visual-vocabulary.md``; this file is the implementation.

The committed visual atoms (see ``docs/visual-vocabulary.md``):
  * The lossy region is first-class — gaps are filled with the diagonal
    hatched pattern and labeled with their duration ("Xy gap").
  * Diff size (LoC) is in the swimlane legend.
  * One absolute time spine: chart marks register to their true position
    across the full lifespan (``build_absolute_scale``); dormancy keeps its
    true width as a lossy region. The dual-axis reference strip (full span +
    active-window markers) stays in the masthead AND atop each atom as the
    orientation map.
  * Multi-file label prefix and rename-truncated indicator on swimlane bars.

Library entry point: ``render_broadsheet(data: dict) -> str`` returns a
complete self-contained HTML string. ``data`` is whatever
``antiquarian.render_data.extract_render_data`` produced.
"""

from __future__ import annotations

import math
import re
from datetime import datetime
from pathlib import Path
from string import Template

from antiquarian.file_tree import (
    FileNode,
    FolderNode,
    build_file_tree,
    choose_open_depth,
    siblings_for_file,
    window_siblings,
)

#: Per-side cap on the sidebar's sibling list (#138). At most this many files
#: above the current and this many below — a directory with 80+ files would
#: otherwise produce an unusable sidebar.
STORY_SIDEBAR_WINDOW = 5

# ----------------------------------------------------------------------------
# Visual vocabulary — antiquarian broadsheet.
# Earthy, restrained, serif-friendly. Type sizes are larger than the other
# stacks because this one is the "masthead" page.
# ----------------------------------------------------------------------------
PALETTE = {
    "ink": "#1f1a14",  # print-press dark; warmer than pure black
    "ink_dim": "#5a4e3a",
    "rule": "#a89b80",
    "rule_dim": "#d4c8b0",
    "paper": "#f4ead4",  # parchment yellow
    "paper_alt": "#ede1c4",
    "accent": "#8a3a1f",  # oxide red, like a printer's stamp
    "accent_dim": "#c97a4a",
    "lane": "#3a4e6a",  # deep ink blue
    "lossy": "#7a6f5e",
}

# Above this many contributor lanes, the swimlane folds the ranked tail into a
# searchable HTML list instead of an ever-taller SVG (#118; the "information
# budget" of visualizing-at-scale.md).
SWIMLANE_LANE_BUDGET = 30

# Below this many TODO/FIXME notes, the marginalia atom degrades to a single
# sentence rather than a bar chart — the frame shouldn't dwarf the data (#122).
TODO_DENSITY_FLOOR = 3

# Bright, near-neon arc-highlight colours — a SCREEN-ONLY interaction state
# (the at-rest swimlane and print stay the muted broadsheet palette). Cycled
# per arc as "this-arc-vs-not" emphasis (#119 commit-lens, decision #3).
NEON_ARC_COLORS = [
    "#ff2d95",  # hot magenta-red
    "#00e0ff",  # electric cyan
    "#39ff14",  # neon green
    "#ffd400",  # vivid amber
    "#b14bff",  # bright violet
    "#ff7a18",  # neon orange
]

# Dark, muted arc palette that reads on parchment (the neon set above washes
# out on the paper ground). Drawn from / harmonised with PALETTE — oxide red,
# ink blue, moss, plum, ochre, teal — all dark enough to stay legible as text.
ARC_COLORS_DARK = [
    "#8a3a1f",  # oxide red (accent)
    "#3a4e6a",  # deep ink blue (lane)
    "#556b2f",  # moss green
    "#6a3a5e",  # dark plum
    "#8a6a1f",  # dark ochre
    "#2f5f5a",  # dark teal
]


def _iso_to_dt(iso: str) -> datetime:
    return datetime.fromisoformat(iso)


def build_absolute_scale(timeline: dict, pixel_width: int):
    """Linear pixel scale across the full project lifespan — the shared spine (#117).

    Maps a datetime onto an x-coordinate by its true position between
    ``full_span.start`` and ``full_span.end``, so the same date lands at the
    same x in every atom that registers to it. Dormant stretches are *not*
    collapsed — they occupy their true width, drawn as lossy regions. Dates
    outside the span clamp to the bounds.
    """
    span = timeline.get("full_span") if timeline else None
    if not span:

        def empty_scale(_):
            return 0

        return {"scale": empty_scale, "total_pixels": pixel_width}

    start = _iso_to_dt(span["start"])
    end = _iso_to_dt(span["end"])
    total = max(1.0, (end - start).total_seconds())

    def scale(dt: datetime) -> float:
        frac = (dt - start).total_seconds() / total
        frac = max(0.0, min(1.0, frac))
        return frac * pixel_width

    return {"scale": scale, "total_pixels": pixel_width}


def _axis_ticks(full_start: datetime, full_end: datetime) -> list[tuple[datetime, str]]:
    """``(datetime, label)`` ticks for the absolute axis, granularity by span (#117).

    A project spanning ≥ ~2 years gets **year** ticks (Jan 1 of each in-range
    year, thinned to every other year past eight so labels don't crowd). A
    younger project gets **month** ticks — year boundaries are too coarse for
    it, and a sub-year repo would get none — stepped to keep the count readable
    and suffixed with the year only when the span crosses a year boundary.
    """
    if (full_end - full_start).days >= 730:
        span_yrs = full_end.year - full_start.year + 1
        step = 2 if span_yrs > 8 else 1
        ticks: list[tuple[datetime, str]] = []
        for y in range(full_start.year, full_end.year + 1, step):
            d = datetime(y, 1, 1, tzinfo=full_start.tzinfo)
            if full_start <= d <= full_end:
                ticks.append((d, str(y)))
        return ticks

    months = max(1, (full_end - full_start).days) / 30.4
    step = 1 if months <= 12 else 2
    fmt = "%b" if full_start.year == full_end.year else "%b '%y"
    ticks = []
    cur = full_start.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    while cur <= full_end:
        if cur >= full_start:
            ticks.append((cur, cur.strftime(fmt)))
        m = cur.month - 1 + step
        cur = cur.replace(year=cur.year + m // 12, month=m % 12 + 1)
    return ticks


def _render_dormancy_hatch(
    timeline: dict,
    scale,
    margin_left: float,
    chart_top: float,
    chart_bottom: float,
    *,
    labels: bool = False,
) -> list[str]:
    """Lossy-hatch the dormant stretches at their *true* width on the absolute spine.

    Each timeline gap (≥1y by construction) is drawn from its real start to its
    real end under the absolute scale, honouring the lossy-region commitment —
    absence occupies the space it actually spanned, rather than collapsing to a
    fixed-width block.
    """
    parts: list[str] = []
    for g in timeline.get("gaps", []):
        x0 = margin_left + scale(_iso_to_dt(g["start"]))
        x1 = margin_left + scale(_iso_to_dt(g["end"]))
        parts.append(
            f'<rect x="{x0}" y="{chart_top}" width="{max(x1 - x0, 0)}" '
            f'height="{chart_bottom - chart_top}" fill="url(#lossy-hatch)"/>'
        )
        if labels:
            cy = (chart_top + chart_bottom) / 2
            parts.append(
                f'<text x="{(x0 + x1) / 2}" y="{cy}" text-anchor="middle" '
                f'font-family="EB Garamond, serif" font-style="italic" font-size="13" '
                f'fill="{PALETTE["lossy"]}">the silence — {g["days"]} days</text>'
            )
    return parts


def _render_absolute_axis(
    timeline: dict, margin_left: float, chart_w: float, axis_y: float
) -> str:
    """Year-tick axis on the shared absolute spine (#117)."""
    if not timeline or not timeline.get("full_span"):
        return ""
    scale = build_absolute_scale(timeline, chart_w)["scale"]
    full_start = _iso_to_dt(timeline["full_span"]["start"])
    full_end = _iso_to_dt(timeline["full_span"]["end"])
    label_font = "EB Garamond, Iowan Old Style, Palatino, Georgia, serif"
    parts = [
        f'<line x1="{margin_left}" y1="{axis_y}" x2="{margin_left + chart_w}" y2="{axis_y}" '
        f'stroke="{PALETTE["rule"]}" stroke-width="0.6"/>'
    ]
    # The span endpoints are always labelled, so the axis is never blank even
    # when the project lives inside a single calendar year (no year tick lands).
    edge = 0.06 * chart_w
    parts.append(
        f'<text x="{margin_left}" y="{axis_y + 16}" text-anchor="start" font-size="10" '
        f'font-family="{label_font}" fill="{PALETTE["ink_dim"]}">{full_start.strftime("%b %Y")}</text>'
    )
    parts.append(
        f'<text x="{margin_left + chart_w}" y="{axis_y + 16}" text-anchor="end" font-size="10" '
        f'font-family="{label_font}" fill="{PALETTE["ink_dim"]}">{full_end.strftime("%b %Y")}</text>'
    )
    for d, label in _axis_ticks(full_start, full_end):
        x = margin_left + scale(d)
        # Skip ticks that would collide with an endpoint label.
        if x - margin_left < edge or (margin_left + chart_w) - x < edge:
            continue
        parts.append(
            f'<line x1="{x}" y1="{axis_y}" x2="{x}" y2="{axis_y + 4}" stroke="{PALETTE["rule"]}"/>'
        )
        parts.append(
            f'<text x="{x}" y="{axis_y + 16}" text-anchor="middle" font-size="10" '
            f'font-family="{label_font}" fill="{PALETTE["ink_dim"]}">{label}</text>'
        )
    return "\n".join(parts)


def _defs() -> str:
    """SVG <defs> — the project-controlled patterns. Diagonal hatch for
    lossy regions; cross-hatch as a denser option for deeply lossy stretches."""
    return f"""
<defs>
  <pattern id="lossy-hatch" patternUnits="userSpaceOnUse" width="8" height="8" patternTransform="rotate(45)">
    <line x1="0" y1="0" x2="0" y2="8" stroke="{PALETTE["lossy"]}" stroke-width="1.2" opacity="0.45"/>
  </pattern>
  <pattern id="lossy-hatch-dense" patternUnits="userSpaceOnUse" width="5" height="5" patternTransform="rotate(45)">
    <line x1="0" y1="0" x2="0" y2="5" stroke="{PALETTE["lossy"]}" stroke-width="1" opacity="0.7"/>
  </pattern>
  <pattern id="lossy-crosshatch" patternUnits="userSpaceOnUse" width="9" height="9">
    <line x1="0" y1="0" x2="9" y2="9" stroke="{PALETTE["lossy"]}" stroke-width="0.9" opacity="0.5"/>
    <line x1="9" y1="0" x2="0" y2="9" stroke="{PALETTE["lossy"]}" stroke-width="0.9" opacity="0.5"/>
  </pattern>
</defs>
"""


def _xml_escape(s: str) -> str:
    return (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


# Inline-markdown subset rendered in the masthead/lens commit popovers. Only
# these constructs are recognised; everything else stays literal escaped text.
_MD_LINK_RE = re.compile(r"\[([^\]\n]+)\]\((https?://[^)\s]+|mailto:[^)\s]+)\)")
_MD_CODE_RE = re.compile(r"`([^`\n]+)`")
_MD_BOLD_RE = re.compile(r"\*\*([^*\n]+)\*\*")
_MD_ITALIC_RE = re.compile(r"(?<![\*\w])\*([^*\n]+)\*(?![\*\w])")


def _emphasis_on_escaped(escaped: str) -> str:
    """Apply code/bold/italic to text that is ALREADY HTML-escaped.

    ``_xml_escape`` leaves ``*`` and `` ` `` untouched, so matching them here is
    safe and every captured group is already escaped — no markup in the source
    can break out into live HTML. Code first so ``*`` inside a span stays text.
    """
    escaped = _MD_CODE_RE.sub(r"<code>\1</code>", escaped)
    escaped = _MD_BOLD_RE.sub(r"<strong>\1</strong>", escaped)
    escaped = _MD_ITALIC_RE.sub(r"<em>\1</em>", escaped)
    return escaped


def _safe_inline_markdown(raw: str) -> str:
    """Render a SAFE inline-markdown subset (links, bold, italic, code) to HTML.

    Every span of source is ``_xml_escape``-d BEFORE any tag is introduced, and
    only a fixed whitelist of tags is emitted; link URLs are restricted to
    ``http(s)``/``mailto`` and attribute-escaped. Raw HTML in the source — e.g.
    a PR body containing ``<img onerror=...>`` — therefore stays inert text.

    This is why the commit popovers can assign the result via ``innerHTML``: the
    string is server-sanitised to a whitelist here, so the untrusted-content
    DOM-XSS concern that forced ``textContent`` no longer applies. The result
    is Markdown-link-free HTML; ``#N``/SHA references are expected to already be
    Markdown links (``render_data`` runs ``linkify_markdown`` on the detail).
    """
    if not raw:
        return ""
    out: list[str] = []
    pos = 0
    for m in _MD_LINK_RE.finditer(raw):
        out.append(_emphasis_on_escaped(_xml_escape(raw[pos : m.start()])))
        label = _emphasis_on_escaped(_xml_escape(m.group(1)))
        href = _xml_escape(m.group(2))
        out.append(f'<a href="{href}" target="_blank" rel="noopener">{label}</a>')
        pos = m.end()
    out.append(_emphasis_on_escaped(_xml_escape(raw[pos:])))
    return "".join(out)


def _knotwork_ribbon_svg(width: int = 480) -> str:
    """A Celtic interlace ribbon rendered as inline SVG.

    Two strands weave over/under each other in a repeating pattern inspired by
    the Book of Kells border illuminations. Uses the broadsheet accent (oxide
    red) and ink palette.
    """
    accent = PALETTE["accent"]
    ink_dim = PALETTE["ink_dim"]
    h = 18
    cell = 24
    r = 5
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="100%" height="{h}" viewBox="0 0 {width} {h}" preserveAspectRatio="none">'
    ]
    mid = h // 2
    top = 3
    bot = h - 3
    for x in range(0, width, cell):
        cx = x + cell // 2
        parts.append(
            f'<path d="M{x},{mid} Q{cx},{top} {x + cell},{mid}" '
            f'fill="none" stroke="{accent}" stroke-width="2.5" opacity="0.8"/>'
        )
        parts.append(
            f'<path d="M{x},{mid} Q{cx},{bot} {x + cell},{mid}" '
            f'fill="none" stroke="{ink_dim}" stroke-width="2" opacity="0.5"/>'
        )
        parts.append(
            f'<circle cx="{cx}" cy="{mid}" r="{r}" fill="none" stroke="{accent}" stroke-width="1" opacity="0.4"/>'
        )
    parts.append("</svg>")
    return "\n".join(parts)


def _render_dramatis_personae(entries: list[dict[str, str]]) -> str:
    """Build the Dramatis Personae HTML section for the broadsheet."""
    if not entries:
        return ""
    ribbon = _knotwork_ribbon_svg()
    items = []
    for e in entries:
        name = _xml_escape(e["name"])
        desc = _xml_escape(e["description"])
        items.append(
            f'    <div class="dramatis-entry">'
            f'<span class="dramatis-name">{name}</span> — '
            f'<span class="dramatis-desc">{desc}</span></div>'
        )
    entries_html = "\n".join(items)
    return f"""
  <section class="dramatis">
    <div class="dramatis-heading">Dramatis Personæ</div>
    <div class="dramatis-ribbon">{ribbon}</div>
{entries_html}
  </section>"""


# ----------------------------------------------------------------------------
# Atoms
# ----------------------------------------------------------------------------


# Above this commit count the masthead density strip bins rather than plotting
# every commit, so a comictagger-scale history doesn't smear into a solid bar
# (#136 Q1). A named constant so the eyeball-test repos can tune it — Tom's call.
MASTHEAD_BIN_THRESHOLD = 400
_MASTHEAD_BINS = 100


def _masthead_significant(commits: list[dict]) -> set[str]:
    """``short_sha`` of every commit significant enough to survive into print.

    Union, per Tom's answer to #136 Q2: a commit is significant if it belongs to
    a named arc **or** its diff size is a statistical outlier (one-sided
    ``z > 2.0`` over ``additions + deletions``). The z-cutoff mirrors
    ``profile._find_notable_evolutions``; the masthead is a project-wide strip,
    so this uses **global** scope rather than that function's region-scoped
    proration — regions aren't carried in the render bundle, and a project-level
    strip wants project-level outliers anyway. Over-inclusion costs ink, not
    honesty (the ethos preference the union encodes).
    """
    sig = {c["short_sha"] for c in commits if c.get("arcs")}
    sizes = [c["additions"] + c["deletions"] for c in commits]
    if len(sizes) >= 2:
        mean = sum(sizes) / len(sizes)
        variance = sum((s - mean) ** 2 for s in sizes) / (len(sizes) - 1)
        sd = math.sqrt(variance) if variance > 0 else 0.0
        if sd > 0:
            for c, size in zip(commits, sizes):
                if (size - mean) / sd > 2.0:
                    sig.add(c["short_sha"])
    return sig


def _masthead_dot_attrs(
    c: dict, arc_lookup: dict, significant: bool
) -> tuple[str, str]:
    """Data attributes + a print/keyboard ``<title>`` for one masthead commit dot.

    ``<title>`` is the baseline that works keyboard-only and prints (#136 Q3);
    the ``data-*`` attributes feed the optional JS lens card. Untrusted commit /
    PR text stays in attributes (the renderer escapes it) and is only ever read
    back via ``getAttribute`` + ``textContent`` on the JS side — never innerHTML.
    """
    arc_names = [arc_lookup[s]["name"] for s in c.get("arcs", []) if s in arc_lookup]
    bits = [c["short_sha"], c.get("date") or "", c.get("subject") or ""]
    if arc_names:
        bits.append("arc: " + "; ".join(arc_names))
    title = " · ".join(b for b in bits if b)
    _detail = c.get("detail") or c.get("subject") or ""
    attrs = (
        f' data-sha="{_xml_escape(c["short_sha"])}"'
        f' data-date="{_xml_escape(c.get("date") or "")}"'
        f' data-detail="{_xml_escape(_detail)}"'
        f' data-detail-html="{_xml_escape(_safe_inline_markdown(_detail))}"'
        f' data-arc-names="{_xml_escape("; ".join(arc_names))}"'
    )
    if c.get("pr_url"):
        attrs += f' data-pr-url="{_xml_escape(c["pr_url"])}"'
    if c.get("commit_url"):
        attrs += f' data-commit-url="{_xml_escape(c["commit_url"])}"'
    cls = "masthead-dot sig" if significant else "masthead-dot"
    return f'class="{cls}"{attrs}', title


def _masthead_act_bands(acts: list[dict], sx, top: float, bottom: float) -> list[str]:
    """Faint alternating tint behind the density strip, one wash per Act (#149).

    The masthead already carries per-commit texture (#136); the Act tier adds a
    quiet grouping over it so a cluster of dots reads as belonging to a movement.
    Same subtle ``_ACT_TINTS`` as the top-level band, so the two atoms agree.
    Drawn first (behind dormancy + marks) — structure is a frame, not a mark.
    """
    parts: list[str] = []
    for i, a in enumerate(acts):
        x0, x1 = sx(_iso_to_dt(a["start"])), sx(_iso_to_dt(a["end"]))
        parts.append(
            f'<rect x="{x0:.1f}" y="{top:.1f}" width="{max(0.0, x1 - x0):.1f}" '
            f'height="{bottom - top:.1f}" fill="{_ACT_TINTS[i % len(_ACT_TINTS)]}"/>'
        )
    return parts


def _masthead_act_boundaries(
    acts: list[dict], sx, top: float, bottom: float, label_y: float
) -> list[str]:
    """Act divider lines + roman numerals over the density strip (#149).

    Internal boundaries only (the first Act's start is the spine's own start);
    a boundary the evidence couldn't place cleanly renders dashed, matching the
    Acts atom's ``_ACT_DASHED_BELOW`` convention. A roman numeral labels each Act
    when its span is wide enough to hold one without crowding the dots.
    """
    parts: list[str] = []
    for i, a in enumerate(acts):
        x0, x1 = sx(_iso_to_dt(a["start"])), sx(_iso_to_dt(a["end"]))
        if i > 0:
            dash = (
                ' stroke-dasharray="3 2"'
                if a["boundary_confidence"] < _ACT_DASHED_BELOW
                else ""
            )
            parts.append(
                f'<line x1="{x0:.1f}" y1="{top:.1f}" x2="{x0:.1f}" y2="{bottom:.1f}" '
                f'stroke="{PALETTE["ink"]}" stroke-width="0.8" opacity="0.55"{dash}/>'
            )
        if x1 - x0 >= 24:
            roman = (
                _ROMAN_NUMERALS[a["index"] - 1].upper()
                if a["index"] <= len(_ROMAN_NUMERALS)
                else str(a["index"])
            )
            parts.append(
                f'<text x="{(x0 + x1) / 2:.1f}" y="{label_y:.1f}" text-anchor="middle" '
                f'font-family="EB Garamond, serif" font-size="9" fill="{PALETTE["ink_dim"]}" '
                f'opacity="0.65">{roman}</text>'
            )
    return parts


def _render_masthead_density(
    timeline: dict,
    commits: list[dict],
    arc_lookup: dict,
    acts: list[dict] | None = None,
) -> str:
    """Commit-density micro-timeline for the masthead (#136).

    Each commit is a bubble on the absolute spine at its true date; bubble area
    encodes diff size (sqrt-scaled). Significant commits (named-arc or diff
    outlier) get a heavier stroke and survive print; the rest are faint and drop
    out on paper. Above ``MASTHEAD_BIN_THRESHOLD`` commits the base layer bins to
    a density histogram for legibility, but significant commits are still
    plotted individually on top so the arc-hover surface survives. Dormancy
    ``>= 365d`` gaps stay hatched — the silence is load-bearing.
    """
    width, height = 900, 118
    full_start = _iso_to_dt(timeline["full_span"]["start"])
    full_end = _iso_to_dt(timeline["full_span"]["end"])
    full_span = max(1.0, (full_end - full_start).total_seconds())
    margin_left = margin_right = 30
    chart_w = width - margin_left - margin_right
    baseline = 62

    def sx(dt: datetime) -> float:
        return margin_left + (dt - full_start).total_seconds() / full_span * chart_w

    parts = [
        f'<svg class="masthead-density" viewBox="0 0 {width} {height}" xmlns="http://www.w3.org/2000/svg" '
        f'width="100%" style="display:block; max-width: 100%;">',
        _defs(),
        f'<rect x="0" y="0" width="{width}" height="{height}" fill="{PALETTE["paper"]}"/>',
        f'<text x="{margin_left}" y="14" font-family="EB Garamond, Iowan Old Style, Palatino, Georgia, serif" '
        f'font-size="11" font-style="italic" fill="{PALETTE["ink_dim"]}">'
        f"A reconstructed lifespan, from {full_start.strftime('%B %Y')} to {full_end.strftime('%B %Y')}"
        f" — {timeline['full_span']['days']} days, {len(commits)} commits of surviving record.</text>",
    ]

    # Act tint (#149) sits underneath everything — a structural frame, drawn
    # before dormancy so the hatch still reads over it.
    if acts:
        parts.extend(_masthead_act_bands(acts, sx, 26, baseline + 22))

    # Dormancy first, behind the marks — the silence is context, not foreground.
    for g in timeline.get("gaps", []):
        if g["days"] < 365:
            continue
        gx1, gx2 = sx(_iso_to_dt(g["start"])), sx(_iso_to_dt(g["end"]))
        parts.append(
            f'<rect x="{gx1:.1f}" y="{baseline - 22}" width="{gx2 - gx1:.1f}" height="44" '
            f'fill="url(#lossy-hatch)" opacity="0.85"/>'
        )
    parts.append(
        f'<line x1="{margin_left}" y1="{baseline}" x2="{width - margin_right}" y2="{baseline}" '
        f'stroke="{PALETTE["rule"]}" stroke-width="0.6"/>'
    )

    significant = _masthead_significant(commits)
    datable = [c for c in commits if c.get("timestamp")]
    max_diff = max((c["additions"] + c["deletions"] for c in datable), default=1) or 1
    binned = len(datable) > MASTHEAD_BIN_THRESHOLD

    if binned:
        # Base layer: a density histogram so the strip stays legible at scale.
        bin_w = chart_w / _MASTHEAD_BINS
        counts = [0] * _MASTHEAD_BINS
        for c in datable:
            frac = (_iso_to_dt(c["timestamp"]) - full_start).total_seconds() / full_span
            counts[min(_MASTHEAD_BINS - 1, max(0, int(frac * _MASTHEAD_BINS)))] += 1
        max_count = max(counts) or 1
        for i, n in enumerate(counts):
            if not n:
                continue
            bh = 3 + (n / max_count) * 20
            bx = margin_left + i * bin_w
            parts.append(
                f'<rect x="{bx:.1f}" y="{baseline - bh:.1f}" width="{max(1.0, bin_w - 0.6):.1f}" '
                f'height="{bh:.1f}" fill="{PALETTE["ink_dim"]}" opacity="0.35">'
                f"<title>{n} commit(s) in this window</title></rect>"
            )
        plot = [c for c in datable if c["short_sha"] in significant]
    else:
        plot = datable

    for c in plot:
        cx = sx(_iso_to_dt(c["timestamp"]))
        diff = c["additions"] + c["deletions"]
        r = 2.5 + math.sqrt(diff / max_diff) * 7
        is_sig = c["short_sha"] in significant
        cls_attrs, title = _masthead_dot_attrs(c, arc_lookup, is_sig)
        if is_sig:
            fill, stroke, sw, op = PALETTE["accent"], PALETTE["ink"], 0.8, 0.9
        else:
            fill, stroke, sw, op = PALETTE["ink_dim"], "none", 0, 0.32
        parts.append(
            f'<circle {cls_attrs} cx="{cx:.1f}" cy="{baseline}" r="{r:.1f}" '
            f'fill="{fill}" stroke="{stroke}" stroke-width="{sw}" opacity="{op}">'
            f"<title>{_xml_escape(title)}</title></circle>"
        )

    # Act dividers + numerals ride over the marks so the top-tier structure is
    # legible without stealing the density read (#149 follow-up on #136).
    if acts:
        parts.extend(_masthead_act_boundaries(acts, sx, 26, baseline + 22, 35))

    for d, label in _axis_ticks(full_start, full_end):
        x = sx(d)
        parts.append(
            f'<line x1="{x:.1f}" y1="{baseline + 6}" x2="{x:.1f}" y2="{baseline + 10}" stroke="{PALETTE["rule"]}"/>'
        )
        parts.append(
            f'<text x="{x:.1f}" y="{baseline + 22}" text-anchor="middle" font-size="10" '
            f'font-family="EB Garamond, Iowan Old Style, Palatino, Georgia, serif" fill="{PALETTE["ink_dim"]}">{label}</text>'
        )

    act_legend = (
        f'<line x1="430" y1="0" x2="430" y2="10" stroke="{PALETTE["ink"]}" stroke-width="0.8" opacity="0.55"/>'
        f'<text x="440" y="9" font-size="10" font-family="EB Garamond, serif" fill="{PALETTE["ink_dim"]}">act boundary</text>'
        if acts
        else ""
    )
    parts.append(
        f'<g transform="translate({margin_left}, {baseline + 30})">'
        f'<circle cx="7" cy="5" r="5" fill="{PALETTE["accent"]}" stroke="{PALETTE["ink"]}" stroke-width="0.8" opacity="0.9"/>'
        f'<text x="18" y="9" font-size="10" font-family="EB Garamond, serif" fill="{PALETTE["ink_dim"]}">significant (named arc or diff outlier)</text>'
        f'<rect x="250" y="0" width="14" height="10" fill="url(#lossy-hatch)" stroke="{PALETTE["rule"]}" stroke-width="0.5"/>'
        f'<text x="270" y="9" font-size="10" font-family="EB Garamond, serif" fill="{PALETTE["ink_dim"]}">dormancy (≥1y)</text>'
        f"{act_legend}"
        f"</g>"
    )
    parts.append("</svg>")
    return "".join(parts)


def render_timeline_masthead(
    timeline: dict,
    commits: list[dict] | None = None,
    arc_lookup: dict | None = None,
    acts: list[dict] | None = None,
) -> str:
    """The masthead strip above the H1 dateline.

    With per-commit data (the normal broadsheet path), renders a commit-density
    micro-timeline (#136): commits as bubbles on the absolute spine, significant
    ones surfaced for hover. When ``acts`` are supplied the strip also carries
    the top-tier structure (#149) — a quiet tint per movement plus divider lines
    — so the masthead and the Acts band read the same shape. Without commits — an
    empty repo, or a caller that only has the timeline — falls back to the
    original dual-axis reference ribbon so the page still has a masthead.
    """
    if not timeline or not timeline.get("full_span"):
        return ""
    if commits:
        return _render_masthead_density(timeline, commits, arc_lookup or {}, acts or [])
    return _render_masthead_reference(timeline)


def _render_masthead_reference(timeline: dict) -> str:
    """The original dual-axis reference ribbon — full lifespan rule, active
    windows filled in accent, dormancy hatched. Retained as the no-commits
    fallback for ``render_timeline_masthead``.
    """
    width = 900
    height = 90
    full_start = _iso_to_dt(timeline["full_span"]["start"])
    full_end = _iso_to_dt(timeline["full_span"]["end"])
    full_span = max(1.0, (full_end - full_start).total_seconds())
    margin_left = 30
    margin_right = 30
    chart_w = width - margin_left - margin_right

    def sx(dt: datetime) -> float:
        return margin_left + (dt - full_start).total_seconds() / full_span * chart_w

    parts = [
        f'<svg viewBox="0 0 {width} {height}" xmlns="http://www.w3.org/2000/svg" width="100%" style="display:block; max-width: 100%;">',
        _defs(),
        f'<rect x="0" y="0" width="{width}" height="{height}" fill="{PALETTE["paper"]}"/>',
        f'<line x1="{margin_left}" y1="20" x2="{width - margin_right}" y2="20" stroke="{PALETTE["ink"]}" stroke-width="0.8"/>',
        f'<line x1="{margin_left}" y1="23" x2="{width - margin_right}" y2="23" stroke="{PALETTE["ink"]}" stroke-width="0.4"/>',
        f'<text x="{margin_left}" y="14" font-family="EB Garamond, Iowan Old Style, Palatino, Georgia, serif" font-size="11" font-style="italic" fill="{PALETTE["ink_dim"]}">'
        f"A reconstructed lifespan, from {full_start.strftime('%B %Y')} to {full_end.strftime('%B %Y')}"
        f" — {timeline['full_span']['days']} days of surviving record.</text>",
    ]

    bar_y = 40
    bar_h = 22
    parts.append(
        f'<rect x="{margin_left}" y="{bar_y}" width="{chart_w}" height="{bar_h}" '
        f'fill="{PALETTE["paper_alt"]}" stroke="{PALETTE["rule"]}" stroke-width="0.8"/>'
    )
    for g in timeline.get("gaps", []):
        if g["days"] < 365:
            continue
        x1 = sx(_iso_to_dt(g["start"]))
        x2 = sx(_iso_to_dt(g["end"]))
        parts.append(
            f'<rect x="{x1}" y="{bar_y}" width="{x2 - x1}" height="{bar_h}" '
            f'fill="url(#lossy-hatch)"/>'
        )
    for w in timeline["active_windows"]:
        x1 = sx(_iso_to_dt(w["start"]))
        x2 = sx(_iso_to_dt(w["end"]))
        width_px = max(2, x2 - x1)
        parts.append(
            f'<rect x="{x1}" y="{bar_y + 2}" width="{width_px}" height="{bar_h - 4}" '
            f'fill="{PALETTE["accent"]}" opacity="0.92">'
            f"<title>{w['commit_count']} commits, {_iso_to_dt(w['start']).date()} – {_iso_to_dt(w['end']).date()}</title>"
            f"</rect>"
        )

    for d, label in _axis_ticks(full_start, full_end):
        x = sx(d)
        parts.append(
            f'<line x1="{x}" y1="{bar_y + bar_h}" x2="{x}" y2="{bar_y + bar_h + 4}" stroke="{PALETTE["rule"]}"/>'
        )
        parts.append(
            f'<text x="{x}" y="{bar_y + bar_h + 16}" text-anchor="middle" font-size="10" '
            f'font-family="EB Garamond, Iowan Old Style, Palatino, Georgia, serif" fill="{PALETTE["ink_dim"]}">{label}</text>'
        )

    parts.append(
        f'<g transform="translate({margin_left}, {bar_y + bar_h + 28})">'
        f'<rect x="0" y="0" width="14" height="10" fill="{PALETTE["accent"]}" opacity="0.92"/>'
        f'<text x="20" y="9" font-size="10" font-family="EB Garamond, serif" fill="{PALETTE["ink_dim"]}">active commit windows</text>'
        f'<rect x="190" y="0" width="14" height="10" fill="url(#lossy-hatch)" stroke="{PALETTE["rule"]}" stroke-width="0.5"/>'
        f'<text x="210" y="9" font-size="10" font-family="EB Garamond, serif" fill="{PALETTE["ink_dim"]}">dormancy (≥1y)</text>'
        f"</g>"
    )

    parts.append("</svg>")
    return "".join(parts)


def _atom_timeline_strip(
    timeline: dict, width: int, margin_left: int, chart_w: int
) -> str:
    """Per-atom narrow reference strip — sits above each chart."""
    if not timeline or not timeline.get("full_span"):
        return ""
    h = 26
    full_start = _iso_to_dt(timeline["full_span"]["start"])
    full_end = _iso_to_dt(timeline["full_span"]["end"])
    full_span = max(1.0, (full_end - full_start).total_seconds())

    def sx(dt: datetime) -> float:
        return margin_left + (dt - full_start).total_seconds() / full_span * chart_w

    parts = [
        f'<rect x="{margin_left}" y="6" width="{chart_w}" height="{h - 12}" '
        f'fill="{PALETTE["paper_alt"]}" stroke="{PALETTE["rule"]}" stroke-width="0.5"/>',
    ]
    for g in timeline.get("gaps", []):
        if g["days"] < 365:
            continue
        x1 = sx(_iso_to_dt(g["start"]))
        x2 = sx(_iso_to_dt(g["end"]))
        parts.append(
            f'<rect x="{x1}" y="6" width="{x2 - x1}" height="{h - 12}" fill="url(#lossy-hatch)"/>'
        )
    for w in timeline["active_windows"]:
        x1 = sx(_iso_to_dt(w["start"]))
        x2 = sx(_iso_to_dt(w["end"]))
        wpx = max(2, x2 - x1)
        parts.append(
            f'<rect x="{x1}" y="8" width="{wpx}" height="{h - 16}" fill="{PALETTE["accent"]}" opacity="0.9"/>'
        )
    return "\n".join(parts)


def _render_marginalia_note(todos: list[dict]) -> str:
    """Below the density floor: a single in-voice line, not a whole chart (#122).

    A codebase with one or two marginal notes doesn't warrant chart furniture —
    that made the frame dwarf the data. Render them as a sentence instead.
    """
    fragments = []
    for t in sorted(todos, key=lambda t: t["age_days"], reverse=True):
        basename = t["file_path"].rsplit("/", 1)[-1]
        fragments.append(
            f"<code>{_xml_escape(basename)}:{t['line_number']}</code> — "
            f'"{_xml_escape(t["text"])}", standing {t["age_days"]} days'
        )
    lead = (
        "One note still stands in the margins"
        if len(todos) == 1
        else f"{len(todos)} notes still stand in the margins"
    )
    return (
        '<p class="marginalia-note">'
        '<span class="marginalia-label">Notes left in the margins</span> '
        f"{lead}: {'; '.join(fragments)}."
        "</p>"
    )


def render_todo_strip(todos: list[dict], timeline: dict) -> str:
    """Marginalia — TODO/FIXME notes the authors left, bars sized by age (#122).

    Three regimes by density:

    - **zero** → empty string; the layout skips the atom entirely. Absence is
      information, but it doesn't need a whole section to say so.
    - **below the floor** (1–2) → a single sentence (``_render_marginalia_note``)
      rather than chart furniture that would dwarf the data.
    - **at/above the floor** → the age-ranked bar chart.

    Presented as points of interest, not a ledger of admissions — these marks
    are honest notes-to-self, per the ethos (assume good intentions).
    """
    if not todos:
        return ""

    if len(todos) < TODO_DENSITY_FLOOR:
        return _render_marginalia_note(todos)

    max_age = max(t["age_days"] for t in todos)
    bar_max = 720
    row_h = 28
    label_w = 320
    margin_top = 86
    margin_left = label_w + 30
    height = margin_top + row_h * len(todos) + 60
    width = margin_left + bar_max + 100

    todos = sorted(todos, key=lambda t: t["age_days"], reverse=True)

    parts = [
        f'<svg viewBox="0 0 {width} {height}" xmlns="http://www.w3.org/2000/svg" width="100%" style="display:block; max-width: 100%; background: {PALETTE["paper"]};">',
        _defs(),
        _atom_timeline_strip(timeline, width, 20, width - 40),
        f'<text x="20" y="56" font-family="EB Garamond, Iowan Old Style, Palatino, Georgia, serif" font-size="22" font-weight="600" fill="{PALETTE["ink"]}">'
        "Notes left in the margins"
        "</text>",
        f'<text x="20" y="76" font-family="EB Garamond, Iowan Old Style, serif" font-size="12" font-style="italic" fill="{PALETTE["ink_dim"]}">'
        f"{len(todos)} notes the authors left in the code — TODO and FIXME marks still standing in the surveyed files; the bar measures how long each has stood."
        "</text>",
        f'<line x1="20" y1="80" x2="{width - 20}" y2="80" stroke="{PALETTE["ink"]}" stroke-width="0.6"/>',
        f'<text x="{margin_left + bar_max / 2}" y="{margin_top - 10}" text-anchor="middle" font-size="10" '
        f'font-family="EB Garamond, serif" font-style="italic" fill="{PALETTE["ink_dim"]}">days standing</text>',
    ]

    for i, t in enumerate(todos):
        y = margin_top + i * row_h
        bar_len = (t["age_days"] / max_age) * bar_max if max_age else 0
        if t["age_days"] >= 1000:
            color = PALETTE["accent"]
        elif t["age_days"] >= 365:
            color = PALETTE["accent_dim"]
        else:
            color = "#c9a87a"
        basename = t["file_path"].rsplit("/", 1)[-1]
        text_preview = (t["text"][:38] + "…") if len(t["text"]) > 38 else t["text"]
        label = f"{basename} · L{t['line_number']}: {text_preview}"
        if i % 2 == 0:
            parts.append(
                f'<rect x="20" y="{y + 2}" width="{width - 40}" height="{row_h - 4}" '
                f'fill="{PALETTE["paper_alt"]}" opacity="0.55"/>'
            )
        parts.append(
            f'<text x="{label_w + 14}" y="{y + row_h / 2 + 4}" text-anchor="end" '
            f'font-size="11" font-family="EB Garamond, Iowan Old Style, Palatino, serif" fill="{PALETTE["ink"]}">{_xml_escape(label)}</text>'
        )
        parts.append(
            f'<rect x="{margin_left}" y="{y + 6}" width="{bar_len}" height="{row_h - 12}" '
            f'fill="{color}" stroke="{PALETTE["ink"]}" stroke-width="0.4" opacity="0.9">'
            f"<title>{_xml_escape(t['text'])} (introduced {_xml_escape(t['introduced_at'][:10])} by {_xml_escape(t['introduced_by'])})</title>"
            f"</rect>"
        )
        parts.append(
            f'<text x="{margin_left + bar_len + 8}" y="{y + row_h / 2 + 4}" '
            f'font-family="EB Garamond, serif" font-style="italic" font-size="11" fill="{PALETTE["ink_dim"]}">'
            f"{t['age_days']}d &mdash; {_xml_escape(t['introduced_by'])}"
            "</text>"
        )

    legend_y = margin_top + row_h * len(todos) + 24
    parts.append(
        f'<g transform="translate(20, {legend_y})">'
        f'<text x="0" y="0" font-family="EB Garamond, serif" font-style="italic" '
        f'font-size="10" fill="{PALETTE["ink_dim"]}">Age cohorts:</text>'
        f'<rect x="80" y="-9" width="14" height="11" fill="#c9a87a"/><text x="98" y="0" font-size="10" font-family="EB Garamond, serif" fill="{PALETTE["ink_dim"]}">&lt; 1 year</text>'
        f'<rect x="180" y="-9" width="14" height="11" fill="{PALETTE["accent_dim"]}"/><text x="198" y="0" font-size="10" font-family="EB Garamond, serif" fill="{PALETTE["ink_dim"]}">1–3 years</text>'
        f'<rect x="290" y="-9" width="14" height="11" fill="{PALETTE["accent"]}"/><text x="308" y="0" font-size="10" font-family="EB Garamond, serif" fill="{PALETTE["ink_dim"]}">&gt; 3 years (archaeological)</text>'
        f"</g>"
    )

    parts.append("</svg>")
    return "\n".join(parts)


def render_swimlane(
    swimlane: dict,
    timeline: dict,
    file_lifespans: list[dict],
    arc_lookup: dict | None = None,
    lane_budget: int = SWIMLANE_LANE_BUDGET,
) -> str:
    """Author swimlane — absolute spine, lossy hatching, Diff size (LoC) legend.

    Lanes arrive ranked by contribution (#118). The top ``lane_budget`` render
    as SVG; the rest fold into a searchable HTML tail below the chart, so the
    SVG stays bounded while every name remains in the DOM.

    ``arc_lookup`` maps arc slug → ``{"name": str, "story_href": str | None}``;
    optional. When provided, decisive commits gain an arc-name tooltip suffix
    and, if a story page exists, carry a ``data-story-url`` attribute on the bubble.
    """
    lanes = swimlane["lanes"]
    if not lanes:
        return _empty_atom("Author swimlane", "No commits in cache.")

    visible_lanes = lanes[:lane_budget]
    tail_lanes = lanes[lane_budget:]

    row_h = 60
    margin_top = 130
    margin_left = 220
    chart_w = 760
    margin_right = 60
    width = margin_left + chart_w + margin_right
    bottom_pad = 80
    height = margin_top + row_h * len(visible_lanes) + bottom_pad

    axis = build_absolute_scale(timeline, chart_w)
    max_diff = (
        max(
            (c["additions"] + c["deletions"])
            for lane in visible_lanes
            for c in lane["commits"]
        )
        or 1
    )

    parts = [
        f'<svg viewBox="0 0 {width} {height}" xmlns="http://www.w3.org/2000/svg" width="100%" style="display:block; max-width: 100%; background: {PALETTE["paper"]};">',
        _defs(),
        _atom_timeline_strip(timeline, width, 30, width - 60),
        f'<text x="30" y="64" font-family="EB Garamond, Iowan Old Style, Palatino, Georgia, serif" '
        f'font-size="22" font-weight="600" fill="{PALETTE["ink"]}">Hands that touched the work</text>',
        f'<text x="30" y="86" font-family="EB Garamond, Iowan Old Style, serif" font-style="italic" '
        f'font-size="12" fill="{PALETTE["ink_dim"]}">'
        f"{len(lanes)} contributor(s), {sum(lane['commit_count'] for lane in lanes)} commits "
        "in the surviving record. Mark size scales with lines of code (LoC) changed; "
        "filled marks are commits the historian named as decisive."
        "</text>",
        f'<line x1="30" y1="90" x2="{width - 30}" y2="90" stroke="{PALETTE["ink"]}" stroke-width="0.6"/>',
        f'<line x1="30" y1="93" x2="{width - 30}" y2="93" stroke="{PALETTE["ink"]}" stroke-width="0.3"/>',
    ]

    chart_top = margin_top
    chart_bottom = margin_top + row_h * len(visible_lanes)
    parts.extend(
        _render_dormancy_hatch(
            timeline, axis["scale"], margin_left, chart_top, chart_bottom, labels=True
        )
    )

    truncated = [f for f in file_lifespans if f["likely_rename_truncated"]]
    if truncated:
        notes_x = margin_left + chart_w + 10
        parts.append(
            f'<text x="{notes_x}" y="{margin_top - 4}" font-family="EB Garamond, serif" '
            f'font-style="italic" font-size="10" fill="{PALETTE["accent"]}">'
            f"{len(truncated)} file(s):</text>"
        )
        parts.append(
            f'<text x="{notes_x}" y="{margin_top + 9}" font-family="EB Garamond, serif" '
            f'font-style="italic" font-size="9" fill="{PALETTE["ink_dim"]}">"--follow"</text>'
        )
        parts.append(
            f'<text x="{notes_x}" y="{margin_top + 20}" font-family="EB Garamond, serif" '
            f'font-style="italic" font-size="9" fill="{PALETTE["ink_dim"]}">lost the chain.</text>'
        )

    for i, lane in enumerate(visible_lanes):
        y = margin_top + i * row_h + row_h / 2
        parts.append(
            f'<text x="{margin_left - 16}" y="{y - 2}" text-anchor="end" '
            f'font-family="EB Garamond, Iowan Old Style, Palatino, serif" font-size="14" font-weight="600" '
            f'fill="{PALETTE["ink"]}">{_xml_escape(lane["author"])}</text>'
        )
        parts.append(
            f'<text x="{margin_left - 16}" y="{y + 14}" text-anchor="end" '
            f'font-family="EB Garamond, serif" font-size="10" font-style="italic" '
            f'fill="{PALETTE["ink_dim"]}">{lane["commit_count"]} commits</text>'
        )
        parts.append(
            f'<line x1="{margin_left}" y1="{y}" x2="{margin_left + chart_w}" y2="{y}" '
            f'stroke="{PALETTE["rule_dim"]}" stroke-width="0.6"/>'
        )
        parts.append(
            f'<rect class="lane-hit" data-lane="{i}" data-author="{_xml_escape(lane["author"])}" '
            f'x="{margin_left}" y="{margin_top + i * row_h}" width="{chart_w}" height="{row_h}" '
            f'fill="transparent" pointer-events="all"/>'
        )
        lookup = arc_lookup or {}
        for c in lane["commits"]:
            cx = margin_left + axis["scale"](_iso_to_dt(c["timestamp"]))
            diff = c["additions"] + c["deletions"]
            r = 4 + math.sqrt(diff / max_diff) * 14
            slugs = c["arcs"]
            decisive = bool(slugs)
            fill = PALETTE["accent"] if decisive else PALETTE["lane"]
            stroke = PALETTE["ink"] if decisive else PALETTE["rule"]
            title = c["short_sha"] + " — " + c["subject"] + " (" + str(diff) + " LoC)"
            when = c.get("date") or (c["timestamp"][:10] if c.get("timestamp") else "")
            if when:
                title += " · " + when
            files = c.get("files_changed") or []
            if files:
                title += " · " + (
                    ", ".join(files)
                    if len(files) <= 2
                    else f"{len(files)} files changed"
                )
            arc_names = [lookup[s]["name"] for s in slugs if s in lookup]
            if arc_names:
                title += " · arc: " + "; ".join(arc_names)
            arc_color = next(
                (
                    lookup[s]["color"]
                    for s in slugs
                    if s in lookup and lookup[s].get("color")
                ),
                None,
            )
            arc_color_attr = f' data-arc-color="{arc_color}"' if arc_color else ""
            _lens_detail = c.get("detail") or ""
            lens_attrs = (
                f' data-sha="{_xml_escape(c["short_sha"])}" data-lane="{i}" '
                f'data-date="{_xml_escape(c.get("date") or "")}" '
                f'data-detail="{_xml_escape(_lens_detail)}" '
                f'data-detail-html="{_xml_escape(_safe_inline_markdown(_lens_detail))}" '
                f'data-detail-source="{_xml_escape(c.get("detail_source") or "commit")}"'
            )
            if c.get("pr_url"):
                lens_attrs += f' data-pr-url="{_xml_escape(c["pr_url"])}"'
            if c.get("commit_url"):
                lens_attrs += f' data-commit-url="{_xml_escape(c["commit_url"])}"'
            story_href = next(
                (
                    lookup[s]["story_href"]
                    for s in slugs
                    if lookup.get(s, {}).get("story_href")
                ),
                None,
            )
            if story_href:
                lens_attrs += f' data-story-url="{_xml_escape(story_href)}"'
            circle = (
                f'<circle class="commit-bubble" data-arcs="{_xml_escape(" ".join(slugs))}"'
                f"{arc_color_attr}"
                f"{lens_attrs} "
                f'cx="{cx}" cy="{y}" r="{r}" fill="{fill}" '
                f'stroke="{stroke}" stroke-width="0.8" opacity="0.88">'
                f"<title>{_xml_escape(title)}</title>"
                "</circle>"
            )
            parts.append(circle)

    axis_y = chart_bottom + 10
    parts.append(_render_absolute_axis(timeline, margin_left, chart_w, axis_y))

    leg_y = height - 32
    parts.append(
        f'<g transform="translate(30, {leg_y})">'
        f'<text x="0" y="0" font-family="EB Garamond, serif" font-size="11" '
        f'font-style="italic" font-weight="600" fill="{PALETTE["ink"]}">Diff size (LoC):</text>'
        f'<circle cx="120" cy="-3" r="4" fill="{PALETTE["lane"]}" opacity="0.6"/>'
        f'<text x="130" y="1" font-family="EB Garamond, serif" font-size="10" '
        f'fill="{PALETTE["ink_dim"]}">{int(max_diff * 0.05)}</text>'
        f'<circle cx="190" cy="-3" r="9" fill="{PALETTE["lane"]}" opacity="0.6"/>'
        f'<text x="206" y="1" font-family="EB Garamond, serif" font-size="10" '
        f'fill="{PALETTE["ink_dim"]}">{int(max_diff * 0.25)}</text>'
        f'<circle cx="270" cy="-3" r="17" fill="{PALETTE["lane"]}" opacity="0.6"/>'
        f'<text x="294" y="1" font-family="EB Garamond, serif" font-size="10" '
        f'fill="{PALETTE["ink_dim"]}">{max_diff}</text>'
        f'<circle cx="430" cy="-3" r="6" fill="{PALETTE["accent"]}" stroke="{PALETTE["ink"]}" stroke-width="0.8"/>'
        f'<text x="442" y="1" font-family="EB Garamond, serif" font-style="italic" font-size="11" '
        f'fill="{PALETTE["ink_dim"]}">decisive commit (named in story)</text>'
        f'<circle cx="640" cy="-3" r="6" fill="{PALETTE["lane"]}"/>'
        f'<text x="652" y="1" font-family="EB Garamond, serif" font-style="italic" font-size="11" '
        f'fill="{PALETTE["ink_dim"]}">supporting commit</text>'
        f"</g>"
    )

    parts.append("</svg>")

    if tail_lanes:
        parts.append(_render_swimlane_tail(tail_lanes))

    return "\n".join(parts)


def _render_swimlane_tail(tail_lanes: list[dict]) -> str:
    """The folded long tail of contributors as a searchable HTML disclosure (#118).

    Stays in the DOM (Ctrl-F-able) and is forced open for print via the
    stylesheet, so no hand is silently dropped — only visually deferred.
    """
    hidden_commits = sum(lane["commit_count"] for lane in tail_lanes)
    items = "\n".join(
        f'<li><span class="name">{_xml_escape(lane["author"])}</span>'
        f'<span class="count">{lane["commit_count"]}</span></li>'
        for lane in tail_lanes
    )
    return (
        '<details class="swimlane-tail">'
        f"<summary>and {len(tail_lanes)} more hands "
        f"({hidden_commits} commits) — fewer than the most active</summary>"
        f"<ul>{items}</ul>"
        "</details>"
    )


def _empty_atom(title: str, message: str) -> str:
    return f"""<svg viewBox="0 0 900 160" xmlns="http://www.w3.org/2000/svg" width="100%" style="display:block; max-width:100%; background: {PALETTE["paper"]};">
{_defs()}
<rect x="0" y="0" width="900" height="160" fill="url(#lossy-hatch)" opacity="0.4"/>
<rect x="0" y="0" width="900" height="160" fill="{PALETTE["paper"]}" opacity="0.5"/>
<text x="40" y="46" font-family="EB Garamond, Iowan Old Style, Palatino, Georgia, serif" font-size="22" font-weight="600" fill="{PALETTE["ink"]}">{_xml_escape(title)}</text>
<text x="40" y="78" font-family="EB Garamond, serif" font-size="13" fill="{PALETTE["ink_dim"]}" font-style="italic">{_xml_escape(message)}</text>
</svg>"""


def story_filename_for_file(file_path: str) -> str:
    """Mirror of pipeline.py's safe_name convention, with .html extension.

    Stories on disk live at ``.antiquarian/stories/<file_path with / → __>.md``;
    the rendered HTML pages alongside them use the same stem with .html.
    Exposed so the CLI and tests can share the mapping.
    """
    return file_path.replace("/", "__") + ".html"


def _story_md_to_html_name(story_md_filename: str) -> str:
    """Map a stories/*.md filename to its rendered HTML sibling."""
    if story_md_filename.endswith(".md"):
        return story_md_filename[:-3] + ".html"
    return story_md_filename + ".html"


_ROMAN_NUMERALS = ("i", "ii", "iii", "iv", "v", "vi", "vii", "viii", "ix", "x")
# The order matters — atoms appear top-to-bottom in this sequence on the
# page. Empty atoms (e.g. todo_strip when the codebase has zero TODOs) are
# dropped from the layout and the chapter-mark numbering shifts down so
# there are no "i" / [missing] / "iii" gaps.
# The marginalia (TODO/FIXME) atom is demoted to the end — a small section of
# notes-of-interest, not a leading ledger of "admissions" (#122).
_ATOM_ORDER = ("swimlane", "todo_strip")


def _render_atom_sequence(atoms: dict[str, str]) -> str:
    """Render the atoms list in order, skipping any that are empty.

    Chapter marks (i, ii, iii…) are assigned to surviving atoms only.
    """
    parts: list[str] = []
    n = 0
    for key in _ATOM_ORDER:
        body = atoms.get(key, "")
        if not body:
            continue
        numeral = _ROMAN_NUMERALS[n] if n < len(_ROMAN_NUMERALS) else str(n + 1)
        parts.append(f'<div class="chapter-mark">{numeral}</div>')
        parts.append(f'<div class="atom">{body}</div>')
        n += 1
    return "\n    ".join(parts)


def _render_file_index(files: list[str], linked: set[str]) -> str:
    """Render the surveyed-files list as a collapsible, searchable tree (#108/#109).

    Builds the pure tree (``file_tree``), opens it to the budget-derived depth,
    and emits ``<details>`` for folders / ``<li>`` for files. A search input sits
    above the tree; the live-search script and ``@media print`` rules (which force
    every disclosure open) live in the page template. Returns ``""`` for no files.

    The leaf carries only name + story link — no per-file prose (#121). Once the
    story-page directory sidebar shipped (#138) a reader can walk the tree from
    any story page, so a description sentence in the index was redundant double
    duty; the full story lives one click away on the file's own page.
    """
    if not files:
        return ""
    tree = build_file_tree(files)
    open_depth = choose_open_depth(tree)
    body = _render_tree_nodes(tree, linked, current_depth=0, open_depth=open_depth)
    search = (
        '<input type="search" class="file-search" '
        'placeholder="filter files…" aria-label="Filter surveyed files">'
    )
    return f'{search}<ul class="file-tree">{body}</ul>'


def _render_tree_nodes(
    nodes: list,
    linked: set[str],
    *,
    current_depth: int,
    open_depth: int,
) -> str:
    """Walk a folder/file forest, emitting ``<details>`` folders and ``<li>`` files."""
    parts: list[str] = []
    for node in nodes:
        if isinstance(node, FolderNode):
            open_attr = " open" if current_depth < open_depth else ""
            children = _render_tree_nodes(
                node.children,
                linked,
                current_depth=current_depth + 1,
                open_depth=open_depth,
            )
            summary = (
                f"<summary>{_xml_escape(node.name)} "
                f'<span class="count">{node.file_count}</span></summary>'
            )
            parts.append(
                f'<li class="folder"><details{open_attr}>{summary}'
                f"<ul>{children}</ul></details></li>"
            )
        else:
            parts.append(_render_file_leaf(node, linked))
    return "".join(parts)


def _render_file_leaf(node: FileNode, linked: set[str]) -> str:
    """One file row: basename shown, full path on hover, linked if it has a story."""
    path = node.path
    safe = _story_md_to_html_name(path.replace("/", "__") + ".md")
    label = (
        f'<span class="file-name" title="{_xml_escape(path)}">'
        f"<code>{_xml_escape(node.name)}</code></span>"
    )
    if (path.replace("/", "__") + ".md") in linked:
        label = f'<a href="stories/{safe}">{label}</a>'
    data_path = _xml_escape(path.lower())
    return f'<li class="file" data-path="{data_path}">{label}</li>'


def _pack_arc_rows(entries: list[dict], gap: float) -> int:
    """Greedily lane-pack spine-registered arcs into non-overlapping rows.

    Mutates each entry that carries an ``x0``/``x1`` span, assigning a ``row``
    index so overlapping arcs stack instead of colliding. Interval-partitioning
    by left edge — the classic greedy placement. Returns the row count.

    This is a deliberately small packer: it keeps the phase-1 reference panel
    legible on the eyeball-test repos. The at-scale layout question (hundreds of
    arcs) is #112's research, not this panel's job.
    """
    row_right: list[float] = []
    for e in sorted(
        (e for e in entries if e.get("x0") is not None), key=lambda e: e["x0"]
    ):
        placed = False
        for r, right in enumerate(row_right):
            if e["x0"] >= right + gap:
                e["row"] = r
                row_right[r] = e["x1"]
                placed = True
                break
        if not placed:
            e["row"] = len(row_right)
            row_right.append(e["x1"])
    return len(row_right)


def _render_scene_chip(e: dict) -> str:
    """One arc chip in the panel index — coloured dot, name (linked to its story
    when one exists), date range, and an ``(undated)`` flag when the arc has no
    datable commits to place on the spine. Shared by the flat and Acts-grouped
    layouts so both stay identical below the grouping.
    """
    name = _xml_escape(e["name"])
    label = (
        f'<a href="{_xml_escape(e["story_href"])}">{name}</a>'
        if e["story_href"]
        else name
    )
    when = (
        f'<span class="arc-when">{_xml_escape(e["date_range"])}</span>'
        if e["date_range"]
        else ""
    )
    undated = (
        "" if e.get("x0") is not None else ' <span class="arc-undated">(undated)</span>'
    )
    return (
        f'<li class="arc-chip" data-arc-slug="{_xml_escape(e["slug"])}" '
        f'data-arc-color="{_xml_escape(e["color"])}">'
        f'<span class="arc-dot" style="background:{e["color"]}"></span>'
        f"{label}{when}{undated}</li>"
    )


# Past this many arcs a panel group folds its tail; the heaviest few stay in
# view, the rest defer into a disclosure. Small repos never cross it, so their
# groups render as a plain flat list (#112 phase 6).
_ARC_GROUP_FOLD_THRESHOLD = 20
_ARC_GROUP_FOLD_SHOWN = 12


def _render_chip_list(entries: list[dict]) -> str:
    """A chip roster that folds its tail once a group runs long (#112 phase 6).

    At or under the threshold the group renders as a plain flat list. A larger
    group shows the heaviest arcs (by commit weight) and folds the rest into a
    print-expanded, Ctrl-F-able ``<details>`` — the same long-tail disclosure
    the swimlane uses (#118/#126), so nothing is dropped, only deferred on
    screen. The fold targets exactly the dominant Acts that concentrate arcs
    (httpx's four-year middle, itguy's hot month); everywhere else is untouched.
    """
    if len(entries) <= _ARC_GROUP_FOLD_THRESHOLD:
        chips = "".join(_render_scene_chip(e) for e in entries)
        return f'<ul class="arc-index">{chips}</ul>'
    ranked = sorted(entries, key=lambda e: (-e.get("weight", 0), e["name"]))
    shown = "".join(_render_scene_chip(e) for e in ranked[:_ARC_GROUP_FOLD_SHOWN])
    folded = ranked[_ARC_GROUP_FOLD_SHOWN:]
    folded_chips = "".join(_render_scene_chip(e) for e in folded)
    return (
        f'<ul class="arc-index">{shown}</ul>'
        '<details class="arc-fold">'
        f"<summary>show all {len(entries)} arcs — {len(folded)} more, "
        "lighter in the record</summary>"
        f'<ul class="arc-index">{folded_chips}</ul>'
        "</details>"
    )


def _render_act_scene_group(act: dict, entries: list[dict]) -> str:
    """An Act header plus the arcs that most-correlate with it (#149 phase 5).

    Under the Act tier the panel leads with the movement; the arcs nest beneath
    as the scenes that played out inside it. The header carries the roman
    numeral, the Act's name once the naming pass has run, and its span.
    """
    roman = (
        _ROMAN_NUMERALS[act["index"] - 1].upper()
        if act["index"] <= len(_ROMAN_NUMERALS)
        else str(act["index"])
    )
    span = (
        f"{_iso_to_dt(act['start']).strftime('%b %Y')} – "
        f"{_iso_to_dt(act['end']).strftime('%b %Y')}"
    )
    name = (
        f'<span class="arc-act-name">{_xml_escape(act["name"])}</span>'
        if act.get("name")
        else ""
    )
    return (
        '<section class="arc-act-group">'
        f'<div class="arc-act-head"><span class="arc-act-numeral">{roman}</span>'
        f'{name}<span class="arc-act-span">{_xml_escape(span)}</span></div>'
        f"{_render_chip_list(entries)}"
        "</section>"
    )


def _group_scenes_by_act(entries: list[dict], acts: list[dict]) -> str:
    """Panel index organised Acts-first (#149 phase 5).

    Each Act heads a group of the arcs assigned to it (via the data layer's
    most-correlated attach); arcs no Act claims — the undatable ones — trail in
    a final 'unplaced' group so nothing is silently dropped. Returns ``""`` when
    no Act actually claims an arc, so the caller falls back to the flat index.
    """
    by_slug = {e["slug"]: e for e in entries}
    groups: list[str] = []
    claimed: set[str] = set()
    for a in acts:
        act_entries = [by_slug[s] for s in a.get("arc_slugs", []) if s in by_slug]
        if not act_entries:
            continue
        claimed.update(e["slug"] for e in act_entries)
        groups.append(_render_act_scene_group(a, act_entries))
    if not groups:
        return ""
    unplaced = [e for e in entries if e["slug"] not in claimed]
    if unplaced:
        groups.append(
            '<section class="arc-act-group arc-unplaced">'
            '<div class="arc-act-head"><span class="arc-act-numeral">·</span>'
            '<span class="arc-act-name">arcs not placed in an act</span></div>'
            f"{_render_chip_list(unplaced)}</section>"
        )
    return f'<div class="arc-acts-index">{"".join(groups)}</div>'


def render_arc_panel(
    arc_band: dict | None,
    arc_lookup: dict | None,
    timeline: dict,
    acts: list[dict] | None = None,
) -> str:
    """Sticky named-arcs reference panel (#119; Acts-first as of #149 phase 5).

    In the httpx POC the named-arcs strip sat ~20,000px below the contributor
    scatter, so a reader could not hold both in view to cross-reference. This
    panel floats at the top of the viewport while the page scrolls, registered
    to the shared absolute time spine (#117) so each arc sits at the same x as
    the commits it names in "Hands that touched the work". Hovering an arc
    lights its commit bubbles, reusing the phase-2 cross-atom highlight.

    When ``acts`` are supplied the index leads with the top-tier movements
    (#149): each Act heads a group of the arcs that played out within it, and
    the spine mini-map gains the Act divider lines (dashed where the boundary is
    uncertain) so the panel and the Acts band read the same structure. Without
    acts it falls back to the original flat arc index.

    Degrades for print (#40): the enclosing CSS drops the float so the panel
    prints once, inline, at the top — no sticky, no hover. Returns ``""`` when
    there are no arcs, so the panel simply doesn't appear.
    """
    arcs = (arc_band or {}).get("arcs", [])
    if not arcs:
        return ""
    lookup = arc_lookup or {}

    margin_left, chart_w, margin_right = 220, 760, 60
    width = margin_left + chart_w + margin_right
    scale = build_absolute_scale(timeline, chart_w)["scale"]

    seg_min, seg_h, row_pitch, top_pad, axis_gap = 6.0, 7.0, 12.0, 8.0, 26.0

    entries: list[dict] = []
    for arc in arcs:
        slug = arc["slug"]
        meta = lookup.get(slug, {})
        stamps = sorted(
            _iso_to_dt(c["timestamp"])
            for c in arc.get("commits", [])
            if c.get("timestamp")
        )
        entries.append(
            {
                "slug": slug,
                "name": arc["name"],
                "date_range": arc.get("date_range"),
                "story_href": meta.get("story_href"),
                "color": meta.get("color") or PALETTE["ink"],
                "x0": (margin_left + scale(stamps[0])) if stamps else None,
                "x1": (margin_left + scale(stamps[-1])) if stamps else None,
                # Commit weight ranks the fold: the heaviest arcs stay in view
                # when a long group defers its tail (#112 phase 6).
                "weight": len(arc.get("commits", [])),
            }
        )

    # Group Acts-first when acts claim at least one arc; "" means fall back to
    # the flat roster. Computed up front so the mini-map dividers and the index
    # agree — dividers belong to the Acts-first treatment, not the flat one.
    grouped_index = _group_scenes_by_act(entries, acts) if acts else ""

    n_rows = _pack_arc_rows(entries, gap=4.0)
    svg = ""
    if n_rows:
        svg_h = top_pad + n_rows * row_pitch + axis_gap
        axis_y = top_pad + n_rows * row_pitch + 6
        segs = [
            f'<svg class="arc-panel-svg" viewBox="0 0 {width} {svg_h}" '
            f'xmlns="http://www.w3.org/2000/svg" width="100%" '
            f'style="display:block; max-width:100%;" aria-hidden="true">'
        ]
        # Act dividers behind the arc segments — the same top-tier structure the
        # masthead and Acts band carry, so a scene reads against its movement.
        for a in (acts or [])[1:] if grouped_index else []:
            bx = margin_left + scale(_iso_to_dt(a["start"]))
            dash = (
                ' stroke-dasharray="3 2"'
                if a["boundary_confidence"] < _ACT_DASHED_BELOW
                else ""
            )
            segs.append(
                f'<line x1="{bx:.1f}" y1="{top_pad:.1f}" x2="{bx:.1f}" '
                f'y2="{top_pad + n_rows * row_pitch:.1f}" stroke="{PALETTE["ink"]}" '
                f'stroke-width="0.6" opacity="0.4"{dash}/>'
            )
        for e in entries:
            if e.get("x0") is None:
                continue
            y = top_pad + e["row"] * row_pitch
            seg_w = max(seg_min, e["x1"] - e["x0"])
            segs.append(
                f'<rect class="arc-seg" data-arc-slug="{_xml_escape(e["slug"])}" '
                f'data-arc-color="{_xml_escape(e["color"])}" '
                f'x="{e["x0"]:.1f}" y="{y:.1f}" width="{seg_w:.1f}" height="{seg_h}" '
                f'rx="2" fill="{e["color"]}" opacity="0.85">'
                f"<title>{_xml_escape(e['name'])}</title></rect>"
            )
        segs.append(_render_absolute_axis(timeline, margin_left, chart_w, axis_y))
        segs.append("</svg>")
        svg = "".join(segs)

    index_html = grouped_index
    if index_html:
        title = "The work in acts — the arcs within each"
    else:
        title = "The named arcs of the work"
        index_html = _render_chip_list(entries)

    return (
        f'<aside class="arc-panel" aria-label="{title}">'
        f'<div class="arc-panel-title">{title}'
        '<span class="arc-panel-hint"> — hover an arc to light its commits below</span>'
        "</div>"
        f"{svg}{index_html}"
        "</aside>"
    )


def render_page(
    project: str,
    manifest: dict,
    atoms: dict[str, str],
    timeline: dict,
    masthead: str,
    survey_excerpt: str | None,
    stories_with_pages: set[str] | None = None,
    has_survey: bool = False,
    dramatis_personae: list[dict[str, str]] | None = None,
    arc_panel: str = "",
    acts_atom: str = "",
) -> str:
    """Render the main broadsheet HTML.

    ``stories_with_pages`` is the set of story markdown filenames (e.g.
    ``src__a.py.md``) that have rendered HTML pages alongside them. Filenames
    in this set get a clickable link in the meta-table; the rest stay as plain
    ``<code>``. None = treat as empty (no links).

    ``dramatis_personae`` is a list of contributor entries extracted from the
    survey, each with ``name`` and ``description`` keys.
    """
    generated = manifest.get("generated_at", "")
    files = manifest.get("files", [])
    linked = stories_with_pages or set()

    file_index = _render_file_index(files, linked)

    full_start = full_end = ""
    if timeline.get("full_span"):
        full_start = _iso_to_dt(timeline["full_span"]["start"]).strftime("%B %Y")
        full_end = _iso_to_dt(timeline["full_span"]["end"]).strftime("%B %Y")

    survey_html = ""
    if survey_excerpt:
        survey_link = (
            '\n    <div class="aside-link"><a href="survey.html">read the full survey &rarr;</a></div>'
            if has_survey
            else ""
        )
        survey_html = f"""
  <aside class="survey-excerpt">
    <div class="aside-label">from the surveyor's field notes</div>
    <div class="aside-body">{survey_excerpt}</div>{survey_link}
  </aside>"""
    elif has_survey:
        survey_html = """
  <aside class="survey-excerpt">
    <div class="aside-label">codebase survey</div>
    <div class="aside-link"><a href="survey.html">read the full codebase survey &rarr;</a></div>
  </aside>"""

    dramatis_html = _render_dramatis_personae(dramatis_personae or [])

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Antiquarian — {_xml_escape(project)} broadsheet</title>
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=EB+Garamond:ital,wght@0,400;0,500;0,600;0,700;1,400;1,500&display=swap" rel="stylesheet">
  <style>
    :root {{
      /* Global type scale (#111). All reader-facing text is rem-based, so this
         single knob bumps every element proportionally; layout reflows because
         it's HTML, not the coordinate-positioned SVG. */
      font-size: 120%;
      --ink: {PALETTE["ink"]};
      --ink-dim: {PALETTE["ink_dim"]};
      --rule: {PALETTE["rule"]};
      --paper: {PALETTE["paper"]};
      --paper-alt: {PALETTE["paper_alt"]};
      --accent: {PALETTE["accent"]};
      --serif: "EB Garamond", "Iowan Old Style", Palatino, Georgia, serif;
    }}
    * {{ box-sizing: border-box; }}
    html, body {{
      background: var(--paper);
      color: var(--ink);
      margin: 0;
      padding: 0;
      font-family: var(--serif);
      line-height: 1.55;
    }}
    .broadsheet {{
      max-width: 1080px;
      margin: 0 auto;
      padding: 2rem 2.5rem 4rem;
      background: var(--paper);
      position: relative;
    }}
    .dateline {{
      font-family: var(--serif);
      font-size: 0.7rem;
      text-transform: uppercase;
      letter-spacing: 0.4em;
      font-weight: 500;
      color: var(--ink-dim);
      border-bottom: 1px solid var(--ink);
      padding-bottom: 0.5rem;
      margin-bottom: 0.5rem;
    }}
    .masthead-title {{
      font-family: var(--serif);
      font-size: 3rem;
      font-weight: 700;
      letter-spacing: -0.005em;
      line-height: 1.05;
      margin: 0.25rem 0 0.5rem;
      color: var(--ink);
    }}
    .masthead-sub {{
      font-family: var(--serif);
      font-style: italic;
      font-size: 1rem;
      color: var(--ink-dim);
      max-width: 64ch;
      margin: 0 0 1.5rem;
    }}
    .double-rule {{
      border-top: 2px solid var(--ink);
      border-bottom: 0.5px solid var(--ink);
      margin: 1rem 0 1.5rem;
      padding-bottom: 2px;
    }}
    p.lede {{
      font-family: var(--serif);
      font-size: 1.05rem;
      line-height: 1.6;
      max-width: 60ch;
      margin: 0 0 1.5rem;
    }}
    p.lede::first-letter {{
      font-family: var(--serif);
      font-size: 4.5rem;
      font-weight: 700;
      float: left;
      line-height: 0.85;
      padding: 0.4rem 0.5rem 0 0;
      color: var(--accent);
    }}
    aside.survey-excerpt {{
      background: var(--paper-alt);
      border-left: 4px solid var(--accent);
      padding: 1rem 1.25rem;
      margin: 1.5rem 0;
      max-width: 56ch;
    }}
    aside.survey-excerpt .aside-label {{
      font-family: var(--serif);
      text-transform: uppercase;
      letter-spacing: 0.18em;
      font-size: 0.65rem;
      color: var(--accent);
      font-weight: 600;
      margin-bottom: 0.4rem;
    }}
    aside.survey-excerpt .aside-body {{
      font-family: var(--serif);
      font-style: italic;
      font-size: 0.95rem;
      line-height: 1.55;
      color: var(--ink);
    }}
    aside.survey-excerpt .aside-link {{
      margin-top: 0.6rem;
      font-size: 0.85rem;
    }}
    aside.survey-excerpt .aside-link a {{
      color: var(--accent);
      text-decoration: none;
      border-bottom: 1px dotted var(--accent);
    }}
    aside.survey-excerpt .aside-link a:hover {{
      border-bottom-style: solid;
    }}
    .dramatis {{
      margin: 1.5rem 0 2rem;
      padding: 1.25rem 1.5rem 1rem;
      background: var(--paper-alt);
      border: 1px solid var(--rule);
      position: relative;
    }}
    .dramatis::before, .dramatis::after {{
      content: "";
      display: block;
      height: 3px;
      background: repeating-linear-gradient(
        90deg,
        var(--accent) 0px, var(--accent) 6px,
        transparent 6px, transparent 10px,
        var(--ink-dim) 10px, var(--ink-dim) 14px,
        transparent 14px, transparent 18px
      );
    }}
    .dramatis::before {{ margin-bottom: 1rem; }}
    .dramatis::after {{ margin-top: 1rem; }}
    .dramatis-heading {{
      font-family: var(--serif);
      font-size: 1.35rem;
      font-variant: small-caps;
      letter-spacing: 0.15em;
      font-weight: 700;
      color: var(--accent);
      text-align: center;
      margin: 0 0 0.75rem;
      position: relative;
    }}
    .dramatis-heading::before {{
      content: "✦";
      margin-right: 0.6em;
      font-size: 0.7em;
      vertical-align: 0.15em;
    }}
    .dramatis-heading::after {{
      content: "✦";
      margin-left: 0.6em;
      font-size: 0.7em;
      vertical-align: 0.15em;
    }}
    .dramatis-ribbon {{
      display: block;
      width: 100%;
      height: 18px;
      margin: 0 0 0.75rem;
      overflow: hidden;
    }}
    .dramatis-entry {{
      margin: 0 0 0.6rem;
      font-size: 0.95rem;
      line-height: 1.55;
      max-width: 60ch;
    }}
    .dramatis-entry:last-child {{ margin-bottom: 0; }}
    .dramatis-name {{
      display: inline-block;
      font-family: var(--serif);
      font-weight: 700;
      color: var(--ink);
    }}
    .dramatis-name::first-letter {{
      font-size: 1.25em;
      color: var(--accent);
    }}
    .dramatis-desc {{
      font-family: var(--serif);
      font-style: italic;
      color: var(--ink);
    }}
    .chapter-mark {{
      font-family: var(--serif);
      font-size: 0.95rem;
      font-variant: small-caps;
      letter-spacing: 0.2em;
      color: var(--ink-dim);
      text-align: center;
      margin: 2.5rem 0 1rem;
    }}
    .chapter-mark::before, .chapter-mark::after {{
      content: " · "; color: var(--accent);
    }}
    .meta-table {{
      font-family: var(--serif);
      font-size: 0.85rem;
      color: var(--ink-dim);
      display: grid;
      grid-template-columns: max-content 1fr;
      gap: 4px 1.5rem;
      margin: 1rem 0 2rem;
      padding: 0.75rem 1rem;
      background: var(--paper-alt);
      border-top: 1px solid var(--ink);
      border-bottom: 1px solid var(--ink);
    }}
    .meta-table .k {{
      font-variant: small-caps;
      letter-spacing: 0.1em;
      font-weight: 600;
      color: var(--ink);
    }}
    .meta-table ul {{ margin: 0; padding-left: 1rem; }}
    .meta-table code {{
      font-family: ui-monospace, "SF Mono", Monaco, monospace;
      font-size: 0.8rem;
      color: var(--accent);
    }}
    .atom {{
      position: relative;
      margin: 0.5rem -1rem 2rem;
      padding: 0.5rem 1rem;
      background: var(--paper);
    }}
    /* Separate the full-width rule from the text measure so the
       `border-top` spans the page even when the italic fine-print
       below is held to a readable measure (#131). */
    .colophon {{
      margin-top: 3rem;
      padding-top: 1rem;
      border-top: 1px solid var(--ink);
    }}
    .colophon-text {{
      font-family: var(--serif);
      font-style: italic;
      font-size: 0.85rem;
      color: var(--ink-dim);
      max-width: 56ch;
    }}
    /* Marginalia note — the density-floor form of the TODO atom (#122). */
    .marginalia-note {{
      font-family: var(--serif);
      font-size: 0.95rem;
      font-style: italic;
      color: var(--ink-dim);
      max-width: 60ch;
      margin: 0.5rem 0 1rem;
    }}
    .marginalia-note .marginalia-label {{
      font-style: normal;
      text-transform: uppercase;
      letter-spacing: 0.16em;
      font-size: 0.62rem;
      color: var(--accent);
      font-weight: 600;
      margin-right: 0.5rem;
    }}
    .marginalia-note code {{
      font-family: ui-monospace, "SF Mono", Monaco, monospace;
      font-style: normal;
      font-size: 0.82em;
    }}
    /* Folded long tail of contributors (#118) — searchable, print-expanded. */
    .swimlane-tail {{
      font-family: var(--serif);
      font-size: 0.8rem;
      color: var(--ink-dim);
      margin: 0.25rem 0 0.5rem;
    }}
    .swimlane-tail > summary {{
      cursor: pointer;
      font-style: italic;
      color: var(--accent);
    }}
    .swimlane-tail ul {{
      columns: 3;
      list-style: none;
      padding: 0;
      margin: 0.6rem 0 0;
    }}
    .swimlane-tail li {{
      display: flex;
      justify-content: space-between;
      gap: 0.5rem;
      break-inside: avoid;
    }}
    .swimlane-tail .count {{
      color: var(--rule);
      font-variant-numeric: tabular-nums;
    }}
    /* Collapsible, searchable file index (#108/#109). */
    .file-search {{
      font-family: var(--serif);
      font-size: 0.85rem;
      width: 100%;
      max-width: 22rem;
      padding: 0.2rem 0.4rem;
      margin: 0 0 0.5rem;
      border: 1px solid var(--rule);
      background: var(--paper-alt);
      color: var(--ink);
    }}
    ul.file-tree, .file-tree ul {{
      list-style: none;
      padding-left: 0;
      margin: 0;
    }}
    .file-tree ul {{ padding-left: 1.1rem; }}
    .file-tree li.file {{ break-inside: avoid; }}
    .file-tree details > summary {{
      cursor: pointer;
      font-style: italic;
      color: var(--accent);
    }}
    .file-tree .count {{
      color: var(--rule);
      font-variant-numeric: tabular-nums;
      font-style: normal;
      font-size: 0.85em;
    }}
    /* Co-arc hover: dim the rest so the arc's real commits pop (#119). */
    svg.xref-dim .commit-bubble {{ opacity: 0.1; transition: opacity 0.12s ease; }}
    svg.xref-dim .commit-bubble.commit-xref {{
      opacity: 1;
      stroke: var(--ink);
      stroke-width: 1;
      transform: scale(1.8);
      transform-box: fill-box;
      transform-origin: center;
    }}
    .lane-hit {{ cursor: zoom-in; }}
    .commit-lens {{
      position: absolute; z-index: 20; left: 2.5rem; right: 2.5rem;
      font-family: var(--serif); border: 1px solid var(--rule); background: var(--paper);
      box-shadow: 0 6px 18px rgba(31, 26, 20, 0.28);
      padding: 0.6rem 0.9rem;
    }}
    .commit-lens-head {{ display: flex; justify-content: space-between; align-items: baseline; font-weight: 600; }}
    .commit-lens-close {{ cursor: pointer; color: var(--accent); border: none; background: none; font-size: 1rem; }}
    .commit-lens-strip {{ display: flex; flex-wrap: wrap; gap: 0.4rem; margin: 0.5rem 0; }}
    .commit-lens-dot {{
      cursor: pointer; border: 1px solid var(--rule); background: var(--paper);
      border-radius: 4px; padding: 0.15rem 0.4rem; font-size: 0.75rem; font-variant-numeric: tabular-nums;
    }}
    .commit-lens-dot.sel {{ background: var(--accent); color: var(--paper); }}
    .commit-lens-detail {{ font-size: 0.85rem; min-height: 2.5em; border-top: 1px solid var(--rule); padding-top: 0.4rem; }}
    .commit-lens-detail a {{ color: var(--accent); }}
    /* The 0.8rem gap is for the trailing action links (view PR / view commit /
       read story), which are DIRECT children. Since #173 the detail prose also
       carries inline links (e.g. a linkified `#26`), nested in a <span>; the
       child combinator keeps the margin off those so it doesn't open a gap
       mid-sentence. */
    .commit-lens-detail > a {{ margin-right: 0.8rem; }}
    @media print {{ .commit-lens, .lane-hit {{ display: none !important; }} }}

    /* Named-arcs reference panel (#119): floats at the top of the viewport so
       the arcs stay in view while the reader scrolls down to the scatter. */
    .arc-panel {{
      position: sticky; top: 0; z-index: 30;
      background: var(--paper); border-bottom: 1px solid var(--ink);
      box-shadow: 0 4px 10px rgba(31, 26, 20, 0.12);
      margin: 1.4rem 0; padding: 0.5rem 0 0.4rem;
      max-height: 42vh; overflow: auto;
    }}
    .arc-panel-title {{ font-family: var(--serif); font-weight: 600; font-size: 0.95rem; margin-bottom: 0.3rem; }}
    .arc-panel-hint {{ font-style: italic; font-weight: 400; color: var(--ink-dim); font-size: 0.8rem; }}
    .arc-panel-svg {{ margin-bottom: 0.3rem; }}
    .arc-seg {{ cursor: pointer; }}
    .arc-index {{ list-style: none; margin: 0; padding: 0; display: flex; flex-wrap: wrap; gap: 0.3rem 0.9rem; }}
    .arc-chip {{
      display: inline-flex; align-items: center; gap: 0.35rem;
      font-family: var(--serif); font-size: 0.82rem; cursor: pointer;
      padding: 0.1rem 0.2rem; border-radius: 3px;
    }}
    .arc-chip:hover {{ background: var(--paper-alt); }}
    .arc-chip a {{ color: var(--ink); text-decoration: none; border-bottom: 1px solid var(--rule); }}
    .arc-dot {{ width: 0.62rem; height: 0.62rem; border-radius: 2px; flex: none; box-shadow: inset 0 0 0 1px rgba(0,0,0,0.15); }}
    .arc-when {{ color: var(--ink-dim); font-style: italic; }}
    .arc-undated {{ color: var(--ink-dim); font-size: 0.75rem; }}
    /* Acts-first index (#149 phase 5): each movement heads its scenes. */
    .arc-acts-index {{ display: flex; flex-direction: column; gap: 0.4rem; }}
    .arc-act-group {{ border-left: 2px solid var(--rule); padding-left: 0.55rem; }}
    .arc-unplaced {{ border-left-style: dashed; }}
    .arc-act-head {{ display: flex; align-items: baseline; gap: 0.4rem; font-size: 0.8rem; color: var(--ink-dim); margin: 0.1rem 0 0.2rem; }}
    .arc-act-numeral {{ font-weight: 700; color: var(--ink); font-variant: small-caps; }}
    .arc-act-name {{ font-weight: 600; color: var(--ink); }}
    .arc-act-span {{ font-style: italic; }}
    /* Long-group tail fold (#112 phase 6) — heaviest arcs stay, the rest defer
       into a disclosure. Print-expanded below so nothing is dropped on paper. */
    .arc-fold {{ font-size: 0.82rem; margin: 0.15rem 0 0; }}
    .arc-fold > summary {{ cursor: pointer; font-style: italic; color: var(--accent); }}
    .arc-fold > ul {{ margin-top: 0.3rem; }}
    @media print {{
      /* Print-first (#40): drop the float; the panel prints once, inline, at top. */
      .arc-panel {{ position: static; max-height: none; overflow: visible; box-shadow: none; break-inside: avoid; }}
      .arc-panel-hint {{ display: none; }}
    }}

    /* Masthead commit-density timeline (#136). */
    .masthead-dot.sig {{ cursor: pointer; }}
    .masthead-dot.sig:hover {{ opacity: 1 !important; }}
    .masthead-lens {{ z-index: 25; }}
    @media print {{
      /* On paper the faint, non-significant dots drop out — significant ones
         (named arc or diff outlier) survive as the printed density record. */
      .masthead-dot:not(.sig) {{ display: none !important; }}
    }}
    @media print {{
      /* Force every folded hand visible on paper; drop the toggle affordance. */
      .swimlane-tail > *:not(summary) {{ display: block !important; }}
      .swimlane-tail > summary {{ list-style: none; color: var(--ink-dim); }}
      /* Folded arc tails print in full — the deferred arcs are still record. */
      .arc-fold > *:not(summary) {{ display: block !important; }}
      .arc-fold > summary {{ display: none; }}
      /* The file tree prints fully expanded; the live-search box is dropped. */
      .file-tree details > *:not(summary) {{ display: block !important; }}
      .file-tree details > summary {{ list-style: none; color: var(--ink-dim); }}
      .file-search {{ display: none !important; }}
    }}
  </style>
</head>
<body>
  <div class="broadsheet">
    <div class="dateline">Antiquarian · field notes · vol. i</div>
    <h1 class="masthead-title">{_xml_escape(project)}</h1>
    <p class="masthead-sub">A reconstruction of the project's surviving record, from {full_start} to {full_end}, with the historian's lossy regions and named arcs preserved as marginalia.</p>
    <div class="double-rule"></div>

    <div class="atom">{masthead}</div>
    {f'<div class="atom acts-band">{acts_atom}</div>' if acts_atom else ""}

    <div class="meta-table">
      <span class="k">files surveyed</span><div>{file_index}</div>
      <span class="k">codebase survey</span><div>{'<a href="survey.html">full narrative synthesis</a>' if has_survey else "<em>none — run <code>antiquarian survey</code> then <code>render</code></em>"}</div>
      <span class="k">generated</span><code>{_xml_escape(generated)}</code>
    </div>{dramatis_html}

    <p class="lede">
      The following pages are a hand-set printing of what survived. Dormancies
      in the record appear as hatched intervals; commits the historian named
      appear larger and outlined; arcs are bracketed bands, each set in its
      own pigment from the printer's chase. Where the channel went dark, the
      page says so in marks rather than blank space — the absence is set as
      carefully as the presence.
    </p>{survey_html}
    {arc_panel}
    {_render_atom_sequence(atoms)}

    <div class="colophon">
      <div class="colophon-text">
      Set in the antiquarian broadsheet idiom — data-ink discipline laid out
      in 19th-century print furniture, with woodblock-style hatching for the
      moments when the record went dark. The bracketed window frames, the
      arc bands in their own pigments, the small-caps chapter marks, the
      diagonal hatch of an absent year — every mark accounts for either
      what survived or what didn't.
      </div>
    </div>
  </div>
  <script>
  /* Live file-index search (#109): a pure enhancement over the static tree.
     Narrows files in place, opens the branches that contain a match, and
     restores the server's initial open-depth when cleared. No JS → the tree
     is still fully usable; print → the box is hidden and all folders forced
     open by CSS. */
  (function () {{
    var box = document.querySelector('.file-search');
    var tree = document.querySelector('.file-tree');
    if (!box || !tree) return;
    var folders = Array.prototype.slice.call(tree.querySelectorAll('li.folder'));
    var files = Array.prototype.slice.call(tree.querySelectorAll('li.file'));
    var initialOpen = folders.map(function (li) {{
      var d = li.querySelector(':scope > details');
      return d ? d.open : false;
    }});
    function reset() {{
      files.forEach(function (li) {{ li.style.display = ''; }});
      folders.forEach(function (li, i) {{
        li.style.display = '';
        var d = li.querySelector(':scope > details');
        if (d) d.open = initialOpen[i];
      }});
    }}
    box.addEventListener('input', function () {{
      var q = box.value.trim().toLowerCase();
      if (!q) {{ reset(); return; }}
      files.forEach(function (li) {{
        var hit = (li.getAttribute('data-path') || '').indexOf(q) !== -1;
        li.style.display = hit ? '' : 'none';
      }});
      folders.forEach(function (li) {{
        var visible = false;
        var fs = li.querySelectorAll('li.file');
        for (var i = 0; i < fs.length; i++) {{
          if (fs[i].style.display !== 'none') {{ visible = true; break; }}
        }}
        var d = li.querySelector(':scope > details');
        if (d) d.open = visible;
        li.style.display = visible ? '' : 'none';
      }});
    }});
  }})();
  </script>
  <script>
  /* Commit lens (#143): click a contributor's row region -> pinned zoom inset
     of that contributor's nearby commits; pick one -> detail panel (PR body or
     commit message, +links) and light its arc footprint above. Clicking a
     bubble directly opens the lens pre-selected on that commit. Pure screen
     enhancement; print/no-JS show only the static swimlane. */
  (function () {{
    var LENS_N = 12;
    var first = document.querySelector('.commit-bubble');
    if (!first) return;
    var svg = first.closest('svg');
    var hits = svg.querySelectorAll('.lane-hit');
    if (!hits.length) return;
    var lensEl = null;
    var pinned = null;
    function slugsOf(b) {{
      var v = (b.getAttribute('data-arcs') || '').trim();
      return v ? v.split(/\\s+/) : [];
    }}
    function paint(b) {{
      var slugs = slugsOf(b); if (!slugs.length) return;
      var color = b.getAttribute('data-arc-color');
      svg.classList.add('xref-dim');
      svg.querySelectorAll('.commit-bubble').forEach(function (o) {{
        var os = slugsOf(o);
        for (var i = 0; i < slugs.length; i++) {{
          if (os.indexOf(slugs[i]) !== -1) {{ o.classList.add('commit-xref'); if (color) o.style.fill = color; break; }}
        }}
      }});
    }}
    function unpaint() {{
      svg.classList.remove('xref-dim');
      svg.querySelectorAll('.commit-bubble.commit-xref').forEach(function (o) {{ o.classList.remove('commit-xref'); o.style.fill = ''; }});
    }}

    function svgX(evt) {{
      var pt = svg.createSVGPoint(); pt.x = evt.clientX; pt.y = evt.clientY;
      return pt.matrixTransform(svg.getScreenCTM().inverse()).x;
    }}
    function clearLens() {{
      if (lensEl) {{ lensEl.remove(); lensEl = null; }}
      pinned = null;
      unpaint();
    }}
    function pick(bubbles, x) {{
      return bubbles
        .map(function (b) {{ return {{ b: b, d: Math.abs(parseFloat(b.getAttribute('cx')) - x) }}; }})
        .sort(function (p, q) {{ return p.d - q.d; }})
        .slice(0, LENS_N).map(function (p) {{ return p.b; }})
        .sort(function (a, c) {{ return parseFloat(a.getAttribute('cx')) - parseFloat(c.getAttribute('cx')); }});
    }}
    /* The detail body is server-sanitised inline markdown (see
       render._safe_inline_markdown): all HTML escaped, only a whitelist of
       tags (a/strong/em/code) emitted, links restricted to http(s)/mailto. So
       innerHTML on data-detail-html is safe — the untrusted third-party
       commit/PR text can't break out. data-detail (plain) is the fallback. */
    function showDetail(panel, b) {{
      panel.textContent = '';
      var lbl = document.createElement('em');
      lbl.textContent = (b.getAttribute('data-detail-source') === 'pr' ? 'PR' : 'commit') + ':';
      panel.appendChild(lbl);
      var det = document.createElement('span');
      var dh = b.getAttribute('data-detail-html');
      if (dh) {{ det.innerHTML = ' ' + dh; }}
      else {{ det.textContent = ' ' + (b.getAttribute('data-detail') || '(no message)'); }}
      panel.appendChild(det);
      panel.appendChild(document.createElement('br'));
      [['data-pr-url', 'view PR →'], ['data-commit-url', 'view commit →']].forEach(function (pair) {{
        var u = b.getAttribute(pair[0]);
        if (!u) return;
        var a = document.createElement('a');
        a.href = u; a.target = '_blank'; a.rel = 'noopener';
        a.textContent = pair[1];
        panel.appendChild(a);
      }});
      var story = b.getAttribute('data-story-url');
      if (story) {{
        var sa = document.createElement('a');
        sa.href = story; sa.textContent = "read the file's story →";
        panel.appendChild(sa);
      }}
    }}
    function openLens(lane, centerX, preselectSha) {{
      var bubbles = Array.prototype.slice.call(svg.querySelectorAll('.commit-bubble[data-lane="' + lane + '"]'));
      if (!bubbles.length) return;
      var author = svg.querySelector('.lane-hit[data-lane="' + lane + '"]').getAttribute('data-author');
      var chosen = pick(bubbles, centerX);
      lensEl = document.createElement('div');
      lensEl.className = 'commit-lens';
      var head = document.createElement('div'); head.className = 'commit-lens-head';
      var label = document.createElement('span');  // textContent — author is untrusted
      label.textContent = (author || '') + ' · ' + chosen.length + ' commits';
      head.appendChild(label);
      var close = document.createElement('button'); close.className = 'commit-lens-close'; close.textContent = '×';
      close.addEventListener('click', clearLens); head.appendChild(close);
      var strip = document.createElement('div'); strip.className = 'commit-lens-strip';
      var detail = document.createElement('div'); detail.className = 'commit-lens-detail';
      detail.textContent = 'Select a commit to see its story.';
      var dateCounts = {{}};
      chosen.forEach(function (b) {{ var d = b.getAttribute('data-date') || ''; dateCounts[d] = (dateCounts[d] || 0) + 1; }});
      chosen.forEach(function (b) {{
        var dot = document.createElement('button'); dot.className = 'commit-lens-dot';
        var date = b.getAttribute('data-date') || '';
        var sha = b.getAttribute('data-sha') || '';
        dot.textContent = (dateCounts[date] > 1) ? (date + ' · ' + sha.slice(0, 7)) : (date || sha);
        dot.dataset.sha = sha;
        dot.addEventListener('click', function () {{
          strip.querySelectorAll('.sel').forEach(function (s) {{ s.classList.remove('sel'); }});
          dot.classList.add('sel');
          showDetail(detail, b);
          pinned = b;
          unpaint();
          paint(b);
        }});
        strip.appendChild(dot);
      }});
      lensEl.appendChild(head); lensEl.appendChild(strip); lensEl.appendChild(detail);
      var atomEl = svg.closest('.atom') || svg.parentNode;
      atomEl.appendChild(lensEl);
      var laneHit = svg.querySelector('.lane-hit[data-lane="' + lane + '"]');
      if (laneHit) {{
        var aRect = atomEl.getBoundingClientRect();
        var rRect = laneHit.getBoundingClientRect();
        lensEl.style.top = (rRect.bottom - aRect.top) + 'px';
      }}
      if (preselectSha) {{
        var presel = strip.querySelector('.commit-lens-dot[data-sha="' + preselectSha + '"]');
        if (presel) presel.click();
      }}
    }}
    hits.forEach(function (hit) {{
      hit.addEventListener('click', function (evt) {{
        clearLens();
        openLens(hit.getAttribute('data-lane'), svgX(evt), null);
      }});
    }});
    var bubbleEls = svg.querySelectorAll('.commit-bubble');
    bubbleEls.forEach(function (b) {{
      b.addEventListener('click', function (evt) {{
        evt.stopPropagation();
        clearLens();
        openLens(b.getAttribute('data-lane'), parseFloat(b.getAttribute('cx')), b.getAttribute('data-sha'));
      }});
      b.addEventListener('mouseenter', function () {{ if (!pinned) paint(b); }});
      b.addEventListener('mouseleave', function () {{ if (!pinned) unpaint(); }});
    }});
  }})();

  /* Named-arcs panel (#119): hovering an arc in the floating reference lights
     its commit bubbles in the scatter — the reference-panel side of the
     phase-2 cross-atom highlight. Self-contained: reuses the same xref classes
     but never touches the swimlane lens state. */
  (function () {{
    var panel = document.querySelector('.arc-panel');
    var first = document.querySelector('.commit-bubble');
    if (!panel || !first) return;
    var svg = first.closest('svg');
    function lightArc(slug, color) {{
      svg.classList.add('xref-dim');
      svg.querySelectorAll('.commit-bubble').forEach(function (o) {{
        var v = (o.getAttribute('data-arcs') || '').trim();
        if (v && v.split(/\\s+/).indexOf(slug) !== -1) {{
          o.classList.add('commit-xref'); if (color) o.style.fill = color;
        }}
      }});
    }}
    function clearArc() {{
      svg.classList.remove('xref-dim');
      svg.querySelectorAll('.commit-bubble.commit-xref').forEach(function (o) {{
        o.classList.remove('commit-xref'); o.style.fill = '';
      }});
    }}
    panel.querySelectorAll('.arc-chip, .arc-seg').forEach(function (el) {{
      var slug = el.getAttribute('data-arc-slug'); if (!slug) return;
      var color = el.getAttribute('data-arc-color');
      el.addEventListener('mouseenter', function () {{ lightArc(slug, color); }});
      el.addEventListener('mouseleave', clearArc);
    }});
  }})();

  /* Masthead density lens (#136): clicking a commit dot opens a small card with
     the subject, arc names and clickable PR/commit links — the progressive
     enhancement on top of the SVG <title> baseline. Self-contained; the card
     reuses .commit-lens styling and is JS-created so print gets nothing dynamic.
     The body is server-sanitised inline markdown (render._safe_inline_markdown:
     HTML escaped, whitelist tags only), so innerHTML on data-detail-html is
     safe for the untrusted commit/PR text; data-detail (plain) is the fallback. */
  (function () {{
    var strip = document.querySelector('.masthead-density');
    if (!strip) return;
    var atomEl = strip.closest('.atom') || strip.parentNode;
    var card = null;
    function closeCard() {{ if (card) {{ card.remove(); card = null; }} }}
    function openCard(dot) {{
      closeCard();
      card = document.createElement('div');
      card.className = 'commit-lens masthead-lens';
      var head = document.createElement('div'); head.className = 'commit-lens-head';
      var lbl = document.createElement('span');
      lbl.textContent = (dot.getAttribute('data-sha') || '') + ' · ' + (dot.getAttribute('data-date') || '');
      head.appendChild(lbl);
      var x = document.createElement('button'); x.className = 'commit-lens-close'; x.textContent = '×';
      x.addEventListener('click', closeCard); head.appendChild(x);
      var body = document.createElement('div'); body.className = 'commit-lens-detail';
      var dh = dot.getAttribute('data-detail-html');
      if (dh) {{ var ds = document.createElement('span'); ds.innerHTML = dh; body.appendChild(ds); }}
      else {{ body.appendChild(document.createTextNode(dot.getAttribute('data-detail') || '(no message)')); }}
      var arcs = dot.getAttribute('data-arc-names');
      if (arcs) {{
        body.appendChild(document.createElement('br'));
        var em = document.createElement('em'); em.textContent = 'arcs: ' + arcs; body.appendChild(em);
      }}
      [['data-pr-url', 'view PR →'], ['data-commit-url', 'view commit →']].forEach(function (p) {{
        var u = dot.getAttribute(p[0]); if (!u) return;
        body.appendChild(document.createElement('br'));
        var a = document.createElement('a'); a.href = u; a.target = '_blank'; a.rel = 'noopener'; a.textContent = p[1];
        body.appendChild(a);
      }});
      card.appendChild(head); card.appendChild(body);
      atomEl.appendChild(card);
      card.style.top = (strip.getBoundingClientRect().height * 0.6) + 'px';
    }}
    strip.querySelectorAll('.masthead-dot').forEach(function (dot) {{
      dot.style.cursor = 'pointer';
      dot.addEventListener('click', function (e) {{ e.stopPropagation(); openCard(dot); }});
    }});
    // Dot clicks stopPropagation, so any click reaching here is outside a dot.
    document.addEventListener('click', function (e) {{
      if (card && !card.contains(e.target)) closeCard();
    }});
  }})();
  </script>
</body>
</html>
"""


# Subtle alternating fills for the Act band — Acts are structural frames, not
# loud marks, so they sit quietly behind everything else on the page.
_ACT_TINTS = (PALETTE["paper"], PALETTE["paper_alt"])
# Below this start-boundary confidence the divider renders dashed — the evidence
# couldn't place the movement cleanly (#149 decision 7).
_ACT_DASHED_BELOW = 0.7
# Average glyph width for EB Garamond at proportional label sizes (#177). The
# atom is static-complete (JS-off; #40), so we can't call `getBBox()` at
# render time — a Python-side em-based estimate is what lets us decide when
# a name overflows its band. Slightly wider than the ~0.5em empirical avg to
# ellipsize a touch early instead of clipping past the edge.
_ACT_LABEL_CHAR_EM = 0.55
# Horizontal padding inside each Act band so centered labels don't run
# right up to the band's rules.
_ACT_LABEL_PADDING = 4.0


def _truncate_svg_label(
    text: str,
    avail_px: float,
    font_size_px: float,
    *,
    drop_if_truncated: bool = False,
) -> str:
    """Trim `text` to fit within `avail_px` at the given SVG font size (#177).

    SVG `<text>` has no native `text-overflow: ellipsis`, so the acts band
    measures glyph widths in Python and returns either the full string, a
    trailing-ellipsis form, or ``""`` when nothing meaningful will fit.
    Uses an em-based average glyph width (EB Garamond ≈ 0.55em/char) — a
    coarse estimate is enough because we err on the "ellipsize slightly
    early" side.

    ``drop_if_truncated=True`` skips the ellipsis form entirely, returning
    ``""`` when the text won't fit whole. Used for the date-span label,
    where a truncated span (``"Jan 2020 – …"``) would misread the range.
    """
    if avail_px <= 0 or not text:
        return ""
    char_w = font_size_px * _ACT_LABEL_CHAR_EM
    budget = int(avail_px // char_w)
    if budget <= 0:
        return ""
    if len(text) <= budget:
        return text
    if drop_if_truncated:
        return ""
    if budget < 2:
        # Only room for the ellipsis (or less) — drop the label so we don't
        # emit a lone "…" that reads as noise.
        return ""
    stem = text[: budget - 1].rstrip()
    if not stem:
        # A leading-whitespace source could rstrip to nothing and leave a
        # bare "…" — same "lone ellipsis is noise" case as budget < 2.
        return ""
    return stem + "…"


def render_acts_atom(acts: list[dict], timeline: dict) -> str:
    """The top-level 'Acts' band (#149) — the project's life in 1-5 movements.

    Each Act is a labelled span on the shared absolute spine; a boundary the
    evidence couldn't place cleanly renders dashed. Static SVG — reads fully
    with JavaScript off (static-complete, #40). Names arrive with the naming
    pass; until then each Act shows a roman numeral and its date span.
    """
    if not acts or not timeline.get("full_span"):
        return ""
    # Height leaves room for the absolute axis + its labels below the band; the
    # labels sit at axis_y + 16, so a too-short viewBox clips the year ticks.
    width, height = 1040, 100
    margin_left = margin_right = 30
    chart_w = width - margin_left - margin_right
    scale = build_absolute_scale(timeline, chart_w)["scale"]

    def sx(iso: str) -> float:
        return margin_left + scale(_iso_to_dt(iso))

    top, band_h = 30, 34
    parts = [
        f'<svg class="acts-atom" viewBox="0 0 {width} {height}" '
        f'xmlns="http://www.w3.org/2000/svg" width="100%" style="display:block; max-width:100%;">',
        _defs(),
        f'<text x="{margin_left}" y="16" font-family="EB Garamond, Iowan Old Style, serif" '
        f'font-size="13" font-style="italic" fill="{PALETTE["ink_dim"]}">'
        f"The work in {len(acts)} {'act' if len(acts) == 1 else 'acts'} — its structural movements</text>",
    ]
    for i, a in enumerate(acts):
        x0, x1 = sx(a["start"]), sx(a["end"])
        w = max(1.0, x1 - x0)
        fill = _ACT_TINTS[i % len(_ACT_TINTS)]
        roman = (
            _ROMAN_NUMERALS[a["index"] - 1].upper()
            if a["index"] <= len(_ROMAN_NUMERALS)
            else str(a["index"])
        )
        name = a.get("name")
        label_source = name or roman
        span_lbl = (
            f"{_iso_to_dt(a['start']).strftime('%b %Y')} – "
            f"{_iso_to_dt(a['end']).strftime('%b %Y')}"
        )
        title = f"Act {a['index']}: {span_lbl} · {a['commit_count']} commits"
        if a["signals"]:
            title += " · " + ", ".join(a["signals"])
        cx = x0 + w / 2
        parts.append(
            f'<rect x="{x0:.1f}" y="{top}" width="{w:.1f}" height="{band_h}" '
            f'fill="{fill}" stroke="{PALETTE["rule"]}" stroke-width="0.6">'
            f"<title>{_xml_escape(title)}</title></rect>"
        )
        # Fit the primary label to the band width (#177). Prefer the full
        # name, then a trailing-ellipsis truncation, then a fall-back to the
        # roman numeral if the name won't fit even truncated. Drop the label
        # entirely on slivers too narrow for the ellipsis.
        avail = max(0.0, w - _ACT_LABEL_PADDING)
        label_display = _truncate_svg_label(label_source, avail, 13)
        if not label_display and name:
            label_display = _truncate_svg_label(roman, avail, 13)
        if label_display:
            # Reveal the full name on hover only when we had to truncate —
            # unmodified labels don't need a redundant tooltip.
            name_tooltip = (
                f"<title>{_xml_escape(label_source)}</title>"
                if label_display != label_source
                else ""
            )
            parts.append(
                f'<text x="{cx:.1f}" y="{top + 15}" text-anchor="middle" '
                f'font-family="EB Garamond, serif" font-size="13" font-weight="600" '
                f'fill="{PALETTE["ink"]}">{name_tooltip}{_xml_escape(label_display)}</text>'
            )
        # Date-span label: drop entirely rather than truncate — a half-cut
        # "Jan 2020 – …" misreads the range.
        span_display = _truncate_svg_label(span_lbl, avail, 8.5, drop_if_truncated=True)
        if span_display:
            parts.append(
                f'<text x="{cx:.1f}" y="{top + 28}" text-anchor="middle" '
                f'font-family="EB Garamond, serif" font-size="8.5" fill="{PALETTE["ink_dim"]}">'
                f"{_xml_escape(span_display)}</text>"
            )
        if i > 0:  # a boundary — dashed when the evidence is uncertain
            dash = (
                ' stroke-dasharray="3 2"'
                if a["boundary_confidence"] < _ACT_DASHED_BELOW
                else ""
            )
            parts.append(
                f'<line x1="{x0:.1f}" y1="{top - 4}" x2="{x0:.1f}" y2="{top + band_h + 4}" '
                f'stroke="{PALETTE["ink"]}" stroke-width="1"{dash}/>'
            )
    parts.append(
        _render_absolute_axis(timeline, margin_left, chart_w, top + band_h + 14)
    )
    parts.append("</svg>")
    return "".join(parts)


def render_broadsheet(
    data: dict, *, stories_with_pages: set[str] | None = None, has_survey: bool = False
) -> str:
    """Render the broadsheet HTML page from extracted render data.

    ``data`` is the dict returned by
    ``antiquarian.render_data.extract_render_data`` — a JSON-shaped bundle
    of commits, todos, arcs, swimlane lanes, arc-band rankings, timeline
    metadata, file lifespans, and an optional survey excerpt.

    ``stories_with_pages`` is the set of ``.md`` story filenames that have
    rendered HTML siblings; filenames in this set become clickable links in
    the meta-table (#46). The CLI populates this after writing the per-story
    pages; callers that only want the index can omit it.

    Returns a self-contained HTML string with inline SVG. The page degrades
    gracefully when EB Garamond fails to load (the only external resource).
    """
    timeline = data["timeline"]
    linked = stories_with_pages or set()
    arc_lookup = {}
    for i, arc in enumerate(data.get("arc_band", {}).get("arcs", [])):
        md_name = arc["file_path"].replace("/", "__") + ".md"
        href = (
            f"stories/{_story_md_to_html_name(md_name)}" if md_name in linked else None
        )
        arc_lookup[arc["slug"]] = {
            "name": arc["name"],
            "story_href": href,
            "color": NEON_ARC_COLORS[i % len(NEON_ARC_COLORS)],
        }
    # Masthead density timeline (#136) needs per-commit data with the swimlane's
    # derived fields (date/detail/pr_url/commit_url), so flatten the lanes rather
    # than the bare top-level commits.
    masthead_commits = [
        c for lane in data.get("swimlane", {}).get("lanes", []) for c in lane["commits"]
    ]
    masthead_svg = render_timeline_masthead(
        timeline,
        commits=masthead_commits,
        arc_lookup=arc_lookup,
        acts=data.get("acts", []),
    )
    atoms = {
        "todo_strip": render_todo_strip(data["todos"], timeline),
        "swimlane": render_swimlane(
            data["swimlane"], timeline, data["file_lifespans"], arc_lookup=arc_lookup
        ),
    }
    arc_panel = render_arc_panel(
        data.get("arc_band"), arc_lookup, timeline, acts=data.get("acts", [])
    )
    acts_atom = render_acts_atom(data.get("acts", []), timeline)
    raw_excerpt = data.get("survey_excerpt")
    survey_excerpt = _xml_escape(raw_excerpt) if raw_excerpt else None

    manifest = {
        "files": data.get("files", []),
        "generated_at": data.get("generated_at", ""),
    }
    return render_page(
        data["project"],
        manifest,
        atoms,
        timeline,
        masthead_svg,
        survey_excerpt,
        stories_with_pages=stories_with_pages,
        has_survey=has_survey,
        dramatis_personae=data.get("dramatis_personae"),
        arc_panel=arc_panel,
        acts_atom=acts_atom,
    )


# Story-page templates — kept as real .css/.html files under templates/ so
# IDEs give them syntax highlighting and diffs are scoped to the template
# rather than buried inside a Python string literal. Substitution uses
# string.Template ($name) rather than .format() so CSS and HTML braces stay
# literal.
#
# Both are read and prepared **once at module import time** rather than per
# render call: _STORY_PAGE_CSS is the fully-palette-substituted string, and
# _STORY_PAGE_HTML is a compiled Template object. Rendering 100 story pages
# in a single survey reads the disk twice total, not 200 times.
_TEMPLATES_DIR = Path(__file__).parent / "templates"

_STORY_PAGE_CSS = Template(
    (_TEMPLATES_DIR / "story_page.css").read_text(encoding="utf-8")
).substitute(
    ink=PALETTE["ink"],
    ink_dim=PALETTE["ink_dim"],
    rule=PALETTE["rule"],
    paper=PALETTE["paper"],
    paper_alt=PALETTE["paper_alt"],
    accent=PALETTE["accent"],
    lossy=PALETTE["lossy"],
)

_STORY_PAGE_HTML = Template(
    (_TEMPLATES_DIR / "story_page.html").read_text(encoding="utf-8")
)

_SURVEY_PAGE_HTML = Template(
    (_TEMPLATES_DIR / "survey_page.html").read_text(encoding="utf-8")
)


# Pattern: a `## TODO/FIXME aging` section whose body matches the old
# "no TODO/FIXME admissions" placeholder. Used to strip the section from
# stories cached before the system-prompt change that stopped emitting it.
# Conservative match — only strips if the placeholder phrase is present, so
# real TODO/FIXME content survives and the skip-and-stub `Unrecoverable in
# this session.` text (which is also a valid no-data state) survives too.
_EMPTY_TODO_SECTION_RE = re.compile(
    r"^##\s+TODO/FIXME aging\s*\n+[^\n]*"
    r"currently carries no TODO/FIXME admissions[^\n]*\n*",
    flags=re.MULTILINE,
)


def _story_html_filename_for(file_path: str) -> str:
    """Relative HTML filename for a story page, as used in sibling links.

    Story pages are all written flat into the same ``stories/`` directory,
    so a sibling link is just ``<safe_stem>.html`` with no path prefix.
    ``src/a.py`` → ``src__a.py.html``.
    """
    return file_path.replace("/", "__") + ".html"


def _render_story_sidebar(
    file_path: str,
    all_files: list[str],
    files_with_stories: set[str],
) -> str:
    """Render the directory-navigation sidebar for a story page (#138).

    Shows a single parent-nav link above a list of sibling files in the same
    directory.  The parent-nav reads ``../`` when the current file is in a
    subdirectory and ``← broadsheet`` when it is at the project root — both
    target the broadsheet's ``index.html``, the only navigation surface a
    story page can return to.

    Siblings with a rendered story page are linked; the rest appear as grey
    ``nav-unlinked`` text. The current file carries ``nav-current``. The
    list is capped at :data:`STORY_SIDEBAR_WINDOW` siblings either side of
    the current file (default ±5) so a directory of 80+ files still produces
    a glanceable sidebar.

    Returns ``""`` when there is nothing useful to navigate — specifically
    when ``all_files`` is empty or the current file has no siblings in the
    surveyed set (a sidebar with only its own entry would be redundant).
    """
    siblings = siblings_for_file(file_path, all_files)
    # No siblings at all — or file not even surveyed and no other files in its dir.
    if not siblings:
        return ""
    # A sidebar whose only entry is the current file adds nothing.
    others = [s for s in siblings if s != file_path]
    if not others:
        return ""

    # --- Parent-nav header ---
    # The broadsheet sits one level above the stories/ directory regardless
    # of the file's depth, so the target URL is always ../index.html — the
    # label changes to fit the file's context (#138).
    in_subdir = "/" in file_path
    parent_label = "../" if in_subdir else "← broadsheet"
    parent_class = "nav-parent" + (
        " nav-parent--subdir" if in_subdir else " nav-parent--root"
    )
    parent_nav = (
        f'<div class="{parent_class}"><a href="../index.html">{parent_label}</a></div>'
    )

    # --- Windowed sibling list — at most ±5 around the current file (#138) ---
    visible = window_siblings(siblings, file_path, window=STORY_SIDEBAR_WINDOW)
    items: list[str] = []
    for sibling_path in visible:
        basename = sibling_path.split("/")[-1]
        md_name = sibling_path.replace("/", "__") + ".md"
        html_file = _story_html_filename_for(sibling_path)
        if sibling_path == file_path:
            items.append(
                f'<li class="nav-file nav-current">'
                f"<code>{_xml_escape(basename)}</code></li>"
            )
        elif md_name in files_with_stories:
            items.append(
                f'<li class="nav-file">'
                f'<a href="{_xml_escape(html_file)}">'
                f"<code>{_xml_escape(basename)}</code></a></li>"
            )
        else:
            items.append(
                f'<li class="nav-file nav-unlinked">'
                f"<code>{_xml_escape(basename)}</code></li>"
            )

    sibling_list = f'<ul class="nav-siblings">{"".join(items)}</ul>'

    return (
        f'    <nav class="story-nav" aria-label="Directory navigation">\n'
        f"      {parent_nav}\n"
        f"      {sibling_list}\n"
        f"    </nav>"
    )


def _strip_empty_todo_section(story_md: str) -> str:
    """Drop the canonical 'no admissions' TODO section from a cached story.

    The current system prompt omits the section when no annotations exist,
    but stories synthesized before that change still carry the placeholder.
    Strip it at render time so existing renders look right without a
    re-run of ``claude -p`` against every file.
    """
    return _EMPTY_TODO_SECTION_RE.sub("", story_md)


def _render_metric_pips(metrics: list[dict] | None) -> str:
    """Compact pip strip for the head of a story page (#148).

    Each pip pairs a glyph with a coloured swatch and the raw number, so
    print and screen both carry the information. ``level=="na"`` swatches
    use the muted broadsheet tone — they're "no signal here," not "alarm."
    Empty ``metrics`` (e.g. for a file with no attributed commits) skips
    the strip entirely.
    """
    if not metrics:
        return ""
    pips = []
    for m in metrics:
        level = m.get("level", "na")
        glyph = _xml_escape(m.get("glyph", ""))
        display = _xml_escape(m.get("display", ""))
        name = _xml_escape(m.get("name", ""))
        detail = _xml_escape(m.get("detail", ""))
        # The swatch is a tiny SVG circle so colour is rendered as content
        # rather than CSS background — print stylesheets that strip
        # background colours still show the dot. Aria-label gives screen
        # readers the human reading instead of the emoji + colour cue.
        pips.append(
            # ``data-tip`` drives an instant, palette-styled CSS tooltip (see
            # story_page.css); the native ``title`` was OS-rendered — a ~1s
            # delay behind the help cursor, so the detail read as missing.
            # ``aria-label`` still carries the reading for assistive tech.
            f'<span class="metric-pip metric-pip--{level}" '
            f'data-tip="{name}: {detail}" '
            f'aria-label="{name}: {display}, {level}">'
            f'<span class="metric-pip__glyph" aria-hidden="true">{glyph}</span>'
            f'<svg class="metric-pip__swatch" width="10" height="10" '
            f'viewBox="0 0 10 10" aria-hidden="true">'
            f'<circle cx="5" cy="5" r="4"/></svg>'
            f'<span class="metric-pip__value">{display}</span>'
            f"</span>"
        )
    return (
        '<div class="metric-pips" role="group" aria-label="file health pips">'
        + "".join(pips)
        + "</div>"
    )


_TIMELINE_SCROLL_JS = """
(function () {
  var tl = document.querySelector('.story-timeline');
  if (!tl) return;
  var arcs = Array.prototype.slice.call(
    document.querySelectorAll('.story-arc[data-arc]'));
  if (!arcs.length) return;
  function setActive(n) {
    tl.classList.add('has-active');
    tl.querySelectorAll('.tl-arc').forEach(function (g) {
      g.classList.toggle('tl-active', g.getAttribute('data-arc') === n);
    });
  }
  // Scrollspy: the current arc is the LAST heading that has scrolled above a
  // line a little below the top of the viewport — i.e. the section the reader
  // is currently inside. Headings are in document order, so the last one
  // satisfying the test wins.
  var LINE = 140, ticking = false;
  function update() {
    ticking = false;
    var current = null;
    arcs.forEach(function (a) {
      if (a.getBoundingClientRect().top <= LINE) current = a.getAttribute('data-arc');
    });
    if (current) setActive(current);
  }
  window.addEventListener('scroll', function () {
    if (!ticking) { ticking = true; requestAnimationFrame(update); }
  }, { passive: true });
  update();
})();
"""


def _render_story_gutter_timeline(file_arcs: list[dict]) -> str:
    """A VERTICAL commit-bubble timeline for the story-page gutter (#138 phase-2).

    The file's own commits down a time spine, coloured by the arc each belongs
    to, so the strip parallels the arcs as the reader scrolls the prose. Each
    arc label is an anchor into its section in the prose; a small script lights
    the arc whose section is on screen (progressive enhancement — static SVG is
    complete on its own, #40).

    ``file_arcs`` is ``[{"number": int, "name": str, "color": str, "commits":
    [{"timestamp", "short_sha", "subject"}]}]`` in arc order. Returns "" when
    there are too few datable commits to draw a meaningful spine — an honest
    empty, not a one-dot chart.

    Layout is by ARC ORDER, not absolute time: arc 1's block, then arc 2's,
    then arc 3's, down the strip — so the strip parallels the prose exactly and
    the scroll-highlight moves monotonically. (A pure time axis interleaves arcs
    that overlap in time — e.g. httpx's 2021-2023 and 2022-2024 arcs — which
    reversed the labels and made the highlight jump around.) Within an arc the
    commits are evenly spaced in chronological order; block length scales with
    commit count, so a busy arc still reads as a longer stretch.
    """
    arcs = []
    for arc in file_arcs:
        cs = sorted(
            (c for c in arc.get("commits", []) if c.get("timestamp")),
            key=lambda c: c["timestamp"],
        )
        if cs:
            arcs.append(
                {
                    "n": str(arc.get("number", "")),
                    "name": arc.get("name", ""),
                    "color": arc.get("color") or PALETTE["ink"],
                    "cs": cs,
                }
            )
    if sum(len(a["cs"]) for a in arcs) < 2:
        return ""

    width, axis_x, top, bot, radius = 236, 44, 40, 30, 5.5
    label_gap, bubble_gap, arc_gap = 22, 18, 28

    # Stack arcs in order: label, then its bubbles, then a gap before the next.
    y = top
    for a in arcs:
        a["label_y"] = y + 12
        y += label_gap
        a["bubble_ys"] = [y + i * bubble_gap for i in range(len(a["cs"]))]
        y = a["bubble_ys"][-1] + arc_gap
    spine_end = arcs[-1]["bubble_ys"][-1]
    height = spine_end + bot

    parts = [
        f'<svg class="story-timeline-svg" viewBox="0 0 {width} {height}" '
        f'xmlns="http://www.w3.org/2000/svg" width="100%" '
        f'style="display:block;max-width:100%;" role="img" '
        f'aria-label="Commit timeline for this file">',
        f'<text x="{axis_x - 12}" y="22" font-size="11" '
        f'font-family="EB Garamond, serif" fill="{PALETTE["ink_dim"]}" '
        f'letter-spacing="0.14em">THE FILE OVER TIME</text>',
        f'<line x1="{axis_x}" y1="{top}" x2="{axis_x}" y2="{spine_end:.1f}" '
        f'stroke="{PALETTE["rule"]}" stroke-width="1.2"/>',
    ]
    for a in arcs:
        color = a["color"]
        parts.append(f'<g class="tl-arc" data-arc="{a["n"]}">')
        # Anchor label into the prose section (works JS-off).
        raw = a["name"]
        shown = raw if len(raw) <= 26 else raw[:25] + "…"
        parts.append(
            f'<a href="#file-arc-{a["n"]}">'
            f'<text class="tl-label" x="{axis_x + 12}" y="{a["label_y"]:.1f}" '
            f'font-size="12.5" font-family="EB Garamond, serif" fill="{color}">'
            f"{_xml_escape(shown)}<title>{_xml_escape(raw)}</title></text></a>"
        )
        for c, yy in zip(a["cs"], a["bubble_ys"]):
            subj = _xml_escape(c.get("subject") or "")
            parts.append(
                f'<circle cx="{axis_x}" cy="{yy:.1f}" r="{radius}" fill="{color}" '
                f'stroke="{PALETTE["paper"]}" stroke-width="1">'
                f"<title>{_xml_escape(c.get('short_sha', ''))} · {subj}</title></circle>"
            )
        parts.append("</g>")
    parts.append("</svg>")
    return (
        '<aside class="story-timeline" aria-label="File commit timeline">'
        + "".join(parts)
        + f"<script>{_TIMELINE_SCROLL_JS}</script>"
        + "</aside>"
    )


def render_story_page(
    file_path: str,
    story_md: str,
    project: str,
    *,
    all_files: list[str] | None = None,
    files_with_stories: set[str] | None = None,
    link_backend=None,
    metrics: list[dict] | None = None,
    gutter_timeline: str = "",
) -> str:
    """Render a single per-file story.md as a styled HTML page (#46).

    The page shares palette and typography with the broadsheet but uses a
    narrower text column and no atoms — this is the long-form prose surface,
    the broadsheet is the figure-led front page. A "← back to broadsheet"
    link in the dateline navigates back to ``index.html``.

    Markdown conversion uses Python-Markdown's safe defaults; the story
    content comes from our own synthesizer so no untrusted HTML to worry
    about, but the conversion still escapes special characters in plain
    text. Removes the antiquarian cache-digest comment that ``pipeline.py``
    prepends to persisted stories before rendering.

    Pass ``all_files`` (the full surveyed file list) and
    ``files_with_stories`` (the set of story ``.md`` filenames that have
    been rendered) to enable the directory-navigation sidebar (#138).
    When either is absent or the current file has no siblings, the sidebar
    is omitted and the page falls back to its original single-column layout.

    Pass ``link_backend`` (a :class:`antiquarian.link_backend.LinkBackend`)
    to turn ``#N`` and commit-SHA references in the prose into clickable
    links (#113). Defaults to no linkification, so unit tests and other
    callers without a repo context still work unchanged.

    The CSS and HTML scaffolding live as separate files under
    ``antiquarian/templates/`` so editing them gets IDE syntax highlighting
    and produces clean diffs.
    """
    # Strip the digest marker line if present — it's an HTML comment used
    # internally by the cache, not narrative content.
    if story_md.startswith("<!-- antiquarian-cache-digest:"):
        _, _, story_md = story_md.partition("\n")

    # Strip the canonical "no TODO/FIXME admissions" placeholder section
    # from stories cached before the system-prompt change that stopped
    # emitting it.
    story_md = _strip_empty_todo_section(story_md)

    if link_backend is not None:
        from antiquarian.link_backend import linkify_markdown

        story_md = linkify_markdown(story_md, link_backend)

    import markdown as _markdown

    body_html = _markdown.markdown(
        story_md.strip(),
        extensions=["fenced_code", "tables"],
        output_format="html",
    )
    # Anchor each "**Arc N — …**" paragraph so the gutter-timeline labels can
    # link to it and the scroll-highlight can observe it (#138 phase-2). Arc
    # numbers here match the timeline's (both come from the same story prose).
    body_html = re.sub(
        r"<p><strong>Arc (\d+)(\s*[—-])",
        r'<p id="file-arc-\1" data-arc="\1" class="story-arc"><strong>Arc \1\2',
        body_html,
    )
    project_escaped = _xml_escape(project)
    file_path_escaped = _xml_escape(file_path)
    sidebar = _render_story_sidebar(
        file_path,
        all_files or [],
        files_with_stories or set(),
    )
    metric_pips = _render_metric_pips(metrics)
    return _STORY_PAGE_HTML.substitute(
        title=f"{project_escaped} — {file_path_escaped}",
        css=_STORY_PAGE_CSS,
        project=project_escaped,
        file_path=file_path_escaped,
        body_html=body_html,
        sidebar=sidebar,
        metric_pips=metric_pips,
        gutter_timeline=gutter_timeline,
    )


def render_survey_page(
    survey_md: str,
    project: str,
    file_count: int,
) -> str:
    """Render the codebase survey as a styled HTML page (#81).

    Uses the same palette and typography as story pages so the broadsheet,
    stories, and survey feel like one publication.
    """
    import markdown as _markdown

    body_html = _markdown.markdown(
        survey_md.strip(),
        extensions=["fenced_code", "tables"],
        output_format="html",
    )
    project_escaped = _xml_escape(project)
    return _SURVEY_PAGE_HTML.substitute(
        title=f"{project_escaped} — Codebase Survey",
        css=_STORY_PAGE_CSS,
        project=project_escaped,
        file_count=str(file_count),
        body_html=body_html,
    )
