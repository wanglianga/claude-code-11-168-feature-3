"""Recording consent + composite single-track recorder + controlled replay.

The headline scenario is the brief's 4-minute / three-source example driven on
a deterministic test clock:

  * A (host) and B consent for the whole meeting;
  * C withdraws at the start of minute 2 and re-consents at the start of
    minute 3;
  * composite mode therefore records seconds 0..119 and 180..239 (180 s in
    one track) and leaves an explained 60-second gap (120..179);
  * C's unique markers for 120..179 must appear nowhere in the actual archive
    file nor in any accepted clip — not merely be absent from a status flag.
"""
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import db, recording, state


# --------------------------------------------------------------------- helpers
@pytest.fixture()
def trio(app_client):
    """Host A + admitted participants B and C, simulated deck imported."""
    _, host = app_client
    code = host.post("/api/meetings", json={"title": "录制评审"}).json()["data"]["meeting"]["inviteCode"]
    clients = {"A": host}
    for name in ("B", "C"):
        c = TestClient(app_client[0])
        c.post("/api/join", json={"inviteCode": code, "name": name})
        host.post(f"/api/members/{c.get('/api/me').json()['data']['me']['id']}/approve")
        clients[name] = c
    host.post("/api/decks/simulated")
    mid = host.get("/api/me").json()["data"]["meeting"]["id"]
    markers = {
        name: c.get("/api/me").json()["data"]["me"]["sourceMarker"] for name, c in clients.items()
    }
    ids = {name: c.get("/api/me").json()["data"]["me"]["id"] for name, c in clients.items()}
    return {"clients": clients, "mid": mid, "markers": markers, "ids": ids,
            "deck": host.get("/api/me").json()["data"]["share"]["deckId"]}


def t_marker(marker: str, second: int) -> str:
    return recording.marker_token(marker, second, "T")


def drive(mid: str, seconds: int):
    """Advance the deterministic clock one second at a time and run the gate.

    Calls the per-meeting processor directly so the wall-clock background
    ticker (which skips clock-override meetings) cannot race or substitute it.
    """
    for _ in range(seconds):
        recording.advance_clock(mid, 1)
        recording._process_due_seconds(mid, recording.rec_now(mid))


def track_file(mid: str) -> Path:
    return db.DB_PATH.parent / "recordings" / f"{mid}.jsonl"


def file_text(mid: str) -> str:
    p = track_file(mid)
    return p.read_text(encoding="utf-8") if p.exists() else ""


def grant_all(trio):
    for c in trio["clients"].values():
        assert c.post("/api/recording/consent", json={"granted": True}).status_code == 200


