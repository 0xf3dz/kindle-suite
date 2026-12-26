package gitutil

import (
	"archive/tar"
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"unicode/utf8"

	"github.com/0xf3dz/kindle-suite/ops/internal/guard"
)

var SafeFlags = []string{"-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"}

var repoRemoteRe = regexp.MustCompile(`github\.com[:/]([^/]+/[^/.]+?)(?:\.git)?$`)

// Output runs git with SafeFlags and returns trimmed stdout.
func Output(ctx context.Context, dir string, args ...string) (string, error) {
	raw, err := OutputBytes(ctx, dir, args...)
	if err != nil {
		return "", err
	}
	return strings.TrimSpace(string(raw)), nil
}

// OutputBytes runs git with SafeFlags and returns raw stdout bytes.
func OutputBytes(ctx context.Context, dir string, args ...string) ([]byte, error) {
	full := append(append([]string{}, SafeFlags...), args...)
	cmd := exec.CommandContext(ctx, "git", full...)
	if dir != "" {
		cmd.Dir = dir
	}
	out, err := cmd.Output()
	if err != nil {
		var ee *exec.ExitError
		if errors.As(err, &ee) {
			return nil, fmt.Errorf("git %s failed (exit %d): %s",
				strings.Join(args[:min(len(args), 3)], " "),
				ee.ExitCode(), guard.SanitizeText(string(ee.Stderr), 300))
		}
		return nil, fmt.Errorf("git %s failed: %w", strings.Join(args[:min(len(args), 3)], " "), err)
	}
	return out, nil
}

// Run executes git with SafeFlags and discards stdout unless an error occurs.
func Run(ctx context.Context, dir string, args ...string) error {
	_, err := OutputBytes(ctx, dir, args...)
	return err
}

// CleanEnv returns os.Environ() stripped of GIT_DIR / GIT_WORK_TREE / GIT_INDEX_FILE.
func CleanEnv() []string {
	var env []string
	for _, kv := range os.Environ() {
		if strings.HasPrefix(kv, "GIT_DIR=") ||
			strings.HasPrefix(kv, "GIT_WORK_TREE=") ||
			strings.HasPrefix(kv, "GIT_INDEX_FILE=") {
			continue
		}
		env = append(env, kv)
	}
	return env
}

// ResolveRepo returns owner/repo from REVIEW_REPO or the origin remote URL.
func ResolveRepo(ctx context.Context, dir string) (string, error) {
	if v := strings.TrimSpace(os.Getenv("REVIEW_REPO")); v != "" {
		return v, nil
	}
	rawURL, err := Output(ctx, dir, "remote", "get-url", "origin")
	if err != nil {
		return "", err
	}
	m := repoRemoteRe.FindStringSubmatch(rawURL)
	if m == nil {
		return "", fmt.Errorf("cannot determine GitHub repository from origin: %s", rawURL)
	}
	return m[1], nil
}

// WorkflowClearance returns the local git config suite.workflowClearance value (or "").
func WorkflowClearance(ctx context.Context, dir string) string {
	out, err := Output(ctx, dir, "config", "--local", "--get", "suite.workflowClearance")
	if err != nil {
		return ""
	}
	return strings.TrimSpace(out)
}

// EnsureBaseCommit fetches origin/main only if base is not already in the local repo.
func EnsureBaseCommit(ctx context.Context, dir, base string) error {
	if err := Run(ctx, dir, "cat-file", "-e", base+"^{commit}"); err == nil {
		return nil
	}
	return Run(ctx, dir, "fetch", "--quiet", "origin", "main")
}

// RequireClean verifies working tree has no uncommitted changes and HEAD matches head.
func RequireClean(ctx context.Context, dir, head string) error {
	st, err := Output(ctx, dir, "status", "--porcelain")
	if err != nil {
		return err
	}
	cur, err := Output(ctx, dir, "rev-parse", "HEAD")
	if err != nil {
		return err
	}
	if st != "" || cur != head {
		return errors.New("commit all changes before submission; the tested revision must stay clean")
	}
	return nil
}

// ChangedPaths returns the paths modified between base and head (no renames).
func ChangedPaths(ctx context.Context, dir, base, head string) ([]string, error) {
	raw, err := OutputBytes(ctx, dir, "diff", "--no-renames", "--name-only", "-z", base, head)
	if err != nil {
		return nil, err
	}
	var out []string
	for _, tok := range bytes.Split(raw, []byte{0}) {
		if len(tok) > 0 {
			out = append(out, string(tok))
		}
	}
	return out, nil
}

