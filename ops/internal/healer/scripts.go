package healer

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"time"

	"github.com/0xf3dz/kindle-suite/ops/internal/docker"
	"github.com/0xf3dz/kindle-suite/ops/internal/gitutil"
)

const MaxExtractFixtures = 2

const extractConfigScript = `import json
from pathlib import Path
from brief.config import load_config

cfg = load_config(Path("sources.yaml"))
feeds = {}
for sec in cfg.sections:
    for f in sec.feeds:
        key = f"feed:{sec.id}:{f.name}"
        if key in feeds:
            raise ValueError(f"Duplicate feed key: {key}")
        feeds[key] = {
            "section": sec.id, "mode": sec.mode, "name": f.name, "url": f.url,
            "url_contains": f.url_contains, "max_items": f.max_items,
            "max_age_hours": f.max_age_hours, "stop_before_heading": f.stop_before_heading,
        }
print(json.dumps({
    "global": {
        "title": cfg.title, "timezone": cfg.timezone,
        "default_max_age_hours": cfg.default_max_age_hours,
        "total_word_budget": cfg.total_word_budget,
        "dedupe_jaccard_threshold": cfg.dedupe_jaccard_threshold,
    },
    "section_order": [sec.id for sec in cfg.sections],
    "sections": {
        sec.id: {
            "title": sec.title, "mode": sec.mode, "max_items": sec.max_items,
            "dedupe_headlines": bool(sec.dedupe_headlines), "sort_by": sec.sort_by,
            "lead_max_words": sec.lead_max_words, "max_words_per_item": sec.max_words_per_item,
            "feed_order": [f"feed:{sec.id}:{f.name}" for f in sec.feeds],
        }
        for sec in cfg.sections
    },
    "weather": {
        "enabled": bool(cfg.weather.enabled), "provider": cfg.weather.provider,
        "location_name": cfg.weather.location_name, "bom_area": cfg.weather.bom_area,
        "latitude": cfg.weather.latitude, "longitude": cfg.weather.longitude,
        "timezone": cfg.weather.timezone,
    },
    "surf": {
        "enabled": bool(cfg.surf.enabled), "title": cfg.surf.title, "timezone": cfg.surf.timezone,
        "spots": [{"name": s.name, "latitude": s.latitude, "longitude": s.longitude} for s in cfg.surf.spots],
    },
    "feeds": feeds,
}))
`

const decodeYAMLScript = `import json
from pathlib import Path
import yaml

raw = yaml.safe_load(Path("sources.yaml").read_text(encoding="utf-8"))
print(json.dumps(raw if raw is not None else {}))
`

const updateSourcesScript = `import json
from pathlib import Path
import yaml

spec = json.loads(Path("/suite/__healer_url_updates.json").read_text(encoding="utf-8"))
data = yaml.safe_load(Path("sources.yaml").read_text(encoding="utf-8"))
if not isinstance(data, dict) or not isinstance(data.get("sections"), list):
    raise ValueError("Invalid sources.yaml structure")

def find_feed(target_key):
    for sec in data["sections"]:
        if not isinstance(sec, dict):
            continue
        sec_id = str(sec.get("id", ""))
        for feed in (sec.get("feeds") or []):
            if isinstance(feed, dict) and f"feed:{sec_id}:{feed.get('name', '')}" == target_key:
                return feed
    return None

if spec.get("weather_provider"):
    weather = data.get("weather")
    if not isinstance(weather, dict):
        raise ValueError("Missing weather section in sources.yaml")
    weather["provider"] = spec["weather_provider"]

for pair in spec.get("replacements") or []:
    old_k, new_k = pair["old_key"], pair["new_key"]
    op, np = old_k.split(":", 2), new_k.split(":", 2)
    if len(op) != 3 or len(np) != 3 or op[1] != np[1]:
        raise ValueError(f"Invalid replacement mapping: {old_k} -> {new_k}")
    ex_old, ex_new = find_feed(old_k), find_feed(new_k)
    if ex_old is not None and ex_new is not None:
        raise ValueError(f"Replacement target already exists: {new_k}")
    if ex_old is not None:
        ex_old["name"] = np[2]
    elif ex_new is None:
        raise ValueError(f"Unknown feed key in replacements: {old_k}")

for key, url in (spec.get("feed_url_updates") or {}).items():
    feed = find_feed(key)
    if feed is None:
        raise ValueError(f"Unknown feed key in feed_url_updates: {key}")
    feed["url"] = url

for opt in spec.get("feed_options") or []:
    feed = find_feed(opt["key"])
    if feed is None:
        raise ValueError(f"Unknown feed key in feed_options: {opt['key']}")
    if opt["value"] is None:
        feed.pop(opt["field"], None)
    else:
        feed[opt["field"]] = opt["value"]

print(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), end="")
`

