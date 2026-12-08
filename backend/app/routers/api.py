"""HTTP API: cookie sessions, JSON state, raw page blobs, SSE live events."""
import json

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from .. import events, state, db, sim, recording
from ..state import Err
from ..state_helpers import now

COOKIE = "ms_session"
router = APIRouter(prefix="/api")


def ok(data=None):
    return {"ok": True, "data": data}


def run(fn, *args):
    try:
        return fn(*args)
    except Err as e:
        raise HTTPException(status_code=e.status, detail=e.message)


def auth(request: Request):
    sid = request.cookies.get(COOKIE)
    got = state.session_valid(sid) if sid else None
    if got is None:
        raise HTTPException(status_code=401, detail="会话无效：请重新加入，或该成员已被移出/会议已结束")
    return got


def set_cookie(resp: Response, sid: str):
    resp.set_cookie(COOKIE, sid, httponly=True, samesite="lax", max_age=12 * 3600, path="/")


def _deck(mid: str, deck_id: str, u, host_ok: bool = False):
    if u["status"] != "ADMITTED":
        raise HTTPException(status_code=403, detail="你仍在等待区，尚未获准入场")
    d = db.q1("SELECT * FROM decks WHERE id=? AND meeting_id=?", (deck_id, mid))
    if d is None:
        raise HTTPException(status_code=404, detail="资料套不存在")
    if d["status"] == "CANDIDATE" and not host_ok:
        raise HTTPException(status_code=403, detail="候选资料尚未正式切换，不可下载")
    return d


class CreateIn(BaseModel):
    title: str = Field(default="", max_length=120)


class JoinIn(BaseModel):
    inviteCode: str = Field(min_length=1, max_length=12)
    name: str = Field(default="", max_length=40)


class ShareIn(BaseModel):
    page: int
    x: float | None = None
    y: float | None = None


class TargetIn(BaseModel):
    userId: str


class AcceptIn(BaseModel):
    accept: bool


class ViewIn(BaseModel):
    deckId: str
    mode: str
    page: int | None = None


class FetchIn(BaseModel):
    deckId: str
    pages: list[int] = Field(default_factory=list)


class MarkerIn(BaseModel):
    deckId: str
    page: int
    note: str = ""


# ------------------------------------------------------------------ lifecycle
@router.post("/meetings")
def create(body: CreateIn):
    res = run(state.create_meeting, body.title)
    resp = JSONResponse(ok(res))
    set_cookie(resp, res["session"])
    return resp


@router.post("/join")
def join(body: JoinIn):
    res = run(state.join, body.inviteCode, body.name)
    resp = JSONResponse(ok(res))
    set_cookie(resp, res["session"])
    return resp


@router.get("/me")
def me(request: Request):
    s, u, m = auth(request)
    state.touch_user(u["id"])
    snap = run(state.snapshot, m["id"], u["id"])
    snap["me"] = {"id": u["id"], "name": u["name"], "role": u["role"], "status": u["status"],
                  "sourceMarker": u["source_marker"]}
    snap["inviteCode"] = m["invite_code"]
    return ok(snap)


@router.post("/members/{user_id}/approve")
def approve(user_id: str, request: Request):
    s, u, m = auth(request)
    if u["role"] != "HOST":
        raise HTTPException(403, "只有主持人可以批准入场")
    run(state.approve, m["id"], u["id"], user_id)
    return ok()


@router.post("/members/{user_id}/revoke")
def revoke(user_id: str, request: Request):
    s, u, m = auth(request)
    if u["role"] != "HOST":
        raise HTTPException(403, "只有主持人可以撤回/移出成员")
    run(state.revoke, m["id"], u["id"], user_id)
    return ok()


@router.post("/meeting/end")
def end_meeting(request: Request):
    s, u, m = auth(request)
    if u["role"] != "HOST":
        raise HTTPException(403, "只有主持人可以结束会议")
    run(state.end_meeting, m["id"], u["id"])
    return ok()


