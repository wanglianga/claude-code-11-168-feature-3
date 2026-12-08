import { useMemo, useState } from "react";
import { api, ApiError } from "../lib/api";
import type {
  ArchiveGrant,
  DeletionRequest,
  Member,
  RecordingClip,
  RecordingGap,
  RecordingSnapshot,
} from "../types";

interface Props {
  recording: RecordingSnapshot;
  members: Member[];
  me: Member;
  isHost: boolean;
  onChanged: () => void;
  onOpenReplay: () => void;
  notify: (kind: "ok" | "err" | "info", text: string) => void;
}

const STATE_LABEL: Record<string, string> = {
  IDLE: "未开始",
  RUNNING: "录制中",
  STOPPED: "已停止",
  ARCHIVED: "已归档",
};

/** In-room recording console: personal consent, the single composite gate, the
 * per-second transcript with gap reasons, deletion requests and archive grants. */
export function RecordingPanel({ recording, members, me, isHost, onChanged, onOpenReplay, notify }: Props) {
  const [busy, setBusy] = useState(false);
  const [utter, setUtter] = useState("");
  const [privateTo, setPrivateTo] = useState<string>("");
  const [deleteReason, setDeleteReason] = useState("");
  const [grantNote, setGrantNote] = useState("");
  const [grantTarget, setGrantTarget] = useState<string>("");

  const rec = recording.recorder;
  const myConsent = recording.consents[me.id];
  const running = rec.state === "RUNNING";
  const admitted = members.filter((m) => m.status === "ADMITTED");

  const guard = async (fn: () => Promise<unknown>, okText?: string) => {
    setBusy(true);
    try {
      await fn();
      if (okText) notify("ok", okText);
      onChanged();
    } catch (e: any) {
      notify("err", e instanceof ApiError ? e.message : e?.message || "操作失败");
    } finally {
      setBusy(false);
    }
  };

  const gateOpen = recording.gate.open;

  const orderedClips = useMemo(() => [...recording.recentClips].sort((a, b) => b.segmentSecond - a.segmentSecond),
    [recording.recentClips]);
  const orderedGaps = useMemo(() => [...recording.recentGaps].sort((a, b) => b.segmentSecond - a.segmentSecond),
    [recording.recentGaps]);

  return (
    <section className="panel recording-panel">
      <div className="panel-title">
        <h3>录制同意与记录</h3>
        <span className={`rec-state state-${rec.state.toLowerCase()}`}>
          <span className={`dot ${running ? (gateOpen ? "on" : "off") : ""}`} />
          {STATE_LABEL[rec.state] || rec.state}
        </span>
      </div>

      <p className="hint tiny">
        归档方式：<b>合成单轨（COMPOSITE_MIXED）</b>。所有当前来源都同意才记录，任一人撤回或材料来源不成立即整路暂停；
        同意/撤回只由本人账号操作，以服务端生效秒为界（左闭右开），重新同意不追补此前缺口。
      </p>

      {/* ------------------------------------------------ personal consent */}
      <div className={`consent-card ${myConsent?.granted ? "granted" : "withheld"}`}>
        <div>
          <strong>我的录制同意</strong>
          <span className="sub">
            来源标记 <code>{me.sourceMarker}</code> ·{" "}
            {myConsent?.granted ? "已同意，可随时由本人撤回" : "未同意：你可继续参会，但你的内容不会进入记录"}
          </span>
        </div>
        <button
          className={myConsent?.granted ? "danger small" : "primary small"}
          disabled={busy}
          onClick={() =>
            guard(
              () => api.setConsent(!myConsent?.granted),
              myConsent?.granted ? "已撤回本人录制同意（自本秒起生效）" : "已授予本人录制同意（自本秒起生效）",
            )
          }
        >
          {myConsent?.granted ? "撤回我的同意" : "我同意录制"}
        </button>
      </div>

      {/* ------------------------------------------------ host controls */}
      {isHost && (
        <div className="rec-host-actions">
          {rec.state === "IDLE" && (
            <button className="primary small" disabled={busy}
              onClick={() => guard(api.startRecording, "已开始记录（仅已获准来源）")}>
              开始记录
            </button>
          )}
          {running && (
            <button className="danger small" disabled={busy}
              onClick={() => guard(api.stopRecording, "已停止新增记录")}>
              停止记录
            </button>
          )}
          {(rec.state === "STOPPED") && (
            <button className="primary small" disabled={busy}
              onClick={() => guard(api.archiveRecording, "已执行归档完整性校验")}>
              归档并校验完整性
            </button>
          )}
          {rec.state === "ARCHIVED" && (
            <>
              <button className="ghost small" onClick={onOpenReplay}>受控回放</button>
              <a className="ghost small btn-link" href={api.recordingDownloadUrl()}>
                {rec.integrityStatus === "OK" || rec.integrityStatus === "DELETED_PARTIAL"
                  ? "下载归档文件" : "下载（被阻止）"}
              </a>
            </>
          )}
        </div>
      )}
      {!isHost && rec.state === "ARCHIVED" && (
        <button className="ghost small" onClick={onOpenReplay}>查看受控回放</button>
      )}

      {rec.integrityStatus === "FAILED" && (
        <div className="alert-line">归档校验未通过，不提供伪完整下载：{rec.integrityDetail}</div>
      )}
      {(rec.integrityStatus === "DELETED_PARTIAL" || rec.integrityStatus === "DELETED_ALL") && (
        <div className="alert-line soft">{rec.integrityDetail}</div>
      )}

      {/* ------------------------------------------------ gate + sources */}
      <div className={`gate-card ${gateOpen ? "open" : "closed"}`}>
        <div className="gate-head">
          <strong>记录闸口（当前秒 #{recording.gate.segmentSecond ?? "—"}）</strong>
          <span className={`badge ${gateOpen ? "granted" : "withheld"}`}>
            {gateOpen === null ? "未在录制" : gateOpen ? "开放：整路记录中" : "暂停：本秒不写文件"}
          </span>
        </div>
        {recording.gate.reasons.map((r, i) => (
          <div key={i} className="alert-line">
            {r.text}（{r.code}）
          </div>
        ))}
        <ul className="consent-list">
          {admitted.map((m) => {
            const c = recording.consents[m.id];
            return (
              <li key={m.id} className={c?.granted ? "granted" : "withheld"}>
                <code>{m.sourceMarker}</code>
                <span className="nm">{m.name}{m.id === me.id ? "（你）" : ""}</span>
                <span className={`tag ${c?.granted ? "ok" : "no"}`}>
                  {c?.granted ? `同意 @${fmt(c.effectiveAt)}` : "未同意/已撤回"}
                </span>
              </li>
            );
          })}
        </ul>
        <div className="rec-stats">
          已受理 <b>{rec.clipCount}</b> 秒 · 缺口 <b>{recording.gapCount}</b> 秒 ·
          实际记录 <b>{rec.recordedSeconds}</b> 来源秒
        </div>
      </div>

      {/* ------------------------------------------------ utterance */}
      <div className="utter-row">
        <input
          value={utter}
          maxLength={300}
          placeholder="模拟一句本人发言（带来源标记，每秒成片段）"
          onChange={(e) => setUtter(e.target.value)}
        />
        <button className="ghost small" disabled={busy || !utter.trim()}
          onClick={() =>
            guard(async () => {
              await api.utter(utter.trim(), privateTo ? "PRIVATE" : "UTTERANCE", privateTo || undefined);
              setUtter("");
            }, privateTo ? "私聊不会进入主轨" : "发言已计入当前秒来源")
          }
        >
          发送
        </button>
      </div>
      <div className="private-row">
        <label className="tiny">
          <input type="checkbox" checked={!!privateTo} onChange={(e) => setPrivateTo(e.target.checked ? (admitted.find((m) => m.id !== me.id)?.id || "") : "")} />
          私聊（不记录）
        </label>
        {privateTo && (
          <select value={privateTo} onChange={(e) => setPrivateTo(e.target.value)}>
            {admitted.filter((m) => m.id !== me.id).map((m) => (
              <option key={m.id} value={m.id}>{m.name}</option>
            ))}
          </select>
        )}
      </div>

      {/* ------------------------------------------------ live transcript */}
      <div className="transcript">
        <div className="panel-sub"><h4>实时片段与缺口（最近）</h4><span className="small">按真实秒，不补话</span></div>
        {orderedClips.length === 0 && orderedGaps.length === 0 && <div className="empty">尚无记录</div>}
        {orderedClips.slice(0, 8).map((clip) => (
          <ClipRow key={clip.segmentSecond} clip={clip} />
        ))}
        {orderedGaps.slice(0, 8).map((g) => (
          <div key={g.segmentSecond} className="gap-row">
            <code>S{g.segmentSecond}</code>
            <span className="gap-reason">缺口：{g.reason}</span>
          </div>
        ))}
      </div>

      {/* ------------------------------------------------ deletion requests */}
      <DeletionSection
        isHost={isHost}
        requests={recording.deletionRequests}
        reason={deleteReason}
        setReason={setDeleteReason}
        busy={busy}
        guard={guard}
        onChanged={onChanged}
        members={members}
      />

      {/* ------------------------------------------------ archive grants (host) */}
      {isHost && (
        <GrantSection
          grants={recording.grants}
          members={members}
          grantTarget={grantTarget}
          setGrantTarget={setGrantTarget}
          grantNote={grantNote}
          setGrantNote={setGrantNote}
          busy={busy}
          guard={guard}
        />
      )}
    </section>
  );
}

