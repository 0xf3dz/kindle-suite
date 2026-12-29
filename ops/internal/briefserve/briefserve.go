package briefserve

import (
	"archive/tar"
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"
)

const (
	MaxEPUBBytes = 25 * 1024 * 1024
	DefaultPort  = 8792
)

var (
	tokenRe     = regexp.MustCompile(`^[a-zA-Z0-9_-]{32,128}$`)
	issueNameRe = regexp.MustCompile(`^Daily-Brief-\d{4}-\d{2}-\d{2}\.epub$`)
	newsSubRe   = regexp.MustCompile(`^[a-zA-Z0-9._-]+(?:/[a-zA-Z0-9._-]+)*$`)
)

// IssueMeta describes the latest Daily Brief EPUB served to KOReader.
type IssueMeta struct {
	Filename string `json:"filename"`
	SHA256   string `json:"sha256"`
	Size     int64  `json:"size"`
}

// PluginConfig matches koreader/settings/daily_brief.json on the Kindle.
type PluginConfig struct {
	URL   string `json:"url"`
	Token string `json:"token"`
	Dir   string `json:"dir"`
	Keep  int    `json:"keep"`
}

// ValidateToken verifies BRIEF_TOKEN is 32-128 URL-safe characters.
func ValidateToken(tok string) error {
	if !tokenRe.MatchString(tok) {
		return errors.New("set BRIEF_TOKEN to a random token of 32-128 URL-safe characters")
	}
	return nil
}

// ValidateIssueFilename checks that name strictly matches Daily-Brief-YYYY-MM-DD.epub.
func ValidateIssueFilename(name string) bool {
	return issueNameRe.MatchString(name)
}

func readRegularIssue(dir, name string) (data []byte, meta *IssueMeta, err error) {
	if !ValidateIssueFilename(name) {
		return nil, nil, errors.New("invalid issue filename")
	}
	full := filepath.Join(dir, name)
	fi, err := os.Lstat(full)
	if err != nil {
		return nil, nil, err
	}
	if !fi.Mode().IsRegular() {
		return nil, nil, errors.New("issue is not a regular file")
	}
	if fi.Size() <= 0 || fi.Size() > MaxEPUBBytes {
		return nil, nil, errors.New("issue size out of bounds")
	}
	f, err := os.Open(full)
	if err != nil {
		return nil, nil, err
	}
	defer f.Close()
	openFi, err := f.Stat()
	if err != nil || !os.SameFile(fi, openFi) || !openFi.Mode().IsRegular() {
		return nil, nil, errors.New("issue changed or is not a regular file")
	}
	raw, err := io.ReadAll(io.LimitReader(f, MaxEPUBBytes+1))
	if err != nil {
		return nil, nil, err
	}
	if int64(len(raw)) == 0 || int64(len(raw)) > MaxEPUBBytes {
		return nil, nil, errors.New("issue size out of bounds")
	}
	sum := sha256.Sum256(raw)
	return raw, &IssueMeta{
		Filename: name,
		SHA256:   hex.EncodeToString(sum[:]),
		Size:     int64(len(raw)),
	}, nil
}

// LatestIssue returns metadata for the newest regular Daily-Brief-YYYY-MM-DD.epub in dir.
func LatestIssue(dir string) (*IssueMeta, error) {
	entries, err := os.ReadDir(dir)
	if err != nil {
		return nil, err
	}
	var names []string
	for _, e := range entries {
		if ValidateIssueFilename(e.Name()) {
			names = append(names, e.Name())
		}
	}
	if len(names) == 0 {
		return nil, os.ErrNotExist
	}
	sort.Sort(sort.Reverse(sort.StringSlice(names)))
	for _, name := range names {
		_, meta, err := readRegularIssue(dir, name)
		if err == nil {
			return meta, nil
		}
	}
	return nil, os.ErrNotExist
}

