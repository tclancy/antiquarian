"""Phase-5 derived visual broadsheet & drill-down card renderer for Antiquarian v2.

Honors the ``docs/visual-vocabulary.md`` broadsheet aesthetic ("Broadsheet in
the streets, Tufte in the sheets" — warm parchment, printer's-chase pigments,
offline serif stack with zero CDN dependencies, shared absolute time spine with
Dürer lossy hatching) while deriving every drill-down surface directly from v2's
structured ``[F*]``, ``[R*]``, ``[G*]``, and ``[M*]`` atoms instead of scraping
chronological per-file prose.
"""

from __future__ import annotations

import html
from pathlib import Path
import re

import markdown as md_lib

from antiquarian.link_backend import LinkBackend, detect_link_backend, linkify_markdown
from antiquarian.render import (
    PALETTE,
    _iso_to_dt,
    render_acts_atom,
    render_swimlane,
    render_timeline_masthead,
    render_todo_strip,
)
from antiquarian.triage import _has_vendor_segment

_CARD_HEADING_RE = re.compile(r"^###\s+\[([FRGM]\d+)\]\s+(.+?)\s*$", re.MULTILINE)
_SECTION_RE = re.compile(r"^##\s+(.+?)\s*$", re.MULTILINE)
_MYST_MOD_RE = re.compile(r"^\*Module:\*\s*\[`?([^`\]]+)`?\]\(([^)]+)\)", re.MULTILINE)
_EVIDENCE_RE = re.compile(
    r"\*\*Evidence:\*\*\s*(.+?)(?=\n\*\*Hypotheses:|\Z)", re.DOTALL
)
_HYPOTH_RE = re.compile(r"\*\*Hypotheses:\*\*\s*(.+)", re.DOTALL)
_MD_FILE_HREF_RE = re.compile(r'href="([^"]*?)\.md(#[^"]*)?"')
_DEEP_DIVE_H1_RE = re.compile(r"^#\s+Deep Dive:\s+`([^`]+)`", re.MULTILINE)
_MODULE_H1_RE = re.compile(r"^#\s+Module\s+`([^`]+)`", re.MULTILINE)
_PARENT_MOD_LINK_RE = re.compile(r"\[Parent Module\]\(\.\./modules/([^.)]+)\.md\)")
_PLAIN_PROSE_START_RE = re.compile(r"^\s*<p>[A-Za-z]")


def _dropcap_cls(rendered_html: str) -> str:
    """Apply oxide-red drop cap only when the paragraph opens with plain letters, not `<code>`."""
    return "dropcap" if _PLAIN_PROSE_START_RE.match(rendered_html) else "lede-prose"


def _esc(text: str) -> str:
    return html.escape(text, quote=True)


def _md_to_html(text: str, link_backend: LinkBackend) -> str:
    """Render Markdown snippet to HTML, rewriting internal ``.md`` hrefs to ``.html``."""
    linked = linkify_markdown(text.strip(), link_backend)
    rendered = md_lib.markdown(linked, extensions=["fenced_code", "tables"])
    return _MD_FILE_HREF_RE.sub(r'href="\1.html\2"', rendered)


def _split_h2_sections(markdown_text: str) -> dict[str, str]:
    matches = list(_SECTION_RE.finditer(markdown_text))
    sections: dict[str, str] = {}
    for idx, m in enumerate(matches):
        start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(markdown_text)
        sections[m.group(1).strip()] = markdown_text[start:end].strip()
    return sections


def _extract_cards_from_block(block: str) -> list[dict[str, str]]:
    matches = list(_CARD_HEADING_RE.finditer(block))
    cards: list[dict[str, str]] = []
    for idx, m in enumerate(matches):
        code = m.group(1).upper()
        title = m.group(2).strip()
        start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(block)
        body = block[start:end].strip()
        cards.append(
            {
                "code": code,
                "kind": code[0],
                "title": title,
                "body": body,
            }
        )
    return cards


