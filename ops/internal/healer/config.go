package healer

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"path/filepath"
	"reflect"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"unicode/utf8"

	"github.com/0xf3dz/kindle-suite/ops/internal/guard"
)

const (
	MaxHealerEdits = 25
	MaxContextSize = 92_000
	HealerSchema   = `{"type":"object","additionalProperties":false,"required":["fixable","summary","pr_title","replacements","feed_url_updates","sources_updates","edits"],"properties":{"fixable":{"type":"boolean"},"summary":{"type":"string"},"pr_title":{"type":"string"},"replacements":{"type":"array","items":{"type":"object","additionalProperties":false,"required":["old_key","new_key"],"properties":{"old_key":{"type":"string"},"new_key":{"type":"string"}}}},"feed_url_updates":{"type":"array","items":{"type":"object","additionalProperties":false,"required":["key","url"],"properties":{"key":{"type":"string"},"url":{"type":"string"}}}},"sources_updates":{"type":"object","additionalProperties":false,"required":["weather_provider","feed_options"],"properties":{"weather_provider":{"type":"string","enum":["","bom","open-meteo"]},"feed_options":{"type":"array","items":{"type":"object","additionalProperties":false,"required":["key","field","value"],"properties":{"key":{"type":"string"},"field":{"type":"string","enum":["url_contains","max_age_hours","stop_before_heading","max_items"]},"value":{"type":"string"}}}}}},"edits":{"type":"array","items":{"type":"object","additionalProperties":false,"required":["path","action","old_text","new_text"],"properties":{"path":{"type":"string"},"action":{"type":"string","enum":["replace","write","delete"]},"old_text":{"type":"string"},"new_text":{"type":"string"}}}}}}`
)

var allowedHealerPaths = map[string]struct{}{
	"kindle-brief/sources.yaml":          {},
	"kindle-brief/brief/config.py":       {},
	"kindle-brief/brief/fetch.py":        {},
	"kindle-brief/brief/organize.py":     {},
	"kindle-brief/brief/epub_builder.py": {},
	"tests/test_suite.py":                {},
}

var forbiddenBasenames = map[string]struct{}{
	".env":        {},
	"state.json":  {},
	"health.json": {},
	"cron.log":    {},
}

var posIntRe = regexp.MustCompile(`^[1-9][0-9]*$`)

// ExtractedConfig mirrors EXTRACT_CONFIG_SCRIPT JSON output.
type ExtractedConfig struct {
	Global       GlobalConfig             `json:"global"`
	SectionOrder []string                 `json:"section_order"`
	Sections     map[string]SectionConfig `json:"sections"`
	Weather      WeatherConfig            `json:"weather"`
	Surf         SurfConfig               `json:"surf"`
	Feeds        map[string]FeedConfig    `json:"feeds"`
}

type GlobalConfig struct {
	Title                   string  `json:"title"`
	Timezone                string  `json:"timezone"`
	DefaultMaxAgeHours      int     `json:"default_max_age_hours"`
	TotalWordBudget         int     `json:"total_word_budget"`
	DedupeJaccardThreshold  float64 `json:"dedupe_jaccard_threshold"`
}

type SectionConfig struct {
	Title           string   `json:"title"`
	Mode            string   `json:"mode"`
	MaxItems        int      `json:"max_items"`
	DedupeHeadlines bool     `json:"dedupe_headlines"`
	SortBy          string   `json:"sort_by"`
	LeadMaxWords    int      `json:"lead_max_words"`
	MaxWordsPerItem int      `json:"max_words_per_item"`
	FeedOrder       []string `json:"feed_order"`
}

type WeatherConfig struct {
	Enabled      bool    `json:"enabled"`
	Provider     string  `json:"provider"`
	LocationName string  `json:"location_name"`
	BOMArea      string  `json:"bom_area"`
	Latitude     float64 `json:"latitude"`
	Longitude    float64 `json:"longitude"`
	Timezone     string  `json:"timezone"`
}

type SurfSpot struct {
	Name      string  `json:"name"`
	Latitude  float64 `json:"latitude"`
	Longitude float64 `json:"longitude"`
}

type SurfConfig struct {
	Enabled  bool       `json:"enabled"`
	Title    string     `json:"title"`
	Timezone string     `json:"timezone"`
	Spots    []SurfSpot `json:"spots"`
}