@router.post("/leave")
def leave(request: Request):
    s, u, m = auth(request)
    state.mark_sse_closed(u["id"]) if u["role"] == "HOST" else state.touch_user(u["id"], online=False)
    return ok({"left": True})


# ----------------------------------------------------------------- materials
@router.get("/decks/{deck_id}")
def deck_meta(deck_id: str, request: Request):
    s, u, m = auth(request)
    _deck(m["id"], deck_id, u, host_ok=u["role"] == "HOST")
    return ok(run(state.deck_meta, deck_id))


@router.get("/decks/{deck_id}/pages/{page}")
def page_blob(deck_id: str, page: int, request: Request):
    s, u, m = auth(request)
    _deck(m["id"], deck_id, u, host_ok=u["role"] == "HOST")
    content, meta = run(state.slide_blob, deck_id, page)
    return Response(content=content, media_type=meta["mime"], headers={
        "Cache-Control": "no-store", "X-Page-Sha": meta["sha"],
        "X-Page-Size": str(meta["size"]), "X-Deck-Id": deck_id,
    })


@router.post("/decks/simulated")
def simulated(request: Request):
    s, u, m = auth(request)
    if u["role"] != "HOST":
        raise HTTPException(403, "只有主持人可以导入资料")
    return ok(run(state.ensure_simulated_deck, m["id"]))


@router.post("/decks/upload")
async def upload(request: Request, file: UploadFile = File(...)):
    s, u, m = auth(request)
    if u["role"] != "HOST":
        raise HTTPException(403, "只有主持人可以导入资料")
    raw = await file.read()
    return ok(run(state.upload_deck, m["id"], u["id"], file.filename or "资料", raw))


class ActivateIn(BaseModel):
    deckId: str


@router.post("/decks/activate")
def activate(body: ActivateIn, request: Request):
    s, u, m = auth(request)
    if u["role"] != "HOST":
        raise HTTPException(403, "只有主持人可以切换资料")
    run(state.activate_deck, m["id"], u["id"], body.deckId)
    return ok()


@router.post("/decks/{deck_id}/discard")
def discard(deck_id: str, request: Request):
    s, u, m = auth(request)
    if u["role"] != "HOST":
        raise HTTPException(403, "只有主持人可以丢弃候选资料")
    run(state.discard_candidate, m["id"], u["id"], deck_id)
    return ok()


# ----------------------------------------------------------------- sharing
@router.post("/share")
def share(body: ShareIn, request: Request):
    s, u, m = auth(request)
    return ok(run(state.share, m["id"], u["id"], body.page, body.x, body.y))


@router.post("/share/pointer/clear")
def clear_pointer(request: Request):
    s, u, m = auth(request)
    run(state.clear_pointer, m["id"], u["id"])
    return ok()


# --------------------------------------------------------------- handover
@router.post("/control/request")
def control_request(body: TargetIn, request: Request):
    s, u, m = auth(request)
    return ok(run(state.request_handover, m["id"], u["id"], body.userId))


@router.post("/control/respond")
def control_respond(body: AcceptIn, request: Request):
    s, u, m = auth(request)
    return ok(run(state.respond_handover, m["id"], u["id"], body.accept))


@router.post("/control/cancel")
def control_cancel(request: Request):
    s, u, m = auth(request)
    run(state.cancel_handover, m["id"], u["id"])
    return ok()


@router.post("/control/return")
def control_return(request: Request):
    s, u, m = auth(request)
    run(state.hand_back_control, m["id"], u["id"])
    return ok()


# -------------------------------------------------------------- personal state
@router.post("/view")
def view(body: ViewIn, request: Request):
    s, u, m = auth(request)
    return ok(run(state.set_page, m["id"], u["id"], body.deckId, body.page, body.mode))


@router.post("/prep/fetch")
def prep_fetch(body: FetchIn, request: Request):
    s, u, m = auth(request)
    return ok(run(state.prep_fetch, m["id"], u["id"], body.deckId, body.pages))


