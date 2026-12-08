import { useCallback, useEffect, useState } from "react";
import { api, ApiError } from "../lib/api";
import type { ArchiveGrant, DeletionRequest, RecordingSnapshot } from "../types";

interface Props {
  onBack: () => void;
  onOpenReplay: () => void;
  notify: (kind: "ok" | "err" | "info", text: string) => void;
}

/**
 * Post-meeting host console. Normal meeting sessions are revoked at end, but the
 * host's cookie keeps a narrow recording-only path: verify/archive the file,
 * decide deletion requests against an explicit retention policy, issue fresh
 * revocable archive grants, and download only an integrity-passed archive.
 */
export function ArchiveConsole({ onBack, onOpenReplay, notify }: Props) {
  const [data, setData] = useState<RecordingSnapshot | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [grantTarget, setGrantTarget] = useState("");
  const [grantNote, setGrantNote] = useState("");

  const load = useCallback(async () => {
    try {
      setData((await api.recordingState()) as RecordingSnapshot);
      setError(null);
    } catch (e: any) {
      setError(e instanceof ApiError ? e.message : e?.message || "归档状态加载失败");
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  const guard = async (fn: () => Promise<unknown>, okText: string) => {
    setBusy(true);
    try {
      await fn();
      notify("ok", okText);
      await load();
    } catch (e: any) {
      notify("err", e instanceof ApiError ? e.message : e?.message || "操作失败");
    } finally {
      setBusy(false);
    }
  };

  if (error) {
    return (
      <div className="ended-screen">
        <h2>无法打开归档工作台</h2>
        <p>{error}</p>
        <button className="primary" onClick={onBack}>返回入口</button>
      </div>
    );
  }
  if (!data) {
    return <div className="ended-screen"><span className="dot-flashing" /><h2>正在加载归档…</h2></div>;
  }

  const rec = data.recorder;
  // Grant eligibility is "was ever admitted to THIS meeting" — after end,
  // participants are marked REMOVED but remain on the admitted roster.
  const eligible = Object.values(data.consents).filter((c) => c.admitted && c.role === "PARTICIPANT");

  return (
    <div className="replay-screen">
      <header className="replay-header">
        <div>
          <span className="logo">归档工作台（主持人）</span>
          <h2>会后录制归档与受控分享</h2>
          <p className="small">结束会议只停止新增记录；此处核对全部已受理片段、权限与文件完整性，未通过不提供下载。</p>
        </div>
        <div className="replay-meta">
          <button className="ghost small" onClick={onBack}>返回入口</button>
          <button className="ghost small" onClick={onOpenReplay}>受控回放</button>
        </div>
      </header>

      <section className="panel">
        <div className="panel-title">
          <h3>归档完整性</h3>
          <span className={`tag ${rec.integrityStatus === "OK" || rec.integrityStatus === "DELETED_PARTIAL" ? "ok" : "no"}`}>
            {rec.integrityStatus}
          </span>
        </div>
        <p className="hint tiny">
          状态：{rec.state} · 已受理 {rec.clipCount} 秒 · 实际记录 {rec.recordedSeconds} 秒 · 缺口 {data.gapCount} 秒
        </p>
        {rec.integrityDetail && <div className="alert-line soft">{rec.integrityDetail}</div>}
        <div className="rec-host-actions">
          {rec.state === "STOPPED" && (
            <button className="primary small" disabled={busy}
              onClick={() => guard(api.archiveRecording, "已完成片段/权限/文件完整性校验")}>
              归档并校验完整性
            </button>
          )}
          {rec.archiveAvailable && (
            <a className="primary small btn-link" href={api.recordingDownloadUrl()}>下载归档文件（.jsonl）</a>
          )}
          {rec.integrityStatus === "FAILED" && (
            <span className="small dim">校验未通过，不提供伪完整下载</span>
          )}
          {rec.archiveSha256 && <code>{rec.archiveSha256.slice(0, 24)}…</code>}
        </div>
      </section>

      <section className="panel">
        <div className="panel-title"><h3>本人片段删除申请</h3><span className="count">{data.deletionRequests.length}</span></div>
        <ul className="request-list">
          {data.deletionRequests.map((r: DeletionRequest) => (
            <li key={r.id} className={`req status-${r.status.toLowerCase()}`}>
              <div>
                <strong>{r.userName}</strong> · {r.reason}
                <div className="small">
                  {r.status === "PENDING" ? "待处理" : r.status === "APPROVED" ? "已批准（合成轨整段移除）" : "已拒绝（保留）"}
                  {r.decisionNote ? `：${r.decisionNote}` : ""}
                </div>
                <div className="small dim">{r.downloadedCopyNote}</div>
              </div>
              {r.status === "PENDING" && (
                <div className="row">
                  <button className="primary tiny" disabled={busy}
                    onClick={() => guard(() => api.decideDeletion(r.id, true, "", ""),
                      "已批准：含该来源的整段已从实际文件移除")}>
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
          {data.deletionRequests.length === 0 && <li className="empty">暂无删除申请</li>}
        </ul>
      </section>

      <section className="panel">
        <div className="panel-title"><h3>归档分享授权</h3><span className="small">离会不会自动获得文件，需逐次新授权</span></div>
        <div className="grant-form">
          <select value={grantTarget} onChange={(e) => setGrantTarget(e.target.value)}>
            <option value="">选择本次获准成员…</option>
            {eligible.map((c) => <option key={c.marker} value={resolveId(data, c.marker)}>{c.name}</option>)}
          </select>
          <input value={grantNote} placeholder="授权说明（可选）" onChange={(e) => setGrantNote(e.target.value)} />
          <button className="primary tiny" disabled={busy || !grantTarget}
            onClick={() => guard(async () => {
              await api.createGrant(grantTarget, grantNote);
              setGrantTarget(""); setGrantNote("");
            }, "已生成可吊销的归档授权码")}>
            生成授权
          </button>
        </div>
        <ul className="grant-list">
          {data.grants.map((g: ArchiveGrant) => (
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
          {data.grants.length === 0 && <li className="empty">尚未分享归档</li>}
        </ul>
      </section>
    </div>
  );
}

function resolveId(data: RecordingSnapshot, marker: string): string {
  const entry = Object.entries(data.consents).find(([, c]) => c.marker === marker);
  return entry ? entry[0] : "";
}
