package guard

import "testing"

func TestTrustedPathsAndValidation(t *testing.T) {
	trusted := []string{
		"ops/go.mod",
		"ops/cmd/kindle-ops/main.go",
		".github/workflows/checks.yml",
		"scripts/review_worker.py",
		"scripts/checks.Dockerfile",
		"kindle-brief/pyproject.toml",
		"kindle-brief/uv.lock",
		".gemini/settings.json",
		"AGENTS.md",
		"sub/CLAUDE.md",
	}
	for _, p := range trusted {
		if !IsTrustedPath(p) {
			t.Errorf("expected %q to be trusted", p)
		}
		if _, err := ValidateNonTrustedRelPath(p); err == nil {
			t.Errorf("expected ValidateNonTrustedRelPath(%q) to fail", p)
		}
	}

	untrusted := []string{"app.py", "kindle-brief/sources.yaml", "README.md", "tests/test_suite.py"}
	for _, p := range untrusted {
		if IsTrustedPath(p) {
			t.Errorf("expected %q to be untrusted", p)
		}
		if got, err := ValidateNonTrustedRelPath(p); err != nil || got != p {
			t.Errorf("ValidateNonTrustedRelPath(%q) = (%q, %v), want (%q, nil)", p, got, err, p)
		}
	}

	bad := []string{"", "../escape.py", "/abs/path.py", "dir/", "a\\b.py", "a\x00b", "a/./b.py"}
	for _, p := range bad {
		if _, err := ValidateNonTrustedRelPath(p); err == nil {
			t.Errorf("expected invalid path %q to fail", p)
		}
	}

	if got := SanitizeText("hello @owner\n  world", 100); got != "hello at-owner world" {
		t.Errorf("SanitizeText = %q", got)
	}
}
