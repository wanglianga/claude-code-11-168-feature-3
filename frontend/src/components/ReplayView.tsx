import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api, ApiError } from "../lib/api";
import type { ArchiveTimeline, RecordingClip, RecordingGap } from "../types";

interface Props {
  /** Archive grant token (post-meeting external access) or in-room cookie mode. */
  token: string | null;
  onBack: () => void;
}

/** Controlled replay: renders the real per-second timeline. Missing seconds
 * are explicit gap cards, never another member's words filled in. */
export function ReplayView({ token, onBack }: Props) {
  const [data, setData] = useState<ArchiveTimeline | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [cursor, setCursor] = useState(0);
  const [playing, setPlaying] = useState(false);
  const timer = useRef<number | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const view = token ? await api.archiveView(token) : await api.recordingTimeline();
      setData(view as ArchiveTimeline);
    } catch (e: any) {
      setError(e instanceof ApiError ? e.message : e?.message || "回放加载失败");
    } finally {
      setLoading(false);
    }
  }, [token]);

  useEffect(() => {
    load();
  }, [load]);

  // Merge clips and gaps into one dense, real-second ordered timeline.
  const rows = useMemo(() => {
    if (!data) return [];
    const bySecond = new Map<number, { type: "clip"; clip: RecordingClip } | { type: "gap"; gap: RecordingGap }>();
    data.clips.forEach((c) => bySecond.set(c.segmentSecond, { type: "clip", clip: c }));
    data.gaps.forEach((g) => bySecond.set(g.segmentSecond, { type: "gap", gap: g }));
    return [...bySecond.entries()].sort((a, b) => a[0] - b[0]).map(([, v]) => v);
  }, [data]);

  const maxSecond = useMemo(() => rows.reduce((m, r) => {
    const s = r.type === "clip" ? r.clip.segmentSecond : r.gap.segmentSecond;
    return Math.max(m, s);
  }, -1), [rows]);

  useEffect(() => {
    if (!playing) return;
    timer.current = window.setInterval(() => {
      setCursor((c) => {
        if (c >= maxSecond) {
          setPlaying(false);
          return c;
        }
        return c + 1;
      });
    }, 600);
    return () => {
      if (timer.current) window.clearInterval(timer.current);
    };
  }, [playing, maxSecond]);

  if (loading) {
    return <div className="ended-screen"><span className="dot-flashing" /><h2>正在加载受控回放…</h2></div>;
  }
  if (error || !data) {
    return (
      <div className="ended-screen">
        <h2>无法打开回放</h2>
        <p>{error || "归档不存在或你没有本次访问授权。"}</p>
        <button className="primary" onClick={onBack}>返回</button>
      </div>
    );
  }

  const current = rows.find((r) =>
    (r.type === "clip" ? r.clip.segmentSecond : r.gap.segmentSecond) === cursor);

  return (
    <div className="replay-screen">
      <header className="replay-header">
        <div>
          <span className="logo">受控回放</span>
          <h2>{data.meetingTitle}</h2>
          <p className="small">{data.accessNote}</p>
        </div>
        <div className="replay-meta">
          <span className="tag">合成单轨</span>
          <span className="tag">实际记录 {data.recorder.recordedSeconds} 秒</span>
          <span className="tag">缺口 {data.gaps.length} 秒</span>
          <button className="ghost small" onClick={onBack}>返回</button>
        </div>
      </header>

      <div className="replay-player">
        <div className="player-top">
          <button className="primary small" onClick={() => setPlaying((p) => !p)}>
            {playing ? "暂停" : "播放"}
          </button>
          <button className="ghost small" onClick={() => { setPlaying(false); setCursor(0); }}>
            回到开头
          </button>
          <span className="player-clock">真实秒 {cursor} / {maxSecond}</span>
        </div>
        <input
          className="scrub"
          type="range"
          min={0}
          max={Math.max(0, maxSecond)}
          value={cursor}
          onChange={(e) => { setPlaying(false); setCursor(Number(e.target.value)); }}
        />
        <div className="player-stage">
          {!current ? (
            <div className="gap-card">
              <h4>该秒无内容</h4>
              <p>时间轴上没有这一秒的受理记录或缺口说明。</p>
            </div>
          ) : current.type === "gap" ? (
            <div className="gap-card">
              <code>S{current.gap.segmentSecond}</code>
              <h4>缺段（不补话）</h4>
              <p>{current.gap.reason}</p>
              <span className="small">原因码：{current.gap.reasonCode}</span>
            </div>
          ) : (
            <div className="clip-card">
              <div className="clip-head">
                <code>S{current.clip.segmentSecond}</code>
                <span className="small">受理序号 #{current.clip.relSecond}</span>
              </div>
              {current.clip.sources.map((s) => (
                <div key={s.marker} className={`replay-src kind-${s.kind.toLowerCase()}`}>
                  <code>{s.marker}</code>
                  <span className="nm">{s.name}</span>
                  <span className="txt">{s.text}</span>
                </div>
              ))}
              {current.clip.share && (
                <div className="replay-share">
                  共享事件：资料 {current.clip.share.deckId.slice(0, 10)}… 第 {current.clip.share.page} 页
                </div>
              )}
            </div>
          )}
        </div>
      </div>

      <div className="replay-timeline">
        <div className="panel-sub"><h4>完整时间轴（按真实来源秒，缺段可见）</h4></div>
        <div className="tl-row">
          {rows.map((r, i) => {
            const s = r.type === "clip" ? r.clip.segmentSecond : r.gap.segmentSecond;
            return (
              <button
                key={i}
                className={`tl-cell ${r.type} ${s === cursor ? "cur" : ""}`}
                title={r.type === "gap" ? r.gap.reason : `第 ${s} 秒受理片段`}
                onClick={() => { setPlaying(false); setCursor(s); }}
              >
                {s}
              </button>
            );
          })}
        </div>
      </div>

      {data.downloadAvailable && (
        <div className="replay-foot">
          {token ? (
            <a className="primary small btn-link" href={api.archiveDownloadUrl(token)}>下载归档（.jsonl）</a>
          ) : (
            <a className="primary small btn-link" href={api.recordingDownloadUrl()}>下载归档（.jsonl）</a>
          )}
          <span className="small dim">SHA256：{data.recorder.archiveSha256?.slice(0, 18)}…</span>
        </div>
      )}
    </div>
  );
}
