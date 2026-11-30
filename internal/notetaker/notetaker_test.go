package notetaker

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/arvinizadi/fathom/internal/calendar"
	"github.com/arvinizadi/fathom/internal/db"
)

const token = "0123456789abcdef0123456789abcdef"

type fakeSource struct {
	got       []string
	from, til time.Time
	meetings  []calendar.UpcomingMeeting
}

func (f *fakeSource) UpcomingMeetings(_ context.Context, _ db.OrgID, providers []string, now, until time.Time) ([]calendar.UpcomingMeeting, error) {
	f.got, f.from, f.til = providers, now, until
	return f.meetings, nil
}

func TestKeyIsStablePerOccurrence(t *testing.T) {
	start := time.Date(2026, 11, 20, 9, 0, 0, 0, time.UTC)
	gst := start.In(time.FixedZone("GST", 4*3600))
	if Key("https://meet.google.com/abc-defg-hij", start) != Key("https://meet.google.com/abc-defg-hij", gst) {
		t.Fatal("same instant in another zone must give the same key")
	}
	if Key("https://meet.google.com/abc-defg-hij", start) == Key("https://meet.google.com/abc-defg-hij", start.Add(time.Hour)) {
		t.Fatal("a moved meeting must get a new key")
	}
	if k := Key("x", start); !strings.HasPrefix(k, "cal-") || len(k) != 28 {
		t.Fatalf("unexpected key shape %q", k)
	}
}

func TestDispatcherSendsFullScheduleWithBearerToken(t *testing.T) {
	var gotAuth, gotMethod string
	var gotBody struct {
		Meetings     []Meeting `json:"meetings"`
		HorizonHours float64   `json:"horizon_hours"`
	}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotAuth, gotMethod = r.Header.Get("Authorization"), r.Method
		if r.URL.Path != "/internal/schedule" {
			t.Errorf("path %s", r.URL.Path)
		}
		_ = json.NewDecoder(r.Body).Decode(&gotBody)
		_, _ = w.Write([]byte(`{"added":1,"updated":0,"cancelled":0,"unchanged":0,"skipped":{}}`))
	}))
	defer srv.Close()

	now := time.Date(2026, 11, 20, 8, 0, 0, 0, time.UTC)
	end := now.Add(2 * time.Hour)
	src := &fakeSource{meetings: []calendar.UpcomingMeeting{{
		MeetingURL: "https://meet.google.com/abc-defg-hij", Provider: "google_meet", Title: "Ops",
		StartsAt: now.Add(time.Hour).In(time.FixedZone("GST", 4*3600)), EndsAt: &end,
		Attendees: []string{"a@lab.test", "b@lab.test"},
	}}}
	d := &Dispatcher{Source: src, Client: NewClient(srv.URL, token), Org: 1,
		Providers: []string{"google_meet"}, Horizon: 24 * time.Hour, Now: func() time.Time { return now }}

	res, err := d.RunOnce(context.Background())
	if err != nil || res.Added != 1 {
		t.Fatalf("res=%+v err=%v", res, err)
	}
	if gotMethod != http.MethodPut || gotAuth != "Bearer "+token {
		t.Fatalf("method=%s auth=%q", gotMethod, gotAuth)
	}
	if !src.til.Equal(now.Add(24*time.Hour)) || len(src.got) != 1 {
		t.Fatalf("window/providers not passed: %v %v", src.til, src.got)
	}
	if gotBody.HorizonHours != 24 || len(gotBody.Meetings) != 1 {
		t.Fatalf("body %+v", gotBody)
	}
	m := gotBody.Meetings[0]
	if m.Key != Key(m.URL, now.Add(time.Hour)) || m.StartsAt.Location() != time.UTC || len(m.Attendees) != 2 {
		t.Fatalf("meeting %+v", m)
	}
}

func TestEmptyScheduleIsSentAsEmptyList(t *testing.T) {
	var raw map[string]json.RawMessage
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_ = json.NewDecoder(r.Body).Decode(&raw)
		_, _ = w.Write([]byte(`{}`))
	}))
	defer srv.Close()
	d := &Dispatcher{Source: &fakeSource{}, Client: NewClient(srv.URL, token), Horizon: time.Hour}
	if _, err := d.RunOnce(context.Background()); err != nil {
		t.Fatal(err)
	}
	if string(raw["meetings"]) != "[]" {
		t.Fatalf("meetings=%s, want [] so the notetaker cancels what was removed", raw["meetings"])
	}
}

func TestScheduleReportsHTTPErrors(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Error(w, "unauthorised", http.StatusUnauthorized)
	}))
	defer srv.Close()
	_, err := NewClient(srv.URL, "wrong").Schedule(context.Background(), nil, time.Hour)
	if err == nil || !strings.Contains(err.Error(), "status 401") {
		t.Fatalf("err=%v", err)
	}
}

type fakeDest struct{ meetings []calendar.UpcomingMeeting }

func (f fakeDest) UpcomingDest(_ context.Context, _ db.OrgID, _ []string, _, _ time.Time) ([]calendar.UpcomingMeeting, error) {
	return f.meetings, nil
}

func TestDispatcherMergesDestinationCalendar(t *testing.T) {
	var gotBody struct {
		Meetings []Meeting `json:"meetings"`
	}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_ = json.NewDecoder(r.Body).Decode(&gotBody)
		_, _ = w.Write([]byte(`{"added":0,"updated":0,"cancelled":0,"unchanged":0,"skipped":{}}`))
	}))
	defer srv.Close()

	now := time.Date(2026, 11, 22, 17, 0, 0, 0, time.UTC)
	shared := now.Add(time.Hour)
	src := &fakeSource{meetings: []calendar.UpcomingMeeting{{
		MeetingURL: "https://meet.google.com/aaa-aaaa-aaa", Provider: "google_meet",
		Title: "Employee", StartsAt: shared, Attendees: []string{"e@lab.test"},
	}}}
	dest := fakeDest{meetings: []calendar.UpcomingMeeting{
		// same occurrence as the employee one: must be deduped out
		{MeetingURL: "https://meet.google.com/aaa-aaaa-aaa", Provider: "google_meet", Title: "Dup", StartsAt: shared},
		// only on the destination calendar: must be added
		{MeetingURL: "https://meet.google.com/bbb-bbbb-bbb", Provider: "google_meet", Title: "Dest only", StartsAt: now.Add(2 * time.Hour)},
	}}
	d := &Dispatcher{Source: src, DestSource: dest, Client: NewClient(srv.URL, token), Org: 1,
		Providers: []string{"google_meet"}, Horizon: 24 * time.Hour, Now: func() time.Time { return now }}

	if _, err := d.RunOnce(context.Background()); err != nil {
		t.Fatalf("RunOnce: %v", err)
	}
	if len(gotBody.Meetings) != 2 {
		t.Fatalf("want 2 merged meetings, got %d: %+v", len(gotBody.Meetings), gotBody.Meetings)
	}
	urls := map[string]bool{}
	for _, m := range gotBody.Meetings {
		urls[m.URL] = true
	}
	if !urls["https://meet.google.com/aaa-aaaa-aaa"] || !urls["https://meet.google.com/bbb-bbbb-bbb"] {
		t.Fatalf("merged urls = %v", urls)
	}
}
