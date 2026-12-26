package healer

import (
	"bufio"
	"context"
	"crypto/tls"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/netip"
	"net/url"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"
)

const (
	MaxFetchBytes = 2 * 1024 * 1024
	MaxBOMBytes   = 5 * 1024 * 1024
)

var (
	cgnatPrefix = netip.MustParsePrefix("100.64.0.0/10")
	urlTokenRe  = regexp.MustCompile(`(?i)"((?:https?|ftps?)://[^"\r\n]+)"|'((?:https?|ftps?)://[^'\r\n]+)'|((?:https?|ftps?)://[^\s<>]+)`)
	nonAlnumRe  = regexp.MustCompile(`[^a-z0-9]+`)
	pasvRe      = regexp.MustCompile(`\((\d+),(\d+),(\d+),(\d+),(\d+),(\d+)\)`)
)

var sensitiveKeyTokens = []string{
	"key", "token", "secret", "pass", "pwd", "auth", "sig", "jwt", "cred", "session", "cookie", "bearer",
}

// IsPublicIP reports whether rawIP is a globally routable public IP (blocking private,
// loopback, link-local, CGNAT 100.64.0.0/10, multicast, and unspecified addresses).
func IsPublicIP(rawIP string) bool {
	addr, err := netip.ParseAddr(rawIP)
	if err != nil {
		return false
	}
	addr = addr.Unmap()
	if addr.Is4() && cgnatPrefix.Contains(addr) {
		return false
	}
	if addr.IsPrivate() || addr.IsLoopback() || addr.IsLinkLocalUnicast() ||
		addr.IsLinkLocalMulticast() || addr.IsMulticast() || addr.IsUnspecified() ||
		addr.IsInterfaceLocalMulticast() {
		return false
	}
	return addr.IsGlobalUnicast()
}

// ResolvePublicIPs resolves host and rejects any non-public IP address.
func ResolvePublicIPs(ctx context.Context, host string) ([]string, error) {
	if host == "" {
		return nil, errors.New("URL missing hostname")
	}
	addrs, err := net.DefaultResolver.LookupIPAddr(ctx, host)
	if err != nil {
		return nil, err
	}
	var ips []string
	seen := map[string]struct{}{}
	for _, a := range addrs {
		s := a.IP.String()
		if !IsPublicIP(s) {
			return nil, fmt.Errorf("blocked non-public destination IP for host: %s", host)
		}
		if _, ok := seen[s]; !ok {
			seen[s] = struct{}{}
			ips = append(ips, s)
		}
	}
	if len(ips) == 0 {
		return nil, fmt.Errorf("no public IP addresses resolved for host: %s", host)
	}
	return ips, nil
}

// IsSensitiveQueryKey reports whether a query parameter name looks like a secret/token.
func IsSensitiveQueryKey(key string) bool {
	norm := nonAlnumRe.ReplaceAllString(strings.ToLower(key), "")
	for _, tok := range sensitiveKeyTokens {
		if strings.Contains(norm, tok) {
			return true
		}
	}
	return false
}

// HasSensitiveQueryParams reports whether query string contains any sensitive parameter key.
func HasSensitiveQueryParams(rawQuery string) bool {
	if rawQuery == "" {
		return false
	}
	vals, err := url.ParseQuery(rawQuery)
	if err != nil {
		return true
	}
	for k := range vals {
		if IsSensitiveQueryKey(k) {
			return true
		}
	}
	return false
}

func redactSingleURL(raw string) string {
	u, err := url.Parse(raw)
	if err != nil || u.Hostname() == "" {
		return "<redacted-url>"
	}
	if port := u.Port(); port != "" {
		if _, err := strconv.Atoi(port); err != nil {
			return "<redacted-url>"
		}
	}
	host := u.Hostname()
	if strings.Contains(host, ":") && !strings.HasPrefix(host, "[") {
		host = "[" + host + "]"
	}
	portSuffix := ""
	if p := u.Port(); p != "" {
		portSuffix = ":" + p
	}
	return fmt.Sprintf("%s://%s%s/<redacted>", strings.ToLower(u.Scheme), host, portSuffix)
}

