#!/usr/bin/env python3
"""Palabras server: serves index.html, stores each learner's state in sqlite,
and proxies Claude so the browser never holds an API key.

    python3 server.py                 run the server (PORT, default 8080)
    python3 server.py adduser NAME    create a learner and print their login link
    python3 server.py link NAME       print another login link for NAME (old ones keep working)
    python3 server.py revoke NAME     sign NAME out everywhere (drops all their links)
    python3 server.py users           list learners with status, word counts and last use
    python3 server.py admin NAME      let NAME use the admin view (approve account requests, manage links)
    python3 server.py feedback        print every bug report and idea as JSON Lines, oldest first
    python3 server.py export NAME     print NAME's state as a backup (same shape as the app's Copy backup)
    python3 server.py import NAME     replace NAME's state from a backup on stdin
    python3 server.py review NAME     check every one of NAME's cards with Claude; stores the findings for the app
    python3 server.py suno-tools NAME list the Suno MCP tools NAME's Suno sign-in can use
    python3 server.py suno-call NAME TOOL JSON   call one Suno MCP tool as NAME and print the result

Environment: PV_DB (sqlite path), PV_PUBLIC (public URL of the app, for links),
PV_BASE (path prefix behind the proxy, for the cookie), ANTHROPIC_API_KEY,
PV_AI_DAILY (Claude calls per learner per day), ELEVENLABS_API_KEY,
PV_TTS_WORD_MODEL / PV_TTS_LONG_MODEL (ElevenLabs models for single words / sentences),
PV_SUNO_MCP (Suno's MCP server, default https://api.suno.com/mcp; learners sign in to Suno themselves).
"""
import base64
import gzip
import hashlib
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.environ.get("PV_DB", os.path.join(HERE, "data", "palabra.db"))
PUBLIC = os.environ.get("PV_PUBLIC", "http://localhost:8080").rstrip("/")
BASE = os.environ.get("PV_BASE", "").rstrip("/")
AI_DAILY = int(os.environ.get("PV_AI_DAILY", "200"))
COOKIE = "pv_token"
LOG_RETURN = 3000
KINDS = {"word", "card", "story", "meta"}

# modelTier from the app → (model, effort, extra request fields)
MODELS = {
    "quick": ("claude-haiku-5-5", "low", {}),
    "default": ("claude-sonnet-5-5", "medium", {
        "extra_headers": {"anthropic-beta": "server-side-fallback-2026-07-01"},
        "extra_body": {"fallbacks": "default"},
    }),
}

_claude = None


def claude():
    global _claude
    if _claude is None and os.environ.get("ANTHROPIC_API_KEY"):
        import anthropic
        _claude = anthropic.Anthropic()
    return _claude


def now_ms():
    return int(time.time() * 1000)


# ---------- ElevenLabs text-to-speech ----------

TTS_DIR = os.path.join(os.path.dirname(DB), "tts")
TTS_WORD_MODEL = os.environ.get("PV_TTS_WORD_MODEL", "eleven_flash_v2_5")
TTS_LONG_MODEL = os.environ.get("PV_TTS_LONG_MODEL", "eleven_multilingual_v2")
TTS_WORD_MAX = 40          # up to this many characters counts as a word or short phrase
TTS_ACCENTS = ("latin american", "mexican", "colombian")
SPEEDS = {"1": 1.0, "0.85": 0.85, "0.7": 0.7}
_voices = {"at": 0, "list": []}
_voices_lock = threading.Lock()
_blocked = {}               # voice id → time until which ElevenLabs is known to refuse it


def eleven(path, body=None):
    req = urllib.request.Request("https://api.elevenlabs.io" + path,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"xi-api-key": os.environ["ELEVENLABS_API_KEY"], "content-type": "application/json"})
    return urllib.request.urlopen(req, timeout=60)


def voices():
    """Latin American Spanish voices: the account's own Spanish voices, then the most used library voices per accent. Cached a day."""
    with _voices_lock:
        if _voices["list"] and time.time() - _voices["at"] < 86400:
            return _voices["list"]
        out, seen = [], set()
        try:
            for v in json.load(eleven("/v2/voices?page_size=100")).get("voices", []):
                lab = v.get("labels") or {}
                if lab.get("language") == "es" and v["voice_id"] not in seen:
                    seen.add(v["voice_id"])
                    out.append({"id": v["voice_id"], "name": v["name"], "accent": lab.get("accent", ""), "gender": lab.get("gender", ""), "preview": v.get("preview_url") or ""})
            for acc in TTS_ACCENTS:
                q = urllib.parse.urlencode({"page_size": 6, "language": "es", "accent": acc, "sort": "usage_character_count_1y"})
                for v in json.load(eleven("/v1/shared-voices?" + q)).get("voices", []):
                    if v["voice_id"] not in seen:
                        seen.add(v["voice_id"])
                        out.append({"id": v["voice_id"], "name": v["name"], "accent": v.get("accent", ""), "gender": v.get("gender", ""), "preview": v.get("preview_url") or ""})
        except (urllib.error.URLError, KeyError, ValueError) as e:
            sys.stderr.write(f"voices: {e}\n")
            return _voices["list"]
        _voices.update(at=time.time(), list=out)
        return out


def tts(text, voice, speed):
    """Return (mp3 bytes, characters billed). Each voice/model/speed/text is generated once and kept on disk."""
    short = len(text) <= TTS_WORD_MAX
    model = TTS_WORD_MODEL if short else TTS_LONG_MODEL
    key = hashlib.sha256(f"{voice}|{model}|{speed}|{text}".encode()).hexdigest()
    path = os.path.join(TTS_DIR, key[:2], key + ".mp3")
    if os.path.exists(path):
        with open(path, "rb") as f:
            return f.read(), 0
    body = {"text": text, "model_id": model, "voice_settings": {"speed": speed}}
    if model in ("eleven_flash_v2_5", "eleven_turbo_v2_5"):
        body["language_code"] = "es"
    with eleven(f"/v1/text-to-speech/{urllib.parse.quote(voice)}?output_format=mp3_44100_64", body) as r:
        audio = r.read()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "wb") as f:
        f.write(audio)
    os.replace(path + ".tmp", path)
    return audio, len(text)


def db():
    con = sqlite3.connect(DB, timeout=10)
    con.execute("PRAGMA foreign_keys=ON")
    return con


