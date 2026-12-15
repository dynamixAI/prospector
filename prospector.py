#!/usr/bin/env python3
# DynamixAI Prospector (Gemini version)
# Finds local businesses via Google Places, does a quick site check, then uses
# Gemini to judge the ones with a working site (chain vs local, dated vs modern,
# and the main problem). Writes the new leads as rows in the pipeline Google Sheet.
# Run:  python3 prospector.py "Richmond, VA" plumber
#       python3 prospector.py "Oregon, OH" bakery US

import sys
import os
import re
import json
import time
import hashlib

import requests
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build

# --- settings come from the environment first (GitHub Secrets), then
#     config.json next to the script (local Mac runs). same file works in both. ---
HERE = os.path.dirname(os.path.abspath(__file__))
CFG = {}
_cfg_path = os.path.join(HERE, "config.json")
if os.path.exists(_cfg_path):
    with open(_cfg_path) as f:
        CFG = json.load(f)


def setting(env_name, cfg_key, default=None):
    # an env var (GitHub) wins; else config.json (local); else the default
    return os.environ.get(env_name) or CFG.get(cfg_key, default)


PLACES_KEY = setting("PLACES_KEY", "places_api_key", "")
GEMINI_KEY = setting("GEMINI_KEY", "gemini_api_key", "")
MODEL_CLASSIFY = setting("GEMINI_MODEL_CLASSIFY", "gemini_model_classify", "gemini-3.5-flash-lite")
SHEET_ID = setting("SHEET_ID", "sheet_id", "")
TAB = setting("SHEET_TAB", "tab_name", "To Contact")   # new leads land here
MAX_AI_CALLS = int(setting("MAX_AI_CALLS", "max_ai_calls", 40))
AI_DELAY = float(setting("AI_DELAY", "ai_delay_seconds", 2))

# don't re-add a lead that's already anywhere in the pipeline
DEDUPE_TABS = ["To Contact", "Follow-up", "Done"]

# service account: full JSON in an env var (GitHub Secret) wins; else the file (local)
SA_FILE = os.path.join(HERE, CFG.get("service_account_file", "service-account.json"))
SA_JSON = os.environ.get("GCP_SA_JSON", "")

# columns in the sheet, in order - the script fills these
COLUMNS = ["Lead ID", "Business", "Trade", "City/State", "Lead type", "Website",
           "Phone", "Email", "Facebook", "Contact route", "Problem(s)", "Status",
           "Date contacted", "Follow-ups", "Next follow-up", "Next action", "Notes",
           "Checked"]

# the Places fields we ask for (keeps the call cheap)
FIELD_MASK = ",".join([
    "places.displayName",
    "places.formattedAddress",
    "places.websiteUri",
    "places.nationalPhoneNumber",
    "places.rating",
    "places.userRatingCount",
    "places.primaryType",
    "places.businessStatus",
    "nextPageToken",
])

# obvious national franchises - skipped in code so we don't waste an AI call on them.
# add your own in config.json under "chains" and they get merged in here.
CHAINS = [
    "michael & son", "mr. rooter", "mr rooter", "roto-rooter", "roto rooter",
    "benjamin franklin", "f.h. furr", "fh furr", "f h furr", "service experts",
    "woodfin", "aire serv", "one hour heating", "horizon services",
    "len the plumber", "zoom drain", "ars/rescue", "mr. handyman", "mr handyman",
    "home depot", "lowe's", "angi", "thumbtack",
]
CHAINS += [c.lower() for c in CFG.get("chains", [])]

# wording that marks a real challenge page. only trusted on a nearly-empty page
# (see fetch_site) - a normal site with a contact-form captcha is full of content
# and must NOT be flagged. "captcha"/"cloudflare" are deliberately left out.
BLOCK_SIGNS = ("just a moment", "verify you are human", "attention required",
               "enable javascript and cookies", "checking your browser",
               "access denied", "request blocked")

# look like a real browser so fewer sites bounce the checker as a bot
BROWSER_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"),
    "Accept": ("text/html,application/xhtml+xml,application/xml;q=0.9,"
               "image/avif,image/webp,*/*;q=0.8"),
    "Accept-Language": "en-US,en;q=0.9",
}

