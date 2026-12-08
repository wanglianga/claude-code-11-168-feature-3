export type Role = "HOST" | "PARTICIPANT";
export type MemberStatus = "WAITING" | "ADMITTED" | "REMOVED";

export interface MeetingInfo {
  id: string;
  title: string;
  inviteCode: string;
  hostId: string;
  ip: string;
  ended: boolean;
  hostConnected: boolean;
  createdAt: number;
}

export interface Member {
  id: string;
  name: string;
  role: Role;
  status: MemberStatus;
  online: boolean;
  joinedAt: number;
  admitted: boolean;
  sourceMarker?: string;
}

export interface DeckSummary {
  id: string;
  title: string;
  status: "ACTIVE" | "CANDIDATE";
  pageCount: number;
  fromTransport: boolean;
  source: string;
  createdAt: number;
  activatedAt: number | null;
  recordScope?: "MAIN_MEETING" | "GROUP" | "UNKNOWN";
  recordNote?: string;
  scopeUserIds?: string[];
}

export interface PageMeta {
  page: number;
  kind: "SVG" | "IMAGE";
  mime: string;
  width: number;
  height: number;
  title: string;
  text: string;
  size: number;
  sha: string;
}

export interface DeckMeta {
  deckId: string;
  title: string;
  status: "ACTIVE" | "CANDIDATE";
  fromTransport: boolean;
  source: string;
  pageCount: number;
  width: number;
  height: number;
  byteSize: number;
  pages: PageMeta[];
}

export interface Pointer {
  deckId: string;
  page: number;
  x: number;
  y: number;
}

export interface ShareState {
  deckId: string | null;
  page: number;
  rev: number;
  pointer: Pointer | null;
  controlKind: "HOST" | "DELEGATED";
  controllerId: string | null;
  hostConnected: boolean;
  controlAlert: boolean;
  handover: { fromUserId: string; toUserId: string } | null;
}

export interface TransferState {
  mode: "FOLLOW" | "SELF";
  loadedPages: number[];
  queue: number[];
  ready: boolean;
  cancelled: boolean;
  pausedUntil: number;
  strategy: string;
}

export interface PrepParams {
  strategy: string;
  windowOffsets: number[];
  pageSize: number;
  pageCount: number;
  throughputBps: number;
  perPageSeconds: number;
  fullDeckBytes: number;
  fullDeckSeconds: number;
  nearWindowBytes: number;
  nearWindowSeconds: number;
  startPage: number;
  jumpPage: number;
  jumpAtSeconds: number;
  joinWindowPages: number[];
  jumpWindowPages: number[];
}

export interface Snapshot {
  meeting: MeetingInfo;
  members: Member[];
  decks: DeckSummary[];
  share: ShareState;
  transfers: Record<string, Record<string, TransferState>>;
  prep: PrepParams;
  recording: RecordingSnapshot;
  serverTime: number;
  me: { id: string; name: string; role: Role; status: MemberStatus; sourceMarker?: string };
  inviteCode: string;
}

export interface Marker {
  id: string;
  deckId: string;
  page: number;
  note: string;
  createdAt: number;
}

// ------------------------------------------------------------- recording types
export type RecorderState = "IDLE" | "RUNNING" | "STOPPED" | "ARCHIVED";
export type IntegrityStatus = "NONE" | "OK" | "FAILED" | "DELETED_PARTIAL" | "DELETED_ALL";

export interface RecorderBrief {
  state: RecorderState;
  mode: "COMPOSITE_MIXED";
  startedAt: number | null;
  stoppedAt: number | null;
  archivedAt: number | null;
  recordedSeconds: number;
  clipCount: number;
  integrityStatus: IntegrityStatus;
  integrityDetail: string;
  archiveAvailable: boolean;
  archiveSha256: string | null;
}

export interface ConsentInfo {
  granted: boolean;
  effectiveAt: number | null;
  decidedAt: number | null;
  marker: string;
  name: string;
  role: Role;
  status: MemberStatus;
  admitted: boolean;
}

export interface GateReason {
  code: "CONSENT_WITHDRAWN" | "MATERIAL_SOURCE_UNKNOWN" | "MATERIAL_SCOPE_GROUP";
  text: string;
  blockingUserIds: string[];
}

export interface GateStatus {
  open: boolean | null;
  reasons: GateReason[];
  segmentSecond: number | null;
}

export interface ClipSource {
  userId: string;
  name: string;
  kind: "TEXT" | "SHARE" | "UTTERANCE";
  marker: string;
  text: string;
  granted: boolean;
  deckId?: string;
  page?: number;
}

export interface RecordingClip {
  segmentSecond: number;
  relSecond: number;
  effectiveAt: number;
  sources: ClipSource[];
  share: { deckId: string; page: number; controllerId: string } | null;
}

export interface RecordingGap {
  segmentSecond: number;
  reasonCode: string;
  reason: string;
  blockingSources: string[];
}

export interface DeletionRequest {
  id: string;
  userId: string;
  userName: string;
  reason: string;
  status: "PENDING" | "APPROVED" | "REJECTED";
  decisionNote: string;
  retentionPolicy: string;
  createdAt: number;
  decidedAt: number | null;
  downloadedCopyNote: string;
}

export interface ArchiveGrant {
  id: string;
  userId: string;
  userName: string;
  grantedBy: string;
  note: string;
  revoked: boolean;
  createdAt: number;
  expiresAt: number | null;
  token: string | null;
  active: boolean;
}

export interface RecordingSnapshot {
  recorder: RecorderBrief;
  mode: "COMPOSITE_MIXED";
  consents: Record<string, ConsentInfo>;
  gate: GateStatus;
  recentClips: RecordingClip[];
  recentGaps: RecordingGap[];
  gapCount: number;
  deletionRequests: DeletionRequest[];
  grants: ArchiveGrant[];
  serverTime: number;
}

export interface ArchiveTimeline {
  meetingId: string;
  meetingTitle: string;
  mode: "COMPOSITE_MIXED";
  clips: RecordingClip[];
  gaps: RecordingGap[];
  spanSeconds: number;
  recorder: RecorderBrief;
  grantedTo: string | null;
  accessNote: string;
  downloadAvailable: boolean;
}
