package httpx

import (
	"context"
	"crypto/subtle"
	"encoding/json"
	"log"
	"net/http"
	"net/mail"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/arvinizadi/fathom/internal/calendar"
	"github.com/arvinizadi/fathom/internal/db"
	"github.com/arvinizadi/fathom/internal/email"
	"github.com/arvinizadi/fathom/internal/onboarding"
)

// NotetakerHandler receives "meeting published" calls from the in-house
// notetaker and emails the notes to the meeting's attendees, exactly like the
// Fireflies auto-notify: same sender, same email, same attachments
// (summary.txt + transcript.txt), same `.notified` marker for idempotency.
//
// Route: POST /internal/notetaker/published, bearer NOTETAKER_TOKEN. It is
// meant for the Docker network only; Caddy refuses /internal/* from outside.
type NotetakerHandler struct {
	root     string
	token    string
	adminOrg db.OrgID
	notify   bool

	senderFor      onboarding.Resolver
	matchAttendees func(ctx context.Context, org db.OrgID, start time.Time, window time.Duration, title string) ([]calendar.Attendee, error)

	keysFor func(ctx context.Context, org db.OrgID) (NotetakerKeys, error)

	mu sync.Mutex // one meeting at a time: no double send on concurrent retries
}

// NotetakerKeys are the API keys the notetaker uses, entered in Settings.
// Empty means "not set in Settings": the notetaker then uses its own env.
type NotetakerKeys struct {
	ElevenLabs string `json:"elevenlabs_api_key,omitempty"`
	Anthropic  string `json:"anthropic_api_key,omitempty"`
}

// WithKeys serves GET /internal/notetaker/keys, so the keys live encrypted in
// fathom's Settings instead of in the notetaker's env file.
func (h *NotetakerHandler) WithKeys(keysFor func(ctx context.Context, org db.OrgID) (NotetakerKeys, error)) *NotetakerHandler {
	h.keysFor = keysFor
	return h
}

func NewNotetakerHandler(root, token string, adminOrg db.OrgID, notify bool,
	senderFor onboarding.Resolver,
	match func(ctx context.Context, org db.OrgID, start time.Time, window time.Duration, title string) ([]calendar.Attendee, error),
) *NotetakerHandler {
	return &NotetakerHandler{root: root, token: token, adminOrg: adminOrg, notify: notify,
		senderFor: senderFor, matchAttendees: match}
}

func (h *NotetakerHandler) Register(mux *http.ServeMux) {
	mux.HandleFunc("POST /internal/notetaker/published", h.published)
	mux.HandleFunc("GET /internal/notetaker/keys", h.keys)
}

type notetakerMeta struct {
	Source       string   `json:"source"`
	Title        string   `json:"title"`
	DateString   string   `json:"dateString"`
	Participants []string `json:"participants"`
}

type publishedResp struct {
	Sent       int      `json:"sent"`
	Failed     []string `json:"failed"`
	Recipients []string `json:"recipients"`
	Skipped    string   `json:"skipped,omitempty"`
}

func (h *NotetakerHandler) authorised(r *http.Request) bool {
	if len(h.token) < 32 {
		return false
	}
	want := "Bearer " + h.token
	got := r.Header.Get("Authorization")
	return subtle.ConstantTimeCompare([]byte(got), []byte(want)) == 1
}

