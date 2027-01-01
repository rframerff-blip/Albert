"""Small GET helper. No extra dependency.

SEC hosts are reached over IPv4 only. On this machine IPv6 to data.sec.gov
stalls until the 30 s timeout on each address before falling back, which made
every SEC request take about a minute. Other hosts use the normal opener.
"""
import http.client
import json
import socket
import time
import urllib.error
import urllib.parse
import urllib.request

SEC_HOSTS = {"sec.gov", "www.sec.gov", "data.sec.gov", "efts.sec.gov"}


def _ipv4_create_connection(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None):
    host, port = address
    err = None
    for *_, sockaddr in socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM):
        try:
            return socket.create_connection(sockaddr, timeout, source_address)
        except OSError as exc:
            err = exc
    raise err or OSError(f"no IPv4 address for {host}")


class _IPv4HTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = _ipv4_create_connection   # TLS still verifies self.host


class _IPv4HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_IPv4HTTPSConnection, req, context=self._context)


_SEC_OPENER = urllib.request.build_opener(_IPv4HTTPSHandler())


def _open(req, timeout):
    host = (urllib.parse.urlsplit(req.full_url).hostname or "").lower()
    if host in SEC_HOSTS:
        return _SEC_OPENER.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


# Transient network failures a Persistent timer can hit at boot, before DNS is up.
_TRANSIENT = (TimeoutError, socket.gaierror, socket.timeout, ConnectionError, urllib.error.URLError)


def transient_error(err):
    """True for DNS, timeout, and connection failures worth retrying.

    HTTP 429 and 503 are also retried. 4xx like 401/403 are not.
    """
    if isinstance(err, urllib.error.HTTPError):
        return err.code in (408, 429, 500, 502, 503, 504)
    if isinstance(err, urllib.error.URLError):
        reason = err.reason
        if isinstance(reason, (TimeoutError, socket.gaierror, socket.timeout, ConnectionError, OSError)):
            return True
        # errno -2: Name or service not known
        if getattr(reason, "errno", None) in (-2, -3, 11, 101, 111, 113):
            return True
        text = str(reason).lower()
        return "name or service not known" in text or "temporary failure" in text or "timed out" in text
    return isinstance(err, _TRANSIENT) or isinstance(getattr(err, "reason", None), _TRANSIENT)


def get_json(url, params=None, headers=None, timeout=30, attempts=4, sleeper=time.sleep):
    if params:
        url = url + ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers=headers or {})
    last = None
    for attempt in range(1, attempts + 1):
        try:
            with _open(req, timeout) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as err:
            detail = err.read().decode(errors="replace")[:300]
            last = RuntimeError(f"HTTP {err.code} for {url.split('?')[0]}: {detail}")
            if not transient_error(err) or attempt == attempts:
                raise last from err
        except _TRANSIENT as err:
            last = err
            if attempt == attempts:
                raise
        sleeper(min(20, 2 ** attempt))
    raise last


def get_text(url, headers=None, timeout=30):
    req = urllib.request.Request(url, headers=headers or {})
    with _open(req, timeout) as resp:
        return resp.read().decode(errors="replace")