type FeedConfig struct {
	Section           string  `json:"section"`
	Mode              string  `json:"mode"`
	Name              string  `json:"name"`
	URL               string  `json:"url"`
	URLContains       *string `json:"url_contains"`
	MaxItems          *int    `json:"max_items"`
	MaxAgeHours       *int    `json:"max_age_hours"`
	StopBeforeHeading *string `json:"stop_before_heading"`
}

type Replacement struct {
	OldKey string `json:"old_key"`
	NewKey string `json:"new_key"`
}

type FeedURLUpdate struct {
	Key string `json:"key"`
	URL string `json:"url"`
}

type FeedOption struct {
	Key   string `json:"key"`
	Field string `json:"field"`
	Value any    `json:"value"`
}

type SourcesUpdates struct {
	WeatherProvider string       `json:"weather_provider"`
	FeedOptions     []FeedOption `json:"feed_options"`
}

type Edit struct {
	Path    string `json:"path"`
	Action  string `json:"action"`
	OldText string `json:"old_text"`
	NewText string `json:"new_text"`
}

type Plan struct {
	Fixable        bool            `json:"fixable"`
	Summary        string          `json:"summary"`
	PRTitle        string          `json:"pr_title"`
	Replacements   []Replacement   `json:"replacements"`
	FeedURLUpdates []FeedURLUpdate `json:"feed_url_updates"`
	SourcesUpdates SourcesUpdates  `json:"sources_updates"`
	Edits          []Edit          `json:"edits"`
}

// ValidateHealerPath restricts edits strictly to AllowedHealerPaths.
func ValidateHealerPath(p string) (string, error) {
	rel, err := guard.ValidateNonTrustedRelPath(p)
	if err != nil {
		return "", err
	}
	base := strings.ToLower(filepath.Base(rel))
	if _, bad := forbiddenBasenames[base]; bad || strings.HasPrefix(base, ".env") {
		return "", fmt.Errorf("healer attempted to modify forbidden file: %s", rel)
	}
	if _, ok := allowedHealerPaths[rel]; !ok {
		return "", fmt.Errorf("healer path outside allowed kindle-brief scope: %s", rel)
	}
	return rel, nil
}

func validateFeedKey(raw, label string) (string, error) {
	key := strings.TrimSpace(raw)
	parts := strings.SplitN(key, ":", 3)
	if len(parts) != 3 || parts[0] != "feed" || parts[1] == "" || parts[2] == "" ||
		strings.Contains(key, "<redacted") || strings.ContainsAny(key, "\x00\r\n") {
		return "", fmt.Errorf("%s must be a feed:<section>:<name> key", label)
	}
	return key, nil
}

func validateFeedURLUpdates(updates []FeedURLUpdate) (map[string]string, error) {
	if len(updates) > MaxHealerEdits {
		return nil, errors.New("too many feed_url_updates")
	}
	out := make(map[string]string, len(updates))
	for _, u := range updates {
		key, err := validateFeedKey(u.Key, "feed_url_updates.key")
		if err != nil {
			return nil, err
		}
		if _, dup := out[key]; dup {
			return nil, fmt.Errorf("duplicate feed_url_updates entry for %s", key)
		}
		rawURL := strings.TrimSpace(u.URL)
		if rawURL == "" || strings.ContainsAny(rawURL, "\x00\r\n") || strings.Contains(rawURL, "<redacted") {
			return nil, fmt.Errorf("invalid URL in feed_url_updates for %s", key)
		}
		parsed, err := url.Parse(rawURL)
		if err != nil || (strings.ToLower(parsed.Scheme) != "http" && strings.ToLower(parsed.Scheme) != "https") || parsed.Hostname() == "" {
			return nil, fmt.Errorf("feed_url_updates URL must be http(s) with a host: %s", key)
		}
		if parsed.User != nil || HasSensitiveQueryParams(parsed.RawQuery) {
			return nil, fmt.Errorf("feed_url_updates URL must not include credentials or tokens: %s", key)
		}
		out[key] = rawURL
	}
	return out, nil
}