const extractLinksScript = `import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import feedparser
from brief.fetch import _parse_entry_datetime

meta = json.loads(Path("/suite/__healer_links_meta.json").read_text(encoding="utf-8"))
feed_bytes = Path("/suite/__healer_feed.bin").read_bytes()
url_contains = meta.get("url_contains")
max_age_hours = int(meta.get("max_age_hours") or 36)
limit = int(meta.get("limit") or 2)
cutoff = datetime.now(tz=timezone.utc) - timedelta(hours=max_age_hours)
parsed = feedparser.parse(feed_bytes)
links = []
for entry in parsed.entries:
    if len(links) >= limit:
        break
    raw_url = str(entry.get("link") or "").strip()
    if not raw_url or not raw_url.startswith(("http://", "https://")):
        continue
    if url_contains and url_contains not in raw_url:
        continue
    if _parse_entry_datetime(entry) < cutoff:
        continue
    if raw_url not in links:
        links.append(raw_url)
print(json.dumps(links))
`

const replayScript = `import base64, ftplib, json, os
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qsl, urlencode, urlsplit
import brief.fetch as brief_fetch
from brief.config import load_config

payload = json.loads(Path(os.environ.get("HEALER_FIXTURES_PATH", "/suite/__healer_fixtures.json")).read_text(encoding="utf-8"))
http_map = {k: base64.b64decode(v) for k, v in payload["http"].items()}
bom_map = {k: base64.b64decode(v) for k, v in payload["bom"].items()}
sampled_extract = {k: set(v) for k, v in (payload.get("sampled_extract") or {}).items()}
targets = payload["targets"]
cfg = load_config(Path("sources.yaml"))

def canonical_url(url, params=None):
    parsed = urlsplit(url)
    pairs = parse_qsl(parsed.query, keep_blank_values=True)
    if isinstance(params, dict):
        for k, v in params.items():
            pairs.append((str(k), str(v)))
    elif params:
        pairs.extend((str(k), str(v)) for k, v in params)
    pairs.sort()
    query = urlencode(pairs)
    base = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}{parsed.path or '/'}"
    return f"{base}?{query}" if query else base

class ReplayResp:
    def __init__(self, content):
        self.content = content
        self.text = content.decode("utf-8", errors="replace")
        self.status_code = 200
        self.headers = {"content-type": "text/html; charset=utf-8"}
    def raise_for_status(self): return None
    def json(self): return json.loads(self.text)

class UnpermittedFetchError(RuntimeError): pass

class ReplayClient:
    def get(self, url, params=None, follow_redirects=True):
        key = canonical_url(url, params)
        if key in http_map:
            return ReplayResp(http_map[key])
        raise UnpermittedFetchError(f"Unpermitted offline replay fetch: {key}")

class ReplayFTP:
    def __init__(self, host="", timeout=12): self.host = host
    def __enter__(self): return self
    def __exit__(self, *args): return False
    def login(self):
        if self.host != "ftp.bom.gov.au": raise ftplib.error_perm("unexpected host")
        return "230"
    def retrbinary(self, cmd, cb):
        if self.host != "ftp.bom.gov.au" or cmd not in bom_map:
            raise ftplib.error_perm(f"unpermitted FTP command: {cmd}")
        cb(bom_map[cmd])
        return "226"

diagnostics, feed_stats, extract_hits, weather_providers = [], {}, {}, {}
client, now_utc = ReplayClient(), datetime.now(tz=timezone.utc)
weather_ok, surf_ok, surf_marine_ok, surf_wind_ok, surf_spots = False, False, False, False, 0
orig_extract = brief_fetch._extract_web_article

def tracked_extract(cli, url, *, source="", section="", diagnostics=None):
    key = f"extract:{section}:{source}" if section else f"extract:{source}"
    allowed = sampled_extract.get(key)
    if allowed is not None and url not in allowed:
        return None, {}
    html_out, placeholders = orig_extract(cli, url, source=source, section=section, diagnostics=diagnostics)
    if html_out and html_out.strip():
        extract_hits[key] = extract_hits.get(key, 0) + 1
    return html_out, placeholders

with patch("brief.fetch.ftplib.FTP", ReplayFTP), patch("brief.fetch._extract_web_article", tracked_extract):
    w_targets = {t for t in targets if t.startswith("weather:")}
    if w_targets:
        pub_w = brief_fetch.fetch_weather(client, cfg.weather, diagnostics=diagnostics)
        weather_ok = pub_w is not None
        if ("weather:bom" in w_targets or "weather:bom-district" in w_targets) and cfg.weather.provider == "bom":
            try:
                bw = brief_fetch._fetch_bom_weather(cfg.weather, diagnostics=diagnostics)
                weather_providers["bom"] = bw is not None
                weather_providers["bom-district"] = bool(bw and bw.extended_text)
            except UnpermittedFetchError: raise
            except Exception as exc:
                weather_providers["bom"] = weather_providers["bom-district"] = False
                diagnostics.append({"key": "weather:bom", "error_class": type(exc).__name__})
        if "weather:open-meteo" in w_targets or cfg.weather.provider != "bom":
            try:
                weather_providers["open-meteo"] = brief_fetch._fetch_open_meteo_weather(client, cfg.weather) is not None
            except UnpermittedFetchError: raise
            except Exception as exc:
                weather_providers["open-meteo"] = False
                diagnostics.append({"key": "weather:open-meteo", "error_class": type(exc).__name__})
    if any(t.startswith("surf:") for t in targets):
        s = brief_fetch.fetch_surf(client, cfg.surf, diagnostics=diagnostics)
        surf_spots = len(s)
        surf_marine_ok = bool(s) and len(s) == len(cfg.surf.spots) and all((sp.wave_height_m is not None or sp.swell_height_m is not None) for sp in s)
        surf_wind_ok = bool(s) and len(s) == len(cfg.surf.spots) and all(sp.wind_kn is not None for sp in s)
        surf_ok = surf_marine_ok
    wanted_f = {t for t in targets if t.startswith("feed:")}
    wanted_e = {t for t in targets if t.startswith("extract:")}
    for sec in cfg.sections:
        for feed in sec.feeds:
            fk, ek = f"feed:{sec.id}:{feed.name}", f"extract:{sec.id}:{feed.name}"
            if fk not in wanted_f and ek not in wanted_e:
                continue
            sc = type(sec)(id=sec.id, title=sec.title, mode=sec.mode, feeds=[feed],
                           max_items=sec.max_items, lead_max_words=sec.lead_max_words,
                           max_words_per_item=sec.max_words_per_item, dedupe_headlines=sec.dedupe_headlines)
            brief_fetch.fetch_section_items(client, cfg, sc, now_utc, set(), diagnostics=diagnostics, feed_stats=feed_stats)

print(json.dumps({
    "ok": True, "weather_ok": weather_ok, "weather_providers": weather_providers,
    "surf_ok": surf_ok, "surf_marine_ok": surf_marine_ok, "surf_wind_ok": surf_wind_ok,
    "surf_spots": surf_spots, "feeds": feed_stats, "extract_hits": extract_hits, "failures": diagnostics,
}))
`

