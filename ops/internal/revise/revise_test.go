package revise

import (
	"context"
	"encoding/json"
	"errors"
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

func TestApplyEditsValidation(t *testing.T) {
	base := map[string][]byte{
		"app.py": []byte("x = 1\n"),
		"old.py": []byte("bye\n"),
	}
	upd, del, err := ApplyEdits(base, []Edit{
		{Path: "app.py", Action: "replace", OldText: "x = 1", NewText: "x = 2"},
		{Path: "new.py", Action: "write", NewText: "ok = True\n"},
		{Path: "old.py", Action: "delete"},
	})
	if err != nil {
		t.Fatalf("ApplyEdits failed: %v", err)
	}
	if string(upd["app.py"]) != "x = 2\n" || string(upd["new.py"]) != "ok = True\n" || len(del) != 1 || del[0] != "old.py" {
		t.Fatalf("unexpected edits result: upd=%v del=%v", upd, del)
	}

	for _, bad := range [][]Edit{
		{{Path: "ops/go.mod", Action: "write", NewText: "bad"}},
		{{Path: "scripts/submit.py", Action: "write", NewText: "bad"}},
		{{Path: "app.py", Action: "replace", OldText: "missing", NewText: "x"}},
		{{Path: "app.py/sub.py", Action: "write", NewText: "conflict"}},
		{{Path: "app.py", Action: "write", NewText: "x = 1\n"}},
	} {
		if _, _, err := ApplyEdits(base, bad); err == nil {
			t.Errorf("expected ApplyEdits(%+v) to fail", bad)
		}
	}
}

func TestRevisePRRetryHappyPathAndEscalation(t *testing.T) {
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

	_ = gitutil.Run(ctx, dir, "checkout", "-q", "-b", "fix/demo")
	_ = os.WriteFile(filepath.Join(dir, "app.py"), []byte("x = 2\n"), 0o644)
	_ = gitutil.Run(ctx, dir, "commit", "-q", "-am", "pr")
	head, _ := gitutil.Output(ctx, dir, "rev-parse", "HEAD")
	_ = gitutil.Run(ctx, dir, "push", "-q", "origin", head+":refs/pull/14/head")
	_ = gitutil.Run(ctx, dir, "checkout", "-q", "main")

	var comments []string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/repos/owner/repo/pulls/14/reviews":
			_ = json.NewEncoder(w).Encode([]ghapi.Review{{
				User:     struct{ Login string `json:"login"` }{Login: "github-actions[bot]"},
				CommitID: head,
				State:    "CHANGES_REQUESTED",
				Body:     "Change x to 3.",
			}})
		case "/repos/owner/repo/issues/14/comments":
			var p map[string]string
			_ = json.NewDecoder(r.Body).Decode(&p)
			comments = append(comments, p["body"])
			w.WriteHeader(http.StatusCreated)
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()

	c := ghapi.New("tok")
	c.BaseURL = srv.URL

	var pr ghapi.PullRequest
	pr.Number = 14
	pr.State = "open"
	pr.Base.Ref = "main"
	pr.Base.SHA = base
	pr.Head.Ref = "fix/demo"
	pr.Head.SHA = head
	pr.Head.Repo = &struct {
		FullName string `json:"full_name"`
	}{FullName: "owner/repo"}

	// Attempt 1 fails E2E -> last_head stays empty so attempt 2 can retry on same head!
	st := map[string]StateEntry{}
	attempt := 0
	var pushedHead string
	opts := Options{
		Dir:         dir,
		Repo:        "owner/repo",
		Client:      c,
		Models:      []string{"agy"},
		MaxAttempts: 2,
		Runner: func(context.Context, string, []string, string, string, ...string) (string, error) {
			return `{"event":"result","result":{"status":"SUCCESS","structured_output":{"summary":"Set x=3","edits":[{"path":"app.py","action":"replace","old_text":"x = 2","new_text":"x = 3"}]}}}` + "\n", nil
		},
		E2ECheckFn: func(context.Context, string, string) error {
			attempt++
			if attempt == 1 {
				return errors.New("transient e2e flake")
			}
			return nil
		},
		PushFn: func(_ context.Context, nh, br string) error {
			pushedHead = nh
			return nil
		},
	}

	did, err := RevisePR(ctx, opts, pr, st)
	if err != nil || !did || st["14"].Attempts != 1 || st["14"].LastHead != "" {
		t.Fatalf("attempt 1 state wrong: did=%v err=%v st=%+v", did, err, st["14"])
	}

	// Attempt 2 succeeds -> pushes new commit, updates last_head and pushed_head.
	did, err = RevisePR(ctx, opts, pr, st)
	if err != nil || !did || st["14"].Attempts != 2 || st["14"].LastHead != head || pushedHead == "" {
		t.Fatalf("attempt 2 failed: did=%v err=%v st=%+v pushed=%q", did, err, st["14"], pushedHead)
	}
	if len(comments) != 2 || !strings.Contains(comments[1], "pushed") {
		t.Fatalf("unexpected comments: %v", comments)
	}
}
