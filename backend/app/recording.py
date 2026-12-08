"""Recording consent, the composite (single-track) recorder and controlled replay.

Archive strategy chosen (the brief allows exactly one): COMPOSITE_MIXED.

All currently admitted content sources are mixed into ONE track while the gate
is open. The gate is open only when EVERY admitted member has an effective
grant at that second; a single withdrawal (or an un-cleared shared material)
pauses the whole track. This keeps files and replay trivial, at the documented
cost: during a pause the other consenting members' simultaneous content is
missing too. Per-source independent tracks are deliberately not implemented.

Time semantics:
  * consent decisions are stamped with the SERVER-effective second and form
    half-open intervals [effective_at, next_effective_at);
  * segment second s covers [started_at + s, started_at + s + 1); it is only
    accepted once the whole second has elapsed;
  * a withdrawal inside second s blocks second s itself; re-consent never
    back-fills the seconds that were not recorded.

The archive is a real file (JSON Lines, one accepted second per line) written
as clips are accepted — not just a ledger row. Every simulated source second is
also persisted in recording_raw_sources with its unique marker, so tests can
prove a withheld marker never reached the file.
"""
import hashlib
import json
import secrets
import time
import uuid
from pathlib import Path

from . import db
from .state_helpers import Err, now, uid

RECORDER_MODE = "COMPOSITE_MIXED"
SCOPES = ("MAIN_MEETING", "GROUP", "UNKNOWN")
DEFAULT_GRANT_TTL = 7 * 24 * 3600.0
SNAPSHOT_CLIP_LIMIT = 15
SNAPSHOT_GAP_LIMIT = 30

# Test clock: per-meeting fixed timestamp. Production code paths leave it unset
# and fall back to wall-clock time.
_clock_override: dict[str, float] = {}


# --------------------------------------------------------------------- clock
def set_clock(mid: str, ts: float) -> None:
    _clock_override[mid] = float(ts)


def advance_clock(mid: str, seconds: float) -> None:
    _clock_override[mid] = rec_now(mid) + float(seconds)


def clear_clock(mid: str) -> None:
    _clock_override.pop(mid, None)


def rec_now(mid: str) -> float:
    return _clock_override.get(mid, time.time())


# --------------------------------------------------------------------- paths
def _archive_dir() -> Path:
    p = db.DB_PATH.parent / "recordings"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _track_path(mid: str) -> Path:
    return _archive_dir() / f"{mid}.jsonl"


def _manifest_path(mid: str) -> Path:
    return _archive_dir() / f"{mid}.manifest.json"


# --------------------------------------------------------------------- helpers
def _meeting(mid: str):
    m = db.q1("SELECT * FROM meetings WHERE id=?", (mid,))
    if m is None:
        raise Err(404, "会议不存在")
    return m


def _user(uid_: str):
    u = db.q1("SELECT * FROM users WHERE id=?", (uid_,))
    if u is None:
        raise Err(404, "成员不存在")
    return u


def _require_member(m, uid_: str):
    u = _user(uid_)
    if u["meeting_id"] != m["id"]:
        raise Err(404, "成员不属于该会议")
    return u


def _require_admitted(m, uid_: str):
    u = _require_member(m, uid_)
    if u["status"] == "REMOVED":
        raise Err(403, "你已被移出会议")
    if u["status"] == "WAITING":
        raise Err(403, "你仍在等待区，入场后才能操作录制同意")
    return u


def _require_host(m, uid_: str):
    if m["host_id"] != uid_:
        raise Err(403, "只有主持人可以执行该操作")


def _emit(mid: str, type_: str, payload: dict) -> None:
    from .events import publish

    publish(mid, type_, payload)


def _touch(mid: str) -> None:
    db.commit()
    from .events import publish

    publish(mid, "changed", {"meetingId": mid})


def get_recorder(mid: str, create: bool = False):
    r = db.q1("SELECT * FROM recorders WHERE meeting_id=?", (mid,))
    if r is None and create:
        db.ex("INSERT INTO recorders (meeting_id,mode,state,integrity_status,integrity_detail,"
              "clip_count,recorded_seconds) VALUES (?,?, 'IDLE','NONE','',0,0)",
              (mid, RECORDER_MODE))
        db.commit()
        r = db.q1("SELECT * FROM recorders WHERE meeting_id=?", (mid,))
    return r


def assign_marker(mid: str) -> str:
    """Stable per-source token prefix, assigned in join order (host = M0)."""
    n = db.q1("SELECT COUNT(*) AS c FROM users WHERE meeting_id=?", (mid,))["c"]
    return f"M{n}"


def marker_token(marker: str, second: int, kind: str = "T") -> str:
    return f"[{marker}-{kind}-S{second}]"


# --------------------------------------------------------------------- consent
def consent_at(mid: str, user_id: str, ts: float) -> bool:
    """Effective grant at timestamp ts. Default is NOT granted."""
    row = db.q1(
        "SELECT * FROM recording_consents WHERE meeting_id=? AND user_id=? AND effective_at<=? "
        "ORDER BY effective_at DESC, rowid DESC LIMIT 1",
        (mid, user_id, ts),
    )
    return bool(row["granted"]) if row is not None else False


