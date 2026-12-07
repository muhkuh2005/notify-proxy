import logging
from dataclasses import dataclass, field

import httpx
from sqlalchemy.orm import Session

from .. import audit
from ..config import get_settings
from ..models import Project, User

logger = logging.getLogger(__name__)


def is_configured() -> bool:
    settings = get_settings()
    return bool(settings.coolify_base_url and settings.coolify_token)


async def _get(client: httpx.AsyncClient, path: str) -> list[dict]:
    resp = await client.get(
        f"{get_settings().coolify_base_url}/api/v1/{path}",
        headers={"Authorization": f"Bearer {get_settings().coolify_token}"},
        timeout=10,
    )
    resp.raise_for_status()
    data = resp.json()
    return data if isinstance(data, list) else data.get("data", [])


async def _build_env_project_map(client: httpx.AsyncClient) -> dict[int, str]:
    """Returns {environment_id: project_name} by fetching all projects with detail."""
    projects = await _get(client, "projects")
    mapping: dict[int, str] = {}
    for p in projects:
        detail_resp = await client.get(
            f"{get_settings().coolify_base_url}/api/v1/projects/{p['uuid']}",
            headers={"Authorization": f"Bearer {get_settings().coolify_token}"},
            timeout=10,
        )
        if detail_resp.status_code != httpx.codes.OK:
            logger.warning("coolify project detail failed: uuid=%s status=%s", p.get('uuid'), detail_resp.status_code)
            continue
        detail = detail_resp.json()
        project_name = detail.get("name", "")
        for env in detail.get("environments", []):
            env_id = env.get("id")
            if env_id and project_name:
                mapping[env_id] = project_name
    return mapping


@dataclass
class _SyncResult:
    """Project names per outcome, in the order they were synced."""

    created: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"created": self.created, "updated": self.updated, "skipped": self.skipped}


async def _fetch_inventory() -> tuple[list[dict], list[dict], dict[int, str]]:
    """Returns (applications, servers, {environment_id: project_name}) from Coolify."""
    async with httpx.AsyncClient() as client:
        apps = await _get(client, "applications")
        servers = await _get(client, "servers")
        env_project_map = await _build_env_project_map(client)
    return apps, servers, env_project_map


def _resource_identity(resource: dict) -> tuple[str | int, str | int]:
    """Returns (uuid, name) of a Coolify resource; the uuid stands in for a missing name.

    Without a ``uuid`` the numeric ``id`` is used as-is.
    """
    uuid = resource.get("uuid") or resource.get("id", "")
    return uuid, resource.get("name") or uuid


def _sync_application(db: Session, app: dict, env_project_map: dict[int, str], result: _SyncResult) -> None:
    uuid, name = _resource_identity(app)
    if not uuid or not name:
        return
    env_id = app.get("environment_id")
    coolify_project_name = env_project_map.get(env_id, "") if env_id else ""

    p = db.query(Project).filter(Project.coolify_uuid == uuid).first()
    if not p:
        p = db.query(Project).filter(Project.name == name).first()
    if not p:
        db.add(Project(name=name, coolify_uuid=uuid, coolify_project_name=coolify_project_name or None))
        result.created.append(name)
        return

    changed = False
    if not p.coolify_uuid:
        p.coolify_uuid = uuid
        changed = True
    if coolify_project_name and p.coolify_project_name != coolify_project_name:
        p.coolify_project_name = coolify_project_name
        changed = True
    (result.updated if changed else result.skipped).append(name)


def _sync_server(db: Session, srv: dict, result: _SyncResult) -> None:
    uuid, name = _resource_identity(srv)
    if not uuid or not name:
        return
    server_project_name = f"{name} (server)"

    p = db.query(Project).filter(Project.coolify_server_uuid == uuid).first()
    if not p:
        p = db.query(Project).filter(Project.name == server_project_name).first()
    if not p:
        db.add(Project(name=server_project_name, coolify_server_uuid=uuid))
        result.created.append(server_project_name)
        return

    if not p.coolify_server_uuid:
        p.coolify_server_uuid = uuid
        result.updated.append(server_project_name)
    else:
        result.skipped.append(server_project_name)


async def sync_projects(db: Session, actor: User) -> dict:
    """Create or link projects for Coolify's applications and servers; one audit row per sync."""
    apps, servers, env_project_map = await _fetch_inventory()

    result = _SyncResult()
    try:
        for app in apps:
            _sync_application(db, app, env_project_map, result)
        for srv in servers:
            _sync_server(db, srv, result)
        audit.record(db, actor, "coolify.synced",
                     detail=f"created={len(result.created)},updated={len(result.updated)}")
        db.commit()
    except Exception:
        db.rollback()
        raise

    return result.as_dict()


async def get_deployment_info(deployment_uuid: str) -> dict | None:
    """Fetch commit + image tag for a deployment from the Coolify API.

    Coolify deployment *notification* webhooks carry no commit, and the
    application object only ever exposes the symbolic ref "HEAD". The deployment
    record (keyed by the webhook's ``deployment_uuid``) holds the real SHA — but
    only for git-push deploys; webhook/API-triggered deploys store "HEAD" too,
    in which case the docker image tag is the next-best version marker.

    Returns ``{"commit": <sha or None>, "image_tag": <tag or "">}`` or None when
    the API is unconfigured or the call fails.
    """
    if not is_configured() or not deployment_uuid:
        return None
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                f"{get_settings().coolify_base_url}/api/v1/deployments/{deployment_uuid}",
                headers={"Authorization": f"Bearer {get_settings().coolify_token}"},
                timeout=10,
            )
            resp.raise_for_status()
            data = resp.json()
    except Exception as exc:
        logger.warning("coolify deployment fetch failed deployment=%s: %s", deployment_uuid, exc)
        return None

    sha = str(data.get("commit") or "").strip()
    commit = sha if sha and sha.lower() != "head" else None
    return {"commit": commit, "image_tag": str(data.get("docker_registry_image_tag") or "").strip()}