// RequireText rejects git --numstat -z output containing any binary entry (-\t-\t).
func RequireText(numstat []byte) error {
	for _, row := range bytes.Split(numstat, []byte{0}) {
		if bytes.HasPrefix(row, []byte("-\t-\t")) {
			return errors.New("binary change cannot be reviewed automatically; request manual review")
		}
	}
	return nil
}

// TextDiff validates and returns the unified=12 text diff between base and head.
func TextDiff(ctx context.Context, dir, base, head string) (string, error) {
	common := []string{"diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--no-color", base, head}
	numstat, err := OutputBytes(ctx, dir, append(append([]string{}, common...), "--numstat", "-z")...)
	if err != nil {
		return "", err
	}
	if err := RequireText(numstat); err != nil {
		return "", err
	}
	diff, err := OutputBytes(ctx, dir, append(append([]string{}, common...), "--unified=12")...)
	if err != nil {
		return "", err
	}
	if len(diff) > guard.MaxPayloadBytes || bytes.IndexByte(diff, 0) >= 0 {
		return "", errors.New("binary or oversized change; split it or request manual review")
	}
	if !utf8.Valid(diff) {
		return "", errors.New("non-UTF-8 diff cannot be reviewed automatically")
	}
	return string(diff), nil
}

// ReviewDiff validates base..head and every intermediate commit in the range.
func ReviewDiff(ctx context.Context, dir, base, head string) (string, error) {
	diff, err := TextDiff(ctx, dir, base, head)
	if err != nil {
		return "", err
	}
	if diff == "" {
		return "", errors.New("no changes to review")
	}
	revList, err := Output(ctx, dir, "rev-list", "--parents", base+".."+head)
	if err != nil {
		return "", err
	}
	for _, line := range strings.Split(revList, "\n") {
		fields := strings.Fields(line)
		if len(fields) == 0 {
			continue
		}
		if len(fields) < 2 {
			return "", errors.New("unrelated commit history cannot be reviewed automatically")
		}
		commit, parent := fields[0], fields[1]
		if parent != base || commit != head {
			if _, err := TextDiff(ctx, dir, parent, commit); err != nil {
				return "", err
			}
		}
	}
	return diff, nil
}

// TreeEntry represents a parsed git ls-tree entry.
type TreeEntry struct {
	Mode string
	OID  string
	Path string
}

// ListTree returns parsed git ls-tree -rz entries for ref and optional paths.
func ListTree(ctx context.Context, dir, ref string, paths ...string) ([]TreeEntry, []byte, error) {
	args := []string{"ls-tree", "-rz", ref}
	if len(paths) > 0 {
		args = append(args, "--")
		args = append(args, paths...)
	}
	raw, err := OutputBytes(ctx, dir, args...)
	if err != nil {
		return nil, nil, err
	}
	var entries []TreeEntry
	for _, chunk := range bytes.Split(raw, []byte{0}) {
		if len(chunk) == 0 {
			continue
		}
		tab := bytes.IndexByte(chunk, '\t')
		if tab < 0 {
			return nil, nil, fmt.Errorf("malformed ls-tree entry")
		}
		meta := strings.Fields(string(chunk[:tab]))
		if len(meta) < 3 {
			return nil, nil, fmt.Errorf("malformed ls-tree metadata")
		}
		entries = append(entries, TreeEntry{
			Mode: meta[0],
			OID:  meta[2],
			Path: string(chunk[tab+1:]),
		})
	}
	return entries, raw, nil
}

// LoadTreeBlobs loads all regular file blobs from ref, failing on symlinks/submodules.
func LoadTreeBlobs(ctx context.Context, dir, ref string) (map[string][]byte, error) {
	entries, _, err := ListTree(ctx, dir, ref)
	if err != nil {
		return nil, err
	}
	blobs := make(map[string][]byte, len(entries))
	for _, e := range entries {
		if e.Mode != "100644" && e.Mode != "100755" {
			return nil, fmt.Errorf("non-regular entry in tree: %s", e.Path)
		}
		data, err := OutputBytes(ctx, dir, "cat-file", "blob", e.OID)
		if err != nil {
			return nil, err
		}
		blobs[e.Path] = data
	}
	return blobs, nil
}

// SnapshotTar writes a tar stream of regular Git blobs at ref (ignoring export-ignore).
func SnapshotTar(ctx context.Context, dir, ref string, w io.Writer, paths ...string) error {
	return SnapshotTarWithExtra(ctx, dir, ref, w, nil, paths...)
}

