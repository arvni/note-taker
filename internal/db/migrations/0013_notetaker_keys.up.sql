-- In-house notetaker: speech-to-text (ElevenLabs) and notes (Anthropic) API keys, encrypted.
ALTER TABLE org_app_settings ADD COLUMN elevenlabs_api_key_ciphertext TEXT;
ALTER TABLE org_app_settings ADD COLUMN anthropic_api_key_ciphertext TEXT;
