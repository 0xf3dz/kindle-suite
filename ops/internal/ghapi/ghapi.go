package ghapi

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"regexp"
	"strings"
	"time"
)

var nextLinkRe = regexp.MustCompile(`<([^>]+)>;\s*rel="next"`)

// Client is a minimal GitHub REST API client using net/http.
type Client struct {
	BaseURL    string
	Token      string
	HTTPClient *http.Client
}

// New creates a GitHub API client authenticated with token.
func New(token string) *Client {
	return &Client{
		BaseURL: "https://api.github.com",
		Token:   token,
		HTTPClient: &http.Client{
			Timeout: 30 * time.Second,
		},
	}
}

// PullRequest represents the subset of GitHub PR fields needed by kindle-ops.
type PullRequest struct {
	Number  int    `json:"number"`
	State   string `json:"state"`
	HTMLURL string `json:"html_url"`
	Base    struct {
		Ref string `json:"ref"`
		SHA string `json:"sha"`
	} `json:"base"`
	Head struct {
		Ref  string `json:"ref"`
		SHA  string `json:"sha"`
		Repo *struct {
			FullName string `json:"full_name"`
		} `json:"repo"`
	} `json:"head"`
}

// Review represents a GitHub pull request review.
type Review struct {
	ID       int64  `json:"id"`
	CommitID string `json:"commit_id"`
	State    string `json:"state"`
	Body     string `json:"body"`
	HTMLURL  string `json:"html_url"`
	User     struct {
		Login string `json:"login"`
	} `json:"user"`
}

func (c *Client) httpClient() *http.Client {
	if c.HTTPClient != nil {
		return c.HTTPClient
	}
	return &http.Client{Timeout: 30 * time.Second}
}

func (c *Client) baseURL() string {
	if c.BaseURL != "" {
		return strings.TrimRight(c.BaseURL, "/")
	}
	return "https://api.github.com"
}

func (c *Client) do(ctx context.Context, method, rawPath string, body any, extraHeaders map[string]string) (*http.Response, []byte, error) {
	fullURL := rawPath
	if !strings.HasPrefix(rawPath, "http://") && !strings.HasPrefix(rawPath, "https://") {
		fullURL = c.baseURL() + "/" + strings.TrimLeft(rawPath, "/")
	}
	var reader io.Reader
	if body != nil {
		buf, err := json.Marshal(body)
		if err != nil {
			return nil, nil, err
		}
		reader = bytes.NewReader(buf)
	}
	req, err := http.NewRequestWithContext(ctx, method, fullURL, reader)
	if err != nil {
		return nil, nil, err
	}
	req.Header.Set("Accept", "application/vnd.github+json")
	req.Header.Set("X-GitHub-Api-Version", "2022-11-28")
	if c.Token != "" {
		req.Header.Set("Authorization", "Bearer "+c.Token)
	}
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	for k, v := range extraHeaders {
		req.Header.Set(k, v)
	}
	resp, err := c.httpClient().Do(req)
	if err != nil {
		return nil, nil, err
	}
	defer resp.Body.Close()
	data, err := io.ReadAll(io.LimitReader(resp.Body, 10*1024*1024))
	if err != nil {
		return resp, nil, err
	}
	return resp, data, nil
}

func checkStatus(resp *http.Response, method, path string) error {
	if resp.StatusCode >= 200 && resp.StatusCode < 300 {
		return nil
	}
	return fmt.Errorf("github API %s %s returned HTTP %d", method, path, resp.StatusCode)
}