func validateReplacements(reps []Replacement) ([]Replacement, error) {
	if len(reps) > MaxHealerEdits {
		return nil, errors.New("too many replacements")
	}
	seenOld, seenNew := map[string]struct{}{}, map[string]struct{}{}
	out := make([]Replacement, 0, len(reps))
	for _, r := range reps {
		okKey, err := validateFeedKey(r.OldKey, "replacements.old_key")
		if err != nil {
			return nil, err
		}
		nkKey, err := validateFeedKey(r.NewKey, "replacements.new_key")
		if err != nil {
			return nil, err
		}
		if okKey == nkKey {
			return nil, fmt.Errorf("replacement old_key and new_key must differ: %s", okKey)
		}
		if strings.SplitN(okKey, ":", 3)[1] != strings.SplitN(nkKey, ":", 3)[1] {
			return nil, fmt.Errorf("replacement must stay within same section: %s -> %s", okKey, nkKey)
		}
		if _, d := seenOld[okKey]; d {
			return nil, fmt.Errorf("duplicate replacement old_key: %s", okKey)
		}
		if _, d := seenNew[nkKey]; d {
			return nil, fmt.Errorf("duplicate replacement new_key: %s", nkKey)
		}
		seenOld[okKey], seenNew[nkKey] = struct{}{}, struct{}{}
		out = append(out, Replacement{OldKey: okKey, NewKey: nkKey})
	}
	return out, nil
}

func validateSourcesUpdates(su SourcesUpdates) (SourcesUpdates, error) {
	if su.WeatherProvider != "" && su.WeatherProvider != "bom" && su.WeatherProvider != "open-meteo" {
		return SourcesUpdates{}, fmt.Errorf("invalid weather_provider: %q", su.WeatherProvider)
	}
	if len(su.FeedOptions) > MaxHealerEdits {
		return SourcesUpdates{}, errors.New("too many feed_options")
	}
	seen := map[string]struct{}{}
	outOpts := make([]FeedOption, 0, len(su.FeedOptions))
	for _, opt := range su.FeedOptions {
		key, err := validateFeedKey(opt.Key, "feed_options.key")
		if err != nil {
			return SourcesUpdates{}, err
		}
		switch opt.Field {
		case "url_contains", "max_age_hours", "stop_before_heading", "max_items":
		default:
			return SourcesUpdates{}, fmt.Errorf("unsupported feed_options field: %s", opt.Field)
		}
		dk := key + "\x00" + opt.Field
		if _, dup := seen[dk]; dup {
			return SourcesUpdates{}, fmt.Errorf("duplicate feed_options entry: %s.%s", key, opt.Field)
		}
		seen[dk] = struct{}{}

		isIntField := opt.Field == "max_age_hours" || opt.Field == "max_items"
		var parsedVal any
		switch v := opt.Value.(type) {
		case nil:
			parsedVal = nil
		case int:
			if !isIntField || v <= 0 {
				return SourcesUpdates{}, fmt.Errorf("invalid integer value for %s.%s", key, opt.Field)
			}
			parsedVal = v
		case float64:
			iv := int(v)
			if !isIntField || float64(iv) != v || iv <= 0 {
				return SourcesUpdates{}, fmt.Errorf("invalid numeric value for %s.%s", key, opt.Field)
			}
			parsedVal = iv
		case string:
			if strings.ContainsAny(v, "\x00\r\n") || strings.Contains(v, "<redacted") {
				return SourcesUpdates{}, fmt.Errorf("invalid feed_options string for %s.%s", key, opt.Field)
			}
			trimmed := strings.TrimSpace(v)
			if trimmed == "" {
				parsedVal = nil
			} else if isIntField {
				if !posIntRe.MatchString(trimmed) {
					return SourcesUpdates{}, fmt.Errorf("feed_options %s must be a positive integer", opt.Field)
				}
				n, _ := strconv.Atoi(trimmed)
				parsedVal = n
			} else {
				parsedVal = v
			}
		default:
			return SourcesUpdates{}, fmt.Errorf("invalid feed_options value type for %s.%s", key, opt.Field)
		}
		outOpts = append(outOpts, FeedOption{Key: key, Field: opt.Field, Value: parsedVal})
	}
	return SourcesUpdates{WeatherProvider: su.WeatherProvider, FeedOptions: outOpts}, nil
}

