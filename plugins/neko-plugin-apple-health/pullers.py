"""Outbound health transports with bounded responses and pinned HTTPS connections."""

import asyncio
import base64
import http.client
import json
import re
import socket
import time
import xml.etree.ElementTree as ET
from contextlib import suppress
from dataclasses import dataclass
from threading import Timer
from urllib.parse import quote, unquote, urlencode, urljoin, urlsplit, urlunsplit

from backend.core.public_network import is_public_address

MAX_PAYLOAD = 2 * 1024 * 1024
MAX_PULL_RESPONSE = 4 * 1024 * 1024
MESSAGE_ID = re.compile(r"msg:[0-9]{13}:[0-9a-f]{8}\Z")
DAV = "{DAV:}"
PROPERTIES = b"""<d:propfind xmlns:d="DAV:"><d:prop>
<d:resourcetype/><d:getetag/><d:getlastmodified/><d:getcontentlength/><d:getcontenttype/>
</d:prop></d:propfind>"""


class PullError(ValueError):
    pass


def https_endpoint(value, *, origin=False):
    try:
        url = urlsplit(value)
        path = unquote(url.path, errors="strict")
        if (
            not value.startswith("https://")
            or not url.hostname
            or url.username is not None
            or url.port == 0
            or any(c.isspace() or ord(c) < 32 or c in "\\?#\x7f" for c in value)
            or any(ord(c) < 32 or c in "\\%?#\x7f" for c in path)
            or any(part in {".", ".."} for part in path.split("/"))
            or "//" in path
            or re.search(r"%2f", url.path, re.I)
            or (origin and url.path not in {"", "/"})
        ):
            raise ValueError
        host = url.hostname.encode("idna").decode("ascii")
        if ":" in host:
            host = f"[{host}]"
        authority = host + (f":{url.port}" if url.port not in {None, 443} else "")
        return urlunsplit(("https", authority, quote(path, safe="/-._~"), "", ""))
    except (ValueError, UnicodeError):
        raise PullError(
            "请填写有效的 HTTPS 地址，地址中不能包含凭证、查询参数或片段"
        ) from None


async def public_addresses(host, port):
    try:
        records = await asyncio.get_running_loop().getaddrinfo(
            host, port, type=socket.SOCK_STREAM
        )
        addresses = list(dict.fromkeys(record[4][0] for record in records))
        if addresses and all(
            "%" not in address and is_public_address(address) for address in addresses
        ):
            return addresses
    except (OSError, ValueError):
        raise PullError("无法解析同步服务的域名") from None
    raise PullError("同步服务必须解析为公网地址")


class SafeOutboundClient:
    async def request(self, method, url, *, headers=None, body=None, limit=MAX_PAYLOAD):
        # Query strings are constructed by the relay client after validating its base.
        target = urlsplit(url)
        https_endpoint(target._replace(query="").geturl())
        host, port = target.hostname, target.port or 443
        try:
            async with asyncio.timeout(8):
                deadline = time.monotonic() + 7
                addresses = await public_addresses(host, port)
                return await asyncio.to_thread(
                    self.exchange,
                    method,
                    target,
                    port,
                    addresses,
                    headers,
                    body,
                    limit,
                    deadline,
                )
        except (OSError, http.client.HTTPException, ValueError, TimeoutError) as exc:
            if isinstance(exc, PullError):
                raise
            raise PullError(
                "无法直连同步服务，请检查 HTTPS 证书、公网出站和网络连通性"
            ) from None

    @staticmethod
    def exchange(method, target, port, addresses, headers, body, limit, deadline):
        def remaining_time():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            return remaining

        def connect(_address, _timeout, source_address):
            for address in addresses:
                remaining = remaining_time()
                try:
                    sock = socket.create_connection(
                        (address, port), min(2, remaining), source_address
                    )
                except OSError:
                    continue
                try:
                    sock.settimeout(min(2, remaining_time()))
                except OSError:
                    sock.close()
                    raise
                return sock
            raise OSError("connection unavailable")

        connection = http.client.HTTPSConnection(
            target.hostname, port, timeout=remaining_time()
        )
        # Retain the original origin for Host, TLS SNI and certificate validation.
        connection._create_connection = connect
        response = timer = None
        try:
            path = target.path or "/"
            if target.query:
                path += "?" + target.query
            connection.connect()
            # getresponse() can detach this socket for a Connection: close response.
            sock = connection.sock

            def stop_reading():
                with suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)

            # A single HTTP operation may perform several socket calls.
            timer = Timer(remaining_time(), stop_reading)
            timer.daemon = True
            timer.start()
            sock.settimeout(remaining_time())
            connection.request(
                method, path, body, {"Accept-Encoding": "identity", **(headers or {})}
            )
            sock.settimeout(remaining_time())
            response = connection.getresponse()
            remaining_time()
            if 300 <= response.status < 400:
                raise PullError("同步服务返回了重定向，请直接填写最终 HTTPS 地址")
            if response.status >= 400 or limit == 0:
                return response.status, response.headers, b""
            length = response.getheader("Content-Length")
            if length and (not length.isdecimal() or int(length) > limit):
                raise PullError("同步响应超过大小限制")
            data = bytearray()
            while True:
                sock.settimeout(remaining_time())
                chunk = response.read1(min(65536, limit + 1 - len(data)))
                remaining_time()
                if not chunk:
                    return response.status, response.headers, bytes(data)
                data.extend(chunk)
                if len(data) > limit:
                    raise PullError("同步响应超过大小限制")
        finally:
            if timer is not None:
                timer.cancel()
            if response is not None:
                response.close()
            connection.close()