# emails we never want to capture (tracking, placeholders, image files)
EMAIL_JUNK = ("sentry", "wixpress", "example.", "yourname", "domain.com",
              ".png", ".jpg", ".gif", "@2x")

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")


def places_search(query, region):
    # Ask Google Places for up to 3 pages (about 60 results)
    url = "https://places.googleapis.com/v1/places:searchText"
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": PLACES_KEY,
        "X-Goog-FieldMask": FIELD_MASK,
    }
    results = []
    token = None
    for _ in range(3):
        body = {"textQuery": query, "regionCode": region}
        if token:
            body["pageToken"] = token
        r = requests.post(url, headers=headers, json=body, timeout=20)
        if r.status_code != 200:
            print("Places API error", r.status_code, r.text[:300])
            break
        data = r.json()
        results.extend(data.get("places", []))
        token = data.get("nextPageToken")
        if not token:
            break
        time.sleep(2)  # the page token needs a moment before it works
    return results


def find_email(html):
    # pull the first sensible email out of the page html
    for hit in EMAIL_RE.findall(html):
        low = hit.lower()
        if not any(j in low for j in EMAIL_JUNK):
            return hit
    return ""


def is_chain_name(name):
    low = name.lower()
    return any(c in low for c in CHAINS)


def lead_id(name, phone):
    # stable id from business + phone - same lead always gets the same id.
    # matches the Apps Script leadId() so both sides agree.
    key = (str(name) + "|" + str(phone)).lower()
    return "L" + hashlib.md5(key.encode("utf-8")).hexdigest()[:8]


def fetch_site(website):
    # returns (state, html, email, note)
    # state is one of: no-site, broken, blocked, insecure, loaded
    if not website:
        return ("no-site", "", "", "")

    try:
        r = requests.get(website, headers=BROWSER_HEADERS, timeout=12, allow_redirects=True)
    except Exception:
        # try the other scheme once before calling it broken
        if website.startswith("https://"):
            alt = website.replace("https://", "http://", 1)
        else:
            alt = website.replace("http://", "https://", 1)
        try:
            r = requests.get(alt, headers=BROWSER_HEADERS, timeout=12, allow_redirects=True)
        except Exception:
            return ("broken", "", "", "")

    html = r.text or ""
    low = html.lower()
    word_count = len(re.findall(r"\w+", low))

    # a hard 401/403 is a block
    if r.status_code in (401, 403):
        return ("blocked", "", "", "")
    if r.status_code >= 400:
        return ("broken", "", "", "status %d" % r.status_code)
    # a 200 is only a block if it's a near-empty challenge page with the wording.
    # a real site (hundreds of words) that merely mentions a captcha is NOT blocked.
    if word_count < 120 and any(s in low for s in BLOCK_SIGNS):
        return ("blocked", "", "", "")

    email = find_email(html)

    # did it bounce to a different domain?
    note = ""
    start_host = re.sub(r"^https?://(www\.)?", "", website).split("/")[0].lower()
    final_host = re.sub(r"^https?://(www\.)?", "", r.url).split("/")[0].lower()
    if start_host and final_host and start_host != final_host:
        note = "redirects to " + final_host

    if not r.url.lower().startswith("https://"):
        return ("insecure", html, email, note)

    return ("loaded", html, email, note)


def strip_tags(html):
    # rough text-only version of the page for Gemini (keeps the call small)
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", html)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()[:5000]