def init_db():
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    con = db()
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript("""
    CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, created INTEGER NOT NULL, stamp INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS tokens (hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), created INTEGER NOT NULL, last_used INTEGER);
    CREATE TABLE IF NOT EXISTS items (user_id INTEGER NOT NULL REFERENCES users(id), kind TEXT NOT NULL, id TEXT NOT NULL, json TEXT NOT NULL, updated INTEGER NOT NULL, PRIMARY KEY (user_id, kind, id));
    CREATE TABLE IF NOT EXISTS log (user_id INTEGER NOT NULL REFERENCES users(id), t INTEGER NOT NULL, json TEXT NOT NULL, PRIMARY KEY (user_id, t));
    CREATE TABLE IF NOT EXISTS ai_usage (user_id INTEGER NOT NULL REFERENCES users(id), day TEXT NOT NULL, calls INTEGER NOT NULL DEFAULT 0, in_tok INTEGER NOT NULL DEFAULT 0, out_tok INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (user_id, day));
    CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS suno_auth (user_id INTEGER PRIMARY KEY REFERENCES users(id), access TEXT NOT NULL, refresh TEXT, expires INTEGER NOT NULL, scope TEXT NOT NULL DEFAULT '', connected INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS suno_pending (state TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), verifier TEXT NOT NULL, created INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS feedback (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), kind TEXT NOT NULL, text TEXT NOT NULL, context TEXT NOT NULL DEFAULT '{}', created INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'open', closed INTEGER);
    """)
    if "tts_chars" not in [r[1] for r in con.execute("PRAGMA table_info(ai_usage)")]:
        con.execute("ALTER TABLE ai_usage ADD COLUMN tts_chars INTEGER NOT NULL DEFAULT 0")
    cols = [r[1] for r in con.execute("PRAGMA table_info(users)")]
    for col, decl in (("email", "TEXT"), ("status", "TEXT NOT NULL DEFAULT 'active'"),  # pending | active | disabled
                      ("admin", "INTEGER NOT NULL DEFAULT 0"), ("note", "TEXT NOT NULL DEFAULT ''")):
        if col not in cols:
            con.execute(f"ALTER TABLE users ADD COLUMN {col} {decl}")
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_email ON users (lower(email)) WHERE email IS NOT NULL")
    con.commit()
    con.close()


def token_hash(tok):
    return hashlib.sha256(tok.encode()).hexdigest()


def new_link(con, user_id):
    tok = secrets.token_urlsafe(24)
    con.execute("INSERT INTO tokens (hash, user_id, created) VALUES (?,?,?)", (token_hash(tok), user_id, now_ms()))
    return f"{PUBLIC}/#login={tok}"


def user_by_token(con, tok):
    if not tok:
        return None
    h = token_hash(tok)
    row = con.execute("SELECT u.id, u.name, u.admin FROM tokens t JOIN users u ON u.id = t.user_id "
                      "WHERE t.hash = ? AND u.status = 'active'", (h,)).fetchone()
    if row:
        con.execute("UPDATE tokens SET last_used = ? WHERE hash = ?", (now_ms(), h))
        con.commit()
    return row


def unique_name(con, want):
    base = "".join(c for c in want.strip() if c.isalnum() or c in " ._-")[:40].strip() or "learner"
    name, n = base, 2
    while con.execute("SELECT 1 FROM users WHERE name = ?", (name,)).fetchone():
        name, n = f"{base} {n}", n + 1
    return name


EMAIL_OK = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_requests = {}              # client address → recent account-request times


def request_allowed(addr):
    now = time.time()
    recent = [t for t in _requests.get(addr, []) if now - t < 3600]
    _requests[addr] = recent + [now]
    return len(recent) < 5


def admin_users(con):
    rows = con.execute("""
        SELECT u.id, u.name, u.email, u.status, u.admin, u.created, u.note,
               (SELECT COUNT(*) FROM items i WHERE i.user_id = u.id AND i.kind = 'word'),
               (SELECT MAX(last_used) FROM tokens t WHERE t.user_id = u.id),
               (SELECT COUNT(*) FROM tokens t WHERE t.user_id = u.id),
               (SELECT COALESCE(SUM(calls), 0) FROM ai_usage a WHERE a.user_id = u.id),
               (SELECT COALESCE(SUM(tts_chars), 0) FROM ai_usage a WHERE a.user_id = u.id)
        FROM users u ORDER BY u.status = 'pending' DESC, u.created DESC""").fetchall()
    keys = ("id", "name", "email", "status", "admin", "created", "note", "words", "last_seen", "links", "ai_calls", "voice_chars")
    return [dict(zip(keys, r)) for r in rows]


def admin_feedback(con):
    rows = con.execute("""SELECT f.id, f.kind, f.text, f.context, f.created, f.status, f.closed, u.name
                          FROM feedback f JOIN users u ON u.id = f.user_id ORDER BY f.created DESC""").fetchall()
    return [{"id": i, "kind": k, "text": t, "context": json.loads(c), "created": cr, "status": s, "closed": cl, "name": n}
            for i, k, t, c, cr, s, cl, n in rows]


def user_by_name(con, name):
    row = con.execute("SELECT id, name FROM users WHERE name = ?", (name,)).fetchone()
    if not row:
        sys.exit(f"no such user: {name}")
    return row


# ---------- state <-> rows ----------

def load_state(con, uid):
    S = {"words": {}, "cards": {}, "stories": [], "log": []}
    rows = con.execute("SELECT kind, id, json FROM items WHERE user_id = ?", (uid,)).fetchall()
    for kind, id_, js in rows:
        v = json.loads(js)
        if kind == "word":
            S["words"][id_] = v
        elif kind == "card":
            S["cards"][id_] = v
        elif kind == "story":
            S["stories"].append(v)
        elif kind == "meta":
            S[id_] = v
    S["stories"].sort(key=lambda s: (s.get("created") or 0, s.get("id") or ""))
    logs = con.execute("SELECT json FROM log WHERE user_id = ? ORDER BY t DESC LIMIT ?", (uid, LOG_RETURN)).fetchall()
    S["log"] = [json.loads(js) for (js,) in reversed(logs)]
    stamp = con.execute("SELECT stamp FROM users WHERE id = ?", (uid,)).fetchone()[0]
    return S, stamp, not rows


def state_items(S):
    """Split an app state object into (kind, id, json) rows, the same way the client does."""
    out = []
    for k, w in (S.get("words") or {}).items():
        out.append(("word", k, json.dumps(w, ensure_ascii=False)))
    for k, c in (S.get("cards") or {}).items():
        out.append(("card", k, json.dumps(c, ensure_ascii=False)))
    for st in S.get("stories") or []:
        if isinstance(st, dict) and st.get("id"):
            out.append(("story", str(st["id"]), json.dumps(st, ensure_ascii=False)))
    for k in ("settings", "newDay", "adv", "conj", "skip", "review", "songs"):
        if k in S:
            out.append(("meta", k, json.dumps(S[k], ensure_ascii=False)))
    return out


