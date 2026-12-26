package agent

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"slices"
	"strings"
	"testing"
)

func TestRunStructuredIsolationAndFallback(t *testing.T) {
	t.Setenv("GH_TOKEN", "SUPER_SECRET_TOKEN")

	var calls []struct {
		dir   string
		env   []string
		stdin string
		name  string
		args  []string
	}
	runner := func(ctx context.Context, dir string, env []string, stdin, name string, args ...string) (string, error) {
		entries, err := os.ReadDir(dir)
		if err != nil || len(entries) != 0 {
			t.Fatalf("expected empty temp cwd, got %v (err=%v)", entries, err)
		}
		for _, kv := range env {
			if strings.HasPrefix(kv, "GH_TOKEN=") {
				t.Fatalf("GH_TOKEN leaked into model env")
			}
		}
		calls = append(calls, struct {
			dir   string
			env   []string
			stdin string
			name  string
			args  []string
		}{dir, env, stdin, name, args})
		if name == "omp" {
			return "", errors.New("omp exited with code 1")
		}
		return `{"event":"init"}` + "\n" +
			`{"event":"result","result":{"status":"SUCCESS","structured_output":{"decision":"APPROVE","reason":"Checked."}}}` + "\n", nil
	}

	raw, err := RunStructured(context.Background(), "Prompt", "BIG_DIFF_BODY", `{"type":"object"}`,
		[]string{"primary/model", "agy:gemini-4-neon-medium"}, runner)
	if err != nil {
		t.Fatalf("RunStructured failed: %v", err)
	}
	if len(calls) != 2 {
		t.Fatalf("expected 2 model attempts, got %d", len(calls))
	}
	if calls[0].name != "omp" || !slices.Contains(calls[0].args, "--no-tools") {
		t.Fatalf("unexpected omp invocation: %+v", calls[0])
	}
	if calls[1].name != "agy" ||
		!slices.Contains(calls[1].args, "--input-format") ||
		!slices.Contains(calls[1].args, DenySettings) ||
		!slices.Contains(calls[1].args, "gemini-4-neon-medium") {
		t.Fatalf("unexpected agy invocation: %+v", calls[1])
	}
	var msg map[string]any
	if err := json.Unmarshal([]byte(calls[1].stdin), &msg); err != nil {
		t.Fatalf("invalid agy stdin JSON: %v", err)
	}
	if !strings.Contains(calls[1].stdin, "BIG_DIFF_BODY") {
		t.Fatalf("expected payload in agy stdin")
	}
	if strings.Contains(strings.Join(calls[1].args, " "), "BIG_DIFF_BODY") {
		t.Fatalf("payload must not be passed in agy argv")
	}
	var out struct {
		Decision string `json:"decision"`
	}
	if err := json.Unmarshal(raw, &out); err != nil || out.Decision != "APPROVE" {
		t.Fatalf("unexpected structured output: %s (%v)", raw, err)
	}
}