def check_status(status, expected, *, webdav=False):
    if status in expected:
        return
    if status in {401, 403}:
        raise PullError(
            "请检查 WebDAV 账号和应用专用密码" if webdav else "请检查中继 PULL_TOKEN"
        )
    if status == 404:
        raise PullError(
            "请先创建 WebDAV 同步目录" if webdav else "中继端点不存在，请检查部署和地址"
        )
    if status == 429:
        raise PullError("同步服务请求频率受限")
    if status == 412:
        raise PullError("远端文件已变化，下次同步将重新检查")
    raise PullError(f"同步服务返回 HTTP {status}")


class ReverseBarkPuller:
    def __init__(self, client, base, token):
        self.client = client
        self.base = https_endpoint(base, origin=True).rstrip("/")
        self.headers = {"Authorization": f"Bearer {token}"}

    async def request(self, method, path, payload=None):
        headers = self.headers
        body = None
        if payload is not None:
            body = json.dumps(payload).encode()
            headers = {**headers, "Content-Type": "application/json"}
        status, _, raw = await self.client.request(
            method,
            self.base + path,
            headers=headers,
            body=body,
            limit=MAX_PULL_RESPONSE,
        )
        check_status(status, {200})
        try:
            response = json.loads(raw)
            if isinstance(response, dict) and response.get("ok") is True:
                return response
        except (ValueError, RecursionError):
            pass
        raise PullError("中继返回了无效响应")

    async def test(self):
        info = await self.request("GET", "/health")
        if info.get("service") != "neko-health-relay" or info.get("version") != "1":
            raise PullError("中继协议版本不兼容")

    async def pull(self, cursor):
        params = {"limit": 20}
        if cursor:
            params["cursor"] = cursor
        page = await self.request("GET", "/pull?" + urlencode(params))
        items, more, cursor = (
            page.get("items"),
            page.get("has_more"),
            page.get("cursor", ""),
        )
        if (
            not isinstance(items, list)
            or len(items) > 20
            or type(more) is not bool
            or not isinstance(cursor, str)
            or len(cursor) > 2048
            or any(
                not isinstance(item, dict)
                or not isinstance(item.get("id"), str)
                or not MESSAGE_ID.fullmatch(item["id"])
                for item in items
            )
        ):
            raise PullError("中继返回了无效的消息列表")
        return items, more, cursor

    async def ack(self, ids):
        if ids:
            result = await self.request("POST", "/ack", {"ids": ids})
            if result.get("deleted") != len(ids):
                raise PullError("中继未确认删除全部已处理消息")


@dataclass(frozen=True)
class WebDAVFile:
    url: str
    name: str
    etag: str
    modified: str


def normalize_etag(value):
    value = value.strip(" \t")
    if not re.fullmatch(r'(?:[Ww]/)?"[\x21\x23-\x7e\x80-\xff]{0,512}"', value):
        return ""
    return "W/" + value[2:] if value.startswith("w/") else value


