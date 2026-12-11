"""Receive authenticated Blockbench PNG skins and BBModel projects and send them to Telegram."""

import asyncio
import base64
import binascii
import hashlib
import hmac
import io
import json
import logging
import os
import re
import time
from urllib.parse import parse_qsl

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware

# Never log full Telegram request URLs: they contain BOT_TOKEN.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_CHAT_ID = os.getenv("OWNER_CHAT_ID", "").strip()
# Optional: also send the owner's own skins to this friend's private chat.
FRIEND_CHAT_ID = os.getenv("FRIEND_CHAT_ID", "").strip()
CORS_ORIGINS = [
    origin.strip().rstrip("/")
    for origin in os.getenv(
        "CORS_ORIGINS", "https://blockbench-editor.vercel.app"
    ).split(",")
    if origin.strip()
]
ALLOWED_USER_IDS = {
    int(value)
    for value in os.getenv("ALLOWED_USER_IDS", "").split(",")
    if value.strip().isdigit()
}

MAX_REQUEST_BYTES = 4 * 1024 * 1024
MAX_PNG_BYTES = 2 * 1024 * 1024
MAX_MODEL_BYTES = 3 * 1024 * 1024
MAX_MODEL_TEXTURES = 9

app = FastAPI(title="Blockbench Telegram API")
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type"],
)


def verify_init_data(raw: str) -> int:
    """Validate Telegram Mini App initData with the bot token."""
    if not BOT_TOKEN or not OWNER_CHAT_ID:
        raise HTTPException(503, "Server is not configured")
    if not isinstance(raw, str) or not raw or len(raw) > 20_000:
        raise HTTPException(401, "Missing Telegram authentication")

    try:
        pairs = parse_qsl(raw, keep_blank_values=True, strict_parsing=True)
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("Duplicate fields")
        received_hash = fields.pop("hash")
        auth_date = int(fields["auth_date"])
        user_id = int(json.loads(fields["user"])["id"])
    except (ValueError, KeyError, TypeError):
        raise HTTPException(401, "Invalid Telegram authentication") from None

    check_string = "\n".join(
        f"{key}={value}" for key, value in sorted(fields.items())
    )
    secret = hmac.new(
        b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256
    ).digest()
    expected = hmac.new(
        secret, check_string.encode(), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected, received_hash.lower()):
        raise HTTPException(401, "Invalid Telegram signature")

    now = int(time.time())
    if auth_date < now - 86400 or auth_date > now + 60:
        raise HTTPException(401, "Expired Telegram authentication")
    if ALLOWED_USER_IDS and user_id not in ALLOWED_USER_IDS:
        raise HTTPException(403, "User is not allowed to upload")
    return user_id


def get_recipients(sender_id: int) -> list[tuple[str, str]]:
    """Owner + authenticated sender; optionally owner + friend in reverse."""
    recipients = [(OWNER_CHAT_ID, "owner")]
    sender = str(sender_id)
    if sender != OWNER_CHAT_ID:
        recipients.append((sender, "sender"))
    elif FRIEND_CHAT_ID and FRIEND_CHAT_ID != OWNER_CHAT_ID:
        recipients.append((FRIEND_CHAT_ID, "friend"))
    return recipients


@app.get("/health")
async def health():
    return {"ok": True}


async def read_payload(request: Request) -> dict:
    chunks = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_REQUEST_BYTES:
            raise HTTPException(413, "Request too large")
        chunks.append(chunk)

    try:
        payload = json.loads(b"".join(chunks))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise HTTPException(400, "Invalid JSON request") from None
    if not isinstance(payload, dict):
        raise HTTPException(400, "Invalid JSON body")

    return payload


