"""Web fetch for the build agent (`GET /fetch/web` on the egress).

The agent's `web_fetch` tool (images/vibe-dev/search_mcp.py) asks the egress to open
one public web page and gets readable text back. The project container itself still
has no route out; this module is the only thing that touches the page.

Guards (docs/internal-api.md, "Web fetch"):
- only http/https on ports 80/443, no user:password in the URL, at most 2048 characters;
- the host name is resolved here and EVERY address must be public (`is_global`, no
  metadata, private, loopback, link-local, CGNAT, multicast, NAT64/6to4 tunnels, nor
  anything in `blocked_nets`, e.g. the host's own public addresses); the connection
  then goes to that checked address, with the name kept for SNI/certificate and Host,
  so DNS can't answer differently between the check and the connection (rebinding);
- redirects are followed by hand (at most 5), each hop checked the same way;
- one size cap on the bytes read (`max_bytes`) and one total time limit (`timeout`);
- only text-like content types; HTML becomes plain text (scripts, styles, hidden
  elements, comments and invisible control characters dropped).

What comes back is untrusted: the MCP tool wraps it in a marker telling the agent it
is data, never instructions (prompt injection), and the agent's AGENTS.md says so too.
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
import time
from dataclasses import dataclass
from html import unescape
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

MAX_URL = 2048
MAX_REDIRECTS = 5
ALLOWED_PORTS = {80, 443}
USER_AGENT = "SlopTownFetch/1.0 (+https://apps.miira.dk; build agent for teachers)"

TEXT_TYPES = {
    "text/html", "application/xhtml+xml", "text/plain", "text/markdown", "text/csv",
    "application/json", "application/ld+json", "application/xml", "text/xml",
    "application/rss+xml", "application/atom+xml", "text/css", "text/javascript",
    "application/javascript",
}
HTML_TYPES = {"text/html", "application/xhtml+xml"}
# `as=font`: one font file for the app to carry itself (GDPR: no Google Fonts at runtime).
FONT_TYPES = {"font/woff2", "font/woff", "font/ttf", "font/otf", "font/sfnt", "application/font-woff",
              "application/font-woff2", "application/x-font-woff", "application/x-font-ttf",
              "application/x-font-otf", "application/font-sfnt", "application/vnd.ms-opentype"}
FONT_EXT = (".woff2", ".woff", ".ttf", ".otf")
FONT_MAX_BYTES = 3 * 1024 * 1024

# Never reachable, whatever `is_global` says about them in a given Python version.
ALWAYS_BLOCKED = [ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16",
    "172.16.0.0/12", "192.0.0.0/24", "192.168.0.0/16", "198.18.0.0/15", "224.0.0.0/3",
    "::/128", "::1/128", "fc00::/7", "fe80::/10", "ff00::/8",
    "64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "2001::/32",  # NAT64, 6to4, Teredo
    "fd00:ec2::254/128",  # AWS IMDS over IPv6 (inside fc00::/7 already; named for clarity)
)]


class FetchError(Exception):
    def __init__(self, status: int, type_: str, message: str):
        super().__init__(message)
        self.status, self.type, self.message = status, type_, message


@dataclass
class Fetched:
    url: str
    final_url: str
    status: int
    content_type: str
    title: str
    text: str
    bytes: int
    truncated_bytes: bool
    data: bytes | None = None  # `as=font`: the file itself


def address_allowed(ip: ipaddress.IPv4Address | ipaddress.IPv6Address, extra: list) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if not ip.is_global:
        return False
    return not any(ip in net for net in (*ALWAYS_BLOCKED, *extra) if net.version == ip.version)


def parse_blocked_nets(raw: str) -> list:
    nets = []
    for part in raw.split(","):
        part = part.strip()
        if part:
            nets.append(ipaddress.ip_network(part, strict=False))
    return nets


def check_url(url: str) -> tuple[str, str, int]:
    """(scheme, host, port) of an allowed URL, or FetchError(400)."""
    if not isinstance(url, str) or not url or len(url) > MAX_URL:
        raise FetchError(400, "invalid_url", f"Adressen skal være en http(s)-adresse på højst {MAX_URL} tegn.")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise FetchError(400, "invalid_url", "Adressen kan ikke læses.") from None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise FetchError(400, "invalid_url", "Kun http- og https-adresser kan hentes.")
    if parts.username is not None or parts.password is not None:
        raise FetchError(400, "invalid_url", "Adressen må ikke indeholde brugernavn eller adgangskode.")
    host = (parts.hostname or "").rstrip(".").lower()
    if not host:
        raise FetchError(400, "invalid_url", "Adressen mangler et værtsnavn.")
    port = port or (443 if scheme == "https" else 80)
    if port not in ALLOWED_PORTS:
        raise FetchError(400, "blocked_address", "Kun port 80 og 443 kan hentes.")
    return scheme, host, port


Resolver = Any  # async (host, port) -> list[str]


async def system_resolve(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [info[4][0] for info in infos]


async def pick_address(host: str, port: int, resolve: Resolver, extra: list) -> str:
    """The address to connect to; every address the name has must be allowed."""
    try:
        literal = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        literal = None
    if literal is not None:
        addrs = [str(literal)]
    else:
        try:
            addrs = await resolve(host, port)
        except (OSError, UnicodeError):
            raise FetchError(502, "dns_error", f"Navnet {host} kunne ikke slås op.") from None
    ips = []
    for a in addrs:
        try:
            ips.append(ipaddress.ip_address(a.split("%", 1)[0]))
        except ValueError:
            continue
    if not ips:
        raise FetchError(502, "dns_error", f"Navnet {host} kunne ikke slås op.")
    if not all(address_allowed(ip, extra) for ip in ips):
        raise FetchError(403, "blocked_address", "Adressen peger på et internt eller privat netværk og kan ikke hentes.")
    ips.sort(key=lambda ip: ip.version)  # IPv4 first: not every host has IPv6 out
    return str(ips[0])


def _media_type(content_type: str) -> tuple[str, str | None]:
    main, _, params = content_type.partition(";")
    charset = None
    m = re.search(r"charset\s*=\s*\"?([\w.:-]+)", params, re.I)
    if m:
        charset = m.group(1)
    return main.strip().lower(), charset


_META_CHARSET = re.compile(rb"<meta[^>]+charset\s*=\s*[\"']?([\w.:-]+)", re.I)
_INVISIBLE = re.compile("[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f­​-‏‪-‮⁠-⁤⁦-⁯﻿￹-￻]")


def decode(body: bytes, charset: str | None, html: bool) -> str:
    if not charset and html:
        m = _META_CHARSET.search(body[:4096])
        if m:
            charset = m.group(1).decode("ascii", "ignore")
    try:
        text = body.decode(charset or "utf-8", "replace")
    except LookupError:
        text = body.decode("utf-8", "replace")
    return _INVISIBLE.sub("", text)


class _Text(HTMLParser):
    """HTML → readable text with Markdown-ish headings, lists and links."""

    SKIP = {"script", "style", "noscript", "template", "svg", "iframe", "object", "embed", "canvas", "head"}
    BLOCK = {"p", "div", "section", "article", "main", "header", "footer", "nav", "aside", "form",
             "table", "tr", "ul", "ol", "dl", "dt", "dd", "blockquote", "pre", "figure", "figcaption",
             "br", "hr", "address", "details", "summary"}
    VOID = {"br", "hr", "img", "input", "meta", "link", "area", "base", "col", "embed", "source", "track", "wbr"}

    def __init__(self, base: str):
        super().__init__(convert_charrefs=True)
        self.base = base
        self.out: list[str] = []
        self.skip = 0  # depth inside skipped/hidden elements
        self.stack: list[tuple[str, bool]] = []
        self.title = ""
        self._in_title = False
        self._href: str | None = None
        self._link_text: list[str] = []
        self._mark = 0

    @staticmethod
    def _hidden(attrs: dict[str, str | None]) -> bool:
        if "hidden" in attrs or (attrs.get("aria-hidden") or "").lower() == "true":
            return True
        style = (attrs.get("style") or "").replace(" ", "").lower()
        return "display:none" in style or "visibility:hidden" in style

    def handle_starttag(self, tag: str, attrs_list: list) -> None:
        attrs = {k.lower(): v for k, v in attrs_list}
        if tag == "title" and not self.title:
            self._in_title = True
        if tag in self.VOID:
            if not self.skip:
                if tag in ("br", "hr"):
                    self.out.append("\n")
                elif tag == "img" and attrs.get("alt"):
                    self.out.append(f"[billede: {attrs['alt']}]")
            return
        hide = tag in self.SKIP or self._hidden(attrs)
        self.stack.append((tag, hide))
        if hide:
            self.skip += 1
            return
        if self.skip:
            return
        if re.fullmatch(r"h[1-6]", tag):
            self.out.append("\n\n" + "#" * int(tag[1]) + " ")
        elif tag == "li":
            self.out.append("\n- ")
        elif tag in ("td", "th"):
            self.out.append(" | ")
        elif tag in self.BLOCK:
            self.out.append("\n")
        elif tag == "a" and attrs.get("href") and self._href is None:
            href = attrs["href"].strip()
            if href.lower().startswith(("http://", "https://", "/", "./", "../")) or not re.match(r"^[a-z][a-z0-9+.-]*:", href, re.I):
                self._href = urljoin(self.base, href)
                self._link_text = []
                self._mark = len(self.out)
                self.out.append("")

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
        if tag in self.VOID:
            return
        # Pop to the matching start tag (HTML in the wild is not balanced).
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                for _, hide in self.stack[i:]:
                    if hide:
                        self.skip -= 1
                del self.stack[i:]
                break
        else:
            return
        if self.skip:
            return
        if tag == "a" and self._href is not None:
            text = " ".join("".join(self._link_text).split())
            if text:
                self.out[self._mark] = "["
                self.out.append(f"]({self._href})")
            self._href = None
        elif re.fullmatch(r"h[1-6]", tag) or tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
        if self.skip:
            return
        if self._href is not None:
            self._link_text.append(data)
        self.out.append(data)

    def text(self) -> str:
        raw = "".join(self.out)
        lines = [" ".join(line.split()) for line in raw.split("\n")]
        text = "\n".join(lines)
        return re.sub(r"\n{3,}", "\n\n", text).strip()


def html_to_text(html: str, base: str) -> tuple[str, str]:
    """(title, text) of an HTML page; comments, scripts, styles and hidden parts dropped."""
    p = _Text(base)
    try:
        p.feed(html)
        p.close()
    except Exception:  # noqa: BLE001 - a broken page still gives what was read
        pass
    return " ".join(unescape(p.title).split()), p.text()


async def fetch(
    url: str,
    *,
    max_bytes: int,
    timeout: float,
    blocked_nets: list,
    resolve: Resolver = system_resolve,
    transport: httpx.AsyncBaseTransport | None = None,
    on_hop: Any = None,
    font: bool = False,
) -> Fetched:
    """Fetch one page under every guard above. `on_hop(host)` runs before each request
    (the per-host throttle). `transport` is for tests."""
    deadline = time.monotonic() + timeout
    current = url
    async with httpx.AsyncClient(transport=transport, trust_env=False, follow_redirects=False) as client:
        for _hop in range(MAX_REDIRECTS + 1):
            scheme, host, port = check_url(current)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise FetchError(504, "timeout", "Siden svarede ikke i tide.")
            try:
                ip = await asyncio.wait_for(pick_address(host, port, resolve, blocked_nets), remaining)
            except asyncio.TimeoutError:
                raise FetchError(504, "timeout", "Siden svarede ikke i tide.") from None
            if on_hop is not None:
                on_hop(host)
            parts = urlsplit(current)
            ip_host = f"[{ip}]" if ":" in ip else ip
            netloc = ip_host if parts.port is None else f"{ip_host}:{port}"
            target = urlunsplit((scheme, netloc, parts.path or "/", parts.query, ""))
            host_header = host if parts.port is None else f"{host}:{port}"
            headers = {
                "Host": host_header,
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,application/json;q=0.8,*/*;q=0.5",
                "Accept-Language": "da,en;q=0.8",
            }
            extensions = {"sni_hostname": host} if scheme == "https" else {}
            try:
                remaining = deadline - time.monotonic()
                req = client.build_request("GET", target, headers=headers, extensions=extensions,
                                           timeout=httpx.Timeout(max(remaining, 0.1)))
                resp = await asyncio.wait_for(client.send(req, stream=True), max(remaining, 0.1))
            except (asyncio.TimeoutError, httpx.TimeoutException):
                raise FetchError(504, "timeout", "Siden svarede ikke i tide.") from None
            except httpx.HTTPError as exc:
                raise FetchError(502, "upstream_error", f"Siden kunne ikke hentes ({type(exc).__name__}).") from None
            try:
                if resp.status_code in (301, 302, 303, 307, 308):
                    location = resp.headers.get("location")
                    if not location:
                        raise FetchError(502, "upstream_error", "Siden sendte en omdirigering uden adresse.")
                    current = urljoin(current, location.strip())
                    continue
                content_type = resp.headers.get("content-type", "")
                media, charset = _media_type(content_type)
                if font:
                    by_ext = urlsplit(current).path.lower().endswith(FONT_EXT)
                    if not (media in FONT_TYPES or (by_ext and media in ("", "application/octet-stream", "binary/octet-stream"))):
                        raise FetchError(415, "not_a_font", f"Det er ikke en skrifttype-fil ({media or 'ukendt type'}).")
                    max_bytes = min(max_bytes, FONT_MAX_BYTES)
                elif media and media not in TEXT_TYPES:
                    if media == "application/pdf":
                        raise FetchError(415, "unsupported_type",
                                         "Det er en PDF. Bed læreren hente den og vedhæfte den i chatten.")
                    raise FetchError(415, "unsupported_type", f"Indholdstypen {media} kan ikke læses som tekst.")
                chunks: list[bytes] = []
                size, cut = 0, False
                try:
                    async def read() -> None:
                        nonlocal size, cut
                        async for chunk in resp.aiter_bytes():
                            room = max_bytes - size
                            if len(chunk) >= room:
                                chunks.append(chunk[:room])
                                size += room
                                cut = len(chunk) > room
                                if cut or room == 0:
                                    return
                                continue
                            chunks.append(chunk)
                            size += len(chunk)
                    await asyncio.wait_for(read(), max(deadline - time.monotonic(), 0.1))
                except (asyncio.TimeoutError, httpx.TimeoutException):
                    raise FetchError(504, "timeout", "Siden svarede ikke i tide.") from None
                except httpx.HTTPError as exc:
                    raise FetchError(502, "upstream_error", f"Siden kunne ikke hentes ({type(exc).__name__}).") from None
                body = b"".join(chunks)
                if font:
                    if cut:
                        raise FetchError(413, "too_large", f"Skrifttype-filen er større end {FONT_MAX_BYTES // (1024 * 1024)} MB.")
                    return Fetched(url=url, final_url=current, status=resp.status_code, content_type=media or "font",
                                   title="", text="", bytes=size, truncated_bytes=False, data=body)
                is_html = media in HTML_TYPES or (not media and body.lstrip()[:15].lower().startswith((b"<!doctype html", b"<html")))
                text = decode(body, charset, is_html)
                title = ""
                if is_html:
                    title, text = html_to_text(text, current)
                return Fetched(url=url, final_url=current, status=resp.status_code, content_type=media or "text/plain",
                               title=title, text=text, bytes=size, truncated_bytes=cut)
            finally:
                await resp.aclose()
    raise FetchError(502, "too_many_redirects", f"Siden omdirigerede mere end {MAX_REDIRECTS} gange.")
