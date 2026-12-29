from __future__ import annotations

import html
import math
import os
import secrets
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from ebooklib import epub

from brief.config import BriefConfig
from brief.fetch import ArticleItem, SurfSpotReport, WeatherReport
from brief.organize import OrganizedSection

BRIEF_CSS = """
body {
  font-family: Georgia, "Times New Roman", serif;
  line-height: 1.38;
  margin: 0.5em 0.35em;
  overflow-wrap: break-word;
}
h1, h2, h3, .meta, .kicker, .nameplate, .section-head {
  page-break-after: avoid;
}
h1, h2, h3 {
  text-align: left;
  line-height: 1.12;
  margin: 0 0 0.3em;
  hyphens: none;
}
h1 { font-size: 1.65em; }
h2 { font-size: 1.27em; margin-top: 1em; }
h3 { font-size: 1.1em; margin-top: 0.9em; }
p { margin: 0 0 0.6em; }
.nameplate, .section-head {
  border-top: 0.3em double currentColor;
  border-bottom: 0.12em solid currentColor;
  padding: 0.45em 0;
  text-align: center;
}
.nameplate h1, .section-head h1 {
  text-align: center;
  margin: 0;
  letter-spacing: -0.035em;
}
.nameplate h1 { font-size: 2.55em; line-height: 1.05; }
.kicker, .meta {
  font-family: sans-serif;
  font-size: 0.78em;
  text-transform: uppercase;
  text-align: left;
  letter-spacing: 0.055em;
  font-weight: bold;
  line-height: 1.35;
  margin: 0 0 0.5em;
}
.nameplate .kicker, .section-head .kicker, .edition {
  text-align: center;
  letter-spacing: 0.16em;
}
.nameplate .kicker { margin: 0.45em 0 0; }
.edition {
  margin: 0;
  border-top: 0.32em double currentColor;
  padding: 0.55em 0 0.3em;
}
.dateline, .section-stats {
  font-size: 0.83em;
  margin: 0;
  padding: 0.32em 0;
  border-bottom: 1px solid currentColor;
  text-align: center;
}
.section-stats { margin-bottom: 1em; page-break-after: avoid; }
.report { padding: 0.7em 0; }
.report + .report { border-top: 1px solid currentColor; }
.report p { margin: 0; text-align: left; }
.temperature { font-size: 1.8em; font-weight: bold; line-height: 1.1; }
.conditions { font-size: 1.12em; font-style: italic; }
.report .forecast { margin-top: 0.35em; font-size: 0.92em; }
.details { font-size: 0.88em; }
.digest-item, .link-list li {
  padding: 0.8em 0;
  border-top: 1px solid currentColor;
}
.lead { padding-top: 0; border: none; }
.digest-item h2 { margin: 0 0 0.28em; }
.lead h2 { font-size: 1.58em; }
.digest-item h2 a, .contents a { color: inherit; text-decoration: none; }
.story, .article p {
  text-align: justify;
  orphans: 2;
  widows: 2;
}
.story { margin: 0; }
.dropcap, .article > p:first-child:first-letter {
  float: left;
  font-size: 3.1em;
  line-height: 0.85;
  margin: 0.03em 0.06em 0 0;
  font-weight: bold;
}
.article-title { margin-top: 0.6em; }
.link-list { list-style: none; padding: 0; }
.link-title {
  font-weight: bold;
  display: block;
}
.continued, .source-footer {
  font-family: sans-serif;
  font-size: 0.8em;
  margin-top: 1.4em;
  padding-top: 0.6em;
  border-top: 1px solid currentColor;
}
blockquote {
  margin: 0.8em 0 0.8em 1em;
  padding-left: 0.8em;
  border-left: 2px solid currentColor;
}
pre, code {
  font-family: monospace;
  font-size: 0.88em;
}
ul, ol {
  padding-left: 1.3em;
}
li {
  margin-bottom: 0.35em;
}
.chart-wrap {
  margin: 0.9em 0;
  text-align: center;
}
.chart-wrap img {
  max-width: 100%;
  height: auto;
}
.surf-table, .contents {
  width: 100%;
  border-collapse: collapse;
  font-size: 0.9em;
}
th, td {
  text-align: left;
  vertical-align: top;
  padding: 0.15em 0.2em 0.15em 0;
}
tr { page-break-inside: avoid; }
.surf-table th { border-bottom: 1px solid currentColor; }
.end { text-align: right; padding-right: 0; }
.contents td { border-bottom: 1px dotted currentColor; }
.contents .end { white-space: nowrap; }
"""


