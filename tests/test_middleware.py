from __future__ import annotations

import gzip
import inspect
import subprocess
import sys
import zlib
from collections.abc import AsyncIterator, Callable, Iterator
from gzip import decompress as gzip_decompress
from http import HTTPStatus
from textwrap import dedent
from typing import cast
from unittest import mock

import django
import pytest
from brotli import Decompressor as BrotliDecompressor
from brotli import compress as brotli_compress
from brotli import decompress as brotli_decompress
from django.http import (
    HttpRequest,
    HttpResponse,
    HttpResponseNotModified,
    StreamingHttpResponse,
)
from django.middleware import gzip as django_middleware_gzip
from django.test import RequestFactory, SimpleTestCase
from unittest_parametrize import ParametrizedTestCase, parametrize

from django_http_compression.middleware import (
    HttpCompressionMiddleware,
    best_coding,
    brotli_compress_sequence,
    gzip_compress_sequence,
    zstd_compress_sequence,
)
from tests.views import basic_html

try:
    from compression.zstd import ZstdDecompressor
    from compression.zstd import compress as zstd_compress
    from compression.zstd import decompress as zstd_decompress
except ImportError:
    from backports.zstd import ZstdDecompressor  # type: ignore [no-redef]
    from backports.zstd import compress as zstd_compress  # type: ignore [no-redef]
    from backports.zstd import decompress as zstd_decompress  # type: ignore [no-redef]


