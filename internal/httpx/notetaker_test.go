package httpx

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/arvinizadi/fathom/internal/calendar"
	"github.com/arvinizadi/fathom/internal/db"
	"github.com/arvinizadi/fathom/internal/email"
	"github.com/arvinizadi/fathom/internal/onboarding"
)

const ntToken = "0123456789abcdef0123456789abcdef"

type recordingSender struct {
	sent []email.Message
	fail map[string]bool
}

func (s *recordingSender) Send(_ context.Context, m email.Message) error {
	if s.fail[m.To] {
		return errors.New("smtp down")
	}
	s.sent = append(s.sent, m)
	return nil
}

func ntSetup(t *testing.T, meta map[string]any, notify bool) (*http.ServeMux, *recordingSender, string) {
	t.Helper()
	root := t.TempDir()
	dir := filepath.Join(root, "2026-11-20_Ops_ntabc")
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	b, _ := json.Marshal(meta)
	_ = os.WriteFile(filepath.Join(dir, "metadata.json"), b, 0o644)
	_ = os.WriteFile(filepath.Join(dir, "summary.txt"), []byte("== Overview ==\nCBC released."), 0o644)
	_ = os.WriteFile(filepath.Join(dir, "transcript.txt"), []byte("[00:00:01] Ahmed: hi"), 0o644)
	sender := &recordingSender{fail: map[string]bool{}}
	resolve := onboarding.Resolver(func(context.Context, db.OrgID) (email.Sender, onboarding.Brand) {
		return sender, onboarding.Brand{FromAddr: "notes@lab.test", CompanyName: "Lab"}
	})
	match := func(context.Context, db.OrgID, time.Time, time.Duration, string) ([]calendar.Attendee, error) {
		return []calendar.Attendee{{Email: "Matched@Lab.test"}}, nil
	}
	mux := http.NewServeMux()
	NewNotetakerHandler(root, ntToken, 1, notify, resolve, match).Register(mux)
	return mux, sender, dir
}

func ntPost(mux *http.ServeMux, token, body string) *httptest.ResponseRecorder {
	req := httptest.NewRequest(http.MethodPost, "/internal/notetaker/published", strings.NewReader(body))
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	rec := httptest.NewRecorder()
	mux.ServeHTTP(rec, req)
	return rec
}

var ntMeta = map[string]any{
	"source": "notetaker", "title": "Ops", "dateString": "2026-11-20T09:05:00Z",
	"participants": []string{"Ahmed@Lab.test", "sara@lab.test", "not an email"},
}

func TestNotetakerPublishedEmailsAttendeesOnce(t *testing.T) {
	mux, sender, dir := ntSetup(t, ntMeta, true)
	rec := ntPost(mux, ntToken, `{"dir":"2026-11-20_Ops_ntabc"}`)
	if rec.Code != http.StatusOK {
		t.Fatalf("status %d: %s", rec.Code, rec.Body)
	}
	if len(sender.sent) != 2 || sender.sent[0].To != "ahmed@lab.test" || sender.sent[1].To != "sara@lab.test" {
		t.Fatalf("sent %+v", sender.sent)
	}
	m := sender.sent[0]
	if m.Subject != "Meeting notes: Ops" || m.From != "notes@lab.test" || len(m.Attachments) != 2 ||
		!strings.Contains(m.HTMLBody, "CBC released.") {
		t.Fatalf("message %+v", m)
	}
	if !fileExists(filepath.Join(dir, ".notified")) {
		t.Fatal("marker not written")
	}
	again := ntPost(mux, ntToken, `{"dir":"2026-11-20_Ops_ntabc"}`)
	if !strings.Contains(again.Body.String(), "already emailed") || len(sender.sent) != 2 {
		t.Fatalf("second call must not resend: %s", again.Body)
	}
}

func TestNotetakerPublishedFallsBackToCalendarMatch(t *testing.T) {
	meta := map[string]any{"source": "notetaker", "title": "Ops", "dateString": "2026-11-20T09:05:00Z"}
	mux, sender, _ := ntSetup(t, meta, true)
	ntPost(mux, ntToken, `{"dir":"2026-11-20_Ops_ntabc"}`)
	if len(sender.sent) != 1 || sender.sent[0].To != "matched@lab.test" {
		t.Fatalf("sent %+v", sender.sent)
	}
}

func TestNotetakerPublishedAllFailedIsRetryable(t *testing.T) {
	mux, sender, dir := ntSetup(t, ntMeta, true)
	sender.fail["ahmed@lab.test"], sender.fail["sara@lab.test"] = true, true
	rec := ntPost(mux, ntToken, `{"dir":"2026-11-20_Ops_ntabc"}`)
	if rec.Code != http.StatusBadGateway || fileExists(filepath.Join(dir, ".notified")) {
		t.Fatalf("status %d, marker %v", rec.Code, fileExists(filepath.Join(dir, ".notified")))
	}
}

