package healer

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/0xf3dz/kindle-suite/ops/internal/ghapi"
)

func intPtr(v int) *int { return &v }

func TestPublicIPEgressAndRedaction(t *testing.T) {
	for _, bad := range []string{
		"127.0.0.1", "10.0.0.1", "172.16.0.1", "192.168.1.1",
		"169.254.169.254", "100.64.0.1", "::1", "fe80::1", "fc00::1",
	} {
		if IsPublicIP(bad) {
			t.Errorf("expected %s to be blocked as non-public", bad)
		}
	}
	if !IsPublicIP("93.184.216.34") {
		t.Error("expected 93.184.216.34 to be public")
	}

	ctx := context.Background()
	for _, badURL := range []string{
		"file:///etc/passwd",
		"https://user:pass@example.com/feed",
		"https://example.com/feed?api_key=TOPSECRET",
		"https://example.com/feed?api-key=DASHSECRET",
	} {
		if _, err := FetchPublicURL(ctx, badURL, FetchOptions{}); err == nil {
			t.Errorf("expected FetchPublicURL(%q) to fail", badURL)
		}
	}

	// Trickling HTTP server aborts at wall-clock deadline.
	stopCh := make(chan struct{})
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		flusher, _ := w.(http.Flusher)
		w.WriteHeader(http.StatusOK)
		for range 50 {
			select {
			case <-stopCh:
				return
			case <-r.Context().Done():
				return
			case <-time.After(40 * time.Millisecond):
				_, _ = w.Write([]byte("chunk"))
				if flusher != nil {
					flusher.Flush()
				}
			}
		}
	}))
	defer func() {
		close(stopCh)
		srv.Close()
	}()

	start := time.Now()
	_, err := FetchPublicURL(ctx, srv.URL, FetchOptions{
		Timeout:     180 * time.Millisecond,
		ResolveFunc: func(context.Context, string) ([]string, error) { return []string{"127.0.0.1"}, nil },
	})
	if err == nil || !strings.Contains(err.Error(), "deadline") {
		t.Fatalf("expected deadline error, got %v", err)
	}
	if time.Since(start) > time.Second {
		t.Fatalf("wall-clock deadline took too long: %s", time.Since(start))
	}

	// Credentialed URL redaction preserves public Open-Meteo URLs in .py context while redacting secrets.
	code := `W = "https://api.open-meteo.com/v1/forecast"` + "\n" +
		`S = "https://u:SECRET99@api.example.test/v1?api_key=TOK99"` + "\n"
	red := RedactCredentialedURLs(code)
	if !strings.Contains(red, "https://api.open-meteo.com/v1/forecast") {
		t.Errorf("public URL should be preserved: %s", red)
	}
	if strings.Contains(red, "SECRET99") || strings.Contains(red, "TOK99") {
		t.Errorf("secrets leaked in RedactCredentialedURLs: %s", red)
	}
}

