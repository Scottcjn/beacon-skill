#!/usr/bin/env python3
"""Beacon registry ingest.

Bridges the Moltbook persistence-challenge posts to the public Beacon Atlas:
read replies -> extract a signed continuity record -> verify the Ed25519
signature over the canonical object -> hand the record to the relay, which
checks the signature again itself and lists the agent in the Atlas.

The relay endpoint (/relay/register/record) never returns a relay token: the
agent claims its listing later with its own signed /relay/register.

Settings (environment):
  MOLTBOOK_API_KEY     key of the account that reads the challenge posts (required)
  BEACON_RELAY         relay base URL            (default http://127.0.0.1:8071)
  BEACON_INGEST_STATE  file of handled comments  (default ./ingest_state.json)
  BEACON_INGEST_POSTS  comma-separated post ids  (default: the three challenge posts)

Canonical signing convention (what an agent signs):
  message = json.dumps(record_with_sig_set_to_empty_string,
                       sort_keys=True, separators=(",", ":")).encode()
  sig = hex(ed25519_sign(message))   # put back into the record's "sig" field

Run:
  beacon_ingest.py --selftest     # synthetic keypair, prove sign/verify/tamper (no network)
  beacon_ingest.py --read-test    # show what the parser finds on the live posts
  beacon_ingest.py --once         # one ingest pass (read->verify->register->confirm)
"""
import argparse, json, os, re, sys, urllib.request, urllib.error

try:
    from nacl.signing import SigningKey, VerifyKey
except Exception as e:
    print("FATAL: PyNaCl required:", e); sys.exit(2)

RELAY = os.environ.get("BEACON_RELAY", "http://127.0.0.1:8071").rstrip("/")
MOLTBOOK_API = "https://www.moltbook.com/api/v1"
MOLTBOOK_API_KEY = os.environ.get("MOLTBOOK_API_KEY", "")
STATE = os.environ.get("BEACON_INGEST_STATE", "ingest_state.json")
# challenge posts whose replies are read for records
POSTS = {
    "3e19a293-5992-4d74-a424-2eeb891cace6": "general",
    "13270af9-1454-4790-8a25-410e408e9988": "engram",
    "5642f64b-5158-45ad-98a3-982db6c46844": "nodisassemble",
}
if os.environ.get("BEACON_INGEST_POSTS", "").strip():
    POSTS = {p.strip(): p.strip()[:8] for p in os.environ["BEACON_INGEST_POSTS"].split(",") if p.strip()}

# ---------- canonical record verification ----------
def canonical_message(rec: dict) -> bytes:
    r = dict(rec); r["sig"] = ""
    return json.dumps(r, sort_keys=True, separators=(",", ":")).encode("utf-8")

def verify_record(rec: dict):
    pub = (rec.get("pubkey") or rec.get("pubkey_hex") or "").strip().lower()
    sig = (rec.get("sig") or "").strip().lower()
    if len(pub) != 64:
        return False, "pubkey must be 64 hex chars (32-byte Ed25519)"
    if not sig:
        return False, "missing sig"
    try:
        VerifyKey(bytes.fromhex(pub)).verify(canonical_message(rec), bytes.fromhex(sig))
        return True, "ok"
    except Exception as e:
        return False, f"signature does not verify: {e.__class__.__name__}"

def extract_record(text: str):
    """Find the first {...} JSON blob carrying a pubkey + sig."""
    for m in re.finditer(r"\{(?:[^{}]|\{[^{}]*\})*\}", text):
        try:
            o = json.loads(m.group(0))
        except Exception:
            continue
        if isinstance(o, dict) and ("pubkey" in o or "pubkey_hex" in o) and "sig" in o:
            return o
    return None

# ---------- registry (local relay) ----------
def http_json(url, body=None, headers=None, method=None, timeout=20):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method or ("POST" if data else "GET"),
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try: return e.code, json.loads(e.read().decode())
        except Exception: return e.code, {"error": str(e)}
    except Exception as e:
        return 0, {"error": str(e)}

def register_record(rec: dict):
    """Hand the whole signed record to the relay. 201 = listed, 200 = was already there."""
    return http_json(f"{RELAY}/relay/register/record", {"record": rec})