@router.post("/prep/cancel")
def prep_cancel(body: FetchIn, request: Request):
    s, u, m = auth(request)
    return ok(run(state.prep_cancel, m["id"], u["id"], body.deckId))


@router.post("/markers")
def marker(body: MarkerIn, request: Request):
    s, u, m = auth(request)
    return ok(run(state.add_marker, m["id"], u["id"], body.deckId, body.page, body.note))


@router.get("/markers")
def markers(request: Request):
    s, u, m = auth(request)
    return ok(run(state.list_markers, m["id"], u["id"]))


# ----------------------------------------------------------------- simulation
@router.get("/transport/plan")
def transport_plan():
    return ok(sim.compare())


@router.get("/transport/pause-scenario")
def pause_scenario():
    return ok(sim.pause())


# ---------------------------------------------------------------- recording
class ConsentIn(BaseModel):
    granted: bool


class UtteranceIn(BaseModel):
    text: str = Field(min_length=1, max_length=300)
    kind: str = "UTTERANCE"
    toUserId: str | None = None


class DeletionIn(BaseModel):
    reason: str = Field(default="", max_length=300)


class DecideIn(BaseModel):
    approve: bool
    note: str = ""
    retentionPolicy: str = ""


class GrantIn(BaseModel):
    userId: str
    note: str = ""
    ttlSeconds: float | None = None


class ScopeIn(BaseModel):
    scope: str
    note: str = ""
    userIds: list[str] = Field(default_factory=list)


class RedeemIn(BaseModel):
    token: str = Field(min_length=8)


def auth_recording(request: Request):
    """Standard auth, plus a narrow post-meeting path for the HOST only.

    Ending a meeting revokes every normal session (share/material stay 401),
    but the host still has to verify and archive the recording afterwards. The
    host's own session row is kept alive and admitted only by recording routes.
    """
    got = state.session_valid(request.cookies.get(COOKIE))
    if got is not None:
        return got
    sid = request.cookies.get(COOKIE)
    if sid:
        s = db.q1("SELECT * FROM sessions WHERE id=? AND revoked=0", (sid,))
        if s is not None:
            u = db.q1("SELECT * FROM users WHERE id=?", (s["user_id"],))
            m = db.q1("SELECT * FROM meetings WHERE id=?", (s["meeting_id"],))
            if u is not None and m is not None and u["role"] == "HOST":
                return s, u, m
    raise HTTPException(status_code=401, detail="会话无效：请重新加入，或该成员已被移出/会议已结束")


@router.get("/recording")
def recording_state(request: Request):
    s, u, m = auth_recording(request)
    return ok(recording.snapshot_recording(m["id"], u["id"]))


@router.post("/recording/consent")
def recording_consent(body: ConsentIn, request: Request):
    s, u, m = auth(request)
    return ok(run(recording.set_consent, m["id"], u["id"], body.granted))


@router.post("/recording/start")
def recording_start(request: Request):
    s, u, m = auth(request)
    return ok(run(recording.start, m["id"], u["id"]))


@router.post("/recording/stop")
def recording_stop(request: Request):
    s, u, m = auth(request)
    return ok(run(recording.stop, m["id"], u["id"]))


@router.post("/recording/archive")
def recording_archive(request: Request):
    s, u, m = auth_recording(request)
    return ok(run(recording.archive, m["id"], u["id"]))


@router.get("/recording/timeline")
def recording_timeline(request: Request):
    s, u, m = auth_recording(request)
    return ok(run(recording.archive_view, m["id"]))


@router.get("/recording/download")
def recording_download(request: Request):
    s, u, m = auth_recording(request)
    path, sha = run(recording.download_archive, m["id"])
    with open(path, "rb") as f:
        content = f.read()
    return Response(
        content=content, media_type="application/x-ndjson",
        headers={
            "Content-Disposition": f'attachment; filename="recording-{m["id"]}.jsonl"',
            "X-Archive-Sha256": sha, "Cache-Control": "no-store",
        },
    )