// ParsePlan validates raw structured model JSON into a Plan.
func ParsePlan(raw []byte) (*Plan, error) {
	var p Plan
	if err := json.Unmarshal(raw, &p); err != nil {
		return nil, errors.New("invalid healer JSON output")
	}
	p.Summary = strings.TrimSpace(p.Summary)
	if len(p.Summary) < 1 || len(p.Summary) > 1000 {
		return nil, errors.New("invalid healer summary")
	}
	reps, err := validateReplacements(p.Replacements)
	if err != nil {
		return nil, err
	}
	p.Replacements = reps
	urlMap, err := validateFeedURLUpdates(p.FeedURLUpdates)
	if err != nil {
		return nil, err
	}
	p.FeedURLUpdates = make([]FeedURLUpdate, 0, len(urlMap))
	for k, v := range urlMap {
		p.FeedURLUpdates = append(p.FeedURLUpdates, FeedURLUpdate{Key: k, URL: v})
	}
	sort.Slice(p.FeedURLUpdates, func(i, j int) bool { return p.FeedURLUpdates[i].Key < p.FeedURLUpdates[j].Key })

	su, err := validateSourcesUpdates(p.SourcesUpdates)
	if err != nil {
		return nil, err
	}
	p.SourcesUpdates = su

	if len(p.Edits) > MaxHealerEdits {
		return nil, errors.New("too many healer edits")
	}
	hasStructured := len(p.Replacements) > 0 || len(p.FeedURLUpdates) > 0 ||
		p.SourcesUpdates.WeatherProvider != "" || len(p.SourcesUpdates.FeedOptions) > 0
	if p.Fixable && len(p.Edits) == 0 && !hasStructured {
		return nil, errors.New("fixable healer output must include at least one edit or structured sources update")
	}
	for _, e := range p.Edits {
		if e.Action != "replace" && e.Action != "write" && e.Action != "delete" {
			return nil, fmt.Errorf("invalid healer edit action: %q", e.Action)
		}
	}
	if strings.TrimSpace(p.PRTitle) == "" {
		p.PRTitle = "fix(brief): repair failing feed or data source"
	} else {
		p.PRTitle = guard.SanitizeText(p.PRTitle, 100)
	}
	return &p, nil
}

func originKey(raw string) (string, error) {
	u, err := url.Parse(raw)
	if err != nil {
		return "", err
	}
	scheme := strings.ToLower(u.Scheme)
	port := u.Port()
	if port == "" {
		if scheme == "https" {
			port = "443"
		} else {
			port = "80"
		}
	}
	return fmt.Sprintf("%s://%s:%s", scheme, strings.ToLower(u.Hostname()), port), nil
}

// ResolvedTarget maps an original failing key to its post-fix target key.
type ResolvedTarget struct {
	OldKey string
	Target string
}