// ReplayResult mirrors replayScript JSON output.
type ReplayResult struct {
	OK               bool                        `json:"ok"`
	WeatherOK        bool                        `json:"weather_ok"`
	WeatherProviders map[string]bool             `json:"weather_providers"`
	SurfOK           bool                        `json:"surf_ok"`
	SurfMarineOK     bool                        `json:"surf_marine_ok"`
	SurfWindOK       bool                        `json:"surf_wind_ok"`
	SurfSpots        int                         `json:"surf_spots"`
	Feeds            map[string]ReplayFeedStat   `json:"feeds"`
	ExtractHits      map[string]int              `json:"extract_hits"`
	Failures         []map[string]any            `json:"failures"`
}

type ReplayFeedStat struct {
	OK    bool `json:"ok"`
	Items int  `json:"items"`
}

// ReplayFixtures holds base64-encoded public data fetched by trusted host code.
type ReplayFixtures struct {
	HTTP           map[string]string   `json:"http"`
	BOM            map[string]string   `json:"bom"`
	SampledExtract map[string][]string `json:"sampled_extract"`
}

// VerifyResult summarizes offline E2E and replay checks.
type VerifyResult struct {
	OK             bool
	ReplayVerified bool
	Replayed       []string
	E2EOnly        []string
}

func runBriefPythonOffline(ctx context.Context, dir, image, ref string, extra map[string][]byte, scriptName string) ([]byte, error) {
	return docker.RunOfflineCmd(
		ctx, dir, image, ref, extra,
		[]string{"sh", "-ec", "tar -xf - && cd kindle-brief && uv run --locked python /suite/" + scriptName},
		2*time.Minute, 1024*1024,
	)
}