def parse_v2_module_doc(module_name: str, markdown_text: str) -> dict:
    """Parse ``modules/<slug>.md`` or ``files/<name>.md`` into structured card atoms."""
    sections = _split_h2_sections(markdown_text)
    role = (
        sections.get("Role & Drift from Original Intent")
        or sections.get("Purpose & Current Behavior")
        or ""
    )
    cards: list[dict[str, str]] = []
    for sec_title, sec_body in sections.items():
        if any(
            k in sec_title
            for k in ("Fence", "Broken Seam", "Graveyard", "Regression", "Mysteries")
        ):
            cards.extend(_extract_cards_from_block(sec_body))

    couplings = (
        sections.get("Couplings & Aged Admissions")
        or sections.get("Open Admissions & Mysteries")
        or ""
    )
    open_mysteries = sections.get("Open Mysteries in This Module", "")
    on_demand = sections.get("On-Demand File Dossiers", "")
    return {
        "module": module_name,
        "role": role,
        "cards": cards,
        "couplings": couplings,
        "open_mysteries": open_mysteries,
        "on_demand": on_demand,
    }


def parse_v2_mysteries_doc(markdown_text: str) -> list[dict[str, str]]:
    """Parse ``mysteries.md`` into structured ``[M1..Mn]`` inquiry records."""
    matches = list(_CARD_HEADING_RE.finditer(markdown_text))
    items: list[dict[str, str]] = []
    for idx, m in enumerate(matches):
        code = m.group(1).upper()
        if not code.startswith("M"):
            continue
        question = m.group(2).strip()
        start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(markdown_text)
        chunk = markdown_text[start:end].strip()

        mod_m = _MYST_MOD_RE.search(chunk)
        mod_name = mod_m.group(1).strip() if mod_m else "root"
        mod_href = (
            mod_m.group(2).replace(".md", ".html")
            if mod_m
            else f"modules/{mod_name}.html"
        )
        ev_m = _EVIDENCE_RE.search(chunk)
        hyp_m = _HYPOTH_RE.search(chunk)
        items.append(
            {
                "code": code,
                "question": question,
                "module": mod_name,
                "module_href": mod_href,
                "evidence": ev_m.group(1).strip() if ev_m else chunk,
                "hypotheses": hyp_m.group(1).strip() if hyp_m else "",
            }
        )
    return items


def parse_v2_index_doc(markdown_text: str) -> dict[str, str]:
    """Extract Pitch, Movements, Dramatis Personae, and triage footnote from ``index.md``."""
    sections = _split_h2_sections(markdown_text)
    drill = sections.get("Drill-Down Field Guides", "")
    triage_note = ""
    for ln in drill.splitlines():
        if "Triage skipped" in ln:
            triage_note = ln.lstrip("- *").rstrip("*").strip()
    return {
        "pitch": sections.get("Pitch vs. HEAD Reality", ""),
        "movements": sections.get("Movements / Acts", ""),
        "dramatis": sections.get("Dramatis Personae", ""),
        "triage_note": triage_note,
    }


