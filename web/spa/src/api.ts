// Typed client for the Fathom admin JSON API. Cookies (session) are sent with
// every request; state-changing requests carry the CSRF token.

export interface Me { email: string; role: string; org_id: number; csrf: string }
export interface Stats { Total: number; Connected: number; Pending: number; Revoked: number; Failed: number }
export interface Employee {
  ID: number; Email: string; Name: string; Department: string;
  OnboardingStatus: string; CalendarCount: number; MeetingsSynced: number;
}
export interface Calendar { UID: string; Name: string; Type: string; Enabled: boolean; IsPersonal: boolean; }
export interface Meeting {
  source_event_id: string; title: string; starts_at: string | null; ends_at: string | null;
  meeting_provider: string; meeting_url: string; synced: boolean; cancelled: boolean;
  recording_url: string; has_transcript: boolean; has_summary: boolean; recorded_at: string | null;
  shared_with?: string[];
}
export interface EmployeeDetail {
  employee: { id: number; email: string; name: string; department: string; onboarding_status: string; invited_at: string | null };
  calendars: Calendar[]; meetings: Meeting[];
}
export interface DestEvent {
  id: string; summary: string; location: string; description: string;
  htmlLink: string; status: string; start: { dateTime?: string }; end: { dateTime?: string };
  source_emails?: string[];
}
export interface ZohoSettings {
  configured: boolean; client_id: string; has_secret: boolean;
  accounts_base: string; calendar_base: string; scopes: string;
  directory_users_url?: string; redirect_uri: string;
}
export interface AppSettings {
  smtp_host: string; smtp_port: string; smtp_user: string; has_smtp_pass: boolean; email_from: string;
  company_name: string; app_name: string; support_addr: string; privacy_url: string; terms_url: string;
  has_fathom_key: boolean; has_fireflies_key: boolean;
  has_elevenlabs_key?: boolean; has_anthropic_key?: boolean;
  google_oauth_client_id: string; has_google_secret: boolean; google_redirect_uri: string;
  sync_interval: string;
}
export interface SyncRun {
  started_at: string; finished_at: string; trigger: string; full: boolean; requeued: number;
  employees: number; created: number; updated: number; cancelled: number; failed: number;
  skipped_orgs: number; disconnected: string[] | null;
}
export interface SyncStatus {
  last_run: SyncRun | null; pending: boolean; pending_full: boolean;
  destination_error: { message: string; since: string } | null;
  disconnected: { id: number; email: string; name: string; onboarding_status: string; since: string }[];
  interval_seconds?: number;
}
export interface RecFile { name: string; size: number }
export interface RecMeeting { dir: string; id: string; title: string; date: string; duration: number; transcript_url: string; source: "notetaker" | "fireflies"; speakers: string[] | null; platform?: string; files: RecFile[] }
export interface ImportResult {
  parsed: number; created: number; updated: number; disabled: number;
  reactivated: number; conflicts: string[]; row_errors: string[];
}

let csrf = "";

// The current CSRF token, for native <form> posts (e.g. to the notetaker proxy)
// that leave the SPA rather than going through req().
export const csrfToken = (): string => csrf;

async function req<T>(path: string, opts: RequestInit = {}): Promise<T> {
  const headers = new Headers(opts.headers);
  if (opts.method && opts.method !== "GET") headers.set("X-CSRF-Token", csrf);
  const res = await fetch(path, { credentials: "include", ...opts, headers });
  if (res.status === 401) { window.location.href = "/login"; throw new Error("unauthorized"); }
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new Error(body.error || `HTTP ${res.status}`);
  }
  return res.json() as Promise<T>;
}

export const api = {
  async me(): Promise<Me> { const m = await req<Me>("/api/v1/me"); csrf = m.csrf; return m; },
  stats(): Promise<Stats> { return req<Stats>("/api/v1/stats"); },
  async employees(): Promise<Employee[]> {
    const r = await req<{ employees: Employee[] }>("/api/v1/employees");
    return r.employees;
  },
  revoke(id: number): Promise<{ ok: boolean }> {
    return req(`/api/v1/employees/${id}/revoke`, { method: "POST" });
  },
  detail(id: number): Promise<EmployeeDetail> { return req<EmployeeDetail>(`/api/v1/employees/${id}`); },
  recordings(): Promise<{ meetings: RecMeeting[] }> { return req("/api/v1/recordings"); },
  async recordingText(dir: string, name: string): Promise<string> {
    const res = await fetch(`/api/v1/recordings/${encodeURIComponent(dir)}/files/${encodeURIComponent(name)}`, { credentials: "include" });
    if (res.status === 401) { window.location.href = "/login"; throw new Error("unauthorized"); }
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return res.text();
  },
  sendRecording(dir: string, body: { emails?: string[]; attendees?: boolean }): Promise<{ sent: number; recipients: string[]; failed: string[] }> {
    return req(`/api/v1/recordings/${encodeURIComponent(dir)}/send`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  },
  importRecording(id: string): Promise<{ ok: boolean; dir: string; title: string }> {
    return req("/api/v1/recordings/import", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ id }) });
  },
  syncRecordings(): Promise<{ imported: number; skipped: number; failed: number; titles: string[] }> {
    return req("/api/v1/recordings/sync", { method: "POST" });
  },
  updateEmployee(id: number, body: { name: string; email: string }): Promise<{ ok: boolean; name: string; email: string }> {
    return req(`/api/v1/employees/${id}`, { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  },
  invite(id: number): Promise<{ ok: boolean }> { return req(`/api/v1/employees/${id}/invite`, { method: "POST" }); },
  destStatus(): Promise<{ connected: boolean; calendar_id: string; connected_email: string; connect_url: string }> { return req("/api/v1/destination/status"); },
  destEvents(): Promise<{ connected: boolean; calendar_id: string; events: DestEvent[] }> { return req("/api/v1/destination/events"); },
  syncStatus(): Promise<SyncStatus> { return req("/api/v1/sync/status"); },
  runSync(full: boolean): Promise<{ ok: boolean; full: boolean }> {
    return req("/api/v1/sync/run", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ full }) });
  },
  zohoSettings(): Promise<ZohoSettings> { return req("/api/v1/settings/zoho"); },
  appSettings(): Promise<AppSettings> { return req("/api/v1/settings/app"); },
  saveAppSettings(body: Record<string, string>): Promise<{ ok: boolean }> {
    return req("/api/v1/settings/app", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  },
  saveZohoSettings(body: Partial<ZohoSettings> & { client_secret?: string }): Promise<{ ok: boolean }> {
    return req("/api/v1/settings/zoho", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  },
  fathomStatus(): Promise<{ api_key_configured: boolean; registered: boolean; destination_url: string }> { return req("/api/v1/fathom/status"); },
  fathomRegister(): Promise<{ webhook_id: string; destination_url: string }> { return req("/api/v1/fathom/register", { method: "POST" }); },
  createDestEvent(body: { summary: string; location: string; description: string; start: string; end: string }): Promise<{ id: string }> {
    return req("/api/v1/destination/events", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  },
  importCSV(file: File): Promise<ImportResult> {
    const fd = new FormData();
    fd.append("file", file);
    return req<ImportResult>("/api/v1/employees/import", { method: "POST", body: fd });
  },
};
