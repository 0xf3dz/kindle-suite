package submit

import (
	"context"
	"errors"
	"fmt"
	"strings"

	"github.com/0xf3dz/kindle-suite/ops/internal/ghapi"
	"github.com/0xf3dz/kindle-suite/ops/internal/gitutil"
	"github.com/0xf3dz/kindle-suite/ops/internal/guard"
)

// Options controls submit behavior.
type Options struct {
	Dir    string
	Repo   string
	Client *ghapi.Client
	Title  string
	Body   string
}

// Run validates the current local branch, checks trusted-path clearance, pushes it,
// and creates or confirms the pull request targeting main.
func Run(ctx context.Context, opts Options) (string, error) {
	branch, err := gitutil.Output(ctx, opts.Dir, "branch", "--show-current")
	if err != nil {
		return "", err
	}
	if branch == "" || branch == "main" {
		return "", errors.New("use a short-lived branch from main")
	}
	base, err := gitutil.Output(ctx, opts.Dir, "rev-parse", "origin/main")
	if err != nil {
		return "", err
	}
	head, err := gitutil.Output(ctx, opts.Dir, "rev-parse", "HEAD")
	if err != nil {
		return "", err
	}
	if head == base {
		return "", errors.New("no changes since main")
	}
	if err := gitutil.Run(ctx, opts.Dir, "merge-base", "--is-ancestor", base, head); err != nil {
		return "", errors.New("branch is not up to date with origin/main; rebase first")
	}

	paths, err := gitutil.ChangedPaths(ctx, opts.Dir, base, head)
	if err != nil {
		return "", err
	}
	clearance := gitutil.WorkflowClearance(ctx, opts.Dir)
	for _, p := range paths {
		if guard.IsTrustedPath(p) && clearance != head {
			return "", fmt.Errorf("owner clearance required before push: %s", p)
		}
	}

	if err := gitutil.RequireClean(ctx, opts.Dir, head); err != nil {
		return "", err
	}
	if _, err := gitutil.ReviewDiff(ctx, opts.Dir, base, head); err != nil {
		return "", err
	}
	if err := gitutil.RequireClean(ctx, opts.Dir, head); err != nil {
		return "", err
	}
	if err := gitutil.Run(ctx, opts.Dir, "push", "origin", head+":refs/heads/"+branch); err != nil {
		return "", err
	}

	owner := strings.SplitN(opts.Repo, "/", 2)[0]
	existing, err := opts.Client.ListOpenPullsByHead(ctx, opts.Repo, owner, branch)
	if err != nil {
		return "", err
	}
	var pr *ghapi.PullRequest
	if len(existing) == 0 {
		title := strings.TrimSpace(opts.Title)
		if title == "" {
			title, _ = gitutil.Output(ctx, opts.Dir, "log", "-1", "--pretty=%s", head)
		}
		body := opts.Body
		if body == "" {
			body, _ = gitutil.Output(ctx, opts.Dir, "log", "-1", "--pretty=%b", head)
		}
		pr, err = opts.Client.CreatePull(ctx, opts.Repo, title, branch, "main", body)
		if err != nil {
			return "", err
		}
	} else {
		pr, err = opts.Client.GetPull(ctx, opts.Repo, existing[0].Number)
		if err != nil {
			return "", err
		}
	}

	if pr.Base.SHA != base || pr.Head.SHA != head {
		return "", errors.New("PR changed; update the branch and submit again")
	}
	return pr.HTMLURL, nil
}