def bump(con, uid):
    stamp = now_ms()
    con.execute("UPDATE users SET stamp = MAX(stamp + 1, ?) WHERE id = ?", (stamp, uid))
    return con.execute("SELECT stamp FROM users WHERE id = ?", (uid,)).fetchone()[0]


def apply_sync(con, uid, body):
    ts = now_ms()
    for kind, id_, js in body.get("put") or []:
        if kind not in KINDS:
            raise ValueError(f"bad kind {kind!r}")
        json.loads(js)
        con.execute("INSERT INTO items (user_id, kind, id, json, updated) VALUES (?,?,?,?,?) "
                    "ON CONFLICT (user_id, kind, id) DO UPDATE SET json = excluded.json, updated = excluded.updated",
                    (uid, kind, str(id_), js, ts))
    for kind, id_ in body.get("del") or []:
        con.execute("DELETE FROM items WHERE user_id = ? AND kind = ? AND id = ?", (uid, kind, str(id_)))
    for entry in body.get("log") or []:
        con.execute("INSERT OR IGNORE INTO log (user_id, t, json) VALUES (?,?,?)",
                    (uid, int(entry["t"]), json.dumps(entry, ensure_ascii=False)))
    return bump(con, uid)


def replace_state(con, uid, S):
    if not isinstance(S, dict) or not isinstance(S.get("words"), dict):
        raise ValueError("not a Palabras state")
    ts = now_ms()
    con.execute("DELETE FROM items WHERE user_id = ?", (uid,))
    con.execute("DELETE FROM log WHERE user_id = ?", (uid,))
    con.executemany("INSERT INTO items (user_id, kind, id, json, updated) VALUES (?,?,?,?,?)",
                    [(uid, k, i, js, ts) for k, i, js in state_items(S)])
    con.executemany("INSERT OR IGNORE INTO log (user_id, t, json) VALUES (?,?,?)",
                    [(uid, int(e["t"]), json.dumps(e, ensure_ascii=False)) for e in S.get("log") or [] if isinstance(e, dict) and "t" in e])
    return bump(con, uid)


# ---------- card review ----------

REVIEW_BATCH = 40
REVIEW_FIELDS = ("es", "en", "pos", "g")


def review_prompt(words):
    lines = "\n".join(f'{i + 1}. {w.get("es", "")} | {w.get("en", "")} | {w.get("pos") or "-"} | {w.get("g") or "-"}' for i, w in enumerate(words))
    return f"""You are checking a Spanish learner's flashcards for mistakes. Each line is one card: number, Spanish headword (nouns carry el/la), English meaning, part of speech, gender (m/f or -).
Target variety: Latin American Spanish (Mexican/Colombian register).

Flag a card only when something is actually wrong: the English meaning is not a meaning of the Spanish word at all, or is a rare sense while the everyday sense is missing; the Spanish is misspelled or missing an accent; the article or gender is wrong; or the word is Spain-only when Latin America uses another word (say so, keep the word). Do not flag cards that are merely terse, that use one of several fine translations, that lack an article on a non-noun, or whose only issue is the part of speech label (fix pos quietly when flagging for another reason). Never list a card you would describe as fine or acceptable.

Return a JSON array only, no prose, with one object per flagged card and nothing for the others:
[{{"n": line number, "problem": one short sentence saying what is wrong, "es": corrected Spanish headword with el/la for nouns, "en": corrected English meaning (short, comma-separated senses), "pos": one of noun, verb, adjective, adverb, phrase, pronoun, preposition, conjunction, other, "g": "m", "f" or "", "sure": true if the current card is plainly wrong, false if it is debatable}}]
If every card is fine, return [].

Cards:
{lines}"""


def parse_review(text, words):
    m = re.search(r"\[[\s\S]*\]", text or "")
    try:
        arr = json.loads(m.group(0) if m else "[]")
    except ValueError:
        arr = []
    out = []
    for it in arr if isinstance(arr, list) else []:
        if not isinstance(it, dict):
            continue
        try:
            w = words[int(it.get("n")) - 1]
        except (TypeError, ValueError, IndexError):
            continue
        fix_es, fix_en = str(it.get("es") or w.get("es") or "").strip(), str(it.get("en") or w.get("en") or "").strip()
        if fix_es == (w.get("es") or "").strip() and fix_en == (w.get("en") or "").strip() and (it.get("g") in (None, w.get("g") or "")):
            continue   # nothing to apply
        out.append({"id": w.get("id") or w.get("es"), "was": {k: w.get(k, "") for k in REVIEW_FIELDS},
                    "problem": str(it.get("problem") or "")[:300], "sure": bool(it.get("sure", True)),
                    "fix": {"es": str(it.get("es") or w.get("es") or "")[:80], "en": str(it.get("en") or w.get("en") or "")[:120],
                            "pos": str(it.get("pos") or w.get("pos") or "")[:20], "g": it.get("g") if it.get("g") in ("m", "f", "") else (w.get("g") or "")}})
    return out


def review_all(client, S, progress=None):
    """Run every word through Claude in batches; returns the app's `review` meta object."""
    words = sorted(S.get("words", {}).values(), key=lambda w: w.get("id", ""))
    items = []
    for i in range(0, len(words), REVIEW_BATCH):
        batch = words[i:i + REVIEW_BATCH]
        model, effort, extra = MODELS["default"]
        msg = client.messages.create(model=model, max_tokens=8000, output_config={"effort": effort},
                                     messages=[{"role": "user", "content": review_prompt(batch)}], **extra)
        text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
        found = parse_review(text, batch)
        items.extend(found)
        if progress:
            progress(min(i + REVIEW_BATCH, len(words)), len(words), found)
    return {"at": now_ms(), "checked": len(words), "items": items}


# ---------- Suno: each learner signs in to their own Suno account ----------
# Suno's hosted MCP server (api.suno.com/mcp) with OAuth: dynamic client registration, PKCE, refresh tokens.
# Songs are made on the learner's own Suno credits; the app keeps only their tokens and the song ids.

SUNO_MCP = os.environ.get("PV_SUNO_MCP", "https://api.suno.com/mcp")
SUNO_API = SUNO_MCP.rsplit("/mcp", 1)[0]
SUNO_SCOPES = "api:v0 credits:spend library:read library:write profile:read offline_access"
MCP_VERSION = "2026-07-28"
SUNO_REDIRECT = PUBLIC + "/suno/callback"
_suno_meta = {}
_mcp_sessions = {}          # user id → (session id or None, protocol version)
_suno_lock = threading.Lock()