// ListOpenPullsETag lists open PRs targeting main with optional If-None-Match ETag.
// Returns notModified=true on HTTP 304 (zero rate-limit cost).
func (c *Client) ListOpenPullsETag(ctx context.Context, repo, ifNoneMatch string) (pulls []PullRequest, etag string, notModified bool, err error) {
	headers := map[string]string{}
	if ifNoneMatch != "" {
		headers["If-None-Match"] = ifNoneMatch
	}
	path := fmt.Sprintf("repos/%s/pulls?state=open&base=main&per_page=100", repo)
	resp, data, err := c.do(ctx, http.MethodGet, path, nil, headers)
	if err != nil {
		return nil, "", false, err
	}
	if resp.StatusCode == http.StatusNotModified {
		return nil, ifNoneMatch, true, nil
	}
	if err := checkStatus(resp, http.MethodGet, path); err != nil {
		return nil, "", false, err
	}
	if err := json.Unmarshal(data, &pulls); err != nil {
		return nil, "", false, err
	}
	return pulls, resp.Header.Get("ETag"), false, nil
}

// ListOpenPulls lists open PRs targeting main.
func (c *Client) ListOpenPulls(ctx context.Context, repo string) ([]PullRequest, error) {
	pulls, _, _, err := c.ListOpenPullsETag(ctx, repo, "")
	return pulls, err
}

// ListOpenPullsByHead lists open PRs targeting main for a specific owner:branch.
func (c *Client) ListOpenPullsByHead(ctx context.Context, repo, owner, branch string) ([]PullRequest, error) {
	q := url.Values{}
	q.Set("state", "open")
	q.Set("base", "main")
	q.Set("head", owner+":"+branch)
	path := fmt.Sprintf("repos/%s/pulls?%s", repo, q.Encode())
	resp, data, err := c.do(ctx, http.MethodGet, path, nil, nil)
	if err != nil {
		return nil, err
	}
	if err := checkStatus(resp, http.MethodGet, path); err != nil {
		return nil, err
	}
	var pulls []PullRequest
	if err := json.Unmarshal(data, &pulls); err != nil {
		return nil, err
	}
	return pulls, nil
}

// GetPull fetches a single PR by number.
func (c *Client) GetPull(ctx context.Context, repo string, number int) (*PullRequest, error) {
	path := fmt.Sprintf("repos/%s/pulls/%d", repo, number)
	resp, data, err := c.do(ctx, http.MethodGet, path, nil, nil)
	if err != nil {
		return nil, err
	}
	if err := checkStatus(resp, http.MethodGet, path); err != nil {
		return nil, err
	}
	var pr PullRequest
	if err := json.Unmarshal(data, &pr); err != nil {
		return nil, err
	}
	return &pr, nil
}

// CreatePull opens a pull request against base.
func (c *Client) CreatePull(ctx context.Context, repo, title, head, base, body string) (*PullRequest, error) {
	path := fmt.Sprintf("repos/%s/pulls", repo)
	payload := map[string]string{
		"title": title,
		"head":  head,
		"base":  base,
		"body":  body,
	}
	resp, data, err := c.do(ctx, http.MethodPost, path, payload, nil)
	if err != nil {
		return nil, err
	}
	if err := checkStatus(resp, http.MethodPost, path); err != nil {
		return nil, err
	}
	var pr PullRequest
	if err := json.Unmarshal(data, &pr); err != nil {
		return nil, err
	}
	return &pr, nil
}

// ListReviews paginates all reviews for a pull request.
func (c *Client) ListReviews(ctx context.Context, repo string, number int) ([]Review, error) {
	nextURL := fmt.Sprintf("repos/%s/pulls/%d/reviews?per_page=100", repo, number)
	var all []Review
	for page := 0; nextURL != "" && page < 50; page++ {
		resp, data, err := c.do(ctx, http.MethodGet, nextURL, nil, nil)
		if err != nil {
			return nil, err
		}
		if err := checkStatus(resp, http.MethodGet, nextURL); err != nil {
			return nil, err
		}
		var batch []Review
		if err := json.Unmarshal(data, &batch); err != nil {
			return nil, err
		}
		all = append(all, batch...)
		m := nextLinkRe.FindStringSubmatch(resp.Header.Get("Link"))
		if m != nil {
			nextURL = m[1]
		} else {
			nextURL = ""
		}
	}
	return all, nil
}

