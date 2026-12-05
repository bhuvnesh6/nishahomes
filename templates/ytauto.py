"""
ytauto.py - YouTube Auto-Publisher
Google Drive library -> AI (vision + speech-to-text via OpenRouter) -> YouTube

Wire-up at the bottom of app.py:
    import ytauto
    ytauto.register(globals())
"""
import os, re, json, time, base64, shutil, secrets, socket, subprocess, tempfile, threading, traceback
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode, quote

import requests
from bson import ObjectId
from flask import request, jsonify, redirect, render_template, session
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

# ------------------------------------------------------------------ config
GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_REVOKE_URL = "https://oauth2.googleapis.com/revoke"
SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/drive.readonly",
    "openid", "email",
]
REQUIRED_SCOPES = ("youtube.upload", "drive.readonly")

CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "").strip()
CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "").strip()
BASE_URL = (os.getenv("PUBLIC_BASE_URL") or "https://crm.nishahomes.com").rstrip("/")
REDIRECT_URI = (os.getenv("GOOGLE_REDIRECT_URI") or f"{BASE_URL}/api/yt/oauth/callback").strip()

META_MODEL = os.getenv("YT_META_MODEL", "google/gemini-2.5-flash")
STT_MODEL = os.getenv("YT_STT_MODEL", "google/gemini-2.5-flash")
GLOBAL_DAILY_CAP = int(os.getenv("YT_GLOBAL_DAILY_CAP", "6"))
WORK_DIR = os.path.join(tempfile.gettempdir(), "yt_work")
LOCK_ID = "yt_worker"
_OWNER = f"{socket.gethostname()}-{os.getpid()}"

NEEDED = ("app", "db", "LLM_API_KEY", "LLM_CHAT_URL", "get_ist_now", "format_ist",
          "system_locks_collection", "_extract_json_from_llm")


class NeedsReauth(Exception):
    pass


# ------------------------------------------------------------------ small helpers
def _oid(s):
    try:
        return ObjectId(str(s))
    except Exception:
        return None


def _fernet():
    key = os.getenv("YT_TOKEN_KEY", "").strip()
    if not key:
        return None
    try:
        from cryptography.fernet import Fernet
        return Fernet(key.encode())
    except Exception as e:
        print(f"[yt] YT_TOKEN_KEY unusable: {e}")
        return None


def _enc(s):
    f = _fernet()
    return ("enc:" + f.encrypt(s.encode()).decode()) if f else s


def _dec(s):
    if s and s.startswith("enc:"):
        f = _fernet()
        if not f:
            raise RuntimeError("Tokens are encrypted but YT_TOKEN_KEY is missing")
        return f.decrypt(s[4:].encode()).decode()
    return s


def _pt_day_start_utc():
    """YouTube quota resets at midnight Pacific time."""
    try:
        from zoneinfo import ZoneInfo
        now_pt = datetime.now(ZoneInfo("America/Los_Angeles"))
        start = now_pt.replace(hour=0, minute=0, second=0, microsecond=0)
        return start.astimezone(timezone.utc).replace(tzinfo=None)
    except Exception:
        n = datetime.utcnow() - timedelta(hours=8)
        return n.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(hours=8)


def _ist_day_start_utc():
    return get_ist_now().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(hours=5, minutes=30)


def _drive_dt(s):
    try:
        return datetime.strptime(str(s).replace("Z", "").split(".")[0], "%Y-%m-%dT%H:%M:%S")
    except Exception:
        return datetime.utcnow()


def _folder_id(s):
    s = (s or "").strip()
    m = re.search(r"/folders/([A-Za-z0-9_-]+)", s) or re.search(r"[?&]id=([A-Za-z0-9_-]+)", s)
    if m:
        return m.group(1)
    return s if re.fullmatch(r"[A-Za-z0-9_-]{15,}", s) else ""


# ------------------------------------------------------------------ Google clients
def _creds(conn):
    from google.oauth2.credentials import Credentials
    return Credentials(None, refresh_token=_dec(conn["refreshToken"]), token_uri=GOOGLE_TOKEN_URL,
                       client_id=CLIENT_ID, client_secret=CLIENT_SECRET, scopes=SCOPES)


def _svc(conn, name, version):
    from googleapiclient.discovery import build
    return build(name, version, credentials=_creds(conn), cache_discovery=False)


def _guard(conn, fn):
    """Runs a Google call; a dead refresh token marks the connection 'reauth'."""
    from google.auth.exceptions import RefreshError
    try:
        return fn()
    except RefreshError as e:
        conn_col.update_one({"_id": conn["_id"]}, {"$set": {"status": "reauth", "error": str(e)[:200]}})
        raise NeedsReauth("Google access expired - reconnect this channel")


def _is_quota_error(e):
    try:
        from googleapiclient.errors import HttpError
        if isinstance(e, HttpError):
            body = (e.content or b"").decode("utf-8", "ignore")
            return e.resp.status == 403 and ("quotaExceeded" in body or "dailyLimitExceeded" in body)
    except Exception:
        pass
    return False


# ------------------------------------------------------------------ locks / quota state
def _lock_acquire(ttl=600):
    now = datetime.utcnow()
    exp = now + timedelta(seconds=ttl)
    res = system_locks_collection.find_one_and_update(
        {"_id": LOCK_ID, "$or": [{"lockedUntil": {"$lt": now}}, {"lockedBy": _OWNER}]},
        {"$set": {"lockedUntil": exp, "lockedBy": _OWNER, "lockedAt": now}})
    if res is not None:
        return True
    try:
        system_locks_collection.insert_one(
            {"_id": LOCK_ID, "lockedUntil": exp, "lockedBy": _OWNER, "lockedAt": now})
        return True
    except Exception:
        return False


