package review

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
	"github.com/0xf3dz/kindle-suite/ops/internal/publish"
)

func setupPRRepo(t *testing.T, prNum int, filename string, content []byte) (dir, base, head string) {
	t.Helper()
	ctx := context.Background()
	bare := filepath.Join(t.TempDir(), "origin.git")
	dir = filepath.Join(t.TempDir(), "work")
	if out, err := exec.Command("git", "init", "--bare", "-q", bare).CombinedOutput(); err != nil {
		t.Fatalf("git init bare: %v %s", err, out)
	}
	if out, err := exec.Command("git", "clone", "-q", bare, dir).CombinedOutput(); err != nil {
		t.Fatalf("git clone: %v %s", err, out)
	}
	_ = gitutil.Run(ctx, dir, "config", "user.name", "Test")
	_ = gitutil.Run(ctx, dir, "config", "user.email", "test@example.org")
	_ = os.WriteFile(filepath.Join(dir, "app.py"), []byte("x = 1\n"), 0o644)
	_ = gitutil.Run(ctx, dir, "add", ".")
	_ = gitutil.Run(ctx, dir, "commit", "-q", "-m", "base")
	_ = gitutil.Run(ctx, dir, "branch", "-M", "main")
	_ = gitutil.Run(ctx, dir, "push", "-q", "origin", "main")
	base, _ = gitutil.Output(ctx, dir, "rev-parse", "HEAD")

	_ = gitutil.Run(ctx, dir, "checkout", "-q", "-b", "feat/test")
	full := filepath.Join(dir, filepath.FromSlash(filename))
	_ = os.MkdirAll(filepath.Dir(full), 0o755)
	_ = os.WriteFile(full, content, 0o644)
	_ = gitutil.Run(ctx, dir, "add", filename)
	_ = gitutil.Run(ctx, dir, "commit", "-q", "-m", "pr change")
	head, _ = gitutil.Output(ctx, dir, "rev-parse", "HEAD")
	_ = gitutil.Run(ctx, dir, "push", "-q", "origin", head+":refs/pull/7/head")
	_ = gitutil.Run(ctx, dir, "checkout", "-q", "main")
	return dir, base, head
}

func makePR(num int, repo, headRepo, base, head string) ghapi.PullRequest {
	var pr ghapi.PullRequest
	pr.Number = num
	pr.State = "open"
	pr.Base.Ref = "main"
	pr.Base.SHA = base
	pr.Head.Ref = "feat/test"
	pr.Head.SHA = head
	pr.Head.Repo = &struct {
		FullName string `json:"full_name"`
	}{FullName: headRepo}
	return pr
}

func TestReviewPRParallelTrustedClearanceAndPriorFindings(t *testing.T) {
	ctx := context.Background()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_ = json.NewEncoder(w).Encode([]ghapi.Review{})
	}))
	defer srv.Close()
	c := ghapi.New("tok")
	c.BaseURL = srv.URL

	// Fork PR skipped immediately.
	st := map[string]StateEntry{}
	forkPR := makePR(7, "o/r", "fork/r", "b", "h")
	did, err := ReviewPR(ctx, Options{Repo: "o/r", Client: c}, forkPR, st)
	if err != nil || did {
		t.Fatalf("fork PR should be skipped: did=%v err=%v", did, err)
	}

	// Normal PR runs cold review in parallel and records prior model findings only for matching repo/PR.
	dir, base, head := setupPRRepo(t, 7, "app.py", []byte("x = 2\n"))
	st["7:b:prev"] = StateEntry{
		Repo: "o/r", Source: "model", Decision: "REQUEST_CHANGES",
		Reason: "Fix edge case.", DispatchedAt: 100,
	}
	st["7:b:chk"] = StateEntry{
		Repo: "o/r", Source: "check", Decision: "REQUEST_CHANGES",
		Reason: "CHECK_OUTPUT_SHOULD_NOT_LEAK", DispatchedAt: 200,
	}
	var seenPayload string
	var dispatched *publish.Receipt
	did, err = ReviewPR(ctx, Options{
		Dir:    dir,
		Repo:   "o/r",
		Client: c,
		Models: []string{"agy"},
		Runner: func(ctx context.Context, _ string, _ []string, stdin, _ string, _ ...string) (string, error) {
			seenPayload = stdin
			return `{"event":"result","result":{"status":"SUCCESS","structured_output":{"decision":"APPROVE","reason":"Looks solid."}}}` + "\n", nil
		},
		DispatchFn: func(_ context.Context, r *publish.Receipt) error {
			dispatched = r
			return nil
		},
	}, makePR(7, "o/r", "o/r", base, head), st)
	if err != nil || !did || dispatched == nil || dispatched.Decision != "APPROVE" {
		t.Fatalf("ReviewPR failed: did=%v err=%v dispatched=%+v", did, err, dispatched)
	}
	if !strings.Contains(seenPayload, "Fix edge case.") {
		t.Fatalf("expected prior model finding in payload")
	}
	if strings.Contains(seenPayload, "CHECK_OUTPUT_SHOULD_NOT_LEAK") {
		t.Fatalf("check output leaked into cold review payload")
	}

	// Uncleared trusted path (ops/go.mod) must be blocked without invoking model or dispatch.
	tDir, tBase, tHead := setupPRRepo(t, 7, "ops/go.mod", []byte("module x\n"))
	st2 := map[string]StateEntry{}
	called := false
	did, err = ReviewPR(ctx, Options{
		Dir:    tDir,
		Repo:   "o/r",
		Client: c,
		Models: []string{"agy"},
		Runner: func(context.Context, string, []string, string, string, ...string) (string, error) {
			called = true
			return "", nil
		},
		DispatchFn: func(context.Context, *publish.Receipt) error {
			called = true
			return nil
		},
	}, makePR(7, "o/r", "o/r", tBase, tHead), st2)
	if err != nil || did || called {
		t.Fatalf("uncleared trusted path must block: did=%v err=%v called=%v", did, err, called)
	}
}