func (h *NotetakerHandler) published(w http.ResponseWriter, r *http.Request) {
	if len(h.token) < 32 {
		http.NotFound(w, r)
		return
	}
	if !h.authorised(r) {
		writeErr(w, http.StatusUnauthorized, "unauthorised")
		return
	}
	var req struct {
		Dir string `json:"dir"`
	}
	if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 1<<16)).Decode(&req); err != nil || !safeSegment(req.Dir) {
		writeErr(w, http.StatusBadRequest, "invalid dir")
		return
	}
	dir := filepath.Join(h.root, req.Dir)
	if !strings.HasPrefix(filepath.Clean(dir), filepath.Clean(h.root)+string(os.PathSeparator)) {
		writeErr(w, http.StatusBadRequest, "invalid dir")
		return
	}
	var meta notetakerMeta
	b, err := os.ReadFile(filepath.Join(dir, "metadata.json"))
	if err != nil || json.Unmarshal(b, &meta) != nil || meta.Source != "notetaker" {
		writeErr(w, http.StatusNotFound, "no notetaker meeting in that folder")
		return
	}

	h.mu.Lock()
	defer h.mu.Unlock()
	marker := filepath.Join(dir, ".notified")
	switch {
	case !h.notify:
		writeJSON(w, http.StatusOK, publishedResp{Skipped: "attendee email is turned off (NOTETAKER_NOTIFY_ATTENDEES=0)"})
		return
	case fileExists(marker):
		writeJSON(w, http.StatusOK, publishedResp{Skipped: "already emailed"})
		return
	}

	recipients := h.recipients(r.Context(), meta)
	if len(recipients) == 0 {
		log.Printf("notetaker notify: no recipients for %q", meta.Title)
		writeJSON(w, http.StatusOK, publishedResp{Skipped: "no attendees found"})
		return
	}
	resp := publishedResp{Recipients: recipients}
	resp.Sent, resp.Failed = sendMeetingNotes(r.Context(), h.senderFor, h.adminOrg, dir, meta.Title, meta.DateString, recipients)
	log.Printf("notetaker notify: %q -> %d sent, %d failed", meta.Title, resp.Sent, len(resp.Failed))
	if resp.Sent > 0 {
		_ = os.WriteFile(marker, []byte(time.Now().UTC().Format(time.RFC3339)), 0o644)
		writeJSON(w, http.StatusOK, resp)
		return
	}
	writeJSON(w, http.StatusBadGateway, resp) // nothing went out: the notetaker retries later
}

// recipients: the attendees fathom sent with the schedule (its synced
// employees), else whoever had a matching meeting on their calendar.
func (h *NotetakerHandler) recipients(ctx context.Context, meta notetakerMeta) []string {
	set := map[string]bool{}
	for _, raw := range meta.Participants {
		if addr, err := mail.ParseAddress(strings.TrimSpace(raw)); err == nil {
			set[strings.ToLower(addr.Address)] = true
		}
	}
	if len(set) == 0 && h.matchAttendees != nil {
		if start, ok := parseMeetingStart(meta.DateString); ok {
			if atts, err := h.matchAttendees(ctx, h.adminOrg, start, matchWindow, meta.Title); err == nil {
				for _, a := range atts {
					set[strings.ToLower(a.Email)] = true
				}
			}
		}
	}
	out := make([]string, 0, len(set))
	for a := range set {
		out = append(out, a)
	}
	sort.Strings(out)
	return out
}

// sendMeetingNotes emails a recordings folder's notes (the Fireflies email:
// overview in the body, summary.txt + transcript.txt attached) to each address.
func sendMeetingNotes(ctx context.Context, senderFor onboarding.Resolver, org db.OrgID, dir, title, dateString string, to []string) (int, []string) {
	sender, brand := senderFor(ctx, org)
	atts := readAttachments(dir)
	subject := "Meeting notes: " + orDefault(title, "recording")
	body := recordingEmailBody(title, dateString, "", brand, dir)
	sent, failed := 0, []string{}
	for _, addr := range to {
		err := sender.Send(ctx, email.Message{To: addr, From: brand.FromAddr, Subject: subject, HTMLBody: body, Attachments: atts})
		if err != nil {
			log.Printf("notetaker notify: send to %s failed: %v", addr, err)
			failed = append(failed, addr)
			continue
		}
		sent++
	}
	return sent, failed
}

func fileExists(path string) bool {
	_, err := os.Stat(path)
	return err == nil
}

func (h *NotetakerHandler) keys(w http.ResponseWriter, r *http.Request) {
	if len(h.token) < 32 || h.keysFor == nil {
		http.NotFound(w, r)
		return
	}
	if !h.authorised(r) {
		writeErr(w, http.StatusUnauthorized, "unauthorised")
		return
	}
	k, err := h.keysFor(r.Context(), h.adminOrg)
	if err != nil {
		log.Printf("notetaker keys: %v", err)
		writeErr(w, http.StatusInternalServerError, "could not load keys")
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	writeJSON(w, http.StatusOK, k)
}
