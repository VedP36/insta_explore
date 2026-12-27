import os
import re
import shutil
import subprocess
import tempfile
import time
import requests
import instaloader
from flask import Flask, request, jsonify, Response, send_from_directory, stream_with_context
from flask_cors import CORS
from urllib.parse import quote, urlparse, urljoin, parse_qs, unquote

app = Flask(__name__)
CORS(app)
loader = instaloader.Instaloader()

def configure_ig_session(instaloader_instance):
    raw_sessionid = (os.environ.get("IG_SESSIONID") or "").strip()
    if not raw_sessionid:
        return False

    sessionid = unquote(raw_sessionid)
    csrftoken = (os.environ.get("IG_CSRFTOKEN") or "").strip()
    ds_user_id = (os.environ.get("IG_DS_USER_ID") or "").strip()
    username = (os.environ.get("IG_USERNAME") or "").strip().lstrip("@")

    if not ds_user_id and ":" in sessionid:
        candidate = sessionid.split(":", 1)[0]
        if candidate.isdigit():
            ds_user_id = candidate

    cookies = instaloader_instance.context._session.cookies
    cookies.set("sessionid", sessionid, domain=".instagram.com", path="/")
    if ds_user_id:
        cookies.set("ds_user_id", ds_user_id, domain=".instagram.com", path="/")
    if csrftoken:
        cookies.set("csrftoken", csrftoken, domain=".instagram.com", path="/")
        instaloader_instance.context._session.headers["X-CSRFToken"] = csrftoken

    instaloader_instance.context.username = username or ds_user_id or "session_user"
    return True

IG_SESSION_CONFIGURED = configure_ig_session(loader)

SHORTCODE_RE = re.compile(r"(?<!/share)/(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)")
SHARE_RE = re.compile(r"/share/(?:(?:p|reel|reels)/)?([A-Za-z0-9_-]+)")
USERNAME_RE = re.compile(r"^[A-Za-z0-9._]{1,30}$")
LANG_CODE_RE = re.compile(r"^[a-zA-Z]{2,3}(?:-[a-zA-Z]{2,4})?$")
PROFILE_CACHE_TTL = 600
_profile_cache = {}

def proxy_url_for(media_url):
    return f"/api/proxy?url={quote(media_url, safe='')}"

def safe_attr(obj, attr, default=None):
    try:
        return getattr(obj, attr)
    except Exception:
        return default

def chunk_text(text, max_len=3800):
    if len(text) <= max_len:
        return [text]
    chunks = []
    current = ""
    for line in text.splitlines(keepends=True):
        if len(current) + len(line) <= max_len:
            current += line
        else:
            if current:
                chunks.append(current)
                current = ""
            while len(line) > max_len:
                chunks.append(line[:max_len])
                line = line[max_len:]
            current = line
    if current:
        chunks.append(current)
    return chunks

def is_instagram_url(url):
    parsed = urlparse(url)
    hostname = (parsed.hostname or "").lower()
    return parsed.scheme in ("http", "https") and (
        hostname == "instagram.com" or hostname.endswith(".instagram.com")
    )

def extract_shortcode_from_text(url):
    parsed = urlparse(url)
    match = SHORTCODE_RE.search(parsed.path)
    if match:
        return match.group(1)
    next_values = parse_qs(parsed.query).get("next", [])
    for next_url in next_values:
        match = SHORTCODE_RE.search(unquote(next_url))
        if match:
            return match.group(1)
    return None

def resolve_share_url(url, max_hops=5):
    current = url
    for _ in range(max_hops):
        if not is_instagram_url(current):
            return None
        r = requests.get(
            current,
            allow_redirects=False,
            timeout=15,
            stream=True,
        )
        try:
            location = r.headers.get("Location")
            if not location:
                return None
            next_url = urljoin(current, location)
            if not is_instagram_url(next_url):
                return None
            shortcode = extract_shortcode_from_text(next_url)
            if shortcode:
                return shortcode
            current = next_url
        finally:
            r.close()
    return None

