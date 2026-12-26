package docker

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"os/exec"
	"strings"
	"time"

	"github.com/0xf3dz/kindle-suite/ops/internal/gitutil"
	"github.com/0xf3dz/kindle-suite/ops/internal/guard"
)

var proxyVars = []string{"HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "FTP_PROXY", "ALL_PROXY"}

// EnsureImage returns a content-addressed Docker image tag for BuildInputs at base,
// skipping docker build if the image already exists locally.
func EnsureImage(ctx context.Context, dir, base string) (string, error) {
	_, rawTree, err := gitutil.ListTree(ctx, dir, base, guard.BuildInputs...)
	if err != nil {
		return "", err
	}
	sum := sha256.Sum256(rawTree)
	tag := "kindle-suite-checks:" + hex.EncodeToString(sum[:])[:12]

	inspect := exec.CommandContext(ctx, "docker", "image", "inspect", "--format", "{{.Id}}", tag)
	if out, err := inspect.Output(); err == nil && strings.TrimSpace(string(out)) != "" {
		return tag, nil
	}

	var ctxTar bytes.Buffer
	if err := gitutil.SnapshotTar(ctx, dir, base, &ctxTar, guard.BuildInputs...); err != nil {
		return "", err
	}
	build := exec.CommandContext(ctx, "docker", "build", "-q", "-t", tag, "-f", guard.Recipe, "-")
	build.Stdin = &ctxTar
	if out, err := build.CombinedOutput(); err != nil {
		return "", fmt.Errorf("docker build failed: %s", guard.SanitizeText(string(out), 400))
	}
	return tag, nil
}

// RunOfflineE2E runs make check on a tar snapshot of head inside a --network=none container.
func RunOfflineE2E(ctx context.Context, dir, base, head string, timeout time.Duration) error {
	if timeout <= 0 {
		timeout = 15 * time.Minute
	}
	runCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()

	image, err := EnsureImage(runCtx, dir, base)
	if err != nil {
		return err
	}
	var archive bytes.Buffer
	if err := gitutil.SnapshotTar(runCtx, dir, head, &archive); err != nil {
		return err
	}

	var idBytes [16]byte
	_, _ = rand.Read(idBytes[:])
	name := "kindle-ops-e2e-" + hex.EncodeToString(idBytes[:])
	defer func() {
		rmCtx, rmCancel := context.WithTimeout(context.Background(), 15*time.Second)
		defer rmCancel()
		_ = exec.CommandContext(rmCtx, "docker", "rm", "-f", name).Run()
	}()

	args := []string{
		"run", "--name", name, "--network=none",
		"--cap-drop=ALL", "--security-opt=no-new-privileges:true", "-i",
	}
	for _, p := range proxyVars {
		args = append(args, "--env="+p+"=", "--env="+strings.ToLower(p)+"=")
	}
	args = append(args, image)

	cmd := exec.CommandContext(runCtx, "docker", args...)
	cmd.Stdin = &archive
	out, err := cmd.CombinedOutput()
	if err != nil {
		if errors.Is(runCtx.Err(), context.DeadlineExceeded) {
			return fmt.Errorf("isolated E2E timed out after %s", timeout)
		}
		tail := guard.SanitizeText(string(out), 1200)
		return fmt.Errorf("isolated E2E checks failed: %s", tail)
	}
	return nil
}

// RunOfflineCmd runs an arbitrary command inside an offline (--network=none) container
// fed with a tar snapshot of ref + extraFiles, capping captured stdout to maxStdoutBytes.
func RunOfflineCmd(ctx context.Context, dir, image, ref string, extraFiles map[string][]byte, cmdArgs []string, timeout time.Duration, maxStdoutBytes int) ([]byte, error) {
	if timeout <= 0 {
		timeout = 2 * time.Minute
	}
	if maxStdoutBytes <= 0 {
		maxStdoutBytes = 1024 * 1024
	}
	runCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()

	var archive bytes.Buffer
	if err := gitutil.SnapshotTarWithExtra(runCtx, dir, ref, &archive, extraFiles); err != nil {
		return nil, err
	}

	var idBytes [16]byte
	_, _ = rand.Read(idBytes[:])
	name := "kindle-ops-off-" + hex.EncodeToString(idBytes[:])
	defer func() {
		rmCtx, rmCancel := context.WithTimeout(context.Background(), 15*time.Second)
		defer rmCancel()
		_ = exec.CommandContext(rmCtx, "docker", "rm", "-f", name).Run()
	}()

	args := []string{
		"run", "--name", name, "--network=none",
		"--cap-drop=ALL", "--security-opt=no-new-privileges:true", "-i",
	}
	for _, p := range proxyVars {
		args = append(args, "--env="+p+"=", "--env="+strings.ToLower(p)+"=")
	}
	args = append(args, image)
	args = append(args, cmdArgs...)

	cmd := exec.CommandContext(runCtx, "docker", args...)
	cmd.Stdin = &archive
	stdoutPipe, err := cmd.StdoutPipe()
	if err != nil {
		return nil, err
	}
	if err := cmd.Start(); err != nil {
		return nil, err
	}

	var out bytes.Buffer
	buf := make([]byte, 32*1024)
	for {
		n, rErr := stdoutPipe.Read(buf)
		if n > 0 {
			if out.Len()+n > maxStdoutBytes {
				_ = cmd.Process.Kill()
				_ = cmd.Wait()
				return nil, errors.New("offline Docker output exceeded size limit")
			}
			out.Write(buf[:n])
		}
		if rErr != nil {
			break
		}
	}
	if err := cmd.Wait(); err != nil {
		if errors.Is(runCtx.Err(), context.DeadlineExceeded) {
			return nil, fmt.Errorf("offline Docker command timed out after %s", timeout)
		}
		return nil, fmt.Errorf("offline Docker command failed: %w", err)
	}
	return out.Bytes(), nil
}
