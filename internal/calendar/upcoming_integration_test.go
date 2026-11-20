package calendar

import (
	"context"
	"os"
	"testing"
	"time"

	"github.com/arvinizadi/fathom/internal/db"
)

func TestUpcomingMeetingsMergesCoAttendees(t *testing.T) {
	url := os.Getenv("DATABASE_URL")
	if url == "" {
		t.Skip("DATABASE_URL not set")
	}
	pool, err := db.Connect(context.Background(), url)
	if err != nil {
		t.Skipf("db: %v", err)
	}
	t.Cleanup(pool.Close)
	ctx := context.Background()

	var org, other int64
	_ = pool.QueryRow(ctx, `INSERT INTO organizations (name) VALUES ('nt-itest') RETURNING id`).Scan(&org)
	_ = pool.QueryRow(ctx, `INSERT INTO organizations (name) VALUES ('nt-other') RETURNING id`).Scan(&other)
	emp := func(o int64, email, status string) int64 {
		var id int64
		_ = pool.QueryRow(ctx, `INSERT INTO employees (organization_id, email, status, onboarding_status)
			VALUES ($1,$2,$3,'authorized') RETURNING id`, o, email, status).Scan(&id)
		return id
	}
	a, b := emp(org, "A@lab.test", "active"), emp(org, "b@lab.test", "active")
	gone, stranger := emp(org, "gone@lab.test", "inactive"), emp(other, "x@other.test", "active")
	t.Cleanup(func() {
		for _, id := range []int64{a, b, gone, stranger} {
			_, _ = pool.Exec(ctx, `DELETE FROM event_mappings WHERE employee_id=$1`, id)
			_, _ = pool.Exec(ctx, `DELETE FROM employees WHERE id=$1 AND organization_id IN ($2,$3)`, id, org, other)
		}
		_, _ = pool.Exec(ctx, `DELETE FROM organizations WHERE id IN ($1,$2)`, org, other)
	})

	now := time.Now().UTC().Truncate(time.Second)
	meet := "https://meet.google.com/abc-defg-hij"
	add := func(emp int64, src, url, provider string, start time.Time, cancelled bool) {
		end := start.Add(30 * time.Minute)
		_, err := pool.Exec(ctx, `INSERT INTO event_mappings
			(employee_id, calendar_uid, source_event_id, title, starts_at, ends_at, meeting_provider, meeting_url, key_version, cancelled_at)
			VALUES ($1,'c',$2,'Ops',$3,$4,$5,$6,2, CASE WHEN $7 THEN now() END)`,
			emp, src, start, end, provider, url, cancelled)
		if err != nil {
			t.Fatal(err)
		}
	}
	add(a, "e1", meet, "google_meet", now.Add(time.Hour), false)
	add(b, "e1", meet, "google_meet", now.Add(time.Hour), false)                                         // co-attendee: merged
	add(gone, "e1", meet, "google_meet", now.Add(time.Hour), false)                                      // inactive: not an attendee
	add(stranger, "e1", meet, "google_meet", now.Add(time.Hour), false)                                  // other org: excluded
	add(a, "e2", "https://zoom.us/j/1", "zoom", now.Add(time.Hour), false)                               // provider not asked for
	add(a, "e3", "https://meet.google.com/xxx-yyyy-zzz", "google_meet", now.Add(48*time.Hour), false)    // beyond horizon
	add(a, "e4", "https://meet.google.com/ccc-dddd-eee", "google_meet", now.Add(2*time.Hour), true)      // cancelled
	add(a, "e5", "https://meet.google.com/rrr-ssss-ttt", "google_meet", now.Add(-10*time.Minute), false) // running now

	got, err := NewRepo(pool).UpcomingMeetings(ctx, db.OrgID(org), []string{"google_meet"}, now, now.Add(24*time.Hour))
	if err != nil {
		t.Fatal(err)
	}
	if len(got) != 2 {
		t.Fatalf("got %d meetings, want 2 (running + merged): %+v", len(got), got)
	}
	if got[0].MeetingURL != "https://meet.google.com/rrr-ssss-ttt" {
		t.Fatalf("want the running meeting first, got %+v", got[0])
	}
	m := got[1]
	if m.MeetingURL != meet || m.Title != "Ops" || len(m.Attendees) != 2 ||
		m.Attendees[0] != "a@lab.test" || m.Attendees[1] != "b@lab.test" {
		t.Fatalf("merged meeting %+v", m)
	}
}