// ValidateConfigInvariants enforces that a candidate fix only alters targeted sources,
// never disables weather/surf or modifies unrelated sections/feeds, and declares
// explicit replacements and cross-origin URLs.
func ValidateConfigInvariants(base, cand *ExtractedConfig, targetedKeys []string, reps []Replacement, urlUpdates []FeedURLUpdate) ([]ResolvedTarget, error) {
	explicitURLs, err := validateFeedURLUpdates(urlUpdates)
	if err != nil {
		return nil, err
	}
	if base.Global != cand.Global {
		return nil, errors.New("proposed fix modified global brief settings")
	}
	if !reflect.DeepEqual(base.SectionOrder, cand.SectionOrder) || len(base.Sections) != len(cand.Sections) {
		return nil, errors.New("proposed fix added, removed, or reordered brief sections")
	}
	for secID, oldSec := range base.Sections {
		newSec, ok := cand.Sections[secID]
		if !ok {
			return nil, fmt.Errorf("proposed fix removed section: %s", secID)
		}
		oCopy, nCopy := oldSec, newSec
		oCopy.FeedOrder, nCopy.FeedOrder = nil, nil
		if !reflect.DeepEqual(oCopy, nCopy) {
			return nil, fmt.Errorf("proposed fix modified section settings: %s", secID)
		}
	}

	hasWeather, hasSurf := false, false
	targetedFeeds := map[string]struct{}{}
	for _, k := range targetedKeys {
		switch {
		case strings.HasPrefix(k, "weather:"):
			hasWeather = true
		case strings.HasPrefix(k, "surf:"):
			hasSurf = true
		case strings.HasPrefix(k, "feed:"):
			targetedFeeds[k] = struct{}{}
		case strings.HasPrefix(k, "extract:"):
			targetedFeeds["feed:"+strings.TrimPrefix(k, "extract:")] = struct{}{}
		case strings.HasPrefix(k, "build:"):
		default:
			return nil, fmt.Errorf("unknown target key: %s", k)
		}
	}

	if !hasWeather {
		if base.Weather != cand.Weather {
			return nil, errors.New("proposed fix modified unrelated weather configuration")
		}
	} else {
		if base.Weather.Enabled && !cand.Weather.Enabled {
			return nil, errors.New("proposed fix disabled weather")
		}
		if base.Weather.LocationName != cand.Weather.LocationName ||
			base.Weather.BOMArea != cand.Weather.BOMArea ||
			base.Weather.Latitude != cand.Weather.Latitude ||
			base.Weather.Longitude != cand.Weather.Longitude ||
			base.Weather.Timezone != cand.Weather.Timezone {
			return nil, errors.New("proposed fix altered weather location field")
		}
	}

	if !hasSurf {
		if !reflect.DeepEqual(base.Surf, cand.Surf) {
			return nil, errors.New("proposed fix modified unrelated surf configuration")
		}
	} else {
		if base.Surf.Enabled && !cand.Surf.Enabled {
			return nil, errors.New("proposed fix disabled surf")
		}
		if base.Surf.Title != cand.Surf.Title || base.Surf.Timezone != cand.Surf.Timezone ||
			!reflect.DeepEqual(base.Surf.Spots, cand.Surf.Spots) {
			return nil, errors.New("proposed fix altered surf spots or metadata")
		}
	}

	repMap := map[string]string{}
	usedNew := map[string]struct{}{}
	for _, pair := range reps {
		if !strings.HasPrefix(pair.OldKey, "feed:") || !strings.HasPrefix(pair.NewKey, "feed:") {
			return nil, errors.New("replacements must map feed keys to feed keys")
		}
		if _, ok := targetedFeeds[pair.OldKey]; !ok {
			return nil, fmt.Errorf("cannot replace non-targeted feed: %s", pair.OldKey)
		}
		if _, dup := repMap[pair.OldKey]; dup {
			return nil, fmt.Errorf("duplicate replacement mapping: %s", pair.OldKey)
		}
		if _, dup := usedNew[pair.NewKey]; dup {
			return nil, fmt.Errorf("replacement target used more than once: %s", pair.NewKey)
		}
		oldInfo, inBase := base.Feeds[pair.OldKey]
		_, stillInCand := cand.Feeds[pair.OldKey]
		if !inBase || stillInCand {
			return nil, fmt.Errorf("replacement old_key must be a removed base feed: %s", pair.OldKey)
		}
		newInfo, inCand := cand.Feeds[pair.NewKey]
		_, alreadyInBase := base.Feeds[pair.NewKey]
		if !inCand || alreadyInBase {
			return nil, fmt.Errorf("replacement new_key must be a newly added feed: %s", pair.NewKey)
		}
		if newInfo.Section != oldInfo.Section {
			return nil, fmt.Errorf("replacement feed changed section: %s", pair.NewKey)
		}
		oOrig, _ := originKey(oldInfo.URL)
		nOrig, _ := originKey(newInfo.URL)
		if oOrig != nOrig && explicitURLs[pair.NewKey] != newInfo.URL {
			return nil, fmt.Errorf("cross-origin replacement URL for %s requires explicit feed_url_updates", pair.NewKey)
		}
		if newInfo.MaxItems != nil && *newInfo.MaxItems <= 0 {
			return nil, fmt.Errorf("replacement feed disabled via non-positive max_items: %s", pair.NewKey)
		}
		repMap[pair.OldKey] = pair.NewKey
		usedNew[pair.NewKey] = struct{}{}
	}

	for oldKey, oldInfo := range base.Feeds {
		newInfo, exists := cand.Feeds[oldKey]
		if !exists {
			if _, replaced := repMap[oldKey]; !replaced {
				return nil, fmt.Errorf("proposed fix removed or renamed feed without valid replacement: %s", oldKey)
			}
			continue
		}
		if _, targeted := targetedFeeds[oldKey]; !targeted {
			if !reflect.DeepEqual(oldInfo, newInfo) {
				return nil, fmt.Errorf("proposed fix modified unrelated feed: %s", oldKey)
			}
			continue
		}
		if newInfo.MaxItems != nil && *newInfo.MaxItems <= 0 {
			return nil, fmt.Errorf("targeted feed disabled via non-positive max_items: %s", oldKey)
		}
		oOrig, _ := originKey(oldInfo.URL)
		nOrig, _ := originKey(newInfo.URL)
		if oOrig != nOrig && explicitURLs[oldKey] != newInfo.URL {
			return nil, fmt.Errorf("cross-origin URL change for %s requires explicit feed_url_updates", oldKey)
		}
	}

	for newKey := range cand.Feeds {
		if _, inBase := base.Feeds[newKey]; !inBase {
			if _, ok := usedNew[newKey]; !ok {
				return nil, fmt.Errorf("proposed fix added undeclared feed: %s", newKey)
			}
		}
	}

	for uKey, uURL := range explicitURLs {
		info, ok := cand.Feeds[uKey]
		_, isTargeted := targetedFeeds[uKey]
		_, isRep := usedNew[uKey]
		if !ok || (!isTargeted && !isRep) {
			return nil, fmt.Errorf("feed_url_updates targeted non-failing or unknown feed: %s", uKey)
		}
		if info.URL != uURL {
			return nil, fmt.Errorf("candidate feed URL diverged from feed_url_updates for %s", uKey)
		}
	}

	for secID, oldSec := range base.Sections {
		expectedOrder := make([]string, len(oldSec.FeedOrder))
		for i, fk := range oldSec.FeedOrder {
			if rep, ok := repMap[fk]; ok {
				expectedOrder[i] = rep
			} else {
				expectedOrder[i] = fk
			}
		}
		if !reflect.DeepEqual(cand.Sections[secID].FeedOrder, expectedOrder) {
			return nil, fmt.Errorf("proposed fix reordered feeds in section: %s", secID)
		}
	}

	for fk, info := range cand.Feeds {
		u, err := url.Parse(info.URL)
		if err != nil || u.Hostname() == "" {
			return nil, fmt.Errorf("invalid feed URL in candidate config: %s", fk)
		}
		if u.User != nil || HasSensitiveQueryParams(u.RawQuery) {
			return nil, fmt.Errorf("refusing automated publication: sources.yaml contains credentialed or tokenized URL (%s)", fk)
		}
	}

	resolved := make([]ResolvedTarget, 0, len(targetedKeys))
	for _, k := range targetedKeys {
		var tgt string
		switch {
		case strings.HasPrefix(k, "feed:"):
			tgt = k
			if r, ok := repMap[k]; ok {
				tgt = r
			}
			if _, ok := cand.Feeds[tgt]; !ok {
				return nil, fmt.Errorf("targeted feed missing in candidate config: %s", tgt)
			}
		case strings.HasPrefix(k, "extract:"):
			oldFeed := "feed:" + strings.TrimPrefix(k, "extract:")
			newFeed := oldFeed
			if r, ok := repMap[oldFeed]; ok {
				newFeed = r
			}
			info, ok := cand.Feeds[newFeed]
			if !ok {
				return nil, fmt.Errorf("targeted extractor feed missing: %s", newFeed)
			}
			if info.Mode != "full_web" {
				return nil, fmt.Errorf("targeted extractor feed downgraded from full_web: %s", newFeed)
			}
			tgt = "extract:" + strings.TrimPrefix(newFeed, "feed:")
		case strings.HasPrefix(k, "weather:"):
			if !cand.Weather.Enabled {
				return nil, errors.New("targeted weather disabled")
			}
			tgt = k
		case strings.HasPrefix(k, "surf:"):
			if !cand.Surf.Enabled {
				return nil, errors.New("targeted surf disabled")
			}
			tgt = k
		default:
			tgt = k
		}
		resolved = append(resolved, ResolvedTarget{OldKey: k, Target: tgt})
	}
	return resolved, nil
}

