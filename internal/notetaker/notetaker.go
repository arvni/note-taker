// Package notetaker connects fathom to the in-house notetaker (the Python
// service in notetaker/). fathom decides which meetings to record — every
// synced meeting with a supported link — and sends the notetaker the full list
// of upcoming ones each cycle; the notetaker schedules, joins (only with the
// attendees' consent), records and publishes the result into the Recordings
// folder.
//
// The list is complete for the horizon on every call, so the notetaker can
// also cancel meetings that disappeared from the calendar, and a missed call
// is simply repaired by the next one.
package notetaker

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net/http"
	"time"

	"github.com/arvinizadi/fathom/internal/calendar"
	"github.com/arvinizadi/fathom/internal/db"
)

// Meeting is one entry of the schedule sent to the notetaker.
type Meeting struct {
	Key       string     `json:"key"`
	URL       string     `json:"url"`
	Title     string     `json:"title"`
	StartsAt  time.Time  `json:"starts_at"`
	EndsAt    *time.Time `json:"ends_at,omitempty"`
	Attendees []string   `json:"attendees"`
}

// Result is the notetaker's reconcile report.
type Result struct {
	Added     int               `json:"added"`
	Updated   int               `json:"updated"`
	Cancelled int               `json:"cancelled"`
	Unchanged int               `json:"unchanged"`
	Skipped   map[string]string `json:"skipped"`
}

// Key identifies one occurrence: the same link at the same start time. Stable
// across syncs and co-attendees; a moved meeting gets a new key (the old one is
// cancelled, the new one scheduled).
func Key(meetingURL string, startsAt time.Time) string {
	sum := sha256.Sum256([]byte(meetingURL + "|" + startsAt.UTC().Format(time.RFC3339)))
	return "cal-" + hex.EncodeToString(sum[:12])
}

// Client calls the notetaker's internal API.
type Client struct {
	BaseURL string
	Token   string
	HTTP    *http.Client
}

func NewClient(baseURL, token string) *Client {
	return &Client{BaseURL: baseURL, Token: token, HTTP: &http.Client{Timeout: 30 * time.Second}}
}

// Schedule replaces the notetaker's view of upcoming meetings within horizon.
func (c *Client) Schedule(ctx context.Context, meetings []Meeting, horizon time.Duration) (Result, error) {
	if meetings == nil {
		meetings = []Meeting{} // "nothing upcoming" must reach the notetaker as []
	}
	for i := range meetings {
		if meetings[i].Attendees == nil {
			meetings[i].Attendees = []string{} // JSON null is not a list
		}
	}
	body, err := json.Marshal(map[string]any{"meetings": meetings, "horizon_hours": horizon.Hours()})
	if err != nil {
		return Result{}, err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPut, c.BaseURL+"/internal/schedule", bytes.NewReader(body))
	if err != nil {
		return Result{}, err
	}
	req.Header.Set("Authorization", "Bearer "+c.Token)
	req.Header.Set("Content-Type", "application/json")
	resp, err := c.HTTP.Do(req)
	if err != nil {
		return Result{}, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		msg, _ := io.ReadAll(io.LimitReader(resp.Body, 512))
		return Result{}, fmt.Errorf("notetaker: schedule: status %d: %s", resp.StatusCode, bytes.TrimSpace(msg))
	}
	var res Result
	if err := json.NewDecoder(resp.Body).Decode(&res); err != nil {
		return Result{}, fmt.Errorf("notetaker: schedule: %w", err)
	}
	return res, nil
}

// Source lists upcoming synced meetings (calendar.Repo in production).
type Source interface {
	UpcomingMeetings(ctx context.Context, org db.OrgID, providers []string, now, until time.Time) ([]calendar.UpcomingMeeting, error)
}

// Scheduler is the client side of the schedule: what the worker runs.
type Scheduler interface {
	Schedule(ctx context.Context, meetings []Meeting, horizon time.Duration) (Result, error)
}

// DestSource optionally lists upcoming meetings from the org's destination
// (Fathom-watched) calendar, so a meeting added there — not only on an
// employee's calendar — is also recorded by the bot. May be nil.
type DestSource interface {
	UpcomingDest(ctx context.Context, org db.OrgID, providers []string, now, until time.Time) ([]calendar.UpcomingMeeting, error)
}

// CalendarDestSource reads the destination calendar through a per-org resolver.
// Resolve returns (nil, nil) when no destination is connected for the org, so
// orgs without one simply fall back to their employee calendars.
type CalendarDestSource struct {
	Resolve func(ctx context.Context, org db.OrgID) (calendar.DestCalendar, error)
}

func (s CalendarDestSource) UpcomingDest(ctx context.Context, org db.OrgID, providers []string, now, until time.Time) ([]calendar.UpcomingMeeting, error) {
	cal, err := s.Resolve(ctx, org)
	if err != nil || cal == nil {
		return nil, err
	}
	return calendar.UpcomingFromDestination(ctx, cal, providers, now, until)
}

// Dispatcher sends one org's upcoming meetings to the notetaker.
type Dispatcher struct {
	Source     Source
	DestSource DestSource // optional: also record meetings on the Fathom-watched calendar
	Client     Scheduler
	Org        db.OrgID
	Providers  []string
	Horizon    time.Duration
	Now        func() time.Time
}

// RunOnce builds the schedule and sends it. A notetaker that is down only
// delays scheduling until the next cycle.
func (d *Dispatcher) RunOnce(ctx context.Context) (Result, error) {
	now := time.Now()
	if d.Now != nil {
		now = d.Now()
	}
	upcoming, err := d.Source.UpcomingMeetings(ctx, d.Org, d.Providers, now, now.Add(d.Horizon))
	if err != nil {
		return Result{}, fmt.Errorf("notetaker: upcoming meetings: %w", err)
	}
	meetings := make([]Meeting, 0, len(upcoming))
	seen := make(map[string]bool, len(upcoming))
	for _, u := range upcoming {
		k := Key(u.MeetingURL, u.StartsAt)
		seen[k] = true
		meetings = append(meetings, Meeting{
			Key: k, URL: u.MeetingURL, Title: u.Title,
			StartsAt: u.StartsAt.UTC(), EndsAt: u.EndsAt, Attendees: u.Attendees,
		})
	}
	// Also record meetings added only to the Fathom-watched destination calendar.
	// A destination hiccup must not cancel the employee-calendar meetings, so on
	// error we log and push what we have; the next cycle repairs it.
	if d.DestSource != nil {
		destUp, err := d.DestSource.UpcomingDest(ctx, d.Org, d.Providers, now, now.Add(d.Horizon))
		if err != nil {
			log.Printf("notetaker: destination calendar skipped: %v", err)
		}
		for _, u := range destUp {
			k := Key(u.MeetingURL, u.StartsAt)
			if seen[k] {
				continue
			}
			seen[k] = true
			meetings = append(meetings, Meeting{
				Key: k, URL: u.MeetingURL, Title: u.Title,
				StartsAt: u.StartsAt.UTC(), EndsAt: u.EndsAt, Attendees: u.Attendees,
			})
		}
	}
	return d.Client.Schedule(ctx, meetings, d.Horizon)
}