class HttpCompressionMiddlewareTests(ParametrizedTestCase, SimpleTestCase):
    def test_short(self):
        response = self.client.get("/short/", headers={"accept-encoding": "gzip"})

        assert response.status_code == HTTPStatus.OK
        assert "content-encoding" not in response.headers
        assert "vary" not in response.headers
        assert response.content == b"short"

    def test_encoded(self):
        response = self.client.get("/encoded/", headers={"accept-encoding": "gzip"})

        assert response.status_code == HTTPStatus.OK
        assert response.headers["content-encoding"] == "supercompression"
        assert "vary" not in response.headers
        assert response.content.decode() == basic_html

    def test_identity(self):
        response = self.client.get("/")

        assert response.status_code == HTTPStatus.OK
        assert "content-encoding" not in response.headers
        assert "vary" not in response.headers
        assert response.content.decode() == basic_html

    def test_gzip(self):
        response = self.client.get("/", headers={"accept-encoding": "gzip"})

        assert response.status_code == HTTPStatus.OK
        assert response.headers["content-encoding"] == "gzip"
        assert response.headers["vary"] == "accept-encoding"
        assert 0 <= len(response.headers["x-noise"]) <= 132
        assert response.content.startswith(b"\x1f\x8b\x08")
        decompressed = gzip_decompress(response.content)
        assert decompressed.decode() == basic_html

    def test_brotli(self):
        response = self.client.get("/", headers={"accept-encoding": "br"})

        assert response.status_code == HTTPStatus.OK
        assert response.headers["content-encoding"] == "br"
        assert response.headers["vary"] == "accept-encoding"
        assert 0 <= len(response.headers["x-noise"]) <= 132
        assert response.content.startswith(b"\x1b]\x01\x00")
        decompressed = brotli_decompress(response.content)
        assert decompressed.decode() == basic_html

    def test_zstd(self):
        response = self.client.get("/", headers={"accept-encoding": "zstd"})

        assert response.status_code == HTTPStatus.OK
        assert response.headers["content-encoding"] == "zstd"
        assert response.headers["vary"] == "accept-encoding"
        assert 0 <= len(response.headers["x-noise"]) <= 132
        assert response.content.startswith(b"(\xb5/\xfd")
        decompressed = zstd_decompress(response.content)
        assert decompressed.decode() == basic_html

    def test_streaming_identity(self):
        response = self.client.get("/streaming/")

        assert isinstance(response, StreamingHttpResponse)  # type: ignore[unreachable]
        assert not response.is_async  # type: ignore[unreachable]
        assert response.status_code == HTTPStatus.OK
        assert "content-encoding" not in response.headers
        assert "vary" not in response.headers

        streaming_content = cast(Iterator[bytes], response.streaming_content)
        content = next(streaming_content)
        assert content == b"<!doctype html>\n"
        content += next(streaming_content)
        assert content == b"<!doctype html>\n<html>\n"
        for chunk in streaming_content:
            content += chunk
        assert content.decode() == basic_html

    def test_streaming_gzip(self):
        response = self.client.get("/streaming/", headers={"accept-encoding": "gzip"})

        assert isinstance(response, StreamingHttpResponse)  # type: ignore[unreachable]
        assert not response.is_async  # type: ignore[unreachable]
        assert response.status_code == HTTPStatus.OK
        assert response.headers["content-encoding"] == "gzip"
        assert response.headers["vary"] == "accept-encoding"
        assert 0 <= len(response.headers["x-noise"]) <= 132

        decompressor = zlib.decompressobj(zlib.MAX_WBITS | 16)  # gzip decoding
        content = b""
        streaming_content = cast(Iterator[bytes], response.streaming_content)

        decompressed = decompressor.decompress(next(streaming_content))
        assert decompressed == b""
        content += decompressed

        decompressed = decompressor.decompress(next(streaming_content))
        assert decompressed == b"<!doctype html>\n"
        content += decompressed

        decompressed = decompressor.decompress(next(streaming_content))
        assert decompressed == b"<html>\n"
        content += decompressed

        for chunk in streaming_content:
            content += decompressor.decompress(chunk)
        content += decompressor.flush()
        assert content.decode() == basic_html

    def test_streaming_brotli(self):
        response = self.client.get("/streaming/", headers={"accept-encoding": "br"})

        assert isinstance(response, StreamingHttpResponse)  # type: ignore[unreachable]
        assert not response.is_async  # type: ignore[unreachable]
        assert response.status_code == HTTPStatus.OK
        assert response.headers["content-encoding"] == "br"
        assert response.headers["vary"] == "accept-encoding"
        assert 0 <= len(response.headers["x-noise"]) <= 132

        streaming_content = cast(Iterator[bytes], response.streaming_content)
        decompressor = BrotliDecompressor()
        content = b""

        decompressed = decompressor.process(next(streaming_content))
        assert decompressed == b""
        content += decompressed

        decompressed = decompressor.process(next(streaming_content))
        assert decompressed == b"<!doctype html>\n"
        content += decompressed

        decompressed = decompressor.process(next(streaming_content))
        assert decompressed == b"<html>\n"
        content += decompressed

        for chunk in streaming_content:
            content += decompressor.process(chunk)

        assert content.decode() == basic_html
        assert decompressor.is_finished()

    def test_streaming_zstd(self):
        response = self.client.get("/streaming/", headers={"accept-encoding": "zstd"})

        assert isinstance(response, StreamingHttpResponse)  # type: ignore[unreachable]
        assert not response.is_async  # type: ignore[unreachable]
        assert response.status_code == HTTPStatus.OK
        assert response.headers["content-encoding"] == "zstd"
        assert response.headers["vary"] == "accept-encoding"
        assert 0 <= len(response.headers["x-noise"]) <= 132

        streaming_content = cast(Iterator[bytes], response.streaming_content)
        decompressor = ZstdDecompressor()
        content = b""

        decompressed = decompressor.decompress(next(streaming_content))
        assert decompressed == b""
        content += decompressed

        decompressed = decompressor.decompress(next(streaming_content))
        assert decompressed == b"<!doctype html>\n"
        content += decompressed

        decompressed = decompressor.decompress(next(streaming_content))
        assert decompressed == b"<html>\n"
        content += decompressed

        for chunk in streaming_content:
            content += decompressor.decompress(chunk)

        assert decompressor.eof
        assert decompressor.unused_data == b""
        assert content.decode() == basic_html

    def test_streaming_empty_identity(self):
        response = self.client.get("/streaming/empty/")

        assert response.status_code == HTTPStatus.OK
        assert "content-encoding" not in response.headers
        assert "vary" not in response.headers
        content = response.getvalue()
        assert content == b""

    def test_streaming_empty_gzip(self):
        response = self.client.get(
            "/streaming/empty/", headers={"accept-encoding": "gzip"}
        )

        assert response.status_code == HTTPStatus.OK
        assert response.headers["content-encoding"] == "gzip"
        assert response.headers["vary"] == "accept-encoding"
        assert 0 <= len(response.headers["x-noise"]) <= 132
        content = response.getvalue()
        assert content.startswith(b"\x1f\x8b\x08")
        decompressed = gzip.decompress(content)
        assert decompressed == b""

    def test_streaming_empty_brotli(self):
        response = self.client.get(
            "/streaming/empty/", headers={"accept-encoding": "br"}
        )

        assert response.status_code == HTTPStatus.OK
        assert response.headers["content-encoding"] == "br"
        assert response.headers["vary"] == "accept-encoding"
        assert 0 <= len(response.headers["x-noise"]) <= 132
        content = response.getvalue()
        assert content == b";"
        decompressed = brotli_decompress(content)
        assert decompressed == b""

    def test_streaming_empty_zstd(self):
        response = self.client.get(
            "/streaming/empty/", headers={"accept-encoding": "zstd"}
        )

        assert response.status_code == HTTPStatus.OK
        assert response.headers["content-encoding"] == "zstd"
        assert response.headers["vary"] == "accept-encoding"
        assert 0 <= len(response.headers["x-noise"]) <= 132
        content = response.getvalue()
        assert content.startswith(b"(\xb5/\xfd")
        decompressed = zstd_decompress(content)
        assert decompressed == b""

    def test_streaming_blanks_identity(self):
        response = self.client.get("/streaming/blanks/")

        assert response.status_code == HTTPStatus.OK
        assert "content-encoding" not in response.headers
        assert "vary" not in response.headers
        content = response.getvalue()
        assert content == b""

    def test_streaming_blanks_gzip(self):
        response = self.client.get(
            "/streaming/blanks/", headers={"accept-encoding": "gzip"}
        )

        assert response.status_code == HTTPStatus.OK
        assert response.headers["content-encoding"] == "gzip"
        assert response.headers["vary"] == "accept-encoding"
        assert 0 <= len(response.headers["x-noise"]) <= 132
        content = response.getvalue()
        assert content.startswith(b"\x1f\x8b\x08")
        decompressed = gzip.decompress(content)
        assert decompressed == b""

    def test_streaming_blanks_brotli(self):
        response = self.client.get(
            "/streaming/blanks/", headers={"accept-encoding": "br"}
        )

        assert response.status_code == HTTPStatus.OK
        assert response.headers["content-encoding"] == "br"
        assert response.headers["vary"] == "accept-encoding"
        assert 0 <= len(response.headers["x-noise"]) <= 132
        content = response.getvalue()
        assert content == b"k\x00\x03"
        decompressed = brotli_decompress(content)
        assert decompressed == b""

    def test_streaming_blanks_zstd(self):
        response = self.client.get(
            "/streaming/blanks/", headers={"accept-encoding": "zstd"}
        )

        assert response.status_code == HTTPStatus.OK
        assert response.headers["content-encoding"] == "zstd"
        assert response.headers["vary"] == "accept-encoding"
        assert 0 <= len(response.headers["x-noise"]) <= 132
        content = response.getvalue()
        assert content.startswith(b"(\xb5/\xfd")
        decompressed = zstd_decompress(content)
        assert decompressed == b""

    async def test_async_identity(self):
        response = await self.async_client.get("/async/")

        assert response.status_code == HTTPStatus.OK
        assert "content-encoding" not in response.headers
        assert "vary" not in response.headers
        assert response.content.decode() == basic_html

    async def test_async_gzip(self):
        response = await self.async_client.get(
            "/async/", headers={"accept-encoding": "gzip"}
        )

        assert response.status_code == HTTPStatus.OK
        assert response.headers["content-encoding"] == "gzip"
        assert response.headers["vary"] == "accept-encoding"
        assert 0 <= len(response.headers["x-noise"]) <= 132
        assert response.content.startswith(b"\x1f\x8b\x08")
        decompressed = gzip_decompress(response.content)
        assert decompressed.decode() == basic_html

    async def test_async_brotli(self):
        response = await self.async_client.get(
            "/async/", headers={"accept-encoding": "br"}
        )

        assert response.status_code == HTTPStatus.OK
        assert response.headers["content-encoding"] == "br"
        assert response.headers["vary"] == "accept-encoding"
        assert 0 <= len(response.headers["x-noise"]) <= 132
        assert response.content.startswith(b"\x1b]\x01\x00")
        decompressed = brotli_decompress(response.content)
        assert decompressed.decode() == basic_html

    async def test_async_zstd(self):
        response = await self.async_client.get(
            "/async/", headers={"accept-encoding": "zstd"}
        )

        assert response.status_code == HTTPStatus.OK
        assert response.headers["content-encoding"] == "zstd"
        assert response.headers["vary"] == "accept-encoding"
        assert 0 <= len(response.headers["x-noise"]) <= 132
        assert response.content.startswith(b"(\xb5/\xfd")
        decompressed = zstd_decompress(response.content)
        assert decompressed.decode() == basic_html

    async def test_async_streaming_identity(self):
        response = await self.async_client.get("/async/streaming/")

        assert isinstance(response, StreamingHttpResponse)  # type: ignore[unreachable]
        assert response.is_async  # type: ignore[unreachable]
        assert response.status_code == HTTPStatus.OK
        assert "content-encoding" not in response.headers
        assert "vary" not in response.headers

        streaming_content = cast(AsyncIterator[bytes], response.streaming_content)
        content = await anext(streaming_content)
        assert content == b"<!doctype html>\n"
        content += await anext(streaming_content)
        assert content == b"<!doctype html>\n<html>\n"
        async for chunk in streaming_content:
            content += chunk
        assert content.decode() == basic_html

    async def test_async_streaming_gzip(self):
        response = await self.async_client.get(
            "/async/streaming/", headers={"accept-encoding": "gzip"}
        )

        assert isinstance(response, StreamingHttpResponse)  # type: ignore[unreachable]
        assert response.is_async  # type: ignore[unreachable]
        assert response.status_code == HTTPStatus.OK
        assert response.headers["content-encoding"] == "gzip"
        assert response.headers["vary"] == "accept-encoding"
        assert 0 <= len(response.headers["x-noise"]) <= 132

        decompressor = zlib.decompressobj(zlib.MAX_WBITS | 16)  # gzip decoding
        content = b""
        streaming_content = cast(AsyncIterator[bytes], response.streaming_content)

        decompressed = decompressor.decompress(await anext(streaming_content))
        assert decompressed == b""
        content += decompressed

        decompressed = decompressor.decompress(await anext(streaming_content))
        assert decompressed == b"<!doctype html>\n"
        content += decompressed

        decompressed = decompressor.decompress(await anext(streaming_content))
        assert decompressed == b"<html>\n"
        content += decompressed

        async for chunk in streaming_content:
            content += decompressor.decompress(chunk)
        content += decompressor.flush()
        assert content.decode() == basic_html

    async def test_async_streaming_brotli(self):
        response = await self.async_client.get(
            "/async/streaming/", headers={"accept-encoding": "br"}
        )

        assert isinstance(response, StreamingHttpResponse)  # type: ignore[unreachable]
        assert response.is_async  # type: ignore[unreachable]
        assert response.status_code == HTTPStatus.OK
        assert response.headers["content-encoding"] == "br"
        assert response.headers["vary"] == "accept-encoding"
        assert 0 <= len(response.headers["x-noise"]) <= 132

        streaming_content = cast(AsyncIterator[bytes], response.streaming_content)
        decompressor = BrotliDecompressor()
        content = b""

        decompressed = decompressor.process(await anext(streaming_content))
        assert decompressed == b""
        content += decompressed

        decompressed = decompressor.process(await anext(streaming_content))
        assert decompressed == b"<!doctype html>\n"
        content += decompressed

        decompressed = decompressor.process(await anext(streaming_content))
        assert decompressed == b"<html>\n"
        content += decompressed

        async for chunk in streaming_content:
            content += decompressor.process(chunk)

        assert content.decode() == basic_html
        assert decompressor.is_finished()

    async def test_async_streaming_zstd(self):
        response = await self.async_client.get(
            "/async/streaming/", headers={"accept-encoding": "zstd"}
        )

        assert isinstance(response, StreamingHttpResponse)  # type: ignore[unreachable]
        assert response.is_async  # type: ignore[unreachable]
        assert response.status_code == HTTPStatus.OK
        assert response.headers["content-encoding"] == "zstd"
        assert response.headers["vary"] == "accept-encoding"
        assert 0 <= len(response.headers["x-noise"]) <= 132

        streaming_content = cast(AsyncIterator[bytes], response.streaming_content)
        decompressor = ZstdDecompressor()
        content = b""

        decompressed = decompressor.decompress(await anext(streaming_content))
        assert decompressed == b""
        content += decompressed

        decompressed = decompressor.decompress(await anext(streaming_content))
        assert decompressed == b"<!doctype html>\n"
        content += decompressed

        decompressed = decompressor.decompress(await anext(streaming_content))
        assert decompressed == b"<html>\n"
        content += decompressed

        async for chunk in streaming_content:
            content += decompressor.decompress(chunk)

        assert decompressor.eof
        assert decompressor.unused_data == b""
        assert content.decode() == basic_html

    async def test_async_streaming_empty_identity(self):
        response = await self.async_client.get("/async/streaming/empty/")

        assert isinstance(response, StreamingHttpResponse)  # type: ignore[unreachable]
        assert response.is_async  # type: ignore[unreachable]
        assert response.status_code == HTTPStatus.OK
        assert "content-encoding" not in response.headers
        assert "vary" not in response.headers
        streaming_content = cast(AsyncIterator[bytes], response.streaming_content)
        content = b""
        try:
            await anext(streaming_content)
        except StopAsyncIteration:
            pass
        else:  # pragma: no cover
            raise AssertionError("Expected StopAsyncIteration")
        assert content == b""

    async def test_async_streaming_empty_gzip(self):
        response = await self.async_client.get(
            "/async/streaming/empty/", headers={"accept-encoding": "gzip"}
        )

        assert isinstance(response, StreamingHttpResponse)  # type: ignore[unreachable]
        assert response.is_async  # type: ignore[unreachable]
        assert response.status_code == HTTPStatus.OK
        assert response.headers["content-encoding"] == "gzip"
        assert response.headers["vary"] == "accept-encoding"
        assert 0 <= len(response.headers["x-noise"]) <= 132
        streaming_content = cast(AsyncIterator[bytes], response.streaming_content)
        content = b""
        async for chunk in streaming_content:
            content += chunk
        decompressed = gzip.decompress(content)
        assert decompressed == b""

    async def test_async_streaming_empty_brotli(self):
        response = await self.async_client.get(
            "/async/streaming/empty/", headers={"accept-encoding": "br"}
        )

        assert isinstance(response, StreamingHttpResponse)  # type: ignore[unreachable]
        assert response.is_async  # type: ignore[unreachable]
        assert response.status_code == HTTPStatus.OK
        assert response.headers["content-encoding"] == "br"
        assert response.headers["vary"] == "accept-encoding"
        assert 0 <= len(response.headers["x-noise"]) <= 132
        streaming_content = cast(AsyncIterator[bytes], response.streaming_content)
        content = b""
        async for chunk in streaming_content:
            content += chunk
        decompressed = brotli_decompress(content)
        assert decompressed == b""

    async def test_async_streaming_empty_zstd(self):
        response = await self.async_client.get(
            "/async/streaming/empty/", headers={"accept-encoding": "zstd"}
        )

        assert isinstance(response, StreamingHttpResponse)  # type: ignore[unreachable]
        assert response.is_async  # type: ignore[unreachable]
        assert response.status_code == HTTPStatus.OK
        assert response.headers["content-encoding"] == "zstd"
        assert response.headers["vary"] == "accept-encoding"
        assert 0 <= len(response.headers["x-noise"]) <= 132
        streaming_content = cast(AsyncIterator[bytes], response.streaming_content)
        content = b""
        async for chunk in streaming_content:
            content += chunk
        decompressed = zstd_decompress(content)
        assert decompressed == b""

    async def test_async_streaming_blanks_identity(self):
        response = await self.async_client.get("/async/streaming/blanks/")

        assert isinstance(response, StreamingHttpResponse)  # type: ignore[unreachable]
        assert response.is_async  # type: ignore[unreachable]
        assert response.status_code == HTTPStatus.OK
        assert "content-encoding" not in response.headers
        assert "vary" not in response.headers
        streaming_content = cast(AsyncIterator[bytes], response.streaming_content)
        content = b""
        async for chunk in streaming_content:
            content += chunk
        assert content == b""

    async def test_async_streaming_blanks_gzip(self):
        response = await self.async_client.get(
            "/async/streaming/blanks/", headers={"accept-encoding": "gzip"}
        )

        assert isinstance(response, StreamingHttpResponse)  # type: ignore[unreachable]
        assert response.is_async  # type: ignore[unreachable]
        assert response.status_code == HTTPStatus.OK
        assert response.headers["content-encoding"] == "gzip"
        assert response.headers["vary"] == "accept-encoding"
        assert 0 <= len(response.headers["x-noise"]) <= 132
        streaming_content = cast(AsyncIterator[bytes], response.streaming_content)
        content = b""
        async for chunk in streaming_content:
            content += chunk
        decompressed = gzip.decompress(content)
        assert decompressed == b""

    async def test_async_streaming_blanks_brotli(self):
        response = await self.async_client.get(
            "/async/streaming/blanks/", headers={"accept-encoding": "br"}
        )

        assert isinstance(response, StreamingHttpResponse)  # type: ignore[unreachable]
        assert response.is_async  # type: ignore[unreachable]
        assert response.status_code == HTTPStatus.OK
        assert response.headers["content-encoding"] == "br"
        assert response.headers["vary"] == "accept-encoding"
        assert 0 <= len(response.headers["x-noise"]) <= 132
        streaming_content = cast(AsyncIterator[bytes], response.streaming_content)
        content = b""
        async for chunk in streaming_content:
            content += chunk
        decompressed = brotli_decompress(content)
        assert decompressed == b""

    async def test_async_streaming_blanks_zstd(self):
        response = await self.async_client.get(
            "/async/streaming/blanks/", headers={"accept-encoding": "zstd"}
        )

        assert isinstance(response, StreamingHttpResponse)  # type: ignore[unreachable]
        assert response.is_async  # type: ignore[unreachable]
        assert response.status_code == HTTPStatus.OK
        assert response.headers["content-encoding"] == "zstd"
        assert response.headers["vary"] == "accept-encoding"
        assert 0 <= len(response.headers["x-noise"]) <= 132
        streaming_content = cast(AsyncIterator[bytes], response.streaming_content)
        content = b""
        async for chunk in streaming_content:
            content += chunk
        decompressed = zstd_decompress(content)
        assert decompressed == b""

    def test_random(self):
        # Random data does not compress well, so it’s left uncompressed
        response = self.client.get("/random/", headers={"accept-encoding": "gzip"})

        assert response.status_code == HTTPStatus.OK
        assert "content-encoding" not in response.headers
        assert response.headers["vary"] == "accept-encoding"
        content = response.getvalue()
        assert len(content) == 100

    def test_binary(self):
        response = self.client.get("/binary/", headers={"accept-encoding": "gzip"})

        assert response.status_code == HTTPStatus.OK
        assert "content-encoding" not in response.headers
        assert "vary" not in response.headers
        content = response.getvalue()
        assert content.startswith(b"\x89PNG\r\n\x1a\n")

    def test_etag(self):
        response = self.client.get("/etag/", headers={"accept-encoding": "gzip"})

        assert response.status_code == HTTPStatus.OK
        assert response.headers["content-encoding"] == "gzip"
        assert response.headers["vary"] == "accept-encoding"
        assert 0 <= len(response.headers["x-noise"]) <= 132
        assert response.headers["etag"] == 'W/"12345"'
        assert response.content.startswith(b"\x1f\x8b\x08")

    @parametrize(
        "path",
        [
            ("/partial-content/",),
            ("/partial-content/no-range/",),
        ],
    )
    def test_partial_content(self, path: str) -> None:
        response = self.client.get(path, headers={"accept-encoding": "gzip"})

        assert response.status_code == HTTPStatus.PARTIAL_CONTENT
        assert "content-encoding" not in response.headers
        assert "vary" not in response.headers
        assert response.content.startswith(b"<!doctype html>")

    compression_level_cases: dict[
        str,
        tuple[
            str,
            int,
            Callable[[bytes, int], bytes],
            Callable[[Iterator[bytes], int], Iterator[bytes]],
        ],
    ] = {
        "gzip": (
            "gzip_compression_level",
            1,
            lambda content, level: gzip.compress(content, compresslevel=level, mtime=0),
            lambda chunks, level: gzip_compress_sequence(chunks, level=level),
        ),
        "br": (
            "brotli_compression_quality",
            11,
            lambda content, level: brotli_compress(content, quality=level),
            lambda chunks, level: brotli_compress_sequence(chunks, quality=level),
        ),
        "zstd": (
            "zstandard_compression_level",
            -5,
            lambda content, level: zstd_compress(content, level=level),
            lambda chunks, level: zstd_compress_sequence(chunks, level=level),
        ),
    }

    @parametrize("coding", [("gzip",), ("br",), ("zstd",)])
    def test_compression_level(self, coding: str) -> None:
        attr, level, compress, _ = self.compression_level_cases[coding]
        content = basic_html.encode()
        default_level = getattr(HttpCompressionMiddleware, attr)
        assert compress(content, level) != compress(content, default_level)

        with mock.patch.object(HttpCompressionMiddleware, attr, level):
            response = self.client.get("/", headers={"accept-encoding": coding})

        assert response.status_code == HTTPStatus.OK
        assert response.headers["content-encoding"] == coding
        assert response.content == compress(content, level)

    @parametrize("coding", [("gzip",), ("br",), ("zstd",)])
    def test_compression_level_streaming(self, coding: str) -> None:
        attr, level, _, compress_sequence = self.compression_level_cases[coding]
        lines = [line.encode() for line in basic_html.splitlines(keepends=True)]

        with mock.patch.object(HttpCompressionMiddleware, attr, level):
            response = self.client.get(
                "/streaming/", headers={"accept-encoding": coding}
            )

        assert isinstance(response, StreamingHttpResponse)  # type: ignore[unreachable]
        assert response.headers["content-encoding"] == coding  # type: ignore[unreachable]
        content = b"".join(cast(Iterator[bytes], response.streaming_content))
        assert content == b"".join(compress_sequence(iter(lines), level))

    @parametrize("coding", [("gzip",), ("br",), ("zstd",)])
    async def test_compression_level_async_streaming(self, coding: str) -> None:
        attr, level, _, compress_sequence = self.compression_level_cases[coding]
        lines = [line.encode() for line in basic_html.splitlines(keepends=True)]

        with mock.patch.object(HttpCompressionMiddleware, attr, level):
            response = await self.async_client.get(
                "/async/streaming/", headers={"accept-encoding": coding}
            )

        assert isinstance(response, StreamingHttpResponse)  # type: ignore[unreachable]
        assert response.is_async  # type: ignore[unreachable]
        assert response.headers["content-encoding"] == coding
        content = b"".join(
            [
                chunk
                async for chunk in cast(
                    AsyncIterator[bytes], response.streaming_content
                )
            ]
        )
        assert content == b"".join(compress_sequence(iter(lines), level))

    @parametrize(
        "status",
        [
            (HTTPStatus.CONTINUE,),
            (HTTPStatus.EARLY_HINTS,),
            (HTTPStatus.NO_CONTENT,),
            (HTTPStatus.RESET_CONTENT,),
            (HTTPStatus.NOT_MODIFIED,),
        ],
    )
    def test_no_body_status(self, status: HTTPStatus) -> None:
        # Content is still set, to check that a misbehaving view isn't encoded.
        middleware = HttpCompressionMiddleware(
            lambda request: HttpResponse(basic_html, status=status)
        )
        request = RequestFactory().get("/", headers={"accept-encoding": "gzip"})

        response = middleware(request)

        assert isinstance(response, HttpResponse)
        assert response.status_code == status
        assert "content-encoding" not in response.headers
        if status == HTTPStatus.NOT_MODIFIED:
            assert response.headers["vary"] == "accept-encoding"
        else:
            assert "vary" not in response.headers
        assert response.content.decode() == basic_html

    @parametrize(
        "status",
        [
            (HTTPStatus.CONTINUE,),
            (HTTPStatus.EARLY_HINTS,),
            (HTTPStatus.NO_CONTENT,),
            (HTTPStatus.RESET_CONTENT,),
            (HTTPStatus.NOT_MODIFIED,),
        ],
    )
    def test_no_body_status_streaming(self, status: HTTPStatus) -> None:
        middleware = HttpCompressionMiddleware(
            lambda request: StreamingHttpResponse([], status=status)
        )
        request = RequestFactory().get("/", headers={"accept-encoding": "gzip"})

        response = middleware(request)

        assert isinstance(response, StreamingHttpResponse)
        assert response.status_code == status
        assert "content-encoding" not in response.headers
        if status == HTTPStatus.NOT_MODIFIED:
            assert response.headers["vary"] == "accept-encoding"
        else:
            assert "vary" not in response.headers
        assert b"".join(response) == b""

    @parametrize(
        "status",
        [
            (HTTPStatus.NO_CONTENT,),
            (HTTPStatus.RESET_CONTENT,),
            (HTTPStatus.NOT_MODIFIED,),
        ],
    )
    async def test_no_body_status_async_streaming(self, status: HTTPStatus) -> None:
        async def empty() -> AsyncIterator[bytes]:
            if False:  # pragma: no cover
                yield b""  # type: ignore[unreachable]

        async def get_response(request: HttpRequest) -> StreamingHttpResponse:
            return StreamingHttpResponse(empty(), status=status)

        middleware = HttpCompressionMiddleware(get_response)
        request = RequestFactory().get("/", headers={"accept-encoding": "gzip"})

        response = await middleware(request)  # type: ignore [misc]

        assert isinstance(response, StreamingHttpResponse)
        assert response.status_code == status
        assert "content-encoding" not in response.headers
        if status == HTTPStatus.NOT_MODIFIED:
            assert response.headers["vary"] == "accept-encoding"
        else:
            assert "vary" not in response.headers
        assert b"".join([chunk async for chunk in response]) == b""

    @parametrize(
        "accept_encoding",
        [("gzip",), ("",)],
    )
    def test_not_modified_vary(self, accept_encoding: str) -> None:
        # As produced by ConditionalGetMiddleware, which copies the view's
        # headers, not including those added by this middleware.
        middleware = HttpCompressionMiddleware(
            lambda request: HttpResponseNotModified(headers={"Vary": "Cookie"})
        )
        request = RequestFactory().get(
            "/", headers={"accept-encoding": accept_encoding}
        )

        response = middleware(request)

        assert isinstance(response, HttpResponse)
        assert response.status_code == HTTPStatus.NOT_MODIFIED
        assert "content-encoding" not in response.headers
        assert response.headers["vary"] == "Cookie, accept-encoding"
        assert response.content == b""

    def test_accept_ranges_removed(self):
        middleware = HttpCompressionMiddleware(
            lambda request: HttpResponse(basic_html, headers={"Accept-Ranges": "bytes"})
        )
        request = RequestFactory().get("/", headers={"accept-encoding": "gzip"})

        response = middleware(request)

        assert isinstance(response, HttpResponse)
        assert response.headers["content-encoding"] == "gzip"
        assert "accept-ranges" not in response.headers

    def test_accept_ranges_removed_streaming(self):
        middleware = HttpCompressionMiddleware(
            lambda request: StreamingHttpResponse(
                [basic_html.encode()], headers={"Accept-Ranges": "bytes"}
            )
        )
        request = RequestFactory().get("/", headers={"accept-encoding": "gzip"})

        response = middleware(request)

        assert isinstance(response, StreamingHttpResponse)
        assert response.headers["content-encoding"] == "gzip"
        assert "accept-ranges" not in response.headers

    @parametrize(
        "accept_encoding,content",
        [
            # Not compressed: client doesn't accept any coding
            ("", basic_html),
            # Not compressed: too short
            ("gzip", "short"),
        ],
    )
    def test_accept_ranges_kept_uncompressed(
        self, accept_encoding: str, content: str
    ) -> None:
        middleware = HttpCompressionMiddleware(
            lambda request: HttpResponse(content, headers={"Accept-Ranges": "bytes"})
        )
        request = RequestFactory().get(
            "/", headers={"accept-encoding": accept_encoding}
        )

        response = middleware(request)

        assert isinstance(response, HttpResponse)
        assert "content-encoding" not in response.headers
        assert response.headers["accept-ranges"] == "bytes"

    def test_random_bytes_disabled(self):
        with mock.patch.object(HttpCompressionMiddleware, "max_random_bytes", 0):
            response = self.client.get("/", headers={"accept-encoding": "gzip"})

        assert response.status_code == HTTPStatus.OK
        assert response.headers["content-encoding"] == "gzip"
        assert response.headers["vary"] == "accept-encoding"
        assert "x-noise" not in response.headers

    @parametrize(
        "content_type,expected",
        [
            # All types that should match
            ("application/atom+xml", True),
            ("application/eot", True),
            ("application/font", True),
            ("application/geo+json", True),
            ("application/graphql+json", True),
            ("application/javascript", True),
            ("application/json", True),
            ("application/ld+json", True),
            ("application/manifest+json", True),
            ("application/opentype", True),
            ("application/otf", True),
            ("application/rss+xml", True),
            ("application/truetype", True),
            ("application/ttf", True),
            (r"application/vnd.api+json", True),
            (r"application/vnd.ms-fontobject", True),
            ("application/wasm", True),
            ("application/x-httpd-cgi", True),
            ("application/x-javascript", True),
            ("application/x-opentype", True),
            ("application/x-otf", True),
            ("application/x-perl", True),
            ("application/x-protobuf", True),
            ("application/x-ttf", True),
            ("application/xhtml+xml", True),
            ("application/xml", True),
            ("font/otf", True),
            ("font/ttf", True),
            ("font/collection", True),
            ("font/sfnt", True),
            ("font/woff", False),
            ("font/woff2", False),
            ("image/svg+xml", True),
            ("image/vnd.microsoft.icon", True),
            ("image/x-icon", True),
            ("multipart/bag", True),
            ("multipart/mixed", True),
            ("text/css", True),
            ("text/csv", True),
            ("text/html", True),
            ("text/plain", True),
            ("text/whatever", True),
            # Check case-insensitivity
            ("TEXT/HTML", True),
            ("TeXt/HtMl", True),
            # Binary types
            ("application/gzip", False),
            ("application/octet-stream", False),
            ("application/zip", False),
            ("image/jpeg", False),
            ("image/png", False),
            ("video/mp4", False),
            # A shared prefix is not a match.
            ("application/font-sfnt", False),
            ("application/json-seq", False),
            ("application/jsonp", False),
            ("application/xhtml+xmlfoo", False),
            ("application/xml-dtd", False),
            # application/graphql is not application/graphql+json.
            ("application/graphql", False),
            # Legacy WOFF types
            ("application/font-woff", False),
            ("application/font-woff2", False),
        ],
    )
    def test_content_type_re(self, content_type: str, expected: bool) -> None:
        match = HttpCompressionMiddleware.content_type_re.match(content_type)
        assert bool(match) == expected

    @parametrize(
        "content_type,compressed",
        [
            ("application/json", True),
            ("application/json; charset=utf-8", True),
            ("application/json-seq", False),
            ("application/jsonp", False),
            ("application/xhtml+xml", True),
            ("application/xhtml+xmlfoo", False),
            ("application/graphql", False),
            ("application/graphql+json", True),
        ],
    )
    def test_content_type_gzip(self, content_type: str, compressed: bool) -> None:
        middleware = HttpCompressionMiddleware(
            lambda request: HttpResponse(basic_html, content_type=content_type)
        )
        request = RequestFactory().get("/", headers={"accept-encoding": "gzip"})

        response = middleware(request)

        assert isinstance(response, HttpResponse)
        if compressed:
            assert response.headers["content-encoding"] == "gzip"
            assert response.content.startswith(b"\x1f\x8b\x08")
        else:
            assert "content-encoding" not in response.headers
            assert response.content.decode() == basic_html