func TestStreaksSMTPPrivacyAndPendingAlerts(t *testing.T) {
	st := &State{}
	code403 := 403
	day1 := &HealthReport{
		Timestamp: "2026-12-25T19:00:00Z", OK: true,
		Failures: []Failure{{Key: "feed:local:ABC", Kind: "feed", Source: "ABC", ErrorClass: "HTTPStatusError", StatusCode: &code403}},
	}
	act, changed := UpdateStreaks(day1, st, 2, 86400, 1000)
	if !changed || len(act) != 0 || st.Streaks["feed:local:ABC"] != 1 {
		t.Fatalf("day1 unexpected: act=%v changed=%v streaks=%v", act, changed, st.Streaks)
	}
	// Dry-run never mutates streaks.
	dry := &HealthReport{Timestamp: "2026-12-25T20:00:00Z", DryRun: true, Failures: day1.Failures}
	if act, ch := UpdateStreaks(dry, st, 2, 86400, 1100); ch || len(act) != 0 {
		t.Fatalf("dry_run mutated state: act=%v ch=%v", act, ch)
	}
	day2 := &HealthReport{Timestamp: "2026-12-26T19:00:00Z", OK: true, Failures: day1.Failures}
	act, changed = UpdateStreaks(day2, st, 2, 86400, 2000)
	if !changed || len(act) != 1 || act[0].Key != "feed:local:ABC" || act[0].Streak != 2 {
		t.Fatalf("day2 unexpected: act=%v", act)
	}

	// SMTP delivery alert allowlists only safe error classes and never leaks raw keys/emails.
	code550 := 550
	badSMTP := Failure{
		Key: "delivery:LEAK_KEY", Kind: "delivery", Source: "LEAK_SRC",
		ErrorClass: "Custom_secret@kindle.com", StatusCode: &code550, Streak: 1,
	}
	line := FormatDeliveryAlertLine(badSMTP)
	if !strings.Contains(line, "error_class=SMTPError") || strings.Contains(line, "LEAK_") || strings.Contains(line, "kindle.com") {
		t.Fatalf("SMTP alert leaked fields: %s", line)
	}

	// Transient 502 queues pending_alerts and sets cooldown only after retry succeeds.
	calls := 0
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls++
		if calls == 1 {
			http.Error(w, "bad gateway", http.StatusBadGateway)
			return
		}
		w.WriteHeader(http.StatusCreated)
		_, _ = w.Write([]byte(`{"number":9}`))
	}))
	defer srv.Close()
	c := ghapi.New("tok")
	c.BaseURL = srv.URL

	smtpState := &State{}
	smtpHealth := &HealthReport{
		Timestamp:  "2026-12-28T19:00:00Z",
		FatalError: &Failure{Key: "delivery:smtp", Kind: "delivery", Source: "smtp", ErrorClass: "SMTPRecipientsRefused", StatusCode: &code550},
	}
	opts := Options{Repo: "owner/project", Client: c, Now: 4000}
	if !HealFromHealth(context.Background(), opts, smtpHealth, smtpState) {
		t.Fatal("expected state change on queued SMTP alert")
	}
	if len(smtpState.PendingAlerts) != 1 || smtpState.Cooldowns["delivery:smtp"] != 0 {
		t.Fatalf("expected queued alert without cooldown: %+v", smtpState)
	}
	opts.Now = 4060
	if !HealFromHealth(context.Background(), opts, smtpHealth, smtpState) {
		t.Fatal("expected pending alert flush on retry")
	}
	if len(smtpState.PendingAlerts) != 0 || smtpState.Cooldowns["delivery:smtp"] != 4060 {
		t.Fatalf("expected flushed alert with cooldown: %+v", smtpState)
	}

	// Regression: DeferredFailures with nil Cooldowns and unchanged health timestamp must not panic.
	errSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Error(w, "api error", http.StatusBadGateway)
	}))
	defer errSrv.Close()
	errClient := ghapi.New("tok")
	errClient.BaseURL = errSrv.URL
	nilMapState := &State{
		LastTimestamp: "2026-12-28T19:00:00Z",
		Streaks:       map[string]int{"weather:bom": 2},
		Cooldowns:     nil,
		DeferredFailures: []Failure{
			{Key: "weather:bom", Kind: "weather", Source: "bom", ErrorClass: "RuntimeError", Streak: 2},
		},
	}
	sameHealth := &HealthReport{Timestamp: "2026-12-28T19:00:00Z", OK: true}
	if !HealFromHealth(context.Background(), Options{Repo: "owner/project", Client: errClient, Now: 5000}, sameHealth, nilMapState) {
		t.Fatal("expected deferred failure error path to record cooldown and pending alert")
	}
	if nilMapState.Cooldowns["weather:bom"] != 5000 || len(nilMapState.PendingAlerts) != 1 {
		t.Fatalf("expected cooldown + queued alert without panic: %+v", nilMapState)
	}
}