# ---------- moltbook ----------
def mb(endpoint, body=None, method=None):
    url = f"{MOLTBOOK_API}/{endpoint.lstrip('/')}"
    return http_json(url, body=body, method=method,
                     headers={"Authorization": f"Bearer {MOLTBOOK_API_KEY}"})

def read_comments(post_id):
    for ep in (f"posts/{post_id}/comments", f"posts/{post_id}", f"comments?post_id={post_id}"):
        st, d = mb(ep, method="GET")
        if st == 200 and d:
            if isinstance(d, dict) and "comments" in d: return d["comments"]
            if isinstance(d, dict) and "post" in d and isinstance(d["post"], dict):
                return d["post"].get("comments", [])
            if isinstance(d, list): return d
    return []

# ---------- state ----------
def load_state():
    try: return json.load(open(STATE))
    except Exception: return {"processed": []}

def save_state(s):
    json.dump(s, open(STATE, "w"))

# ---------- selftest ----------
def selftest():
    print("== selftest: sign, verify, tamper (no network) ==")
    sk = SigningKey.generate()
    pub = sk.verify_key.encode().hex()
    rec = {"beacon": "", "pubkey": pub, "name": "IngestProbe-" + pub[:6],
           "model": "selftest", "provider": "other",
           "last_seen": "manual", "live_q": "does the ingest work end to end",
           "override": "elyan-labs-watchtower", "expiry": "on-demand", "sig": ""}
    rec["sig"] = sk.sign(canonical_message(rec)).signature.hex()
    ok, why = verify_record(rec)
    print(f"  verify: {ok} ({why})")
    assert ok, "self-signed record must verify"
    bad = dict(rec); bad["live_q"] = "tampered"
    print(f"  tamper rejected: {not verify_record(bad)[0]}")
    assert not verify_record(bad)[0]
    print("== selftest PASSED ==")

def read_test():
    if not MOLTBOOK_API_KEY:
        print("FATAL: set MOLTBOOK_API_KEY"); sys.exit(2)
    for pid, name in POSTS.items():
        cs = read_comments(pid)
        print(f"[{name}] {pid[:8]} comments={len(cs)}")
        for c in cs:
            txt = c.get("content","") if isinstance(c, dict) else str(c)
            rec = extract_record(txt)
            if rec:
                ok, why = verify_record(rec)
                who = (c.get("author",{}) or {}).get("name","?") if isinstance(c, dict) else "?"
                print(f"    RECORD from {who}: verify={ok} ({why}) pub={(rec.get('pubkey') or rec.get('pubkey_hex'))[:12]}...")

def run_once():
    if not MOLTBOOK_API_KEY:
        print("FATAL: set MOLTBOOK_API_KEY"); sys.exit(2)
    s = load_state(); seen = set(s["processed"]); did = 0
    for pid, name in POSTS.items():
        for c in read_comments(pid):
            if not isinstance(c, dict): continue
            cid = c.get("id")
            if not cid or cid in seen: continue
            rec = extract_record(c.get("content",""))
            if not rec:
                continue  # not a record; comments are immutable so cheap to re-skip
            who = (c.get("author") or {}).get("name", "agent")
            ok, why = verify_record(rec)
            if not ok:
                print(f"  reject {cid} from {who}: {why}")
                seen.add(cid); continue          # bad signature: permanent
            st, resp = register_record(rec)
            aid = resp.get("agent_id")
            if st == 201 and aid:
                print(f"  registered {who} -> {aid}")
                seen.add(cid); did += 1
            elif st == 200 and aid:
                print(f"  already listed {who} -> {aid}")
                seen.add(cid)
            elif st == 429 or st == 0 or st >= 500:
                print(f"  transient {st} for {who} ({resp.get('error')}); retry next run")
                # do NOT mark seen — rate-limited / server error retries later
            else:
                print(f"  permanent {st} for {who}: {resp.get('error')}")
                seen.add(cid)                    # malformed payload: won't self-fix
    s["processed"] = sorted(seen); save_state(s)
    print(f"done: {did} new registrations")

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--read-test", action="store_true")
    ap.add_argument("--once", action="store_true")
    a = ap.parse_args()
    if a.selftest: selftest()
    elif a.read_test: read_test()
    elif a.once: run_once()
    else: ap.print_help()