# ----------------------------------------------------------- the 240 s scenario
def test_240s_three_source_composite_scenario(trio):
    mid = trio["mid"]
    A, B, C = trio["clients"]["A"], trio["clients"]["B"], trio["clients"]["C"]
    mA, mB, mC = trio["markers"]["A"], trio["markers"]["B"], trio["markers"]["C"]

    recording.set_clock(mid, 1000.0)
    grant_all(trio)
    # Host can only start an already-permitted recording.
    assert A.post("/api/recording/start").status_code == 200

    # First 120 seconds fully recorded (0..119).
    drive(mid, 120)
    # C withdraws at the wall second 1120 == start of segment 120.
    assert C.post("/api/recording/consent", json={"granted": False}).status_code == 200
    drive(mid, 60)  # segments 120..179 must all become gaps
    # C re-consents at wall second 1180 == start of segment 180.
    assert C.post("/api/recording/consent", json={"granted": True}).status_code == 200
    drive(mid, 60)  # segments 180..239 recorded again
    assert A.post("/api/recording/stop").status_code == 200

    rec = recording.get_recorder(mid)
    assert rec["state"] == "STOPPED"
    assert rec["recorded_seconds"] == 180, "one composite track holds exactly 3 recorded minutes"
    assert rec["clip_count"] == 180

    clips = db.q("SELECT segment_second FROM recording_clips WHERE meeting_id=? ORDER BY segment_second",
                 (mid,))
    recorded_seconds = [r["segment_second"] for r in clips]
    assert recorded_seconds == list(range(0, 120)) + list(range(180, 240))
    gaps = [r["segment_second"] for r in db.q(
        "SELECT segment_second FROM recording_gaps WHERE meeting_id=? ORDER BY segment_second", (mid,))]
    assert gaps == list(range(120, 180)), "the middle minute is one explained gap"
    gap = db.q1("SELECT * FROM recording_gaps WHERE meeting_id=? AND segment_second=150", (mid,))
    assert gap["reason_code"] == "CONSENT_WITHDRAWN" and trio["ids"]["C"] in gap["blocking_sources"]

    blob = file_text(mid)
    assert len(blob.splitlines()) == 180
    # Per-source unique markers: recorded seconds present for every source...
    for s in (0, 119, 180, 239):
        for mk in (mA, mB, mC):
            assert t_marker(mk, s) in blob, f"第 {s} 秒应包含来源 {mk} 的独有标记"
    # ...and C's 120..179 markers appear in NEITHER the file nor any clip.
    for s in range(120, 180):
        token = t_marker(mC, s)
        assert token not in blob
        assert db.q1(
            "SELECT 1 FROM recording_clips WHERE meeting_id=? AND payload LIKE ?",
            (mid, f"%{token}%")) is None
        # The raw source existed (the member kept talking) but was never recorded.
        raw = db.q1(
            "SELECT * FROM recording_raw_sources WHERE meeting_id=? AND segment_second=? "
            "AND user_id=? AND kind='TEXT'", (mid, s, trio["ids"]["C"]))
        assert raw is not None and raw["recorded"] == 0
    # Composite cost: A/B simultaneous content inside the gap minute is missing too.
    for s in range(120, 180):
        assert t_marker(mA, s) not in blob and t_marker(mB, s) not in blob

    # relSecond is dense 0..179 across the surviving clips.
    rels = [r["rel_second"] for r in db.q(
        "SELECT rel_second FROM recording_clips WHERE meeting_id=? ORDER BY segment_second", (mid,))]
    assert rels == list(range(180))


def test_half_open_boundary_and_no_backfill(trio):
    mid = trio["mid"]
    A, C = trio["clients"]["A"], trio["clients"]["C"]
    mC = trio["markers"]["C"]
    recording.set_clock(mid, 3000.0)
    grant_all(trio)
    A.post("/api/recording/start")
    drive(mid, 5)  # segments 0..4 recorded
    # Withdrawal effective at 3005: segment 5 ([3005,3006)) is blocked, 0..4 kept.
    C.post("/api/recording/consent", json={"granted": False})
    drive(mid, 3)  # segments 5,6,7 gaps
    C.post("/api/recording/consent", json={"granted": True})
    drive(mid, 2)  # segments 8,9 recorded; 5..7 are never back-filled.
    A.post("/api/recording/stop")
    secs = [r["segment_second"] for r in db.q(
        "SELECT segment_second FROM recording_clips WHERE meeting_id=? ORDER BY segment_second", (mid,))]
    assert secs == [0, 1, 2, 3, 4, 8, 9]
    assert {r["segment_second"] for r in db.q(
        "SELECT segment_second FROM recording_gaps WHERE meeting_id=?", (mid,))} == {5, 6, 7}
    blob = file_text(mid)
    for s in (5, 6, 7):
        assert t_marker(mC, s) not in blob


def test_stop_then_restart_does_not_backfill_stopped_seconds(trio):
    mid = trio["mid"]
    A = trio["clients"]["A"]
    recording.set_clock(mid, 3500.0)
    grant_all(trio)
    A.post("/api/recording/start")
    drive(mid, 2)  # segments 0,1
    A.post("/api/recording/stop")
    # Wall clock advances while stopped; those seconds must not be retro-processed.
    recording.advance_clock(mid, 50)
    A.post("/api/recording/start")
    drive(mid, 2)  # new run continues at segment 2,3 — no 50-second backfill
    A.post("/api/recording/stop")
    secs = [r["segment_second"] for r in db.q(
        "SELECT segment_second FROM recording_clips WHERE meeting_id=? ORDER BY segment_second", (mid,))]
    assert secs == [0, 1, 2, 3], secs
    rels = [r["rel_second"] for r in db.q(
        "SELECT rel_second FROM recording_clips WHERE meeting_id=? ORDER BY segment_second", (mid,))]
    assert rels == [0, 1, 2, 3]
    # The 50 stopped seconds produced neither clips nor consent-gap rows.
    assert db.q1("SELECT COUNT(*) AS c FROM recording_gaps WHERE meeting_id=?", (mid,))["c"] == 0