def _v2_stylesheet() -> str:
    p = PALETTE
    return f"""
    :root {{
      --ink: {p["ink"]};
      --ink-dim: {p["ink_dim"]};
      --rule: {p["rule"]};
      --rule-dim: {p["rule_dim"]};
      --paper: {p["paper"]};
      --paper-alt: {p["paper_alt"]};
      --accent: {p["accent"]};
      --lane: {p["lane"]};
      --moss: #4d612c;
      --bistre: {p["lossy"]};
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      padding: 2.25rem 1.5rem 4.5rem;
      background: var(--paper);
      color: var(--ink);
      font-family: "Iowan Old Style", "Palatino Linotype", Palatino, "Book Antiqua", Georgia, serif;
      font-size: 18px;
      line-height: 1.58;
    }}
    .sheet {{ max-width: 1060px; margin: 0 auto; }}
    a {{ color: var(--accent); text-decoration-thickness: 1px; text-underline-offset: 3px; }}
    a:hover {{ color: var(--ink); }}
    code {{
      font-family: "SFMono-Regular", Menlo, Monaco, Consolas, monospace;
      font-size: 0.84em;
      background: var(--paper-alt);
      padding: 0.08em 0.34em;
      border-radius: 2px;
      border: 1px solid var(--rule-dim);
    }}
    .masthead {{ text-align: center; padding-bottom: 1.1rem; border-bottom: 4px double var(--ink); margin-bottom: 1.6rem; }}
    .dateline {{ font-variant: small-caps; letter-spacing: 0.14em; color: var(--ink-dim); font-size: 0.86rem; }}
    .masthead h1 {{ font-size: 2.75rem; margin: 0.2rem 0 0.35rem; font-weight: 700; letter-spacing: -0.01em; }}
    .vitals {{
      display: flex; flex-wrap: wrap; justify-content: center; gap: 0.6rem 1.4rem;
      font-variant: small-caps; letter-spacing: 0.06em; color: var(--ink-dim); font-size: 0.92rem;
      border-top: 1px solid var(--rule); padding-top: 0.55rem; margin-top: 0.65rem;
    }}
    .vitals strong {{ color: var(--ink); font-variant: normal; }}
    .breadcrumb {{
      display: flex; flex-wrap: wrap; gap: 0.75rem 1.25rem; align-items: center;
      font-variant: small-caps; letter-spacing: 0.07em; font-size: 0.92rem;
      padding-bottom: 0.75rem; margin-bottom: 1.4rem; border-bottom: 3px double var(--ink);
    }}
    .chapter {{
      margin: 2.2rem 0 1rem;
      display: flex; align-items: baseline; gap: 0.75rem;
      border-bottom: 1px solid var(--ink); padding-bottom: 0.25rem;
    }}
    .chapter .roman {{ font-variant: small-caps; color: var(--accent); font-weight: 700; letter-spacing: 0.1em; }}
    .chapter h2 {{ margin: 0; font-size: 1.38rem; font-variant: small-caps; letter-spacing: 0.05em; }}
    .chapter .sub {{ margin-left: auto; font-size: 0.86rem; font-style: italic; color: var(--ink-dim); }}
    .lede-grid {{ display: grid; grid-template-columns: 1.15fr 1fr; gap: 1.75rem; align-items: start; }}
    @media (max-width: 820px) {{ .lede-grid {{ grid-template-columns: 1fr; }} }}
    .dropcap p:first-of-type::first-letter {{
      float: left; font-size: 3.3rem; line-height: 0.84; padding: 0.08rem 0.45rem 0 0;
      color: var(--accent); font-weight: 700;
    }}
    .acts-box {{ background: var(--paper-alt); border: 1px solid var(--rule); padding: 0.9rem 1.15rem; }}
    .acts-box h3 {{ margin: 0 0 0.45rem; font-size: 0.95rem; font-variant: small-caps; letter-spacing: 0.08em; color: var(--ink-dim); }}
    .acts-box ul {{ margin: 0; padding-left: 1.15rem; font-size: 0.95rem; }}
    .acts-box li {{ margin-bottom: 0.45rem; }}
    .card-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 1rem; }}
    .card {{
      background: var(--paper-alt);
      border: 1px solid var(--rule);
      padding: 0.95rem 1.15rem;
      position: relative;
    }}
    .card-F {{ border-left: 4px solid var(--lane); }}
    .card-R {{ border-left: 4px solid var(--accent); background: #f1dfcf; }}
    .card-G {{ border-left: 4px dashed var(--bistre); }}
    .card-M {{ border-left: 4px solid var(--accent); }}
    .card-head {{ display: flex; align-items: baseline; gap: 0.55rem; margin-bottom: 0.4rem; }}
    .stamp {{
      font-family: "SFMono-Regular", Menlo, Consolas, monospace;
      font-size: 0.76rem; font-weight: 700; letter-spacing: 0.05em;
      padding: 0.1rem 0.42rem; color: var(--paper); background: var(--ink);
      flex-shrink: 0;
    }}
    .card-F .stamp {{ background: var(--lane); }}
    .card-R .stamp, .card-M .stamp {{ background: var(--accent); }}
    .card-G .stamp {{ background: var(--bistre); }}
    .card-title {{ font-weight: 700; font-size: 1.03rem; line-height: 1.32; }}
    .card-mod-link {{ margin-left: auto; font-size: 0.85rem; white-space: nowrap; flex-shrink: 0; }}
    .card-body p {{ margin: 0.35rem 0 0; font-size: 0.95rem; }}
    .module-card {{
      background: var(--paper-alt); border: 1px solid var(--ink); padding: 1.1rem 1.3rem;
      display: flex; flex-direction: column; gap: 0.55rem;
    }}
    .module-card h3 {{ margin: 0; font-size: 1.25rem; }}
    .pill-row {{ display: flex; flex-wrap: wrap; gap: 0.45rem; font-size: 0.82rem; font-variant: small-caps; letter-spacing: 0.05em; }}
    .pill {{ padding: 0.12rem 0.5rem; border: 1px solid var(--rule); background: var(--paper); }}
    .pill-F {{ border-color: var(--lane); color: var(--lane); }}
    .pill-R {{ border-color: var(--accent); color: var(--accent); font-weight: 700; }}
    .pill-G {{ border-color: var(--bistre); color: var(--ink-dim); }}
    .pill-M {{ border-color: var(--accent); background: #f1dfcf; color: var(--accent); }}
    .svg-frame {{ overflow-x: auto; margin: 0.75rem 0 1.25rem; border: 1px solid var(--rule-dim); background: var(--paper); padding: 0.4rem; }}
    .svg-frame svg {{ display: block; max-width: 100%; height: auto; margin: 0 auto; }}
    .inquiry-split {{ display: grid; grid-template-columns: 1fr 1fr; gap: 0.9rem; margin-top: 0.55rem; }}
    @media (max-width: 720px) {{ .inquiry-split {{ grid-template-columns: 1fr; }} }}
    .inquiry-pane {{ background: var(--paper); border: 1px solid var(--rule-dim); padding: 0.65rem 0.85rem; font-size: 0.93rem; }}
    .inquiry-label {{ font-variant: small-caps; letter-spacing: 0.08em; font-size: 0.78rem; color: var(--ink-dim); font-weight: 700; margin-bottom: 0.2rem; }}
    .colophon {{ margin-top: 2.5rem; padding-top: 0.85rem; border-top: 3px double var(--rule); font-size: 0.86rem; color: var(--ink-dim); font-style: italic; }}
    .swimlane-tail {{ margin-top: 0.5rem; font-size: 0.9rem; }}
    """


