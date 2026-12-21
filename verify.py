#!/usr/bin/env python3
# DynamixAI vision verifier (Claude)
# Looks at a desktop + phone screenshot of each suspect site and judges the
# BUILD (not the brand). Writes the verdict back to the pipeline Sheet and
# stamps "Checked" so re-runs resume where they left off.
# Note: claude-haiku returns a "thinking" block first, so we scan the response
# for the first real TEXT block instead of assuming content[0].
# Run:  python3 verify.py

import os
import re
import sys
import json
import time
import base64

import requests
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
from playwright.sync_api import sync_playwright

# flush each line straight away so the Action log shows progress, not one dump
try:
    sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass

HERE = os.path.dirname(os.path.abspath(__file__))
CFG = {}
_cfg = os.path.join(HERE, "config.json")
if os.path.exists(_cfg):
    with open(_cfg) as f:
        CFG = json.load(f)


def setting(env_name, cfg_key, default=None):
    return os.environ.get(env_name) or CFG.get(cfg_key, default)


ANTHROPIC_KEY = setting("ANTHROPIC_KEY", "anthropic_key", "")
MODEL = setting("ANTHROPIC_MODEL", "anthropic_model", "claude-haiku-5-5")
SHEET_ID = setting("SHEET_ID", "sheet_id", "")
TAB = setting("SHEET_TAB", "tab_name", "To Contact")
# 0 = no cap, do all remaining in one run (resumable, so a timeout just means
# click again and it picks up the unchecked ones)
MAX_VERIFY = int(setting("MAX_VERIFY", "max_verify", 0))
SA_FILE = os.path.join(HERE, CFG.get("service_account_file", "service-account.json"))
SA_JSON = os.environ.get("GCP_SA_JSON", "")

AN_URL = "https://api.anthropic.com/v1/messages"
AN_HEADERS = {
    "x-api-key": ANTHROPIC_KEY,
    "anthropic-version": "2023-06-01",
    "content-type": "application/json",
}

# a real iPhone user-agent so sites that switch layout for phones actually do
MOBILE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
             "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 "
             "Mobile/15E148 Safari/604.1")

# lead types whose "dated" call came from text only and needs a real look.
# No site / Broken / Insecure are code-verified, so they are left alone.
SUSPECT = {"Rebuild", "Refresh", "Has site - review", "Dated (rebuild)",
           "Modern (low priority)", "Review", "Review (AI skipped)",
           "Check - maybe blocked"}
SKIP_STATUS = {"Sent", "Drafted", "Replied", "Won", "Dead"}


def sheet_service():
    scopes = ["https://www.googleapis.com/auth/spreadsheets"]
    if SA_JSON:
        creds = Credentials.from_service_account_info(json.loads(SA_JSON), scopes=scopes)
    else:
        creds = Credentials.from_service_account_file(SA_FILE, scopes=scopes)
    return build("sheets", "v4", credentials=creds)


def col_letter(n):
    s = ""
    while n > 0:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def write_status(svc, text):
    try:
        svc.spreadsheets().values().update(
            spreadsheetId=SHEET_ID, range="'Settings'!E2",
            valueInputOption="USER_ENTERED", body={"values": [[text]]}).execute()
    except Exception:
        pass


