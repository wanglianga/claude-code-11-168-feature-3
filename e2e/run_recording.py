"""Browser E2E for recording consent + composite single-track + controlled replay.

Runs against a live server (default http://127.0.0.1:8000). It drives the real
UI for consent/gate/transcript/replay and uses the in-page fetch helper only
for deterministic timing and server-side cross-checks. Requires Playwright +
Chromium with the OS graphics libraries installed.
"""
import os
import re
import sys

from playwright.sync_api import sync_playwright

BASE = os.environ.get("E2E_BASE", "http://127.0.0.1:8000")
RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(("PASS " if cond else "FAIL ") + name + (("— " + str(detail)) if detail else ""))


def api(pg, method, path, body=None):
    js = """async ({method,path,body}) => {
      const init = {method, headers:{'Content-Type':'application/json'}, credentials:'same-origin'};
      if (body !== null && body !== undefined) init.body = JSON.stringify(body);
      const r = await fetch(path, init);
      let d=null; try{d=await r.json()}catch(e){}
      return {status:r.status, data:d};
    }"""
    res = pg.evaluate(js, {"method": method, "path": path, "body": body})
    if isinstance(res.get("data"), dict) and res["data"].get("ok") is True:
        res["data"] = res["data"].get("data")
    return res


def main():
    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage"])
        host_ctx = browser.new_context(viewport={"width": 1500, "height": 1000})
        part_ctx = browser.new_context(viewport={"width": 1500, "height": 1000})
        host, part = host_ctx.new_page(), part_ctx.new_page()

        host.goto(BASE)
        host.click(".tabs button:has-text('发起会议')")
        host.fill("input[placeholder='产品评审会']", "录制 E2E")
        host.click(".lobby-card button.primary")
        host.wait_for_selector(".app-header")
        code = re.search(r"邀请码\s*([A-Z0-9]+)", host.inner_text(".meeting-meta .sub")).group(1)
        host.click("button:has-text('导入模拟资料')")
        host.wait_for_selector(".stage-image")

        part.goto(BASE)
        part.fill("input[placeholder='例如 R1A2B3']", code)
        part.fill("input[placeholder='参会者姓名']", "小钱")
        part.click(".lobby-card button.primary")
        part.wait_for_function("() => document.body.innerText.includes('等待')")
        pid = api(part, "GET", "/api/me")["data"]["me"]["id"]
        host.click(f".member:has-text('小钱') button:has-text('批准入场')")
        part.wait_for_selector(".room-body")

        # 1. Joining is not consent: the participant panel shows a withheld state
        #    and the host cannot start.
        part.wait_for_selector(".recording-panel .consent-card.withheld")
        check("participant sees withheld consent after joining",
              "我同意录制" in part.inner_text(".recording-panel"))
        r = api(host, "POST", "/api/recording/start")
        check("host cannot start without any consent", r["status"] == 409, r["status"])

        # 2. Each account grants its OWN consent through the UI.
        host.click(".recording-panel button:has-text('我同意录制')")
        part.click(".recording-panel button:has-text('我同意录制')")
        host.wait_for_selector(".consent-card.granted")
        part.wait_for_selector(".consent-card.granted")
        check("both members show granted consent",
              host.locator(".consent-list li.withheld").count() == 0)

        # 3. Host starts; gate opens and per-second clips appear in the transcript.
        host.click(".rec-host-actions button:has-text('开始记录')")
        host.wait_for_selector(".rec-state.state-running")
        host.wait_for_selector(".clip-row", timeout=8000)
        check("recording running and at least one clip rendered",
              host.locator(".clip-row").count() >= 1)
        check("gate badge shows open", "开放" in host.inner_text(".gate-card"))

        # 4. Participant withdraws: the whole composite track pauses with a reason.
        part.click(".recording-panel button:has-text('撤回我的同意')")
        host.wait_for_selector(".gate-card.closed", timeout=8000)
        check("gate closes on withdrawal with explained reason",
              "暂停" in host.inner_text(".gate-card") and
              host.locator(".gap-row").count() >= 1)
        host.wait_for_timeout(1500)

        # 5. Re-consent resumes; past gap seconds stay gaps (no backfill).
        part.click(".recording-panel button:has-text('我同意录制')")
        host.wait_for_selector(".gate-card.open", timeout=8000)
        check("gate reopens after re-consent", "开放" in host.inner_text(".gate-card"))

        # 6. A private chat never enters the track.
        priv_marker = api(part, "POST", "/api/recording/utterance",
                          {"text": "E2E私聊SECRET", "kind": "PRIVATE", "toUserId": None})["data"]["marker"]
        host.wait_for_timeout(1500)
        host.click(".rec-host-actions button:has-text('停止记录')")
        host.wait_for_selector("button:has-text('归档并校验完整性')")

        # 7. Host archives; integrity passes and replay shows real clips + gap cards.
        host.click("button:has-text('归档并校验完整性')")
        host.wait_for_selector("button:has-text('受控回放')")
        arch = api(host, "GET", "/api/recording")["data"]["recorder"]
        check("archive integrity OK", arch["integrityStatus"] == "OK", arch["integrityStatus"])
        host.click("button:has-text('受控回放')")
        host.wait_for_selector(".replay-screen")
        check("replay renders recorded clips", host.locator(".tl-cell.clip").count() >= 1)
        check("replay renders explicit gap cells", host.locator(".tl-cell.gap").count() >= 1)
        check("private chat marker absent from replay text", priv_marker not in host.inner_text(".replay-screen"))
        host.click(".replay-header button:has-text('返回')")
        host.wait_for_selector(".app-header")

        # 8. Host issues a fresh grant; participant redeems it from the lobby tab.
        token = api(host, "POST", "/api/recording/grants",
                    {"userId": pid, "note": "会后回看", "ttlSeconds": 3600})["data"]["token"]
        outsider = browser.new_context().new_page()
        outsider.goto(BASE)
        outsider.click(".tabs button:has-text('归档回放')")
        outsider.fill("input[placeholder='主持人单独分享的一次性授权码']", token)
        outsider.click(".lobby-card button.primary")
        outsider.wait_for_selector(".replay-screen", timeout=10000)
        check("granted outsider opens controlled replay with token",
              outsider.locator(".tl-cell.clip").count() >= 1 and
              outsider.locator(".tl-cell.gap").count() >= 1)
        # No token, no access.
        noauth = browser.new_context().new_page()
        check("archive view without token is refused",
              api(noauth, "GET", "/api/archive/view")["status"] == 403)

        browser.close()

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n{passed}/{len(RESULTS)} checks passed")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
