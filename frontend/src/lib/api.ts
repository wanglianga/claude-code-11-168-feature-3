/** Typed fetch wrapper around the JSON API (cookie sessions). */
export class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const res = await fetch(`/api${path}`, {
    credentials: "same-origin",
    ...init,
    headers:
      init.body instanceof FormData
        ? undefined
        : { "Content-Type": "application/json", ...(init.headers as any) },
  });
  const text = await res.text();
  let body: any = null;
  if (text) {
    try {
      body = JSON.parse(text);
    } catch {
      body = null;
    }
  }
  if (!res.ok) {
    throw new ApiError(res.status, body?.detail || body?.error || `请求失败（${res.status}）`);
  }
  return (body?.data ?? body) as T;
}

const post = (path: string, data?: any) =>
  request<any>(path, { method: "POST", body: data === undefined ? undefined : JSON.stringify(data) });

export const api = {
  createMeeting: (title: string) => post("/meetings", { title }),
  join: (inviteCode: string, name: string) => post("/join", { inviteCode, name }),
  me: () => request<any>("/me"),
  leave: () => post("/leave"),
  approve: (userId: string) => post(`/members/${encodeURIComponent(userId)}/approve`),
  revoke: (userId: string) => post(`/members/${encodeURIComponent(userId)}/revoke`),
  endMeeting: () => post("/meeting/end"),
  deckMeta: (deckId: string) => request<any>(`/decks/${encodeURIComponent(deckId)}`),
  ensureSimulated: () => post("/decks/simulated"),
  uploadDeck: (file: File) => {
    const form = new FormData();
    form.append("file", file);
    return request<any>("/decks/upload", { method: "POST", body: form });
  },
  activateDeck: (deckId: string) => post("/decks/activate", { deckId }),
  discardDeck: (deckId: string) => post(`/decks/${encodeURIComponent(deckId)}/discard`),
  share: (page: number, x?: number, y?: number) => post("/share", { page, x, y }),
  clearPointer: () => post("/share/pointer/clear"),
  requestControl: (userId: string) => post("/control/request", { userId }),
  respondControl: (accept: boolean) => post("/control/respond", { accept }),
  cancelControl: () => post("/control/cancel"),
  returnControl: () => post("/control/return"),
  setView: (deckId: string, mode: "FOLLOW" | "SELF", page?: number) =>
    post("/view", { deckId, mode, page: page ?? null }),
  prepFetch: (deckId: string, pages: number[]) => post("/prep/fetch", { deckId, pages }),
  prepCancel: (deckId: string) => post("/prep/cancel", { deckId, pages: [] }),
  addMarker: (deckId: string, page: number, note: string) => post("/markers", { deckId, page, note }),
  markers: () => request<any[]>("/markers"),
  transportPlan: () => request<any>("/transport/plan"),
  pauseScenario: () => request<any>("/transport/pause-scenario"),
  pageUrl: (deckId: string, page: number) =>
    `/api/decks/${encodeURIComponent(deckId)}/pages/${page}`,

  // ------------------------------------------------------------- recording
  recordingState: () => request<any>("/recording"),
  setConsent: (granted: boolean) => post("/recording/consent", { granted }),
  startRecording: () => post("/recording/start"),
  stopRecording: () => post("/recording/stop"),
  archiveRecording: () => post("/recording/archive"),
  recordingTimeline: () => request<any>("/recording/timeline"),
  utter: (text: string, kind: "UTTERANCE" | "PRIVATE" = "UTTERANCE", toUserId?: string) =>
    post("/recording/utterance", { text, kind, toUserId: toUserId ?? null }),
  requestDeletion: (reason: string) =>
    post("/recording/deletion-requests", { reason }),
  deletionRequests: () => request<any[]>("/recording/deletion-requests"),
  decideDeletion: (requestId: string, approve: boolean, note: string, retentionPolicy: string) =>
    post(`/recording/deletion-requests/${encodeURIComponent(requestId)}/decide`,
      { approve, note, retentionPolicy }),
  createGrant: (userId: string, note: string, ttlSeconds?: number) =>
    post("/recording/grants", { userId, note, ttlSeconds: ttlSeconds ?? null }),
  grants: () => request<any[]>("/recording/grants"),
  revokeGrant: (grantId: string) =>
    post(`/recording/grants/${encodeURIComponent(grantId)}/revoke`),
  setDeckScope: (deckId: string, scope: string, note: string, userIds: string[]) =>
    post(`/recording/decks/${encodeURIComponent(deckId)}/scope`, { scope, note, userIds }),
  redeemArchive: (token: string) => post("/archive/redeem", { token }),
  archiveView: (token: string) =>
    request<any>(`/archive/view?token=${encodeURIComponent(token)}`),
  archiveDownloadUrl: (token: string) =>
    `/api/archive/download?token=${encodeURIComponent(token)}`,
  recordingDownloadUrl: () => "/api/recording/download",
};

export async function fetchPageBytes(deckId: string, page: number, signal?: AbortSignal) {
  const res = await fetch(api.pageUrl(deckId, page), { credentials: "same-origin", signal });
  if (!res.ok) {
    let msg = `资料页加载失败（${res.status}）`;
    try {
      const j = await res.json();
      if (j?.detail) msg = j.detail;
    } catch {}
    throw new ApiError(res.status, msg);
  }
  const blob = await res.blob();
  return { blob, sha: res.headers.get("X-Page-Sha") || "", size: blob.size };
}
