"""Captify FastAPI backend.

Accepts a video/audio upload or a Supabase video URL, extracts audio with FFmpeg,
transcribes it with Groq Whisper using word-level timestamps, and stores the
resulting transcript array in the Supabase `subtitles` table. It also burns the
studio captions into an MP4 with FFmpeg and uploads the render to Storage.
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlsplit
from urllib.request import Request as UrlRequest, urlopen

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from groq import Groq
import jwt
from jwt import PyJWKClient
from supabase import Client, create_client

from karaoke import burn_subtitles, write_ass

# --------------------------------------------------------------------------- #
# Local .env loader (no python-dotenv dependency)
# --------------------------------------------------------------------------- #


def load_local_env() -> None:
    """Load KEY=value pairs from a .env file beside this module.

    Existing process environment variables take precedence, so deployment
    platforms can still inject real secrets without editing the file.
    """

    env_path = Path(__file__).with_name(".env")
    if not env_path.exists():
        return

    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]

        if key and not os.environ.get(key):
            os.environ[key] = value


load_local_env()

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

STORAGE_BUCKET = os.environ.get("SUPABASE_STORAGE_BUCKET", "captify-videos")
# Prefer D:, but fall back to the system temp folder when that drive is absent.
RENDER_TEMP_ROOT = Path("D:/captify-tmp")
if not Path("D:/").exists():
    RENDER_TEMP_ROOT = Path(tempfile.gettempdir()) / "captify-tmp"
FRONTEND_ORIGINS = [
    origin.strip()
    for origin in os.environ.get(
        "FRONTEND_ORIGINS", "http://localhost:3000,http://127.0.0.1:3000"
    ).split(",")
    if origin.strip()
]

# These are the only styles gated by public.profiles.plan.
PRO_STYLES = {"cyber", "caveat", "pacifico", "bangers"}

# Applied to free-plan renders. Combined with the subtitles filter in karaoke.py.
FREE_WATERMARK = "drawtext=text='Made with Captify':x=10:y=10:fontsize=24:fontcolor=white@0.5"

@asynccontextmanager
async def lifespan(_: FastAPI):
    ensure_storage_bucket()
    yield


app = FastAPI(
    title="Captify Transcription API",
    version="1.0.0",
    description="FFmpeg + Groq Whisper transcription for Captify shorts.",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=FRONTEND_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

_groq_client: Groq | None = None
_supabase_client: Client | None = None
_jwk_clients: dict[str, PyJWKClient] = {}


def require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def normalize_supabase_url(url: str) -> str:
    """Accept both the project URL and the REST URL provided by Supabase."""

    cleaned = url.strip().rstrip("/")
    return re.sub(r"/rest/v1$", "", cleaned)


def get_groq_client() -> Groq:
    global _groq_client
    if _groq_client is None:
        _groq_client = Groq(api_key=require_env("GROQ_API_KEY"))
    return _groq_client


def get_supabase_client() -> Client:
    global _supabase_client
    if _supabase_client is None:
        base_url = normalize_supabase_url(require_env("SUPABASE_URL"))
        service_key = require_env("SUPABASE_SERVICE_ROLE_KEY")
        _supabase_client = create_client(base_url, service_key)
    return _supabase_client


def bearer_token(request: Request) -> str:
    """Return the Clerk session JWT from an Authorization: Bearer header."""

    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer":
        return ""
    return token.strip()


def verify_clerk_token(token: str) -> dict[str, Any]:
    """Verify a Clerk session token using Clerk's public JWKS.

    The issuer in the token points at the Clerk Frontend API, which exposes
    the signing keys at `/.well-known/jwks.json`.
    """

    try:
        unverified = jwt.decode(token, options={"verify_signature": False})
        issuer = str(unverified.get("iss") or "").rstrip("/")
        if not issuer:
            raise ValueError("missing token issuer")

        client = _jwk_clients.get(issuer)
        if client is None:
            client = PyJWKClient(f"{issuer}/.well-known/jwks.json")
            _jwk_clients[issuer] = client

        signing_key = client.get_signing_key_from_jwt(token)
        return jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            issuer=issuer,
            options={"verify_aud": False},
        )
    except Exception as exc:
        raise HTTPException(
            status_code=401, detail="Invalid or expired Clerk session."
        ) from exc


def fetch_plan(user_id: str) -> str:
    """Read public.profiles.plan with the service role; missing means free."""

    if not user_id:
        return "free"
    try:
        result = (
            get_supabase_client()
            .table("profiles")
            .select("plan")
            .eq("id", user_id)
            .limit(1)
            .execute()
        )
        rows = getattr(result, "data", None) or []
        if rows and rows[0].get("plan"):
            return str(rows[0]["plan"]).strip().lower()
    except Exception as exc:
        # Fail closed: an unreadable plan must never unlock Pro or remove the
        # watermark from a free render.
        print(f"Plan lookup failed; defaulting to free: {exc}")
    return "free"


async def plan_for_request(request: Request) -> str:
    """Resolve the caller's plan from their Clerk token.

    Requests without a token are treated as free. That keeps the JSON render
    contract usable while still gating Pro styles and watermarking output.
    """

    token = bearer_token(request)
    if not token:
        return "free"
    claims = await asyncio.to_thread(verify_clerk_token, token)
    user_id = str(claims.get("sub") or "")
    return await asyncio.to_thread(fetch_plan, user_id)


def ensure_storage_bucket() -> None:
    """Best-effort creation of the public bucket used by the frontend."""

    try:
        client = get_supabase_client()
        try:
            client.storage.create_bucket(
                STORAGE_BUCKET, options={"public": True}
            )
        except TypeError:
            client.storage.create_bucket(STORAGE_BUCKET)
    except Exception as exc:
        # The bucket usually already exists, or the SQL in schema.sql created it.
        print(f"Storage bucket check skipped: {exc}")


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def ffmpeg_executable() -> str:
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg  # type: ignore

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception as exc:
        raise RuntimeError(
            "FFmpeg was not found on PATH. Install FFmpeg and restart the backend."
        ) from exc


@contextmanager
def captify_temp_dir(prefix: str = "captify-") -> Iterator[Path]:
    """Create a scratch directory under RENDER_TEMP_ROOT and always remove it."""

    RENDER_TEMP_ROOT.mkdir(parents=True, exist_ok=True)
    work_dir = Path(tempfile.mkdtemp(prefix=prefix, dir=str(RENDER_TEMP_ROOT)))
    try:
        yield work_dir
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def url_suffix(url: str) -> str:
    suffix = Path(urlsplit(url).path).suffix.lower()
    allowed = {".mp4", ".mov", ".webm", ".m4a", ".mp3", ".wav", ".flac", ".ogg"}
    return suffix if suffix in allowed else ".mp4"


def download_video(url: str, destination: Path) -> None:
    scheme = urlsplit(url).scheme.lower()
    if scheme not in {"http", "https"}:
        raise HTTPException(
            status_code=400, detail="Only http and https video URLs are allowed."
        )

    request = UrlRequest(
        url,
        headers={"User-Agent": "CaptifyTranscriber/1.0", "Accept": "video/*,audio/*,*/*"},
    )
    with urlopen(request, timeout=180) as response, destination.open("wb") as output:
        shutil.copyfileobj(response, output)


def extract_audio(source: Path, destination: Path) -> None:
    command = [
        ffmpeg_executable(),
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(source),
        "-map",
        "0:a:0",
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-c:a",
        "pcm_s16le",
        "-f",
        "wav",
        str(destination),
    ]
    completed = subprocess.run(command, capture_output=True, text=True)
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        raise RuntimeError(f"FFmpeg could not extract audio: {detail}")
    if not destination.exists() or destination.stat().st_size == 0:
        raise RuntimeError("No audio track was found in the uploaded file.")


def to_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if hasattr(value, "model_dump"):
        return value.model_dump()
    if hasattr(value, "dict"):
        return value.dict()
    try:
        return dict(value)
    except Exception:
        return {}


def to_float(value: Any, fallback: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return fallback


def transcribe_audio(audio_path: Path) -> tuple[list[dict[str, Any]], str]:
    client = get_groq_client()
    with audio_path.open("rb") as audio_file:
        response = client.audio.transcriptions.create(
            model="whisper-large-v3",
            file=audio_file,
            response_format="verbose_json",
            timestamp_granularities=["word"],
            temperature=0.0,
        )

    data = to_dict(response)
    raw_words = data.get("words") or []
    words: list[dict[str, Any]] = []

    for index, item in enumerate(raw_words, start=1):
        word_data = to_dict(item)
        text = str(word_data.get("word") or word_data.get("text") or "").strip()
        if not text:
            continue
        start = to_float(word_data.get("start", 0))
        end = to_float(word_data.get("end", start), start)
        if end < start:
            end = start
        words.append(
            {
                "id": f"w{index}",
                "text": text,
                "start": round(start, 3),
                "end": round(end, 3),
            }
        )

    if not words:
        raise RuntimeError("Groq returned no word-level timestamps for this audio.")

    return words, str(data.get("text") or "")


def save_transcript(
    words: list[dict[str, Any]],
    project_id: str | None,
    style_preset: str | None,
) -> dict[str, Any]:
    # The existing Captify subtitles table stores the transcript array in `words`.
    record: dict[str, Any] = {"words": words}
    if project_id:
        record["project_id"] = project_id
    if style_preset:
        record["style_preset"] = style_preset

    result = get_supabase_client().table("subtitles").insert(record).execute()
    return {"saved": True, "data": getattr(result, "data", None)}


def upload_render(render_path: Path) -> str:
    """Store a finished MP4 in the public bucket and return its public URL."""

    object_path = f"renders/{uuid.uuid4().hex}.mp4"
    storage = get_supabase_client().storage.from_(STORAGE_BUCKET)
    with render_path.open("rb") as handle:
        storage.upload(
            object_path,
            handle,
            {"content-type": "video/mp4", "cache-control": "3600"},
        )

    base_url = normalize_supabase_url(require_env("SUPABASE_URL"))
    return f"{base_url}/storage/v1/object/public/{STORAGE_BUCKET}/{object_path}"


async def read_request_source(
    request: Request,
) -> tuple[bytes | None, str | None, str | None, str | None, str | None]:
    """Return (file_bytes, filename, video_url, project_id, style_preset)."""

    content_type = request.headers.get("content-type", "")

    if content_type.startswith("multipart/form-data"):
        form = await request.form()
        upload = form.get("file")
        video_url = str(form.get("video_url") or form.get("url") or "").strip()
        project_id_raw = form.get("project_id")
        project_id = str(project_id_raw).strip() if project_id_raw else None
        style_preset_raw = form.get("style_preset")
        style_preset = str(style_preset_raw).strip() if style_preset_raw else None

        if upload is not None and hasattr(upload, "read"):
            data = await upload.read()
            filename = str(getattr(upload, "filename", None) or "upload.mp4")
            return data, filename, video_url or None, project_id, style_preset

        return None, None, video_url or None, project_id, style_preset

    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(
            status_code=400, detail="Send multipart form data or a JSON body."
        ) from exc

    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object.")

    video_url = str(
        payload.get("video_url")
        or payload.get("url")
        or payload.get("supabase_url")
        or ""
    ).strip()
    project_id_raw = payload.get("project_id")
    project_id = str(project_id_raw).strip() if project_id_raw else None
    style_preset_raw = payload.get("style_preset")
    style_preset = str(style_preset_raw).strip() if style_preset_raw else None
    return None, None, video_url or None, project_id, style_preset


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #


@app.get("/")
def root() -> dict[str, Any]:
    return {
        "service": "Captify Transcription API",
        "endpoints": [
            "/api/upload-url",
            "/api/transcribe",
            "/api/render",
            "/api/plan",
        ],
        "model": "whisper-large-v3",
    }


@app.get("/health")
def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "ffmpeg": bool(ffmpeg_executable()),
        "groq_configured": bool(os.environ.get("GROQ_API_KEY")),
        "supabase_configured": bool(
            os.environ.get("SUPABASE_URL")
            and os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
        ),
        "storage_bucket": STORAGE_BUCKET,
    }


@app.get("/api/plan")
async def get_plan(request: Request) -> dict[str, Any]:
    """Return the signed-in Clerk user's plan from Supabase profiles."""

    plan = await plan_for_request(request)
    return {"plan": plan, "isPro": plan != "free"}


