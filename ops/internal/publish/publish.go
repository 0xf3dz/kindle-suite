package publish

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"

	"github.com/0xf3dz/kindle-suite/ops/internal/ghapi"
)

const Namespace = "kindle-suite-review"

// Receipt matches the signed JSON verdict format emitted by review.
type Receipt struct {
	Base     string `json:"base"`
	Decision string `json:"decision"`
	Head     string `json:"head"`
	PR       int    `json:"pr"`
	Reason   string `json:"reason"`
	Repo     string `json:"repo"`
}

// Sign signs receiptJSON with ssh-keygen -Y sign using the private SSH key at keyPath.
func Sign(ctx context.Context, keyPath string, receiptJSON []byte) (string, error) {
	cmd := exec.CommandContext(ctx, "ssh-keygen", "-Y", "sign", "-f", keyPath, "-n", Namespace)
	cmd.Stdin = strings.NewReader(string(receiptJSON))
	out, err := cmd.Output()
	if err != nil {
		return "", fmt.Errorf("ssh-keygen sign failed: %w", err)
	}
	return strings.TrimSpace(string(out)), nil
}

// Verify checks the Ed25519 SSH signature over receiptJSON against publicKey and parses Receipt.
func Verify(ctx context.Context, publicKey, receiptJSON, signature string) (*Receipt, error) {
	dir, err := os.MkdirTemp("", "kindle-ops-verify-*")
	if err != nil {
		return nil, err
	}
	defer os.RemoveAll(dir)

	allowed := filepath.Join(dir, "allowed")
	if err := os.WriteFile(allowed, []byte("reviewer "+strings.TrimSpace(publicKey)+"\n"), 0o600); err != nil {
		return nil, err
	}
	sig := filepath.Join(dir, "signature")
	if err := os.WriteFile(sig, []byte(strings.TrimSpace(signature)+"\n"), 0o600); err != nil {
		return nil, err
	}

	cmd := exec.CommandContext(ctx, "ssh-keygen", "-Y", "verify",
		"-f", allowed, "-I", "reviewer", "-n", Namespace, "-s", sig)
	cmd.Stdin = strings.NewReader(receiptJSON)
	if out, err := cmd.CombinedOutput(); err != nil {
		return nil, fmt.Errorf("signature verification failed: %s", strings.TrimSpace(string(out)))
	}

	var r Receipt
	if err := json.Unmarshal([]byte(receiptJSON), &r); err != nil {
		return nil, fmt.Errorf("invalid receipt JSON: %w", err)
	}
	return &r, nil
}

// Validate checks that receipt matches the exact live PR state, base, and head.
func Validate(r *Receipt, repo string, pr *ghapi.PullRequest) error {
	headRepo := ""
	if pr.Head.Repo != nil {
		headRepo = pr.Head.Repo.FullName
	}
	if r.Repo != repo ||
		r.PR <= 0 ||
		(pr.Number > 0 && pr.Number != r.PR) ||
		pr.State != "open" ||
		pr.Base.Ref != "main" ||
		headRepo != repo ||
		pr.Head.SHA != r.Head ||
		pr.Base.SHA != r.Base ||
		(r.Decision != "APPROVE" && r.Decision != "REQUEST_CHANGES") {
		return errors.New("invalid or stale review; submit the current revision")
	}
	return nil
}

// Marker computes the canonical SHA-256 receipt marker from alphabetically ordered struct fields.
func Marker(r *Receipt) (string, error) {
	raw, err := json.Marshal(r)
	if err != nil {
		return "", err
	}
	sum := sha256.Sum256(raw)
	return hex.EncodeToString(sum[:]), nil
}

// Publish posts (or idempotently repairs status for) a verified review verdict on GitHub.
func Publish(ctx context.Context, client *ghapi.Client, r *Receipt, existing []ghapi.Review) error {
	marker, err := Marker(r)
	if err != nil {
		return err
	}
	approve := r.Decision == "APPROVE"
	expected := "CHANGES_REQUESTED"
	if approve {
		expected = "APPROVED"
	}

	var matched *ghapi.Review
	for i := range existing {
		prev := &existing[i]
		if prev.User.Login != "github-actions[bot]" || prev.CommitID != r.Head {
			continue
		}
		if prev.State != "APPROVED" && prev.State != "CHANGES_REQUESTED" && prev.State != "DISMISSED" {
			continue
		}
		if prev.State != expected || !strings.HasPrefix(prev.Body, "<!-- "+marker+" -->") {
			return errors.New("conflicting or dismissed verdict; submit a new revision")
		}
		matched = prev
	}

	if matched == nil {
		var body strings.Builder
		fmt.Fprintf(&body, "<!-- %s -->\nCold review of `%s` after isolated end-to-end tests.\n\n", marker, r.Head)
		if !approve {
			owner := strings.SplitN(r.Repo, "/", 2)[0]
			fmt.Fprintf(&body, "@%s The merge is blocked. Please decide whether the agent should revise this change or close the pull request.\n\n", owner)
		}
		body.WriteString(r.Reason)
		rev, err := client.CreateReview(ctx, r.Repo, r.PR, r.Decision, r.Head, body.String())
		if err != nil {
			return err
		}
		matched = rev
	}

	st := "failure"
	desc := "Changes requested"
	if approve {
		st = "success"
		desc = "Approved"
	}
	return client.CreateStatus(ctx, r.Repo, r.Head, st, "Cold review", desc, matched.HTMLURL)
}