class UpstreamSourceTests(SimpleTestCase):
    @pytest.mark.skipif(django.VERSION < (6, 0), reason="Django 6.0+")
    def test_expected_upstream_source(self):
        # Fail when upstream source changes.
        source = inspect.getsource(django_middleware_gzip)
        expected = dedent("""\
        from django.utils.cache import patch_vary_headers
        from django.utils.deprecation import MiddlewareMixin
        from django.utils.regex_helper import _lazy_re_compile
        from django.utils.text import acompress_sequence, compress_sequence, compress_string

        re_accepts_gzip = _lazy_re_compile(r"\\bgzip\\b")


        class GZipMiddleware(MiddlewareMixin):
            \"\"\"
            Compress content if the browser allows gzip compression.
            Set the Vary header accordingly, so that caches will base their storage
            on the Accept-Encoding header.
            \"\"\"

            max_random_bytes = 100

            def process_response(self, request, response):
                # It's not worth attempting to compress really short responses.
                if not response.streaming and len(response.content) < 200:
                    return response

                # Avoid gzipping if we've already got a content-encoding.
                if response.has_header("Content-Encoding"):
                    return response

                patch_vary_headers(response, ("Accept-Encoding",))

                ae = request.META.get("HTTP_ACCEPT_ENCODING", "")
                if not re_accepts_gzip.search(ae):
                    return response

                if response.streaming:
                    if response.is_async:
                        response.streaming_content = acompress_sequence(
                            response.streaming_content,
                            max_random_bytes=self.max_random_bytes,
                        )
                    else:
                        response.streaming_content = compress_sequence(
                            response.streaming_content,
                            max_random_bytes=self.max_random_bytes,
                        )
                    # Delete the `Content-Length` header for streaming content, because
                    # we won't know the compressed size until we stream it.
                    del response.headers["Content-Length"]
                else:
                    # Return the compressed content only if it's actually shorter.
                    compressed_content = compress_string(
                        response.content,
                        max_random_bytes=self.max_random_bytes,
                    )
                    if len(compressed_content) >= len(response.content):
                        return response
                    response.content = compressed_content
                    response.headers["Content-Length"] = str(len(response.content))

                # If there is a strong ETag, make it weak to fulfill the requirements
                # of RFC 9110 Section 8.8.1 while also allowing conditional request
                # matches on ETags.
                etag = response.get("ETag")
                if etag and etag.startswith('"'):
                    response.headers["ETag"] = "W/" + etag
                response.headers["Content-Encoding"] = "gzip"

                return response
        """)
        assert source == expected