// NewHandler builds the authenticated loopback HTTP handler for KOReader Daily Brief sync.
// Supports:
//   - GET /brief/latest.json
//   - GET /brief/issues/<Daily-Brief-YYYY-MM-DD.epub>
func NewHandler(dir, token string) http.Handler {
	expectedAuth := []byte("Bearer " + token)
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet {
			http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
			return
		}
		gotAuth := []byte(r.Header.Get("Authorization"))
		if subtle.ConstantTimeCompare(gotAuth, expectedAuth) != 1 {
			http.Error(w, "unauthorized", http.StatusUnauthorized)
			return
		}

		w.Header().Set("Cache-Control", "no-store")

		switch {
		case r.URL.Path == "/brief/latest.json" || r.URL.Path == "/latest.json":
			meta, err := LatestIssue(dir)
			if err != nil {
				if errors.Is(err, os.ErrNotExist) {
					http.Error(w, "no brief issues available", http.StatusNotFound)
					return
				}
				http.Error(w, "failed to read issues", http.StatusInternalServerError)
				return
			}
			body, err := json.Marshal(meta)
			if err != nil {
				http.Error(w, "encode error", http.StatusInternalServerError)
				return
			}
			w.Header().Set("Content-Type", "application/json")
			w.Header().Set("Content-Length", strconv.Itoa(len(body)))
			_, _ = w.Write(body)

		case strings.HasPrefix(r.URL.Path, "/brief/issues/") || strings.HasPrefix(r.URL.Path, "/issues/"):
			name := strings.TrimPrefix(r.URL.Path, "/brief/issues/")
			name = strings.TrimPrefix(name, "/issues/")
			if !ValidateIssueFilename(name) {
				http.Error(w, "not found", http.StatusNotFound)
				return
			}
			raw, _, err := readRegularIssue(dir, name)
			if err != nil {
				if errors.Is(err, os.ErrNotExist) {
					http.Error(w, "not found", http.StatusNotFound)
					return
				}
				http.Error(w, "unavailable", http.StatusNotFound)
				return
			}
			w.Header().Set("Content-Type", "application/epub+zip")
			w.Header().Set("Content-Length", strconv.Itoa(len(raw)))
			_, _ = w.Write(raw)

		default:
			http.Error(w, "not found", http.StatusNotFound)
		}
	})
}

// Serve binds strictly to 127.0.0.1:<port> behind an HTTPS reverse proxy.
func Serve(ctx context.Context, port int, dir, token string) error {
	if err := ValidateToken(token); err != nil {
		return err
	}
	if port <= 0 || port > 65535 {
		return fmt.Errorf("invalid port: %d", port)
	}
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	srv := &http.Server{
		Addr:              fmt.Sprintf("127.0.0.1:%d", port),
		Handler:           NewHandler(dir, token),
		ReadHeaderTimeout: 10 * time.Second,
		WriteTimeout:      60 * time.Second,
		IdleTimeout:       30 * time.Second,
	}
	go func() {
		<-ctx.Done()
		shutCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = srv.Shutdown(shutCtx)
	}()
	if err := srv.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
		return err
	}
	return nil
}

// ValidatePluginConfig validates HTTPS endpoint, token, Kindle /mnt/us target dir, and keep count.
func ValidatePluginConfig(cfg PluginConfig) (PluginConfig, string, error) {
	u, err := url.Parse(strings.TrimRight(strings.TrimSpace(cfg.URL), "/"))
	if err != nil || strings.ToLower(u.Scheme) != "https" || u.Hostname() == "" ||
		u.User != nil || u.RawQuery != "" || u.Fragment != "" {
		return PluginConfig{}, "", errors.New("expected HTTPS base URL without credentials, query, or fragment")
	}
	if err := ValidateToken(cfg.Token); err != nil {
		return PluginConfig{}, "", err
	}
	targetDir := strings.TrimRight(strings.TrimSpace(cfg.Dir), "/")
	if targetDir == "" {
		targetDir = "/mnt/us/news"
	}
	if !strings.HasPrefix(targetDir, "/mnt/us/") {
		return PluginConfig{}, "", errors.New("Kindle target dir must live under /mnt/us/ (e.g. /mnt/us/news)")
	}
	sub := strings.TrimPrefix(targetDir, "/mnt/us/")
	if !newsSubRe.MatchString(sub) {
		return PluginConfig{}, "", fmt.Errorf("unsafe Kindle target directory: %q", targetDir)
	}
	for _, seg := range strings.Split(sub, "/") {
		if seg == "" || seg == "." || seg == ".." {
			return PluginConfig{}, "", fmt.Errorf("unsafe Kindle target directory: %q", targetDir)
		}
	}
	keep := cfg.Keep
	if keep < 0 {
		return PluginConfig{}, "", errors.New("keep count must be non-negative")
	}
	return PluginConfig{
		URL:   u.String(),
		Token: cfg.Token,
		Dir:   targetDir,
		Keep:  keep,
	}, sub, nil
}