@router.post("/recording/utterance")
def recording_utterance(body: UtteranceIn, request: Request):
    s, u, m = auth(request)
    kind = "PRIVATE" if body.kind == "PRIVATE" else "UTTERANCE"
    return ok(run(recording.add_utterance, m["id"], u["id"], body.text, kind, body.toUserId))


@router.post("/recording/deletion-requests")
def recording_deletion_request(body: DeletionIn, request: Request):
    s, u, m = auth(request)
    return ok(run(recording.request_deletion, m["id"], u["id"], body.reason))


@router.get("/recording/deletion-requests")
def recording_deletion_list(request: Request):
    s, u, m = auth_recording(request)
    return ok(run(recording.list_deletion_requests, m["id"], u["id"]))


@router.post("/recording/deletion-requests/{request_id}/decide")
def recording_deletion_decide(request_id: str, body: DecideIn, request: Request):
    s, u, m = auth_recording(request)
    return ok(run(recording.decide_deletion, m["id"], u["id"], request_id, body.approve,
                  body.note, body.retentionPolicy))


@router.post("/recording/grants")
def recording_grant_create(body: GrantIn, request: Request):
    s, u, m = auth_recording(request)
    return ok(run(recording.create_grant, m["id"], u["id"], body.userId, body.note,
                  body.ttlSeconds))


@router.get("/recording/grants")
def recording_grant_list(request: Request):
    s, u, m = auth_recording(request)
    return ok(run(recording.list_grants, m["id"], u["id"]))


@router.post("/recording/grants/{grant_id}/revoke")
def recording_grant_revoke(grant_id: str, request: Request):
    s, u, m = auth_recording(request)
    run(recording.revoke_grant, m["id"], u["id"], grant_id)
    return ok()


@router.post("/recording/decks/{deck_id}/scope")
def recording_deck_scope(deck_id: str, body: ScopeIn, request: Request):
    s, u, m = auth(request)
    return ok(run(recording.set_deck_scope, m["id"], u["id"], deck_id, body.scope, body.note,
                  body.userIds))


# ----------------------------- archive access via fresh, revocable grants
@router.post("/archive/redeem")
def archive_redeem(body: RedeemIn):
    return ok(run(recording.redeem_grant, body.token))


@router.get("/archive/view")
def archive_view(request: Request):
    g = run(recording.auth_grant_request, request)
    return ok(run(recording.archive_view, g["meeting_id"], g))


@router.get("/archive/download")
def archive_download(request: Request):
    g = run(recording.auth_grant_request, request)
    path, sha = run(recording.download_archive, g["meeting_id"])
    with open(path, "rb") as f:
        content = f.read()
    return Response(
        content=content, media_type="application/x-ndjson",
        headers={
            "Content-Disposition": f'attachment; filename="recording-{g["meeting_id"]}.jsonl"',
            "X-Archive-Sha256": sha, "Cache-Control": "no-store",
        },
    )


# ----------------------------------------------------------------------- SSE
@router.get("/events")
async def sse(request: Request):
    import asyncio

    s, u, m = auth(request)
    mid = m["id"]
    uid_ = u["id"]
    state.touch_user(uid_)
    sub = events.subscribe(mid)

    async def gen():
        try:
            snap = await asyncio.to_thread(state.snapshot, mid, uid_)
            yield "event: snapshot\ndata: " + json.dumps(
                {"type": "snapshot", "payload": snap, "id": 0}) + "\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    ev = await asyncio.wait_for(sub["queue"].get(), timeout=15)
                    yield "event: message\ndata: " + ev + "\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    await asyncio.to_thread(state.touch_user, uid_)
        finally:
            events.unsubscribe(mid, sub)
            await asyncio.to_thread(state.mark_sse_closed, uid_)

    return StreamingResponse(gen(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache", "X-Accel-Buffering": "no",
    })


@router.get("/health")
def health():
    return {"ok": True}


__all__ = ["router", "COOKIE", "now"]