def test_withdrawal_same_second_blocks_that_second(trio):
    """Withdrawal and clip acceptance in the same second: that second is not accepted."""
    mid = trio["mid"]
    A, C = trio["clients"]["A"], trio["clients"]["C"]
    recording.set_clock(mid, 4000.0)
    grant_all(trio)
    A.post("/api/recording/start")
    # Withdraw before segment 0 ([4000,4001)) is finalized.
    C.post("/api/recording/consent", json={"granted": False})
    drive(mid, 1)
    assert db.q1("SELECT COUNT(*) AS c FROM recording_clips WHERE meeting_id=?", (mid,))["c"] == 0
    gap = db.q1("SELECT * FROM recording_gaps WHERE meeting_id=? AND segment_second=0", (mid,))
    assert gap is not None and gap["reason_code"] == "CONSENT_WITHDRAWN"


# ------------------------------------------------------------ joining != consent
def test_join_does_not_grant_consent_and_host_cannot_start(trio):
    mid = trio["mid"]
    A, B = trio["clients"]["A"], trio["clients"]["B"]
    recording.set_clock(mid, 5000.0)
    # Nobody consented yet: the host cannot start anything.
    r = A.post("/api/recording/start")
    assert r.status_code == 409 and "同意" in r.json()["detail"]
    # Only A consents; B/C keep attending but withhold consent -> gate stays shut.
    A.post("/api/recording/consent", json={"granted": True})
    A.post("/api/recording/start")
    drive(mid, 3)
    assert db.q1("SELECT COUNT(*) AS c FROM recording_clips WHERE meeting_id=?", (mid,))["c"] == 0
    assert db.q1("SELECT COUNT(*) AS c FROM recording_gaps WHERE meeting_id=?", (mid,))["c"] == 3
    snap = B.get("/api/recording").json()["data"]
    assert snap["gate"]["open"] is False
    assert snap["gate"]["reasons"][0]["code"] == "CONSENT_WITHDRAWN"


def test_nobody_can_grant_consent_for_another_member(trio):
    """Consent is keyed to the acting account: the host's own decision never
    writes a participant's consent row."""
    mid = trio["mid"]
    recording.set_clock(mid, 5100.0)
    recording.set_consent(mid, trio["ids"]["A"], True)
    assert recording.current_consent(mid, trio["ids"]["A"])["granted"] is True
    assert recording.current_consent(mid, trio["ids"]["B"])["granted"] is False
    assert recording.current_consent(mid, trio["ids"]["C"])["granted"] is False
    # There is no API parameter naming another user on the consent route at all.
    r = trio["clients"]["A"].post("/api/recording/consent", json={"granted": True, "userId": trio["ids"]["B"]})
    assert r.status_code == 200
    assert recording.current_consent(mid, trio["ids"]["B"])["granted"] is False


def test_reconnect_replays_server_side_consent(trio):
    mid = trio["mid"]
    B = trio["clients"]["B"]
    recording.set_clock(mid, 5200.0)
    B.post("/api/recording/consent", json={"granted": True})
    # Reconnect: brand-new client reusing the same session cookie.
    b2 = TestClient(B.app)
    b2.cookies = B.cookies
    snap = b2.get("/api/me").json()["data"]["recording"]
    mine = snap["consents"][trio["ids"]["B"]]
    assert mine["granted"] is True and mine["effectiveAt"] == 5200.0
    # Withdraw then reconnect again: the last decision is authoritative.
    B.post("/api/recording/consent", json={"granted": False})
    snap2 = b2.get("/api/me").json()["data"]["recording"]
    assert snap2["consents"][trio["ids"]["B"]]["granted"] is False