def _estimate_minutes(word_count: int) -> int:
    return max(1, math.ceil(word_count / 220))


def _format_local_time(dt: datetime, tz_name: str) -> str:
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = ZoneInfo("UTC")
    return dt.astimezone(tz).strftime("%H:%M")


def _wrap_xhtml(title: str, body_html: str) -> str:
    escaped_title = html.escape(title, quote=False)
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<!DOCTYPE html>\n'
        '<html xmlns="http://www.w3.org/1999/xhtml" lang="en">\n'
        "<head>\n"
        f"<title>{escaped_title}</title>\n"
        '<link rel="stylesheet" type="text/css" href="style/brief.css"/>\n'
        "</head>\n"
        "<body>\n"
        f"{body_html}\n"
        "</body>\n"
        "</html>\n"
    )


def _render_front_page(
    brief_cfg: BriefConfig,
    issue_number: int,
    local_now: datetime,
    weather: WeatherReport | None,
    surf: list[SurfSpotReport],
    sections: list[OrganizedSection],
    section_hrefs: dict[str, str],
) -> str:
    total_words = sum(s.word_count for s in sections)
    total_items = sum(len(s.items) for s in sections)
    date_label = local_now.strftime("%A, %d %B %Y")

    parts = [
        '<div class="nameplate">'
        f"<h1>{html.escape(brief_cfg.title)}</h1>"
        '<p class="kicker">Australian Morning Edition</p></div>',
        f'<p class="dateline">{date_label} · No. {issue_number} · '
        f"{_estimate_minutes(total_words)} min</p>",
    ]

    if weather is not None:
        stats = []
        temperature = ""
        if weather.temp_max_c is not None:
            temperature = f'<span class="temperature">{weather.temp_max_c:.0f}°C</span> · '
        if weather.temp_min_c is not None:
            stats.append(f"Low {weather.temp_min_c:.0f}°C")
        if weather.precipitation_prob is not None:
            stats.append(f"Rain {weather.precipitation_prob}%")
        if weather.uv_summary:
            stats.append(html.escape(weather.uv_summary))

        heading = f"Weather &#8212; {html.escape(weather.location_name)}"
        if weather.source_label:
            heading += f" ({html.escape(weather.source_label)})"
        parts.append(
            '<div class="report">'
            f'<h2 class="kicker">{heading}</h2>'
            f'<p>{temperature}<span class="conditions">{html.escape(weather.condition)}</span></p>'
        )
        if stats:
            parts.append(f'<p class="details">{" · ".join(stats)}</p>')
        if weather.extended_text:
            parts.append(f'<p class="forecast">{html.escape(weather.extended_text)}</p>')
        parts.append("</div>")

    if surf:
        rows = []
        for s in surf:
            wave = f"{s.wave_height_m:.1f}m" if s.wave_height_m is not None else "-"
            period = f"{s.wave_period_s:.0f}s" if s.wave_period_s is not None else "-"
            swell_dir = s.wave_dir or "-"
            wind = (
                f"{s.wind_kn:.0f} kt {s.wind_dir}".strip()
                if s.wind_kn is not None
                else "-"
            )
            rows.append(
                "<tr>"
                f"<td>{html.escape(s.name)}</td>"
                f"<td>{wave} · {period} {swell_dir}</td>"
                f'<td class="end">{html.escape(wind)}</td>'
                "</tr>"
            )
        parts.append(
            '<div class="report">'
            f'<h2 class="kicker">{html.escape(brief_cfg.surf.title)} (Open-Meteo)</h2>'
            '<table class="surf-table">'
            '<thead><tr><th>Beach</th><th>Waves</th><th class="end">Wind</th></tr></thead>'
            f"<tbody>{''.join(rows)}</tbody>"
            "</table>"
            "</div>"
        )

    parts.append(f'<h2 class="kicker edition">In this edition · {total_items} stories</h2>')
    parts.append('<table class="contents"><tbody>')
    for sec in sections:
        mins = _estimate_minutes(sec.word_count)
        href = html.escape(section_hrefs[sec.config.id], quote=True)
        parts.append(
            f'<tr><td><a href="{href}">{html.escape(sec.config.title)}</a></td>'
            f'<td class="end">{mins} min</td></tr>'
        )
    parts.append("</tbody></table>")
    return "\n".join(parts)


