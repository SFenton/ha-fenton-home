"""Bounded streaming for the broker and publication asset route."""

from __future__ import annotations

from aiohttp.http_exceptions import LineTooLong


class BodyTooLarge(Exception):
    """The stream exceeded its cap."""


class FramingTooLarge(BodyTooLarge):
    """Multipart framing exceeded its aggregate cap."""


class CappedStream:
    """Limit the total bytes read from a multipart stream, including framing."""

    def __init__(self, stream, limit):
        self._stream = stream
        self._limit = limit
        self._read = 0

    def _count(self, chunk):
        self._read += len(chunk)
        if self._read > self._limit:
            raise FramingTooLarge
        return chunk

    async def read(self, size=-1):
        if size >= 0:
            return self._count(await self._stream.read(size))
        chunks = bytearray()
        while chunk := await self.read(64 * 1024):
            chunks.extend(chunk)
        return bytes(chunks)

    async def readline(self, max_line_length=None):
        remaining = self._limit - self._read
        line_limit = min(max_line_length, remaining + 1) if max_line_length is not None else remaining + 1
        try:
            chunk = await self._stream.readline(max_line_length=line_limit)
        except LineTooLong:
            raise FramingTooLarge from None
        except ValueError:
            if max_line_length is None or line_limit < max_line_length:
                raise FramingTooLarge from None
            raise
        return self._count(chunk)

    def unread_data(self, data):
        self._read = max(0, self._read - len(data))
        self._stream.unread_data(data)

    def __getattr__(self, name):
        return getattr(self._stream, name)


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