def _page_shell(title: str, body_html: str) -> str:
    return (
        "<!doctype html>\n"
        '<html lang="en">\n<head>\n'
        '  <meta charset="utf-8">\n'
        '  <meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"  <title>{_esc(title)}</title>\n"
        f"  <style>{_v2_stylesheet()}</style>\n"
        "</head>\n<body>\n"
        f'  <main class="sheet">\n{body_html}\n  </main>\n'
        "</body>\n</html>\n"
    )


def _render_card_html(card: dict[str, str], link_backend: LinkBackend) -> str:
    kind = card["kind"]
    code = _esc(card["code"])
    title_html = _md_to_html(card["title"], link_backend)
    if title_html.startswith("<p>") and title_html.endswith("</p>"):
        title_html = title_html[3:-4]
    body_html = _md_to_html(card["body"], link_backend) if card["body"] else ""
    return (
        f'<article class="card card-{kind}" id="{code}">'
        f'<div class="card-head"><span class="stamp">{code}</span>'
        f'<div class="card-title">{title_html}</div></div>'
        f'<div class="card-body">{body_html}</div>'
        f"</article>"
    )


def _render_module_page_html(
    project: str,
    slug: str,
    parsed: dict,
    all_modules: list[tuple[str, str]],
    mystery_count: int,
    link_backend: LinkBackend,
    *,
    is_file_dive: bool = False,
    parent_slug: str | None = None,
) -> str:
    nav_parts = ['<a href="../index.html">&larr;&nbsp;Broadsheet</a>']
    if is_file_dive and parent_slug:
        parent_name = dict(all_modules).get(parent_slug, parent_slug)
        nav_parts.append(
            f'<a href="../modules/{_esc(parent_slug)}.html">Module <code>{_esc(parent_name)}</code></a>'
        )
    else:
        for other_slug, other_name in all_modules:
            if other_slug == slug:
                nav_parts.append(
                    f"<strong>Module <code>{_esc(other_name)}</code></strong>"
                )
            else:
                nav_parts.append(
                    f'<a href="{_esc(other_slug)}.html">Module <code>{_esc(other_name)}</code></a>'
                )
    nav_parts.append(
        f'<a href="../mysteries.html">Unsolved Mysteries ({mystery_count})</a>'
    )

    fences = [c for c in parsed["cards"] if c["kind"] == "F"]
    hazards = [c for c in parsed["cards"] if c["kind"] in {"R", "G", "M"}]

    parts = [
        f'<nav class="breadcrumb">{"<span>·</span>".join(nav_parts)}</nav>',
        f"<header><h1>{'Deep Dive' if is_file_dive else 'Module Field Guide'}: <code>{_esc(parsed['module'])}</code></h1></header>",
    ]
    if parsed["role"]:
        role_html = _md_to_html(parsed["role"], link_backend)
        parts.append(
            f'<section class="{_dropcap_cls(role_html)}">{role_html}</section>'
        )

    if fences:
        cards_html = "\n".join(_render_card_html(c, link_backend) for c in fences)
        parts.append(
            '<div class="chapter"><span class="roman">I.</span>'
            "<h2>Chesterton's Fences</h2>"
            '<span class="sub">Load-bearing guards paid for by past friction</span></div>'
            f'<section class="card-grid">{cards_html}</section>'
        )

    if hazards:
        cards_html = "\n".join(_render_card_html(c, link_backend) for c in hazards)
        parts.append(
            '<div class="chapter"><span class="roman">II.</span>'
            "<h2>Broken Seams &amp; Graveyard</h2>"
            '<span class="sub">Oxide red = active regression · Dashed bistre = retired approach</span></div>'
            f'<section class="card-grid">{cards_html}</section>'
        )

    if parsed["couplings"]:
        parts.append(
            '<div class="chapter"><span class="roman">III.</span>'
            "<h2>Couplings &amp; Aged Admissions</h2></div>"
            f"<section>{_md_to_html(parsed['couplings'], link_backend)}</section>"
        )

    if parsed["open_mysteries"]:
        parts.append(
            '<div class="chapter"><span class="roman">IV.</span>'
            "<h2>Open Mysteries in This Module</h2></div>"
            f"<section>{_md_to_html(parsed['open_mysteries'], link_backend)}</section>"
        )

    if parsed["on_demand"]:
        parts.append(
            '<div class="chapter"><span class="roman">V.</span>'
            "<h2>On-Demand File &amp; Symbol Dossiers</h2></div>"
            f"<section>{_md_to_html(parsed['on_demand'], link_backend)}</section>"
        )

    return _page_shell(
        f"Antiquarian — {project} · {parsed['module']}", "\n".join(parts)
    )