// SourcesSpec is passed to UPDATE_SOURCES_SCRIPT inside offline Docker.
type SourcesSpec struct {
	Replacements    []Replacement     `json:"replacements"`
	FeedURLUpdates  map[string]string `json:"feed_url_updates"`
	WeatherProvider string            `json:"weather_provider"`
	FeedOptions     []FeedOption      `json:"feed_options"`
}

// ApplyStructuredEdits applies scoped edits and structured sources.yaml updates in memory.
func ApplyStructuredEdits(
	baseline map[string][]byte,
	edits []Edit,
	urlUpdates []FeedURLUpdate,
	reps []Replacement,
	su SourcesUpdates,
	yamlUpdater func(rawYAML []byte, spec SourcesSpec) ([]byte, error),
) (updated map[string][]byte, deleted []string, err error) {
	files := make(map[string][]byte, len(baseline))
	for k, v := range baseline {
		files[k] = v
	}
	explicitURLs, err := validateFeedURLUpdates(urlUpdates)
	if err != nil {
		return nil, nil, err
	}
	validReps, err := validateReplacements(reps)
	if err != nil {
		return nil, nil, err
	}
	validSU, err := validateSourcesUpdates(su)
	if err != nil {
		return nil, nil, err
	}

	for _, e := range edits {
		rel, err := ValidateHealerPath(e.Path)
		if err != nil {
			return nil, nil, err
		}
		switch e.Action {
		case "replace":
			cur, ok := files[rel]
			if !ok {
				return nil, nil, fmt.Errorf("cannot replace missing file: %s", rel)
			}
			if bytes.IndexByte(cur, 0) >= 0 || !utf8.Valid(cur) {
				return nil, nil, fmt.Errorf("cannot edit binary/non-UTF-8 file: %s", rel)
			}
			if e.OldText == "" || strings.ContainsRune(e.NewText, 0) || strings.Contains(e.NewText, "<redacted") {
				return nil, nil, fmt.Errorf("invalid replace edit in %s", rel)
			}
			curText := string(cur)
			if cnt := strings.Count(curText, e.OldText); cnt != 1 {
				return nil, nil, fmt.Errorf("replace target in %s matched %d times", rel, cnt)
			}
			files[rel] = []byte(strings.Replace(curText, e.OldText, e.NewText, 1))
		case "write":
			if strings.ContainsRune(e.NewText, 0) || strings.Contains(e.NewText, "<redacted") {
				return nil, nil, fmt.Errorf("invalid write edit in %s", rel)
			}
			files[rel] = []byte(e.NewText)
		case "delete":
			cur, ok := files[rel]
			if !ok || bytes.IndexByte(cur, 0) >= 0 {
				return nil, nil, fmt.Errorf("cannot delete missing or binary file: %s", rel)
			}
			delete(files, rel)
		default:
			return nil, nil, fmt.Errorf("unsupported action: %s", e.Action)
		}
	}

	if len(explicitURLs) > 0 || len(validReps) > 0 || validSU.WeatherProvider != "" || len(validSU.FeedOptions) > 0 {
		rawYAML, ok := files["kindle-brief/sources.yaml"]
		if !ok {
			return nil, nil, errors.New("cannot apply structured sources.yaml updates without kindle-brief/sources.yaml")
		}
		if yamlUpdater == nil {
			return nil, nil, errors.New("missing YAML updater for structured sources.yaml updates")
		}
		newYAML, err := yamlUpdater(rawYAML, SourcesSpec{
			Replacements:    validReps,
			FeedURLUpdates:  explicitURLs,
			WeatherProvider: validSU.WeatherProvider,
			FeedOptions:     validSU.FeedOptions,
		})
		if err != nil {
			return nil, nil, err
		}
		files["kindle-brief/sources.yaml"] = newYAML
	}

	updated = map[string][]byte{}
	totalBytes := 0
	for rel, data := range files {
		if orig, ok := baseline[rel]; !ok || !bytes.Equal(orig, data) {
			if _, err := ValidateHealerPath(rel); err != nil {
				return nil, nil, err
			}
			if bytes.IndexByte(data, 0) >= 0 || !utf8.Valid(data) {
				return nil, nil, fmt.Errorf("healer wrote binary/non-UTF-8 content: %s", rel)
			}
			if rel == "kindle-brief/sources.yaml" && TextHasCredentialedURL(string(data)) {
				return nil, nil, errors.New("refusing automated publication: sources.yaml contains credentialed or tokenized URL")
			}
			totalBytes += len(data)
			if totalBytes > guard.MaxPayloadBytes {
				return nil, nil, errors.New("healer edits exceed maximum allowed size")
			}
			updated[rel] = data
		}
	}
	for rel := range baseline {
		if _, ok := files[rel]; !ok {
			if _, err := ValidateHealerPath(rel); err != nil {
				return nil, nil, err
			}
			deleted = append(deleted, rel)
		}
	}
	sort.Strings(deleted)
	if len(updated) == 0 && len(deleted) == 0 {
		return nil, nil, errors.New("healer produced no file changes")
	}
	hasProd := false
	for rel := range updated {
		if strings.HasPrefix(rel, "kindle-brief/") {
			hasProd = true
			break
		}
	}
	for _, rel := range deleted {
		if strings.HasPrefix(rel, "kindle-brief/") {
			hasProd = true
			break
		}
	}
	if !hasProd {
		return nil, nil, errors.New("healer must modify production kindle-brief files, not tests only")
	}
	return updated, deleted, nil
}