// SSHRunner executes an SSH transfer command receiving a tar stream on stdin (injectable for tests).
type SSHRunner func(ctx context.Context, host, remoteScript string, tarStream io.Reader) error

func defaultSSHRunner(ctx context.Context, host, remoteScript string, tarStream io.Reader) error {
	cmd := exec.CommandContext(ctx, "ssh", "-T", "-o", "BatchMode=yes", "--", host, remoteScript)
	cmd.Stdin = tarStream
	out, err := cmd.CombinedOutput()
	if err != nil {
		return fmt.Errorf("Kindle transfer failed: %s", strings.TrimSpace(string(out)))
	}
	return nil
}

// InstallPlugin deploys koreader/dailybrief.koplugin/*.lua and optional settings/daily_brief.json
// to KOReader over SSH and creates the target news folder under /mnt/us/.
func InstallPlugin(ctx context.Context, host, pluginDir string, cfg *PluginConfig, runner SSHRunner) error {
	if runner == nil {
		runner = defaultSSHRunner
	}
	entries, err := os.ReadDir(pluginDir)
	if err != nil {
		return fmt.Errorf("read plugin dir %s: %w", pluginDir, err)
	}
	files := map[string][]byte{}
	for _, e := range entries {
		if !strings.HasSuffix(e.Name(), ".lua") {
			continue
		}
		full := filepath.Join(pluginDir, e.Name())
		fi, err := os.Lstat(full)
		if err != nil || !fi.Mode().IsRegular() {
			return fmt.Errorf("expected regular plugin file: %s", e.Name())
		}
		data, err := os.ReadFile(full)
		if err != nil {
			return err
		}
		files[e.Name()] = data
	}
	if _, ok := files["main.lua"]; !ok {
		return errors.New("plugin directory missing main.lua")
	}

	subDir := "news"
	if cfg != nil {
		validCfg, sub, err := ValidatePluginConfig(*cfg)
		if err != nil {
			return err
		}
		subDir = sub
		rawCfg, err := json.MarshalIndent(validCfg, "", "  ")
		if err != nil {
			return err
		}
		files["config"] = append(rawCfg, '\n')
	}

	var randBytes [12]byte
	if _, err := rand.Read(randBytes[:]); err != nil {
		return fmt.Errorf("generate staging name: %w", err)
	}
	stage := ".dailybrief-" + hex.EncodeToString(randBytes[:])

	var script strings.Builder
	fmt.Fprintf(&script, "set -eu\ncd /mnt/us\numask 077\nstage=%s\nmkdir \"$stage\"\ntrap 'rm -rf \"$stage\"' EXIT\ntar -xf - -C \"$stage\"\n", stage)
	script.WriteString("test -f koreader/reader.lua\n")
	fmt.Fprintf(&script, "mkdir -p koreader/plugins/dailybrief.koplugin koreader/settings '%s'\n", subDir)
	script.WriteString("mv \"$stage\"/*.lua koreader/plugins/dailybrief.koplugin/\n")
	if cfg != nil {
		script.WriteString("mv \"$stage/config\" koreader/settings/daily_brief.json\n")
	}

	var tarBuf bytes.Buffer
	tw := tar.NewWriter(&tarBuf)
	names := make([]string, 0, len(files))
	for k := range files {
		names = append(names, k)
	}
	sort.Strings(names)
	for _, name := range names {
		data := files[name]
		hdr := &tar.Header{
			Name:   name,
			Mode:   0o644,
			Size:   int64(len(data)),
			Format: tar.FormatUSTAR,
		}
		if err := tw.WriteHeader(hdr); err != nil {
			return err
		}
		if _, err := tw.Write(data); err != nil {
			return err
		}
	}
	if err := tw.Close(); err != nil {
		return err
	}
	return runner(ctx, host, script.String(), &tarBuf)
}
