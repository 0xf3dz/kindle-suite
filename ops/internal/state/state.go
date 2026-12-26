package state

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"syscall"
)

var ErrLocked = errors.New("lock already held by another process")

// ConfigDir returns REVIEW_CONFIG_DIR or ~/.config/kindle-suite.
func ConfigDir() string {
	if v := strings.TrimSpace(os.Getenv("REVIEW_CONFIG_DIR")); v != "" {
		return v
	}
	home, _ := os.UserHomeDir()
	return filepath.Join(home, ".config", "kindle-suite")
}

// LoadToken reads GH_TOKEN from env or REVIEW_GITHUB_TOKEN_FILE / ~/.config/kindle-suite/github-token.
func LoadToken(explicitPath string) (string, error) {
	if tok := strings.TrimSpace(os.Getenv("GH_TOKEN")); tok != "" {
		return tok, nil
	}
	p := explicitPath
	if p == "" {
		p = strings.TrimSpace(os.Getenv("REVIEW_GITHUB_TOKEN_FILE"))
	}
	if p == "" {
		p = filepath.Join(ConfigDir(), "github-token")
	}
	raw, err := os.ReadFile(p)
	if err != nil {
		return "", fmt.Errorf("missing GitHub token file %s: %w", p, err)
	}
	tok := strings.TrimSpace(string(raw))
	if tok == "" {
		return "", fmt.Errorf("empty GitHub token file: %s", p)
	}
	return tok, nil
}

// LoadJSON reads a JSON file into dst. If the file does not exist, it returns nil.
func LoadJSON(path string, dst any) error {
	raw, err := os.ReadFile(path)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil
		}
		return err
	}
	if len(strings.TrimSpace(string(raw))) == 0 {
		return nil
	}
	return json.Unmarshal(raw, dst)
}

// SaveJSON writes v atomically to path using a temporary file in the same directory.
func SaveJSON(path string, v any) error {
	dir := filepath.Dir(path)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	data, err := json.MarshalIndent(v, "", "  ")
	if err != nil {
		return err
	}
	data = append(data, '\n')
	tmp, err := os.CreateTemp(dir, ".state-*.tmp")
	if err != nil {
		return err
	}
	tmpName := tmp.Name()
	if _, err := tmp.Write(data); err != nil {
		_ = tmp.Close()
		_ = os.Remove(tmpName)
		return err
	}
	if err := tmp.Close(); err != nil {
		_ = os.Remove(tmpName)
		return err
	}
	return os.Rename(tmpName, path)
}

// TryLock acquires a non-blocking exclusive flock on path and returns an unlock function.
func TryLock(path string) (func(), error) {
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		return nil, err
	}
	f, err := os.OpenFile(path, os.O_CREATE|os.O_RDWR, 0o600)
	if err != nil {
		return nil, err
	}
	if err := syscall.Flock(int(f.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		_ = f.Close()
		if errors.Is(err, syscall.EWOULDBLOCK) || errors.Is(err, syscall.EAGAIN) {
			return nil, ErrLocked
		}
		return nil, err
	}
	return func() {
		_ = syscall.Flock(int(f.Fd()), syscall.LOCK_UN)
		_ = f.Close()
	}, nil
}
