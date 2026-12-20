"""Module-level helpers for the WhatsApp bridge service.

Pure functions for phone/JID formatting, timestamp formatting, GIF resizing,
and media-prep (resize + thumbnail). Extracted from the original
``whatsapp_bridge_service.py`` so callers (notably ``whatsapp_outreach_tools``)
can import ``prepare_media`` without pulling in the whole service class.
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from server.services.phone_utils import normalize_phone

logger = logging.getLogger(__name__)


def resolve_sendable_media(workspace_dir: Any, media_path: str, *,
                           restricted: bool = False) -> Path | str:
    """Resolve a tool-supplied media_path against the workspace directory.

    Returns the resolved Path when it names an existing file inside the
    workspace, else an error string. Shared by every send_whatsapp_message
    wrapper (conversation turns, routine turns, group-event turns) so media
    acceptance is identical everywhere.
    """
    workspace = Path(workspace_dir).expanduser().resolve()
    resolved = (workspace / media_path).resolve()
    if not str(resolved).startswith(str(workspace)):
        return "Error: path escapes workspace"
    if not resolved.is_file():
        return f"Error: file not found: {media_path}"
    if restricted:
        # Untrusted principal: never send out of an ``access: trusted``
        # skill folder (frigate keeps its snapshots/clips there).
        from server.services.skill_loader import is_trusted_only_path
        if is_trusted_only_path(workspace, resolved.relative_to(workspace)):
            return "Error: that file is limited to trusted contacts"
    return resolved


def jid_to_phone(jid: str) -> str | None:
    """Extract phone number from WhatsApp JID and normalize to +CC format.

    Thin alias over the shared normalizer in ``services/phone_utils`` — kept
    because half the bridge package imports this name.
    """
    return normalize_phone(jid)


_PERTH = ZoneInfo("Australia/Perth")


def format_created_at(iso_utc: str) -> str:
    """Render a UTC ISO timestamp as Perth-local 'YYYY-MM-DD HH:MM'."""
    dt = datetime.fromisoformat(iso_utc.replace("Z", "+00:00"))
    return dt.astimezone(_PERTH).strftime("%Y-%m-%d %H:%M")


# The Go bridge has a 1 MB WebSocket read limit.
# base64 adds ~33% overhead, so raw image bytes must stay well under 750 KB.
_BRIDGE_MAX_PAYLOAD_BYTES = 700_000
_WHATSAPP_MAX_DIMENSION = 1920


def _resize_gif(path: str) -> str | None:
    """Downsize an animated GIF by dropping frames and scaling, preserving animation."""
    import tempfile
    from PIL import Image

    img = Image.open(path)
    if not getattr(img, "is_animated", False):
        # Not actually animated — treat as static
        img.close()
        return None

    frames = []
    durations = []
    n_frames: int = getattr(img, "n_frames", 1)
    # Start by skipping every other frame, increase skip if still too large
    for skip in (1, 2, 3, 4):
        frames.clear()
        durations.clear()
        for i in range(0, n_frames, skip + 1):
            img.seek(i)
            frame = img.copy()
            w, h = frame.size
            if max(w, h) > _WHATSAPP_MAX_DIMENSION:
                ratio = _WHATSAPP_MAX_DIMENSION / max(w, h)
                frame = frame.resize((int(w * ratio), int(h * ratio)), Image.Resampling.LANCZOS)
            frames.append(frame)
            durations.append(img.info.get("duration", 100))

        if not frames:
            img.close()
            return None

        from io import BytesIO
        buf = BytesIO()
        frames[0].save(
            buf, format="GIF", save_all=True,
            append_images=frames[1:], duration=durations, loop=img.info.get("loop", 0),
            optimize=True,
        )
        for f in frames:
            f.close()
        if buf.tell() <= _BRIDGE_MAX_PAYLOAD_BYTES:
            tmp = tempfile.NamedTemporaryFile(suffix=".gif", delete=False)
            tmp.write(buf.getvalue())
            tmp.close()
            img.close()
            return tmp.name

    img.close()
    return None


async def prepare_media(path: str) -> str | None:
    """Resize/convert an image to fit WhatsApp and bridge WebSocket limits. Returns path to send."""
    import mimetypes

    mime = (mimetypes.guess_type(path)[0] or "").lower()
    lower_path = path.lower()

    if not mime.startswith("image/") and not lower_path.endswith(".gif"):
        return path

    is_gif = mime == "image/gif" or lower_path.endswith(".gif")
    file_size = os.path.getsize(path)

    # GIFs: if within limits, send as-is to preserve animation
    if is_gif:
        if file_size <= _BRIDGE_MAX_PAYLOAD_BYTES:
            return path
        # Too large — try to reduce frames (returns None for non-animated GIFs)
        import functools
        try:
            loop = asyncio.get_event_loop()
            result = await loop.run_in_executor(None, functools.partial(_resize_gif, path))
            if result is not None:
                return result
            # Non-animated or resize failed — fall through to static path
        except Exception:
            logger.exception("failed to resize gif %s", path)

    # Static images
    needs_resize = file_size > _BRIDGE_MAX_PAYLOAD_BYTES
    if not needs_resize:
        try:
            from PIL import Image
            with Image.open(path) as img:
                w, h = img.size
            if max(w, h) <= _WHATSAPP_MAX_DIMENSION:
                return path
        except Exception:
            return path

    import functools
    import tempfile

    def _resize() -> str | None:
        from io import BytesIO
        from PIL import Image

        img = Image.open(path)
        if img.mode in ("RGBA", "P"):
            img = img.convert("RGB")

        w, h = img.size
        dim = min(max(w, h), _WHATSAPP_MAX_DIMENSION)
        for quality in (85, 70, 55, 40):
            ratio = dim / max(w, h)
            scaled = img.resize((int(w * ratio), int(h * ratio)), Image.Resampling.LANCZOS)
            buf = BytesIO()
            scaled.save(buf, format="JPEG", quality=quality, optimize=True)
            if buf.tell() <= _BRIDGE_MAX_PAYLOAD_BYTES:
                tmp = tempfile.NamedTemporaryFile(suffix=".jpg", delete=False)
                tmp.write(buf.getvalue())
                tmp.close()
                img.close()
                return tmp.name
            dim = int(dim * 0.75)

        img.close()
        return None

    try:
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, functools.partial(_resize))
    except Exception:
        logger.exception("failed to resize image %s", path)
        return None

