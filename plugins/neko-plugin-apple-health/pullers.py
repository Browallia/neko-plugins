"""WebDAV sync over the host-managed public HTTPS transport."""

import base64
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit

from neko_plugin_sdk import (
    PluginHttpError,
    PluginHttpLimitError,
    PluginHttpPermissionError,
    PluginHttpPort,
)

MAX_PAYLOAD = 2 * 1024 * 1024
DAV = "{DAV:}"
PROPERTIES = b"""<d:propfind xmlns:d="DAV:"><d:prop>
<d:resourcetype/><d:getetag/><d:getlastmodified/><d:getcontentlength/><d:getcontenttype/>
</d:prop></d:propfind>"""


class PullError(ValueError):
    pass


def https_endpoint(value):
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


def check_status(status, expected):
    if status in expected:
        return
    if status in {401, 403}:
        raise PullError("请检查 WebDAV 账号和应用专用密码")
    if status == 404:
        raise PullError("请先创建 WebDAV 同步目录")
    if status == 429:
        raise PullError("同步服务请求频率受限")
    if status == 412:
        raise PullError("远端文件已变化，下次同步将重新检查")
    raise PullError(f"同步服务返回 HTTP {status}")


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


def webdav_base(value):
    base = https_endpoint(value).rstrip("/") + "/"
    if urlsplit(base).netloc != "dav.jianguoyun.com":
        raise PullError("仅允许坚果云 WebDAV 官方 HTTPS 地址")
    return base


class WebDAVPuller:
    def __init__(self, http: PluginHttpPort, base, username, password):
        self.http = http
        self.base = webdav_base(base)
        credential = base64.b64encode(f"{username}:{password}".encode()).decode()
        self.headers = {"Authorization": "Basic " + credential}

    async def request(
        self, method, url, expected, *, headers=None, body=None, limit=MAX_PAYLOAD
    ):
        url = https_endpoint(url)
        headers = headers or {}
        destination = https_endpoint(headers.get("Destination", self.base))
        if not url.startswith(self.base) or not destination.startswith(self.base):
            raise PullError("请求超出授权同步目录")
        try:
            # Read only approved response bodies. MKCOL/MOVE may return a body
            # even on success; those calls deliberately ignore it.
            async with self.http.stream(
                method,
                url,
                headers={**self.headers, **headers},
                content=body,
                timeout=8,
                connect_timeout=2,
                max_response_bytes=MAX_PAYLOAD,
            ) as response:
                if 300 <= response.status_code < 400:
                    raise PullError("同步服务返回了重定向，请直接填写最终 HTTPS 地址")
                check_status(response.status_code, expected)
                raw = await response.aread(max_bytes=limit) if limit else b""
                return response.headers, raw
        except PluginHttpLimitError:
            raise PullError("同步响应超过大小限制") from None
        except PluginHttpPermissionError:
            raise PullError("同步服务必须使用公网 HTTPS 地址") from None
        except PluginHttpError:
            raise PullError(
                "无法直连同步服务，请检查 HTTPS 证书、公网出站和网络连通性"
            ) from None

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
