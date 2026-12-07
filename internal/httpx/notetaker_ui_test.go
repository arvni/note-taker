package httpx

import (
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/arvinizadi/fathom/internal/rbac"
)

// The proxy must (1) strip the /notetaker prefix so the notetaker sees its own
// routes, (2) preserve the public Host so the notetaker's same-origin check
// passes, and (3) set the reviewer email from the signed-in principal only,
// never from a client-supplied header.
func TestNotetakerUIProxyRewritesRequest(t *testing.T) {
	var gotPath, gotHost, gotEmail string
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotPath, gotHost, gotEmail = r.URL.Path, r.Host, r.Header.Get("X-Forwarded-Email")
		w.WriteHeader(http.StatusOK)
	}))
	defer upstream.Close()

	h := NewNotetakerUIHandler(upstream.URL, "X-Forwarded-Email", nil)
	if h == nil {
		t.Fatal("handler is nil for a valid URL")
	}

	req := httptest.NewRequest(http.MethodGet, "/notetaker/meetings/abc/audio", nil)
	req.Host = "note-taker.example"
	req.Header.Set("X-Forwarded-Email", "spoof@evil.example") // must be overwritten
	req = req.WithContext(withPrincipal(req.Context(), &rbac.Principal{Email: "user@lab.test"}, ""))

	h.proxy.ServeHTTP(httptest.NewRecorder(), req)

	if gotPath != "/meetings/abc/audio" {
		t.Errorf("path = %q, want /meetings/abc/audio (prefix not stripped)", gotPath)
	}
	if gotHost != "note-taker.example" {
		t.Errorf("host = %q, want note-taker.example (public host not preserved)", gotHost)
	}
	if gotEmail != "user@lab.test" {
		t.Errorf("reviewer = %q, want user@lab.test (client header not replaced by principal)", gotEmail)
	}
}

func TestNotetakerUIHandlerNilWithoutURL(t *testing.T) {
	if NewNotetakerUIHandler("", "", nil) != nil {
		t.Error("expected nil handler when NOTETAKER_URL is empty")
	}
}
