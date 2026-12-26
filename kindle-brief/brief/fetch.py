from __future__ import annotations

import calendar
import ftplib
import hashlib
import html
import re
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
from zoneinfo import ZoneInfo

import feedparser
import httpx
import trafilatura
from bs4 import BeautifulSoup, NavigableString, Tag

from brief.config import BriefConfig, FeedConfig, SectionConfig, SurfConfig, WeatherConfig

USER_AGENT = "kindle-brief/0.1 (+https://github.com/0xf3dz/kindle-suite)"
TRACKING_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "fbclid",
    "gclid",
    "ref",
    "source",
}

ALLOWED_TAGS = {
    "h1",
    "h2",
    "h3",
    "h4",
    "p",
    "ul",
    "ol",
    "li",
    "blockquote",
    "pre",
    "code",
    "strong",
    "b",
    "em",
    "i",
    "a",
    "hr",
    "br",
    "table",
    "thead",
    "tbody",
    "tr",
    "th",
    "td",
}

DROP_TAGS = {
    "script",
    "style",
    "iframe",
    "svg",
    "img",
    "picture",
    "figure",
    "figcaption",
    "video",
    "audio",
    "source",
    "form",
    "button",
    "input",
    "nav",
    "footer",
    "aside",
    "noscript",
}

WMO_CODES = {
    0: "Clear sky",
    1: "Mainly clear",
    2: "Partly cloudy",
    3: "Overcast",
    45: "Fog",
    48: "Rime fog",
    51: "Light drizzle",
    53: "Drizzle",
    55: "Dense drizzle",
    61: "Light rain",
    63: "Moderate rain",
    65: "Heavy rain",
    71: "Light snow",
    73: "Moderate snow",
    75: "Heavy snow",
    80: "Rain showers",
    81: "Moderate showers",
    82: "Heavy showers",
    95: "Thunderstorm",
}


@dataclass
class WeatherReport:
    location_name: str
    condition: str
    temp_max_c: float | None = None
    temp_min_c: float | None = None
    precipitation_prob: int | None = None
    uv_summary: str = ""
    extended_text: str = ""
    source_label: str = ""

@dataclass
class SurfSpotReport:
    name: str
    wave_height_m: float | None = None
    swell_height_m: float | None = None
    wave_period_s: float | None = None
    wave_dir: str = ""
    wind_kn: float | None = None
    wind_dir: str = ""


@dataclass
class EmbeddedImage:
    file_name: str
    media_type: str
    content: bytes
    alt: str = ""
@dataclass
class ArticleItem:
    title: str
    url: str
    canonical_url: str
    source: str
    section_id: str
    published: datetime
    author: str = ""
    summary_text: str = ""
    body_xhtml: str = ""
    word_count: int = 0
    score: int | None = None
    comments_count: int | None = None
    comments_url: str | None = None
    domain: str = ""
    also_covered_by: list[str] = field(default_factory=list)
    images: list[EmbeddedImage] = field(default_factory=list)


def normalize_url(url: str) -> str:
    url = url.strip()
    if not url:
        return ""
    parsed = urlparse(url)
    query = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in TRACKING_PARAMS
    ]
    path = parsed.path.rstrip("/") or "/"
    return urlunparse(
        (
            parsed.scheme.lower() or "https",
            parsed.netloc.lower(),
            path,
            "",
            urlencode(query),
            "",
        )
    )


def extract_domain(url: str) -> str:
    netloc = urlparse(url).netloc.lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]
    return netloc


def count_words(text: str) -> int:
    return len(re.findall(r"\b\w+\b", text))


def strip_html_to_text(raw_html: str) -> str:
    if not raw_html:
        return ""
    soup = BeautifulSoup(raw_html, "lxml")
    for tag in soup.find_all(DROP_TAGS):
        tag.decompose()
    text = soup.get_text(" ", strip=True)
    return re.sub(r"\s+", " ", text).strip()


