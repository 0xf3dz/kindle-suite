package guard

import (
	"fmt"
	"path/filepath"
	"regexp"
	"strings"
)

const (
	Recipe          = "scripts/checks.Dockerfile"
	MaxPayloadBytes = 250_000
)

var BuildInputs = []string{
	Recipe,
	"kindle-brief/pyproject.toml",
	"kindle-brief/uv.lock",
}

var trustedExact = map[string]struct{}{
	"scripts/checks.dockerfile":  {},
	"kindle-brief/pyproject.toml": {},
	"kindle-brief/uv.lock":       {},
	"scripts/submit.py":          {},
	"scripts/publish.py":         {},
	"scripts/review_worker.py":   {},
	"scripts/revision_worker.py": {},
	"scripts/brief_healer.py":    {},
}

var agentConfigDirs = map[string]struct{}{
	".git":    {},
	".gemini": {},
	".claude": {},
	".codex":  {},
	".agents": {},
	".cursor": {},
	".omp":    {},
}

var agentConfigFiles = map[string]struct{}{
	"agents.md": {},
	"claude.md": {},
	"gemini.md": {},
}

var mentionRe = regexp.MustCompile(`@([A-Za-z0-9_-]+)`)

// IsTrustedPath returns true if path belongs to CI workflows, ops tooling,
// build inputs, or agent configuration files requiring owner clearance.
func IsTrustedPath(rel string) bool {
	cleaned := strings.ReplaceAll(rel, "\\", "/")
	lower := strings.ToLower(cleaned)
	if strings.HasPrefix(lower, ".github/workflows/") || lower == "ops" || strings.HasPrefix(lower, "ops/") {
		return true
	}
	if _, ok := trustedExact[lower]; ok {
		return true
	}
	for _, part := range strings.Split(lower, "/") {
		if part == "" {
			continue
		}
		if _, ok := agentConfigDirs[part]; ok {
			return true
		}
		if _, ok := agentConfigFiles[part]; ok {
			return true
		}
	}
	return false
}

// HasTrustedChanges returns true if any path in paths is trusted.
func HasTrustedChanges(paths []string) bool {
	for _, p := range paths {
		if p != "" && IsTrustedPath(p) {
			return true
		}
	}
	return false
}

// ValidateNonTrustedRelPath validates a relative repo path for automated edits
// and rejects path traversal, backslashes, NUL bytes, or trusted paths.
func ValidateNonTrustedRelPath(p string) (string, error) {
	if p == "" || strings.ContainsAny(p, "\x00\\") {
		return "", fmt.Errorf("invalid edit path: %q", p)
	}
	if strings.HasPrefix(p, "/") || strings.HasSuffix(p, "/") {
		return "", fmt.Errorf("edit path must be relative: %q", p)
	}
	for _, seg := range strings.Split(p, "/") {
		if seg == "" || seg == "." || seg == ".." {
			return "", fmt.Errorf("unsafe edit path segments: %q", p)
		}
	}
	if filepath.IsAbs(p) {
		return "", fmt.Errorf("edit path must be relative: %q", p)
	}
	if IsTrustedPath(p) {
		return "", fmt.Errorf("attempted to modify trusted path: %s", p)
	}
	return p, nil
}

// SanitizeText neutralizes GitHub @mentions, collapses whitespace, and trims to limit.
func SanitizeText(s string, limit int) string {
	cleaned := mentionRe.ReplaceAllString(s, "at-$1")
	cleaned = strings.Join(strings.Fields(cleaned), " ")
	if limit > 0 && len(cleaned) > limit {
		return cleaned[len(cleaned)-limit:]
	}
	return cleaned
}
