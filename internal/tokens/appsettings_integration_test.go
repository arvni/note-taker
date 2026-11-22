package tokens

import (
	"context"
	"os"
	"testing"

	"github.com/arvinizadi/fathom/internal/crypto"
	"github.com/arvinizadi/fathom/internal/db"
)

func TestAppSettings_NotetakerKeysEncryptedAndKept(t *testing.T) {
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

	var oid int64
	_ = pool.QueryRow(ctx, `INSERT INTO organizations (name) VALUES ('nt-keys-itest') RETURNING id`).Scan(&oid)
	t.Cleanup(func() {
		_, _ = pool.Exec(ctx, `DELETE FROM org_app_settings WHERE org_id=$1`, oid)
		_, _ = pool.Exec(ctx, `DELETE FROM organizations WHERE id=$1`, oid)
	})
	cipher, _ := crypto.NewFromBase64Key(randKey(t))
	store := NewAppSettingsStore(pool, cipher)
	org := db.OrgID(oid)

	if err := store.Save(ctx, org, AppSettings{CompanyName: "Lab", ElevenLabsAPIKey: "el-secret", AnthropicAPIKey: "an-secret"}); err != nil {
		t.Fatal(err)
	}
	var raw string
	_ = pool.QueryRow(ctx, `SELECT elevenlabs_api_key_ciphertext || anthropic_api_key_ciphertext FROM org_app_settings WHERE org_id=$1`, oid).Scan(&raw)
	if raw == "" || containsAny(raw, "el-secret", "an-secret") {
		t.Fatalf("keys must be stored encrypted, got %q", raw)
	}
	// Saving the form again with blank key fields keeps the stored keys.
	if err := store.Save(ctx, org, AppSettings{CompanyName: "Lab 2"}); err != nil {
		t.Fatal(err)
	}
	got, err := store.Get(ctx, org)
	if err != nil {
		t.Fatal(err)
	}
	if got.ElevenLabsAPIKey != "el-secret" || got.AnthropicAPIKey != "an-secret" || got.CompanyName != "Lab 2" {
		t.Fatalf("got %+v", got)
	}
}

func containsAny(s string, subs ...string) bool {
	for _, sub := range subs {
		for i := 0; i+len(sub) <= len(s); i++ {
			if s[i:i+len(sub)] == sub {
				return true
			}
		}
	}
	return false
}