def truncate_text_words(text: str, max_words: int) -> str:
    words = text.split()
    if len(words) <= max_words:
        return text
    clipped = " ".join(words[:max_words])
    # End cleanly on a sentence boundary when one occurs in the second half.
    match = list(re.finditer(r"[.!?](?:\s|$)", clipped))
    if match and match[-1].end() > len(clipped) * 0.55:
        return clipped[: match[-1].end()].strip()
    return clipped.rstrip(",;:-") + "..."


def _escape_attr(value: str) -> str:
    return html.escape(value, quote=True)


def _node_to_xhtml(node: Tag | NavigableString) -> str:
    if isinstance(node, NavigableString):
        text = str(node)
        if not text:
            return ""
        return html.escape(text, quote=False)

    name = (node.name or "").lower()
    if name in DROP_TAGS:
        return ""

    if name == "br":
        return "<br/>"
    if name == "hr":
        return "<hr/>"

    children_xml = "".join(_node_to_xhtml(child) for child in node.children)

    if name not in ALLOWED_TAGS:
        return children_xml

    if name == "a":
        href = (node.get("href") or "").strip()
        if href.startswith(("http://", "https://")) and children_xml.strip():
            return f'<a href="{_escape_attr(href)}">{children_xml}</a>'
        return children_xml

    # Drop empty block elements that add blank gaps on e-ink.
    if name in {"p", "h1", "h2", "h3", "h4", "li", "blockquote"} and not children_xml.strip():
        return ""

    return f"<{name}>{children_xml}</{name}>"


def sanitize_html_for_epub(
    raw_html: str,
    *,
    stop_before_heading: str | None = None,
    max_words: int = 4000,
    source_url: str = "",
) -> tuple[str, int]:
    """Convert arbitrary article/RSS HTML to strict, Kindle-safe XHTML."""
    if not raw_html:
        return "", 0

    soup = BeautifulSoup(raw_html, "lxml")
    container = soup.body or soup

    for tag in list(container.find_all(DROP_TAGS)):
        tag.decompose()

    # Optional deterministic heading cutoff (e.g., trim a long trailing section).
    if stop_before_heading:
        target = stop_before_heading.strip().lower()
        for heading in container.find_all(["h1", "h2", "h3", "h4"]):
            heading_text = heading.get_text(" ", strip=True).lower()
            if heading_text == target or target in heading_text:
                for sibling in list(heading.find_all_next()):
                    if sibling in heading.descendants:
                        continue
                    sibling.decompose()
                heading.decompose()
                break

    # Remove short newsletter sponsor callouts deterministically.
    for el in list(container.find_all(["p", "div", "section"])):
        if el.attrs is None:
            continue
        txt = el.get_text(" ", strip=True)
        if txt.lower().startswith("sponsored by ") and count_words(txt) < 80:
            el.decompose()

    # Demote h1 inside articles to h2 so the chapter title owns h1.
    for h1 in container.find_all("h1"):
        h1.name = "h2"

    # Build top-level XHTML fragments with a deterministic word budget.
    blocks: list[str] = []
    words_used = 0
    truncated = False

    def collect_blocks(parent: Tag) -> None:
        nonlocal words_used, truncated
        for child in parent.children:
            if truncated:
                return
            if isinstance(child, NavigableString):
                text = str(child).strip()
                if not text:
                    continue
                w = count_words(text)
                if words_used + w > max_words and words_used > 0:
                    truncated = True
                    return
                blocks.append(f"<p>{html.escape(text, quote=False)}</p>")
                words_used += w
                continue

            name = (child.name or "").lower()
            if name in DROP_TAGS:
                continue
            if name in {"div", "section", "article", "main", "span"}:
                collect_blocks(child)
                continue

            frag = _node_to_xhtml(child)
            if not frag.strip():
                continue
            w = count_words(BeautifulSoup(frag, "lxml").get_text(" ", strip=True))
            if words_used + w > max_words and words_used > 0:
                truncated = True
                return
            blocks.append(frag)
            words_used += w

    collect_blocks(container)

    if truncated and source_url:
        blocks.append(
            f'<p class="continued">Continued at '
            f'<a href="{_escape_attr(source_url)}">{html.escape(extract_domain(source_url))}</a>.</p>'
        )

    return "\n".join(blocks), words_used


