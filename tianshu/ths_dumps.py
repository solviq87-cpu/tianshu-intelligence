"""Market Dumps transport and private Parquet boundary. Optional offline PyArrow decoder.

Verify the approved decoder and budget before requesting a signed URL.
The signed response, query string and URL are never collection receipts.
"""
from contextlib import closing
from hashlib import sha256
from http.client import HTTPSConnection
import os
from pathlib import Path
import stat
from tempfile import TemporaryFile
from time import monotonic
from urllib.parse import urlsplit

from contracts.observation import parse_timestamp
from . import ths
from .batch import capacity
from .facts import _check
from .ths_dump_rows import KINDS, validate
from .ths_dump_store import ingest


ENDPOINTS = {k: "https://fuyao.aicubes.cn/api/dump/market-dumps/"+k+"/download-url" for k in KINDS}


DEFAULT_DECODER = object()


def _permit(reader, kind, decoder, preview):
    _check(type(preview) is bool and (not preview or kind == "daily-k-10d"), "仅近十日文件允许只读预检")
    grant = reader.plan["financial_api"]["market_dumps"]
    validate(grant)
    if decoder is DEFAULT_DECODER:
        from .ths_parquet import decoder as factory
        decoder = factory(kind, grant)
    _check(kind in grant["kinds"] and callable(decoder), "导出范围或本地 Parquet 解码器未获准")
    reader.checked_time()
    _check(capacity(reader.path, grant["max_file_bytes"] + 3*grant["max_bytes"])["enough"],
           "下载、临时排序和留档空间不足")
    return grant, decoder


def _hash_file(file, limit):
    size = file.seek(0, os.SEEK_END)
    _check(12 < size <= limit, "文件为空、截断或超限")
    file.seek(0)
    _check(file.read(4) == b"PAR1", "缺 Parquet 标识")
    file.seek(-8, os.SEEK_END)
    length = int.from_bytes(file.read(4), "little")
    _check(0 < length <= size-12 and file.read(4) == b"PAR1", "Parquet 尾部无效")
    file.seek(0)
    digest = sha256()
    while chunk := file.read(1 << 20):
        digest.update(chunk)
    file.seek(0)
    return digest.hexdigest()


def _consume(reader, kind, stream, grant, decoder, preview):
    received = reader.checked_time()
    digest = _hash_file(stream, grant["max_file_bytes"])

    def batches():
        yield from decoder(stream)
        _check(digest == _hash_file(stream, grant["max_file_bytes"]), "解码期间文件发生变化")

    return ingest(reader, kind, batches(), received, digest=digest, max_rows=grant["max_rows"],
                  max_bytes=grant["max_bytes"], preview=preview)


def local_file(reader, kind, path, *, decoder=DEFAULT_DECODER, preview=False):
    """Local grant and same-descriptor hash check. The mtime is not the receipt time."""
    grant, decoder = _permit(reader, kind, decoder, preview)
    path = Path(path).absolute()
    _check(path == path.resolve() and not path.parent.stat().st_mode & 0o022, "须使用私有目录中的原始文件")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        _check(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_nlink == 1
               and not info.st_mode & 0o077, "导出文件必须为本人私有普通文件")
        return _consume(reader, kind, stream, grant, decoder, preview)


def _ticket(status, body, now, host):
    data = ths._envelope(status, body, items=False)
    try:
        address = data["presigned_url"]
        expiry = parse_timestamp(data["presigned_url_expires_at"])
        url = urlsplit(address)
        ok = (address.isascii() and address.isprintable() and not set(" #\\").intersection(address)
              and url.scheme == "https" and url.netloc == host and url.path.startswith("/")
              and not url.path.startswith("//") and url.query and not expiry.utcoffset() and now < expiry)
    except (AttributeError, TypeError, KeyError, ValueError):
        ok = False
    _check(ok, "下载许可无效、跨域或已过期")
    return url, expiry


def _copy(reader, grant, ticket, stream):
    """An HTTPS request only to the pinned object host. No redirects, retries or API key."""
    url, expiry = ticket
    now = reader.checked_time()
    end = parse_timestamp(reader.plan["valid_until"])
    _check(now < expiry and now < end, "下载许可已过期")
    timeout = min(reader.plan["timeout_ms"]/1000, (end-now).total_seconds())
    deadline = monotonic() + timeout
    with closing(HTTPSConnection(url.hostname, timeout=timeout)) as client:
        client.request("GET", url.path+"?"+url.query, headers={"Connection": "close"})
        with client.getresponse() as response:
            lengths = response.headers.get_all("Content-Length", [])
            _check(response.status == 200 and not response.chunked and not response.getheader("Content-Encoding")
                   and len(lengths) == 1 and lengths[0].isdigit()
                   and 0 < int(lengths[0]) <= grant["max_file_bytes"], "下载状态或长度不符")
            remaining = int(lengths[0])
            while remaining:
                reader.checked_time()
                chunk = response.read(min(1 << 20, remaining))
                _check(chunk and monotonic() < deadline, "下载截断或超时")
                stream.write(chunk)
                remaining -= len(chunk)


def collect(reader, kind, *, decoder=DEFAULT_DECODER, authorize, preview=False):
    """Use the shared quota function. Never call Reader.once on a signing response."""
    grant, decoder = _permit(reader, kind, decoder, preview)
    host = grant["download_host"]
    _check(host is not None, "未核准签名文件下载域名")
    ticket, _, _ = authorize(reader, "daily", ENDPOINTS[kind], {},
                             lambda status, body, at: _ticket(status, body, at, host))
    with TemporaryFile(dir=reader.path.parent) as stream:
        try:
            _copy(reader, grant, ticket, stream)
        except Exception:
            # Transport exceptions may contain a complete path and query string.
            raise ValueError("下载未完成，未导入，重试需重新签出") from None
        return _consume(reader, kind, stream, grant, decoder, preview)
