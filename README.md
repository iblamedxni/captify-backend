# Captify FastAPI backend

Transcribes uploaded videos or Supabase video URLs with FFmpeg + Groq Whisper
(`whisper-large-v3`, word-level timestamps), saves the transcript array to the
Supabase `subtitles` table, and burns karaoke captions into a downloadable MP4.

## Setup

```bash
python -m pip install -r requirements.txt
```

`.env` contains:

- `SUPABASE_URL`
- `SUPABASE_SERVICE_ROLE_KEY`
- `GROQ_API_KEY`
- optional `SUPABASE_STORAGE_BUCKET` (default `captify-videos`)
- optional `FRONTEND_ORIGINS` (default localhost:3000)

Run this file once in the Supabase SQL editor:

```bash
schema.sql
```

## Run

```bash
python -m uvicorn main:app --reload --host 0.0.0.0 --port 8000
```

## Endpoints

`POST /api/upload-url` creates a service-role signed Storage URL for direct
browser uploads. `POST /api/transcribe` performs the transcription.
`POST /api/render` burns the selected style into the source video and uploads
the MP4 to `captify-videos/renders/<uuid>.mp4`.

Render body:

```json
{
  "video_url": "https://.../captify-videos/....mp4",
  "words": [{ "text": "Stop", "start": 0.12, "end": 0.38 }],
  "style": "hormozi"
}
```

Response:

```json
{ "download_url": "https://.../storage/v1/object/public/captify-videos/renders/<uuid>.mp4" }
```

All worker files are created under `D:\captify-tmp` and removed on success or
failure. FFmpeg uses `-preset ultrafast -crf 23 -threads 2`.

JSON body:

```json
{
  "video_url": "https://.../captify-videos/....mp4",
  "project_id": "optional uuid",
  "style_preset": "optional, default hormozi"
}
```

or multipart form data with a `file` field.

Response includes `transcript`, an array of:

```json
{ "id": "w1", "text": "Stop", "start": 0.12, "end": 0.38 }
```

`GET /health` reports FFmpeg and credential configuration status.
