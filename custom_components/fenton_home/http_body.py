"""Bounded streaming for the broker and publication asset route."""

from __future__ import annotations


class BodyTooLarge(Exception):
    """The stream exceeded its cap."""


async def read_capped(stream, limit: int) -> bytes:
    """Read at most limit bytes; never retain an oversized chunk."""
    if (length := getattr(stream, "content_length", None)) is not None and length > limit:
        raise BodyTooLarge
    if hasattr(stream, "content"):
        stream = stream.content
    if hasattr(stream, "iter_chunked"):
        iterator = stream.iter_chunked(64 * 1024)
    elif hasattr(stream, "read_chunk"):
        async def chunks():
            while chunk := await stream.read_chunk():
                yield chunk
        iterator = chunks()
    else:
        async def chunks():
            while chunk := await stream.read(64 * 1024):
                yield chunk
        iterator = chunks()
    data = bytearray()
    async for chunk in iterator:
        if len(data) + len(chunk) > limit:
            raise BodyTooLarge
        data.extend(chunk)
    return bytes(data)