@app.post("/api/upload-url")
async def create_upload_url(request: Request) -> dict[str, Any]:
    """Create a service-role signed URL so the browser can upload directly."""

    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="A JSON body is required.") from exc

    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object.")

    raw_name = str(payload.get("file_name") or "video.mp4")
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "-", raw_name).strip("-.")[:80]
    path = f"{uuid.uuid4().hex}-{safe_name or 'video.mp4'}"

    try:
        storage = get_supabase_client().storage.from_(STORAGE_BUCKET)
        result = await asyncio.to_thread(storage.create_signed_upload_url, path)
    except Exception as exc:
        raise HTTPException(
            status_code=500, detail=f"Could not create upload URL: {exc}"
        ) from exc

    data = to_dict(result)
    signed_url = str(data.get("signedUrl") or data.get("signed_url") or "")
    if not signed_url:
        raise HTTPException(
            status_code=500, detail="Storage returned no signed upload URL."
        )

    base_url = normalize_supabase_url(require_env("SUPABASE_URL"))
    public_url = f"{base_url}/storage/v1/object/public/{STORAGE_BUCKET}/{path}"

    return {
        "path": path,
        "token": str(data.get("token") or ""),
        "signedUrl": signed_url,
        "publicUrl": public_url,
    }


@app.post("/api/transcribe")
async def transcribe(request: Request) -> dict[str, Any]:
    file_bytes, filename, source_url, project_id, style_preset = (
        await read_request_source(request)
    )

    if not file_bytes and not source_url:
        raise HTTPException(
            status_code=400,
            detail="Provide either a multipart 'file' or a JSON 'video_url'.",
        )

    try:
        with captify_temp_dir(prefix="transcribe-") as temp:

            if file_bytes:
                suffix = Path(filename or "upload.mp4").suffix.lower() or ".mp4"
                source_path = temp / f"input{suffix}"
                source_path.write_bytes(file_bytes)
            else:
                source_path = temp / f"input{url_suffix(source_url or '')}"
                await asyncio.to_thread(download_video, source_url or "", source_path)

            audio_path = temp / "audio.wav"
            await asyncio.to_thread(extract_audio, source_path, audio_path)
            words, text = await asyncio.to_thread(transcribe_audio, audio_path)

        source = source_url or filename or "local-upload"
        try:
            persistence = await asyncio.to_thread(
                save_transcript, words, project_id, style_preset
            )
        except Exception as exc:
            persistence = {"saved": False, "error": str(exc)}

        return {
            "success": True,
            "model": "whisper-large-v3",
            "transcript": words,
            "text": text,
            "source": source,
            "word_count": len(words),
            "persistence": persistence,
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/render")
async def render(request: Request) -> dict[str, Any]:
    """Burn karaoke captions into the source video and upload the MP4."""

    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="A JSON body is required.") from exc

    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object.")

    video_url = str(
        payload.get("video_url") or payload.get("url") or ""
    ).strip()
    words = payload.get("words")
    style = str(payload.get("style") or "hormozi").strip() or "hormozi"

    plan = await plan_for_request(request)
    if plan == "free" and style in PRO_STYLES:
        raise HTTPException(
            status_code=403,
            detail="This caption style requires a Pro plan. Upgrade to unlock it.",
        )

    if not video_url:
        raise HTTPException(status_code=400, detail="Provide a 'video_url'.")
    if not isinstance(words, list) or not words:
        raise HTTPException(
            status_code=400, detail="Provide a non-empty 'words' array."
        )
    if not any(isinstance(word, dict) and word.get("text") for word in words):
        raise HTTPException(
            status_code=400,
            detail="Each word needs at least a 'text' value.",
        )

    try:
        with captify_temp_dir(prefix="render-") as temp:
            source_path = temp / f"input{url_suffix(video_url)}"
            await asyncio.to_thread(download_video, video_url, source_path)

            ass_path = temp / "captions.ass"
            await asyncio.to_thread(write_ass, ass_path, words, style)

            output_path = temp / "captify-render.mp4"
            await asyncio.to_thread(
                burn_subtitles,
                ffmpeg_executable(),
                source_path,
                ass_path,
                output_path,
                preset="ultrafast",
                crf=23,
                threads=2,
                watermark=plan == "free",
            )

            download_url = await asyncio.to_thread(upload_render, output_path)

        return {"download_url": download_url}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