class SunoError(Exception):
    def __init__(self, code, detail=""):
        super().__init__(f"{code}: {detail}")
        self.code, self.detail = code, detail


def http_json(url, data=None, form=None, headers=None, method=None, timeout=60):
    h = {"Accept": "application/json", "User-Agent": "palabras"}
    body = None
    if form is not None:
        body = urllib.parse.urlencode(form).encode()
        h["Content-Type"] = "application/x-www-form-urlencoded"
    elif data is not None:
        body = json.dumps(data).encode()
        h["Content-Type"] = "application/json"
    h.update(headers or {})
    with urllib.request.urlopen(urllib.request.Request(url, data=body, headers=h, method=method), timeout=timeout) as r:
        return json.load(r)


def suno_meta():
    """Suno's OAuth endpoints, found from the MCP server's protected-resource metadata. Cached for the process."""
    with _suno_lock:
        if not _suno_meta:
            u = urllib.parse.urlsplit(SUNO_MCP)
            prm = http_json(f"{u.scheme}://{u.netloc}/.well-known/oauth-protected-resource{u.path}")
            issuer = prm["authorization_servers"][0]
            iu = urllib.parse.urlsplit(issuer)
            _suno_meta.update(http_json(f"{iu.scheme}://{iu.netloc}/.well-known/oauth-authorization-server{iu.path}"))
        return _suno_meta


def kv_get(con, k):
    row = con.execute("SELECT v FROM kv WHERE k = ?", (k,)).fetchone()
    return row[0] if row else None


def kv_set(con, k, v):
    with con:
        con.execute("INSERT INTO kv (k, v) VALUES (?,?) ON CONFLICT (k) DO UPDATE SET v = excluded.v", (k, v))


def suno_client_id(con):
    """Register this app with Suno once per redirect URI (dynamic client registration) and remember the client id."""
    key = "suno_client:" + SUNO_REDIRECT
    cid = kv_get(con, key)
    if cid:
        return cid
    reg = http_json(suno_meta()["registration_endpoint"], data={
        "client_name": "Palabras", "client_uri": PUBLIC + "/", "redirect_uris": [SUNO_REDIRECT],
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
        "token_endpoint_auth_method": "none", "scope": SUNO_SCOPES})
    kv_set(con, key, reg["client_id"])
    return reg["client_id"]


def suno_authorize_url(con, uid):
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(24)
    with con:
        con.execute("DELETE FROM suno_pending WHERE created < ?", (now_ms() - 3600000,))
        con.execute("INSERT INTO suno_pending (state, user_id, verifier, created) VALUES (?,?,?,?)", (state, uid, verifier, now_ms()))
    q = {"response_type": "code", "client_id": suno_client_id(con), "redirect_uri": SUNO_REDIRECT, "scope": SUNO_SCOPES,
         "state": state, "code_challenge": challenge, "code_challenge_method": "S256", "resource": SUNO_MCP}
    return suno_meta()["authorization_endpoint"] + "?" + urllib.parse.urlencode(q)


def suno_save_tokens(con, uid, tok):
    with con:
        con.execute("INSERT INTO suno_auth (user_id, access, refresh, expires, scope, connected) VALUES (?,?,?,?,?,?) "
                    "ON CONFLICT (user_id) DO UPDATE SET access = excluded.access, refresh = COALESCE(excluded.refresh, suno_auth.refresh), "
                    "expires = excluded.expires, scope = excluded.scope",
                    (uid, tok["access_token"], tok.get("refresh_token"), now_ms() + int(tok.get("expires_in") or 3600) * 1000,
                     tok.get("scope") or SUNO_SCOPES, now_ms()))


def suno_finish(con, state, code):
    row = con.execute("SELECT user_id, verifier FROM suno_pending WHERE state = ? AND created > ?", (state, now_ms() - 3600000)).fetchone()
    if not row:
        raise SunoError("bad_state")
    with con:
        con.execute("DELETE FROM suno_pending WHERE state = ?", (state,))
    uid, verifier = row
    tok = http_json(suno_meta()["token_endpoint"], form={
        "grant_type": "authorization_code", "code": code, "redirect_uri": SUNO_REDIRECT,
        "client_id": suno_client_id(con), "code_verifier": verifier, "resource": SUNO_MCP})
    suno_save_tokens(con, uid, tok)
    _mcp_sessions.pop(uid, None)
    return uid


def suno_connected(con, uid):
    return con.execute("SELECT 1 FROM suno_auth WHERE user_id = ?", (uid,)).fetchone() is not None


def suno_disconnect(con, uid):
    row = con.execute("SELECT access, refresh FROM suno_auth WHERE user_id = ?", (uid,)).fetchone()
    with con:
        con.execute("DELETE FROM suno_auth WHERE user_id = ?", (uid,))
    _mcp_sessions.pop(uid, None)
    if row and suno_meta().get("revocation_endpoint"):
        for t in (row[1], row[0]):
            if t:
                try:
                    http_json(suno_meta()["revocation_endpoint"], form={"token": t, "client_id": suno_client_id(con)})
                except Exception as e:  # revocation is a courtesy; the tokens are gone from here either way
                    sys.stderr.write(f"suno revoke: {e}\n")


def suno_token(con, uid):
    """A live access token for this learner, refreshed when it is within a minute of expiring."""
    row = con.execute("SELECT access, refresh, expires FROM suno_auth WHERE user_id = ?", (uid,)).fetchone()
    if not row:
        raise SunoError("suno_off")
    access, refresh, expires = row
    if expires > now_ms() + 60000:
        return access
    if not refresh:
        raise SunoError("suno_expired")
    try:
        tok = http_json(suno_meta()["token_endpoint"], form={
            "grant_type": "refresh_token", "refresh_token": refresh, "client_id": suno_client_id(con), "resource": SUNO_MCP})
    except urllib.error.HTTPError as e:
        if e.code in (400, 401):   # refresh token revoked or expired: the learner has to sign in again
            with con:
                con.execute("DELETE FROM suno_auth WHERE user_id = ?", (uid,))
            raise SunoError("suno_expired", e.read()[:200].decode(errors="replace"))
        raise
    suno_save_tokens(con, uid, tok)
    return tok["access_token"]