function ClipRow({ clip }: { clip: RecordingClip }) {
  return (
    <div className="clip-row">
      <code>S{clip.segmentSecond}</code>
      <div className="clip-sources">
        {clip.sources.map((s) => (
          <span key={s.marker} className={`src kind-${s.kind.toLowerCase()}`} title={s.text}>
            <code>{s.marker}</code> {s.name}
          </span>
        ))}
      </div>
    </div>
  );
}

function DeletionSection({ isHost, requests, reason, setReason, busy, guard, onChanged, members }: {
  isHost: boolean;
  requests: DeletionRequest[];
  reason: string;
  setReason: (v: string) => void;
  busy: boolean;
  guard: (fn: () => Promise<unknown>, ok?: string) => Promise<void>;
  onChanged: () => void;
  members: Member[];
}) {
  return (
    <div className="deletion-section">
      <div className="panel-sub"><h4>本人片段删除申请</h4><span className="small">合成轨只能整段处理</span></div>
      <div className="utter-row">
        <input value={reason} maxLength={300} placeholder="申请删除既有合法记录中本人的片段…"
          onChange={(e) => setReason(e.target.value)} />
        <button className="ghost small" disabled={busy || !reason.trim()}
          onClick={() => guard(async () => { await api.requestDeletion(reason.trim()); setReason(""); },
            "已提交删除申请，等待管理者依据保留约定处理")}>
          申请
        </button>
      </div>
      <ul className="request-list">
        {requests.map((r) => (
          <li key={r.id} className={`req status-${r.status.toLowerCase()}`}>
            <div>
              <strong>{r.userName}</strong> · {r.reason}
              <div className="small">{statusLabel(r.status)}{r.decisionNote ? `：${r.decisionNote}` : ""}</div>
              {r.retentionPolicy && <div className="small">保留约定：{r.retentionPolicy}</div>}
              <div className="small dim">{r.downloadedCopyNote}</div>
            </div>
            {isHost && r.status === "PENDING" && (
              <div className="row">
                <button className="primary tiny" disabled={busy}
                  onClick={() => guard(() => api.decideDeletion(r.id, true, "", ""),
                    "已批准：按合成轨结构整体移除含该来源的片段")}>
                  批准删除
                </button>
                <button className="ghost tiny" disabled={busy}
                  onClick={() => guard(() => api.decideDeletion(r.id, false, "依据明示保留约定保留", "合规留存"),
                    "已拒绝并写明保留约定")}>
                  拒绝（保留）
                </button>
              </div>
            )}
          </li>
        ))}
        {requests.length === 0 && <li className="empty">暂无申请</li>}
      </ul>
    </div>
  );
}

