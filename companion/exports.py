"""Transcripts as files."""

from __future__ import annotations

import json
from typing import Any

TYPES = {
    "txt": "text/plain; charset=utf-8",
    "srt": "application/x-subrip; charset=utf-8",
    "vtt": "text/vtt; charset=utf-8",
    "json": "application/json; charset=utf-8",
}


def clock(seconds: float, separator: str) -> str:
    ms = round(seconds * 1000)
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d}{separator}{ms % 1000:03d}"


def render(kind: str, job: dict[str, Any], segments: list[dict[str, Any]]) -> bytes:
    if kind == "json":
        data = {"title": job["title"], "filename": job["filename"], "language": job["detected"] or job["language"],
                "duration": job["duration"], "segments": segments}
        return json.dumps(data, ensure_ascii=False, indent=2).encode()
    if kind == "txt":
        return "".join(f"[{clock(s['start'], '.')[:8]}] {s['text']}\n" for s in segments).encode()
    sep = "," if kind == "srt" else "."
    cues = [
        (f"{i}\n" if kind == "srt" else "")
        + f"{clock(s['start'], sep)} --> {clock(s['end'], sep)}\n{s['text'].replace('-->', '->')}\n"
        for i, s in enumerate(segments, 1)
    ]
    return (("WEBVTT\n\n" if kind == "vtt" else "") + "\n".join(cues)).encode()
