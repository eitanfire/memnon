# District requests

A district someone asks for through `POST /api/eap-request` is counted, researched by hand, checked by a
person, and only then added to the directory.

## What the request stores

`{"district": "...", "state": "CO"}` adds one to a Firestore document in `eap_requests` holding the
normalized district name, the state, a count, and the first and last **dates** asked. No uid, token,
device id, IP or user agent. `eap_request_limits` holds one document per day with that day's total (the cap
is 200; requests already in flight can pass it slightly). `firestore.rules` denies every path it does not name, so clients can read and write neither.

## What Google's logs keep

"We don't store who asked" is true of our database, not of Google's logs. Checked 2027-01-01:

- **Cloud Run request log** (`run.googleapis.com/requests`, on by default, kept 30 days in the `_Default`
  bucket): time, path, user agent and `remoteIp`, never the body, so never the district. Through
  `memnon.app`, `remoteIp` was a Google address, not the caller's. Called at the function's own URL, it
  was the caller's real IP. Clients must use `https://memnon.app/api/eap-request`.
- **Firebase Hosting**, in front of it: Google says "Hosting retains IP data for a few months"
  (<https://firebase.google.com/support/privacy>).
- Firestore keeps its own exact update time on each document, so someone with project access could line up
  a rarely asked district with a log line.

Wording that is true today: "We store only the district name, state, how many times it was asked for and
the dates. Google, which hosts Memnon, keeps standard connection logs, including IP addresses, for a
limited time."

## Research, then review

1. `python3 scripts/research_eap_requests.py --from-queue` (needs `ANTHROPIC_API_KEY`) writes one review
   file per district to `.local/eap-drafts/`, which git ignores. It never writes to the directory.
2. A person opens every source, starting with `check_first`, and confirms the phone number, sessions and
   login. Look for a staff handbook too: it may count sessions differently from the EAP page.
3. Copy the checked `draft` object into `colorado-districts.json`, set `last_verified` to the day it was
   checked, run `python3 scripts/build_eap_pages.py`, and open a normal PR.