def _section_head(title: str, publication: str) -> str:
    return (
        '<div class="section-head">'
        f'<p class="kicker">{html.escape(publication)}</p>'
        f"<h1>{html.escape(title)}</h1></div>"
    )


def _render_lead_section(sec: OrganizedSection, cfg: BriefConfig) -> str:
    count = len(sec.items)
    noun = "story" if count == 1 else "stories"
    parts = [
        _section_head(sec.config.title, cfg.title),
        f'<p class="section-stats">{count} {noun} · {_estimate_minutes(sec.word_count)} min</p>',
    ]
    for index, item in enumerate(sec.items):
        time_str = _format_local_time(item.published, cfg.timezone)
        meta_bits = [html.escape(item.source), time_str]
        if item.also_covered_by:
            also = ", ".join(html.escape(s) for s in item.also_covered_by)
            meta_bits.append(f"Also: {also}")
        meta_line = " &#183; ".join(meta_bits)

        text = item.summary_text
        initial = ""
        if index == 0:
            words = text.lstrip("“‘«\"' ")
            if words and words[0].isalpha():
                letter = text[:len(text) - len(words)].rstrip() + words[0]
                initial = f'<span class="dropcap">{html.escape(letter)}</span>'
                text = words[1:]
        summary = initial + html.escape(text)
        summary_html = f'<p class="story">{summary}</p>' if summary else ""
        style = "digest-item lead" if index == 0 else "digest-item"
        parts.append(
            f'<div class="{style}">'
            f'<h2><a href="{html.escape(item.url, quote=True)}">{html.escape(item.title)}</a></h2>'
            f'<p class="meta">{meta_line}</p>'
            f"{summary_html}"
            "</div>"
        )
    return "\n".join(parts)


def _render_links_section(sec: OrganizedSection, publication: str) -> str:
    parts = [_section_head(sec.config.title, publication), '<ul class="link-list">']
    for item in sec.items:
        meta_bits = [html.escape(item.source)]
        if item.domain:
            meta_bits.append(html.escape(item.domain))
        if item.score is not None:
            meta_bits.append(f"{item.score} pts")
        if item.comments_count is not None:
            meta_bits.append(f"{item.comments_count} comments")
        meta_line = " &#183; ".join(meta_bits)

        parts.append(
            "<li>"
            f'<span class="link-title"><a href="{html.escape(item.url, quote=True)}">'
            f"{html.escape(item.title)}</a></span>"
            f'<span class="meta">{meta_line}</span>'
            "</li>"
        )
    parts.append("</ul>")
    return "\n".join(parts)


def _render_full_article(item: ArticleItem, section_title: str, cfg: BriefConfig) -> str:
    date_str = item.published.strftime("%Y-%m-%d")
    time_str = _format_local_time(item.published, cfg.timezone)
    meta_bits = [html.escape(item.source)]
    if item.author:
        meta_bits.append(html.escape(item.author))
    meta_bits.append(f"{date_str} {time_str}")
    meta_bits.append(f"~{_estimate_minutes(item.word_count)} min")

    body = item.body_xhtml or f"<p>{html.escape(item.summary_text)}</p>"
    return (
        f"{_section_head(section_title, cfg.title)}"
        f'<h2 class="article-title">{html.escape(item.title)}</h2>'
        f'<p class="meta">{" &#183; ".join(meta_bits)}</p>'
        f'<div class="article">{body}</div>'
        f'<p class="source-footer">Source: '
        f'<a href="{html.escape(item.url, quote=True)}">{html.escape(item.url)}</a></p>'
    )