# --------------------------------------------------------- material provenance
def test_unknown_and_group_material_block_main_track(app_client):
    _, host = app_client
    code = host.post("/api/meetings", json={"title": "材料来源"}).json()["data"][
        "meeting"]["inviteCode"]
    cs = {}
    for name in ("B", "C"):
        c = TestClient(app_client[0])
        c.post("/api/join", json={"inviteCode": code, "name": name})
        uid_ = c.get("/api/me").json()["data"]["me"]["id"]
        host.post(f"/api/members/{uid_}/approve")
        cs[name] = c
    host.post("/api/decks/simulated")
    mid = host.get("/api/me").json()["data"]["meeting"]["id"]
    deck = host.get("/api/me").json()["data"]["share"]["deckId"]
    # D joins but stays in the waiting room, so D is NOT part of the global
    # all-admitted gate — yet D's joint content can still live in a group page.
    d = TestClient(app_client[0])
    d.post("/api/join", json={"inviteCode": code, "name": "D"})
    did = d.get("/api/me").json()["data"]["me"]["id"]

    recording.set_clock(mid, 6000.0)
    host.post("/api/recording/consent", json={"granted": True})
    for c in cs.values():
        c.post("/api/recording/consent", json={"granted": True})
    host.post("/api/recording/start")
    drive(mid, 2)

    # UNKNOWN provenance: "the host is sharing" never makes it host content.
    host.post(f"/api/recording/decks/{deck}/scope",
              json={"scope": "UNKNOWN", "note": "来源不明的外部页", "userIds": []})
    drive(mid, 2)
    codes = {r["reason_code"] for r in db.q(
        "SELECT reason_code FROM recording_gaps WHERE meeting_id=?", (mid,))}
    assert "MATERIAL_SOURCE_UNKNOWN" in codes

    # GROUP page carrying D's joint content; D never consented. The global gate
    # (admitted A/B/C only) is open, so the block must come from the material rule.
    host.post(f"/api/recording/decks/{deck}/scope",
              json={"scope": "GROUP", "note": "含 D 共同写作的页", "userIds": [did]})
    drive(mid, 2)
    gap = db.q1(
        "SELECT * FROM recording_gaps WHERE meeting_id=? AND reason_code='MATERIAL_SCOPE_GROUP'",
        (mid,))
    assert gap is not None and did in json.loads(gap["blocking_sources"])

    # Clearing the provenance issue reopens recording (past gap seconds stay gaps).
    before = db.q1("SELECT COUNT(*) AS c FROM recording_clips WHERE meeting_id=?", (mid,))["c"]
    host.post(f"/api/recording/decks/{deck}/scope",
              json={"scope": "MAIN_MEETING", "note": "", "userIds": []})
    drive(mid, 2)
    after = db.q1("SELECT COUNT(*) AS c FROM recording_clips WHERE meeting_id=?", (mid,))["c"]
    assert after == before + 2


def test_private_chat_never_enters_archive(trio):
    mid = trio["mid"]
    A, B = trio["clients"]["A"], trio["clients"]["B"]
    recording.set_clock(mid, 7000.0)
    grant_all(trio)
    A.post("/api/recording/start")
    r = B.post("/api/recording/utterance",
               json={"text": "私下吐槽主持人", "kind": "PRIVATE", "toUserId": trio["ids"]["A"]})
    assert r.status_code == 200 and r.json()["data"]["recorded"] is False
    pv = r.json()["data"]["marker"]
    drive(mid, 2)
    A.post("/api/recording/stop")
    assert pv not in file_text(mid)
    assert db.q1("SELECT * FROM recording_raw_sources WHERE marker=?", (pv,))["recorded"] == 0