def current_consent(mid: str, user_id: str) -> dict:
    row = db.q1(
        "SELECT * FROM recording_consents WHERE meeting_id=? AND user_id=? "
        "ORDER BY effective_at DESC, rowid DESC LIMIT 1",
        (mid, user_id),
    )
    if row is None:
        return {"granted": False, "effectiveAt": None, "decidedAt": None}
    return {"granted": bool(row["granted"]), "effectiveAt": row["effective_at"],
            "decidedAt": row["created_at"]}


def set_consent(mid: str, uid_: str, granted: bool) -> dict:
    """A member grants or withdraws THEIR OWN consent. Nobody else can do this."""
    m = _meeting(mid)
    if m["ended"]:
        raise Err(409, "会议已结束，同意状态不可再变更")
    u = _require_admitted(m, uid_)
    cur = current_consent(mid, uid_)
    if cur["granted"] == bool(granted):
        return {"changed": False, **cur, "marker": u["source_marker"]}
    t = rec_now(mid)
    db.ex(
        "INSERT INTO recording_consents (id,meeting_id,user_id,granted,effective_at,created_at) "
        "VALUES (?,?,?,?,?,?)",
        (uid("c"), mid, uid_, 1 if granted else 0, t, t),
    )
    db.commit()
    _emit(mid, "recording_consent", {
        "userId": uid_, "granted": bool(granted), "effectiveAt": t,
        "marker": u["source_marker"],
    })
    return {"changed": True, "granted": bool(granted), "effectiveAt": t, "decidedAt": t,
            "marker": u["source_marker"]}


# --------------------------------------------------------------------- recorder
def start(mid: str, uid_: str) -> dict:
    m = _meeting(mid)
    if m["ended"]:
        raise Err(409, "会议已结束")
    _require_host(m, uid_)
    rec = get_recorder(mid, create=True)
    if rec["state"] == "RUNNING":
        raise Err(409, "录制已经在进行")
    if rec["state"] == "ARCHIVED":
        raise Err(409, "归档已完成，不能重新开始录制")
    granted = [u["id"] for u in db.q(
        "SELECT id FROM users WHERE meeting_id=? AND status='ADMITTED'", (mid,))
        if consent_at(mid, u["id"], rec_now(mid))]
    if not granted:
        raise Err(409, "当前没有任何已入场来源同意录制，主持人只能开始已获准的记录")
    t = rec_now(mid)
    # Each run gets its own anchor and a segment number continuing after the
    # last processed second. Stopped time is never back-filled on a restart.
    last = _last_segment_second(mid)
    first_second = last + 1
    db.ex("UPDATE recorders SET state='RUNNING', started_at=COALESCE(started_at,?), "
          "stopped_at=NULL, run_anchor=?, run_first_second=?, integrity_status='NONE', "
          "integrity_detail='' WHERE meeting_id=?",
          (t, t, first_second, mid))
    db.commit()
    _emit(mid, "recording_state", {"state": "RUNNING", "at": t})
    return recorder_brief(mid)


def stop(mid: str, uid_: str) -> dict:
    m = _meeting(mid)
    _require_host(m, uid_)
    rec = get_recorder(mid)
    if rec is None or rec["state"] != "RUNNING":
        raise Err(409, "录制当前不在进行")
    _process_due_seconds(mid, rec_now(mid))
    t = rec_now(mid)
    db.ex("UPDATE recorders SET state='STOPPED', stopped_at=? WHERE meeting_id=?", (t, mid))
    db.commit()
    _emit(mid, "recording_state", {"state": "STOPPED", "at": t})
    return recorder_brief(mid)


def stop_on_end(mid: str) -> None:
    """Ending the meeting only stops new recording; it never auto-claims success."""
    rec = get_recorder(mid)
    if rec is not None and rec["state"] == "RUNNING":
        with _suppress_err():
            _process_due_seconds(mid, rec_now(mid))
        db.ex("UPDATE recorders SET state='STOPPED', stopped_at=? WHERE meeting_id=?",
              (rec_now(mid), mid))
        db.commit()
        _emit(mid, "recording_state", {"state": "STOPPED", "at": rec_now(mid)})


class _suppress_err:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return True


# ------------------------------------------------------------- per-second gate
def _admitted_users(mid: str):
    return db.q("SELECT * FROM users WHERE meeting_id=? AND status='ADMITTED' ORDER BY joined_at",
                (mid,))


def _material_block(mid: str, t_mid: float) -> dict | None:
    """Shared-deck provenance check. 'Host is sharing' never makes unclear or
    group-private material the host's own content."""
    deck = db.q1("SELECT * FROM decks WHERE meeting_id=? AND status='ACTIVE'", (mid,))
    if deck is None:
        return None
    scope = deck["record_scope"] or "MAIN_MEETING"
    if scope == "MAIN_MEETING":
        return None
    if scope == "UNKNOWN":
        return {"code": "MATERIAL_SOURCE_UNKNOWN",
                "text": f"共享材料「{deck['title']}」来源不明，已暂停该材料及整路记录",
                "blocking": [], "deckId": deck["id"]}
    # GROUP: every member whose joint content is in the material must consent.
    scope_ids = json.loads(deck["scope_user_ids"] or "[]")
    blocking = [sid for sid in scope_ids if not consent_at(mid, sid, t_mid)]
    if blocking:
        names = [_user_name(sid) for sid in blocking]
        return {"code": "MATERIAL_SCOPE_GROUP",
                "text": f"小组材料「{deck['title']}」含未同意/已撤回来源（{'、'.join(names)}），"
                        "不能混入主轨，整路暂停",
                "blocking": blocking, "deckId": deck["id"]}
    return None


