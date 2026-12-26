package agent

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"strings"
	"time"

	"github.com/0xf3dz/kindle-suite/ops/internal/guard"
)

const DenySettings = `{"permissions":{"allow":[],"ask":[],"deny":["command(*)","read_file(*)","write_file(*)","read_url(*)","execute_url(*)","download_url(*)","mcp(*)"]}}`

// Runner executes a tool-less LLM CLI command (injectable in tests).
type Runner func(ctx context.Context, dir string, env []string, stdin string, name string, args ...string) (string, error)

// DefaultRunner executes name with args inside dir with stripped env and stdin.
func DefaultRunner(ctx context.Context, dir string, env []string, stdin string, name string, args ...string) (string, error) {
	cmd := exec.CommandContext(ctx, name, args...)
	cmd.Dir = dir
	cmd.Env = env
	cmd.Stdin = strings.NewReader(stdin)
	var stdout, stderr bytes.Buffer
	cmd.Stdout = &stdout
	cmd.Stderr = &stderr
	err := cmd.Run()
	if err != nil {
		if errors.Is(ctx.Err(), context.DeadlineExceeded) {
			return "", fmt.Errorf("%s timed out", name)
		}
		var ee *exec.ExitError
		if errors.As(err, &ee) {
			return "", fmt.Errorf("%s exited with code %d", name, ee.ExitCode())
		}
		return "", fmt.Errorf("%s failed: %T", name, err)
	}
	return stdout.String(), nil
}

// MinimalEnv passes only HOME, PATH, LANG, TMPDIR (no GH_TOKEN, SSH, or secrets).
func MinimalEnv() []string {
	var env []string
	for _, k := range []string{"HOME", "PATH", "LANG", "TMPDIR"} {
		if v, ok := os.LookupEnv(k); ok {
			env = append(env, k+"="+v)
		}
	}
	return env
}

// ParseModels splits a comma-separated model list, falling back to defaultModel.
func ParseModels(spec, defaultModel string) []string {
	var out []string
	for _, part := range strings.Split(spec, ",") {
		if m := strings.TrimSpace(part); m != "" {
			out = append(out, m)
		}
	}
	if len(out) == 0 && defaultModel != "" {
		out = append(out, defaultModel)
	}
	return out
}

// RunStructured invokes agy (via stream-json stdin) or omp in an empty temp dir with
// tool-less isolation, returning the extracted structured JSON payload.
func RunStructured(ctx context.Context, prompt, payload, schemaJSON string, models []string, runner Runner) ([]byte, error) {
	if runner == nil {
		runner = DefaultRunner
	}
	env := MinimalEnv()
	var errs []string
	for _, chosen := range models {
		raw, err := invokeOne(ctx, chosen, prompt, payload, schemaJSON, env, runner)
		if err != nil {
			errs = append(errs, fmt.Sprintf("%s: %s", chosen, guard.SanitizeText(err.Error(), 200)))
			continue
		}
		extracted, err := ExtractStructuredJSON(raw, chosen == "agy" || strings.HasPrefix(chosen, "agy:"))
		if err != nil {
			errs = append(errs, fmt.Sprintf("%s: %s", chosen, guard.SanitizeText(err.Error(), 200)))
			continue
		}
		return extracted, nil
	}
	return nil, fmt.Errorf("all models failed: %s", strings.Join(errs, "; "))
}

func invokeOne(ctx context.Context, chosen, prompt, payload, schemaJSON string, env []string, runner Runner) (string, error) {
	emptyDir, err := os.MkdirTemp("", "kindle-ops-empty-*")
	if err != nil {
		return "", err
	}
	defer os.RemoveAll(emptyDir)

	callCtx, cancel := context.WithTimeout(ctx, 270*time.Second)
	defer cancel()

	if chosen == "agy" || strings.HasPrefix(chosen, "agy:") {
		model := ""
		if idx := strings.IndexByte(chosen, ':'); idx >= 0 {
			model = strings.TrimSpace(chosen[idx+1:])
		}
		msg, err := json.Marshal(map[string]any{
			"event":   "user",
			"message": map[string]string{"content": prompt + " Do not use any tools.\n\n" + payload},
		})
		if err != nil {
			return "", err
		}
		args := []string{
			"--no-server", "--disable-slash-commands",
			"--settings", DenySettings, "--print-timeout", "240s",
			"--input-format", "stream-json", "--output-format", "stream-json",
			"--json-schema", schemaJSON, "-p", "",
		}
		if model != "" {
			args = append(args, "--model", model)
		}
		return runner(callCtx, emptyDir, env, string(msg)+"\n", "agy", args...)
	}

	args := []string{
		"-p", "--no-session", "--no-tools", "--no-skills", "--no-rules",
		"--no-context-files", "--no-extensions", "--model=" + chosen,
		"--max-time=240", "--system-prompt=" + prompt,
		"--output-schema=" + schemaJSON,
	}
	return runner(callCtx, emptyDir, env, payload, "omp", args...)
}

// ExtractStructuredJSON unwraps agy stream-json / json envelopes or plain JSON.
func ExtractStructuredJSON(raw string, expectStream bool) ([]byte, error) {
	if expectStream {
		lines := strings.Split(raw, "\n")
		for i := len(lines) - 1; i >= 0; i-- {
			line := strings.TrimSpace(lines[i])
			if line == "" {
				continue
			}
			var evt struct {
				Event  string          `json:"event"`
				Result json.RawMessage `json:"result"`
			}
			if json.Unmarshal([]byte(line), &evt) == nil && evt.Event == "result" && len(evt.Result) > 0 {
				return unwrapEnvelope(evt.Result)
			}
		}
	}
	return unwrapEnvelope([]byte(raw))
}

func unwrapEnvelope(raw []byte) ([]byte, error) {
	text := strings.TrimSpace(string(raw))
	if strings.HasPrefix(text, "```") {
		text = strings.TrimPrefix(text, "```json")
		text = strings.TrimPrefix(text, "```")
		text = strings.TrimSuffix(strings.TrimSpace(text), "```")
		text = strings.TrimSpace(text)
	}
	start, end := strings.IndexByte(text, '{'), strings.LastIndexByte(text, '}')
	if start >= 0 && end >= start {
		text = text[start : end+1]
	}
	var env map[string]json.RawMessage
	if err := json.Unmarshal([]byte(text), &env); err != nil {
		return nil, fmt.Errorf("invalid JSON output from model")
	}
	if rawStatus, ok := env["status"]; ok {
		var st string
		if json.Unmarshal(rawStatus, &st) == nil && st == "ERROR" {
			return nil, errors.New("agent returned error status")
		}
	}
	if so, ok := env["structured_output"]; ok && len(bytes.TrimSpace(so)) > 0 && string(bytes.TrimSpace(so)) != "null" {
		return so, nil
	}
	if respRaw, ok := env["response"]; ok {
		var inner string
		if json.Unmarshal(respRaw, &inner) == nil && inner != "" {
			return unwrapEnvelope([]byte(inner))
		}
	}
	return []byte(text), nil
}
