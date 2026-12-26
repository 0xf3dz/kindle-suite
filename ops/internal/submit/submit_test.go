package submit

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"github.com/0xf3dz/kindle-suite/ops/internal/ghapi"
	"github.com/0xf3dz/kindle-suite/ops/internal/gitutil"
)

func TestSubmitTrustedClearanceAndSuccess(t *testing.T) {
	ctx := context.Background()
	bare := filepath.Join(t.TempDir(), "origin.git")
	dir := filepath.Join(t.TempDir(), "work")
	if out, err := exec.Command("git", "init", "--bare", "-q", bare).CombinedOutput(); err != nil {
		t.Fatal(err, string(out))
	}
	if out, err := exec.Command("git", "clone", "-q", bare, dir).CombinedOutput(); err != nil {
		t.Fatal(err, string(out))
	}
	_ = gitutil.Run(ctx, dir, "config", "user.name", "Test")
	_ = gitutil.Run(ctx, dir, "config", "user.email", "test@example.org")
	_ = os.WriteFile(filepath.Join(dir, "app.py"), []byte("x = 1\n"), 0o644)
	_ = gitutil.Run(ctx, dir, "add", ".")
	_ = gitutil.Run(ctx, dir, "commit", "-q", "-m", "base")
	_ = gitutil.Run(ctx, dir, "branch", "-M", "main")
	_ = gitutil.Run(ctx, dir, "push", "-q", "origin", "main")
	base, _ := gitutil.Output(ctx, dir, "rev-parse", "HEAD")

	// Trusted file change without clearance must fail before push.
	_ = gitutil.Run(ctx, dir, "checkout", "-q", "-b", "feat/ops")
	_ = os.MkdirAll(filepath.Join(dir, "ops"), 0o755)
	_ = os.WriteFile(filepath.Join(dir, "ops", "go.mod"), []byte("module demo\n"), 0o644)
	_ = gitutil.Run(ctx, dir, "add", ".")
	_ = gitutil.Run(ctx, dir, "commit", "-q", "-m", "add ops")
	head, _ := gitutil.Output(ctx, dir, "rev-parse", "HEAD")

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodGet && r.URL.Path == "/repos/owner/repo/pulls":
			_ = json.NewEncoder(w).Encode([]ghapi.PullRequest{})
		case r.Method == http.MethodPost && r.URL.Path == "/repos/owner/repo/pulls":
			var pr ghapi.PullRequest
			pr.Number = 20
			pr.HTMLURL = "https://github.com/owner/repo/pull/20"
			pr.Base.SHA = base
			pr.Head.SHA = head
			_ = json.NewEncoder(w).Encode(pr)
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()

	c := ghapi.New("tok")
	c.BaseURL = srv.URL

	if _, err := Run(ctx, Options{Dir: dir, Repo: "owner/repo", Client: c}); err == nil || !strings.Contains(err.Error(), "clearance") {
		t.Fatalf("expected clearance error, got %v", err)
	}

	// Grant clearance for exact head -> push + PR creation succeeds.
	_ = gitutil.Run(ctx, dir, "config", "--local", "suite.workflowClearance", head)
	prURL, err := Run(ctx, Options{Dir: dir, Repo: "owner/repo", Client: c, Title: "Add ops"})
	if err != nil || prURL != "https://github.com/owner/repo/pull/20" {
		t.Fatalf("Run with clearance failed: url=%q err=%v", prURL, err)
	}
}