def mcp_post(token, msg, session=None, version=None):
    """One JSON-RPC message to the MCP server over Streamable HTTP. Returns (reply or None, session id)."""
    h = {"Authorization": "Bearer " + token, "Content-Type": "application/json",
         "Accept": "application/json, text/event-stream", "User-Agent": "palabras"}
    if session:
        h["Mcp-Session-Id"] = session
    if version:
        h["MCP-Protocol-Version"] = version
    req = urllib.request.Request(SUNO_MCP, data=json.dumps(msg).encode(), headers=h)
    with urllib.request.urlopen(req, timeout=90) as r:
        sid = r.headers.get("Mcp-Session-Id") or session
        if "id" not in msg:
            return None, sid
        if (r.headers.get("Content-Type") or "").startswith("text/event-stream"):
            for line in r:
                line = line.decode().strip()
                if line.startswith("data:"):
                    try:
                        ev = json.loads(line[5:])
                    except ValueError:
                        continue
                    if ev.get("id") == msg["id"]:
                        return ev, sid
            raise SunoError("upstream_error", "no reply in stream")
        return json.load(r), sid


def mcp_session(token, uid):
    if uid in _mcp_sessions:
        return _mcp_sessions[uid]
    init, sid = mcp_post(token, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": MCP_VERSION, "capabilities": {}, "clientInfo": {"name": "palabras", "version": "1"}}})
    if "error" in init:
        raise SunoError("upstream_error", json.dumps(init["error"]))
    version = init["result"].get("protocolVersion") or MCP_VERSION
    mcp_post(token, {"jsonrpc": "2.0", "method": "notifications/initialized"}, sid, version)
    _mcp_sessions[uid] = (sid, version)
    return _mcp_sessions[uid]


def suno_rpc(con, uid, method, params):
    token = suno_token(con, uid)
    for attempt in (0, 1):
        sid, version = mcp_session(token, uid)
        try:
            reply, _ = mcp_post(token, {"jsonrpc": "2.0", "id": secrets.randbelow(1 << 30) + 2, "method": method, "params": params}, sid, version)
            break
        except urllib.error.HTTPError as e:
            _mcp_sessions.pop(uid, None)
            if e.code == 404 and attempt == 0:   # the server dropped the session: start a new one
                continue
            if e.code == 401:
                raise SunoError("suno_expired")
            raise SunoError("upstream_error", f"{e.code} {e.read()[:300].decode(errors='replace')}")
    if "error" in reply:
        raise SunoError("upstream_error", json.dumps(reply["error"])[:300])
    return reply["result"]


def suno_tool(con, uid, name, args):
    """Call one Suno MCP tool and return its result as a dict (structured content, else the text parsed as JSON)."""
    res = suno_rpc(con, uid, "tools/call", {"name": name, "arguments": args})
    blocks = [c.get("text", "") for c in res.get("content") or [] if c.get("type") == "text"]
    text = "\n".join(blocks)
    if res.get("isError"):
        low = text.lower()
        code = "suno_credits" if ("insufficient" in low or "quota" in low or "402" in low) else "suno_refused"
        raise SunoError(code, text[:300])
    if isinstance(res.get("structuredContent"), dict):
        return res["structuredContent"]
    out = {}
    for b in blocks:   # a reply can carry several text blocks; each JSON object one is merged, earlier keys win
        try:
            v = json.loads(b)
        except ValueError:
            continue
        if isinstance(v, dict):
            for k, val in v.items():
                out.setdefault(k, val)
    return out or {"text": text}


def suno_workspace(con, uid):
    """The learner's "Palabras" workspace in Suno, where every song made in the app is filed. Created on first use."""
    key = f"suno_ws:{uid}"
    ws = kv_get(con, key)
    if ws:
        return ws
    try:
        found = suno_tool(con, uid, "workspaces-list", {"query": "Palabras"})
        ws = next((w.get("id") for w in found.get("workspaces") or [] if (w.get("name") or "").strip().lower() == "palabras"), None)
        if not ws:
            made = suno_tool(con, uid, "workspaces-create", {"name": "Palabras", "description": "Songs made in Palabras from the words I know"})
            ws = made.get("id") or (made.get("workspace") or {}).get("id")
    except SunoError as e:
        sys.stderr.write(f"suno workspace: {e}\n")
        return None
    if ws:
        kv_set(con, key, ws)
    return ws


def clip_ids(out):
    ids = out.get("clip_ids") or [c.get("id") for c in out.get("clips") or [] if isinstance(c, dict)]
    if not ids and out.get("id") and out.get("status"):
        ids = [out["id"]]
    return [i for i in ids if isinstance(i, str) and re.fullmatch(r"[0-9a-f-]{36}", i)]


SONG_STATUS = ("submitted", "queued", "streaming", "complete", "error")


def clip_view(c):
    m = c.get("metadata") or {}
    return {"id": c.get("id"), "status": c.get("status"), "title": c.get("title"), "duration": m.get("duration"),
            "image": c.get("cover_image_url") or c.get("image_url"), "url": c.get("song_url"), "error": c.get("error")}


# ---------- HTTP ----------

class Handler(BaseHTTPRequestHandler):
    server_version = "palabras"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.log_date_time_string(), fmt % args))

    def send_json(self, obj, status=200, headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        if len(body) > 2048 and "gzip" in (self.headers.get("Accept-Encoding") or ""):
            body = gzip.compress(body, 6)
            self.send_header("Content-Encoding", "gzip")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def cookie_token(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == COOKIE:
                return v
        return None

    def set_cookie(self, tok, max_age):
        return {"Set-Cookie": f"{COOKIE}={tok}; Path={BASE or ''}/; Max-Age={max_age}; HttpOnly; Secure; SameSite=Lax"}

    def read_json(self):
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            raise ValueError("expected application/json")
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            with open(os.path.join(HERE, "index.html"), "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            # the edge proxy defaults to autoplay=(), which leaves audio silently paused
            self.send_header("Permissions-Policy", "autoplay=(self), microphone=(self)")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/health":
            return self.send_json({"ok": True})
        if path == "/freq.json":
            with open(os.path.join(HERE, "freq.json"), "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "public, max-age=3600")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/suno/callback":
            return self.suno_callback()
        if not path.startswith("/api/"):
            return self.send_json({"error": "not_found"}, 404)
        con = db()
        try:
            user = user_by_token(con, self.cookie_token())
            if path == "/api/me":
                if not user:
                    return self.send_json({"error": "signed_out"}, 401)
                me = {"name": user[1], "ai": bool(os.environ.get("ANTHROPIC_API_KEY")),
                      "tts": bool(os.environ.get("ELEVENLABS_API_KEY")), "admin": bool(user[2]),
                      "suno": suno_connected(con, user[0])}
                if user[2]:
                    me["pending"] = con.execute("SELECT COUNT(*) FROM users WHERE status = 'pending'").fetchone()[0]
                    me["reports"] = con.execute("SELECT COUNT(*) FROM feedback WHERE status = 'open'").fetchone()[0]
                return self.send_json(me)
            if not user:
                return self.send_json({"error": "signed_out"}, 401)
            if path == "/api/admin/users":
                if not user[2]:
                    return self.send_json({"error": "forbidden"}, 403)
                return self.send_json({"users": admin_users(con), "feedback": admin_feedback(con)})
            if path == "/api/voices":
                return self.send_json({"voices": voices() if os.environ.get("ELEVENLABS_API_KEY") else []})
            if path == "/api/tts":
                return self.speech(con, user)
            if path == "/api/state":
                S, stamp, empty = load_state(con, user[0])
                return self.send_json({"S": S, "stamp": stamp, "empty": empty})
            if path == "/api/suno/connect":
                try:
                    return self.redirect(suno_authorize_url(con, user[0]))
                except (urllib.error.URLError, KeyError, ValueError) as e:
                    self.log_message("suno connect: %s", e)
                    return self.redirect(PUBLIC + "/#suno=unavailable")
            if path == "/api/song":
                return self.song_status(con, user)
            if path == "/api/stamp":
                return self.send_json({"stamp": con.execute("SELECT stamp FROM users WHERE id = ?", (user[0],)).fetchone()[0]})
            self.send_json({"error": "not_found"}, 404)
        finally:
            con.close()

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        try:
            body = self.read_json()
        except ValueError as e:
            return self.send_json({"error": str(e)}, 400)
        con = db()
        try:
            if path == "/api/login":
                user = user_by_token(con, str(body.get("token") or ""))
                if not user:
                    return self.send_json({"error": "bad_link"}, 401)
                return self.send_json({"name": user[1]}, headers=self.set_cookie(body["token"], 10 * 365 * 86400))
            if path == "/api/logout":
                return self.send_json({"ok": True}, headers=self.set_cookie("", 0))
            if path == "/api/request":
                return self.request_account(con, body)
            user = user_by_token(con, self.cookie_token())
            if not user:
                return self.send_json({"error": "signed_out"}, 401)
            uid = user[0]
            if path.startswith("/api/admin/"):
                if not user[2]:
                    return self.send_json({"error": "forbidden"}, 403)
                return self.admin_action(con, user, path.rsplit("/", 1)[1], body)
            if path == "/api/feedback":
                kind, text = body.get("kind"), str(body.get("text") or "").strip()
                context = json.dumps(body.get("context") if isinstance(body.get("context"), dict) else {}, ensure_ascii=False)
                if kind not in ("bug", "idea") or not text or len(text) > 4000 or len(context) > 4000:
                    return self.send_json({"error": "bad_request"}, 400)
                with con:
                    today = con.execute("SELECT COUNT(*) FROM feedback WHERE user_id = ? AND created > ?", (uid, now_ms() - 86400000)).fetchone()[0]
                    if today >= 50:
                        return self.send_json({"error": "rate_limited"}, 429)
                    con.execute("INSERT INTO feedback (user_id, kind, text, context, created) VALUES (?,?,?,?,?)", (uid, kind, text, context, now_ms()))
                self.log_message("feedback from %s: %s", user[1], kind)
                return self.send_json({"ok": True})
            if path == "/api/sync":
                try:
                    with con:
                        stamp = apply_sync(con, uid, body)
                except (ValueError, KeyError, TypeError) as e:
                    return self.send_json({"error": str(e)}, 400)
                return self.send_json({"stamp": stamp})
            if path == "/api/restore":
                try:
                    with con:
                        stamp = replace_state(con, uid, body.get("S"))
                except (ValueError, KeyError, TypeError) as e:
                    return self.send_json({"error": str(e)}, 400)
                S, stamp, _ = load_state(con, uid)
                return self.send_json({"S": S, "stamp": stamp})
            if path == "/api/ai":
                return self.ai(con, user, body)
            if path == "/api/review":
                return self.review(con, user, body)
            if path == "/api/suno/disconnect":
                suno_disconnect(con, uid)
                return self.send_json({"ok": True})
            if path == "/api/song":
                return self.song_create(con, user, body)
            self.send_json({"error": "not_found"}, 404)
        finally:
            con.close()

    def request_account(self, con, body):
        """Anyone may ask for an account; it waits as 'pending' until an admin activates it.
        The reply is the same whether or not the email is already known."""
        email = str(body.get("email") or "").strip()[:200]
        if not EMAIL_OK.match(email):
            return self.send_json({"error": "bad_email"}, 400)
        if not request_allowed(self.headers.get("X-Forwarded-For") or self.client_address[0]):
            return self.send_json({"error": "rate_limited"}, 429)
        with con:
            known = con.execute("SELECT 1 FROM users WHERE lower(email) = lower(?)", (email,)).fetchone()
            pending = con.execute("SELECT COUNT(*) FROM users WHERE status = 'pending'").fetchone()[0]
            if not known and pending < 100:
                name = unique_name(con, str(body.get("name") or "") or email.split("@")[0])
                con.execute("INSERT INTO users (name, email, status, note, created) VALUES (?,?,?,?,?)",
                            (name, email, "pending", str(body.get("note") or "")[:500], now_ms()))
                self.log_message("account request: %s <%s>", name, email)
        return self.send_json({"ok": True})

    def admin_action(self, con, admin, action, body):
        if action in ("close", "reopen"):
            with con:
                n = con.execute("UPDATE feedback SET status = ?, closed = ? WHERE id = ?",
                                ("closed" if action == "close" else "open", now_ms() if action == "close" else None, body.get("id"))).rowcount
            if not n:
                return self.send_json({"error": "no_such_report"}, 404)
            return self.send_json({"feedback": admin_feedback(con)})
        uid = body.get("id")
        row = con.execute("SELECT id, name, email, status FROM users WHERE id = ?", (uid,)).fetchone() if uid is not None else None
        with con:
            if action == "add":
                email = str(body.get("email") or "").strip() or None
                if email and not EMAIL_OK.match(email):
                    return self.send_json({"error": "bad_email"}, 400)
                if email and con.execute("SELECT 1 FROM users WHERE lower(email) = lower(?)", (email,)).fetchone():
                    return self.send_json({"error": "email_taken"}, 409)
                name = unique_name(con, str(body.get("name") or "") or (email or "").split("@")[0])
                new = con.execute("INSERT INTO users (name, email, status, created) VALUES (?,?,'active',?)", (name, email, now_ms())).lastrowid
                return self.send_json({"link": new_link(con, new), "id": new, "users": admin_users(con)})
            if not row:
                return self.send_json({"error": "no_such_user"}, 404)
            if row[0] == admin[0] and action in ("disable", "revoke", "decline"):
                return self.send_json({"error": "not_yourself"}, 400)
            out = {}
            if action in ("activate", "enable"):
                con.execute("UPDATE users SET status = 'active' WHERE id = ?", (row[0],))
                if action == "activate":
                    out["link"] = new_link(con, row[0])
            elif action == "link":
                if row[3] != "active":
                    return self.send_json({"error": "not_active"}, 400)
                out["link"] = new_link(con, row[0])
            elif action == "revoke":
                con.execute("DELETE FROM tokens WHERE user_id = ?", (row[0],))
            elif action == "disable":
                con.execute("UPDATE users SET status = 'disabled' WHERE id = ?", (row[0],))
            elif action == "decline":
                if row[3] != "pending":
                    return self.send_json({"error": "not_pending"}, 400)
                con.execute("DELETE FROM users WHERE id = ?", (row[0],))
            elif action == "email":
                email = str(body.get("email") or "").strip() or None
                if email and not EMAIL_OK.match(email):
                    return self.send_json({"error": "bad_email"}, 400)
                try:
                    con.execute("UPDATE users SET email = ? WHERE id = ?", (email, row[0]))
                except sqlite3.IntegrityError:
                    return self.send_json({"error": "email_taken"}, 409)
            else:
                return self.send_json({"error": "not_found"}, 404)
        out["users"] = admin_users(con)
        return self.send_json(out)

    def speech(self, con, user):
        if not os.environ.get("ELEVENLABS_API_KEY"):
            return self.send_json({"error": "tts_off"}, 503)
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        text = " ".join((q.get("t") or [""])[0].split())
        voice = (q.get("v") or [""])[0]
        speed = SPEEDS.get((q.get("s") or ["1"])[0], 1.0)
        if not text or len(text) > 1500 or not voice.isalnum():
            return self.send_json({"error": "bad_request"}, 400)
        if _blocked.get(voice, 0) > time.time():
            return self.send_json({"error": "upstream_error", "status": 402}, 502)
        try:
            audio, billed = tts(text, voice, speed)
        except urllib.error.HTTPError as e:
            detail = e.read()[:300].decode(errors="replace")
            self.log_message("elevenlabs %s: %s", e.code, detail)
            if e.code in (401, 402):  # plan doesn't allow this voice, or quota used up: stop asking for a while
                _blocked[voice] = time.time() + 600
            return self.send_json({"error": "upstream_error", "status": e.code}, 502)
        except (urllib.error.URLError, TimeoutError) as e:
            self.log_message("elevenlabs: %s", e)
            return self.send_json({"error": "upstream_error"}, 502)
        if billed:
            with con:
                con.execute("INSERT INTO ai_usage (user_id, day) VALUES (?,?) ON CONFLICT DO NOTHING", (user[0], date.today().isoformat()))
                con.execute("UPDATE ai_usage SET tts_chars = tts_chars + ? WHERE user_id = ? AND day = ?", (billed, user[0], date.today().isoformat()))
        self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Cache-Control", "private, max-age=31536000, immutable")
        self.send_header("Content-Length", str(len(audio)))
        self.end_headers()
        self.wfile.write(audio)

    def redirect(self, url):
        self.send_response(302)
        self.send_header("Location", url)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def suno_callback(self):
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        state, code = (q.get("state") or [""])[0], (q.get("code") or [""])[0]
        if not code:
            return self.redirect(PUBLIC + "/#suno=declined")
        con = db()
        try:
            uid = suno_finish(con, state, code)
            self.log_message("suno connected for user %s", uid)
            return self.redirect(PUBLIC + "/#suno=ok")
        except SunoError:
            return self.redirect(PUBLIC + "/#suno=expired")
        except (urllib.error.URLError, KeyError, ValueError) as e:
            detail = e.read()[:300].decode(errors="replace") if isinstance(e, urllib.error.HTTPError) else ""
            self.log_message("suno token exchange: %s %s", e, detail)
            return self.redirect(PUBLIC + "/#suno=failed")
        finally:
            con.close()

    def suno_fail(self, e):
        if isinstance(e, SunoError):
            if e.detail:
                self.log_message("suno %s: %s", e.code, e.detail)
            status = {"suno_off": 409, "suno_expired": 409, "suno_credits": 402, "suno_refused": 422}.get(e.code, 502)
            return self.send_json({"error": e.code, "detail": e.detail[:300]}, status)
        self.log_message("suno: %s", e)
        return self.send_json({"error": "upstream_error"}, 502)

    def song_create(self, con, user, body):
        lyrics, title, style = str(body.get("lyrics") or ""), str(body.get("title") or "")[:200], str(body.get("style") or "")[:900]
        if not lyrics.strip() or len(lyrics) > 5000:
            return self.send_json({"error": "bad_request"}, 400)
        args = {"lyrics": lyrics, "title": title, "style": style,
                # the app's key for this draft: a retry replays the first request instead of making (and charging for) new songs
                "idempotency_key": str(body.get("key") or secrets.token_hex(8))[:200]}
        try:
            ws = suno_workspace(con, user[0])
            if ws:
                args["workspace_id"] = ws
            out = suno_tool(con, user[0], "audio-create", args)
            ids = clip_ids(out)
            if not ids:
                self.log_message("suno audio-create reply without ids: %s", json.dumps(out, ensure_ascii=False)[:800])
                out = suno_tool(con, user[0], "audio-create", args)
                ids = clip_ids(out)
        except (SunoError, urllib.error.URLError, TimeoutError, KeyError, ValueError) as e:
            return self.suno_fail(e)
        self.log_message("song for %s: %s", user[1], ",".join(ids) or "(no ids)")
        if not ids:
            return self.send_json({"error": "upstream_error", "detail": "no song ids in Suno's reply"}, 502)
        return self.send_json({"ids": ids})

    def song_status(self, con, user):
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        ids = [i for i in (q.get("ids") or [""])[0].split(",") if re.fullmatch(r"[0-9a-f-]{36}", i)][:4]
        if not ids:
            return self.send_json({"error": "bad_request"}, 400)
        try:
            clips = [clip_view(suno_tool(con, user[0], "audio-retrieve", {"id": i})) for i in ids]
        except (SunoError, urllib.error.URLError, TimeoutError, KeyError, ValueError) as e:
            return self.suno_fail(e)
        return self.send_json({"clips": clips})

    def ai(self, con, user, body):
        prompt = str(body.get("prompt") or "")
        if not prompt or len(prompt) > 60000:
            return self.send_json({"error": "bad_prompt"}, 400)
        tier = body.get("tier") if body.get("tier") in MODELS else "default"
        return self.stream_claude(con, user, prompt, tier)

    def review(self, con, user, body):
        """Check up to REVIEW_BATCH cards; streams Claude's JSON array like api/ai does."""
        words = body.get("words")
        if not isinstance(words, list) or not words or len(words) > REVIEW_BATCH or not all(isinstance(w, dict) for w in words):
            return self.send_json({"error": "bad_request"}, 400)
        return self.stream_claude(con, user, review_prompt(words), "default")

    def stream_claude(self, con, user, prompt, tier):
        client = claude()
        if not client:
            return self.send_json({"error": "ai_off"}, 503)
        uid, day = user[0], date.today().isoformat()
        with con:
            con.execute("INSERT INTO ai_usage (user_id, day) VALUES (?,?) ON CONFLICT DO NOTHING", (uid, day))
            calls = con.execute("SELECT calls FROM ai_usage WHERE user_id = ? AND day = ?", (uid, day)).fetchone()[0]
            if calls >= AI_DAILY:
                return self.send_json({"error": "rate_limited"}, 429)
            con.execute("UPDATE ai_usage SET calls = calls + 1 WHERE user_id = ? AND day = ?", (uid, day))
        model, effort, extra = MODELS[tier]

        # One JSON object per line: {"t": text} as it streams, then {"done": stop_reason} or {"error": code}.
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        def emit(obj):
            self.wfile.write((json.dumps(obj, ensure_ascii=False) + "\n").encode())
            self.wfile.flush()

        import anthropic
        usage = None
        try:
            with client.messages.stream(model=model, max_tokens=32000, output_config={"effort": effort},
                                        messages=[{"role": "user", "content": prompt}], **extra) as stream:
                for text in stream.text_stream:
                    emit({"t": text})
                msg = stream.get_final_message()
                usage = msg.usage
                emit({"error": "refused"} if msg.stop_reason == "refusal" else {"done": msg.stop_reason})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except anthropic.RateLimitError:
            self.safe_emit(emit, {"error": "rate_limited"})
        except anthropic.APIStatusError as e:
            self.log_message("claude %s: %s", e.status_code, e.message)
            self.safe_emit(emit, {"error": "upstream_error"})
        except anthropic.APIConnectionError as e:
            self.log_message("claude connection: %s", e)
            self.safe_emit(emit, {"error": "upstream_error"})
        if usage:
            with con:
                con.execute("UPDATE ai_usage SET in_tok = in_tok + ?, out_tok = out_tok + ? WHERE user_id = ? AND day = ?",
                            (usage.input_tokens, usage.output_tokens, uid, day))
            self.log_message("ai %s %s in=%d out=%d", user[1], model, usage.input_tokens, usage.output_tokens)
        self.close_connection = True

    @staticmethod
    def safe_emit(emit, obj):
        try:
            emit(obj)
        except (BrokenPipeError, ConnectionResetError):
            pass


# ---------- CLI ----------

def cli(args):
    con = db()
    cmd = args[0]
    if cmd == "adduser" and len(args) == 2:
        with con:
            cur = con.execute("INSERT INTO users (name, created) VALUES (?,?)", (args[1], now_ms()))
            print(new_link(con, cur.lastrowid))
    elif cmd == "link" and len(args) == 2:
        with con:
            print(new_link(con, user_by_name(con, args[1])[0]))
    elif cmd == "revoke" and len(args) == 2:
        with con:
            n = con.execute("DELETE FROM tokens WHERE user_id = ?", (user_by_name(con, args[1])[0],)).rowcount
        print(f"revoked {n} link(s)")
    elif cmd == "admin" and len(args) == 2:
        with con:
            con.execute("UPDATE users SET admin = 1, status = 'active' WHERE id = ?", (user_by_name(con, args[1])[0],))
        print(f"{args[1]} is an admin")
    elif cmd == "users":
        for u in admin_users(con):
            seen = time.strftime("%Y-%m-%d %H:%M", time.localtime(u["last_seen"] / 1000)) if u["last_seen"] else "never"
            flag = u["status"] + (" admin" if u["admin"] else "")
            print(f"{u['name']:16} {flag:14} {u['email'] or '':28} {u['words']:5} words  {u['ai_calls']:5} ai calls  {u['voice_chars']:7} voice chars  last seen {seen}")
    elif cmd == "feedback":
        for f in reversed(admin_feedback(con)):
            print(json.dumps(f, ensure_ascii=False))
    elif cmd == "export" and len(args) == 2:
        S, _, _ = load_state(con, user_by_name(con, args[1])[0])
        S["log"] = [json.loads(js) for (js,) in con.execute("SELECT json FROM log WHERE user_id = ? ORDER BY t", (user_by_name(con, args[1])[0],))]
        print(json.dumps({"app": "palabras", "v": 1, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "S": S}, ensure_ascii=False))
    elif cmd == "review" and len(args) == 2:
        client = claude()
        if not client:
            sys.exit("ANTHROPIC_API_KEY is not set")
        uid = user_by_name(con, args[1])[0]
        S, _, _ = load_state(con, uid)

        def progress(done, total, found):
            for f in found:
                print(json.dumps(f, ensure_ascii=False), flush=True)
            print(f"# {done}/{total} checked, {len(found)} flagged in this batch", file=sys.stderr, flush=True)

        review = review_all(client, S, progress)
        with con:
            con.execute("INSERT INTO items (user_id, kind, id, json, updated) VALUES (?,?,?,?,?) "
                        "ON CONFLICT (user_id, kind, id) DO UPDATE SET json = excluded.json, updated = excluded.updated",
                        (uid, "meta", "review", json.dumps(review, ensure_ascii=False), now_ms()))
            bump(con, uid)
        print(f"# {len(review['items'])} of {review['checked']} cards flagged; saved for the app", file=sys.stderr)
    elif cmd == "suno-tools" and len(args) == 2:
        res = suno_rpc(con, user_by_name(con, args[1])[0], "tools/list", {})
        for t in res.get("tools") or []:
            print(f"{t['name']:28} {(t.get('description') or '').splitlines()[0][:90]}")
    elif cmd == "suno-call" and len(args) == 4:
        print(json.dumps(suno_tool(con, user_by_name(con, args[1])[0], args[2], json.loads(args[3])), ensure_ascii=False, indent=1))
    elif cmd == "import" and len(args) == 2:
        d = json.load(sys.stdin)
        with con:
            replace_state(con, user_by_name(con, args[1])[0], d.get("S", d))
        print(f"imported {len(d.get('S', d)['words'])} words")
    else:
        sys.exit(__doc__)


def main():
    init_db()
    if len(sys.argv) > 1:
        return cli(sys.argv[1:])
    port = int(os.environ.get("PORT", "8080"))
    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"listening on {port}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