// RedactSensitiveURLs strips userinfo, path, query, and fragment from all URLs in text.
func RedactSensitiveURLs(text string) string {
	return urlTokenRe.ReplaceAllStringFunc(text, func(match string) string {
		m := urlTokenRe.FindStringSubmatch(match)
		switch {
		case m[1] != "":
			return `"` + redactSingleURL(m[1]) + `"`
		case m[2] != "":
			return `'` + redactSingleURL(m[2]) + `'`
		default:
			return redactSingleURL(m[3])
		}
	})
}

// RedactCredentialedURLs redacts only URLs containing embedded credentials, sensitive query
// parameters, or invalid syntax, leaving public API URLs intact in Python source context.
func RedactCredentialedURLs(text string) string {
	return urlTokenRe.ReplaceAllStringFunc(text, func(match string) string {
		m := urlTokenRe.FindStringSubmatch(match)
		quote, raw := "", m[3]
		if m[1] != "" {
			quote, raw = `"`, m[1]
		} else if m[2] != "" {
			quote, raw = `'`, m[2]
		}
		u, err := url.Parse(raw)
		if err != nil {
			return quote + "<redacted-url>" + quote
		}
		if u.User != nil || HasSensitiveQueryParams(u.RawQuery) {
			return quote + redactSingleURL(raw) + quote
		}
		return match
	})
}

// TextHasCredentialedURL reports whether any URL token in text contains credentials or sensitive query keys.
func TextHasCredentialedURL(text string) bool {
	for _, m := range urlTokenRe.FindAllStringSubmatch(text, -1) {
		raw := m[1]
		if raw == "" {
			raw = m[2]
		}
		if raw == "" {
			raw = m[3]
		}
		u, err := url.Parse(raw)
		if err != nil {
			continue
		}
		if u.User != nil || HasSensitiveQueryParams(u.RawQuery) {
			return true
		}
	}
	return false
}

// CanonicalURL matches brief_healer/replay_script canonical URL key formatting.
func CanonicalURL(rawURL string, extraParams map[string]string) (string, error) {
	u, err := url.Parse(rawURL)
	if err != nil {
		return "", err
	}
	type pair struct{ k, v string }
	var pairs []pair
	if u.RawQuery != "" {
		for _, part := range strings.Split(u.RawQuery, "&") {
			if part == "" {
				continue
			}
			k, v, _ := strings.Cut(part, "=")
			dk, _ := url.QueryUnescape(k)
			dv, _ := url.QueryUnescape(v)
			pairs = append(pairs, pair{dk, dv})
		}
	}
	for k, v := range extraParams {
		pairs = append(pairs, pair{k, v})
	}
	sort.Slice(pairs, func(i, j int) bool {
		if pairs[i].k != pairs[j].k {
			return pairs[i].k < pairs[j].k
		}
		return pairs[i].v < pairs[j].v
	})
	var qParts []string
	for _, p := range pairs {
		qParts = append(qParts, url.QueryEscape(p.k)+"="+url.QueryEscape(p.v))
	}
	path := u.Path
	if path == "" {
		path = "/"
	}
	base := fmt.Sprintf("%s://%s%s", strings.ToLower(u.Scheme), strings.ToLower(u.Host), path)
	if len(qParts) > 0 {
		return base + "?" + strings.Join(qParts, "&"), nil
	}
	return base, nil
}

// FetchOptions controls public-IP fetch limits (injectable resolver for tests).
type FetchOptions struct {
	MaxBytes     int64
	MaxRedirects int
	Timeout      time.Duration
	ResolveFunc  func(ctx context.Context, host string) ([]string, error)
}

