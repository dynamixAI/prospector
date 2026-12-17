#!/usr/bin/env python3
# DynamixAI vision verifier (Claude)
# Re-checks leads that have a working site by actually LOOKING at a screenshot
# (Claude vision), so "dated" stops being a text-only guess. Updates the row in
# the pipeline Sheet and stamps "Checked" so re-runs resume where they left off.
# Run:  python3 verify.py

import os
import re
import json
import time
import base64

import requests
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
from playwright.sync_api import sync_playwright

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
MAX_VERIFY = int(setting("MAX_VERIFY", "max_verify", 30))
SA_FILE = os.path.join(HERE, CFG.get("service_account_file", "service-account.json"))
SA_JSON = os.environ.get("GCP_SA_JSON", "")

AN_URL = "https://api.anthropic.com/v1/messages"
AN_HEADERS = {
    "x-api-key": ANTHROPIC_KEY,
    "anthropic-version": "2023-06-01",
    "content-type": "application/json",
}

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


def vision_judge(png_bytes):
    # send the screenshot to Claude; return {dated, problem} or None
    prompt = (
        "You are looking at a screenshot of a local small-business website, judging it "
        "as a lead for a freelance web designer who only rebuilds GENUINELY outdated sites.\n"
        "Be strict - most sites are FINE. Judge the STRUCTURE, not the taste: a clean nav, "
        "photos, readable type and a normal modern layout means NOT dated, even if the site is "
        "simple, busy, or uses a bold, rustic or heavily textured background. A busy or themed "
        "design is still modern when it is built like a current site (Wix/Squarespace-style, "
        "responsive, with real photos).\n"
        "Only call it dated if the underlying build is clearly old: tiny fixed-width centred "
        "layout, table-based, clip-art, Flash, broken images, or plainly not mobile-friendly.\n"
        'Reply with JSON only: {"dated": true or false, "problem": "one short plain sentence '
        'on the main website problem if dated, otherwise an empty string"}.'
    )
    content = [
        {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                     "data": base64.b64encode(png_bytes).decode()}},
        {"type": "text", "text": prompt},
    ]
    body = {"model": MODEL, "max_tokens": 300, "messages": [{"role": "user", "content": content}]}
    for attempt in range(4):
        try:
            r = requests.post(AN_URL, headers=AN_HEADERS, json=body, timeout=60)
        except Exception:
            time.sleep(3)
            continue
        if r.status_code == 200:
            try:
                return parse_json(r.json()["content"][0]["text"])
            except Exception:
                return None
        if r.status_code in (429, 500, 503, 529):
            time.sleep(4 * (attempt + 1))
            continue
        print("    Anthropic error", r.status_code, r.text[:160])
        return None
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

    print("to verify:", len(targets), "(capping at %d this run)" % MAX_VERIFY)
    targets = targets[:MAX_VERIFY]
    if not targets:
        write_status(svc, "verify: nothing left to check")
        return

    updates = []
    stamp = time.strftime("%Y-%m-%d", time.gmtime())
    done = 0
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.set_default_timeout(15000)
        for rownum, website in targets:
            png = None
            try:
                page.goto(website, wait_until="domcontentloaded")
                time.sleep(2)
                png = page.screenshot(full_page=False)
            except Exception as e:
                print(" ", website, "- screenshot failed:", str(e)[:80])
            verdict = vision_judge(png) if png else None
            if verdict is None:
                print(" ", website, "- skipped (no screenshot / vision)")
                continue
            if verdict.get("dated"):
                lt, st = "Dated (rebuild)", "Qualified"
                prob = verdict.get("problem") or "Looks dated - worth a rebuild"
            else:
                lt, st = "Modern", "Dead"
                prob = "Site looks modern - not a lead"

            def up(col_name, val):
                updates.append({"range": "'%s'!%s%d" % (TAB, col_letter(idx[col_name] + 1), rownum),
                                "values": [[val]]})
            up("Lead type", lt)
            up("Status", st)
            up("Problem(s)", prob)
            up("Checked", stamp)
            done += 1
            print("  +", website, "->", lt)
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
