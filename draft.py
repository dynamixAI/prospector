#!/usr/bin/env python3
# DynamixAI drafter (Claude)
# For each Qualified lead that has an email, Claude writes the cold outreach
# email in Pius's style, logs it to the Messages tab, and flips the row to
# Drafted. A separate "Push to Gmail" step turns these into Gmail drafts.
# Run:  python3 draft.py

import os
import re
import json
import time

import requests
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build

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
MSG_TAB = "Messages"
MAX_DRAFT = int(setting("MAX_DRAFT", "max_draft", 20))
SIGN_OFF = setting("SIGN_OFF", "sign_off", "Pius")
SA_FILE = os.path.join(HERE, CFG.get("service_account_file", "service-account.json"))
SA_JSON = os.environ.get("GCP_SA_JSON", "")

LINK = "dynamixai.co.uk/us/"
AN_URL = "https://api.anthropic.com/v1/messages"
AN_HEADERS = {
    "x-api-key": ANTHROPIC_KEY,
    "anthropic-version": "2023-06-01",
    "content-type": "application/json",
}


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
    # Claude normally returns clean JSON; this is just a safety net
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


def claude(messages, max_tokens):
    # call Claude; retry on the transient/overload codes; return text or None
    body = {"model": MODEL, "max_tokens": max_tokens, "messages": messages}
    for attempt in range(4):
        try:
            r = requests.post(AN_URL, headers=AN_HEADERS, json=body, timeout=60)
        except Exception:
            time.sleep(3)
            continue
        if r.status_code == 200:
            try:
                return first_text(r.json())
            except Exception:
                return None
        if r.status_code in (429, 500, 503, 529):
            time.sleep(4 * (attempt + 1))
            continue
        print("    Anthropic error", r.status_code, r.text[:160])
        return None
    return None


def draft_email(info):
    prompt = (
        "You are writing a short cold outreach email as %s from DynamixAI, a freelance web "
        "designer, to a small local business, to win a website job.\n\n"
        "STYLE - follow exactly:\n"
        "- Open warm and conversational with ONE specific, genuine observation about THIS "
        "business, using the details given. Never a blunt 'your website is broken' opener, "
        "never a scene-setup like 'It's 9pm Sunday', never robotic.\n"
        "- Then name the specific website problem plainly, not overblown.\n"
        "- Then offer a FREE mockup, no commitment, and NO price. Never mention a price. "
        "Never name competitors.\n"
        "- Close with a soft question like 'Want me to put one together?'\n"
        "- Sign off exactly on their own lines:\n"
        "  Best,\n  %s\n  DynamixAI - %s\n"
        "- About 120-160 words, warm, human, professional. UK spelling is fine.\n"
        "- If the notes give an owner's first name, greet them by it ('Hi Richard,'); "
        "otherwise 'Hi there,'.\n"
        "- Match tone to the problem: a broken or down site = light, helpful urgency; "
        "a dated or no-website case = calm, no rush.\n\n"
        "Business: %s\nTrade: %s\nCity/State: %s\nLead type: %s\n"
        "The website problem: %s\nWebsite: %s\nNotes (may include owner name): %s\n\n"
        'Reply with JSON only, no preamble: {"subject": "short lower-key subject line", '
        '"body": "the full email"}.'
        % (SIGN_OFF, SIGN_OFF, LINK,
           info["business"], info["trade"], info["area"], info["lead_type"],
           info["problem"], info["website"], info["notes"])
    )
    # 1500 so the thinking block never crowds out the JSON answer
    txt = claude([{"role": "user", "content": prompt}], 1500)
    return parse_json(txt) if txt else None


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
    for need in ["Lead ID", "Business", "Email", "Lead type", "Status",
                 "Problem(s)", "Next action", "Notes", "Checked"]:
        if need not in idx:
            print("missing column:", need)
            return

    def cell(row, name):
        j = idx[name]
        return row[j].strip() if j < len(row) and row[j] else ""

    # only draft leads we can stand behind:
    #  - code-verified problems (No site / Broken / Insecure), or
    #  - a Dated (rebuild) the vision pass has actually looked at (Checked set).
    CODE_VERIFIED = {"No site", "Broken", "Insecure"}
    targets = []
    for i in range(1, len(values)):
        row = values[i]
        if not (cell(row, "Status") == "Qualified"
                and cell(row, "Email") and "@" in cell(row, "Email")):
            continue
        lt = cell(row, "Lead type")
        verified = lt in CODE_VERIFIED or (lt == "Dated (rebuild)" and cell(row, "Checked"))
        if verified:
            targets.append((i + 1, row))

    print("to draft:", len(targets), "(capping at %d)" % MAX_DRAFT)
    targets = targets[:MAX_DRAFT]
    if not targets:
        write_status(svc, "draft: nothing to draft")
        return

    msg_rows = []
    row_updates = []
    done = 0
    for rownum, row in targets:
        info = {
            "lead_id": cell(row, "Lead ID"),
            "business": cell(row, "Business"),
            "trade": cell(row, "Trade") if "Trade" in idx else "",
            "area": cell(row, "City/State") if "City/State" in idx else "",
            "lead_type": cell(row, "Lead type"),
            "problem": cell(row, "Problem(s)"),
            "website": cell(row, "Website") if "Website" in idx else "",
            "notes": cell(row, "Notes"),
            "email": cell(row, "Email"),
        }
        d = draft_email(info)
        if not d or not d.get("body"):
            print(" ", info["business"], "- draft skipped")
            continue
        subject = (d.get("subject") or "").strip() or ("A quick idea for " + info["business"])
        bodytext = d["body"].strip()

        msg_rows.append([info["lead_id"], info["business"], "First", subject, bodytext, ""])

        def up(col_name, val):
            row_updates.append({"range": "'%s'!%s%d" % (TAB, col_letter(idx[col_name] + 1), rownum),
                                "values": [[val]]})
        up("Status", "Drafted")
        up("Next action", "Review draft + send")
        done += 1
        print("  +", info["business"], "- drafted")
        time.sleep(0.5)

    if msg_rows:
        svc.spreadsheets().values().append(
            spreadsheetId=SHEET_ID, range="'%s'!A1" % MSG_TAB,
            valueInputOption="USER_ENTERED", insertDataOption="INSERT_ROWS",
            body={"values": msg_rows}).execute()
    if row_updates:
        svc.spreadsheets().values().batchUpdate(
            spreadsheetId=SHEET_ID,
            body={"valueInputOption": "USER_ENTERED", "data": row_updates}).execute()

    stamp = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
    write_status(svc, "draft: wrote %d email(s) to Messages (%s)" % (done, stamp))
    print("done, drafted", done)


if __name__ == "__main__":
    main()