func validatePublicURL(raw string) (*url.URL, error) {
	u, err := url.Parse(raw)
	if err != nil {
		return nil, fmt.Errorf("invalid URL: %w", err)
	}
	scheme := strings.ToLower(u.Scheme)
	if scheme != "http" && scheme != "https" {
		return nil, fmt.Errorf("blocked unsupported URL scheme: %s", u.Scheme)
	}
	if u.User != nil {
		return nil, errors.New("blocked URL containing embedded credentials")
	}
	if HasSensitiveQueryParams(u.RawQuery) {
		return nil, errors.New("blocked URL containing sensitive query parameters")
	}
	if u.Hostname() == "" {
		return nil, errors.New("URL missing hostname")
	}
	return u, nil
}

// FetchPublicURL fetches rawURL strictly over validated public IPs with per-redirect
// revalidation, response size cap, and an absolute wall-clock deadline.
func FetchPublicURL(ctx context.Context, rawURL string, opts FetchOptions) ([]byte, error) {
	maxBytes := opts.MaxBytes
	if maxBytes <= 0 {
		maxBytes = MaxFetchBytes
	}
	maxRedirects := opts.MaxRedirects
	if maxRedirects <= 0 {
		maxRedirects = 3
	}
	timeout := opts.Timeout
	if timeout <= 0 {
		timeout = 20 * time.Second
	}
	resolve := opts.ResolveFunc
	if resolve == nil {
		resolve = ResolvePublicIPs
	}

	reqCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()

	if _, err := validatePublicURL(rawURL); err != nil {
		return nil, err
	}

	dialer := &net.Dialer{Timeout: 15 * time.Second}
	transport := &http.Transport{
		Proxy: nil,
		TLSClientConfig: &tls.Config{
			MinVersion: tls.VersionTLS12,
		},
		DialContext: func(dCtx context.Context, network, addr string) (net.Conn, error) {
			host, port, err := net.SplitHostPort(addr)
			if err != nil {
				return nil, err
			}
			ips, err := resolve(dCtx, host)
			if err != nil {
				return nil, err
			}
			return dialer.DialContext(dCtx, "tcp", net.JoinHostPort(ips[0], port))
		},
	}
	defer transport.CloseIdleConnections()

	client := &http.Client{
		Transport: transport,
		CheckRedirect: func(req *http.Request, via []*http.Request) error {
			if len(via) > maxRedirects {
				return errors.New("public fetch exceeded maximum redirects")
			}
			if _, err := validatePublicURL(req.URL.String()); err != nil {
				return err
			}
			return nil
		},
	}

	req, err := http.NewRequestWithContext(reqCtx, http.MethodGet, rawURL, nil)
	if err != nil {
		return nil, err
	}
	req.Header.Set("User-Agent", "kindle-brief/0.1 (+https://github.com/0xf3dz/kindle-suite)")
	req.Header.Set("Accept", "*/*")

	resp, err := client.Do(req)
	if err != nil {
		if errors.Is(reqCtx.Err(), context.DeadlineExceeded) {
			return nil, errors.New("public fetch exceeded wall-clock deadline")
		}
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("public fetch returned HTTP %d", resp.StatusCode)
	}
	data, err := io.ReadAll(io.LimitReader(resp.Body, maxBytes+1))
	if err != nil {
		if errors.Is(reqCtx.Err(), context.DeadlineExceeded) {
			return nil, errors.New("public fetch exceeded wall-clock deadline")
		}
		return nil, err
	}
	if int64(len(data)) > maxBytes {
		return nil, errors.New("public fetch response exceeded maximum size")
	}
	return data, nil
}