// SnapshotTarWithExtra writes regular Git blobs at ref plus extra in-memory files (overriding same paths).
func SnapshotTarWithExtra(ctx context.Context, dir, ref string, w io.Writer, extra map[string][]byte, paths ...string) error {
	entries, _, err := ListTree(ctx, dir, ref, paths...)
	if err != nil {
		return err
	}
	tw := tar.NewWriter(w)
	for _, e := range entries {
		if e.Mode != "100644" && e.Mode != "100755" {
			return fmt.Errorf("cannot test a non-regular entry: %q", e.Path)
		}
		if _, overridden := extra[e.Path]; overridden {
			continue
		}
		data, err := OutputBytes(ctx, dir, "cat-file", "blob", e.OID)
		if err != nil {
			return err
		}
		modeVal, _ := strconv.ParseInt(e.Mode, 8, 64)
		hdr := &tar.Header{
			Name: e.Path,
			Mode: modeVal & 0o777,
			Size: int64(len(data)),
		}
		if err := tw.WriteHeader(hdr); err != nil {
			return err
		}
		if _, err := tw.Write(data); err != nil {
			return err
		}
	}
	if len(extra) > 0 {
		keys := make([]string, 0, len(extra))
		for k := range extra {
			keys = append(keys, k)
		}
		sort.Strings(keys)
		for _, rel := range keys {
			data := extra[rel]
			hdr := &tar.Header{
				Name: rel,
				Mode: 0o644,
				Size: int64(len(data)),
			}
			if err := tw.WriteHeader(hdr); err != nil {
				return err
			}
			if _, err := tw.Write(data); err != nil {
				return err
			}
		}
	}
	return tw.Close()
}

// CommitValidatedChanges applies updated/deleted files in a detached worktree on top of head,
// commits them with safe git flags, and verifies no trusted paths or invalid diffs exist.
func CommitValidatedChanges(ctx context.Context, dir, base, head string, updated map[string][]byte, deleted []string, message string) (string, error) {
	wt, err := os.MkdirTemp("", "kindle-ops-wt-*")
	if err != nil {
		return "", err
	}
	defer func() {
		_ = Run(context.Background(), dir, "worktree", "remove", "--force", wt)
		_ = os.RemoveAll(wt)
	}()

	if err := Run(ctx, dir, "worktree", "add", "--detach", "--quiet", wt, head); err != nil {
		return "", err
	}

	wtGit := func(args ...string) (string, error) {
		full := append(append([]string{}, SafeFlags...), args...)
		cmd := exec.CommandContext(ctx, "git", full...)
		cmd.Dir = wt
		cmd.Env = CleanEnv()
		out, err := cmd.Output()
		if err != nil {
			var ee *exec.ExitError
			if errors.As(err, &ee) {
				return "", fmt.Errorf("worktree git %s failed (exit %d): %s",
					args[0], ee.ExitCode(), guard.SanitizeText(string(ee.Stderr), 300))
			}
			return "", err
		}
		return strings.TrimSpace(string(out)), nil
	}

	if len(deleted) > 0 {
		sortedDel := append([]string{}, deleted...)
		sort.Strings(sortedDel)
		for _, rel := range sortedDel {
			target := filepath.Join(wt, filepath.FromSlash(rel))
			_ = os.Remove(target)
			for parent := filepath.Dir(target); parent != wt && strings.HasPrefix(parent, wt); parent = filepath.Dir(parent) {
				if err := os.Remove(parent); err != nil {
					break
				}
			}
		}
		args := append([]string{"--literal-pathspecs", "add", "-A", "--"}, sortedDel...)
		if _, err := wtGit(args...); err != nil {
			return "", err
		}
	}

	if len(updated) > 0 {
		keys := make([]string, 0, len(updated))
		for k := range updated {
			keys = append(keys, k)
		}
		sort.Strings(keys)
		for _, rel := range keys {
			target := filepath.Join(wt, filepath.FromSlash(rel))
			if err := os.MkdirAll(filepath.Dir(target), 0o755); err != nil {
				return "", err
			}
			if err := os.WriteFile(target, updated[rel], 0o644); err != nil {
				return "", err
			}
		}
		args := append([]string{"--literal-pathspecs", "add", "-A", "--"}, keys...)
		if _, err := wtGit(args...); err != nil {
			return "", err
		}
	}

	if _, err := wtGit("commit", "-m", message); err != nil {
		return "", err
	}
	newHead, err := wtGit("rev-parse", "HEAD")
	if err != nil {
		return "", err
	}

	finalPaths, err := ChangedPaths(ctx, dir, base, newHead)
	if err != nil {
		return "", err
	}
	if guard.HasTrustedChanges(finalPaths) {
		return "", errors.New("commit modified trusted paths")
	}
	if _, err := TextDiff(ctx, dir, base, newHead); err != nil {
		return "", err
	}
	if head != base {
		if _, err := TextDiff(ctx, dir, head, newHead); err != nil {
			return "", err
		}
	}
	return newHead, nil
}