// DecodeSourcesYAMLOffline parses sources.yaml inside --network=none Docker.
func DecodeSourcesYAMLOffline(ctx context.Context, dir, image, ref string) (any, error) {
	raw, err := runBriefPythonOffline(ctx, dir, image, ref, map[string][]byte{
		"__healer_decode.py": []byte(decodeYAMLScript),
	}, "__healer_decode.py")
	if err != nil {
		return nil, err
	}
	var out any
	if err := json.Unmarshal(raw, &out); err != nil {
		return nil, errors.New("malformed decoded sources.yaml JSON")
	}
	return out, nil
}

// UpdateSourcesOffline applies structured sources.yaml updates inside --network=none Docker.
func UpdateSourcesOffline(ctx context.Context, dir, image, baseRef string, rawYAML []byte, spec SourcesSpec) ([]byte, error) {
	specBytes, err := json.Marshal(spec)
	if err != nil {
		return nil, err
	}
	return runBriefPythonOffline(ctx, dir, image, baseRef, map[string][]byte{
		"kindle-brief/sources.yaml": rawYAML,
		"__healer_url_updates.json": specBytes,
		"__healer_update_urls.py":   []byte(updateSourcesScript),
	}, "__healer_update_urls.py")
}

// ExtractConfigOffline extracts parsed BriefConfig inside --network=none Docker.
func ExtractConfigOffline(ctx context.Context, dir, image, codeRef, sourcesRef string) (*ExtractedConfig, error) {
	extra := map[string][]byte{"__healer_config.py": []byte(extractConfigScript)}
	if sourcesRef != "" && sourcesRef != codeRef {
		rawYAML, err := gitutil.OutputBytes(ctx, dir, "show", sourcesRef+":kindle-brief/sources.yaml")
		if err != nil {
			return nil, err
		}
		extra["kindle-brief/sources.yaml"] = rawYAML
	}
	raw, err := runBriefPythonOffline(ctx, dir, image, codeRef, extra, "__healer_config.py")
	if err != nil {
		return nil, err
	}
	var cfg ExtractedConfig
	if err := json.Unmarshal(raw, &cfg); err != nil {
		return nil, errors.New("malformed extracted config JSON")
	}
	if cfg.Sections == nil || cfg.Feeds == nil {
		return nil, errors.New("incomplete extracted config JSON")
	}
	return &cfg, nil
}

