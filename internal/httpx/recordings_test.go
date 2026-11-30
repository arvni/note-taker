package httpx

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
)

func TestRecordingsListTellsNotetakerFromFireflies(t *testing.T) {
	root := t.TempDir()
	write := func(dir string, meta map[string]any) {
		_ = os.MkdirAll(filepath.Join(root, dir), 0o755)
		b, _ := json.Marshal(meta)
		_ = os.WriteFile(filepath.Join(root, dir, "metadata.json"), b, 0o644)
		_ = os.WriteFile(filepath.Join(root, dir, "summary.txt"), []byte("notes"), 0o644)
	}
	write("2026-11-21_Ops_ntabc", map[string]any{"source": "notetaker", "title": "Ops", "dateString": "2026-11-21T10:00:00Z",
		"speakers": []string{"Arvin", "Khamis"}, "platform": "google_meet"})
	write("2026-11-20_FF", map[string]any{"title": "Weekly", "dateString": "2026-11-20T10:00:00Z"})
	_ = os.MkdirAll(filepath.Join(root, ".2026-11-22_half.tmp"), 0o755) // being written: hidden

	rec := httptest.NewRecorder()
	(&RecordingsHandler{root: root}).list(rec, httptest.NewRequest(http.MethodGet, "/api/v1/recordings", nil))
	var got struct{ Meetings []recMeeting }
	if err := json.Unmarshal(rec.Body.Bytes(), &got); err != nil || len(got.Meetings) != 2 {
		t.Fatalf("body %s", rec.Body)
	}
	nt, ff := got.Meetings[0], got.Meetings[1]
	if nt.Source != "notetaker" || nt.Platform != "google_meet" || len(nt.Speakers) != 2 || nt.Title != "Ops" {
		t.Fatalf("notetaker meeting %+v", nt)
	}
	if ff.Source != "fireflies" || len(ff.Files) != 2 {
		t.Fatalf("fireflies meeting %+v", ff)
	}
}