@app.post("/api/skins")
async def send_skin(request: Request):
    request_started = time.perf_counter()
    payload = await read_payload(request)
    sender_id = verify_init_data(payload.get("initData"))
    image_data = payload.get("imageData")
    if (
        not isinstance(image_data, str)
        or not image_data.startswith("data:image/png;base64,")
    ):
        raise HTTPException(400, "Expected a PNG data URL")

    try:
        png = base64.b64decode(image_data.split(",", 1)[1], validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(400, "Invalid PNG encoding") from None

    if (
        len(png) < 24
        or len(png) > MAX_PNG_BYTES
        or not png.startswith(b"\x89PNG\r\n\x1a\n")
        or png[12:16] != b"IHDR"
    ):
        raise HTTPException(400, "Invalid or oversized PNG file")

    width = int.from_bytes(png[16:20], "big")
    height = int.from_bytes(png[20:24], "big")
    if not (1 <= width <= 4096 and 1 <= height <= 4096):
        raise HTTPException(400, "Invalid PNG dimensions")

    raw_filename = str(payload.get("filename") or "skin.png")
    safe_stem = re.sub(
        r"[^a-zA-Z0-9_-]", "_", raw_filename.rsplit(".", 1)[0]
    )[:60]
    filename = (safe_stem or "skin") + ".png"

    return await deliver_file(
        sender_id, filename, png, "image/png", "PNG",
        "🎨 Новый PNG-скин из Blockbench", request_started,
    )


@app.post("/api/models")
async def send_model(request: Request):
    request_started = time.perf_counter()
    payload = await read_payload(request)
    sender_id = verify_init_data(payload.get("initData"))
    model = payload.get("modelData")
    if not isinstance(model, dict) or not isinstance(model.get("meta"), dict):
        raise HTTPException(400, "Expected a BBModel project")
    if not isinstance(model["meta"].get("format_version"), str):
        raise HTTPException(400, "Missing BBModel format version")
    try:
        data = json.dumps(model, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise HTTPException(400, "Invalid BBModel JSON") from None
    if len(data) > MAX_MODEL_BYTES:
        raise HTTPException(413, "BBModel exceeds 3 MiB")
    raw_filename = str(payload.get("filename") or "model.bbmodel")
    safe_stem = re.sub(r"[^a-zA-Z0-9_-]", "_", raw_filename.rsplit(".", 1)[0])[:60]
    filename = (safe_stem or "model") + ".bbmodel"
    # Extract the already embedded PNGs, avoiding duplicate uploads from the Mini App.
    textures = model.get("textures", [])
    if not isinstance(textures, list):
        raise HTTPException(400, "Invalid BBModel textures")
    if len(textures) > MAX_MODEL_TEXTURES:
        raise HTTPException(413, "At most 9 textures per model export")
    attachments = []
    used_names = set()
    for index, texture in enumerate(textures, 1):
        if not isinstance(texture, dict):
            raise HTTPException(400, "Invalid BBModel texture")
        source = texture.get("source")
        if not isinstance(source, str) or not source.startswith("data:image/png;base64,"):
            raise HTTPException(400, f"Texture {index} is not embedded as PNG")
        try:
            png = base64.b64decode(source.split(",", 1)[1], validate=True)
        except (binascii.Error, ValueError):
            raise HTTPException(400, f"Invalid texture {index}") from None
        if (len(png) < 24 or len(png) > MAX_PNG_BYTES
                or not png.startswith(b"\x89PNG\r\n\x1a\n")
                or png[12:16] != b"IHDR"
                or not 1 <= int.from_bytes(png[16:20], "big") <= 4096
                or not 1 <= int.from_bytes(png[20:24], "big") <= 4096):
            raise HTTPException(400, f"Invalid or oversized texture {index}")
        name = str(texture.get("name") or f"texture_{index}")
        stem = re.sub(r"[^a-zA-Z0-9_-]", "_", name.rsplit(".", 1)[0])[:60] or f"texture_{index}"
        texture_filename = stem + ".png"
        suffix = 2
        while texture_filename.lower() in used_names:
            texture_filename = f"{stem}_{suffix}.png"
            suffix += 1
        used_names.add(texture_filename.lower())
        attachments.append((texture_filename, png, "image/png"))
    return await deliver_file(
        sender_id, filename, data, "application/octet-stream", "BBMODEL",
        "📦 Новая BBModel из Blockbench", request_started, attachments=attachments,
    )


async def deliver_file(sender_id: int, filename: str, data: bytes,
                       mime_type: str, kind: str, title: str, request_started: float,
                       attachments=None):
    attachments = attachments or []
    documents = [(filename, data, mime_type), *attachments]
    processing_time = time.perf_counter() - request_started
    recipients = get_recipients(sender_id)
    print(
        f"[{kind}] Received: {filename} | Size: {len(data)} bytes | "
        f"Processing: {processing_time:.3f}s | Recipients: {len(recipients)}",
        flush=True,
    )

    # Keep sender information even if the later caption edit fails.
    initial_caption = (
        f"{title}\n"
        f"👤 Отправитель: Telegram ID {sender_id}\n"
        f"📁 {filename} | {len(data)} байт\n"
        f"🖌 Обработка: {processing_time:.3f} сек"
    )
    if kind == "BBMODEL":
        initial_caption += f"\n🖼 PNG-текстур: {len(attachments)}"
    api_url = f"https://api.telegram.org/bot{BOT_TOKEN}"

    async def deliver(client: httpx.AsyncClient, chat_id: str, role: str):
        started = time.perf_counter()
        try:
            if len(documents) == 1:
                response = await client.post(
                    f"{api_url}/sendDocument",
                    data={"chat_id": chat_id, "caption": initial_caption},
                    files={"document": (filename, io.BytesIO(data), mime_type)},
                )
            else:
                media = []
                files = {}
                for index, (name, content, mime) in enumerate(documents):
                    field = f"file{index}"
                    item = {"type": "document", "media": f"attach://{field}"}
                    if index == 0:
                        item["caption"] = initial_caption
                    media.append(item)
                    files[field] = (name, io.BytesIO(content), mime)
                response = await client.post(
                    f"{api_url}/sendMediaGroup",
                    data={"chat_id": chat_id, "media": json.dumps(media, ensure_ascii=False)},
                    files=files,
                )
            answer = response.json()
        except (httpx.HTTPError, ValueError) as error:
            # Never log the exception text or the request URL.
            print(
                f"[{kind}] {role}: delivery ERROR {type(error).__name__} | "
                f"Telegram time: {time.perf_counter() - started:.3f}s",
                flush=True,
            )
            return {"role": role, "delivered": False}

        telegram_time = time.perf_counter() - started
        total_time = time.perf_counter() - request_started
        ok = response.is_success and isinstance(answer, dict) and answer.get("ok") is True
        print(
            f"[{kind}] {role}: Telegram HTTP {response.status_code} | "
            f"Telegram time: {telegram_time:.3f}s | "
            f"Total to send: {total_time:.3f}s | {'OK' if ok else 'FAILED'}",
            flush=True,
        )
        if not ok:
            if response.status_code == 429 and isinstance(answer, dict):
                parameters = answer.get("parameters")
                retry_after = parameters.get("retry_after") if isinstance(parameters, dict) else None
                if isinstance(retry_after, int):
                    print(f"[{kind}] {role}: Telegram retry_after={retry_after}s", flush=True)
            return {"role": role, "delivered": False}

        result = answer.get("result")
        if isinstance(result, list):
            result = result[0] if result else None
        message_id = result.get("message_id") if isinstance(result, dict) else None
        # Caption update is independent: a failed edit does not undo delivery.
        caption_ok = False
        if message_id is not None:
            caption = (
                f"{initial_caption}\n"
                f"📤 Telegram API: {telegram_time:.3f} сек\n"
                f"⏱ Всего до отправки: {total_time:.3f} сек"
            )
            try:
                edit_response = await client.post(
                    f"{api_url}/editMessageCaption",
                    json={
                        "chat_id": chat_id,
                        "message_id": message_id,
                        "caption": caption,
                    },
                    timeout=10.0,
                )
                edit_answer = edit_response.json()
                caption_ok = (
                    edit_response.is_success
                    and isinstance(edit_answer, dict)
                    and edit_answer.get("ok") is True
                )
                print(f"[{kind}] {role}: caption {'OK' if caption_ok else 'FAILED'}", flush=True)
            except (httpx.HTTPError, ValueError) as error:
                print(f"[{kind}] {role}: caption ERROR {type(error).__name__}", flush=True)

        return {
            "role": role,
            "delivered": True,
            "caption_updated": caption_ok,
            "telegram_time": round(telegram_time, 3),
            "total_time": round(total_time, 3),
        }

    # Send both documents concurrently, reusing one HTTP client for the request.
    async with httpx.AsyncClient(timeout=20.0) as client:
        results = await asyncio.gather(
            *(deliver(client, chat_id, role) for chat_id, role in recipients)
        )

    delivered_count = sum(item["delivered"] for item in results)
    failed_count = len(results) - delivered_count
    print(
        f"[{kind}] Delivery: {delivered_count}/{len(results)} | "
        f"Total including captions: {time.perf_counter() - request_started:.3f}s",
        flush=True,
    )
    if not delivered_count:
        raise HTTPException(502, "Bot could not send the file. Open the bot chat and send /start.")

    # A partial delivery is not retried automatically: that could send duplicates.
    # No private recipient chat IDs are returned to the frontend.
    first_success = next(item for item in results if item["delivered"])
    return {
        "ok": True,
        "filename": filename,
        "file_count": len(documents),
        "texture_count": len(attachments),
        "telegram_time": first_success["telegram_time"],
        "total_time": first_success["total_time"],
        "delivered_count": delivered_count,
        "failed_count": failed_count,
        "partial": failed_count > 0,
        "deliveries": results,
    }