def _render_mysteries_page_html(
    project: str,
    mysteries: list[dict[str, str]],
    all_modules: list[tuple[str, str]],
    link_backend: LinkBackend,
) -> str:
    nav = ['<a href="index.html">&larr;&nbsp;Broadsheet</a>'] + [
        f'<a href="modules/{_esc(slug)}.html">Module <code>{_esc(name)}</code></a>'
        for slug, name in all_modules
    ]
    parts = [
        f'<nav class="breadcrumb">{"<span>·</span>".join(nav)}</nav>',
        f"<header><h1>Unsolved Mysteries — <code>{_esc(project)}</code></h1>"
        "<p>Concrete <code>HEAD</code> or diff anomalies whose <em>What</em> survives in git, "
        "paired with competing <em>Why</em> hypotheses. Record answers under "
        "<code>## M&lt;n&gt;</code> in <code>.antiquarian/answers.md</code> and re-run "
        "<code>antiquarian survey</code> to promote them into Chesterton's Fences.</p></header>",
    ]
    if not mysteries:
        parts.append("<p><em>No open mysteries flagged in the current record.</em></p>")
    else:
        for m in mysteries:
            code = _esc(m["code"])
            q_html = _md_to_html(m["question"], link_backend)
            if q_html.startswith("<p>") and q_html.endswith("</p>"):
                q_html = q_html[3:-4]
            ev_html = _md_to_html(m["evidence"], link_backend)
            hyp_html = (
                _md_to_html(m["hypotheses"], link_backend)
                if m["hypotheses"]
                else "<p>—</p>"
            )
            parts.append(
                f'<article class="card card-M" id="{code}" style="margin-bottom:1.15rem;">'
                f'<div class="card-head"><span class="stamp">{code}</span>'
                f'<div class="card-title">{q_html}</div>'
                f'<a class="card-mod-link" href="{_esc(m["module_href"])}">'
                f"Module <code>{_esc(m['module'])}</code>&nbsp;&rarr;</a></div>"
                f'<div class="inquiry-split">'
                f'<div class="inquiry-pane"><div class="inquiry-label">Surviving Evidence</div>{ev_html}</div>'
                f'<div class="inquiry-pane"><div class="inquiry-label">Competing Hypotheses</div>{hyp_html}</div>'
                f"</div></article>"
            )
    return _page_shell(
        f"Antiquarian — {project} · Unsolved Mysteries", "\n".join(parts)
    )