// FetchBOMProducts downloads BOM XML forecasts from ftp.bom.gov.au over passive FTP
// pinned to a validated public IP with strict byte and wall-clock limits.
func FetchBOMProducts(ctx context.Context, maxBytes int64, timeout time.Duration) (map[string][]byte, error) {
	if maxBytes <= 0 {
		maxBytes = MaxBOMBytes
	}
	if timeout <= 0 {
		timeout = 25 * time.Second
	}
	fCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()

	ips, err := ResolvePublicIPs(fCtx, "ftp.bom.gov.au")
	if err != nil {
		return nil, err
	}
	dialer := &net.Dialer{Timeout: 12 * time.Second}
	conn, err := dialer.DialContext(fCtx, "tcp", net.JoinHostPort(ips[0], "21"))
	if err != nil {
		return nil, fmt.Errorf("BOM FTP connect failed: %w", err)
	}
	defer conn.Close()
	if dl, ok := fCtx.Deadline(); ok {
		_ = conn.SetDeadline(dl)
	}

	br := bufio.NewReader(conn)
	readResp := func() (int, string, error) {
		var lines []string
		var code int
		for {
			line, err := br.ReadString('\n')
			if err != nil {
				return 0, "", err
			}
			line = strings.TrimRight(line, "\r\n")
			lines = append(lines, line)
			if len(line) >= 4 && line[3] == ' ' {
				c, err := strconv.Atoi(line[:3])
				if err == nil {
					code = c
					break
				}
			}
		}
		return code, strings.Join(lines, "\n"), nil
	}
	sendCmd := func(cmd string) (int, string, error) {
		if _, err := fmt.Fprintf(conn, "%s\r\n", cmd); err != nil {
			return 0, "", err
		}
		return readResp()
	}

	if code, _, err := readResp(); err != nil || code != 220 {
		return nil, fmt.Errorf("BOM FTP greeting failed (code %d): %v", code, err)
	}
	if code, _, err := sendCmd("USER anonymous"); err != nil || (code != 230 && code != 331) {
		return nil, fmt.Errorf("BOM FTP USER failed (code %d)", code)
	} else if code == 331 {
		if pCode, _, err := sendCmd("PASS anonymous@"); err != nil || pCode != 230 {
			return nil, fmt.Errorf("BOM FTP PASS failed (code %d)", pCode)
		}
	}
	if code, _, err := sendCmd("TYPE I"); err != nil || code != 200 {
		return nil, fmt.Errorf("BOM FTP TYPE I failed (code %d)", code)
	}

	products := map[string][]byte{}
	for _, prod := range []string{"IDQ11295", "IDQ10090"} {
		code, resp, err := sendCmd("PASV")
		if err != nil || code != 227 {
			return nil, fmt.Errorf("BOM FTP PASV failed (code %d)", code)
		}
		m := pasvRe.FindStringSubmatch(resp)
		if m == nil {
			return nil, errors.New("BOM FTP malformed PASV response")
		}
		dataIP := fmt.Sprintf("%s.%s.%s.%s", m[1], m[2], m[3], m[4])
		if !IsPublicIP(dataIP) {
			return nil, errors.New("BOM FTP PASV returned non-public IP")
		}
		p1, _ := strconv.Atoi(m[5])
		p2, _ := strconv.Atoi(m[6])
		dataPort := p1*256 + p2

		dataConn, err := dialer.DialContext(fCtx, "tcp", net.JoinHostPort(dataIP, strconv.Itoa(dataPort)))
		if err != nil {
			return nil, fmt.Errorf("BOM FTP data connect failed: %w", err)
		}
		if dl, ok := fCtx.Deadline(); ok {
			_ = dataConn.SetDeadline(dl)
		}
		retrCmd := fmt.Sprintf("RETR /anon/gen/fwo/%s.xml", prod)
		rCode, _, err := sendCmd(retrCmd)
		if err != nil || (rCode != 125 && rCode != 150) {
			_ = dataConn.Close()
			return nil, fmt.Errorf("BOM FTP RETR %s failed (code %d)", prod, rCode)
		}
		body, err := io.ReadAll(io.LimitReader(dataConn, maxBytes+1))
		_ = dataConn.Close()
		if err != nil {
			return nil, fmt.Errorf("BOM FTP read %s failed: %w", prod, err)
		}
		if int64(len(body)) > maxBytes {
			return nil, fmt.Errorf("BOM product %s exceeded maximum size", prod)
		}
		if doneCode, _, err := readResp(); err != nil || (doneCode != 226 && doneCode != 250) {
			return nil, fmt.Errorf("BOM FTP transfer completion failed (code %d)", doneCode)
		}
		products[retrCmd] = body
	}
	_, _, _ = sendCmd("QUIT")
	return products, nil
}
