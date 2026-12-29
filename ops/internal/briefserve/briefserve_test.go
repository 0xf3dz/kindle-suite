package briefserve

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

func TestValidateHelpers(t *testing.T) {
	goodTok := strings.Repeat("a", 40)
	if err := ValidateToken(goodTok); err != nil {
		t.Fatalf("expected valid token, got %v", err)
	}
	for _, bad := range []string{"", "short", strings.Repeat("a", 129), strings.Repeat("a", 32) + " "} {
		if err := ValidateToken(bad); err == nil {
			t.Fatalf("expected error for token %q", bad)
		}
	}

	if !ValidateIssueFilename("Daily-Brief-2026-12-29.epub") {
		t.Fatal("expected valid issue filename")
	}
	for _, bad := range []string{"../Daily-Brief-2026-12-29.epub", "Daily-Brief-2026-12-29.txt", "other.epub"} {
		if ValidateIssueFilename(bad) {
			t.Fatalf("expected invalid issue filename: %q", bad)
		}
	}

	cfg, sub, err := ValidatePluginConfig(PluginConfig{
		URL:   "https://news.example.org/brief/",
		Token: goodTok,
		Dir:   "/mnt/us/news/",
		Keep:  7,
	})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if cfg.URL != "https://news.example.org/brief" || cfg.Dir != "/mnt/us/news" || sub != "news" {
		t.Fatalf("unexpected normalized config: %+v sub=%q", cfg, sub)
	}

	for _, bad := range []PluginConfig{
		{URL: "http://news.example.org/brief", Token: goodTok, Dir: "/mnt/us/news", Keep: 7},
		{URL: "https://user:pass@news.example.org/brief", Token: goodTok, Dir: "/mnt/us/news", Keep: 7},
		{URL: "https://news.example.org/brief?x=1", Token: goodTok, Dir: "/mnt/us/news", Keep: 7},
		{URL: "https://news.example.org/brief", Token: goodTok, Dir: "/etc/news", Keep: 7},
		{URL: "https://news.example.org/brief", Token: goodTok, Dir: "/mnt/us/../etc", Keep: 7},
		{URL: "https://news.example.org/brief", Token: goodTok, Dir: "/mnt/us/news/.", Keep: 7},
		{URL: "https://news.example.org/brief", Token: goodTok, Dir: "/mnt/us/news", Keep: -1},
	} {
		if _, _, err := ValidatePluginConfig(bad); err == nil {
			t.Fatalf("expected error for invalid config %+v", bad)
		}
	}
}

func TestHandlerAuthLatestAndDownload(t *testing.T) {
	dir := t.TempDir()
	token := strings.Repeat("b", 40)
	h := NewHandler(dir, token)

	// Missing / wrong auth -> 401.
	req := httptest.NewRequest(http.MethodGet, "/brief/latest.json", nil)
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("expected 401, got %d", rec.Code)
	}

	req = httptest.NewRequest(http.MethodPost, "/brief/latest.json", nil)
	req.Header.Set("Authorization", "Bearer "+token)
	rec = httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusMethodNotAllowed {
		t.Fatalf("expected 405, got %d", rec.Code)
	}

	// Empty dir -> 404.
	req = httptest.NewRequest(http.MethodGet, "/brief/latest.json", nil)
	req.Header.Set("Authorization", "Bearer "+token)
	rec = httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusNotFound {
		t.Fatalf("expected 404 for empty dir, got %d", rec.Code)
	}

	// Write two real issues, an unrelated file, and a newer symlink that must be ignored.
	oldData := []byte("PK\x03\x04OLD_ISSUE")
	newData := []byte("PK\x03\x04NEW_ISSUE_BYTES")
	secretFile := filepath.Join(t.TempDir(), "secret.txt")
	if err := os.WriteFile(secretFile, []byte("topsecret"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "Daily-Brief-2026-12-27.epub"), oldData, 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "Daily-Brief-2026-12-29.epub"), newData, 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "notes.txt"), []byte("ignore me"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(secretFile, filepath.Join(dir, "Daily-Brief-2099-01-01.epub")); err != nil {
		t.Fatal(err)
	}

	// Latest picks 2026-12-29, skipping the 2099 symlink.
	req = httptest.NewRequest(http.MethodGet, "/brief/latest.json", nil)
	req.Header.Set("Authorization", "Bearer "+token)
	rec = httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d: %s", rec.Code, rec.Body.String())
	}
	if rec.Header().Get("Cache-Control") != "no-store" {
		t.Fatalf("expected Cache-Control: no-store, got %q", rec.Header().Get("Cache-Control"))
	}
	var meta IssueMeta
	if err := json.Unmarshal(rec.Body.Bytes(), &meta); err != nil {
		t.Fatal(err)
	}
	sum := sha256.Sum256(newData)
	wantHash := hex.EncodeToString(sum[:])
	if meta.Filename != "Daily-Brief-2026-12-29.epub" || meta.SHA256 != wantHash || meta.Size != int64(len(newData)) {
		t.Fatalf("unexpected meta: %+v", meta)
	}

	// Download regular issue.
	req = httptest.NewRequest(http.MethodGet, "/brief/issues/Daily-Brief-2026-12-29.epub", nil)
	req.Header.Set("Authorization", "Bearer "+token)
	rec = httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK || string(rec.Body.Bytes()) != string(newData) {
		t.Fatalf("unexpected download response: code=%d body=%q", rec.Code, rec.Body.String())
	}

	// Symlink and traversal must be rejected.
	for _, badPath := range []string{
		"/brief/issues/Daily-Brief-2099-01-01.epub",
		"/brief/issues/notes.txt",
		"/brief/issues/../secret.txt",
	} {
		req = httptest.NewRequest(http.MethodGet, badPath, nil)
		req.Header.Set("Authorization", "Bearer "+token)
		rec = httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		if rec.Code != http.StatusNotFound {
			t.Fatalf("expected 404 for %s, got %d", badPath, rec.Code)
		}
	}
}

