import asyncio
import ipaddress
import re
import socket
from urllib.parse import parse_qsl, urlsplit, urlunsplit

from app.execution.contracts import ExecutionRejected


async def addresses(host):
    values=await asyncio.to_thread(socket.getaddrinfo,host,443,type=socket.SOCK_STREAM)
    return [row[4][0] for row in values]


async def public_url(value, resolver=addresses):
    try:
        u=urlsplit(value)
        if (u.scheme!='https' or not u.hostname or u.username or u.password or u.fragment
                or u.port not in (None,443) or re.search(r'[\x00-\x20\\]',value)
                or any(re.search(r'key|token|secret|password|auth|cookie',key,re.I) for key,_ in parse_qsl(u.query))):
            raise ValueError()
        host=u.hostname.rstrip('.').encode('idna').decode().lower()
        if host=='localhost' or host.endswith(('.localhost','.local','.internal')): raise ValueError()
        try: ips=[str(ipaddress.ip_address(host))]
        except ValueError: ips=await asyncio.wait_for(resolver(host),timeout=2)
        if not ips or any(not ipaddress.ip_address(ip).is_global for ip in ips): raise ValueError()
        return urlunsplit(('https',host,u.path or '/',u.query,''))
    except (ValueError,UnicodeError,TimeoutError,OSError): raise ExecutionRejected('INVALID_REQUEST') from None


def display_url(value):
    # No retrieval here: remove credentials/key URLs and non-HTTPS links from
    # third-party data. DNS validation is repeated before extract, not assumed.
    try:
        u=urlsplit(value)
        if u.scheme!='https' or not u.hostname or u.username or u.password or re.search(r'key|token|secret|password|auth',u.query,re.I): return None
        if u.hostname.lower().rstrip('.')=='localhost' or u.hostname.endswith(('.local','.internal','.localhost')):return None
        try:
            if not ipaddress.ip_address(u.hostname).is_global:return None
        except ValueError:pass
        return urlunsplit((u.scheme,u.netloc,u.path,u.query,''))[:2000]
    except (ValueError,TypeError): return None


def scoped_place(item):
    try:
        lon,lat=item['location']
        return (item['provider']=='amap' and item['adcode'].startswith('3301') and
                119.8<=lon<=120.5 and 30.0<=lat<=30.5)
    except (KeyError,TypeError,ValueError): return False