def extract_shortcode(url):
    url = url.strip()
    if not is_instagram_url(url):
        return None
    shortcode = extract_shortcode_from_text(url)
    if shortcode:
        return shortcode
    if SHARE_RE.search(urlparse(url).path):
        return resolve_share_url(url)
    return None

@app.route("/")
def index():
    return send_from_directory(os.path.dirname(os.path.abspath(__file__)), "insta_downloader.html")

@app.route("/api/fetch", methods=["POST"])
def fetch_post():
    data = request.get_json() or {}
    url = (data.get("url") or "").strip()
    if not is_instagram_url(url):
        return jsonify({"error": "Invalid Instagram post or reel URL"}), 400
    is_share = bool(SHARE_RE.search(urlparse(url).path))
    try:
        shortcode = extract_shortcode(url)
    except requests.RequestException as e:
        return jsonify({"error": f"Failed to resolve Instagram share link: {e}"}), 502
    if not shortcode:
        if is_share:
            return jsonify({
                "error": (
                    "Could not resolve Instagram share link. "
                    "Open it in your browser and paste the full /p/ or /reel/ URL."
                )
            }), 400
        return jsonify({"error": "Invalid Instagram post or reel URL"}), 400

    try:
        post = instaloader.Post.from_shortcode(loader.context, shortcode)
        items = []
        if post.typename == "GraphSidecar":
            for node in post.get_sidecar_nodes():
                media_url = node.video_url if node.is_video else node.display_url
                items.append({
                    "type": "video" if node.is_video else "image",
                    "url": media_url,
                    "proxy_url": proxy_url_for(media_url)
                })
        else:
            media_url = post.video_url if post.is_video else post.url
            items.append({
                "type": "video" if post.is_video else "image",
                "url": media_url,
                "proxy_url": proxy_url_for(media_url)
            })

        owner_info = None
        try:
            owner_profile = post.owner_profile
            owner_node = getattr(owner_profile, "_node", {}) or {}
            username = owner_node.get("username") or safe_attr(owner_profile, "username")
            if username:
                pic_url = owner_node.get("profile_pic_url") or owner_node.get("profile_pic_url_hd")
                owner_info = {
                    "username": username,
                    "full_name": owner_node.get("full_name") or "",
                    "profile_url": f"https://www.instagram.com/{username}/",
                    "is_verified": owner_node.get("is_verified"),
                    "is_private": owner_node.get("is_private"),
                    "profile_pic_url": pic_url,
                    "proxy_pic_url": proxy_url_for(pic_url) if pic_url else None,
                }
        except Exception:
            owner_info = None

        date_utc = safe_attr(post, "date_utc")
        meta = {
            "likes": safe_attr(post, "likes"),
            "comments": safe_attr(post, "comments"),
            "date_utc": date_utc.isoformat() + "Z" if date_utc else None,
            "typename": safe_attr(post, "typename"),
            "is_video": bool(safe_attr(post, "is_video", False)),
        }

        return jsonify({
            "shortcode": shortcode,
            "post_url": f"https://www.instagram.com/p/{shortcode}/",
            "caption": post.caption or "",
            "items": items,
            "owner": owner_info,
            "meta": meta,
        })
    except instaloader.exceptions.LoginRequiredException:
        if IG_SESSION_CONFIGURED:
            return jsonify({
                "error": (
                    "Instagram redirected to login — your session cookie may be expired or flagged. "
                    "Update IG_SESSIONID (and IG_CSRFTOKEN) in Render Environment Variables."
                )
            }), 401
        return jsonify({
            "error": (
                "Instagram redirected to login from this server IP. "
                "Add IG_SESSIONID (from a secondary account) in Render Environment Variables."
            )
        }), 401
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/profile/<username>")
def fetch_profile(username):
    username = username.strip().lstrip("@")
    if not USERNAME_RE.match(username):
        return jsonify({"error": "Invalid Instagram username"}), 400

    cache_key = username.lower()
    cached = _profile_cache.get(cache_key)
    if cached and (time.time() - cached["ts"]) < PROFILE_CACHE_TTL:
        return jsonify(cached["data"])

    try:
        profile = instaloader.Profile.from_username(loader.context, username)
        pic_url = safe_attr(profile, "profile_pic_url")
        data = {
            "username": safe_attr(profile, "username", username),
            "full_name": safe_attr(profile, "full_name") or "",
            "biography": safe_attr(profile, "biography") or "",
            "is_verified": bool(safe_attr(profile, "is_verified", False)),
            "is_private": bool(safe_attr(profile, "is_private", False)),
            "followers": safe_attr(profile, "followers"),
            "followees": safe_attr(profile, "followees"),
            "mediacount": safe_attr(profile, "mediacount"),
            "external_url": safe_attr(profile, "external_url"),
            "profile_pic_url": pic_url,
            "proxy_pic_url": proxy_url_for(pic_url) if pic_url else None,
            "profile_url": f"https://www.instagram.com/{username}/",
        }
        _profile_cache[cache_key] = {"ts": time.time(), "data": data}
        return jsonify(data)
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/translate", methods=["POST"])
def translate_caption():
    body = request.get_json() or {}
    text = body.get("text", "")
    target = (body.get("target") or "en").strip()
    source = (body.get("source") or "auto").strip()

    if not isinstance(text, str) or not text.strip():
        return jsonify({"error": "No caption text to translate"}), 400
    if not LANG_CODE_RE.match(target):
        return jsonify({"error": "Invalid target language code"}), 400
    if source != "auto" and not LANG_CODE_RE.match(source):
        source = "auto"

    try:
        translated_parts = []
        detected_lang = None
        for chunk in chunk_text(text):
            r = requests.post(
                "https://translate.googleapis.com/translate_a/single",
                params={"client": "gtx", "sl": source, "tl": target, "dt": "t"},
                data={"q": chunk},
                timeout=15,
            )
            r.raise_for_status()
            payload = r.json()
            if payload and payload[0]:
                translated_parts.append("".join(seg[0] for seg in payload[0] if seg and seg[0]))
            if detected_lang is None and len(payload) > 2:
                detected_lang = payload[2]
        return jsonify({
            "translated": "".join(translated_parts),
            "detected_lang": detected_lang,
            "target_lang": target,
        })
    except requests.RequestException as e:
        return jsonify({"error": f"Translation service failed: {e}"}), 502
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/healthz")
def healthz():
    return jsonify({
        "status": "ok",
        "auth_configured": IG_SESSION_CONFIGURED,
        "ffmpeg_available": bool(get_ffmpeg_bin()),
    }), 200

