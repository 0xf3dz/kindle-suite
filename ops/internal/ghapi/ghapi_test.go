package ghapi

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestETagAndPagination(t *testing.T) {
	var srv *httptest.Server
	srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer secret-tok" {
			http.Error(w, "unauthorized", http.StatusUnauthorized)
			return
		}
		switch r.URL.Path {
		case "/repos/o/r/pulls":
			if r.Header.Get("If-None-Match") == `"etag-empty"` {
				w.WriteHeader(http.StatusNotModified)
				return
			}
			w.Header().Set("ETag", `"etag-empty"`)
			_, _ = w.Write([]byte("[]"))
		case "/repos/o/r/pulls/5/reviews":
			if r.URL.Query().Get("page") == "2" {
				_ = json.NewEncoder(w).Encode([]Review{{ID: 2, State: "APPROVED"}})
				return
			}
			w.Header().Set("Link", fmt.Sprintf(`<%s/repos/o/r/pulls/5/reviews?page=2>; rel="next"`, srv.URL))
			_ = json.NewEncoder(w).Encode([]Review{{ID: 1, State: "CHANGES_REQUESTED"}})
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()

	c := New("secret-tok")
	c.BaseURL = srv.URL
	ctx := context.Background()

	pulls, etag, notMod, err := c.ListOpenPullsETag(ctx, "o/r", "")
	if err != nil || notMod || len(pulls) != 0 || etag != `"etag-empty"` {
		t.Fatalf("first poll = (%v, %q, %v, %v)", pulls, etag, notMod, err)
	}
	_, _, notMod, err = c.ListOpenPullsETag(ctx, "o/r", etag)
	if err != nil || !notMod {
		t.Fatalf("second poll expected 304, got notMod=%v err=%v", notMod, err)
	}

	revs, err := c.ListReviews(ctx, "o/r", 5)
	if err != nil || len(revs) != 2 || revs[1].State != "APPROVED" {
		t.Fatalf("ListReviews = (%v, %v)", revs, err)
	}
}