def _lock_renew(ttl=600):
    try:
        system_locks_collection.update_one(
            {"_id": LOCK_ID, "lockedBy": _OWNER},
            {"$set": {"lockedUntil": datetime.utcnow() + timedelta(seconds=ttl)}})
    except Exception:
        pass


def _quota_paused_until():
    st = state_col.find_one({"_id": "state"}) or {}
    p = st.get("quotaPausedUntil")
    return p if isinstance(p, datetime) and p > datetime.utcnow() else None


def _uploaded_today_global():
    return queue_col.count_documents({"status": "done", "uploadedAt": {"$gte": _pt_day_start_utc()}})


# ------------------------------------------------------------------ OpenRouter (vision + STT)
def _or_chat(messages, model, temperature=0.4, max_tokens=1500, timeout=120):
    if not LLM_API_KEY:
        raise RuntimeError("OPENROUTER_API_KEY not configured")
    payload = {"model": model, "messages": messages, "temperature": temperature, "max_tokens": max_tokens}
    headers = {"Authorization": f"Bearer {LLM_API_KEY}", "Content-Type": "application/json",
               "HTTP-Referer": "https://nishahomes.com", "X-Title": "Nisha Homes YouTube Studio"}
    r = None
    for attempt in (1, 2, 3):
        r = requests.post(LLM_CHAT_URL, headers=headers, json=payload, timeout=timeout)
        if r.status_code in (429, 500, 502, 503, 504) and attempt < 3:
            time.sleep(3 * attempt)
            continue
        break
    r.raise_for_status()
    content = r.json()["choices"][0]["message"]["content"]
    if isinstance(content, list):
        content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
    return content or ""


def _transcribe(audio_path):
    with open(audio_path, "rb") as fh:
        b64 = base64.b64encode(fh.read()).decode()
    msgs = [{"role": "user", "content": [
        {"type": "text", "text": "Transcribe this audio exactly as spoken, in its original language. "
                                 "Return ONLY the transcript. If there is no speech (music/noise only), "
                                 "return exactly: [no speech]"},
        {"type": "input_audio", "input_audio": {"data": b64, "format": "mp3"}}]}]
    return _or_chat(msgs, STT_MODEL, temperature=0, max_tokens=4000, timeout=180).strip()


META_SYSTEM = (
    "You are a YouTube growth strategist and SEO copywriter. You get frames from a video, its transcript "
    "and channel notes. Write metadata that earns clicks AND stays truthful.\n"
    "RULES:\n"
    "- Base everything on what is actually visible/said. Never invent facts, prices, names, links or claims.\n"
    "- title: strongest search keyword first, specific curiosity/benefit hook, ideally <=70 chars (hard max 100), "
    "no ALL-CAPS spam, max 1 emoji, must differ from 'recentTitlesOnThisChannel'.\n"
    "- description: first 2 lines = hook with main keywords (only ~150 chars show in search), then 2-4 short "
    "paragraphs summarising the video, then one engagement CTA line. Add timestamps only if the transcript "
    "clearly supports them. No hashtags inside the description text (they are added separately).\n"
    "- hashtags: 3-5, relevant, CamelCase, no spaces, without the # sign.\n"
    "- tags: 10-15 search keywords/phrases mixing broad and long-tail.\n"
    "- If isShort is true: title <=60 chars and a brief description.\n"
    "- Write in 'outputLanguage' (if it says 'auto', use the video's spoken language).\n"
    'Return ONLY JSON: {"title":"","description":"","hashtags":[],"tags":[]}'
)


def _generate_meta(frames, transcript, dur, vertical, auto, recent_titles, filename, is_short):
    ctx = {
        "fileName": filename, "durationSeconds": int(dur or 0),
        "orientation": "vertical" if vertical else "horizontal", "isShort": is_short,
        "transcript": (transcript or "")[:6000] or "(no speech detected)",
        "channelNotes": auto.get("notes") or "",
        "outputLanguage": auto.get("language") or "auto",
        "recentTitlesOnThisChannel": recent_titles,
    }
    content = [{"type": "text", "text": json.dumps(ctx, ensure_ascii=False)}]
    for f in frames[:5]:
        content.append({"type": "image_url", "image_url": {"url": f}})
    raw = _or_chat([{"role": "system", "content": META_SYSTEM}, {"role": "user", "content": content}],
                   META_MODEL, temperature=0.7, max_tokens=1800, timeout=150)
    return _extract_json_from_llm(raw) or {}


def _clean_meta(m, auto, is_short):
    title = re.sub(r"[<>]", "", str(m.get("title") or "")).strip().strip('"').strip()[:100].rstrip()
    if not title:
        raise ValueError("AI returned no title")
    desc = re.sub(r"[<>]", "", str(m.get("description") or "")).strip()

    tags, seen, total = [], set(), 0
    extra = [t.strip() for t in str(auto.get("defaultTags") or "").split(",") if t.strip()]
    for t in list(m.get("tags") or []) + extra:
        t = re.sub(r'[<>,#"]', "", str(t)).strip()
        if not t or t.lower() in seen:
            continue
        if total + len(t) + 3 > 450:
            break
        seen.add(t.lower())
        tags.append(t)
        total += len(t) + 3

    hs = []
    for h in m.get("hashtags") or []:
        h = re.sub(r"[^\w]", "", str(h).replace("#", ""))
        if h and h.lower() not in [x.lower() for x in hs]:
            hs.append(h)
    if is_short and "shorts" not in [x.lower() for x in hs]:
        hs.insert(0, "Shorts")
    hs = hs[:5]

    tail = ""
    sig = re.sub(r"[<>]", "", str(auto.get("signature") or "")).strip()
    if sig:
        tail += "\n\n" + sig
    if hs:
        tail += "\n\n" + " ".join("#" + h for h in hs)
    room = 4800 - len(tail.encode("utf-8"))
    body = desc.encode("utf-8")[:max(0, room)].decode("utf-8", "ignore").rstrip()
    return {"title": title, "description": body + tail, "tags": tags, "hashtags": hs}