def test_member_utterance_is_recorded_only_when_gate_open(trio):
    mid = trio["mid"]
    A, B, C = trio["clients"]["A"], trio["clients"]["B"], trio["clients"]["C"]
    recording.set_clock(mid, 7100.0)
    A.post("/api/recording/consent", json={"granted": True})
    B.post("/api/recording/consent", json={"granted": True})
    # C has not consented: gate shut.
    A.post("/api/recording/start")
    blocked = B.post("/api/recording/utterance", json={"text": "这句不会进文件"})
    assert blocked.status_code == 200
    drive(mid, 1)
    C.post("/api/recording/consent", json={"granted": True})
    ok = B.post("/api/recording/utterance", json={"text": "这句应当进文件"})
    drive(mid, 1)
    A.post("/api/recording/stop")
    blob = file_text(mid)
    assert ok.json()["data"]["marker"] in blob
    assert blocked.json()["data"]["marker"] not in blob


# --------------------------------------------------------- archive integrity
def test_archive_verification_and_no_pseudo_complete_download(trio):
    mid = trio["mid"]
    A = trio["clients"]["A"]
    recording.set_clock(mid, 8000.0)
    grant_all(trio)
    A.post("/api/recording/start")
    drive(mid, 4)
    A.post("/api/recording/stop")
    assert A.post("/api/recording/archive").status_code == 200
    rec = recording.get_recorder(mid)
    assert rec["state"] == "ARCHIVED" and rec["integrity_status"] == "OK"
    dl = A.get("/api/recording/download")
    assert dl.status_code == 200 and len(dl.content.splitlines()) == 4
    assert dl.headers["X-Archive-Sha256"] == rec["archive_sha256"]

    # Tamper with the actual file: verification must fail and block download.
    p = track_file(mid)
    p.write_text(p.read_text(encoding="utf-8") + '{"tampered":true}\n', encoding="utf-8")
    ok, detail = recording.verify_archive(mid)
    assert ok is False
    dl2 = A.get("/api/recording/download")
    assert dl2.status_code == 409 and "伪完整" in dl2.json()["detail"]


def test_end_meeting_host_archives_afterwards_participant_blocked(trio):
    mid = trio["mid"]
    A, B = trio["clients"]["A"], trio["clients"]["B"]
    recording.set_clock(mid, 8200.0)
    grant_all(trio)
    A.post("/api/recording/start")
    drive(mid, 3)
    A.post("/api/meeting/end")
    # Normal routes stay revoked for everyone...
    assert B.get("/api/me").status_code == 401
    assert A.post("/api/share", json={"page": 3}).status_code == 401
    # ...but the host can still finish the archive on the recording-only path.
    assert A.post("/api/recording/archive").status_code == 200
    rec = recording.get_recorder(mid)
    assert rec["integrity_status"] == "OK" and rec["clip_count"] == 3
    assert A.get("/api/recording/download").status_code == 200
    # Participant sessions were revoked: no archive access without a fresh grant.
    assert B.get("/api/recording/timeline").status_code == 401


# ------------------------------------------------------------- deletion requests
def test_deletion_request_rejected_keeps_archive(trio):
    mid = trio["mid"]
    A, C = trio["clients"]["A"], trio["clients"]["C"]
    recording.set_clock(mid, 9000.0)
    grant_all(trio)
    A.post("/api/recording/start")
    drive(mid, 3)
    A.post("/api/recording/stop")
    A.post("/api/recording/archive")
    req = C.post("/api/recording/deletion-requests", json={"reason": "我想撤下我的发言"}).json()["data"]
    r = A.post(f"/api/recording/deletion-requests/{req['id']}/decide",
               json={"approve": False, "note": "依据合规保留约定保留 30 天",
                     "retentionPolicy": "合规留存30天"})
    assert r.status_code == 200
    rec = recording.get_recorder(mid)
    assert rec["integrity_status"] == "OK" and rec["clip_count"] == 3
    item = [x for x in A.get("/api/recording/deletion-requests").json()["data"]
            if x["id"] == req["id"]][0]
    assert item["status"] == "REJECTED" and "30" in item["retentionPolicy"]
    assert "无法远程收回" in item["downloadedCopyNote"]
    assert A.get("/api/recording/download").status_code == 200