def _user_name(uid_: str) -> str:
    u = db.q1("SELECT name FROM users WHERE id=?", (uid_,))
    return u["name"] if u else uid_


def _last_segment_second(mid: str) -> int:
    row = db.q1(
        "SELECT MAX(segment_second) AS s FROM ("
        "SELECT segment_second FROM recording_clips WHERE meeting_id=? "
        "UNION ALL SELECT segment_second FROM recording_gaps WHERE meeting_id=?)",
        (mid, mid),
    )
    return row["s"] if row and row["s"] is not None else -1


def _process_due_seconds(mid: str, until_ts: float) -> None:
    rec = get_recorder(mid)
    if rec is None or rec["state"] != "RUNNING" or rec["run_anchor"] is None:
        return
    anchor = rec["run_anchor"]
    first = rec["run_first_second"]
    last = _last_segment_second(mid)
    s = max(first, last + 1)
    # A segment second is accepted only after its whole [t, t+1) window elapsed.
    while anchor + (s - first) + 1 <= until_ts:
        t0 = anchor + (s - first)
        _process_one_second(mid, rec, s, t0)
        s += 1


def _process_one_second(mid: str, rec, second: int, t0: float) -> None:
    probe_ts = t0 + 0.5  # mid-second: same-second withdrawals are seen, exact
    # boundary events keep the half-open [start, end) semantics.
    users = _admitted_users(mid)
    blocking = [u for u in users if not consent_at(mid, u["id"], probe_ts)]

    raw_rows: list[tuple] = []
    source_entries: list[dict] = []
    for u in users:
        marker = marker_token(u["source_marker"], second, "T")
        text = f"{marker} {u['name']} 在第 {second} 秒的模拟发言片段"
        raw_rows.append((uid("r"), mid, second, u["id"], "TEXT", marker, text, now()))
        source_entries.append({
            "userId": u["id"], "name": u["name"], "kind": "TEXT",
            "marker": marker, "text": text, "granted": consent_at(mid, u["id"], probe_ts),
        })

    share_entry = None
    m = _meeting(mid)
    deck = db.q1("SELECT * FROM decks WHERE meeting_id=? AND status='ACTIVE'", (mid,))
    if deck is not None:
        controller_id = m["host_id"] if m["control_kind"] == "HOST" else m["control_user_id"]
        ctrl = db.q1("SELECT * FROM users WHERE id=?", (controller_id,))
        if ctrl is not None and ctrl["status"] == "ADMITTED":
            marker = marker_token("SHARE", second, "P")
            text = f"{marker} 共享事件：「{deck['title']}」第 {m['shared_page']} 页"
            raw_rows.append((uid("r"), mid, second, ctrl["id"], "SHARE", marker, text, now()))
            share_entry = {"userId": ctrl["id"], "name": ctrl["name"], "kind": "SHARE",
                           "marker": marker, "text": text,
                           "deckId": deck["id"], "page": int(m["shared_page"]),
                           "granted": consent_at(mid, ctrl["id"], probe_ts)}

    if blocking:
        reason_code = "CONSENT_WITHDRAWN"
        names = [u["name"] for u in blocking]
        reason = f"来源 {'、'.join(names)} 未同意或已撤回录制同意：合成单轨要求所有当前来源都同意，整路暂停"
        _write_gap(mid, second, reason_code, reason, [u["id"] for u in blocking])
        _persist_raw(mid, raw_rows, recorded=False)
        _emit(mid, "recording_gate", {"segmentSecond": second, "open": False,
                                      "reasonCode": reason_code, "blocking": names})
        return

    mat = _material_block(mid, probe_ts)
    if mat is not None:
        _write_gap(mid, second, mat["code"], mat["text"], mat["blocking"])
        _persist_raw(mid, raw_rows, recorded=False)
        _emit(mid, "recording_gate", {"segmentSecond": second, "open": False,
                                      "reasonCode": mat["code"], "blocking": mat["blocking"]})
        return

    # Gate open: member utterances emitted during this second join the clip and
    # only now become recorded; private chats are never selected.
    utterance_entries = []
    for r in db.q(
        "SELECT * FROM recording_raw_sources WHERE meeting_id=? AND segment_second=? "
        "AND kind='UTTERANCE' AND recorded=0 ORDER BY created_at, rowid",
        (mid, second),
    ):
        entry = {"userId": r["user_id"], "name": _user_name(r["user_id"]), "kind": "UTTERANCE",
                 "marker": r["marker"], "text": r["text"],
                 "granted": consent_at(mid, r["user_id"], probe_ts)}
        utterance_entries.append((r, entry))

    rel = db.q1("SELECT COUNT(*) AS c FROM recording_clips WHERE meeting_id=?", (mid,))["c"]
    sources = source_entries + ([share_entry] if share_entry else []) + [
        e for _, e in utterance_entries]
    payload = {
        "meetingId": mid,
        "segmentSecond": second,
        "relSecond": rel,
        "effectiveAt": t0,
        "recordMode": RECORDER_MODE,
        "sources": sources,
        "share": ({"deckId": share_entry["deckId"], "page": share_entry["page"],
                   "controllerId": share_entry["userId"]} if share_entry else None),
    }
    line = json.dumps(payload, ensure_ascii=False)
    with open(_track_path(mid), "a", encoding="utf-8") as f:
        f.write(line + "\n")
    db.ex(
        "INSERT INTO recording_clips (id,meeting_id,segment_second,rel_second,effective_at,"
        "source_user_ids,source_markers,source_kinds,payload,raw_sources) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (uid("clip"), mid, second, rel, t0,
         json.dumps([s["userId"] for s in sources]),
         json.dumps([s["marker"] for s in sources]),
         json.dumps([s["kind"] for s in sources]),
         line, json.dumps(sources, ensure_ascii=False)),
    )
    _persist_raw(mid, raw_rows, recorded=True)
    for r, _ in utterance_entries:
        db.ex("UPDATE recording_raw_sources SET recorded=1 WHERE id=?", (r["id"],))
    db.ex("UPDATE recorders SET clip_count=clip_count+1, recorded_seconds=recorded_seconds+1 "
          "WHERE meeting_id=?", (mid,))
    db.commit()
    _emit(mid, "recording_tick", {"segmentSecond": second, "relSecond": rel, "recorded": True})


