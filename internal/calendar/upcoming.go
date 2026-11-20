package calendar

import (
	"context"
	"time"

	"github.com/arvinizadi/fathom/internal/db"
)

// UpcomingMeeting is one real meeting occurrence for the in-house notetaker:
// co-attendees each have their own mapping row for it, so rows are merged by
// (meeting_url, starts_at) and their emails collected as the attendee list.
type UpcomingMeeting struct {
	MeetingURL string
	Provider   string
	Title      string
	StartsAt   time.Time
	EndsAt     *time.Time
	Attendees  []string // the synced employees who have it on their calendar
}

// UpcomingMeetings returns meetings of the given providers that are running or
// start before `until`, for active employees of one org, earliest first.
// Cancelled and legacy (key_version 1) rows are excluded.
func (r *Repo) UpcomingMeetings(ctx context.Context, org db.OrgID, providers []string, now, until time.Time) ([]UpcomingMeeting, error) {
	rows, err := r.pool.Query(ctx, `
		SELECT m.meeting_url, m.meeting_provider, m.starts_at, m.ends_at,
		       (array_agg(coalesce(m.title,'') ORDER BY m.id))[1],
		       array_agg(DISTINCT lower(e.email))
		FROM event_mappings m
		JOIN employees e ON e.id = m.employee_id AND e.organization_id = $1 AND e.status = 'active'
		WHERE m.cancelled_at IS NULL AND m.key_version = 2
		  AND coalesce(m.meeting_url,'') <> '' AND m.starts_at IS NOT NULL
		  AND m.meeting_provider = ANY($2)
		  AND m.starts_at < $4
		  AND coalesce(m.ends_at, m.starts_at + interval '1 hour') > $3
		GROUP BY m.meeting_url, m.meeting_provider, m.starts_at, m.ends_at
		ORDER BY m.starts_at
		LIMIT 500`, int64(org), providers, now, until)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []UpcomingMeeting
	for rows.Next() {
		var u UpcomingMeeting
		if err := rows.Scan(&u.MeetingURL, &u.Provider, &u.StartsAt, &u.EndsAt, &u.Title, &u.Attendees); err != nil {
			return nil, err
		}
		out = append(out, u)
	}
	return out, rows.Err()
}