func extractLinksOffline(ctx context.Context, dir, image, baseRef string, feedBytes []byte, urlContains *string, maxAgeHours, limit int) ([]string, error) {
	meta, _ := json.Marshal(map[string]any{
		"url_contains":  urlContains,
		"max_age_hours": maxAgeHours,
		"limit":         limit,
	})
	raw, err := runBriefPythonOffline(ctx, dir, image, baseRef, map[string][]byte{
		"__healer_links_meta.json": meta,
		"__healer_feed.bin":        feedBytes,
		"__healer_links.py":        []byte(extractLinksScript),
	}, "__healer_links.py")
	if err != nil {
		return nil, err
	}
	var links []string
	if err := json.Unmarshal(raw, &links); err != nil {
		return nil, errors.New("malformed extracted links JSON")
	}
	return links, nil
}

// FetchReplayFixtures fetches public upstream payloads using trusted host code only.
func FetchReplayFixtures(ctx context.Context, dir, image, baseRef string, cfg *ExtractedConfig, targets []ResolvedTarget) (*ReplayFixtures, error) {
	fix := &ReplayFixtures{
		HTTP:           map[string]string{},
		BOM:            map[string]string{},
		SampledExtract: map[string][]string{},
	}
	defaultAge := cfg.Global.DefaultMaxAgeHours
	if defaultAge <= 0 {
		defaultAge = 36
	}
	for _, rt := range targets {
		tgt := rt.Target
		switch {
		case strings.HasPrefix(tgt, "feed:"), strings.HasPrefix(tgt, "extract:"):
			feedKey := tgt
			if strings.HasPrefix(tgt, "extract:") {
				feedKey = "feed:" + strings.TrimPrefix(tgt, "extract:")
			}
			info, ok := cfg.Feeds[feedKey]
			if !ok {
				return nil, fmt.Errorf("missing feed config for %s", feedKey)
			}
			feedBytes, err := FetchPublicURL(ctx, info.URL, FetchOptions{})
			if err != nil {
				return nil, err
			}
			cURL, err := CanonicalURL(info.URL, nil)
			if err != nil {
				return nil, err
			}
			fix.HTTP[cURL] = base64.StdEncoding.EncodeToString(feedBytes)
			if strings.HasPrefix(tgt, "extract:") || info.Mode == "full_web" {
				ek := "extract:" + strings.TrimPrefix(feedKey, "feed:")
				maxAge := defaultAge
				if info.MaxAgeHours != nil && *info.MaxAgeHours > 0 {
					maxAge = *info.MaxAgeHours
				}
				limit := 1
				if info.MaxItems != nil && *info.MaxItems > 0 {
					limit = min(*info.MaxItems, MaxExtractFixtures)
				}
				links, err := extractLinksOffline(ctx, dir, image, baseRef, feedBytes, info.URLContains, maxAge, limit)
				if err != nil {
					return nil, err
				}
				if len(links) == 0 {
					return nil, fmt.Errorf("no extractable article links found in feed: %s", feedKey)
				}
				fix.SampledExtract[ek] = links
				for _, link := range links {
					artBytes, err := FetchPublicURL(ctx, link, FetchOptions{})
					if err != nil {
						return nil, err
					}
					lc, err := CanonicalURL(link, nil)
					if err != nil {
						return nil, err
					}
					fix.HTTP[lc] = base64.StdEncoding.EncodeToString(artBytes)
				}
			}
		case strings.HasPrefix(tgt, "weather:"):
			w := cfg.Weather
			if (tgt == "weather:bom" || tgt == "weather:bom-district") && w.Provider == "bom" {
				prods, err := FetchBOMProducts(ctx, MaxBOMBytes, 25*time.Second)
				if err != nil {
					return nil, err
				}
				for cmd, data := range prods {
					fix.BOM[cmd] = base64.StdEncoding.EncodeToString(data)
				}
			}
			if tgt == "weather:open-meteo" || w.Provider != "bom" {
				u, err := CanonicalURL("https://api.open-meteo.com/v1/forecast", map[string]string{
					"latitude":      fmt.Sprintf("%g", w.Latitude),
					"longitude":     fmt.Sprintf("%g", w.Longitude),
					"daily":         "temperature_2m_max,temperature_2m_min,precipitation_probability_max,weather_code",
					"timezone":      w.Timezone,
					"forecast_days": "1",
				})
				if err != nil {
					return nil, err
				}
				data, err := FetchPublicURL(ctx, u, FetchOptions{})
				if err != nil {
					return nil, err
				}
				fix.HTTP[u] = base64.StdEncoding.EncodeToString(data)
			}
		case strings.HasPrefix(tgt, "surf:"):
			s := cfg.Surf
			var lats, lons []string
			for _, sp := range s.Spots {
				lats = append(lats, fmt.Sprintf("%.4f", sp.Latitude))
				lons = append(lons, fmt.Sprintf("%.4f", sp.Longitude))
			}
			mURL, _ := CanonicalURL("https://marine-api.open-meteo.com/v1/marine", map[string]string{
				"latitude": strings.Join(lats, ","), "longitude": strings.Join(lons, ","),
				"daily": "wave_height_max,swell_wave_height_max,wave_period_max,wave_direction_dominant",
				"timezone": s.Timezone, "forecast_days": "1",
			})
			wURL, _ := CanonicalURL("https://api.open-meteo.com/v1/forecast", map[string]string{
				"latitude": strings.Join(lats, ","), "longitude": strings.Join(lons, ","),
				"daily": "wind_speed_10m_max,wind_direction_10m_dominant", "wind_speed_unit": "kn",
				"timezone": s.Timezone, "forecast_days": "1",
			})
			mData, err := FetchPublicURL(ctx, mURL, FetchOptions{})
			if err != nil {
				return nil, err
			}
			wData, err := FetchPublicURL(ctx, wURL, FetchOptions{})
			if err != nil {
				return nil, err
			}
			fix.HTTP[mURL] = base64.StdEncoding.EncodeToString(mData)
			fix.HTTP[wURL] = base64.StdEncoding.EncodeToString(wData)
		}
	}
	return fix, nil
}