class WebDAVPuller:
    def __init__(self, client, base, username, password):
        self.client = client
        self.base = https_endpoint(base).rstrip("/") + "/"
        credential = base64.b64encode(f"{username}:{password}".encode()).decode()
        self.headers = {"Authorization": "Basic " + credential}

    async def request(
        self, method, url, expected, *, headers=None, body=None, limit=MAX_PAYLOAD
    ):
        status, response_headers, raw = await self.client.request(
            method,
            url,
            headers={**self.headers, **(headers or {})},
            body=body,
            limit=limit,
        )
        check_status(status, expected, webdav=True)
        return response_headers, raw

    async def list_files(self):
        _, raw = await self.request(
            "PROPFIND",
            self.base,
            {207},
            headers={"Depth": "1", "Content-Type": "application/xml; charset=utf-8"},
            body=PROPERTIES,
        )
        try:
            # Decode first so UTF-16/32 declarations cannot evade the markup check.
            xml = raw.decode("utf-8-sig")
            if "\x00" in xml or re.search(r"<!\s*(?:DOCTYPE|ENTITY)", xml, re.I):
                raise ValueError
            root = ET.fromstring(xml)
            if root.tag != DAV + "multistatus":
                raise ValueError
        except (ValueError, ET.ParseError):
            raise PullError("WebDAV 返回了无效的目录 XML") from None

        files = {}
        for entry in root.findall(DAV + "response"):
            href = entry.findtext(DAV + "href", "")
            if not href:
                continue
            # Validate the supplied path before urljoin can normalize dot segments.
            if href.startswith("//"):
                raise PullError("WebDAV 返回了不安全的文件地址")
            if href.startswith("/"):
                raw_url = urlunsplit(
                    ("https", urlsplit(self.base).netloc, href, "", "")
                )
            else:
                raw_url = href if "://" in href else self.base + href
            try:
                https_endpoint(raw_url)
                url = https_endpoint(urljoin(self.base, href))
            except PullError:
                raise PullError("WebDAV 返回了不安全的文件地址") from None
            if not url.startswith(self.base) and url.rstrip("/") != self.base.rstrip(
                "/"
            ):
                raise PullError("WebDAV 返回了同目录之外的文件地址")
            name = url[len(self.base) :]
            if not name.lower().endswith(".json") or "/" in name:
                continue
            properties = {}
            for propstat in entry.findall(DAV + "propstat"):
                status = propstat.findtext(DAV + "status", "").split()
                prop = propstat.find(DAV + "prop")
                if len(status) >= 2 and status[1] == "200" and prop is not None:
                    properties.update((child.tag, child) for child in prop)
            if not properties:
                continue
            resource_type = properties.get(DAV + "resourcetype")
            if (
                resource_type is not None
                and resource_type.find(DAV + "collection") is not None
            ):
                continue

            values = {
                name: (element.text or "").strip()
                for name, element in properties.items()
            }
            size = values.get(DAV + "getcontentlength", "")
            if size and (
                not size.isascii()
                or not size.isdecimal()
                or len(size) > 8
                or not 0 < int(size) <= MAX_PAYLOAD
            ):
                continue
            etag = normalize_etag(values.get(DAV + "getetag", ""))
            modified = values.get(DAV + "getlastmodified", "")
            files[name] = WebDAVFile(url, name, etag, modified[:128])
        return sorted(files.values(), key=lambda file: file.name)

    async def test(self):
        await self.list_files()

    async def read(self, file):
        headers = {"If-Match": file.etag} if file.etag.startswith('"') else {}
        response, raw = await self.request("GET", file.url, {200}, headers=headers)
        response_etag = response.get("ETag")
        if response_etag is not None and file.etag:
            actual = normalize_etag(response_etag)
            expected = file.etag
            if expected.startswith("W/"):
                actual = actual.removeprefix("W/")
                expected = expected.removeprefix("W/")
            if actual != expected:
                raise PullError("远端文件已变化，下次同步将重新检查")
        return raw

    async def prepare_archive(self):
        await self.request("MKCOL", self.base + "processed/", {201, 405}, limit=0)

    async def archive(self, file):
        if not file.etag.startswith('"'):
            raise PullError("远端未提供强 ETag，已保留原文件")
        await self.request(
            "MOVE",
            file.url,
            {201, 204},
            limit=0,
            headers={
                "Destination": self.base + "processed/" + file.name,
                "Overwrite": "T",
                "If-Match": file.etag,
            },
        )
