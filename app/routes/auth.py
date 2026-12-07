"""OAuth/OIDC login, logout, the pending-approval page, and user management."""
import logging
import os
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from .. import audit, auth, security_log
from ..config import get_settings
from ..database import get_db
from ..models import User

logger = logging.getLogger(__name__)
router = APIRouter()
templates = Jinja2Templates(directory=os.path.join(os.path.dirname(__file__), "..", "templates"))


def _primary_email(emails: list[dict]) -> tuple[str | None, bool]:
    """Return (email, verified) from a GitHub /user/emails response."""
    for e in emails:
        if e.get("primary") and e.get("verified"):
            return e.get("email"), True
    for e in emails:
        if e.get("verified"):
            return e.get("email"), True
    if emails:
        return emails[0].get("email"), False
    return None, False


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    if not auth.login_enabled():
        return RedirectResponse(url="/admin", status_code=303)
    providers = [(p, auth.provider_label(p)) for p in auth.available_providers()]
    return templates.TemplateResponse(
        request, "login.html", {"providers": providers, "proxy_auth": auth.proxy_auth_enabled()}
    )


@router.get("/logout")
def logout(request: Request):
    if auth.oauth_enabled():
        request.session.clear()
    logout_url = get_settings().proxy_auth_logout_url
    if auth.proxy_auth_enabled() and logout_url:
        # The proxy holds the real login; only it can end that session.
        return RedirectResponse(url=logout_url, status_code=303)
    return RedirectResponse(url="/login", status_code=303)


@router.get("/pending", response_class=HTMLResponse)
def pending_page(request: Request, user: User = Depends(auth.require_login)):
    if user.is_approved:
        return RedirectResponse(url="/admin", status_code=303)
    return templates.TemplateResponse(request, "pending.html", {"user": user})


@router.get("/auth/{provider}/login")
async def oauth_login(provider: str, request: Request):
    if not auth.oauth_enabled():
        raise HTTPException(status_code=404)
    client = auth.oauth.create_client(provider)
    if client is None:
        raise HTTPException(status_code=404, detail="unknown provider")
    cfg = auth.PROVIDERS.get(provider)
    if cfg is not None and cfg.check_issuer:
        # v5.0.0-10.5.3: reject metadata that claims another issuer.
        try:
            issuer = (await client.load_server_metadata()).get("issuer")
        except Exception as exc:
            logger.warning("oauth metadata failed for %s: %s", provider, exc)
            return RedirectResponse(url="/login?error=auth", status_code=303)
        if not auth.issuer_matches(issuer, cfg.discovery_url):
            logger.warning("oauth issuer mismatch for %s: %r", provider, issuer)
            return RedirectResponse(url="/login?error=auth", status_code=303)
    base_url = get_settings().base_url
    redirect_uri = f"{base_url}/auth/{provider}/callback" if base_url else request.url_for(
        "oauth_callback", provider=provider
    )
    return await client.authorize_redirect(request, redirect_uri)


@dataclass
class _Profile:
    """Identity fields read from a provider; filled in place as they arrive."""

    sub: Any = None
    email: str | None = None
    name: str | None = None
    email_verified: bool = False


async def _read_github_profile(client, token, profile: _Profile) -> None:
    data = (await client.get("user", token=token)).json()
    profile.sub = data.get("id")
    profile.name = data.get("name") or data.get("login")
    profile.email = data.get("email")
    # GitHub only exposes verified addresses as the public profile email.
    profile.email_verified = bool(profile.email)
    if not profile.email:
        emails = (await client.get("user/emails", token=token)).json()
        profile.email, profile.email_verified = _primary_email(emails if isinstance(emails, list) else [])


async def _merge_userinfo_endpoint(client, provider: str, token, claims: dict) -> dict:
    """Add claims from the userinfo endpoint; the ID token claims win.

    Some IdPs (e.g. GitLab) put the email only on the userinfo endpoint.
    """
    try:
        extra = await client.userinfo(token=token)
    except Exception as exc:  # optional: keep the ID token claims
        logger.warning("oauth userinfo endpoint failed for %s: %s", provider, exc)
        extra = {}
    if str(extra.get("sub")) == str(claims.get("sub")):  # OIDC Core 5.3.2
        return {**extra, **claims}
    return claims


def _apply_oidc_claims(provider: str, userinfo: dict, profile: _Profile) -> None:
    profile.name = userinfo.get("name") or userinfo.get("nickname") or userinfo.get("preferred_username")
    claimed_email = userinfo.get("email")
    # Only trust `email` when the provider asserts it is verified (or the
    # operator opted in); never use `preferred_username` for the
    # (privileged) admin-email decision.
    profile.email_verified = bool(claimed_email) and (
        userinfo.get("email_verified") is True or auth.provider_trusts_email(provider)
    )
    profile.email = claimed_email
    if provider == "microsoft" and not profile.email:
        profile.email = userinfo.get("preferred_username")


async def _read_oidc_profile(client, provider: str, token, profile: _Profile) -> None:
    # Every other provider is OpenID Connect: Authlib has already checked
    # the ID token signature, issuer, audience and nonce.
    userinfo = token.get("userinfo") or await client.userinfo(token=token)
    profile.sub = userinfo.get("sub")
    if profile.sub and not userinfo.get("email") and "userinfo" in token:
        userinfo = await _merge_userinfo_endpoint(client, provider, token, userinfo)
    _apply_oidc_claims(provider, userinfo, profile)