function GrantSection({ grants, members, grantTarget, setGrantTarget, grantNote, setGrantNote, busy, guard }: {
  grants: ArchiveGrant[];
  members: Member[];
  grantTarget: string;
  setGrantTarget: (v: string) => void;
  grantNote: string;
  setGrantNote: (v: string) => void;
  busy: boolean;
  guard: (fn: () => Promise<unknown>, ok?: string) => Promise<void>;
}) {
  const eligible = members.filter((m) => m.admitted);
  return (
    <div className="grant-section">
      <div className="panel-sub"><h4>归档分享授权</h4><span className="small">离会不会自动获得文件，需新授权</span></div>
      <div className="grant-form">
        <select value={grantTarget} onChange={(e) => setGrantTarget(e.target.value)}>
          <option value="">选择本次获准成员…</option>
          {eligible.map((m) => <option key={m.id} value={m.id}>{m.name}</option>)}
        </select>
        <input value={grantNote} placeholder="授权说明（可选）" onChange={(e) => setGrantNote(e.target.value)} />
        <button className="primary tiny" disabled={busy || !grantTarget}
          onClick={() => guard(async () => {
            await api.createGrant(grantTarget, grantNote);
            setGrantTarget(""); setGrantNote("");
          }, "已生成一次性、可吊销的归档授权")}>
          生成授权
        </button>
      </div>
      <ul className="grant-list">
        {grants.map((g) => (
          <li key={g.id} className={g.active ? "active" : "revoked"}>
            <div>
              <strong>{g.userName}</strong>
              <span className={`tag ${g.active ? "ok" : "no"}`}>{g.active ? "有效" : "已撤销/过期"}</span>
              {g.note && <span className="small"> · {g.note}</span>}
              {g.token && <code className="token">{g.token}</code>}
            </div>
            {g.active && (
              <button className="danger tiny" disabled={busy}
                onClick={() => guard(() => api.revokeGrant(g.id), "已撤销该归档授权")}>
                撤销
              </button>
            )}
          </li>
        ))}
        {grants.length === 0 && <li className="empty">尚未分享归档</li>}
      </ul>
    </div>
  );
}

function statusLabel(s: string) {
  return s === "PENDING" ? "待处理" : s === "APPROVED" ? "已批准（整段移除）" : "已拒绝（保留）";
}

function fmt(ts: number | null) {
  if (!ts) return "—";
  return new Date(ts * 1000).toLocaleTimeString("zh-CN", { hour12: false });
}