py314 = sys.version_info >= (3, 14)


def run_python(code: str) -> str:
    result = subprocess.run(
        [sys.executable, "-c", dedent(code)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


@pytest.mark.skipif(not py314, reason="Python 3.14+ only")
class MissingZstdTests(SimpleTestCase):
    """
    Simulate Python 3.14+ builds without libzstd, such as on Azure App Service.
    """

    def test_no_zstd(self):
        output = run_python("""\
            import sys

            sys.modules["_zstd"] = None
            sys.modules["backports.zstd"] = None

            from django_http_compression import middleware

            print(middleware.HAVE_ZSTD)
            print(middleware.best_coding("zstd, br, gzip"))
            print(middleware.best_coding("zstd"))
        """)
        assert output.split() == ["False", "br", "identity"]

    def test_backports_zstd_fallback(self):
        output = run_python("""\
            import sys
            import types

            sys.modules["_zstd"] = None
            fake = types.ModuleType("backports.zstd")
            fake.ZstdCompressor = object()
            fake.compress = object()
            sys.modules.setdefault("backports", types.ModuleType("backports"))
            sys.modules["backports.zstd"] = fake

            from django_http_compression import middleware

            print(middleware.HAVE_ZSTD)
            print(middleware.ZstdCompressor is fake.ZstdCompressor)
            print(middleware.best_coding("zstd, br, gzip"))
        """)
        assert output.split() == ["True", "True", "zstd"]


class BestCodingTests(ParametrizedTestCase, SimpleTestCase):
    @parametrize(
        "given,expected",
        [
            # Huge
            ("gzip, " * 1000, "identity"),
            # Empty
            ("", "identity"),
            (",", "identity"),
            (",,,", "identity"),
            ("   ", "identity"),
            (", , ,", "identity"),
            (" , , ", "identity"),
            # Star
            ("*", "identity"),
            (" * ", "identity"),
            ("*;q=0", "identity"),
            ("*;q=0.0", "identity"),
            ("*;q=0.1", "identity"),
            ("*;q=0.5", "identity"),
            ("*;q=0.9", "identity"),
            ("*;q=1", "identity"),
            ("*;q=garbage", "identity"),
            ("*;q=,gzip", "gzip"),
            # Star with others
            ("gzip, *", "gzip"),
            ("zstd, *", "zstd"),
            ("gzip, br, *", "br"),
            ("gzip;q=0.5, *", "gzip"),
            ("gzip, *;q=0", "gzip"),
            # Supported
            ("gzip", "gzip"),
            ("br", "br"),
            ("gzip, br", "br"),
            ("br, gzip", "br"),
            ("zstd, gzip", "zstd"),
            ("gzip, zstd", "zstd"),
            ("br, zstd", "zstd"),
            ("zstd, br", "zstd"),
            ("gzip, br, zstd", "zstd"),
            ("zstd, br, gzip", "zstd"),
            ("br, gzip, zstd", "zstd"),
            ("zstd, gzip, br", "zstd"),
            # Quality values
            ("gzip;q=0", "identity"),
            ("gzip;q=whatever", "identity"),
            ("gzip;q=0.9", "gzip"),
            ("br;q=0.9", "br"),
            ("zstd;q=0.9", "zstd"),
            ("gzip;q=0.5, br;q=0.9", "br"),
            ("br;q=0.5, gzip;q=0.9", "gzip"),
            ("zstd;q=0.5, gzip;q=0.9", "gzip"),
            ("gzip;q=0.5, zstd;q=0.9", "zstd"),
            ("br;q=0.5, zstd;q=0.9", "zstd"),
            ("zstd;q=0.5, br;q=0.9", "br" if py314 else "br"),
            ("zstd;q=0.5, br", "br"),
            ("gzip;q=0.9, br;q=0.5", "gzip"),
            ("br;q=0.9, gzip;q=0.5", "br"),
            ("zstd;q=0.9, gzip;q=0.5", "zstd"),
            ("gzip;q=0.9, zstd;q=0.5", "gzip"),
            ("br;q=0.9, zstd;q=0.5", "br"),
            ("zstd;q=0.9, br;q=0.5", "zstd"),
            ("gzip;q=0.8, br;q=0.9, zstd;q=0.7", "br"),
            ("br;q=0.8, gzip;q=0.9, zstd;q=0.7", "gzip"),
            ("zstd;q=0.8, gzip;q=0.9, br;q=0.7", "gzip"),
            ("gzip;q=0.8, zstd;q=0.9, br;q=0.7", "zstd"),
            ("br;q=0.8, zstd;q=0.9, gzip;q=0.7", "zstd"),
            ("zstd;q=0.8, br;q=0.9, gzip;q=0.7", "br"),
            # Unsupported
            ("supercompression", "identity"),
            ("supercompression, gzip", "gzip"),
            ("gzip, supercompression", "gzip"),
            ("supercompression;q=0.9, gzip;q=0.8", "gzip"),
            ("gzip;q=0.9, supercompression;q=0.8", "gzip"),
            ("zstd, gzip, supercompression", "zstd"),
            # Unknown parameters
            ("gzip;anything=1", "identity"),
            ("gzip;anything=1;other=2", "identity"),
            ("gzip; q=0.9; anything=1", "identity"),
            ("gzip; anything=1; q=0.9", "identity"),
            # Case-insensitivity
            ("GZIP", "gzip"),
            ("Br", "br"),
            ("ZSTD", "zstd"),
            ("gzip;Q=0.5, br;Q=0.9", "br"),
            # x-gzip alias
            ("x-gzip", "gzip"),
            ("X-GZIP", "gzip"),
            ("x-gzip;q=0.5", "gzip"),
            ("x-gzip;q=0", "identity"),
            ("x-gzip, br", "br"),
            ("x-gzip;q=0.9, br;q=0.5", "gzip"),
        ],
    )
    def test_best_coding(self, given, expected):
        assert best_coding(given) == expected