func redactParsedJSON(v any) any {
	switch x := v.(type) {
	case map[string]any:
		out := make(map[string]any, len(x))
		for k, val := range x {
			if IsSensitiveQueryKey(k) {
				out[k] = "<redacted>"
			} else {
				out[k] = redactParsedJSON(val)
			}
		}
		return out
	case []any:
		out := make([]any, len(x))
		for i, item := range x {
			out[i] = redactParsedJSON(item)
		}
		return out
	case string:
		compact := strings.Join(strings.Fields(x), " ")
		low := strings.ToLower(compact)
		if strings.HasPrefix(low, "http://") || strings.HasPrefix(low, "https://") ||
			strings.HasPrefix(low, "ftp://") || strings.HasPrefix(low, "ftps://") {
			return redactSingleURL(compact)
		}
		return RedactSensitiveURLs(x)
	default:
		return v
	}
}

// SanitizeDecodedSources redacts URLs and sensitive keys in a decoded sources.yaml object.
func SanitizeDecodedSources(decoded any) (string, error) {
	redacted := redactParsedJSON(decoded)
	raw, err := json.MarshalIndent(redacted, "", "  ")
	if err != nil {
		return "", err
	}
	return string(raw), nil
}

// BuildContext creates the healer prompt context with a redacted JSON snapshot of
// sources.yaml and credential-redacted Python source files.
func BuildContext(baseline map[string][]byte, failures []Failure, decodedSources any) string {
	var buf strings.Builder
	buf.WriteString("=== PERSISTENT KINDLE-BRIEF FAILURES ===\n")
	for _, f := range failures {
		buf.WriteString(FormatDiagnosticLine(f))
		buf.WriteByte('\n')
	}

	ordered := []string{
		"kindle-brief/sources.yaml",
		"kindle-brief/brief/config.py",
		"kindle-brief/brief/epub_builder.py",
		"kindle-brief/brief/fetch.py",
		"kindle-brief/brief/organize.py",
		"tests/test_suite.py",
	}
	for _, rel := range ordered {
		data, ok := baseline[rel]
		if !ok || bytes.IndexByte(data, 0) >= 0 {
			continue
		}
		var header, body string
		if rel == "kindle-brief/sources.yaml" {
			if decodedSources == nil {
				continue
			}
			sanitized, err := SanitizeDecodedSources(decodedSources)
			if err != nil {
				continue
			}
			header = "=== REDACTED JSON SNAPSHOT (do not use edits[] on this file; update via replacements, feed_url_updates, and sources_updates): kindle-brief/sources.yaml ==="
			body = sanitized
		} else {
			if !utf8.Valid(data) {
				continue
			}
			header = "=== FILE: " + rel + " ==="
			body = RedactCredentialedURLs(string(data))
		}
		sec := "\n" + header + "\n" + body + "\n"
		if buf.Len()+len(sec) > MaxContextSize {
			continue
		}
		buf.WriteString(sec)
	}
	return buf.String()
}