MAX_MEDIA_BYTES = 150 * 1024 * 1024

def get_ffmpeg_bin():
    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return system_ffmpeg
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None

def safe_filename_stem(raw_name):
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", (raw_name or "").strip()).strip("._")
    return cleaned[:80] or "instagram_video"

@app.route("/api/media")
def download_media():
    media_url = (request.args.get("url") or "").strip()
    mode = (request.args.get("mode") or "full").strip().lower()
    stem = safe_filename_stem(request.args.get("name"))

    if not media_url:
        return jsonify({"error": "Missing url"}), 400
    parsed = urlparse(media_url)
    if parsed.scheme not in ("http", "https"):
        return jsonify({"error": "Invalid url"}), 400
    if mode not in ("full", "video", "audio"):
        return jsonify({"error": "Invalid mode. Use full, video, or audio."}), 400

    if mode == "full":
        try:
            r = requests.get(media_url, stream=True, timeout=30)
            if not r.ok:
                status_code = r.status_code
                r.close()
                return jsonify({"error": f"Upstream media error (HTTP {status_code})"}), 502
            headers = {"Content-Disposition": f'attachment; filename="{stem}.mp4"'}
            if r.headers.get("Content-Length"):
                headers["Content-Length"] = r.headers["Content-Length"]

            def stream_full():
                try:
                    for chunk in r.iter_content(chunk_size=65536):
                        if chunk:
                            yield chunk
                finally:
                    r.close()

            return Response(
                stream_with_context(stream_full()),
                status=200,
                content_type=r.headers.get("Content-Type", "video/mp4"),
                headers=headers,
            )
        except requests.RequestException as e:
            return jsonify({"error": f"Failed to download video: {e}"}), 502

    ffmpeg_bin = get_ffmpeg_bin()
    if not ffmpeg_bin:
        return jsonify({"error": "ffmpeg is not installed on this server (required for MP3 / video-only)."}), 503

    tmp_dir = tempfile.TemporaryDirectory(prefix="instagrab_")
    try:
        in_path = os.path.join(tmp_dir.name, "input.mp4")
        total_bytes = 0
        with requests.get(media_url, stream=True, timeout=60) as r:
            if not r.ok:
                tmp_dir.cleanup()
                return jsonify({"error": f"Upstream media error (HTTP {r.status_code})"}), 502
            with open(in_path, "wb") as f:
                for chunk in r.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    total_bytes += len(chunk)
                    if total_bytes > MAX_MEDIA_BYTES:
                        tmp_dir.cleanup()
                        return jsonify({"error": "Video exceeds the 150 MB processing limit."}), 413
                    f.write(chunk)

        if mode == "video":
            out_path = os.path.join(tmp_dir.name, "video_only.mp4")
            out_name = f"{stem}_video_only.mp4"
            content_type = "video/mp4"
            cmd = [
                ffmpeg_bin, "-y", "-i", in_path,
                "-c:v", "copy", "-an",
                "-movflags", "+faststart",
                out_path,
            ]
        else:
            out_path = os.path.join(tmp_dir.name, "audio.mp3")
            out_name = f"{stem}.mp3"
            content_type = "audio/mpeg"
            cmd = [
                ffmpeg_bin, "-y", "-i", in_path,
                "-vn", "-acodec", "libmp3lame", "-q:a", "2",
                out_path,
            ]

        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if proc.returncode != 0 or not os.path.exists(out_path) or os.path.getsize(out_path) == 0:
            stderr = (proc.stderr or "").lower()
            tmp_dir.cleanup()
            if mode == "audio" and ("does not contain any stream" in stderr or "output file does not contain" in stderr):
                return jsonify({"error": "This video does not have an audio track to extract."}), 422
            return jsonify({"error": f"ffmpeg failed to convert media ({mode})."}), 500

        out_size = os.path.getsize(out_path)
        headers = {
            "Content-Disposition": f'attachment; filename="{out_name}"',
            "Content-Length": str(out_size),
        }

        def stream_output():
            try:
                with open(out_path, "rb") as f:
                    while True:
                        chunk = f.read(65536)
                        if not chunk:
                            break
                        yield chunk
            finally:
                tmp_dir.cleanup()

        return Response(
            stream_with_context(stream_output()),
            status=200,
            content_type=content_type,
            headers=headers,
        )
    except requests.RequestException as e:
        tmp_dir.cleanup()
        return jsonify({"error": f"Failed to download video: {e}"}), 502
    except subprocess.TimeoutExpired:
        tmp_dir.cleanup()
        return jsonify({"error": "Media conversion timed out."}), 504
    except Exception as e:
        tmp_dir.cleanup()
        return jsonify({"error": str(e)}), 500

@app.route("/api/proxy")
def proxy_media():
    media_url = request.args.get("url")
    if not media_url:
        return "Missing url", 400
    parsed = urlparse(media_url)
    if parsed.scheme not in ("http", "https"):
        return "Invalid url", 400
    r = requests.get(media_url, stream=True, timeout=30)
    content_type = r.headers.get("Content-Type", "application/octet-stream")
    headers = {}
    if r.headers.get("Content-Length"):
        headers["Content-Length"] = r.headers["Content-Length"]

    def generate():
        try:
            for chunk in r.iter_content(chunk_size=65536):
                if chunk:
                    yield chunk
        finally:
            r.close()

    return Response(
        stream_with_context(generate()),
        status=r.status_code,
        content_type=content_type,
        headers=headers,
    )

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    debug = os.environ.get("FLASK_DEBUG", "1") == "1"
    app.run(host="0.0.0.0", port=port, debug=debug)