def build_epub(
    *,
    brief_cfg: BriefConfig,
    issue_number: int,
    now_utc: datetime,
    weather: WeatherReport | None,
    surf: list[SurfSpotReport],
    sections: list[OrganizedSection],
    output_path: Path,
) -> Path:
    try:
        tz = ZoneInfo(brief_cfg.timezone)
    except Exception:
        tz = ZoneInfo("UTC")
    local_now = now_utc.astimezone(tz)
    iso_date = local_now.strftime("%Y-%m-%d")
    book_title = f"{brief_cfg.title} {iso_date}"

    book = epub.EpubBook()
    book.set_identifier(f"kindle-brief-{iso_date}-issue-{issue_number}")
    book.set_title(book_title)
    book.set_language("en")
    book.add_author(brief_cfg.title)

    css_item = epub.EpubItem(
        uid="style_brief",
        file_name="style/brief.css",
        media_type="text/css",
        content=BRIEF_CSS.encode("utf-8"),
    )
    book.add_item(css_item)

    spine: list[object] = []
    toc: list[object] = []
    content_chapters: list[epub.EpubHtml] = []
    section_hrefs: dict[str, str] = {}
    added_images: set[str] = set()
    chapter_idx = 1
    for sec in sections:
        if sec.config.mode in ("lead", "links"):
            file_name = f"{chapter_idx:02d}_{sec.config.id}.xhtml"
            chapter_idx += 1
            body_html = (
                _render_lead_section(sec, brief_cfg)
                if sec.config.mode == "lead"
                else _render_links_section(sec, brief_cfg.title)
            )
            chap = epub.EpubHtml(
                title=sec.config.title,
                file_name=file_name,
                lang="en",
            )
            chap.content = _wrap_xhtml(sec.config.title, body_html).encode("utf-8")
            chap.add_item(css_item)
            book.add_item(chap)
            content_chapters.append(chap)
            toc.append(chap)
            section_hrefs[sec.config.id] = file_name
        else:
            sub_chapters: list[epub.EpubHtml] = []
            for item_idx, item in enumerate(sec.items, start=1):
                file_name = f"{chapter_idx:02d}_{sec.config.id}_{item_idx:02d}.xhtml"
                chapter_idx += 1
                chap = epub.EpubHtml(
                    title=item.title,
                    file_name=file_name,
                    lang="en",
                )
                chap.content = _wrap_xhtml(
                    item.title,
                    _render_full_article(item, sec.config.title, brief_cfg),
                ).encode("utf-8")
                chap.add_item(css_item)
                book.add_item(chap)
                content_chapters.append(chap)
                for img in item.images:
                    if img.file_name in added_images:
                        continue
                    book.add_item(
                        epub.EpubImage(
                            uid=img.file_name.replace("/", "_").replace(".", "_"),
                            file_name=img.file_name,
                            media_type=img.media_type,
                            content=img.content,
                        )
                    )
                    added_images.add(img.file_name)
                sub_chapters.append(chap)

            if sub_chapters:
                section_hrefs[sec.config.id] = sub_chapters[0].file_name
                toc.append(
                    (
                        epub.Section(sec.config.title, href=sub_chapters[0].file_name),
                        sub_chapters,
                    )
                )

    front_chapter = epub.EpubHtml(
        title="Front Page",
        file_name="00_front.xhtml",
        lang="en",
    )
    front_chapter.content = _wrap_xhtml(
        book_title,
        _render_front_page(
            brief_cfg, issue_number, local_now, weather, surf, sections, section_hrefs
        ),
    ).encode("utf-8")
    front_chapter.add_item(css_item)
    book.add_item(front_chapter)

    spine.append(front_chapter)
    spine.extend(content_chapters)
    book.toc = tuple([front_chapter, *toc])
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    book.spine = spine

    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_path.parent / f".{output_path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    try:
        epub.write_epub(str(tmp_path), book)
        os.replace(tmp_path, output_path)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise
    return output_path