// CreateReview posts a pull request review on commitID.
func (c *Client) CreateReview(ctx context.Context, repo string, number int, event, commitID, body string) (*Review, error) {
	path := fmt.Sprintf("repos/%s/pulls/%d/reviews", repo, number)
	payload := map[string]string{
		"event":     event,
		"commit_id": commitID,
		"body":      body,
	}
	resp, data, err := c.do(ctx, http.MethodPost, path, payload, nil)
	if err != nil {
		return nil, err
	}
	if err := checkStatus(resp, http.MethodPost, path); err != nil {
		return nil, err
	}
	var rev Review
	if err := json.Unmarshal(data, &rev); err != nil {
		return nil, err
	}
	return &rev, nil
}

// CreateStatus sets a commit status on sha.
func (c *Client) CreateStatus(ctx context.Context, repo, sha, state, statusContext, description, targetURL string) error {
	path := fmt.Sprintf("repos/%s/statuses/%s", repo, sha)
	payload := map[string]string{
		"state":       state,
		"context":     statusContext,
		"description": description,
		"target_url":  targetURL,
	}
	resp, _, err := c.do(ctx, http.MethodPost, path, payload, nil)
	if err != nil {
		return err
	}
	return checkStatus(resp, http.MethodPost, path)
}

// CreateIssueComment posts a comment on an issue or pull request.
func (c *Client) CreateIssueComment(ctx context.Context, repo string, number int, body string) error {
	path := fmt.Sprintf("repos/%s/issues/%d/comments", repo, number)
	resp, _, err := c.do(ctx, http.MethodPost, path, map[string]string{"body": body}, nil)
	if err != nil {
		return err
	}
	return checkStatus(resp, http.MethodPost, path)
}

// ListPullsByHeadAll lists pull requests (all states) targeting main for owner:branch.
func (c *Client) ListPullsByHeadAll(ctx context.Context, repo, owner, branch string) ([]PullRequest, error) {
	q := url.Values{}
	q.Set("state", "all")
	q.Set("base", "main")
	q.Set("head", owner+":"+branch)
	path := fmt.Sprintf("repos/%s/pulls?%s", repo, q.Encode())
	resp, data, err := c.do(ctx, http.MethodGet, path, nil, nil)
	if err != nil {
		return nil, err
	}
	if err := checkStatus(resp, http.MethodGet, path); err != nil {
		return nil, err
	}
	var pulls []PullRequest
	if err := json.Unmarshal(data, &pulls); err != nil {
		return nil, err
	}
	return pulls, nil
}

// UpdatePullBody updates the body of a pull request.
func (c *Client) UpdatePullBody(ctx context.Context, repo string, number int, body string) error {
	path := fmt.Sprintf("repos/%s/pulls/%d", repo, number)
	resp, _, err := c.do(ctx, http.MethodPatch, path, map[string]string{"body": body}, nil)
	if err != nil {
		return err
	}
	return checkStatus(resp, http.MethodPatch, path)
}

// CreateIssue opens a GitHub issue on repo.
func (c *Client) CreateIssue(ctx context.Context, repo, title, body string) error {
	path := fmt.Sprintf("repos/%s/issues", repo)
	resp, _, err := c.do(ctx, http.MethodPost, path, map[string]string{"title": title, "body": body}, nil)
	if err != nil {
		return err
	}
	return checkStatus(resp, http.MethodPost, path)
}

// DispatchWorkflow dispatches a workflow_dispatch event on ref.
func (c *Client) DispatchWorkflow(ctx context.Context, repo, workflowFile, ref string, inputs map[string]string) error {
	path := fmt.Sprintf("repos/%s/actions/workflows/%s/dispatches", repo, workflowFile)
	payload := map[string]any{
		"ref":    ref,
		"inputs": inputs,
	}
	resp, _, err := c.do(ctx, http.MethodPost, path, payload, nil)
	if err != nil {
		return err
	}
	return checkStatus(resp, http.MethodPost, path)
}
