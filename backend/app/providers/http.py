import asyncio
import json
import logging
import time
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import httpx


class ProviderFailure(Exception):
    def __init__(self, code, retryable=False, retry_after=None, category=None, billing=None):
        self.code,self.retryable,self.retry_after,self.category=code,retryable,retry_after,category or code
        self.billing=billing or {}
        super().__init__(code)  # Never chain raw HTTP exceptions/URLs/bodies.


def retry_after(value):
    try: return max(0,min(480,float(value)))
    except (TypeError,ValueError):
        try: return max(0,min(480,parsedate_to_datetime(value).timestamp()-time.time()))
        except (TypeError,ValueError,OverflowError): return None


class NoHttpSecrets(logging.Filter):
    def filter(self,record):
        # HTTPX INFO/debug includes full query URLs (Amap credentials). Suppress
        # library wire logs; the executor writes only safe structured summaries.
        return False


class JsonHttp:
    def __init__(self, base_url, *, fixture=False):
        u=urlsplit(base_url)
        if not u.hostname or u.username or u.password or u.query or u.fragment or (u.scheme!='https' and not (fixture or u.hostname in ('localhost','127.0.0.1','::1'))):
            raise ValueError('Invalid server endpoint')
        self.base_url=base_url.rstrip('/')
        self.fixture=fixture
        self.client=httpx.AsyncClient(trust_env=False,follow_redirects=False,limits=httpx.Limits(max_connections=4,max_keepalive_connections=4))
        for name in ('httpx','httpcore','httpcore.connection','httpcore.http11','httpcore.http2','httpcore.proxy'):
            logging.getLogger(name).addFilter(NoHttpSecrets())
        for name in ('httpx','httpcore'):
            logging.getLogger(name).setLevel(logging.CRITICAL+1)

    async def request(self, method, path, *, timeout, headers=None, params=None, body=None):
        try:
            async with asyncio.timeout(timeout):
                async with self.client.stream(method,self.base_url+path,headers=headers,params=params,json=body,timeout=timeout) as response:
                    if response.status_code>=400 or response.status_code<200 or response.status_code>=300:
                        status=response.status_code
                        code='UNAUTHORIZED' if status in (401,403) else 'RATE_LIMITED' if status==429 else 'UNAVAILABLE'
                        category={401:'PROVIDER_AUTHENTICATION',403:'PROVIDER_PERMISSION',402:'PROVIDER_QUOTA',404:'MODEL_OR_ENDPOINT_UNAVAILABLE'}.get(status,code)
                        retry=status in (408,429,500,502,503,504)
                        raw=bytearray()
                        async for chunk in response.aiter_bytes():
                            raw.extend(chunk)
                            if len(raw)>65536: break
                        try:
                            payload=json.loads(raw)
                            remote=payload.get('error',payload) if isinstance(payload,dict) else {}
                            remote_code=remote.get('code') if isinstance(remote,dict) else None
                            if remote_code in ('insufficient_quota','quota_exceeded'):
                                category='PROVIDER_QUOTA';retry=False
                            elif remote_code=='model_not_found':category='MODEL_OR_ENDPOINT_UNAVAILABLE';retry=False
                        except (ValueError,UnicodeError): pass
                        raise ProviderFailure(code,retry,retry_after(response.headers.get('Retry-After')),category=category)
                    chunks=[];size=0
                    async for part in response.aiter_bytes():
                        size+=len(part)
                        if size>2_000_000: raise ProviderFailure('INVALID_RESPONSE')
                        chunks.append(part)
                    try:
                        data=json.loads(b''.join(chunks),parse_constant=lambda _:(_ for _ in ()).throw(ValueError()))
                    except (ValueError,UnicodeError): raise ProviderFailure('INVALID_RESPONSE') from None
                    if not isinstance(data,dict): raise ProviderFailure('INVALID_RESPONSE')
                    return data
        except (TimeoutError,httpx.TimeoutException): raise ProviderFailure('TIMEOUT',True) from None
        except httpx.HTTPError: raise ProviderFailure('UNAVAILABLE',True) from None

    async def close(self):
        await self.client.aclose()