def _render_v2_index_html(
    data: dict,
    index_sections: dict[str, str],
    parsed_modules: list[tuple[str, dict]],
    mysteries: list[dict[str, str]],
    on_demand_files: list[tuple[str, str]],
    link_backend: LinkBackend,
) -> str:
    project = data["project"]
    timeline = data["timeline"]
    masthead_commits = [
        c for lane in data.get("swimlane", {}).get("lanes", []) for c in lane["commits"]
    ]
    masthead_svg = render_timeline_masthead(
        timeline, commits=masthead_commits, arc_lookup={}, acts=data.get("acts", [])
    )
    acts_svg = render_acts_atom(data.get("acts", []), timeline)
    swimlane_svg = render_swimlane(
        data["swimlane"], timeline, data["file_lifespans"], arc_lookup={}
    )
    active_todos = [t for t in data["todos"] if not _has_vendor_segment(t["file_path"])]
    todo_svg = render_todo_strip(active_todos, timeline)

    span_label = ""
    if timeline.get("full_span"):
        s = _iso_to_dt(timeline["full_span"]["start"]).strftime("%b %Y")
        e = _iso_to_dt(timeline["full_span"]["end"]).strftime("%b %Y")
        span_label = f"<span>Lifespan <strong>{_esc(s)} – {_esc(e)}</strong></span>"

    parts = [
        '<header class="masthead">',
        masthead_svg,
        '<div class="dateline">antiquarian &middot; codebase archaeology &middot; field notes</div>',
        f"<h1>{_esc(project)}</h1>",
        '<div class="vitals">',
        f"<span>Commits <strong>{len(data['commits'])}</strong></span>",
        f"<span>Active Modules <strong>{len(parsed_modules)}</strong></span>",
        f'<span><a href="mysteries.html">Open Mysteries <strong>{len(mysteries)}</strong></a></span>',
        span_label,
        "</div></header>",
        '<div class="chapter"><span class="roman">I.</span><h2>Pitch vs. HEAD Reality</h2>'
        '<span class="sub">The History of What</span></div>',
        '<section class="lede-grid">',
        f'<div class="{_dropcap_cls(_md_to_html(index_sections["pitch"], link_backend))}">'
        f"{_md_to_html(index_sections['pitch'], link_backend)}</div>",
        f'<aside class="acts-box"><h3>Movements in the Record</h3>{_md_to_html(index_sections["movements"], link_backend)}</aside>',
        "</section>",
    ]

    if mysteries:
        m_cards = []
        for m in mysteries[:4]:
            code = _esc(m["code"])
            q_html = _md_to_html(m["question"], link_backend)
            if q_html.startswith("<p>") and q_html.endswith("</p>"):
                q_html = q_html[3:-4]
            m_cards.append(
                f'<article class="card card-M">'
                f'<div class="card-head"><span class="stamp">{code}</span>'
                f'<div class="card-title"><a href="mysteries.html#{code}">{q_html}</a></div></div>'
                f'<div class="card-body"><p><a href="mysteries.html#{code}">Inspect evidence &amp; hypotheses&nbsp;&rarr;</a></p></div>'
                f"</article>"
            )
        parts.append(
            '<div class="chapter"><span class="roman">II.</span>'
            "<h2>Open Inquiries in the Record</h2>"
            f'<span class="sub"><a href="mysteries.html">All {len(mysteries)} unsolved mysteries &rarr;</a></span></div>'
            f'<section class="card-grid">{"".join(m_cards)}</section>'
        )

    mod_cards = []
    for slug, pmod in parsed_modules:
        n_f = sum(1 for c in pmod["cards"] if c["kind"] == "F")
        n_r = sum(1 for c in pmod["cards"] if c["kind"] == "R")
        n_g = sum(1 for c in pmod["cards"] if c["kind"] == "G")
        n_m = sum(1 for m in mysteries if m["module"] == pmod["module"])
        pills = [f'<span class="pill pill-F">{n_f} Fences</span>']
        if n_r:
            pills.append(f'<span class="pill pill-R">{n_r} Regression(s)</span>')
        if n_g:
            pills.append(f'<span class="pill pill-G">{n_g} Graveyard</span>')
        if n_m:
            pills.append(f'<span class="pill pill-M">{n_m} Mysteries</span>')
        role_html = _md_to_html(pmod["role"], link_backend)
        mod_cards.append(
            f'<article class="module-card">'
            f'<h3><a href="modules/{_esc(slug)}.html">Module '
            f'<span style="white-space:nowrap"><code>{_esc(pmod["module"])}</code>&nbsp;&rarr;</span></a></h3>'
            f'<div class="pill-row">{"".join(pills)}</div>'
            f"<div>{role_html}</div>"
            f"</article>"
        )
    parts.append(
        '<div class="chapter"><span class="roman">III.</span>'
        "<h2>Module Why Field Guides</h2>"
        '<span class="sub">Drill down into Chesterton\'s Fences, Regressions &amp; Graveyard</span></div>'
        f'<section class="card-grid">{"".join(mod_cards)}</section>'
    )

    if on_demand_files:
        links = " &middot; ".join(
            f'<a href="files/{_esc(html_name)}"><code>{_esc(label)}</code></a>'
            for html_name, label in on_demand_files
        )
        parts.append(f"<p><strong>On-Demand Deep Dives:</strong> {links}</p>")

    parts.append(
        '<div class="chapter"><span class="roman">IV.</span>'
        "<h2>The Shared Time Spine</h2>"
        '<span class="sub">True calendar scale · Hatched intervals mark dormancy</span></div>'
        f'<div class="svg-frame">{acts_svg}</div>'
        f'<div class="svg-frame">{swimlane_svg}</div>'
    )

    parts.append(
        '<div class="chapter"><span class="roman">V.</span>'
        "<h2>Dramatis Personae &amp; Marginalia</h2></div>"
        f"<section>{_md_to_html(index_sections['dramatis'], link_backend)}</section>"
        f'<div class="svg-frame">{todo_svg}</div>'
    )

    triage_note = (
        _esc(index_sections["triage_note"]) if index_sections["triage_note"] else ""
    )
    parts.append(
        f'<footer class="colophon">Antiquarian v2 progressive broadsheet. {triage_note}</footer>'
    )
    return _page_shell(f"Antiquarian — {project} Broadsheet", "\n".join(parts))