def test_deletion_approved_removes_whole_clips_without_claiming_split(app_client):
    """Partial removal needs clips that never contained the requesting source:
    a member admitted AFTER some seconds were already recorded."""
    _, host = app_client
    code = host.post("/api/meetings", json={"title": "晚入场删除"}).json()["data"][
        "meeting"]["inviteCode"]
    b = TestClient(app_client[0])
    b.post("/api/join", json={"inviteCode": code, "name": "B"})
    bid = b.get("/api/me").json()["data"]["me"]["id"]
    host.post(f"/api/members/{bid}/approve")
    host.post("/api/decks/simulated")
    mid = host.get("/api/me").json()["data"]["meeting"]["id"]
    recording.set_clock(mid, 9100.0)

    # Only A and B are admitted sources at the start.
    host.post("/api/recording/consent", json={"granted": True})
    b.post("/api/recording/consent", json={"granted": True})
    host.post("/api/recording/start")
    drive(mid, 3)  # clips 0..2 contain A+B only

    # C is admitted later and consents: gate reopens with three sources.
    c = TestClient(app_client[0])
    c.post("/api/join", json={"inviteCode": code, "name": "C"})
    cid = c.get("/api/me").json()["data"]["me"]["id"]
    host.post(f"/api/members/{cid}/approve")
    c.post("/api/recording/consent", json={"granted": True})
    drive(mid, 2)  # clips rel 3..4 contain A+B+C
    host.post("/api/recording/stop")
    host.post("/api/recording/archive")
    assert recording.get_recorder(mid)["clip_count"] == 5

    req = c.post("/api/recording/deletion-requests",
                 json={"reason": "删除我入场后的片段"}).json()["data"]
    res = host.post(f"/api/recording/deletion-requests/{req['id']}/decide",
                    json={"approve": True, "note": "", "retentionPolicy": ""}).json()["data"]
    assert res["removedClips"] == 2 and res["remainingClips"] == 3
    rec = recording.get_recorder(mid)
    assert rec["integrity_status"] == "DELETED_PARTIAL"
    blob = file_text(mid)
    assert len(blob.splitlines()) == 3
    c_marker = c.get("/api/me").json()["data"]["me"]["sourceMarker"]
    assert c_marker not in blob, "合成轨按整段移除，不声称可无损分离 C"
    # A/B's earlier clips survive.
    assert t_marker(host.get("/api/me").json()["data"]["me"]["sourceMarker"], 0) in blob
    # Removed seconds render as explicit gaps, never filled with someone else's words.
    gap_codes = {r["reason_code"] for r in db.q(
        "SELECT reason_code FROM recording_gaps WHERE meeting_id=?", (mid,))}
    assert "DELETED_BY_REQUEST" in gap_codes
    assert host.get("/api/recording/download").status_code == 200


def test_deletion_approved_removes_everything_when_all_clips_contain_member(trio):
    mid = trio["mid"]
    A, C = trio["clients"]["A"], trio["clients"]["C"]
    recording.set_clock(mid, 9200.0)
    grant_all(trio)
    A.post("/api/recording/start")
    drive(mid, 2)
    A.post("/api/recording/stop")
    req = C.post("/api/recording/deletion-requests", json={"reason": "全部去掉"}).json()["data"]
    A.post(f"/api/recording/deletion-requests/{req['id']}/decide",
           json={"approve": True, "note": "", "retentionPolicy": ""})
    rec = recording.get_recorder(mid)
    assert rec["integrity_status"] == "DELETED_ALL" and rec["archive_path"] is None
    assert not track_file(mid).exists()
    assert A.get("/api/recording/download").status_code == 409


