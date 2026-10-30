from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from pydantic import Field, StrictStr

from app.auth.service import AuthError, Principal
from app.health import StrictModel

router = APIRouter()
Username = Annotated[StrictStr, Field(min_length=3, max_length=64)]
Password = Annotated[StrictStr, Field(min_length=15, max_length=128)]
LoginName = Annotated[StrictStr, Field(min_length=1, max_length=64)]
ExistingPassword = Annotated[StrictStr, Field(min_length=1, max_length=128)]


class RegisterRequest(StrictModel):
    username: Username
    password: Password = Field(repr=False)


class LoginRequest(StrictModel):
    username: LoginName
    password: ExistingPassword = Field(repr=False)


class ChangePasswordRequest(StrictModel):
    old_password: ExistingPassword = Field(repr=False)
    new_password: Password = Field(repr=False)


class UserView(StrictModel):
    user_id: UUID
    username: str


class SessionView(UserView):
    csrf_token: str = Field(repr=False)


def browser_write(request: Request):
    origins = request.headers.getlist('origin')
    types = request.headers.getlist('content-type')
    if (len(origins) != 1 or origins[0] not in request.app.state.settings.browser_origins
        or len(types) != 1 or types[0].split(';', 1)[0].strip().lower() != 'application/json'):
        raise AuthError('FORBIDDEN', 403)
    if request.url.path in ('/api/auth/register', '/api/auth/login'):
        if request.headers.getlist('x-travel-client') != ['web']:
            raise AuthError('FORBIDDEN', 403)
        existing = request.cookies.get('tm_session')
        if existing:
            tokens = request.headers.getlist('x-csrf-token')
            try:
                request.app.state.auth.authenticate(existing, tokens[0] if len(tokens) == 1 else None,
                    write=True, consume_rate=False, renew=False)
            except AuthError as error:
                # An expired/invalid cookie must not trap a browser outside login.
                # A VALID session still requires its bound CSRF on every write.
                if error.code != 'AUTH_REQUIRED':
                    raise


def authenticated(request: Request):
    write = request.method not in ('GET', 'HEAD', 'OPTIONS')
    if write:
        browser_write(request)
    # Uvicorn proxy_headers=False, and no forwarded header is read here. Under
    # Compose the Nginx peer shares an IP bucket; do not claim per-browser IPs.
    tokens = request.headers.getlist('x-csrf-token')
    csrf = tokens[0] if len(tokens) == 1 else None
    return request.app.state.auth.authenticate(request.cookies.get('tm_session'), csrf, write)


CurrentUser = Annotated[Principal, Depends(authenticated)]


def cookie(response, settings, value=None):
    if value is None:
        response.delete_cookie('tm_session', path='/', httponly=True, secure=settings.cookie_secure, samesite='lax')
    else:
        response.set_cookie('tm_session', value, path='/', httponly=True, secure=settings.cookie_secure,
                            samesite='lax', max_age=settings.session_absolute_seconds)


@router.post('/api/auth/register', status_code=201, response_model=UserView, dependencies=[Depends(browser_write)])
def register(body: RegisterRequest, request: Request):
    return request.app.state.auth.register(body.username, body.password)


@router.post('/api/auth/login', response_model=SessionView, dependencies=[Depends(browser_write)])
def login(body: LoginRequest, request: Request, response: Response):
    principal, value = request.app.state.auth.login(body.username, body.password,
        request.client.host if request.client is not None else 'unknown-peer')
    cookie(response, request.app.state.settings, value)
    return principal.projection()


@router.get('/api/me', response_model=SessionView)
def me(principal: CurrentUser):
    return principal.projection()


@router.post('/api/auth/logout', status_code=204)
def logout(request: Request, principal: CurrentUser):
    request.app.state.auth.logout(principal)
    response = Response(status_code=204)
    cookie(response, request.app.state.settings)
    return response


@router.post('/api/me/password', status_code=204)
def password(body: ChangePasswordRequest, request: Request, principal: CurrentUser):
    request.app.state.auth.change_password(principal, body.old_password, body.new_password)
    response = Response(status_code=204)
    cookie(response, request.app.state.settings)
    return response