def _parse_entry_datetime(entry: dict) -> datetime:
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        parsed = entry.get(key)
        if parsed:
            return datetime.fromtimestamp(calendar.timegm(parsed), tz=timezone.utc)
    return datetime.now(tz=timezone.utc)


def _parse_hn_meta(description: str) -> tuple[int | None, int | None, str | None]:
    points_match = re.search(r"Points:\s*(\d+)", description)
    comments_match = re.search(r"#\s*Comments:\s*(\d+)", description)
    comments_url_match = re.search(
        r"Comments URL:\s*<a[^>]+href=[\"']([^\"']+)[\"']", description
    )
    points = int(points_match.group(1)) if points_match else None
    comments = int(comments_match.group(1)) if comments_match else None
    comments_url = comments_url_match.group(1) if comments_url_match else None
    return points, comments, comments_url


def _kmh_text_to_knots(text: str) -> str:
    def _range(match: re.Match[str]) -> str:
        lo = round(int(match.group(1)) / 1.852)
        hi = round(int(match.group(2)) / 1.852)
        return f"{lo} to {hi} kt"

    def _single(match: re.Match[str]) -> str:
        val = round(int(match.group(1)) / 1.852)
        return f"{val} kt"

    text = re.sub(r"(\d+)\s+to\s+(\d+)\s*km/h", _range, text, flags=re.I)
    return re.sub(r"(\d+)\s*km/h", _single, text, flags=re.I)


def _bom_period(root: ET.Element, area: str, date: str) -> ET.Element:
    for period in root.findall(f".//area[@aac='{area}']/forecast-period"):
        if period.get("start-time-local", "")[:10] == date:
            return period
    raise ValueError(f"No BOM forecast for {area} on {date}")


def _safe_url_host(url: str) -> str:
    try:
        parsed = urlparse(url)
        return (parsed.hostname or "").lower()
    except ValueError:
        return ""


def _record_diagnostic(
    diagnostics: list[dict[str, object]] | None,
    *,
    key: str,
    kind: str,
    source: str,
    exc: BaseException | None = None,
    error_class: str = "",
    status_code: int | None = None,
    section: str = "",
    url: str = "",
) -> None:
    if diagnostics is None:
        return
    cls = error_class or (type(exc).__name__ if exc is not None else "Error")
    code = status_code
    if code is None and isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
        code = int(exc.response.status_code)
    entry: dict[str, object] = {
        "key": key,
        "kind": kind,
        "source": source,
        "error_class": cls,
    }
    if code is not None:
        entry["status_code"] = code
    if section:
        entry["section"] = section
    host = _safe_url_host(url) if url else ""
    if host:
        entry["host"] = host
    diagnostics.append(entry)