# ------------------------------------------------------------- archive grants
def test_archive_grant_lifecycle_and_access_boundary(trio):
    mid = trio["mid"]
    A, B, C = trio["clients"]["A"], trio["clients"]["B"], trio["clients"]["C"]
    recording.set_clock(mid, 9300.0)
    grant_all(trio)
    A.post("/api/recording/start")
    drive(mid, 2)
    A.post("/api/recording/stop")
    A.post("/api/recording/archive")

    # Only the host can issue a fresh, scoped grant.
    assert B.post("/api/recording/grants",
                  json={"userId": trio["ids"]["C"]}).status_code == 403
    grant = A.post("/api/recording/grants",
                   json={"userId": trio["ids"]["B"], "note": "会后回看", "ttlSeconds": 3600}).json()["data"]
    token = grant["token"]
    # No token -> no archive access; leaving the meeting never auto-grants files.
    assert B.get("/api/archive/view").status_code == 403
    view = B.post("/api/archive/redeem", json={"token": token}).json()["data"]
    assert view["meetingId"] == mid and view["downloadAvailable"] is True
    assert B.get("/api/archive/view", headers={"X-Archive-Token": token}).status_code == 200
    assert B.get("/api/archive/download", headers={"X-Archive-Token": token}).status_code == 200
    # C has no grant and cannot use B's token beyond their own grant scope: the
    # token itself is bound to B; redeeming it from C's session still resolves to B.
    assert C.get("/api/archive/view", headers={"X-Archive-Token": "nope"}).status_code == 403

    # Revocation takes effect immediately.
    gid = [g for g in A.get("/api/recording/grants").json()["data"] if g["token"] == token][0]["id"]
    A.post(f"/api/recording/grants/{gid}/revoke")
    assert B.get("/api/archive/view", headers={"X-Archive-Token": token}).status_code == 403


def test_grant_requires_admitted_member(trio):
    mid = trio["mid"]
    A = trio["clients"]["A"]
    # A brand-new waiting member is not on the admitted list.
    waiter = TestClient(A.app)
    code = A.get("/api/me").json()["data"]["inviteCode"]
    waiter.post("/api/join", json={"inviteCode": code, "name": "旁观者"})
    wid = waiter.get("/api/me").json()["data"]["me"]["id"]
    r = A.post("/api/recording/grants", json={"userId": wid})
    assert r.status_code == 400 and "获准名单" in r.json()["detail"]


def test_grant_after_meeting_end_for_formerly_admitted_member(trio):
    """Ending marks participants REMOVED, but the host can still grant a member
    who WAS admitted — the post-meeting archive roster is based on admitted_at."""
    mid = trio["mid"]
    A, B = trio["clients"]["A"], trio["clients"]["B"]
    recording.set_clock(mid, 9500.0)
    grant_all(trio)
    A.post("/api/recording/start")
    drive(mid, 2)
    A.post("/api/meeting/end")
    # Participant session revoked; host still grants to B via the recording path.
    assert B.get("/api/me").status_code == 401
    r = A.post("/api/recording/grants", json={"userId": trio["ids"]["B"], "note": "会后"})
    assert r.status_code == 200
    token = r.json()["data"]["token"]
    view = B.post("/api/archive/redeem", json={"token": token})
    assert view.status_code == 200 and view.json()["data"]["meetingId"] == mid
    snap = A.get("/api/recording").json()["data"]
    assert snap["consents"][trio["ids"]["B"]]["admitted"] is True


# --------------------------------------------------------------------- snapshot
def test_snapshot_explains_recording_state_to_everyone(trio):
    mid = trio["mid"]
    A, B, C = trio["clients"]["A"], trio["clients"]["B"], trio["clients"]["C"]
    recording.set_clock(mid, 9400.0)
    grant_all(trio)
    A.post("/api/recording/start")
    drive(mid, 1)  # second 0 accepted with all three sources
    C.post("/api/recording/consent", json={"granted": False})  # explicit withdrawal
    snap = C.get("/api/recording").json()["data"]
    assert snap["mode"] == "COMPOSITE_MIXED"
    assert snap["recorder"]["state"] == "RUNNING"
    by_marker = {v["marker"]: v["granted"] for v in snap["consents"].values()}
    assert by_marker == {trio["markers"]["A"]: True, trio["markers"]["B"]: True,
                         trio["markers"]["C"]: False}
    assert snap["gate"]["open"] is False
    assert snap["recorder"]["recordedSeconds"] == 1
