package notetaker

import (
	"context"
	"os"
	"testing"
	"time"
)

// TestAgainstRunningNotetaker talks to a real notetaker service:
//
//	NOTETAKER_E2E_URL=http://127.0.0.1:8001 NOTETAKER_E2E_TOKEN=... go test ./internal/notetaker -run E2E
func TestE2EAgainstRunningNotetaker(t *testing.T) {
	url, tok := os.Getenv("NOTETAKER_E2E_URL"), os.Getenv("NOTETAKER_E2E_TOKEN")
	if url == "" {
		t.Skip("NOTETAKER_E2E_URL not set")
	}
	c := NewClient(url, tok)
	ctx := context.Background()
	start := time.Now().UTC().Add(3 * time.Hour).Truncate(time.Minute)
	end := start.Add(30 * time.Minute)
	meet := Meeting{Key: Key("https://meet.google.com/abc-defg-hij", start), URL: "https://meet.google.com/abc-defg-hij",
		Title: "E2E", StartsAt: start, EndsAt: &end, Attendees: []string{"a@lab.test"}}
	teams := Meeting{Key: "cal-teams", URL: "https://teams.microsoft.com/l/meetup-join/x", Title: "T", StartsAt: start}

	res, err := c.Schedule(ctx, []Meeting{meet, teams}, 24*time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	if res.Added != 1 || res.Skipped["cal-teams"] == "" {
		t.Fatalf("first schedule: %+v", res)
	}
	if res, err = c.Schedule(ctx, []Meeting{meet}, 24*time.Hour); err != nil || res.Unchanged != 1 {
		t.Fatalf("resend must be a no-op: %+v %v", res, err)
	}
	if res, err = c.Schedule(ctx, nil, 24*time.Hour); err != nil || res.Cancelled != 1 {
		t.Fatalf("empty list must cancel it: %+v %v", res, err)
	}
	if _, err := NewClient(url, "wrong-token-wrong-token-wrong-token").Schedule(ctx, nil, time.Hour); err == nil {
		t.Fatal("a wrong token must be refused")
	}
}
