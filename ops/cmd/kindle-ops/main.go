package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"

	"github.com/0xf3dz/kindle-suite/ops/internal/briefserve"
	"github.com/0xf3dz/kindle-suite/ops/internal/ghapi"
	"github.com/0xf3dz/kindle-suite/ops/internal/gitutil"
	"github.com/0xf3dz/kindle-suite/ops/internal/healer"
	"github.com/0xf3dz/kindle-suite/ops/internal/publish"
	"github.com/0xf3dz/kindle-suite/ops/internal/review"
	"github.com/0xf3dz/kindle-suite/ops/internal/revise"
	"github.com/0xf3dz/kindle-suite/ops/internal/state"
	"github.com/0xf3dz/kindle-suite/ops/internal/submit"
)

func main() {
	if len(os.Args) < 2 {
		fmt.Fprintln(os.Stderr, "usage: kindle-ops <poll|review|revise|heal|publish|submit|serve-brief|install-brief>")
		os.Exit(2)
	}
	ctx := context.Background()
	var err error
	switch os.Args[1] {
	case "poll":
		err = cmdPoll(ctx)
	case "review":
		err = cmdReview(ctx)
	case "revise":
		err = cmdRevise(ctx)
	case "heal":
		err = cmdHeal(ctx)
	case "publish":
		err = cmdPublish(ctx)
	case "submit":
		err = cmdSubmit(ctx, os.Args[2:])
	case "serve-brief":
		err = cmdServeBrief(ctx, os.Args[2:])
	case "install-brief":
		err = cmdInstallBrief(ctx, os.Args[2:])
	default:
		fmt.Fprintf(os.Stderr, "unknown subcommand: %s\n", os.Args[1])
		os.Exit(2)
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}

func envOr(key, fallback string) string {
	if v := strings.TrimSpace(os.Getenv(key)); v != "" {
		return v
	}
	return fallback
}

func signingKeyPath(ctx context.Context) (string, error) {
	if v := strings.TrimSpace(os.Getenv("REVIEW_SIGNING_KEY")); v != "" {
		return v, nil
	}
	return gitutil.Output(ctx, "", "rev-parse", "--git-path", "cold-review")
}

func maxRevisionAttempts() int {
	if v := strings.TrimSpace(os.Getenv("REVISION_MAX_ATTEMPTS")); v != "" {
		if n, err := strconv.Atoi(v); err == nil && n > 0 {
			return n
		}
	}
	return revise.DefaultMaxAttempts
}

func cmdPoll(ctx context.Context) error {
	lockPath := envOr("PR_LOCK_FILE", filepath.Join(state.ConfigDir(), "pr-worker.lock"))
	unlock, err := state.TryLock(lockPath)
	if err != nil {
		if errors.Is(err, state.ErrLocked) {
			return nil
		}
		return err
	}
	defer unlock()

	token, err := state.LoadToken("")
	if err != nil {
		if out, gErr := exec.CommandContext(ctx, "gh", "auth", "token").Output(); gErr == nil {
			token = strings.TrimSpace(string(out))
		}
		if token == "" {
			return err
		}
	}
	repo, err := gitutil.ResolveRepo(ctx, "")
	if err != nil {
		return err
	}
	client := ghapi.New(token)

	etagPath := filepath.Join(state.ConfigDir(), "pulls-empty.etag")
	ifNoneMatch := ""
	if raw, err := os.ReadFile(etagPath); err == nil {
		ifNoneMatch = strings.TrimSpace(string(raw))
	}

	pulls, etag, notModified, err := client.ListOpenPullsETag(ctx, repo, ifNoneMatch)
	if err != nil {
		return err
	}
	if notModified {
		return nil
	}
	if len(pulls) == 0 {
		if etag != "" {
			_ = os.MkdirAll(filepath.Dir(etagPath), 0o700)
			_ = os.WriteFile(etagPath, []byte(etag+"\n"), 0o600)
		}
		return nil
	}
	_ = os.Remove(etagPath)

	var errs []string
	if err := runReviewLoop(ctx, repo, client, pulls); err != nil {
		errs = append(errs, err.Error())
	}
	if err := runReviseLoop(ctx, repo, client, pulls); err != nil {
		errs = append(errs, err.Error())
	}
	if len(errs) > 0 {
		return errors.New(strings.Join(errs, "\n"))
	}
	return nil
}

func cmdReview(ctx context.Context) error {
	lockPath := envOr("REVIEW_LOCK_FILE", filepath.Join(state.ConfigDir(), "review-worker.lock"))
	unlock, err := state.TryLock(lockPath)
	if err != nil {
		if errors.Is(err, state.ErrLocked) {
			return nil
		}
		return err
	}
	defer unlock()

	token, err := state.LoadToken("")
	if err != nil {
		if out, gErr := exec.CommandContext(ctx, "gh", "auth", "token").Output(); gErr == nil {
			token = strings.TrimSpace(string(out))
		}
		if token == "" {
			return err
		}
	}
	repo, err := gitutil.ResolveRepo(ctx, "")
	if err != nil {
		return err
	}
	client := ghapi.New(token)
	pulls, err := client.ListOpenPulls(ctx, repo)
	if err != nil {
		return err
	}
	if len(pulls) == 0 {
		return nil
	}
	return runReviewLoop(ctx, repo, client, pulls)
}

func runReviewLoop(ctx context.Context, repo string, client *ghapi.Client, pulls []ghapi.PullRequest) error {
	keyPath, err := signingKeyPath(ctx)
	if err != nil {
		return err
	}
	if _, err := os.Stat(keyPath); err != nil {
		return fmt.Errorf("missing review signing key: %s", keyPath)
	}
	statePath := envOr("REVIEW_STATE_FILE", filepath.Join(state.ConfigDir(), "reviewed.json"))
	st := map[string]review.StateEntry{}
	if err := state.LoadJSON(statePath, &st); err != nil {
		return err
	}
	opts := review.Options{Repo: repo, KeyPath: keyPath, Client: client}
	changed := false
	var errs []string
	for _, pr := range pulls {
		did, err := review.ReviewPR(ctx, opts, pr, st)
		if err != nil {
			errs = append(errs, fmt.Sprintf("PR #%d: %v", pr.Number, err))
			continue
		}
		if did {
			changed = true
			if err := state.SaveJSON(statePath, st); err != nil {
				errs = append(errs, fmt.Sprintf("save review state: %v", err))
			}
		}
	}
	if changed {
		_ = state.SaveJSON(statePath, st)
	}
	if len(errs) > 0 {
		return errors.New(strings.Join(errs, "\n"))
	}
	return nil
}

func cmdRevise(ctx context.Context) error {
	lockPath := envOr("REVISION_LOCK_FILE", filepath.Join(state.ConfigDir(), "revision-worker.lock"))
	unlock, err := state.TryLock(lockPath)
	if err != nil {
		if errors.Is(err, state.ErrLocked) {
			return nil
		}
		return err
	}
	defer unlock()

	token, err := state.LoadToken("")
	if err != nil {
		if out, gErr := exec.CommandContext(ctx, "gh", "auth", "token").Output(); gErr == nil {
			token = strings.TrimSpace(string(out))
		}
		if token == "" {
			return err
		}
	}
	repo, err := gitutil.ResolveRepo(ctx, "")
	if err != nil {
		return err
	}
	client := ghapi.New(token)
	pulls, err := client.ListOpenPulls(ctx, repo)
	if err != nil {
		return err
	}
	if len(pulls) == 0 {
		return nil
	}
	return runReviseLoop(ctx, repo, client, pulls)
}

func runReviseLoop(ctx context.Context, repo string, client *ghapi.Client, pulls []ghapi.PullRequest) error {
	statePath := envOr("REVISION_STATE_FILE", filepath.Join(state.ConfigDir(), "revisions.json"))
	st := map[string]revise.StateEntry{}
	if err := state.LoadJSON(statePath, &st); err != nil {
		return err
	}
	opts := revise.Options{Repo: repo, Client: client, MaxAttempts: maxRevisionAttempts()}
	changed := false
	var errs []string
	for _, pr := range pulls {
		did, err := revise.RevisePR(ctx, opts, pr, st)
		if err != nil {
			errs = append(errs, fmt.Sprintf("PR #%d: %v", pr.Number, err))
			continue
		}
		if did {
			changed = true
			if err := state.SaveJSON(statePath, st); err != nil {
				errs = append(errs, fmt.Sprintf("save revision state: %v", err))
			}
		}
	}
	if changed {
		_ = state.SaveJSON(statePath, st)
	}
	if len(errs) > 0 {
		return errors.New(strings.Join(errs, "\n"))
	}
	return nil
}

func cmdHeal(ctx context.Context) error {
	lockPath := envOr("HEALER_LOCK_FILE", filepath.Join(state.ConfigDir(), "brief-healer.lock"))
	unlock, err := state.TryLock(lockPath)
	if err != nil {
		if errors.Is(err, state.ErrLocked) {
			return nil
		}
		return err
	}
	defer unlock()

	token, err := state.LoadToken("")
	if err != nil {
		return err
	}
	repo, err := gitutil.ResolveRepo(ctx, "")
	if err != nil {
		return err
	}

	home, _ := os.UserHomeDir()
	briefDir := envOr("BRIEF_CONFIG_DIR", filepath.Join(home, ".config", "kindle-brief"))
	healthPath := envOr("BRIEF_HEALTH_FILE", filepath.Join(briefDir, "health.json"))
	statePath := envOr("HEALER_STATE_FILE", filepath.Join(state.ConfigDir(), "brief-healer.json"))

	minStreak := healer.DefaultMinStreak
	if v := strings.TrimSpace(os.Getenv("HEALER_MIN_STREAK")); v != "" {
		if n, err := strconv.Atoi(v); err == nil && n > 0 {
			minStreak = n
		}
	}
	cooldown := int64(healer.DefaultCooldownSeconds)
	if v := strings.TrimSpace(os.Getenv("HEALER_COOLDOWN_SECONDS")); v != "" {
		if n, err := strconv.ParseInt(v, 10, 64); err == nil && n > 0 {
			cooldown = n
		}
	}

	var health healer.HealthReport
	healthExists := false
	if _, err := os.Stat(healthPath); err == nil {
		if err := state.LoadJSON(healthPath, &health); err != nil {
			return err
		}
		healthExists = true
	}
	var st healer.State
	if err := state.LoadJSON(statePath, &st); err != nil {
		return err
	}
	if !healthExists && st.PendingPR == nil && len(st.PendingAlerts) == 0 && len(st.DeferredFailures) == 0 {
		return nil
	}

	opts := healer.Options{
		Repo:            repo,
		Client:          ghapi.New(token),
		MinStreak:       minStreak,
		CooldownSeconds: cooldown,
		PersistState: func(s *healer.State) error {
			return state.SaveJSON(statePath, s)
		},
	}
	var reportPtr *healer.HealthReport
	if healthExists {
		reportPtr = &health
	}
	if healer.HealFromHealth(ctx, opts, reportPtr, &st) {
		return state.SaveJSON(statePath, &st)
	}
	return nil
}

func cmdPublish(ctx context.Context) error {
	pubKey := os.Getenv("PUBLIC_KEY")
	receipt := os.Getenv("RECEIPT")
	sig := os.Getenv("SIGNATURE")
	repo := os.Getenv("GITHUB_REPOSITORY")
	token := os.Getenv("GH_TOKEN")
	if pubKey == "" || receipt == "" || sig == "" || repo == "" || token == "" {
		return errors.New("PUBLIC_KEY, RECEIPT, SIGNATURE, GITHUB_REPOSITORY, and GH_TOKEN are required")
	}
	r, err := publish.Verify(ctx, pubKey, receipt, sig)
	if err != nil {
		return err
	}
	client := ghapi.New(token)
	pr, err := client.GetPull(ctx, repo, r.PR)
	if err != nil {
		return err
	}
	if err := publish.Validate(r, repo, pr); err != nil {
		return err
	}
	reviews, err := client.ListReviews(ctx, r.Repo, r.PR)
	if err != nil {
		return err
	}
	return publish.Publish(ctx, client, r, reviews)
}

func cmdSubmit(ctx context.Context, args []string) error {
	fs := flag.NewFlagSet("submit", flag.ExitOnError)
	title := fs.String("title", "", "Pull request title")
	body := fs.String("body", "", "Pull request body")
	_ = fs.Parse(args)

	token, err := state.LoadToken("")
	if err != nil {
		if out, gErr := exec.CommandContext(ctx, "gh", "auth", "token").Output(); gErr == nil {
			token = strings.TrimSpace(string(out))
		}
		if token == "" {
			return err
		}
	}
	repo, err := gitutil.ResolveRepo(ctx, "")
	if err != nil {
		return err
	}
	url, err := submit.Run(ctx, submit.Options{
		Repo:   repo,
		Client: ghapi.New(token),
		Title:  *title,
		Body:   *body,
	})
	if err != nil {
		return err
	}
	fmt.Println(url)
	fmt.Println("Submitted for Suite E2E and parallel VPS cold review.")
	return nil
}

func cmdServeBrief(ctx context.Context, args []string) error {
	fs := flag.NewFlagSet("serve-brief", flag.ExitOnError)
	home, _ := os.UserHomeDir()
	defaultDir := filepath.Join(home, ".local", "share", "kindle-brief", "issues")
	port := fs.Int("port", briefserve.DefaultPort, "Loopback port to listen on")
	dir := fs.String("dir", defaultDir, "Directory containing Daily-Brief-YYYY-MM-DD.epub files")
	_ = fs.Parse(args)

	tok := strings.TrimSpace(os.Getenv("BRIEF_TOKEN"))
	return briefserve.Serve(ctx, *port, *dir, tok)
}

func cmdInstallBrief(ctx context.Context, args []string) error {
	fs := flag.NewFlagSet("install-brief", flag.ExitOnError)
	host := fs.String("host", "kindle", "SSH host alias for Kindle running KOReader")
	rawURL := fs.String("url", "", "HTTPS base URL (e.g. https://YOUR-HOST/brief); requires BRIEF_TOKEN")
	dir := fs.String("dir", "/mnt/us/news", "Target folder on Kindle under /mnt/us/")
	keep := fs.Int("keep", 7, "Number of recent issues to keep on Kindle (0 keeps all)")
	pluginDir := fs.String("plugin-dir", "", "Path to koreader/dailybrief.koplugin")
	_ = fs.Parse(args)

	pDir := *pluginDir
	if pDir == "" {
		if top, err := gitutil.Output(ctx, "", "rev-parse", "--show-toplevel"); err == nil && top != "" {
			pDir = filepath.Join(top, "koreader", "dailybrief.koplugin")
		} else {
			pDir = filepath.Join("koreader", "dailybrief.koplugin")
		}
	}

	var cfg *briefserve.PluginConfig
	if strings.TrimSpace(*rawURL) != "" {
		cfg = &briefserve.PluginConfig{
			URL:   *rawURL,
			Token: strings.TrimSpace(os.Getenv("BRIEF_TOKEN")),
			Dir:   *dir,
			Keep:  *keep,
		}
	}
	if err := briefserve.InstallPlugin(ctx, *host, pDir, cfg, nil); err != nil {
		return err
	}
	fmt.Printf("Installed dailybrief.koplugin on %s. Restart KOReader to load the plugin.\n", *host)
	return nil
}