def render_v2_broadsheet_site(repo_path: Path, data: dict, output_path: Path) -> Path:
    """Render ``index.html``, ``modules/*.html``, ``mysteries.html``, and ``files/*.html``."""
    ant_dir = repo_path / ".antiquarian"
    output_dir = output_path.parent
    output_dir.mkdir(parents=True, exist_ok=True)
    link_backend = detect_link_backend(repo_path)

    index_md = (ant_dir / "index.md").read_text(encoding="utf-8")
    index_sections = parse_v2_index_doc(index_md)

    mysteries_md_path = ant_dir / "mysteries.md"
    mysteries = (
        parse_v2_mysteries_doc(mysteries_md_path.read_text(encoding="utf-8"))
        if mysteries_md_path.is_file()
        else []
    )

    modules_in = ant_dir / "modules"
    mod_files = sorted(modules_in.glob("*.md")) if modules_in.is_dir() else []
    parsed_modules: list[tuple[str, dict]] = []
    for mf in mod_files:
        slug = mf.stem
        raw_mod_md = mf.read_text(encoding="utf-8")
        m_h1 = _MODULE_H1_RE.search(raw_mod_md)
        mod_name = m_h1.group(1).strip() if m_h1 else slug.replace("__", "/")
        parsed_modules.append((slug, parse_v2_module_doc(mod_name, raw_mod_md)))

    all_mod_nav = [(slug, pmod["module"]) for slug, pmod in parsed_modules]
    modules_out = output_dir / "modules"
    modules_out.mkdir(parents=True, exist_ok=True)
    for slug, pmod in parsed_modules:
        html_str = _render_module_page_html(
            data["project"],
            slug,
            pmod,
            all_mod_nav,
            len(mysteries),
            link_backend,
        )
        (modules_out / f"{slug}.html").write_text(html_str, encoding="utf-8")

    (output_dir / "mysteries.html").write_text(
        _render_mysteries_page_html(
            data["project"], mysteries, all_mod_nav, link_backend
        ),
        encoding="utf-8",
    )

    files_in = ant_dir / "files"
    on_demand_list: list[tuple[str, str]] = []
    if files_in.is_dir():
        files_out = output_dir / "files"
        files_out.mkdir(parents=True, exist_ok=True)
        default_parent = all_mod_nav[0][0] if len(all_mod_nav) == 1 else None
        for ff in sorted(files_in.glob("*.md")):
            html_name = f"{ff.stem}.html"
            raw_file_md = ff.read_text(encoding="utf-8")
            h1_m = _DEEP_DIVE_H1_RE.search(raw_file_md)
            label = h1_m.group(1).strip() if h1_m else ff.stem.replace("__", "/")
            p_m = _PARENT_MOD_LINK_RE.search(raw_file_md)
            resolved_parent = p_m.group(1).strip() if p_m else default_parent
            pfile = parse_v2_module_doc(label, raw_file_md)
            page_html = _render_module_page_html(
                data["project"],
                ff.stem,
                pfile,
                all_mod_nav,
                len(mysteries),
                link_backend,
                is_file_dive=True,
                parent_slug=resolved_parent,
            )
            (files_out / html_name).write_text(page_html, encoding="utf-8")
            on_demand_list.append((html_name, label))

    output_path.write_text(
        _render_v2_index_html(
            data,
            index_sections,
            parsed_modules,
            mysteries,
            on_demand_list,
            link_backend,
        ),
        encoding="utf-8",
    )
    return output_path