# ------------------------------------------------------------------ ffmpeg
def _run(cmd, timeout=600):
    return subprocess.run(cmd, check=True, capture_output=True, timeout=timeout)


def _probe(path):
    out = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type,width,height",
         "-of", "json", path], timeout=60)
    info = json.loads(out)
    dur = float((info.get("format") or {}).get("duration") or 0)
    w = h = 0
    has_audio = False
    for s in info.get("streams", []):
        if s.get("codec_type") == "video" and not w:
            w, h = s.get("width") or 0, s.get("height") or 0
        if s.get("codec_type") == "audio":
            has_audio = True
    return dur, w, h, has_audio


def _extract_frames(path, dur, out_dir, n=5):
    frames = []
    for i in range(n):
        t = max(0.0, dur * (i + 0.5) / n) if dur else 0.0
        p = os.path.join(out_dir, f"f{i}.jpg")
        try:
            _run(["ffmpeg", "-y", "-ss", f"{t:.2f}", "-i", path, "-frames:v", "1",
                  "-vf", "scale=720:-2", "-q:v", "5", p], timeout=120)
            with open(p, "rb") as fh:
                frames.append("data:image/jpeg;base64," + base64.b64encode(fh.read()).decode())
        except Exception as e:
            print(f"[yt] frame {i} failed: {e}")
    return frames


def _extract_audio(path, out_dir, max_secs=480):
    p = os.path.join(out_dir, "a.mp3")
    _run(["ffmpeg", "-y", "-i", path, "-t", str(max_secs), "-vn", "-ac", "1", "-ar", "16000",
          "-b:a", "32k", p], timeout=300)
    return p if os.path.exists(p) and os.path.getsize(p) > 2000 else None


# ------------------------------------------------------------------ Drive
def _list_drive_videos(conn, folder_id, recursive=True, limit=2000):
    drive = _svc(conn, "drive", "v3")
    queue, seen, out = [folder_id], set(), []
    while queue and len(out) < limit and len(seen) < 60:
        fid = queue.pop(0)
        if fid in seen:
            continue
        seen.add(fid)
        page = None
        while True:
            q = (f"'{fid}' in parents and trashed=false and "
                 "(mimeType contains 'video/' or mimeType='application/vnd.google-apps.folder')")
            resp = _guard(conn, lambda: drive.files().list(
                q=q, pageSize=200, pageToken=page, orderBy="createdTime desc",
                fields="nextPageToken, files(id,name,mimeType,size,createdTime)",
                supportsAllDrives=True, includeItemsFromAllDrives=True).execute())
            for f in resp.get("files", []):
                if f["mimeType"] == "application/vnd.google-apps.folder":
                    if recursive:
                        queue.append(f["id"])
                else:
                    out.append(f)
            page = resp.get("nextPageToken")
            if not page or len(out) >= limit:
                break
    return out


def _download(conn, file_id, work, name):
    from googleapiclient.http import MediaIoBaseDownload
    drive = _svc(conn, "drive", "v3")
    ext = os.path.splitext(name or "")[1][:8] or ".mp4"
    path = os.path.join(work, "src" + ext)
    req = drive.files().get_media(fileId=file_id, supportsAllDrives=True)
    with open(path, "wb") as fh:
        dl = MediaIoBaseDownload(fh, req, chunksize=32 * 1024 * 1024)
        done = False
        while not done:
            _, done = _guard(conn, lambda: dl.next_chunk(num_retries=3))
            _lock_renew()
    return path


# ------------------------------------------------------------------ pipeline
def _ctx(a):
    lib = lib_col.find_one({"_id": _oid(a.get("libraryId"))})
    ch = conn_col.find_one({"_id": _oid(a.get("connectionId"))})
    rd = conn_col.find_one({"_id": _oid((lib or {}).get("connectionId"))}) if lib else None
    if not (lib and ch and rd):
        raise RuntimeError("This route is missing its library or channel")
    if ch.get("status") != "active" or rd.get("status") != "active":
        raise NeedsReauth("Reconnect the channel / Drive account used by this route")
    return lib, ch, rd


def sync_automation(a):
    lib, _ch, rd = _ctx(a)
    files = _list_drive_videos(rd, lib["folderId"], a.get("recursive", True))
    after = None if a.get("backfill", True) else a.get("createdAt")
    added, now = 0, datetime.utcnow()
    for f in files:
        ct = _drive_dt(f.get("createdTime"))
        if after and ct < after:
            continue
        try:
            queue_col.insert_one({
                "automationId": str(a["_id"]), "libraryId": a["libraryId"], "connectionId": a["connectionId"],
                "fileId": f["id"], "fileName": f.get("name", ""), "mimeType": f.get("mimeType", ""),
                "size": int(f.get("size") or 0), "driveCreatedAt": ct, "status": "queued",
                "title": "", "description": "", "tags": [], "hashtags": [], "attempts": 0,
                "createdAt": now, "updatedAt": now})
            added += 1
        except DuplicateKeyError:
            pass
    auto_col.update_one({"_id": a["_id"]}, {"$set": {
        "lastSyncAt": now, "lastSyncError": None, "lastSyncFound": len(files), "lastSyncAdded": added}})
    return added