func TestNotetakerPublishedGuards(t *testing.T) {
	mux, sender, _ := ntSetup(t, ntMeta, true)
	cases := []struct {
		token, body string
		want        int
	}{
		{"", `{"dir":"2026-11-20_Ops_ntabc"}`, http.StatusUnauthorized},
		{strings.Repeat("x", 32), `{"dir":"2026-11-20_Ops_ntabc"}`, http.StatusUnauthorized},
		{ntToken, `{"dir":"../etc"}`, http.StatusBadRequest},
		{ntToken, `{"dir":"missing"}`, http.StatusNotFound},
	}
	for _, c := range cases {
		if rec := ntPost(mux, c.token, c.body); rec.Code != c.want {
			t.Errorf("token=%q body=%s: status %d, want %d", c.token, c.body, rec.Code, c.want)
		}
	}
	if len(sender.sent) != 0 {
		t.Fatal("nothing may be sent")
	}

	// Fireflies folders are not the notetaker's to announce.
	ff, sender2, _ := ntSetup(t, map[string]any{"title": "Ops", "participants": []string{"a@lab.test"}}, true)
	if rec := ntPost(ff, ntToken, `{"dir":"2026-11-20_Ops_ntabc"}`); rec.Code != http.StatusNotFound || len(sender2.sent) != 0 {
		t.Fatalf("fireflies folder: status %d", rec.Code)
	}
}

func TestNotetakerPublishedRespectsSwitchAndMissingToken(t *testing.T) {
	off, sender, _ := ntSetup(t, ntMeta, false)
	if rec := ntPost(off, ntToken, `{"dir":"2026-11-20_Ops_ntabc"}`); !strings.Contains(rec.Body.String(), "turned off") || len(sender.sent) != 0 {
		t.Fatalf("notify off: %s", rec.Body)
	}
	mux := http.NewServeMux()
	NewNotetakerHandler(t.TempDir(), "", 1, true, nil, nil).Register(mux)
	if rec := ntPost(mux, "", `{}`); rec.Code != http.StatusNotFound {
		t.Fatalf("no token configured: status %d, want 404", rec.Code)
	}
}

func TestNotetakerKeys(t *testing.T) {
	mux := http.NewServeMux()
	var askedOrg db.OrgID
	NewNotetakerHandler(t.TempDir(), ntToken, 7, true, nil, nil).
		WithKeys(func(_ context.Context, org db.OrgID) (NotetakerKeys, error) {
			askedOrg = org
			return NotetakerKeys{ElevenLabs: "el-key", Anthropic: ""}, nil
		}).Register(mux)
	get := func(token string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodGet, "/internal/notetaker/keys", nil)
		if token != "" {
			req.Header.Set("Authorization", "Bearer "+token)
		}
		rec := httptest.NewRecorder()
		mux.ServeHTTP(rec, req)
		return rec
	}
	if rec := get(""); rec.Code != http.StatusUnauthorized || strings.Contains(rec.Body.String(), "el-key") {
		t.Fatalf("no token: %d %s", rec.Code, rec.Body)
	}
	if rec := get(strings.Repeat("x", 32)); rec.Code != http.StatusUnauthorized {
		t.Fatalf("wrong token: %d", rec.Code)
	}
	rec := get(ntToken)
	if rec.Code != http.StatusOK || rec.Header().Get("Cache-Control") != "no-store" || askedOrg != 7 {
		t.Fatalf("status %d cache %q org %d", rec.Code, rec.Header().Get("Cache-Control"), askedOrg)
	}
	var got map[string]string
	_ = json.Unmarshal(rec.Body.Bytes(), &got)
	if got["elevenlabs_api_key"] != "el-key" || len(got) != 1 {
		t.Fatalf("body %v: unset keys must be left out", got)
	}

	// Without WithKeys (or without a token) the route does not exist.
	bare := http.NewServeMux()
	NewNotetakerHandler(t.TempDir(), ntToken, 1, true, nil, nil).Register(bare)
	req := httptest.NewRequest(http.MethodGet, "/internal/notetaker/keys", nil)
	req.Header.Set("Authorization", "Bearer "+ntToken)
	r2 := httptest.NewRecorder()
	bare.ServeHTTP(r2, req)
	if r2.Code != http.StatusNotFound {
		t.Fatalf("keys without WithKeys: %d", r2.Code)
	}
}