async def _read_profile(client, provider: str, token) -> _Profile:
    """Read the user's identity; on failure keep whatever was read so far."""
    profile = _Profile()
    try:
        if provider == "github":
            await _read_github_profile(client, token, profile)
        else:
            await _read_oidc_profile(client, provider, token, profile)
    except Exception as exc:
        logger.warning("oauth userinfo failed for %s: %s", provider, exc)
    return profile


def _start_session(request: Request, user: User) -> RedirectResponse:
    label = user.email or user.name or user.provider_sub
    if user.status == "blocked":
        request.session.clear()
        security_log.log_event(logging.WARNING, "auth.login_denied", request, provider=user.provider,
                               reason="blocked", user_id=user.id, user=label)
        return RedirectResponse(url="/login?error=blocked", status_code=303)

    request.session["uid"] = user.id
    security_log.log_event(logging.INFO, "auth.login_success", request, provider=user.provider,
                           user_id=user.id, user=label, status=user.status)
    if user.is_approved:
        return RedirectResponse(url="/admin", status_code=303)
    return RedirectResponse(url="/pending", status_code=303)


@router.get("/auth/{provider}/callback", name="oauth_callback")
async def oauth_callback(provider: str, request: Request, db: Session = Depends(get_db)):
    if not auth.oauth_enabled():
        raise HTTPException(status_code=404)
    client = auth.oauth.create_client(provider)
    if client is None:
        raise HTTPException(status_code=404, detail="unknown provider")

    try:
        token = await client.authorize_access_token(request)
    except Exception as exc:
        logger.warning("oauth callback failed for %s: %s", provider, exc)
        security_log.log_event(logging.WARNING, "auth.login_failure", request, provider=provider,
                               reason="callback_error")
        return RedirectResponse(url="/login?error=auth", status_code=303)

    profile = await _read_profile(client, provider, token)
    if not profile.sub:
        security_log.log_event(logging.WARNING, "auth.login_failure", request, provider=provider,
                               reason="no_subject")
        return RedirectResponse(url="/login?error=userinfo", status_code=303)

    user = auth.upsert_user(db, provider, profile.sub, profile.email, profile.name, profile.email_verified)
    return _start_session(request, user)


# ── User management (admin only) ────────────────────────────────────────────
@router.get("/admin/users", response_class=HTMLResponse)
def users_list(
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(auth.require_admin),
):
    users = db.query(User).order_by(User.created_at).all()
    return templates.TemplateResponse(request, "users.html", {"users": users, "me": admin, "user": admin})


def _admin_count(db: Session) -> int:
    return db.query(User).filter(User.role == "admin", User.status != "blocked").count()


def _get_user(db: Session, user_id: int) -> User:
    u = db.query(User).filter(User.id == user_id).first()
    if not u:
        raise HTTPException(status_code=404)
    return u


@router.post("/admin/users/{user_id}/approve")
def user_approve(user_id: int, db: Session = Depends(get_db), admin: User = Depends(auth.require_admin)):
    u = _get_user(db, user_id)
    u.status = "approved"
    audit.record(db, admin, "user.approved", u.id, u.display)
    db.commit()
    return RedirectResponse(url="/admin/users", status_code=303)


@router.post("/admin/users/{user_id}/block")
def user_block(user_id: int, db: Session = Depends(get_db), admin: User = Depends(auth.require_admin)):
    u = _get_user(db, user_id)
    if u.role == "admin" and _admin_count(db) <= 1:
        raise HTTPException(status_code=400, detail="Cannot block the last admin")
    u.status = "blocked"
    audit.record(db, admin, "user.blocked", u.id, u.display)
    db.commit()
    return RedirectResponse(url="/admin/users", status_code=303)


@router.post("/admin/users/{user_id}/promote")
def user_promote(user_id: int, db: Session = Depends(get_db), admin: User = Depends(auth.require_admin)):
    u = _get_user(db, user_id)
    u.role = "admin"
    u.status = "approved"
    audit.record(db, admin, "user.promoted", u.id, u.display)
    db.commit()
    return RedirectResponse(url="/admin/users", status_code=303)


@router.post("/admin/users/{user_id}/demote")
def user_demote(user_id: int, db: Session = Depends(get_db), admin: User = Depends(auth.require_admin)):
    u = _get_user(db, user_id)
    if u.role == "admin" and _admin_count(db) <= 1:
        raise HTTPException(status_code=400, detail="Cannot demote the last admin")
    u.role = "user"
    audit.record(db, admin, "user.demoted", u.id, u.display)
    db.commit()
    return RedirectResponse(url="/admin/users", status_code=303)


@router.post("/admin/users/{user_id}/delete")
def user_delete(user_id: int, db: Session = Depends(get_db), admin: User = Depends(auth.require_admin)):
    u = _get_user(db, user_id)
    if u.role == "admin" and _admin_count(db) <= 1:
        raise HTTPException(status_code=400, detail="Cannot delete the last admin")
    audit.record(db, admin, "user.deleted", u.id, u.display)
    db.delete(u)
    db.commit()
    return RedirectResponse(url="/admin/users", status_code=303)