def _sync_due():
    now = datetime.utcnow()
    for a in auto_col.find({"$or": [{"active": True}, {"syncNow": True}]}):
        last = a.get("lastSyncAt")
        every = max(5, int(a.get("syncMinutes") or 30))
        due = a.get("syncNow") or not isinstance(last, datetime) or (now - last) >= timedelta(minutes=every)
        if not due:
            continue
        auto_col.update_one({"_id": a["_id"]}, {"$unset": {"syncNow": ""}})
        try:
            n = sync_automation(a)
            if n:
                print(f"[yt] '{a.get('name')}': {n} new video(s) queued")
        except Exception as e:
            print(f"[yt] sync failed for '{a.get('name')}': {e}")
            auto_col.update_one({"_id": a["_id"]}, {"$set": {"lastSyncAt": now, "lastSyncError": str(e)[:250]}})


def _upload_allowed(a, now):
    if _quota_paused_until():
        return False
    h = get_ist_now().hour
    if not (int(a.get("windowStart", 9)) <= h < int(a.get("windowEnd", 22))):
        return False
    aid = str(a["_id"])
    if queue_col.count_documents({"automationId": aid, "status": "done",
                                  "uploadedAt": {"$gte": _ist_day_start_utc()}}) >= int(a.get("dailyLimit", 3)):
        return False
    if _uploaded_today_global() >= GLOBAL_DAILY_CAP:
        return False
    last = queue_col.find_one({"automationId": aid, "status": "done"}, sort=[("uploadedAt", -1)])
    if last and isinstance(last.get("uploadedAt"), datetime):
        if now - last["uploadedAt"] < timedelta(minutes=int(a.get("gapMinutes", 60))):
            return False
    return True


def _claim_next_job():
    now = datetime.utcnow()
    autos = list(auto_col.find({"active": True}))
    for a in autos:                                   # 1) uploads first
        try:
            _ctx(a)
        except Exception:
            continue
        if not _upload_allowed(a, now):
            continue
        job = queue_col.find_one_and_update(
            {"automationId": str(a["_id"]), "status": "approved"},
            {"$set": {"status": "uploading", "startedAt": now, "updatedAt": now, "progress": 0}},
            sort=[("driveCreatedAt", 1)], return_document=ReturnDocument.AFTER)
        if job:
            return "upload", job
    for a in autos:                                   # 2) then AI analysis (limited look-ahead)
        try:
            _ctx(a)
        except Exception:
            continue
        aid = str(a["_id"])
        ahead = queue_col.count_documents({"automationId": aid,
                                           "status": {"$in": ["review", "approved", "analyzing"]}})
        if ahead >= max(3, int(a.get("dailyLimit", 3)) * 2):
            continue
        job = queue_col.find_one_and_update(
            {"automationId": aid, "status": "queued"},
            {"$set": {"status": "analyzing", "startedAt": now, "updatedAt": now}},
            sort=[("driveCreatedAt", 1)], return_document=ReturnDocument.AFTER)
        if job:
            return "analyze", job
    return None, None


def _analyze(job):
    a = auto_col.find_one({"_id": _oid(job["automationId"])})
    _lib, _ch, rd = _ctx(a)
    work = os.path.join(WORK_DIR, str(job["_id"]))
    os.makedirs(work, exist_ok=True)
    try:
        path = _download(rd, job["fileId"], work, job.get("fileName"))
        dur, w, h, has_audio = _probe(path)
        vertical = h > w
        is_short = vertical and dur <= 180
        frames = _extract_frames(path, dur, work)
        audio = None
        if has_audio:
            try:
                audio = _extract_audio(path, work)
            except Exception as e:
                print(f"[yt] audio extract failed: {e}")
        try:
            os.remove(path)                             # big file no longer needed
        except Exception:
            pass

        transcript = ""
        if audio:
            try:
                transcript = _transcribe(audio)
            except Exception as e:
                print(f"[yt] transcription failed (continuing with vision only): {e}")
        if transcript.lower().startswith("[no speech"):
            transcript = ""
        if not frames and not transcript:
            raise RuntimeError("Could not read this video (no frames and no audio)")

        recent = [d.get("title", "") for d in queue_col.find(
            {"connectionId": job["connectionId"], "status": "done"}, {"title": 1}
        ).sort("uploadedAt", -1).limit(15)]

        meta = _clean_meta(_generate_meta(frames, transcript, dur, vertical, a, recent,
                                          job.get("fileName", ""), is_short), a, is_short)
        queue_col.update_one({"_id": job["_id"]}, {"$set": {
            **meta, "transcript": transcript[:4000], "duration": int(dur), "vertical": vertical,
            "status": "approved" if a.get("mode") == "auto" else "review",
            "error": None, "updatedAt": datetime.utcnow()}})
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _upload(job):
    from googleapiclient.http import MediaFileUpload
    a = auto_col.find_one({"_id": _oid(job["automationId"])})
    _lib, ch, rd = _ctx(a)
    work = os.path.join(WORK_DIR, str(job["_id"]))
    os.makedirs(work, exist_ok=True)
    try:
        path = _download(rd, job["fileId"], work, job.get("fileName"))
        yt = _svc(ch, "youtube", "v3")
        body = {
            "snippet": {"title": job["title"], "description": job.get("description", ""),
                        "tags": job.get("tags") or [], "categoryId": str(a.get("categoryId") or "22")},
            "status": {"privacyStatus": a.get("privacy", "private"),
                       "selfDeclaredMadeForKids": bool(a.get("madeForKids", False))},
        }
        media = MediaFileUpload(path, chunksize=8 * 1024 * 1024, resumable=True,
                                mimetype=job.get("mimeType") or "video/*")
        req = yt.videos().insert(part="snippet,status", body=body, media_body=media)
        resp, last = None, -1
        while resp is None:
            status, resp = _guard(ch, lambda: req.next_chunk(num_retries=3))
            _lock_renew()
            if status:
                pct = int(status.progress() * 100)
                if pct != last:
                    last = pct
                    queue_col.update_one({"_id": job["_id"]}, {"$set": {"progress": pct, "updatedAt": datetime.utcnow()}})
        vid = resp["id"]
        queue_col.update_one({"_id": job["_id"]}, {"$set": {
            "status": "done", "videoId": vid, "url": f"https://youtu.be/{vid}", "progress": 100,
            "error": None, "uploadedAt": datetime.utcnow(), "updatedAt": datetime.utcnow()}})
        print(f"[yt] uploaded '{job['title']}' -> https://youtu.be/{vid}")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _run_job(kind, job):
    jid = job["_id"]
    revert = "queued" if kind == "analyze" else "approved"
    try:
        (_analyze if kind == "analyze" else _upload)(job)
    except NeedsReauth as e:
        queue_col.update_one({"_id": jid}, {"$set": {"status": revert, "error": str(e), "updatedAt": datetime.utcnow()}})
    except Exception as e:
        if _is_quota_error(e):
            until = _pt_day_start_utc() + timedelta(days=1)
            state_col.update_one({"_id": "state"}, {"$set": {"quotaPausedUntil": until}}, upsert=True)
            queue_col.update_one({"_id": jid}, {"$set": {"status": revert, "error": "YouTube daily quota used up - resumes after reset",
                                                         "updatedAt": datetime.utcnow()}})
        else:
            traceback.print_exc()
            queue_col.update_one({"_id": jid}, {"$set": {"status": "failed", "error": str(e)[:300],
                                                         "updatedAt": datetime.utcnow()}, "$inc": {"attempts": 1}})