def parse_json(txt):
    txt = txt.strip()
    if txt.startswith("```"):
        txt = txt.strip("`")
        txt = re.sub(r"^json", "", txt).strip()
    try:
        return json.loads(txt)
    except Exception:
        m = re.search(r"\{.*\}", txt, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except Exception:
                return None
    return None


def first_text(data):
    # the response content is a list of blocks; haiku puts a "thinking" block
    # first, so return the text of the first block that actually has text.
    for block in data.get("content", []):
        if block.get("type") == "text" and block.get("text"):
            return block["text"]
    return None


def img_block(png_bytes):
    # wrap raw PNG bytes as an Anthropic image content block
    return {"type": "image",
            "source": {"type": "base64", "media_type": "image/png",
                       "data": base64.b64encode(png_bytes).decode()}}


def vision_judge(desk_png, mob_png):
    # send the screenshot(s) to Claude; return {dated, problem} or None.
    prompt = (
        "You are judging a local small-business website as a lead for a freelance "
        "web designer. The designer rebuilds sites that are technically OLD or that "
        "do not work well on phones. You are shown the site on a desktop screen and, "
        "usually, the same site on a narrow phone screen.\n\n"
        "Judge the BUILD, never the brand. IGNORE the owner's taste completely: the "
        "logo style, a cartoon or clip-art mascot, the colours, and the photos they "
        "chose are branding decisions, not faults. A site can have a goofy mascot and "
        "still be a clean modern build - that is NOT a lead.\n\n"
        "Look only at how the site is CONSTRUCTED:\n"
        "- Mobile: on the phone screen, does the layout adapt and stay readable, or "
        "is it a shrunk desktop page, cut off, side-scrolling, or tiny cramped text? "
        "Not working on a phone is the single strongest reason to call it a lead.\n"
        "- Build age: fixed-width desktop-only layout, table-based structure, "
        "bevelled or gradient buttons and bars, visitor counters, stretched or broken "
        "images, cramped spacing with no clear hierarchy - these mean an old build.\n"
        "- A site with real responsive behaviour, clean spacing and current layout "
        "conventions is a modern build and NOT a lead, however plain or busy it looks.\n\n"
        "When it is genuinely borderline, lean toward calling it a lead: a wrong keep "
        "only costs a quick glance, a wrong reject loses a customer.\n\n"
        'Reply with JSON only: {"dated": true or false, "problem": "if dated, one '
        'short plain sentence naming the build or mobile problem a customer would care '
        'about - lead with the phone problem when there is one; otherwise an empty '
        'string"}.'
    )

    content = [{"type": "text", "text": "Desktop screen:"}, img_block(desk_png)]
    if mob_png:
        content.append({"type": "text", "text": "Same site on a phone screen:"})
        content.append(img_block(mob_png))
    content.append({"type": "text", "text": prompt})

    body = {"model": MODEL, "max_tokens": 1024,
            "messages": [{"role": "user", "content": content}]}
    for attempt in range(4):
        try:
            r = requests.post(AN_URL, headers=AN_HEADERS, json=body, timeout=60)
        except Exception as e:
            print("    vision: request error:", str(e)[:140])
            time.sleep(3)
            continue
        if r.status_code == 200:
            try:
                data = r.json()
            except Exception as e:
                print("    vision: 200 but no JSON:", str(e)[:80])
                return None
            txt = first_text(data)
            if txt is None:
                print("    vision: 200 but no text block | body:", str(r.text)[:160])
                return None
            v = parse_json(txt)
            if v is None:
                print("    vision: 200 but could not parse JSON from:", txt[:200])
            return v
        if r.status_code in (429, 500, 503, 529):
            print("    vision: retryable", r.status_code, "(attempt %d)" % (attempt + 1))
            time.sleep(4 * (attempt + 1))
            continue
        print("    vision: error", r.status_code, "| body:", r.text[:220])
        return None
    print("    vision: no good response after 4 attempts")
    return None


def main():
    svc = sheet_service()
    res = svc.spreadsheets().values().get(
        spreadsheetId=SHEET_ID, range="'%s'!A1:R" % TAB).execute()
    values = res.get("values", [])
    if not values:
        print("empty sheet")
        return

    headers = values[0]
    idx = {h.strip(): i for i, h in enumerate(headers) if h}
    for need in ["Website", "Lead type", "Status", "Problem(s)", "Checked"]:
        if need not in idx:
            print("missing column:", need, "- run Set up / repair tabs first")
            return

    targets = []
    for i in range(1, len(values)):
        row = values[i]

        def cell(name):
            j = idx[name]
            return row[j].strip() if j < len(row) and row[j] else ""

        website = cell("Website")
        if (website and not cell("Checked")
                and cell("Lead type") in SUSPECT
                and cell("Status") not in SKIP_STATUS):
            targets.append((i + 1, website))

    if MAX_VERIFY > 0:
        print("to verify:", len(targets), "(capping at %d this run)" % MAX_VERIFY)
        targets = targets[:MAX_VERIFY]
    else:
        print("to verify:", len(targets), "(doing all remaining this run)")
    if not targets:
        write_status(svc, "verify: nothing left to check")
        return

    updates = []
    stamp = time.strftime("%Y-%m-%d", time.gmtime())
    done = 0
    with sync_playwright() as p:
        browser = p.chromium.launch()
        # desktop page
        dpage = browser.new_page(viewport={"width": 1280, "height": 900})
        dpage.set_default_timeout(15000)
        # separate phone context - real mobile viewport + user-agent
        mctx = browser.new_context(viewport={"width": 390, "height": 844},
                                   user_agent=MOBILE_UA, is_mobile=True)
        mpage = mctx.new_page()
        mpage.set_default_timeout(15000)

        for rownum, website in targets:

            def up(col_name, val):
                updates.append({
                    "range": "'%s'!%s%d" % (TAB, col_letter(idx[col_name] + 1), rownum),
                    "values": [[val]]})

            desk = None
            mob = None
            status = None

            print("site:", website)

            # desktop load + shot, and grab the HTTP status while we are here
            try:
                resp = dpage.goto(website, wait_until="domcontentloaded")
                status = resp.status if resp else None
                time.sleep(2)
                desk = dpage.screenshot(full_page=False)
            except Exception as e:
                print("    desktop shot failed:", str(e)[:100])

            print("    shot:", ("ok %d bytes" % len(desk)) if desk else "NONE",
                  "| http", status)

            # a 404 or server error is an objective Broken lead - no vision needed
            if status is not None and (status == 404 or status >= 500):
                up("Lead type", "Broken")
                up("Status", "Qualified")
                up("Problem(s)", "Site returns an error (HTTP %d) - broken or down" % status)
                up("Checked", stamp)
                done += 1
                print("    -> Broken (HTTP %d)" % status)
                continue

            # phone load + shot (best-effort; fine if it fails)
            if desk:
                try:
                    mpage.goto(website, wait_until="domcontentloaded")
                    time.sleep(1.5)
                    mob = mpage.screenshot(full_page=False)
                except Exception as e:
                    print("    phone shot failed:", str(e)[:100])

            verdict = vision_judge(desk, mob) if desk else None
            if verdict is None:
                # no screenshot or vision failed: leave unchecked so a re-run retries
                print("    -> skipped (no shot / vision)")
                continue

            if verdict.get("dated"):
                lt, st = "Dated (rebuild)", "Qualified"
                prob = verdict.get("problem") or "Old build - worth a rebuild"
            else:
                lt, st = "Modern", "Dead"
                prob = "Modern, mobile-friendly build - not a lead"

            up("Lead type", lt)
            up("Status", st)
            up("Problem(s)", prob)
            up("Checked", stamp)
            done += 1
            print("    ->", lt)
            time.sleep(0.5)

        browser.close()

    if updates:
        svc.spreadsheets().values().batchUpdate(
            spreadsheetId=SHEET_ID,
            body={"valueInputOption": "USER_ENTERED", "data": updates},
        ).execute()
    write_status(svc, "verify: checked %d (%s)" % (done, stamp))
    print("done, updated", done, "rows")


if __name__ == "__main__":
    main()