def _persist_raw(mid: str, raw_rows: list[tuple], recorded: bool) -> None:
    for rid, _, second, user_id, kind, marker, text, created in raw_rows:
        db.ex(
            "INSERT OR IGNORE INTO recording_raw_sources "
            "(id,meeting_id,segment_second,user_id,kind,marker,text,recorded,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (rid, mid, second, user_id, kind, marker, text, 1 if recorded else 0, created),
        )
    db.commit()


def _write_gap(mid: str, second: int, code: str, reason: str, blocking: list[str]) -> None:
    db.ex(
        "INSERT OR IGNORE INTO recording_gaps (id,meeting_id,segment_second,reason_code,reason,"
        "blocking_sources,created_at) VALUES (?,?,?,?,?,?,?)",
        (uid("gap"), mid, second, code, reason, json.dumps(blocking), now()),
    )
    db.commit()


def add_utterance(mid: str, uid_: str, text: str, kind: str = "UTTERANCE",
                  to_user_id: str | None = None) -> dict:
    """An explicit simulated source (member speaks, or a private chat).

    Private chats never enter the main track: they are persisted as raw sources
    with recorded=0, proving private content cannot leak into the archive.
    """
    m = _meeting(mid)
    if m["ended"]:
        raise Err(409, "会议已结束")
    u = _require_admitted(m, uid_)
    label = (text or "").strip()[:300]
    if not label:
        raise Err(400, "内容为空")
    rec = get_recorder(mid)
    second = _current_segment_second(mid, rec)
    if kind == "PRIVATE":
        # Private chats are never part of the main track: persisted only to
        # prove the content cannot leak into the archive.
        pn = db.q1(
            "SELECT COUNT(*) AS c FROM recording_raw_sources WHERE meeting_id=? AND segment_second=? "
            "AND user_id=? AND kind='PRIVATE'", (mid, second, uid_))["c"]
        marker = marker_token(u["source_marker"], second, f"PV{pn + 1}" if pn else "PV")
        full = f"{marker} {label}"
        db.ex(
            "INSERT INTO recording_raw_sources (id,meeting_id,segment_second,user_id,kind,marker,"
            "text,recorded,created_at) VALUES (?,?,?,?,?,?,?,0,?)",
            (uid("r"), mid, second, uid_, "PRIVATE", marker,
             json.dumps({"to": to_user_id, "text": full}, ensure_ascii=False), now()),
        )
        db.commit()
        return {"recorded": False, "marker": marker, "reason": "私聊内容不进入主轨"}
    # Multiple utterances within the same per-second segment get a stable
    # per-source, per-second unique marker (TEXT/SHARE keep their one marker).
    n = db.q1(
        "SELECT COUNT(*) AS c FROM recording_raw_sources WHERE meeting_id=? AND segment_second=? "
        "AND user_id=? AND kind='UTTERANCE'", (mid, second, uid_))["c"]
    kind_tag = f"U{n + 1}" if n else "U"
    marker = marker_token(u["source_marker"], second, kind_tag)
    full = f"{marker} {label}"
    # Utterances wait for the second's gate: promoted into the clip (recorded=1)
    # only if that whole second is accepted; otherwise they stay recorded=0.
    db.ex(
        "INSERT INTO recording_raw_sources (id,meeting_id,segment_second,user_id,kind,marker,"
        "text,recorded,created_at) VALUES (?,?,?,?,?,?,?,0,?)",
        (uid("r"), mid, second, uid_, "UTTERANCE", marker, full, now()),
    )
    db.commit()
    return {"recorded": False, "marker": marker, "segmentSecond": second,
            "note": "发言计入当前秒的模拟来源；该秒闸口关闭时不会写入文件"}


def _current_segment_second(mid: str, rec) -> int:
    if rec is not None and rec["state"] == "RUNNING" and rec["run_anchor"] is not None:
        elapsed = int(rec_now(mid) - rec["run_anchor"])
        return rec["run_first_second"] + max(0, elapsed)
    return max(0, _last_segment_second(mid) + 1)


def tick_all() -> None:
    """Called once per second by the event ticker.

    Meetings driven by an explicit (test/deterministic) clock are skipped here:
    their seconds are advanced manually and must not be raced by the wall-clock
    ticker. Production never sets an override, so this is a no-op there.
    """
    for rec in db.q("SELECT * FROM recorders WHERE state='RUNNING'"):
        if rec["meeting_id"] in _clock_override:
            continue
        try:
            _process_due_seconds(rec["meeting_id"], rec_now(rec["meeting_id"]))
        except Exception:
            # A failing second must not kill the global ticker.
            continue