def _worker_loop():
    print("[yt] worker started")
    time.sleep(20)
    while True:
        try:
            if not _lock_acquire():
                time.sleep(30)
                continue
            now = datetime.utcnow()
            stale = now - timedelta(minutes=45)
            queue_col.update_many({"status": "analyzing", "updatedAt": {"$lt": stale}},
                                  {"$set": {"status": "queued", "updatedAt": now}})
            queue_col.update_many({"status": "uploading", "updatedAt": {"$lt": stale}},
                                  {"$set": {"status": "failed", "updatedAt": now,
                                            "error": "Interrupted during upload - check the channel before retrying"}})
            _sync_due()
            kind, job = _claim_next_job()
            if not job:
                time.sleep(20)
                continue
            _run_job(kind, job)
            time.sleep(3)
        except Exception:
            traceback.print_exc()
            time.sleep(30)


# ------------------------------------------------------------------ register
def register(g):
    globals().update({k: g[k] for k in NEEDED})
    global conn_col, lib_col, auto_col, queue_col, state_col
    conn_col, lib_col = db["ytConnections"], db["ytLibraries"]
    auto_col, queue_col, state_col = db["ytAutomations"], db["ytQueue"], db["ytState"]
    try:
        queue_col.create_index([("automationId", 1), ("fileId", 1)], unique=True)
        queue_col.create_index([("status", 1), ("driveCreatedAt", 1)])
        queue_col.create_index("connectionId")
        conn_col.create_index("channelId", unique=True)
    except Exception as e:
        print(f"[yt] index warning: {e}")

    def _admin():
        if session.get("role") != "admin":
            return jsonify({"success": False, "message": "Admin only"}), 403

    def _fail(msg, code=400):
        return jsonify({"success": False, "message": msg}), code

    # ---------- page ----------
    @app.route("/yt-studio")
    def yt_studio_page():
        if session.get("role") != "admin":
            return redirect("/")
        return render_template("yt_studio.html", employee_name=session.get("employee_name"),
                               role=session.get("role"))

    # ---------- overview / setup checklist ----------
    @app.route("/api/yt/overview")
    def yt_overview():
        denied = _admin()
        if denied:
            return denied
        now = datetime.utcnow()
        counts = {r["_id"]: r["c"] for r in queue_col.aggregate([{"$group": {"_id": "$status", "c": {"$sum": 1}}}])}
        lock = system_locks_collection.find_one({"_id": LOCK_ID}) or {}
        paused = _quota_paused_until()
        try:
            import googleapiclient  # noqa
            deps = True
        except ImportError:
            deps = False
        return jsonify({
            "success": True,
            "channels": conn_col.count_documents({}), "libraries": lib_col.count_documents({}),
            "activeRoutes": auto_col.count_documents({"active": True}),
            "counts": counts, "uploadedToday": _uploaded_today_global(), "dailyCap": GLOBAL_DAILY_CAP,
            "quotaPausedUntil": format_ist(paused) if paused else None,
            "workerOnline": isinstance(lock.get("lockedUntil"), datetime) and lock["lockedUntil"] > now,
            "setup": {"google": bool(CLIENT_ID and CLIENT_SECRET), "openrouter": bool(LLM_API_KEY),
                      "ffmpeg": bool(shutil.which("ffmpeg") and shutil.which("ffprobe")), "packages": deps,
                      "redirectUri": REDIRECT_URI}
        })

    # ---------- OAuth ----------
    @app.route("/api/yt/oauth/start")
    def yt_oauth_start():
        if session.get("role") != "admin":
            return redirect("/")
        if not (CLIENT_ID and CLIENT_SECRET):
            return "GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET missing in .env", 500
        state = secrets.token_urlsafe(24)
        session["yt_oauth_state"] = state
        q = {"client_id": CLIENT_ID, "redirect_uri": REDIRECT_URI, "response_type": "code",
             "scope": " ".join(SCOPES), "access_type": "offline", "prompt": "consent select_account",
             "include_granted_scopes": "true", "state": state}
        return redirect(GOOGLE_AUTH_URL + "?" + urlencode(q))

    @app.route("/api/yt/oauth/callback")
    def yt_oauth_callback():
        if session.get("role") != "admin":
            return redirect("/")
        saved = session.pop("yt_oauth_state", "")
        if request.args.get("error"):
            return redirect("/yt-studio?err=" + quote(request.args["error"]))
        if not saved or not secrets.compare_digest(request.args.get("state", ""), saved):
            return redirect("/yt-studio?err=" + quote("Security check failed - try connecting again"))
        try:
            tk = requests.post(GOOGLE_TOKEN_URL, data={
                "code": request.args.get("code", ""), "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET,
                "redirect_uri": REDIRECT_URI, "grant_type": "authorization_code"}, timeout=30).json()
            if "access_token" not in tk:
                return redirect("/yt-studio?err=" + quote(tk.get("error_description") or tk.get("error") or "Token exchange failed"))
            granted = tk.get("scope", "")
            if not all(s in granted for s in REQUIRED_SCOPES):
                return redirect("/yt-studio?err=" + quote("Please tick ALL permission boxes on Google's screen (YouTube upload + Drive)"))

            hdr = {"Authorization": "Bearer " + tk["access_token"]}
            email = (requests.get("https://www.googleapis.com/oauth2/v3/userinfo", headers=hdr, timeout=20).json() or {}).get("email", "")
            ch = requests.get("https://www.googleapis.com/youtube/v3/channels", headers=hdr, timeout=20,
                              params={"part": "snippet,statistics", "mine": "true"}).json()
            items = ch.get("items") or []
            if not items:
                return redirect("/yt-studio?err=" + quote("This Google account has no YouTube channel yet - create one on YouTube first"))
            it = items[0]
            snip = it.get("snippet", {})
            doc = {"channelId": it["id"], "channelTitle": snip.get("title", ""),
                   "channelThumb": ((snip.get("thumbnails") or {}).get("default") or {}).get("url", ""),
                   "customUrl": snip.get("customUrl", ""),
                   "subscribers": (it.get("statistics") or {}).get("subscriberCount", ""),
                   "googleEmail": email, "status": "active", "error": None, "updatedAt": datetime.utcnow()}
            existing = conn_col.find_one({"channelId": it["id"]})
            if tk.get("refresh_token"):
                doc["refreshToken"] = _enc(tk["refresh_token"])
            elif not existing:
                return redirect("/yt-studio?err=" + quote("Google did not return a refresh token - remove the app at myaccount.google.com/permissions and connect again"))
            if existing:
                conn_col.update_one({"_id": existing["_id"]}, {"$set": doc})
            else:
                doc.update({"connectedBy": session.get("employee_name"), "connectedAt": datetime.utcnow()})
                conn_col.insert_one(doc)
            return redirect("/yt-studio?connected=" + quote(doc["channelTitle"]))
        except Exception as e:
            traceback.print_exc()
            return redirect("/yt-studio?err=" + quote(str(e)[:200]))

    # ---------- channels ----------
    @app.route("/api/yt/connections")
    def yt_connections():
        denied = _admin()
        if denied:
            return denied
        used = {r["_id"]: r["c"] for r in queue_col.aggregate([
            {"$match": {"status": "done"}}, {"$group": {"_id": "$connectionId", "c": {"$sum": 1}}}])}
        data = [{"id": str(c["_id"]), "channelId": c.get("channelId"), "title": c.get("channelTitle"),
                 "thumb": c.get("channelThumb"), "email": c.get("googleEmail"), "status": c.get("status"),
                 "subscribers": c.get("subscribers"), "customUrl": c.get("customUrl"),
                 "uploads": used.get(str(c["_id"]), 0)} for c in conn_col.find().sort("channelTitle", 1)]
        return jsonify({"success": True, "data": data})

    @app.route("/api/yt/connections/<cid>", methods=["DELETE"])
    def yt_connection_delete(cid):
        denied = _admin()
        if denied:
            return denied
        oid = _oid(cid)
        c = conn_col.find_one({"_id": oid}) if oid else None
        if not c:
            return _fail("Channel not found", 404)
        if lib_col.count_documents({"connectionId": cid}) or auto_col.count_documents({"connectionId": cid}):
            return _fail("Remove the libraries / routes that use this channel first", 409)
        try:
            requests.post(GOOGLE_REVOKE_URL, params={"token": _dec(c["refreshToken"])}, timeout=10)
        except Exception:
            pass
        conn_col.delete_one({"_id": oid})
        return jsonify({"success": True})

    # ---------- libraries ----------
    @app.route("/api/yt/libraries", methods=["GET", "POST"])
    def yt_libraries():
        denied = _admin()
        if denied:
            return denied
        if request.method == "GET":
            uses = {r["_id"]: r["c"] for r in auto_col.aggregate([{"$group": {"_id": "$libraryId", "c": {"$sum": 1}}}])}
            readers = {str(c["_id"]): c.get("channelTitle") for c in conn_col.find({}, {"channelTitle": 1})}
            return jsonify({"success": True, "data": [
                {"id": str(l["_id"]), "name": l.get("name"), "folderId": l.get("folderId"),
                 "folderName": l.get("folderName"), "connectionId": l.get("connectionId"),
                 "readerName": readers.get(l.get("connectionId"), "?"), "routes": uses.get(str(l["_id"]), 0)}
                for l in lib_col.find().sort("name", 1)]})
        d = request.json or {}
        fid = _folder_id(d.get("folderUrl"))
        conn = conn_col.find_one({"_id": _oid(d.get("connectionId"))})
        if not fid:
            return _fail("Paste a valid Google Drive folder link")
        if not conn:
            return _fail("Choose which connected Google account can read this folder")
        try:
            drive = _svc(conn, "drive", "v3")
            meta = _guard(conn, lambda: drive.files().get(fileId=fid, fields="id,name,mimeType",
                                                         supportsAllDrives=True).execute())
        except NeedsReauth as e:
            return _fail(str(e), 409)
        except Exception as e:
            return _fail(f"Google Drive can't open this folder with that account: {str(e)[:160]}")
        if meta.get("mimeType") != "application/vnd.google-apps.folder":
            return _fail("That link is a file, not a folder")
        res = lib_col.insert_one({"name": (d.get("name") or meta.get("name") or "Library").strip()[:80],
                                  "folderId": fid, "folderName": meta.get("name"),
                                  "connectionId": str(conn["_id"]), "createdAt": datetime.utcnow()})
        return jsonify({"success": True, "id": str(res.inserted_id)})

    @app.route("/api/yt/libraries/<lid>/scan")
    def yt_library_scan(lid):
        denied = _admin()
        if denied:
            return denied
        lib = lib_col.find_one({"_id": _oid(lid)})
        conn = conn_col.find_one({"_id": _oid((lib or {}).get("connectionId"))}) if lib else None
        if not (lib and conn):
            return _fail("Library not found", 404)
        try:
            files = _list_drive_videos(conn, lib["folderId"], True, limit=500)
        except NeedsReauth as e:
            return _fail(str(e), 409)
        except Exception as e:
            return _fail(str(e)[:200], 500)
        return jsonify({"success": True, "count": len(files), "sample": [f.get("name") for f in files[:6]]})

    @app.route("/api/yt/libraries/<lid>", methods=["DELETE"])
    def yt_library_delete(lid):
        denied = _admin()
        if denied:
            return denied
        if auto_col.count_documents({"libraryId": lid}):
            return _fail("Delete the routes that use this library first", 409)
        lib_col.delete_one({"_id": _oid(lid)})
        return jsonify({"success": True})

    # ---------- routes (automations) ----------
    def _int(v, lo, hi, d):
        try:
            return max(lo, min(int(v), hi))
        except (TypeError, ValueError):
            return d

    def _auto_view(a, counts, libs, chans):
        aid = str(a["_id"])
        ls = a.get("lastSyncAt")
        return {"id": aid, "name": a.get("name"), "libraryId": a.get("libraryId"),
                "libraryName": libs.get(a.get("libraryId"), "?"), "connectionId": a.get("connectionId"),
                "channelTitle": chans.get(a.get("connectionId"), "?"), "mode": a.get("mode", "review"),
                "privacy": a.get("privacy", "private"), "dailyLimit": a.get("dailyLimit", 3),
                "gapMinutes": a.get("gapMinutes", 60), "windowStart": a.get("windowStart", 9),
                "windowEnd": a.get("windowEnd", 22), "categoryId": a.get("categoryId", "22"),
                "language": a.get("language", ""), "notes": a.get("notes", ""),
                "defaultTags": a.get("defaultTags", ""), "signature": a.get("signature", ""),
                "madeForKids": bool(a.get("madeForKids")), "backfill": a.get("backfill", True),
                "recursive": a.get("recursive", True), "active": bool(a.get("active")),
                "lastSync": format_ist(ls) if isinstance(ls, datetime) else None,
                "lastSyncError": a.get("lastSyncError"), "lastSyncFound": a.get("lastSyncFound"),
                "counts": counts.get(aid, {})}

    @app.route("/api/yt/automations", methods=["GET", "POST"])
    def yt_automations():
        denied = _admin()
        if denied:
            return denied
        if request.method == "GET":
            counts = {}
            for r in queue_col.aggregate([{"$group": {"_id": {"a": "$automationId", "s": "$status"}, "c": {"$sum": 1}}}]):
                counts.setdefault(r["_id"]["a"], {})[r["_id"]["s"]] = r["c"]
            libs = {str(l["_id"]): l.get("name") for l in lib_col.find({}, {"name": 1})}
            chans = {str(c["_id"]): c.get("channelTitle") for c in conn_col.find({}, {"channelTitle": 1})}
            return jsonify({"success": True, "data": [_auto_view(a, counts, libs, chans)
                                                      for a in auto_col.find().sort("createdAt", -1)]})
        d = request.json or {}
        if not lib_col.find_one({"_id": _oid(d.get("libraryId"))}):
            return _fail("Choose a library")
        if not conn_col.find_one({"_id": _oid(d.get("connectionId"))}):
            return _fail("Choose a channel")
        name = (d.get("name") or "").strip()[:80]
        if not name:
            return _fail("Give the route a name")
        privacy = d.get("privacy") if d.get("privacy") in ("private", "unlisted", "public") else "private"
        fields = {
            "name": name, "libraryId": str(d["libraryId"]), "connectionId": str(d["connectionId"]),
            "mode": "auto" if d.get("mode") == "auto" else "review", "privacy": privacy,
            "dailyLimit": _int(d.get("dailyLimit"), 1, 50, 3), "gapMinutes": _int(d.get("gapMinutes"), 0, 1440, 60),
            "windowStart": _int(d.get("windowStart"), 0, 23, 9), "windowEnd": _int(d.get("windowEnd"), 1, 24, 22),
            "categoryId": str(d.get("categoryId") or "22"), "language": (d.get("language") or "").strip()[:40],
            "notes": (d.get("notes") or "").strip()[:2000], "defaultTags": (d.get("defaultTags") or "").strip()[:300],
            "signature": (d.get("signature") or "").strip()[:1500], "madeForKids": bool(d.get("madeForKids")),
            "backfill": bool(d.get("backfill", True)), "recursive": bool(d.get("recursive", True)),
            "updatedAt": datetime.utcnow()}
        if d.get("id"):
            auto_col.update_one({"_id": _oid(d["id"])}, {"$set": fields})
            return jsonify({"success": True, "id": d["id"]})
        fields.update({"active": True, "createdAt": datetime.utcnow(), "syncNow": True,
                       "createdBy": session.get("employee_name")})
        return jsonify({"success": True, "id": str(auto_col.insert_one(fields).inserted_id)})

    @app.route("/api/yt/automations/<aid>/<action>", methods=["POST"])
    def yt_automation_action(aid, action):
        denied = _admin()
        if denied:
            return denied
        a = auto_col.find_one({"_id": _oid(aid)})
        if not a:
            return _fail("Route not found", 404)
        if action == "toggle":
            auto_col.update_one({"_id": a["_id"]}, {"$set": {"active": not a.get("active")}})
        elif action == "sync":
            auto_col.update_one({"_id": a["_id"]}, {"$set": {"syncNow": True}})
        else:
            return _fail("Unknown action")
        return jsonify({"success": True})

    @app.route("/api/yt/automations/<aid>", methods=["DELETE"])
    def yt_automation_delete(aid):
        denied = _admin()
        if denied:
            return denied
        auto_col.delete_one({"_id": _oid(aid)})
        queue_col.delete_many({"automationId": aid, "status": {"$ne": "done"}})
        return jsonify({"success": True})

    # ---------- queue ----------
    @app.route("/api/yt/queue")
    def yt_queue():
        denied = _admin()
        if denied:
            return denied
        aid, status = request.args.get("automationId", ""), request.args.get("status", "")
        base = {"automationId": aid} if aid else {}
        counts = {r["_id"]: r["c"] for r in queue_col.aggregate(
            [{"$match": base}, {"$group": {"_id": "$status", "c": {"$sum": 1}}}])}
        q = dict(base)
        if status and status != "all":
            q["status"] = status
        sort = [("uploadedAt", -1)] if status == "done" else [("driveCreatedAt", 1)]
        autos = {str(a["_id"]): a.get("name") for a in auto_col.find({}, {"name": 1})}
        chans = {str(c["_id"]): c.get("channelTitle") for c in conn_col.find({}, {"channelTitle": 1})}
        out = []
        for d in queue_col.find(q, {"transcript": 0}).sort(sort).limit(150):
            up = d.get("uploadedAt")
            out.append({"id": str(d["_id"]), "fileName": d.get("fileName"), "status": d.get("status"),
                        "title": d.get("title", ""), "description": d.get("description", ""),
                        "tags": d.get("tags", []), "hashtags": d.get("hashtags", []),
                        "duration": d.get("duration"), "vertical": d.get("vertical"),
                        "sizeMB": round((d.get("size") or 0) / 1048576, 1), "progress": d.get("progress", 0),
                        "error": d.get("error"), "url": d.get("url"),
                        "route": autos.get(d.get("automationId"), "?"), "channel": chans.get(d.get("connectionId"), "?"),
                        "uploadedAt": format_ist(up) if isinstance(up, datetime) else None})
        return jsonify({"success": True, "counts": counts, "data": out})

    @app.route("/api/yt/queue/<qid>/<action>", methods=["POST"])
    def yt_queue_action(qid, action):
        denied = _admin()
        if denied:
            return denied
        job = queue_col.find_one({"_id": _oid(qid)})
        if not job:
            return _fail("Not found", 404)
        st, now, d = job.get("status"), datetime.utcnow(), (request.json or {})

        def setst(new, extra=None, allowed=None):
            if allowed and st not in allowed:
                return _fail(f"Can't do that while the video is '{st}'", 409)
            f = {"status": new, "updatedAt": now, "error": None}
            f.update(extra or {})
            queue_col.update_one({"_id": job["_id"]}, {"$set": f})
            return jsonify({"success": True})

        if action in ("update", "save-approve"):
            if st not in ("review", "approved", "failed"):
                return _fail(f"Can't edit while '{st}'", 409)
            title = re.sub(r"[<>]", "", str(d.get("title") or "")).strip()[:100]
            if not title:
                return _fail("Title can't be empty")
            desc = re.sub(r"[<>]", "", str(d.get("description") or "")).strip().encode("utf-8")[:4900].decode("utf-8", "ignore")
            tags = d.get("tags")
            if isinstance(tags, str):
                tags = [t.strip() for t in tags.split(",")]
            tags = [re.sub(r'[<>,"]', "", t).strip() for t in (tags or []) if str(t).strip()][:30]
            new_status = "approved" if action == "save-approve" else ("review" if st == "failed" else st)
            return setst(new_status, {"title": title, "description": desc, "tags": tags})
        if action == "approve":
            return setst("approved", allowed=("review", "failed")) if job.get("title") else _fail("No title yet")
        if action == "skip":
            return setst("skipped", allowed=("queued", "review", "approved", "failed"))
        if action == "retry":
            return setst("approved" if job.get("title") else "queued", allowed=("failed", "skipped"))
        if action == "regenerate":
            return setst("queued", {"title": "", "description": "", "tags": [], "hashtags": []},
                         allowed=("review", "approved", "failed"))
        return _fail("Unknown action")

    @app.route("/api/yt/queue/approve-all", methods=["POST"])
    def yt_queue_approve_all():
        denied = _admin()
        if denied:
            return denied
        aid = (request.json or {}).get("automationId")
        q = {"status": "review", "title": {"$ne": ""}}
        if aid:
            q["automationId"] = aid
        r = queue_col.update_many(q, {"$set": {"status": "approved", "updatedAt": datetime.utcnow()}})
        return jsonify({"success": True, "approved": r.modified_count})

    # ---------- worker ----------
    if os.environ.get("WERKZEUG_RUN_MAIN") == "true" or not app.debug:
        threading.Thread(target=_worker_loop, daemon=True, name="yt-worker").start()
        print("[yt] worker thread launched")