def _fetch_bom_weather(
    cfg: WeatherConfig, diagnostics: list[dict[str, object]] | None = None
) -> WeatherReport:
    date = datetime.now(ZoneInfo(cfg.timezone)).date().isoformat()
    with ftplib.FTP("ftp.bom.gov.au", timeout=12) as ftp:
        ftp.login()

        def product(code: str) -> ET.Element:
            data = bytearray()
            ftp.retrbinary(f"RETR /anon/gen/fwo/{code}.xml", data.extend)
            return ET.fromstring(data)

        # Queensland town forecasts include rain probability but omit district text.
        towns = product("IDQ11295")
        town = _bom_period(towns, cfg.bom_area, date)
        district = towns.find(f".//area[@aac='{cfg.bom_area}']").attrib["parent-aac"]
        forecast = uv = ""
        try:
            region = _bom_period(product("IDQ10090"), district, date)
            forecast = region.findtext("text[@type='forecast']", "")
            uv = region.findtext("text[@type='uv_alert']", "")
        except (*ftplib.all_errors, ET.ParseError, ValueError) as exc:
            print(f"Warning: BOM district forecast unavailable: {exc}", file=sys.stderr)
            _record_diagnostic(
                diagnostics,
                key="weather:bom-district",
                kind="weather",
                source="bom-district",
                exc=exc,
                url="ftp://ftp.bom.gov.au/",
            )

    high = town.findtext("element[@type='air_temperature_maximum']")
    low = town.findtext("element[@type='air_temperature_minimum']")
    rain = town.findtext("text[@type='probability_of_precipitation']", "").rstrip("%")
    return WeatherReport(
        location_name=cfg.location_name,
        condition=town.findtext("text[@type='precis']", "Forecast").rstrip("."),
        temp_max_c=float(high) if high else None,
        temp_min_c=float(low) if low else None,
        precipitation_prob=int(rain) if rain.isdigit() else None,
        uv_summary=uv,
        extended_text=_kmh_text_to_knots(forecast),
        source_label="BOM",
    )


def _fetch_open_meteo_weather(client: httpx.Client, cfg: WeatherConfig) -> WeatherReport:
    params = {
        "latitude": cfg.latitude,
        "longitude": cfg.longitude,
        "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max,weather_code",
        "timezone": cfg.timezone,
        "forecast_days": 1,
    }
    resp = client.get("https://api.open-meteo.com/v1/forecast", params=params)
    resp.raise_for_status()
    daily = resp.json()["daily"]
    code = int(daily["weather_code"][0])
    return WeatherReport(
        location_name=cfg.location_name or f"{cfg.latitude:.2f}, {cfg.longitude:.2f}",
        temp_max_c=float(daily["temperature_2m_max"][0]),
        temp_min_c=float(daily["temperature_2m_min"][0]),
        precipitation_prob=int(daily["precipitation_probability_max"][0]),
        condition=WMO_CODES.get(code, f"Code {code}"),
        source_label="Open-Meteo",
    )


def fetch_weather(
    client: httpx.Client,
    cfg: WeatherConfig,
    diagnostics: list[dict[str, object]] | None = None,
) -> WeatherReport | None:
    if not cfg.enabled:
        return None
    if cfg.provider == "bom":
        try:
            return _fetch_bom_weather(cfg, diagnostics=diagnostics)
        except (*ftplib.all_errors, ET.ParseError, ValueError, KeyError, OSError) as exc:
            print(f"Warning: BOM forecast unavailable: {exc}", file=sys.stderr)
            _record_diagnostic(
                diagnostics,
                key="weather:bom",
                kind="weather",
                source="bom",
                exc=exc,
                url="ftp://ftp.bom.gov.au/",
            )
            if not (cfg.latitude or cfg.longitude):
                return None
    try:
        return _fetch_open_meteo_weather(client, cfg)
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
        print(f"Warning: Open-Meteo forecast unavailable: {exc}", file=sys.stderr)
        _record_diagnostic(
            diagnostics,
            key="weather:open-meteo",
            kind="weather",
            source="open-meteo",
            exc=exc,
            url="https://api.open-meteo.com/v1/forecast",
        )
        return None