def gemini_judge(name, page_text):
    # ask Gemini: chain or local, dated or modern, and the main problem
    # returns a dict {is_chain, dated, problem} or None if the call failed
    url = ("https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent?key=%s"
           % (MODEL_CLASSIFY, GEMINI_KEY))
    prompt = (
        "You are vetting a local business website as a sales lead for a freelance "
        "web designer who rebuilds sites for small, independent businesses.\n"
        "Business name: %s\n"
        "Homepage text:\n%s\n\n"
        "Reply with JSON only, keys:\n"
        '  is_chain  - true if this is a national or regional franchise/chain, '
        "false if an independent local business\n"
        "  dated     - true if the website looks old-fashioned or not mobile-friendly, "
        "false if it looks modern and well kept\n"
        "  problem   - one short plain sentence naming the main website problem the "
        "owner would care about, or an empty string if the site is modern and fine"
        % (name, page_text)
    )
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"},
    }
    # retry on 503 (model busy) and 429 (rate limit) with a short backoff
    resp = None
    for attempt in range(3):
        try:
            r = requests.post(url, json=body, timeout=30)
        except Exception as e:
            print("    Gemini request failed:", str(e)[:120])
            time.sleep(4)
            continue
        if r.status_code == 200:
            resp = r
            break
        if r.status_code in (429, 503):
            time.sleep(5 * (attempt + 1))        # 5s, 10s, 15s
            continue
        print("    Gemini error", r.status_code, r.text[:160])
        return None
    if resp is None:
        print("    Gemini still busy after retries - parking this one")
        return None

    try:
        txt = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
        txt = txt.strip().strip("`")              # drop any stray code fences
        txt = re.sub(r"^json", "", txt).strip()
        return json.loads(txt)
    except Exception as e:
        print("    Gemini parse failed:", str(e)[:120])
        return None


def sheet_service():
    scopes = ["https://www.googleapis.com/auth/spreadsheets"]
    if SA_JSON:
        # GitHub: the whole service-account JSON comes in as a secret
        creds = Credentials.from_service_account_info(json.loads(SA_JSON), scopes=scopes)
    else:
        # local: read the service-account.json file next to the script
        creds = Credentials.from_service_account_file(SA_FILE, scopes=scopes)
    return build("sheets", "v4", credentials=creds)


def write_status(svc, text):
    # leave a one-line "last run" note the Sheet panel reads to show "Done"
    try:
        svc.spreadsheets().values().update(
            spreadsheetId=SHEET_ID,
            range="'Settings'!E2",
            valueInputOption="USER_ENTERED",
            body={"values": [[text]]},
        ).execute()
    except Exception:
        pass


def existing_keys(svc):
    # read current rows across all pipeline tabs so we don't add duplicates.
    # columns now: A Lead ID, B Business, ... G Phone
    keys = set()
    for tab in DEDUPE_TABS:
        try:
            res = svc.spreadsheets().values().get(
                spreadsheetId=SHEET_ID, range="'%s'!A2:G" % tab).execute()
        except Exception:
            continue  # tab may not exist yet - skip it
        for row in res.get("values", []):
            name = row[1].strip().lower() if len(row) > 1 else ""
            phone = row[6].strip() if len(row) > 6 else ""
            if name:
                keys.add((name, re.sub(r"\D", "", phone)))
    return keys


def grade(place, trade, area, ai_budget):
    # turn one Places result into a sheet row dict.
    # ai_budget is a one-item list holding how many Gemini calls we have left.
    name = place.get("displayName", {}).get("text", "").strip()
    website = place.get("websiteUri", "").strip()
    phone = place.get("nationalPhoneNumber", "").strip()
    rating = place.get("rating")
    reviews = place.get("userRatingCount")

    state, html, email, note = fetch_site(website)

    # defaults
    lead_type = "Review"
    problem = ""
    status = "New"

    if state == "no-site":
        lead_type, problem, status = "No site", "No website at all", "Qualified"
    elif state == "broken":
        lead_type, problem, status = "Broken", "Site won't load (error / won't connect)", "Qualified"
    elif state == "blocked":
        lead_type, problem, status = "Check - maybe blocked", "Site blocked the checker - look by hand", "New"
    elif state == "insecure":
        lead_type, problem, status = "Insecure", "No HTTPS (shows 'Not secure')", "Qualified"
    else:
        # working site - this is where Gemini earns its keep
        judged = None
        if GEMINI_KEY and ai_budget[0] > 0:
            judged = gemini_judge(name, strip_tags(html))
            ai_budget[0] -= 1
            time.sleep(AI_DELAY)
        if judged is None:
            # AI unavailable or out of budget - park for a manual look, lose nothing
            lead_type, problem, status = "Review (AI skipped)", "Loads ok - needs an eyeball", "New"
        elif judged.get("is_chain"):
            lead_type, problem, status = "Chain", "National/regional chain - skip", "Dead"
        elif judged.get("dated"):
            lead_type = "Dated (rebuild)"
            problem = judged.get("problem") or "Looks dated - worth a rebuild"
            status = "Qualified"
        else:
            lead_type, problem, status = "Modern (low priority)", "Site looks modern", "New"

    # rating / reviews / redirect note go in notes as context
    bits = []
    if rating:
        bits.append("%s/5" % rating)
    if reviews:
        bits.append("%d reviews" % reviews)
    if note:
        bits.append(note)
    notes = ", ".join(bits)

    if email:
        route = "Email"
    elif phone:
        route = "Phone"
    else:
        route = "Website"

    if status == "Qualified":
        nxt = "Draft + send" if email else "Contact (phone)"
    elif status == "Dead":
        nxt = ""
    else:
        nxt = "Review site"

    return {
        "Lead ID": lead_id(name, phone),
        "Business": name,
        "Trade": trade,
        "City/State": area,
        "Lead type": lead_type,
        "Website": website,
        "Phone": phone,
        "Email": email,
        "Facebook": "",
        "Contact route": route,
        "Problem(s)": problem,
        "Status": status,
        "Date contacted": "",
        "Follow-ups": 0,
        "Next follow-up": "",
        "Next action": nxt,
        "Notes": notes,
        "Checked": "",
    }