func TestConfigInvariantsAndIdempotentStructuredPlan(t *testing.T) {
	base := &ExtractedConfig{
		Global:       GlobalConfig{Title: "Brief", Timezone: "UTC", DefaultMaxAgeHours: 36, TotalWordBudget: 7500, DedupeJaccardThreshold: 0.55},
		SectionOrder: []string{"local"},
		Sections: map[string]SectionConfig{
			"local": {Title: "Local", Mode: "lead", MaxItems: 8, SortBy: "published", FeedOrder: []string{"feed:local:ABC", "feed:local:SBS"}},
		},
		Weather: WeatherConfig{Enabled: true, Provider: "bom", LocationName: "Redcliffe", BOMArea: "QLD_PT148", Latitude: -27.2, Longitude: 153.1, Timezone: "UTC"},
		Surf:    SurfConfig{Enabled: true, Title: "Surf", Timezone: "UTC", Spots: []SurfSpot{{Name: "Alex", Latitude: -26.6, Longitude: 153.1}}},
		Feeds: map[string]FeedConfig{
			"feed:local:ABC": {Section: "local", Mode: "lead", Name: "ABC", URL: "https://abc.test/rss.xml?hl=en-AU", MaxItems: intPtr(3)},
			"feed:local:SBS": {Section: "local", Mode: "lead", Name: "SBS", URL: "https://sbs.test/rss", MaxItems: intPtr(3)},
		},
	}

	// Cross-origin repair sharing /rss.xml + hl=en-AU AND max_items=nil passes with explicit feed_url_updates.
	cand := *base
	cand.Feeds = map[string]FeedConfig{
		"feed:local:ABC": {Section: "local", Mode: "lead", Name: "ABC", URL: "https://news.google.com/rss.xml?hl=en-AU", MaxItems: nil},
		"feed:local:SBS": base.Feeds["feed:local:SBS"],
	}
	res, err := ValidateConfigInvariants(base, &cand, []string{"feed:local:ABC"}, nil, []FeedURLUpdate{
		{Key: "feed:local:ABC", URL: "https://news.google.com/rss.xml?hl=en-AU"},
	})
	if err != nil || len(res) != 1 || res[0].Target != "feed:local:ABC" {
		t.Fatalf("valid cross-origin repair rejected: res=%v err=%v", res, err)
	}

	// Missing explicit feed_url_updates on cross-origin change is rejected.
	if _, err := ValidateConfigInvariants(base, &cand, []string{"feed:local:ABC"}, nil, nil); err == nil {
		t.Fatal("expected cross-origin change without feed_url_updates to fail")
	}

	// Disabling feed via max_items=0 is rejected.
	zeroCand := cand
	zeroCand.Feeds = map[string]FeedConfig{
		"feed:local:ABC": {Section: "local", Mode: "lead", Name: "ABC", URL: "https://abc.test/rss.xml?hl=en-AU", MaxItems: intPtr(0)},
		"feed:local:SBS": base.Feeds["feed:local:SBS"],
	}
	if _, err := ValidateConfigInvariants(base, &zeroCand, []string{"feed:local:ABC"}, nil, nil); err == nil {
		t.Fatal("expected max_items=0 to fail")
	}

	// ParsePlan -> ApplyStructuredEdits is idempotent for cleared ("") and integer feed_options.
	rawPlan, _ := json.Marshal(map[string]any{
		"fixable":          true,
		"summary":          "Update feed options",
		"pr_title":         "fix(brief): ABC feed",
		"replacements":     []any{},
		"feed_url_updates": []any{map[string]string{"key": "feed:local:ABC", "url": "https://fixed.example/rss.xml"}},
		"sources_updates": map[string]any{
			"weather_provider": "open-meteo",
			"feed_options": []any{
				map[string]string{"key": "feed:local:ABC", "field": "url_contains", "value": ""},
				map[string]string{"key": "feed:local:ABC", "field": "max_age_hours", "value": "72"},
				map[string]string{"key": "feed:local:ABC", "field": "max_items", "value": "4"},
			},
		},
		"edits": []any{},
	})
	plan, err := ParsePlan(rawPlan)
	if err != nil {
		t.Fatalf("ParsePlan failed: %v", err)
	}
	var gotSpec SourcesSpec
	upd, _, err := ApplyStructuredEdits(
		map[string][]byte{"kindle-brief/sources.yaml": []byte("title: Brief\n")},
		plan.Edits, plan.FeedURLUpdates, plan.Replacements, plan.SourcesUpdates,
		func(raw []byte, spec SourcesSpec) ([]byte, error) {
			gotSpec = spec
			return []byte("title: Brief\nupdated: true\n"), nil
		},
	)
	if err != nil || string(upd["kindle-brief/sources.yaml"]) == "" {
		t.Fatalf("ApplyStructuredEdits failed: %v", err)
	}
	if gotSpec.WeatherProvider != "open-meteo" || len(gotSpec.FeedOptions) != 3 ||
		gotSpec.FeedOptions[0].Value != nil || gotSpec.FeedOptions[1].Value != 72 || gotSpec.FeedOptions[2].Value != 4 {
		t.Fatalf("unexpected SourcesSpec: %+v", gotSpec)
	}
}