def _deg_to_compass(deg: float | None) -> str:
    if deg is None:
        return ""
    dirs = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]
    return dirs[int(((deg + 22.5) % 360) // 45)]


def fetch_surf(
    client: httpx.Client,
    cfg: SurfConfig,
    diagnostics: list[dict[str, object]] | None = None,
) -> list[SurfSpotReport]:
    if not cfg.enabled or not cfg.spots:
        return []
    lats = ",".join(f"{s.latitude:.4f}" for s in cfg.spots)
    lons = ",".join(f"{s.longitude:.4f}" for s in cfg.spots)
    try:
        marine_resp = client.get(
            "https://marine-api.open-meteo.com/v1/marine",
            params={
                "latitude": lats,
                "longitude": lons,
                "daily": "wave_height_max,swell_wave_height_max,wave_period_max,wave_direction_dominant",
                "timezone": cfg.timezone,
                "forecast_days": 1,
            },
        )
        marine_resp.raise_for_status()
        marine_raw = marine_resp.json()
        marine_list = marine_raw if isinstance(marine_raw, list) else [marine_raw]

        wind_list: list[dict] = []
        try:
            wind_resp = client.get(
                "https://api.open-meteo.com/v1/forecast",
                params={
                    "latitude": lats,
                    "longitude": lons,
                    "daily": "wind_speed_10m_max,wind_direction_10m_dominant",
                    "wind_speed_unit": "kn",
                    "timezone": cfg.timezone,
                    "forecast_days": 1,
                },
            )
            wind_resp.raise_for_status()
            wind_raw = wind_resp.json()
            wind_list = wind_raw if isinstance(wind_raw, list) else [wind_raw]
        except Exception as exc:
            _record_diagnostic(
                diagnostics,
                key="surf:open-meteo-wind",
                kind="surf",
                source="open-meteo-wind",
                exc=exc,
                url="https://api.open-meteo.com/v1/forecast",
            )
            wind_list = []

        reports: list[SurfSpotReport] = []
        missing_marine = False
        missing_wind = False
        for idx, spot in enumerate(cfg.spots):
            m_daily = (marine_list[idx].get("daily") or {}) if idx < len(marine_list) and isinstance(marine_list[idx], dict) else {}

            def _first(d: dict, key: str) -> float | None:
                vals = d.get(key)
                if not isinstance(vals, list) or not vals or vals[0] is None:
                    return None
                return float(vals[0])

            wave_h = _first(m_daily, "wave_height_max")
            swell_h = _first(m_daily, "swell_wave_height_max")
            if wave_h is None and swell_h is None:
                missing_marine = True
            wind_kn: float | None = None
            wind_dir = ""
            try:
                w_entry = wind_list[idx] if idx < len(wind_list) else None
                if not isinstance(w_entry, dict):
                    raise TypeError("invalid wind entry")
                w_daily = w_entry.get("daily")
                if not isinstance(w_daily, dict):
                    raise TypeError("invalid wind daily payload")
                wind_kn = _first(w_daily, "wind_speed_10m_max")
                wind_dir = _deg_to_compass(_first(w_daily, "wind_direction_10m_dominant"))
            except (AttributeError, IndexError, KeyError, TypeError, ValueError):
                wind_kn = None
                wind_dir = ""
            if wind_kn is None:
                missing_wind = True
            reports.append(
                SurfSpotReport(
                    name=spot.name,
                    wave_height_m=wave_h,
                    swell_height_m=swell_h,
                    wave_period_s=_first(m_daily, "wave_period_max"),
                    wave_dir=_deg_to_compass(_first(m_daily, "wave_direction_dominant")),
                    wind_kn=wind_kn,
                    wind_dir=wind_dir,
                )
            )
        if missing_marine:
            _record_diagnostic(
                diagnostics,
                key="surf:open-meteo-marine",
                kind="surf",
                source="open-meteo-marine",
                error_class="IncompleteSurfDataError",
                url="https://marine-api.open-meteo.com/v1/marine",
            )
        if missing_wind and not any(
            d.get("key") == "surf:open-meteo-wind" for d in (diagnostics or [])
        ):
            _record_diagnostic(
                diagnostics,
                key="surf:open-meteo-wind",
                kind="surf",
                source="open-meteo-wind",
                error_class="IncompleteWindDataError",
                url="https://api.open-meteo.com/v1/forecast",
            )
        return reports
    except Exception as exc:
        print(f"Warning: surf fetch failed: {exc}", file=sys.stderr)
        _record_diagnostic(
            diagnostics,
            key="surf:open-meteo-marine",
            kind="surf",
            source="open-meteo-marine",
            exc=exc,
            url="https://marine-api.open-meteo.com/v1/marine",
        )
        return []

def _fetch_datawrapper_png(
    client: httpx.Client, embed_url: str, alt: str
) -> EmbeddedImage | None:
    try:
        page_resp = client.get(embed_url, follow_redirects=True)
        page_resp.raise_for_status()
        match = re.search(
            r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
            page_resp.text,
            re.I,
        )
        if not match:
            return None
        img_url = html.unescape(match.group(1)).strip()
        img_resp = client.get(img_url, follow_redirects=True)
        img_resp.raise_for_status()
        if len(img_resp.content) > 2 * 1024 * 1024:
            return None
        content_type = (img_resp.headers.get("content-type") or "image/png").split(";")[0].strip()
        ext = "jpg" if "jpeg" in content_type else "png"
        digest = hashlib.sha256(embed_url.encode("utf-8")).hexdigest()[:12]
        return EmbeddedImage(
            file_name=f"images/dw_{digest}.{ext}",
            media_type=content_type,
            content=img_resp.content,
            alt=alt or "Chart",
        )
    except Exception as exc:
        print(f"Warning: Datawrapper chart fetch failed ({embed_url}): {exc}", file=sys.stderr)
        return None


def _prepare_datawrapper_placeholders(
    client: httpx.Client, raw_html: str
) -> tuple[str, dict[str, EmbeddedImage]]:
    if "datawrapper.dwcdn.net" not in raw_html:
        return raw_html, {}

    soup = BeautifulSoup(raw_html, "lxml")
    placeholders: dict[str, EmbeddedImage] = {}
    idx = 0

    for iframe in list(soup.find_all("iframe")):
        embed_url = (iframe.get("src") or iframe.get("data-src") or "").strip()
        if "datawrapper.dwcdn.net/" not in embed_url:
            continue
        alt = (iframe.get("title") or "").strip()
        img = _fetch_datawrapper_png(client, embed_url, alt)
        if img is None:
            continue
        idx += 1
        token = f"DW_CHART_TOKEN_{idx}"
        placeholders[token] = img
        marker = soup.new_tag("p")
        marker.string = token
        target = iframe.find_parent("figure") or iframe
        target.replace_with(marker)

    return str(soup), placeholders


def _restore_chart_placeholders(
    body_xhtml: str, placeholders: dict[str, EmbeddedImage]
) -> tuple[str, list[EmbeddedImage]]:
    used_images: list[EmbeddedImage] = []
    for token, img in placeholders.items():
        needle = f"<p>{token}</p>"
        if needle in body_xhtml:
            alt_attr = _escape_attr(img.alt)
            src_attr = _escape_attr(img.file_name)
            replacement = (
                f'<p class="chart-wrap"><img src="{src_attr}" alt="{alt_attr}"/></p>'
            )
            body_xhtml = body_xhtml.replace(needle, replacement, 1)
            used_images.append(img)
    return body_xhtml, used_images


def _extract_web_article(
    client: httpx.Client,
    url: str,
    *,
    source: str = "",
    section: str = "",
    diagnostics: list[dict[str, object]] | None = None,
) -> tuple[str | None, dict[str, EmbeddedImage]]:
    try:
        resp = client.get(url, follow_redirects=True)
        resp.raise_for_status()
        prepared_html, placeholders = _prepare_datawrapper_placeholders(client, resp.text)
        extracted = trafilatura.extract(
            prepared_html,
            url=url,
            output_format="html",
            include_links=True,
            include_images=False,
            include_tables=True,
            favor_recall=True,
        )
        if not extracted or not extracted.strip():
            label = source or _safe_url_host(url) or "unknown"
            key = f"extract:{section}:{label}" if section else f"extract:{label}"
            _record_diagnostic(
                diagnostics,
                key=key,
                kind="extract",
                source=label,
                section=section,
                url=url,
                error_class="EmptyExtractionError",
            )
            return None, {}
        return extracted, placeholders
    except Exception as exc:
        print(f"Warning: article extraction failed for {_safe_url_host(url)}: {type(exc).__name__}", file=sys.stderr)
        label = source or _safe_url_host(url) or "unknown"
        key = f"extract:{section}:{label}" if section else f"extract:{label}"
        _record_diagnostic(
            diagnostics,
            key=key,
            kind="extract",
            source=label,
            section=section,
            url=url,
            exc=exc,
        )
        return None, {}


def fetch_section_items(
    client: httpx.Client,
    brief_cfg: BriefConfig,
    section: SectionConfig,
    now_utc: datetime,
    seen_urls: set[str],
    diagnostics: list[dict[str, object]] | None = None,
    feed_stats: dict[str, dict[str, object]] | None = None,
) -> list[ArticleItem]:
    items: list[ArticleItem] = []
    effective_diagnostics = (
        diagnostics if diagnostics is not None else ([] if feed_stats is not None else None)
    )

    for feed_cfg in section.feeds:
        before = len(effective_diagnostics) if effective_diagnostics is not None else 0
        feed_items = _fetch_single_feed(
            client=client,
            brief_cfg=brief_cfg,
            section=section,
            feed_cfg=feed_cfg,
            now_utc=now_utc,
            seen_urls=seen_urls,
            diagnostics=effective_diagnostics,
        )
        if feed_stats is not None:
            feed_key = f"feed:{section.id}:{feed_cfg.name}"
            failed = effective_diagnostics is not None and any(
                d.get("key") == feed_key for d in effective_diagnostics[before:]
            )
            feed_stats[feed_key] = {
                "section": section.id,
                "name": feed_cfg.name,
                "ok": not failed,
                "items": len(feed_items),
            }
        items.extend(feed_items)

    return items


def _fetch_single_feed(
    client: httpx.Client,
    brief_cfg: BriefConfig,
    section: SectionConfig,
    feed_cfg: FeedConfig,
    now_utc: datetime,
    seen_urls: set[str],
    diagnostics: list[dict[str, object]] | None = None,
) -> list[ArticleItem]:
    feed_key = f"feed:{section.id}:{feed_cfg.name}"
    try:
        resp = client.get(feed_cfg.url, follow_redirects=True)
        resp.raise_for_status()
    except Exception as exc:
        print(f"Warning: feed fetch failed for {feed_cfg.name} ({_safe_url_host(feed_cfg.url)}): {type(exc).__name__}", file=sys.stderr)
        _record_diagnostic(
            diagnostics,
            key=feed_key,
            kind="feed",
            source=feed_cfg.name,
            section=section.id,
            url=feed_cfg.url,
            exc=exc,
        )
        return []

    if not resp.content.strip():
        print(f"Warning: empty feed response for {feed_cfg.name} ({_safe_url_host(feed_cfg.url)})", file=sys.stderr)
        _record_diagnostic(
            diagnostics,
            key=feed_key,
            kind="feed",
            source=feed_cfg.name,
            section=section.id,
            url=feed_cfg.url,
            error_class="EmptyFeedError",
        )
        return []

    parsed = feedparser.parse(resp.content)
    if parsed.bozo and not parsed.entries:
        bozo_exc = getattr(parsed, "bozo_exception", None)
        print(f"Warning: feed parse failed for {feed_cfg.name} ({_safe_url_host(feed_cfg.url)}): {type(bozo_exc).__name__ if bozo_exc else 'MalformedFeedError'}", file=sys.stderr)
        _record_diagnostic(
            diagnostics,
            key=feed_key,
            kind="feed",
            source=feed_cfg.name,
            section=section.id,
            url=feed_cfg.url,
            error_class=type(bozo_exc).__name__ if bozo_exc else "MalformedFeedError",
        )
        return []
    if not (parsed.get("version") or "").strip() and not parsed.entries:
        print(f"Warning: unrecognized feed payload for {feed_cfg.name} ({_safe_url_host(feed_cfg.url)})", file=sys.stderr)
        _record_diagnostic(
            diagnostics,
            key=feed_key,
            kind="feed",
            source=feed_cfg.name,
            section=section.id,
            url=feed_cfg.url,
            error_class="UnrecognizedFeedError",
        )
        return []
    max_age = feed_cfg.max_age_hours or brief_cfg.default_max_age_hours
    cutoff = now_utc - timedelta(hours=max_age)

    collected: list[ArticleItem] = []
    for entry in parsed.entries:
        if len(collected) >= feed_cfg.max_items:
            break

        raw_url = str(entry.get("link") or "").strip()
        if not raw_url:
            continue
        if feed_cfg.url_contains and feed_cfg.url_contains not in raw_url:
            continue

        canonical = normalize_url(raw_url)
        if canonical in seen_urls:
            continue

        published = _parse_entry_datetime(entry)
        if published < cutoff:
            continue

        title = strip_html_to_text(str(entry.get("title") or "Untitled"))
        author = strip_html_to_text(str(entry.get("author") or ""))
        description_html = str(entry.get("summary") or entry.get("description") or "")
        content_list = entry.get("content") or []
        encoded_html = str(content_list[0].get("value") or "") if content_list else ""

        score: int | None = None
        comments_count: int | None = None
        comments_url: str | None = entry.get("comments")
        if section.mode == "links":
            score, comments_count, parsed_comments_url = _parse_hn_meta(description_html)
            if parsed_comments_url:
                comments_url = parsed_comments_url

        summary_text = ""
        body_xhtml = ""
        word_count = 0
        article_images: list[EmbeddedImage] = []
        if section.mode == "lead":
            plain = strip_html_to_text(description_html or encoded_html)
            plain = re.sub(
                r"\bGet our breaking news email\s*,\s*free app or daily news podcast\b[.!]?\s*",
                "", plain, flags=re.I,
            ).strip()
            plain = re.sub(r"\s*Continue reading\s*(?:…|\.\.\.)?$", "", plain)
            summary_text = truncate_text_words(plain, section.lead_max_words)
            word_count = count_words(title) + count_words(summary_text)
        elif section.mode == "links":
            word_count = count_words(title) + 6
        elif section.mode == "full_rss":
            source_html = encoded_html or description_html
            body_xhtml, body_words = sanitize_html_for_epub(
                source_html,
                stop_before_heading=feed_cfg.stop_before_heading,
                max_words=section.max_words_per_item,
                source_url=raw_url,
            )
            word_count = count_words(title) + body_words
        elif section.mode == "full_web":
            extracted_html, chart_placeholders = _extract_web_article(
                client,
                raw_url,
                source=feed_cfg.name,
                section=section.id,
                diagnostics=diagnostics,
            )
            source_html = extracted_html or encoded_html or description_html
            body_xhtml, body_words = sanitize_html_for_epub(
                source_html,
                stop_before_heading=feed_cfg.stop_before_heading,
                max_words=section.max_words_per_item,
                source_url=raw_url,
            )
            if chart_placeholders:
                body_xhtml, article_images = _restore_chart_placeholders(
                    body_xhtml, chart_placeholders
                )
            word_count = count_words(title) + body_words

        collected.append(
            ArticleItem(
                title=title,
                url=raw_url,
                canonical_url=canonical,
                source=feed_cfg.name,
                section_id=section.id,
                published=published,
                author=author,
                summary_text=summary_text,
                body_xhtml=body_xhtml,
                word_count=word_count,
                score=score,
                comments_count=comments_count,
                comments_url=comments_url,
                domain=extract_domain(raw_url),
                images=article_images,
            )
        )

    return collected
