package publish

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
)

func TestSignVerifyAndRejectTamper(t *testing.T) {
	ctx := context.Background()
	dir := t.TempDir()
	keyPath := filepath.Join(dir, "key")
	if out, err := exec.Command("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", keyPath).CombinedOutput(); err != nil {
		t.Fatalf("ssh-keygen failed: %v\n%s", err, out)
	}
	pubBytes, err := os.ReadFile(keyPath + ".pub")
	if err != nil {
		t.Fatal(err)
	}

	r := &Receipt{Repo: "o/r", PR: 4, Base: "b", Head: "h", Decision: "REQUEST_CHANGES", Reason: "Bug."}
	raw, _ := json.Marshal(r)
	sig, err := Sign(ctx, keyPath, raw)
	if err != nil {
		t.Fatalf("Sign failed: %v", err)
	}

	got, err := Verify(ctx, string(pubBytes), string(raw), sig)
	if err != nil || got.Decision != "REQUEST_CHANGES" {
		t.Fatalf("Verify failed: %+v (%v)", got, err)
	}

	tampered := strings.Replace(string(raw), "REQUEST_CHANGES", "APPROVE", 1)
	if _, err := Verify(ctx, string(pubBytes), tampered, sig); err == nil {
		t.Fatal("expected tampered receipt verification to fail")
	}
}

func TestValidateAndPublishIdempotency(t *testing.T) {
	pr := &ghapi.PullRequest{State: "open"}
	pr.Base.Ref = "main"
	pr.Base.SHA = "b"
	pr.Head.SHA = "h"
	pr.Head.Repo = &struct {
		FullName string `json:"full_name"`
	}{FullName: "owner/repo"}

	r := &Receipt{Repo: "owner/repo", PR: 10, Base: "b", Head: "h", Decision: "REQUEST_CHANGES", Reason: "Fix bug."}
	if err := Validate(r, "owner/repo", pr); err != nil {
		t.Fatalf("Validate failed: %v", err)
	}
	bad := *r
	bad.Head = "other"
	if err := Validate(&bad, "owner/repo", pr); err == nil {
		t.Fatal("expected wrong head to fail Validate")
	}

	var reviewPosts, statusPosts int
	var lastReviewBody, lastStatusState string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		switch req.URL.Path {
		case "/repos/owner/repo/pulls/10/reviews":
			reviewPosts++
			var p map[string]string
			_ = json.NewDecoder(req.Body).Decode(&p)
			lastReviewBody = p["body"]
			_ = json.NewEncoder(w).Encode(ghapi.Review{HTMLURL: "https://example.org/review/1"})
		case "/repos/owner/repo/statuses/h":
			statusPosts++
			var p map[string]string
			_ = json.NewDecoder(req.Body).Decode(&p)
			lastStatusState = p["state"]
			w.WriteHeader(http.StatusCreated)
		default:
			http.NotFound(w, req)
		}
	}))
	defer srv.Close()

	c := ghapi.New("tok")
	c.BaseURL = srv.URL
	ctx := context.Background()

	// Fresh rejection posts review tagging @owner and sets failure status.
	if err := Publish(ctx, c, r, nil); err != nil {
		t.Fatalf("Publish failed: %v", err)
	}
	if reviewPosts != 1 || statusPosts != 1 || lastStatusState != "failure" || !strings.Contains(lastReviewBody, "@owner") {
		t.Fatalf("unexpected publish calls: reviews=%d statuses=%d state=%q body=%q",
			reviewPosts, statusPosts, lastStatusState, lastReviewBody)
	}

	// Re-publishing with matching existing review repairs status without posting a duplicate review.
	existing := []ghapi.Review{{
		User:     struct{ Login string `json:"login"` }{Login: "github-actions[bot]"},
		CommitID: "h",
		State:    "CHANGES_REQUESTED",
		Body:     lastReviewBody,
		HTMLURL:  "https://example.org/review/1",
	}}
	if err := Publish(ctx, c, r, existing); err != nil {
		t.Fatalf("Publish repair failed: %v", err)
	}
	if reviewPosts != 1 || statusPosts != 2 {
		t.Fatalf("expected status-only repair, got reviews=%d statuses=%d", reviewPosts, statusPosts)
	}

	// Conflicting decision for same head must be rejected.
	approve := *r
	approve.Decision = "APPROVE"
	if err := Publish(ctx, c, &approve, existing); err == nil {
		t.Fatal("expected conflicting verdict to be rejected")
	}
}