def main():
    if len(sys.argv) < 3:
        print('Usage: python3 prospector.py "City, ST" trade [COUNTRY]')
        print('Example: python3 prospector.py "Richmond, VA" plumber')
        return

    area = sys.argv[1]
    trade = sys.argv[2]
    region = sys.argv[3].upper() if len(sys.argv) > 3 else "US"
    query = "%s in %s" % (trade, area)

    print("Searching:", query, "(region", region + ")")
    places = places_search(query, region)
    print("Found", len(places), "businesses from Places")

    svc = sheet_service()
    seen = existing_keys(svc)

    ai_budget = [MAX_AI_CALLS]   # shared counter across all rows this run
    rows = []
    skipped_chains = 0

    for p in places:
        if p.get("businessStatus") == "CLOSED_PERMANENTLY":
            continue
        name = p.get("displayName", {}).get("text", "").strip()
        phone = p.get("nationalPhoneNumber", "").strip()
        key = (name.lower(), re.sub(r"\D", "", phone))
        if not name or key in seen:
            continue
        seen.add(key)

        # drop obvious chains in code - no AI call needed
        if is_chain_name(name):
            skipped_chains += 1
            print("  - skip chain:", name)
            continue

        row = grade(p, trade, area, ai_budget)
        # Gemini may still catch a chain the name-list missed - don't add those
        if row["Lead type"] == "Chain":
            skipped_chains += 1
            print("  - skip chain (AI):", name)
            continue

        rows.append([row[c] for c in COLUMNS])
        print("  +", name, "-", row["Lead type"])

    if not rows:
        print("Nothing new to add. (skipped %d chains)" % skipped_chains)
        stamp = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
        write_status(svc, "%s in %s: 0 new (%s)" % (trade, area, stamp))
        return

    svc.spreadsheets().values().append(
        spreadsheetId=SHEET_ID,
        range="'%s'!A1" % TAB,
        valueInputOption="USER_ENTERED",
        insertDataOption="INSERT_ROWS",
        body={"values": rows},
    ).execute()

    # quick tally of what was added
    tally = {}
    for r in rows:
        lt = r[COLUMNS.index("Lead type")]
        tally[lt] = tally.get(lt, 0) + 1
    print("\nAdded", len(rows), "new rows (skipped %d chains):" % skipped_chains)
    for k, v in sorted(tally.items()):
        print("  %-22s %d" % (k, v))
    print("AI calls used:", MAX_AI_CALLS - ai_budget[0])

    # tell the Sheet panel we're done
    stamp = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
    qualified = sum(1 for r in rows if r[COLUMNS.index("Status")] == "Qualified")
    write_status(svc, "%s in %s: %d added, %d qualified (%s)"
                 % (trade, area, len(rows), qualified, stamp))


if __name__ == "__main__":
    main()