func TestInstallPluginDeploysAndPreservesConfig(t *testing.T) {
	kindleRoot := t.TempDir()
	if err := os.MkdirAll(filepath.Join(kindleRoot, "koreader"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(kindleRoot, "koreader", "reader.lua"), []byte("-- reader"), 0o644); err != nil {
		t.Fatal(err)
	}

	pluginDir := filepath.Join("..", "..", "..", "koreader", "dailybrief.koplugin")
	localRunner := func(ctx context.Context, host, remoteScript string, tarStream io.Reader) error {
		if host != "kindle" {
			t.Fatalf("unexpected host: %s", host)
		}
		script := strings.Replace(remoteScript, "cd /mnt/us\n", "cd .\n", 1)
		cmd := exec.CommandContext(ctx, "sh", "-c", script)
		cmd.Dir = kindleRoot
		cmd.Stdin = tarStream
		out, err := cmd.CombinedOutput()
		if err != nil {
			t.Fatalf("local shell runner failed: %v (%s)", err, string(out))
		}
		return nil
	}

	cfg := &PluginConfig{
		URL:   "https://news.example.org/brief/",
		Token: strings.Repeat("c", 40),
		Dir:   "/mnt/us/news",
		Keep:  7,
	}
	if err := InstallPlugin(context.Background(), "kindle", pluginDir, cfg, localRunner); err != nil {
		t.Fatalf("InstallPlugin with config failed: %v", err)
	}
	// Re-install without config must preserve existing daily_brief.json.
	if err := InstallPlugin(context.Background(), "kindle", pluginDir, nil, localRunner); err != nil {
		t.Fatalf("InstallPlugin without config failed: %v", err)
	}

	for _, f := range []string{"_meta.lua", "dailybrief_service.lua", "main.lua"} {
		if _, err := os.Stat(filepath.Join(kindleRoot, "koreader", "plugins", "dailybrief.koplugin", f)); err != nil {
			t.Fatalf("missing deployed plugin file %s: %v", f, err)
		}
	}
	if fi, err := os.Stat(filepath.Join(kindleRoot, "news")); err != nil || !fi.IsDir() {
		t.Fatalf("expected news directory to be created: %v", err)
	}
	rawCfg, err := os.ReadFile(filepath.Join(kindleRoot, "koreader", "settings", "daily_brief.json"))
	if err != nil {
		t.Fatalf("missing daily_brief.json: %v", err)
	}
	var gotCfg PluginConfig
	if err := json.Unmarshal(rawCfg, &gotCfg); err != nil {
		t.Fatal(err)
	}
	if gotCfg.URL != "https://news.example.org/brief" || gotCfg.Token != cfg.Token || gotCfg.Dir != "/mnt/us/news" || gotCfg.Keep != 7 {
		t.Fatalf("unexpected stored config: %+v", gotCfg)
	}
	leftovers, _ := filepath.Glob(filepath.Join(kindleRoot, ".dailybrief-*"))
	if len(leftovers) != 0 {
		t.Fatalf("unexpected staging leftovers: %v", leftovers)
	}
}