# ------------------------------------------------------------------- archiving
def _file_sha(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_archive(mid: str) -> tuple[bool, str]:
    """Re-check every accepted clip against the actual file and the consent
    ledger. A failed verification blocks download — no pseudo-complete archive."""
    rec = get_recorder(mid)
    if rec is None:
        raise Err(404, "还没有录制器")
    clips = db.q("SELECT * FROM recording_clips WHERE meeting_id=? ORDER BY segment_second", (mid,))
    path = _track_path(mid)
    problems: list[str] = []
    if not clips:
        if not path.exists():
            path.touch()
    else:
        if not path.exists():
            problems.append("归档文件缺失，但台账存在已受理片段")
        else:
            lines = path.read_text(encoding="utf-8").splitlines()
            if len(lines) != len(clips):
                problems.append(f"文件行数 {len(lines)} 与受理片段数 {len(clips)} 不一致")
            for clip, line in zip(clips, lines):
                if line != clip["payload"]:
                    problems.append(f"第 {clip['segment_second']} 秒文件内容与受理记录不一致")
                    break
            blob = path.read_text(encoding="utf-8")
            # Every recorded raw marker must be in the file; every withheld
            # raw marker must be absent.
            for r in db.q("SELECT * FROM recording_raw_sources WHERE meeting_id=?", (mid,)):
                present = r["marker"] in blob
                if r["recorded"] and not present:
                    problems.append(f"已受理标记 {r['marker']} 不在文件中")
                if not r["recorded"] and r["kind"] != "PRIVATE" and present:
                    problems.append(f"未同意/缺口秒的标记 {r['marker']} 泄漏进文件")
            # Re-evaluate consent for every source at its own second.
            for clip in clips:
                t0 = clip["effective_at"]
                for sid in json.loads(clip["source_user_ids"]):
                    if not consent_at(mid, sid, t0 + 0.5):
                        problems.append(f"第 {clip['segment_second']} 秒来源 {sid} 当时无有效同意")
                        break
    ok = not problems
    detail = "全部受理片段、权限与文件完整性校验通过" if ok else "；".join(problems[:5])
    status = "OK" if ok else "FAILED"
    db.ex("UPDATE recorders SET integrity_status=?, integrity_detail=? WHERE meeting_id=?",
          (status, detail, mid))
    if ok and path.exists():
        sha = _file_sha(path)
        db.ex("UPDATE recorders SET archive_path=?, archive_sha256=? WHERE meeting_id=?",
              (str(path), sha, mid))
        manifest = {
            "meetingId": mid, "mode": RECORDER_MODE,
            "clipCount": len(clips),
            "recordedSeconds": rec["recorded_seconds"],
            "gapSeconds": db.q1("SELECT COUNT(*) AS c FROM recording_gaps WHERE meeting_id=?",
                                (mid,))["c"],
            "sha256": sha,
            "consentLedger": [
                {"userId": r["user_id"], "granted": bool(r["granted"]),
                 "effectiveAt": r["effective_at"]}
                for r in db.q("SELECT * FROM recording_consents WHERE meeting_id=? "
                              "ORDER BY effective_at", (mid,))
            ],
            "archivedAt": now(),
        }
        _manifest_path(mid).write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    db.commit()
    return ok, detail


def archive(mid: str, uid_: str) -> dict:
    m = _meeting(mid)
    _require_host(m, uid_)
    rec = get_recorder(mid)
    if rec is None:
        raise Err(409, "还没有开始过录制")
    if rec["state"] == "RUNNING":
        raise Err(409, "请先停止录制，再做归档校验")
    if rec["state"] == "ARCHIVED" and rec["integrity_status"] in ("OK", "DELETED_PARTIAL"):
        return recorder_brief(mid)
    ok, detail = verify_archive(mid)
    if ok:
        db.ex("UPDATE recorders SET state='ARCHIVED', archived_at=? WHERE meeting_id=?",
              (rec_now(mid), mid))
        db.commit()
        _emit(mid, "recording_state", {"state": "ARCHIVED", "ok": True})
    else:
        _emit(mid, "recording_state", {"state": "ARCHIVE_FAILED", "detail": detail})
    return recorder_brief(mid)


def archive_available(rec) -> bool:
    return bool(rec is not None and rec["state"] == "ARCHIVED"
                and rec["integrity_status"] in ("OK", "DELETED_PARTIAL")
                and rec["archive_path"])


def download_archive(mid: str) -> tuple[Path, str]:
    rec = get_recorder(mid)
    if not archive_available(rec):
        if rec is not None and rec["integrity_status"] == "FAILED":
            raise Err(409, "归档完整性校验未通过，不提供伪完整下载：" + rec["integrity_detail"])
        if rec is not None and rec["integrity_status"] == "DELETED_ALL":
            raise Err(409, "归档内容已按删除申请整体移除，无文件可下载")
        raise Err(409, "归档尚未完成或未通过校验，暂不能下载")
    path = Path(rec["archive_path"])
    if not path.exists():
        raise Err(409, "归档文件缺失，已阻止下载")
    return path, rec["archive_sha256"]


# -------------------------------------------------------- deletion of segments
def request_deletion(mid: str, uid_: str, reason: str) -> dict:
    m = _meeting(mid)
    u = _require_admitted(m, uid_)
    rec = get_recorder(mid)
    if rec is None or rec["state"] == "IDLE":
        raise Err(409, "还没有已受理的录制内容，无需申请删除")
    label = (reason or "").strip()[:300] or "成员申请删除本人片段"
    rid = uid("dr")
    db.ex(
        "INSERT INTO recording_deletion_requests (id,meeting_id,user_id,reason,status,created_at) "
        "VALUES (?,?,?,?,'PENDING',?)",
        (rid, mid, uid_, label, rec_now(mid)),
    )
    db.commit()
    _emit(mid, "recording_deletion", {"requestId": rid, "userId": uid_, "status": "PENDING"})
    return {"id": rid, "status": "PENDING", "reason": label,
            "note": "已合法下载到他人设备的副本无法远程收回，仅能登记说明"}


def decide_deletion(mid: str, host_uid: str, request_id: str, approve: bool,
                    note: str, retention_policy: str) -> dict:
    m = _meeting(mid)
    _require_host(m, host_uid)
    req = db.q1("SELECT * FROM recording_deletion_requests WHERE id=? AND meeting_id=?",
                (request_id, mid))
    if req is None:
        raise Err(404, "删除申请不存在")
    if req["status"] != "PENDING":
        raise Err(409, "该申请已处理")
    t = rec_now(mid)
    decision_note = (note or "").strip()[:500]
    retention = (retention_policy or "").strip()[:500]
    if not approve:
        db.ex("UPDATE recording_deletion_requests SET status='REJECTED', decided_by=?, "
              "decision_note=?, retention_policy=?, decided_at=? WHERE id=?",
              (host_uid, decision_note or "依据明示保留约定拒绝", retention, t, request_id))
        db.commit()
        _emit(mid, "recording_deletion", {"requestId": request_id, "status": "REJECTED"})
        return {"id": request_id, "status": "REJECTED"}

    # Composite track: source-level separation is impossible. Every clip that
    # contains this member is removed as a whole segment; we never claim lossless
    # per-source extraction.
    clips = db.q("SELECT * FROM recording_clips WHERE meeting_id=? ORDER BY segment_second", (mid,))
    affected = [c for c in clips
                if req["user_id"] in json.loads(c["source_user_ids"])]
    for c in affected:
        db.ex("DELETE FROM recording_clips WHERE id=?", (c["id"],))
        _write_gap(mid, c["segment_second"], "DELETED_BY_REQUEST",
                   f"应 {_user_name(req['user_id'])} 的删除申请，合成轨无法按来源分离，整段移除",
                   [req["user_id"]])
        db.ex("UPDATE recording_raw_sources SET recorded=0 WHERE meeting_id=? AND segment_second=? "
              "AND user_id=?", (mid, c["segment_second"], req["user_id"]))
    remaining = db.q1("SELECT COUNT(*) AS c FROM recording_clips WHERE meeting_id=?", (mid,))["c"]
    path = _track_path(mid)
    if remaining == 0:
        if path.exists():
            path.unlink()
        _manifest_path(mid).unlink(missing_ok=True)
        db.ex("UPDATE recorders SET state='ARCHIVED', integrity_status='DELETED_ALL', "
              "integrity_detail=?, archive_path=NULL, archive_sha256=NULL, clip_count=0, "
              "recorded_seconds=0, archived_at=? WHERE meeting_id=?",
              ("全部片段含该来源，已整体移除，不存在可无损分离的单来源段", t, mid))
    else:
        kept = db.q("SELECT payload FROM recording_clips WHERE meeting_id=? ORDER BY segment_second",
                    (mid,))
        path.write_text("".join(r["payload"] + "\n" for r in kept), encoding="utf-8")
        sha = _file_sha(path)
        db.ex("UPDATE recorders SET integrity_status='DELETED_PARTIAL', archive_sha256=?, "
              "archive_path=?, clip_count=?, recorded_seconds=?, integrity_detail=? "
              "WHERE meeting_id=?",
              (sha, str(path), remaining, remaining,
               "已按申请整体移除含该来源的片段；relSecond 保持原值，缺口处不补话", mid))
    db.ex("UPDATE recording_deletion_requests SET status='APPROVED', decided_by=?, "
          "decision_note=?, retention_policy=?, decided_at=? WHERE id=?",
          (host_uid, decision_note or "已批准并按合成轨结构整体移除", retention, t, request_id))
    db.commit()
    _emit(mid, "recording_deletion", {"requestId": request_id, "status": "APPROVED",
                                      "removedClips": len(affected)})
    return {"id": request_id, "status": "APPROVED", "removedClips": len(affected),
            "remainingClips": remaining}


def list_deletion_requests(mid: str, uid_: str) -> list[dict]:
    m = _meeting(mid)
    is_host = m["host_id"] == uid_
    rows = db.q("SELECT * FROM recording_deletion_requests WHERE meeting_id=? ORDER BY created_at",
                (mid,))
    out = []
    for r in rows:
        if not is_host and r["user_id"] != uid_:
            continue
        out.append({
            "id": r["id"], "userId": r["user_id"], "userName": _user_name(r["user_id"]),
            "reason": r["reason"], "status": r["status"], "decisionNote": r["decision_note"],
            "retentionPolicy": r["retention_policy"], "createdAt": r["created_at"],
            "decidedAt": r["decided_at"],
            "downloadedCopyNote": "已合法下载的副本无法远程收回，仅登记",
        })
    return out


# ------------------------------------------------------------- archive grants
def create_grant(mid: str, host_uid: str, target_user_id: str, note: str,
                 ttl_seconds: float | None) -> dict:
    m = _meeting(mid)
    _require_host(m, host_uid)
    u = db.q1("SELECT * FROM users WHERE id=? AND meeting_id=?", (target_user_id, mid))
    if u is None:
        raise Err(404, "目标成员不属于本次会议")
    if u["admitted_at"] is None:
        raise Err(400, "归档访问仅限本次获准名单：该成员从未入场")
    ttl = float(ttl_seconds or DEFAULT_GRANT_TTL)
    if ttl <= 0 or ttl > 90 * 24 * 3600:
        raise Err(400, "授权有效期需在 0 到 90 天之间")
    gid = uid("g")
    token = secrets.token_urlsafe(18)
    # Grant lifetime is a real-world TTL (wall clock), independent of the
    # deterministic per-second clock used to drive recording segments.
    real_t = now()
    db.ex(
        "INSERT INTO recording_archive_grants (id,meeting_id,user_id,granted_by,token,note,"
        "revoked,created_at,expires_at) VALUES (?,?,?,?,?,? ,0,?,?)",
        (gid, mid, target_user_id, host_uid, token, (note or "").strip()[:200],
         real_t, real_t + ttl),
    )
    db.commit()
    _emit(mid, "recording_grant", {"grantId": gid, "userId": target_user_id})
    return {"id": gid, "token": token, "userId": target_user_id,
            "userName": u["name"], "expiresAt": real_t + ttl,
            "note": "一次性/可吊销的归档授权，不是长期公开链接"}


def revoke_grant(mid: str, host_uid: str, grant_id: str) -> None:
    m = _meeting(mid)
    _require_host(m, host_uid)
    g = db.q1("SELECT * FROM recording_archive_grants WHERE id=? AND meeting_id=?", (grant_id, mid))
    if g is None:
        raise Err(404, "授权不存在")
    db.ex("UPDATE recording_archive_grants SET revoked=1 WHERE id=?", (grant_id,))
    db.commit()
    _emit(mid, "recording_grant", {"grantId": grant_id, "revoked": True})


def list_grants(mid: str, uid_: str) -> list[dict]:
    m = _meeting(mid)
    rows = db.q("SELECT * FROM recording_archive_grants WHERE meeting_id=? ORDER BY created_at DESC",
                (mid,))
    is_host = m["host_id"] == uid_
    out = []
    for g in rows:
        if not is_host and g["user_id"] != uid_:
            continue
        out.append({
            "id": g["id"], "userId": g["user_id"], "userName": _user_name(g["user_id"]),
            "grantedBy": g["granted_by"], "note": g["note"], "revoked": bool(g["revoked"]),
            "createdAt": g["created_at"], "expiresAt": g["expires_at"],
            "token": g["token"] if (is_host or g["user_id"] == uid_) else None,
            "active": _grant_active(g, now()),
        })
    return out


def _grant_active(g, ts: float) -> bool:
    return not g["revoked"] and (g["expires_at"] is None or g["expires_at"] > ts)


def redeem_grant(token: str) -> dict:
    g = db.q1("SELECT * FROM recording_archive_grants WHERE token=?", ((token or "").strip(),))
    if g is None:
        raise Err(403, "归档授权无效")
    if not _grant_active(g, now()):
        raise Err(403, "归档授权已撤销或过期")
    sid = uid("as")
    t = now()
    db.ex(
        "INSERT INTO recording_archive_sessions (id,grant_id,meeting_id,user_id,created_at,"
        "last_seen) VALUES (?,?,?,?,?,?)",
        (sid, g["id"], g["meeting_id"], g["user_id"], t, t),
    )
    db.commit()
    return archive_view(g["meeting_id"], g)


def _auth_grant(token: str):
    g = db.q1("SELECT * FROM recording_archive_grants WHERE token=?", ((token or "").strip(),))
    if g is None or not _grant_active(g, now()):
        raise Err(403, "归档授权无效、已撤销或已过期")
    db.ex("UPDATE recording_archive_sessions SET last_seen=? WHERE grant_id=?",
          (now(), g["id"]))
    db.commit()
    return g


def auth_grant_request(request) -> dict:
    token = request.headers.get("X-Archive-Token") or request.query_params.get("token")
    return _auth_grant(token)


# ------------------------------------------------------------------ timeline
def _gap_dict(r) -> dict:
    return {"segmentSecond": r["segment_second"], "reasonCode": r["reason_code"],
            "reason": r["reason"], "blockingSources": json.loads(r["blocking_sources"])}


def _clip_dict(r) -> dict:
    p = json.loads(r["payload"])
    return {"segmentSecond": r["segment_second"], "relSecond": r["rel_second"],
            "effectiveAt": r["effective_at"], "sources": p["sources"], "share": p.get("share")}


def timeline(mid: str) -> dict:
    clips = [_clip_dict(r) for r in db.q(
        "SELECT * FROM recording_clips WHERE meeting_id=? ORDER BY segment_second", (mid,))]
    gaps = [_gap_dict(r) for r in db.q(
        "SELECT * FROM recording_gaps WHERE meeting_id=? ORDER BY segment_second", (mid,))]
    return {"clips": clips, "gaps": gaps,
            "spanSeconds": (clips[-1]["segmentSecond"] + 1) if clips else 0}


def archive_view(mid: str, grant=None) -> dict:
    m = _meeting(mid)
    rec = get_recorder(mid)
    data = timeline(mid)
    data.update({
        "meetingId": mid, "meetingTitle": m["title"], "mode": RECORDER_MODE,
        "recorder": recorder_brief(mid),
        "grantedTo": grant["user_id"] if grant is not None else None,
        "accessNote": "仅限本次获准名单；离会不会自动获得未来文件访问，主持分享需重新授权",
        "downloadAvailable": archive_available(rec),
    })
    return data


# --------------------------------------------------------------------- snapshot
def recorder_brief(mid: str) -> dict:
    rec = get_recorder(mid)
    if rec is None:
        return {"state": "IDLE", "mode": RECORDER_MODE, "startedAt": None, "stoppedAt": None,
                "archivedAt": None, "recordedSeconds": 0, "clipCount": 0,
                "integrityStatus": "NONE", "integrityDetail": "", "archiveAvailable": False}
    return {
        "state": rec["state"], "mode": rec["mode"], "startedAt": rec["started_at"],
        "stoppedAt": rec["stopped_at"], "archivedAt": rec["archived_at"],
        "recordedSeconds": rec["recorded_seconds"], "clipCount": rec["clip_count"],
        "integrityStatus": rec["integrity_status"], "integrityDetail": rec["integrity_detail"],
        "archiveAvailable": archive_available(rec),
        "archiveSha256": rec["archive_sha256"],
    }


def gate_status(mid: str) -> dict:
    rec = get_recorder(mid)
    if rec is None or rec["state"] != "RUNNING":
        return {"open": None, "reasons": [], "segmentSecond": None}
    second = _current_segment_second(mid, rec)
    probe = rec_now(mid)
    blocking = [u["id"] for u in _admitted_users(mid) if not consent_at(mid, u["id"], probe)]
    reasons = []
    if blocking:
        reasons.append({"code": "CONSENT_WITHDRAWN",
                        "text": "存在未同意/已撤回来源，合成单轨整路暂停",
                        "blockingUserIds": blocking})
    mat = _material_block(mid, probe)
    if mat is not None:
        reasons.append({"code": mat["code"], "text": mat["text"],
                        "blockingUserIds": mat["blocking"]})
    return {"open": not reasons, "reasons": reasons, "segmentSecond": second}


def snapshot_recording(mid: str, uid_: str) -> dict:
    m = _meeting(mid)
    consents = {}
    for u in db.q("SELECT * FROM users WHERE meeting_id=? ORDER BY joined_at", (mid,)):
        cur = current_consent(mid, u["id"])
        consents[u["id"]] = {**cur, "marker": u["source_marker"], "name": u["name"],
                             "role": u["role"], "status": u["status"],
                             "admitted": u["admitted_at"] is not None}
    recent_clips = [_clip_dict(r) for r in db.q(
        "SELECT * FROM recording_clips WHERE meeting_id=? ORDER BY segment_second DESC LIMIT ?",
        (mid, SNAPSHOT_CLIP_LIMIT))][::-1]
    recent_gaps = [_gap_dict(r) for r in db.q(
        "SELECT * FROM recording_gaps WHERE meeting_id=? ORDER BY segment_second DESC LIMIT ?",
        (mid, SNAPSHOT_GAP_LIMIT))][::-1]
    return {
        "recorder": recorder_brief(mid),
        "mode": RECORDER_MODE,
        "consents": consents,
        "gate": gate_status(mid),
        "recentClips": recent_clips,
        "recentGaps": recent_gaps,
        "gapCount": db.q1("SELECT COUNT(*) AS c FROM recording_gaps WHERE meeting_id=?",
                          (mid,))["c"],
        "deletionRequests": list_deletion_requests(mid, uid_),
        "grants": list_grants(mid, uid_),
        "serverTime": rec_now(mid),
    }


# ------------------------------------------------------------- deck scope
def set_deck_scope(mid: str, host_uid: str, deck_id: str, scope: str, note: str,
                   user_ids: list[str]) -> dict:
    m = _meeting(mid)
    _require_host(m, host_uid)
    if scope not in SCOPES:
        raise Err(400, "scope 必须是 MAIN_MEETING / GROUP / UNKNOWN")
    d = db.q1("SELECT * FROM decks WHERE id=? AND meeting_id=?", (deck_id, mid))
    if d is None:
        raise Err(404, "资料套不存在")
    ids = []
    for sid in user_ids or []:
        u = db.q1("SELECT * FROM users WHERE id=? AND meeting_id=?", (sid, mid))
        if u is not None:
            ids.append(sid)
    if scope == "GROUP" and not ids:
        raise Err(400, "小组材料必须指定共同写作来源成员")
    db.ex("UPDATE decks SET record_scope=?, record_note=?, scope_user_ids=? WHERE id=?",
          (scope, (note or "").strip()[:300], json.dumps(ids), deck_id))
    db.commit()
    _emit(mid, "deck_scope_changed", {"deckId": deck_id, "scope": scope})
    return {"deckId": deck_id, "recordScope": scope, "recordNote": (note or "").strip()[:300],
            "scopeUserIds": ids}