func replayTargetsOffline(ctx context.Context, dir, image, head string, targets []ResolvedTarget, fix *ReplayFixtures) (*ReplayResult, error) {
	tgtList := make([]string, len(targets))
	for i, rt := range targets {
		tgtList[i] = rt.Target
	}
	bundle, err := json.Marshal(map[string]any{
		"http":            fix.HTTP,
		"bom":             fix.BOM,
		"sampled_extract": fix.SampledExtract,
		"targets":         tgtList,
	})
	if err != nil {
		return nil, err
	}
	raw, err := runBriefPythonOffline(ctx, dir, image, head, map[string][]byte{
		"__healer_fixtures.json": bundle,
		"__healer_replay.py":     []byte(replayScript),
	}, "__healer_replay.py")
	if err != nil {
		return nil, err
	}
	var res ReplayResult
	if err := json.Unmarshal(raw, &res); err != nil || !res.OK {
		return nil, errors.New("malformed candidate replay JSON")
	}
	return &res, nil
}

// VerifyHealedCommit validates config invariants, runs offline Docker E2E, and verifies
// target recovery via offline replay of trusted public-IP fixtures.
func VerifyHealedCommit(ctx context.Context, dir, image, base, newHead string, targetedKeys []string, reps []Replacement, urlUpdates []FeedURLUpdate) (*VerifyResult, error) {
	if image == "" {
		var err error
		image, err = docker.EnsureImage(ctx, dir, base)
		if err != nil {
			return nil, err
		}
	}
	baseCfg, err := ExtractConfigOffline(ctx, dir, image, base, base)
	if err != nil {
		return nil, err
	}
	trustedNewCfg, err := ExtractConfigOffline(ctx, dir, image, base, newHead)
	if err != nil {
		return nil, err
	}
	candNewCfg, err := ExtractConfigOffline(ctx, dir, image, newHead, newHead)
	if err != nil {
		return nil, err
	}
	bT, _ := json.Marshal(trustedNewCfg)
	bC, _ := json.Marshal(candNewCfg)
	if string(bT) != string(bC) {
		return nil, errors.New("candidate config output diverged from declarative sources.yaml")
	}
	resolved, err := ValidateConfigInvariants(baseCfg, trustedNewCfg, targetedKeys, reps, urlUpdates)
	if err != nil {
		return nil, err
	}
	if err := docker.RunOfflineE2E(ctx, dir, base, newHead, 15*time.Minute); err != nil {
		return nil, err
	}

	var replayable []ResolvedTarget
	var e2eOnly []string
	for _, rt := range resolved {
		if strings.HasPrefix(rt.Target, "build:") {
			e2eOnly = append(e2eOnly, rt.Target)
		} else {
			replayable = append(replayable, rt)
		}
	}
	if len(replayable) == 0 {
		return &VerifyResult{OK: true, E2EOnly: e2eOnly}, nil
	}

	fix, err := FetchReplayFixtures(ctx, dir, image, base, trustedNewCfg, replayable)
	if err != nil {
		return nil, err
	}
	replay, err := replayTargetsOffline(ctx, dir, image, newHead, replayable, fix)
	if err != nil {
		return nil, err
	}

	remaining := map[string]struct{}{}
	for _, item := range replay.Failures {
		if k, ok := item["key"].(string); ok {
			remaining[k] = struct{}{}
		}
	}
	replayedNames := make([]string, 0, len(replayable))
	for _, rt := range replayable {
		tgt := rt.Target
		if _, stillBad := remaining[tgt]; stillBad {
			return nil, fmt.Errorf("proposed fix did not resolve failing check: %s", tgt)
		}
		switch {
		case strings.HasPrefix(tgt, "feed:"):
			stat := replay.Feeds[tgt]
			if !stat.OK || stat.Items <= 0 {
				return nil, fmt.Errorf("target feed yielded no items after fix: %s", tgt)
			}
			if trustedNewCfg.Feeds[tgt].Mode == "full_web" {
				ek := "extract:" + strings.TrimPrefix(tgt, "feed:")
				if _, bad := remaining[ek]; bad || replay.ExtractHits[ek] < max(1, len(fix.SampledExtract[ek])) {
					return nil, fmt.Errorf("target full_web feed failed extraction after fix: %s", tgt)
				}
			}
		case strings.HasPrefix(tgt, "extract:"):
			fk := "feed:" + strings.TrimPrefix(tgt, "extract:")
			stat := replay.Feeds[fk]
			if !stat.OK || stat.Items <= 0 || replay.ExtractHits[tgt] < max(1, len(fix.SampledExtract[tgt])) {
				return nil, fmt.Errorf("target web extraction did not succeed after fix: %s", tgt)
			}
		case strings.HasPrefix(tgt, "weather:"):
			if !replay.WeatherOK {
				return nil, fmt.Errorf("fetch_weather returned no weather after fix: %s", tgt)
			}
			switch tgt {
			case "weather:open-meteo":
				if !replay.WeatherProviders["open-meteo"] {
					return nil, errors.New("weather:open-meteo did not recover")
				}
			case "weather:bom-district":
				okBOM := trustedNewCfg.Weather.Provider == "bom" && replay.WeatherProviders["bom-district"]
				okOM := trustedNewCfg.Weather.Provider != "bom" && replay.WeatherProviders["open-meteo"]
				if !okBOM && !okOM {
					return nil, errors.New("weather:bom-district did not recover")
				}
			default:
				okBOM := trustedNewCfg.Weather.Provider == "bom" && replay.WeatherProviders["bom"]
				okOM := trustedNewCfg.Weather.Provider != "bom" && replay.WeatherProviders["open-meteo"]
				if !okBOM && !okOM {
					return nil, fmt.Errorf("weather provider did not recover: %s", tgt)
				}
			}
		case strings.HasPrefix(tgt, "surf:"):
			spotsOK := replay.SurfSpots >= len(trustedNewCfg.Surf.Spots)
			if tgt == "surf:open-meteo-wind" {
				if !replay.SurfWindOK || !spotsOK {
					return nil, errors.New("surf:open-meteo-wind did not recover")
				}
			} else if !replay.SurfMarineOK || !spotsOK {
				return nil, fmt.Errorf("surf marine did not recover: %s", tgt)
			}
		}
		replayedNames = append(replayedNames, tgt)
	}
	return &VerifyResult{
		OK:             true,
		ReplayVerified: true,
		Replayed:       replayedNames,
		E2EOnly:        e2eOnly,
	}, nil
}
