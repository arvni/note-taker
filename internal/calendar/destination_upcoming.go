package calendar

import (
	"context"
	"time"

	"github.com/arvinizadi/fathom/internal/google"
)

// DestCalendar lists events on the org's destination (Fathom-watched) calendar.
// *google.Client satisfies it.
type DestCalendar interface {
	ListEvents(ctx context.Context, timeMin, timeMax time.Time) ([]google.ListedEvent, error)
}

// UpcomingFromDestination reads the destination calendar's events in
// [now, until] and returns the ones carrying a supported meeting link among
// providers as UpcomingMeeting. These have no per-employee attendees: the
// destination holds a single org-wide copy. Running meetings (started before
// now, not yet ended) are kept; all-day, cancelled and link-less events are
// skipped. It lets a meeting added only to the Fathom-watched calendar — not to
// any employee's calendar — still reach the in-house bot.
func UpcomingFromDestination(ctx context.Context, cal DestCalendar, providers []string, now, until time.Time) ([]UpcomingMeeting, error) {
	events, err := cal.ListEvents(ctx, now, until)
	if err != nil {
		return nil, err
	}
	allow := make(map[string]bool, len(providers))
	for _, p := range providers {
		allow[p] = true
	}
	var out []UpcomingMeeting
	for _, e := range events {
		if e.Status == "cancelled" {
			continue
		}
		det := DetectMeeting(e.Location, e.Description, e.HangoutLink)
		if !det.HasMeeting() || !allow[string(det.Provider)] {
			continue
		}
		start, ok := e.StartTime()
		if !ok || start.After(until) {
			continue
		}
		var endp *time.Time
		if t, ok := e.EndTime(); ok {
			endp = &t
		}
		out = append(out, UpcomingMeeting{
			MeetingURL: det.MeetingURL,
			Provider:   string(det.Provider),
			Title:      e.Summary,
			StartsAt:   start,
			EndsAt:     endp,
		})
	}
	return out, nil
}
