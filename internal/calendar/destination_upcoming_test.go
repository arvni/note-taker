package calendar

import (
	"context"
	"testing"
	"time"

	"github.com/arvinizadi/fathom/internal/google"
)

type fakeDestCal struct {
	events []google.ListedEvent
	min    time.Time
	max    time.Time
}

func (f *fakeDestCal) ListEvents(_ context.Context, timeMin, timeMax time.Time) ([]google.ListedEvent, error) {
	f.min, f.max = timeMin, timeMax
	return f.events, nil
}

func rfc(t time.Time) string { return t.Format(time.RFC3339) }

func TestUpcomingFromDestination(t *testing.T) {
	now := time.Date(2026, 11, 22, 17, 0, 0, 0, time.UTC)
	until := now.Add(24 * time.Hour)
	soon := now.Add(time.Hour)

	cal := &fakeDestCal{events: []google.ListedEvent{
		// 1. Meet link in the location: kept.
		{Summary: "In location", Location: "https://meet.google.com/abc-defg-hij", Status: "confirmed",
			Start: google.GTime{DateTime: rfc(soon)}, End: google.GTime{DateTime: rfc(soon.Add(time.Hour))}},
		// 2. Meet link only in hangoutLink: kept.
		{Summary: "Hangout only", HangoutLink: "https://meet.google.com/klm-nopq-rst", Status: "confirmed",
			Start: google.GTime{DateTime: rfc(soon.Add(2 * time.Hour))}},
		// 3. Zoom: filtered out (providers = google_meet only).
		{Summary: "Zoom", Location: "https://us02web.zoom.us/j/85012345678", Status: "confirmed",
			Start: google.GTime{DateTime: rfc(soon)}},
		// 4. All-day (no dateTime): skipped.
		{Summary: "All day", Location: "https://meet.google.com/zzz-zzzz-zzz", Status: "confirmed"},
		// 5. Cancelled: skipped.
		{Summary: "Cancelled", Location: "https://meet.google.com/can-cell-led", Status: "cancelled",
			Start: google.GTime{DateTime: rfc(soon)}},
		// 6. Starts after the horizon: skipped.
		{Summary: "Too far", Location: "https://meet.google.com/far-away-xyz", Status: "confirmed",
			Start: google.GTime{DateTime: rfc(until.Add(time.Hour))}},
	}}

	got, err := UpcomingFromDestination(context.Background(), cal, []string{"google_meet"}, now, until)
	if err != nil {
		t.Fatalf("UpcomingFromDestination: %v", err)
	}
	if !cal.min.Equal(now) || !cal.max.Equal(until) {
		t.Errorf("window passed to ListEvents = [%v,%v], want [%v,%v]", cal.min, cal.max, now, until)
	}
	if len(got) != 2 {
		t.Fatalf("got %d meetings, want 2: %+v", len(got), got)
	}
	if got[0].MeetingURL != "https://meet.google.com/abc-defg-hij" || got[0].Provider != "google_meet" {
		t.Errorf("meeting[0] = %+v", got[0])
	}
	if got[0].Title != "In location" || !got[0].StartsAt.Equal(soon) {
		t.Errorf("meeting[0] title/start = %q/%v", got[0].Title, got[0].StartsAt)
	}
	if got[0].EndsAt == nil || !got[0].EndsAt.Equal(soon.Add(time.Hour)) {
		t.Errorf("meeting[0] end = %v", got[0].EndsAt)
	}
	if got[1].MeetingURL != "https://meet.google.com/klm-nopq-rst" {
		t.Errorf("meeting[1] = %+v", got[1])
	}
	if got[1].EndsAt != nil {
		t.Errorf("meeting[1] end should be nil (no end given), got %v", got[1].EndsAt)
	}
}
