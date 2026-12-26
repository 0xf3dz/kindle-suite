package gitutil

import (
	"archive/tar"
	"bytes"
	"context"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

func initTestRepo(t *testing.T) string {
	t.Helper()
	dir := t.TempDir()
	run := func(args ...string) {
		t.Helper()
		cmd := exec.Command("git", args...)
		cmd.Dir = dir
		if out, err := cmd.CombinedOutput(); err != nil {
			t.Fatalf("git %v failed: %v\n%s", args, err, out)
		}
	}
	run("init", "-q")
	run("config", "user.name", "Test")
	run("config", "user.email", "test@example.org")
	return dir
}

func TestSnapshotIncludesExportIgnoredAndRejectsSymlink(t *testing.T) {
	ctx := context.Background()
	dir := initTestRepo(t)
	_ = os.WriteFile(filepath.Join(dir, ".gitattributes"), []byte("test.py export-ignore\n"), 0o644)
	_ = os.WriteFile(filepath.Join(dir, "test.py"), []byte("print('ok')\n"), 0o644)
	if err := Run(ctx, dir, "add", "."); err != nil {
		t.Fatal(err)
	}
	if err := Run(ctx, dir, "commit", "-q", "-m", "base"); err != nil {
		t.Fatal(err)
	}
	head, _ := Output(ctx, dir, "rev-parse", "HEAD")

	var buf bytes.Buffer
	if err := SnapshotTar(ctx, dir, head, &buf); err != nil {
		t.Fatalf("SnapshotTar failed: %v", err)
	}
	tr := tar.NewReader(&buf)
	found := false
	for {
		hdr, err := tr.Next()
		if err == io.EOF {
			break
		}
		if err != nil {
			t.Fatal(err)
		}
		if hdr.Name == "test.py" {
			data, _ := io.ReadAll(tr)
			if string(data) != "print('ok')\n" {
				t.Fatalf("unexpected content: %q", data)
			}
			found = true
		}
	}
	if !found {
		t.Fatal("export-ignored test.py missing from SnapshotTar")
	}

	// Add symlink -> SnapshotTar and LoadTreeBlobs must fail closed.
	_ = os.Symlink("/etc/passwd", filepath.Join(dir, "link"))
	_ = Run(ctx, dir, "add", "link")
	_ = Run(ctx, dir, "commit", "-q", "-m", "symlink")
	symHead, _ := Output(ctx, dir, "rev-parse", "HEAD")

	buf.Reset()
	if err := SnapshotTar(ctx, dir, symHead, &buf); err == nil {
		t.Fatal("expected SnapshotTar to reject symlink")
	}
	if _, err := LoadTreeBlobs(ctx, dir, symHead); err == nil {
		t.Fatal("expected LoadTreeBlobs to reject symlink")
	}
}

func TestCommitValidatedChangesSwapsAndRejectsOversized(t *testing.T) {
	ctx := context.Background()
	dir := initTestRepo(t)
	_ = os.WriteFile(filepath.Join(dir, "swap"), []byte("file\n"), 0o644)
	_ = os.MkdirAll(filepath.Join(dir, "dirswap"), 0o755)
	_ = os.WriteFile(filepath.Join(dir, "dirswap", "inner.py"), []byte("inner\n"), 0o644)
	_ = os.WriteFile(filepath.Join(dir, "app.py"), []byte("x = 1\n"), 0o644)
	_ = Run(ctx, dir, "add", ".")
	_ = Run(ctx, dir, "commit", "-q", "-m", "base")
	base, _ := Output(ctx, dir, "rev-parse", "HEAD")

	_ = os.WriteFile(filepath.Join(dir, "app.py"), []byte("x = 2\n"), 0o644)
	_ = Run(ctx, dir, "commit", "-q", "-am", "pr")
	head, _ := Output(ctx, dir, "rev-parse", "HEAD")

	newHead, err := CommitValidatedChanges(ctx, dir, base, head, map[string][]byte{
		"swap/child.py": []byte("child\n"),
		"dirswap":       []byte("now-file\n"),
		"file[1].txt":   []byte("glob\n"),
	}, []string{"swap", "dirswap/inner.py"}, "fix: swap")
	if err != nil {
		t.Fatalf("CommitValidatedChanges failed: %v", err)
	}
	tree, _ := Output(ctx, dir, "ls-tree", "-r", "--name-only", newHead)
	for _, want := range []string{"swap/child.py", "dirswap", "file[1].txt"} {
		if !strings.Contains(tree, want) {
			t.Errorf("missing %q in tree:\n%s", want, tree)
		}
	}
	if strings.Contains(tree, "dirswap/inner.py") {
		t.Errorf("deleted file still in tree:\n%s", tree)
	}

	// Reject oversized commit (>250KB diff).
	_, err = CommitValidatedChanges(ctx, dir, base, head, map[string][]byte{
		"big.txt": bytes.Repeat([]byte("a"), 260_000),
	}, nil, "fix: too big")
	if err == nil || !strings.Contains(err.Error(), "oversized") {
		t.Fatalf("expected oversized error, got %v", err)
	}

	// Reject binary commit.
	_, err = CommitValidatedChanges(ctx, dir, base, head, map[string][]byte{
		"bin.dat": {0x00, 0x01, 0x02},
	}, nil, "fix: binary")
	if err == nil {
		t.Fatal("expected binary diff to be rejected")
	}
}
