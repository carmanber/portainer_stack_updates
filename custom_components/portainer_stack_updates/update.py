from __future__ import annotations

import asyncio
from datetime import timedelta
import json
import logging
import re
from typing import Any
from urllib.parse import quote

import aiohttp
import voluptuous as vol
import yaml

from homeassistant.components.update import (
    PLATFORM_SCHEMA,
    UpdateEntity,
    UpdateEntityFeature,
)
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import homeassistant.helpers.config_validation as cv

_LOGGER = logging.getLogger(__name__)

SCAN_INTERVAL = timedelta(minutes=30)
INSTALL_REFRESH_ATTEMPTS = 12
INSTALL_REFRESH_DELAY_SECONDS = 5

DOMAIN = "portainer_stack_updates"
SERVICE_RELOAD = "reload"
SERVICE_UPDATE_PINNED = "update_pinned"

CONF_PORTAINER_URL = "portainer_url"
CONF_ACCESS_TOKEN = "access_token"
CONF_VERIFY_SSL = "verify_ssl"

PLATFORM_SCHEMA = PLATFORM_SCHEMA.extend(
    {
        vol.Required(CONF_PORTAINER_URL): cv.string,
        vol.Required(CONF_ACCESS_TOKEN): cv.string,
        vol.Optional(CONF_VERIFY_SSL, default=False): cv.boolean,
    }
)


def _normalize_stack_name(name: str) -> str:
    return name.lower().replace(" ", "_").replace("-", "_")


def _pretty_stack_name(name: str) -> str:
    cleaned = name.replace("_", " ").replace("-", " ")
    words = [w for w in cleaned.split() if w]
    if not words:
        return name

    acronyms = {"api", "db", "dns", "ha", "hass", "http", "https", "id", "io", "ip", "js", "mqtt", "ui", "url"}
    out: list[str] = []
    for word in words:
        low = word.lower()
        if low in acronyms:
            out.append(low.upper())
        elif any(c.isdigit() for c in word):
            out.append(word)
        else:
            out.append(low.capitalize())
    return " ".join(out)


def _docker_entity_picture() -> str:
    svg = (
        "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 256 256'>"
        "<rect width='256' height='256' rx='40' fill='#2496ED'/>"
        "<path fill='white' d='M66 122h24v22H66zM94 122h24v22H94zM122 122h24v22h-24z"
        "M150 122h24v22h-24zM66 96h24v22H66zM94 96h24v22H94zM122 96h24v22h-24z"
        "m36 30c-6 4-10 10-11 17-2 14 10 25 27 25 18 0 31-13 27-29-1-7-6-13-13-17"
        " 0 1 1 3 1 4 0 5-5 9-11 9-6 0-11-4-11-9 0-1 0-3 1-4Z'/>"
        "</svg>"
    )
    return f"data:image/svg+xml;utf8,{quote(svg)}"


def _parse_image_ref(image_ref: str) -> tuple[str, str]:
    """
    Return (repo, tag) for Docker Hub public images.
    Examples:
      zwavejs/zwave-js-ui:latest -> ("zwavejs/zwave-js-ui", "latest")
      rommapp/romm -> ("rommapp/romm", "latest")
      redis -> ("library/redis", "latest")
    """
    ref = image_ref.split("@", 1)[0]

    if "/" not in ref:
        repo = f"library/{ref}"
        tag = "latest"
    else:
        repo = ref
        tag = "latest"

    last = repo.rsplit("/", 1)[-1]
    if ":" in last:
        repo, tag = repo.rsplit(":", 1)

    first = repo.split("/", 1)[0]
    if "." in first or ":" in first:
        raise ValueError(f"Explicit registry not supported yet: {image_ref}")

    if "/" not in repo:
        repo = f"library/{repo}"

    return repo, tag


def _extract_local_digest(repo_digests: list[str], image_ref: str) -> str | None:
    if not repo_digests:
        return None

    ref = image_ref.split("@", 1)[0]
    repo_only = ref
    last = repo_only.rsplit("/", 1)[-1]
    if ":" in last:
        repo_only = repo_only.rsplit(":", 1)[0]

    if "/" not in repo_only:
        repo_only = f"library/{repo_only}"

    repo_only = repo_only.removeprefix("docker.io/")

    for item in repo_digests:
        if "@sha256:" not in item:
            continue
        left, digest = item.split("@", 1)
        left = left.removeprefix("docker.io/")
        if left == repo_only:
            return digest

    for item in repo_digests:
        if "@sha256:" in item:
            return item.split("@", 1)[1]

    return None


def _normalize_digest(digest: str | None) -> str | None:
    if not digest:
        return None
    return digest.replace("sha256:", "", 1) if digest.startswith("sha256:") else digest


def _extract_tag(image_ref: str) -> str | None:
    """Return tag from an image ref, defaulting to latest when implicit."""
    ref = image_ref.split("@", 1)[0]
    last = ref.rsplit("/", 1)[-1]
    if ":" in last:
        return last.rsplit(":", 1)[1]
    return "latest"


def _set_tag(image_ref: str, new_tag: str) -> str:
    ref = image_ref.split("@", 1)[0]
    last = ref.rsplit("/", 1)[-1]
    if ":" in last:
        base, _ = ref.rsplit(":", 1)
        return f"{base}:{new_tag}"
    return f"{ref}:{new_tag}"


def _parse_semverish(tag: str) -> tuple[int, ...] | None:
    """
    Parse common version-like tags and ignore non-version tags.
    Supports: 4.7, 4.7.1, v4.7.1, v4.7.1-debian, 4.7-alpine
    """
    value = tag.strip().lower()
    match = re.match(r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:[.-].*)?$", value)
    if not match:
        return None
    parts = [int(p) for p in match.groups() if p is not None]
    return tuple(parts)


def _is_prerelease_tag(tag: str) -> bool:
    low = tag.lower()
    prerelease_markers = ("alpha", "beta", "rc", "pre", "preview")
    return any(marker in low for marker in prerelease_markers)


async def _dockerhub_latest_semver_tag(
    session: aiohttp.ClientSession,
    repo: str,
    current_tag: str,
) -> str | None:
    current_version = _parse_semverish(current_tag)
    if current_version is None:
        return None

    next_url = f"https://registry.hub.docker.com/v2/repositories/{repo}/tags?page_size=100"
    best_tag = current_tag
    best_version = current_version
    allow_prerelease = _is_prerelease_tag(current_tag)

    while next_url:
        async with session.get(next_url) as resp:
            if resp.status >= 400:
                return None
            data = await resp.json()

        for item in data.get("results", []):
            tag_name = item.get("name")
            if not tag_name:
                continue
            if not allow_prerelease and _is_prerelease_tag(tag_name):
                continue
            parsed = _parse_semverish(tag_name)
            if parsed is None:
                continue
            if parsed > best_version:
                best_version = parsed
                best_tag = tag_name

        next_url = data.get("next")

    if best_tag == current_tag:
        return None
    return best_tag


class PortainerAPI:
    def __init__(self, base_url: str, token: str, verify_ssl: bool, session: aiohttp.ClientSession):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.verify_ssl = verify_ssl
        self.session = session

    @property
    def headers(self) -> dict[str, str]:
        return {"X-API-Key": self.token}

    async def get_json(self, path: str) -> Any:
        url = f"{self.base_url}{path}"
        async with self.session.get(url, headers=self.headers, ssl=self.verify_ssl) as resp:
            text = await resp.text()
            if resp.status >= 400:
                raise RuntimeError(f"GET {path} failed: {resp.status} {text}")
            return json.loads(text)

    async def put_json(self, path: str, body: dict[str, Any]) -> Any:
        url = f"{self.base_url}{path}"
        async with self.session.put(
            url,
            headers={**self.headers, "Content-Type": "application/json"},
            json=body,
            ssl=self.verify_ssl,
        ) as resp:
            text = await resp.text()
            if resp.status >= 400:
                raise RuntimeError(f"PUT {path} failed: {resp.status} {text}")
            return json.loads(text) if text else None

    async def list_stacks(self) -> list[dict[str, Any]]:
        return await self.get_json("/api/stacks")

    async def get_stack_file(self, stack_id: int) -> str:
        data = await self.get_json(f"/api/stacks/{stack_id}/file")
        return data["StackFileContent"]

    async def inspect_image(self, endpoint_id: int, image_ref: str) -> dict[str, Any]:
        encoded = quote(image_ref, safe="")
        return await self.get_json(f"/api/endpoints/{endpoint_id}/docker/images/{encoded}/json")

    async def update_stack(self, stack_id: int, endpoint_id: int, stack_file_content: str) -> None:
        body = {
            "stackFileContent": stack_file_content,
            "env": [],
            "prune": False,
            "pullImage": True,
        }
        await self.put_json(f"/api/stacks/{stack_id}?endpointId={endpoint_id}", body)


async def _dockerhub_token(session: aiohttp.ClientSession, repo: str) -> str:
    url = f"https://auth.docker.io/token?service=registry.docker.io&scope=repository:{repo}:pull"
    async with session.get(url) as resp:
        data = await resp.json(content_type=None)
        return data["token"]


async def _dockerhub_remote_metadata(
    session: aiohttp.ClientSession,
    image_ref: str,
    architecture: str | None,
    os_name: str | None,
) -> tuple[str | None, str | None, str | None]:
    """
    Returns (remote_manifest_digest, remote_version_label, remote_config_digest)
    """
    repo, tag = _parse_image_ref(image_ref)
    token = await _dockerhub_token(session, repo)

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": (
            "application/vnd.docker.distribution.manifest.list.v2+json, "
            "application/vnd.docker.distribution.manifest.v2+json, "
            "application/vnd.oci.image.index.v1+json, "
            "application/vnd.oci.image.manifest.v1+json"
        ),
    }

    manifest_url = f"https://registry-1.docker.io/v2/{repo}/manifests/{tag}"
    async with session.get(manifest_url, headers=headers) as resp:
        manifest = await resp.json(content_type=None)
        content_type = resp.headers.get("Content-Type", "")
        digest = resp.headers.get("Docker-Content-Digest")

    selected_digest = digest
    config_digest = None

    if "manifest.list.v2+json" in content_type or "image.index.v1+json" in content_type:
        manifests = manifest.get("manifests", [])
        chosen = None
        for item in manifests:
            platform = item.get("platform", {})
            if platform.get("architecture") == architecture and platform.get("os") == os_name:
                chosen = item
                break
        if not chosen and manifests:
            chosen = manifests[0]
        if not chosen:
            return None, None, None

        selected_digest = chosen.get("digest")

        async with session.get(
            f"https://registry-1.docker.io/v2/{repo}/manifests/{selected_digest}",
            headers=headers,
        ) as resp:
            manifest2 = await resp.json(content_type=None)
            config_digest = manifest2.get("config", {}).get("digest")
    else:
        config_digest = manifest.get("config", {}).get("digest")

    remote_version = None
    if config_digest:
        async with session.get(
            f"https://registry-1.docker.io/v2/{repo}/blobs/{config_digest}",
            headers={"Authorization": f"Bearer {token}"},
        ) as resp:
            config_blob = await resp.json(content_type=None)
            remote_version = (
                config_blob.get("config", {})
                .get("Labels", {})
                .get("org.opencontainers.image.version")
            )

    return selected_digest, remote_version, config_digest


class PortainerStackUpdateEntity(UpdateEntity):
    _attr_supported_features = UpdateEntityFeature.INSTALL

    def __init__(self, api: PortainerAPI, stack: dict[str, Any], stack_file: str):
        self.api = api
        self.stack_id = stack["Id"]
        self.endpoint_id = stack["EndpointId"]
        self.stack_name = stack["Name"]
        self._stack_file = stack_file

        normalized = _normalize_stack_name(self.stack_name)
        self._attr_name = _pretty_stack_name(self.stack_name)
        self._attr_unique_id = f"portainer_stack_update_{self.endpoint_id}_{normalized}"
        self._attr_icon = "mdi:docker"
        self._attr_entity_picture = _docker_entity_picture()

        self._attr_installed_version = None
        self._attr_latest_version = None
        self._attr_title = None

        self._image_details: list[dict[str, Any]] = []
        self._installed_images: list[str] = []
        self._pinned_updates_pending = False
        self._pinned_services: list[dict[str, str]] = []
        self._pinned_targets: dict[str, str] = {}

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "stack_id": self.stack_id,
            "endpoint_id": self.endpoint_id,
            "images": self._image_details,
            "stack_name": self.stack_name,
            "service_count": len(self._image_details),
            "pinned_updates_pending": self._pinned_updates_pending,
            "pinned_services": self._pinned_services,
        }

    async def async_update(self) -> None:
        # refresh current stack file from Portainer
        try:
            self._stack_file = await self.api.get_stack_file(self.stack_id)
        except Exception as err:
            _LOGGER.warning("Unable to refresh stack file for %s: %s", self.stack_name, err)
            self._image_details = []
            self._attr_installed_version = None
            self._attr_latest_version = None
            return
        compose = yaml.safe_load(self._stack_file) or {}

        services = compose.get("services", {}) or {}
        image_refs = []
        for service_name, service in services.items():
            image_ref = service.get("image")
            if image_ref:
                image_refs.append((service_name, image_ref))

        self._installed_images = []
        self._image_details = []

        any_update = False
        installed_versions = []
        latest_versions = []
        updated_services: list[tuple[str, str, str]] = []
        self._pinned_updates_pending = False
        self._pinned_services = []
        self._pinned_targets = {}

        for service_name, image_ref in image_refs:
            try:
                image_json = await self.api.inspect_image(self.endpoint_id, image_ref)
            except Exception as err:
                _LOGGER.warning("Image inspect failed for %s: %s", image_ref, err)
                continue

            local_digest = _extract_local_digest(image_json.get("RepoDigests", []) or [], image_ref)
            image_config = image_json.get("Config") or {}
            image_labels = image_config.get("Labels") or {}
            local_version = (
                image_labels.get("org.opencontainers.image.version")
            )
            architecture = image_json.get("Architecture")
            os_name = image_json.get("Os")
            try:
                repo, current_tag = _parse_image_ref(image_ref)
            except ValueError:
                repo, current_tag = None, _extract_tag(image_ref) or "latest"

            try:
                remote_digest, remote_version, remote_config_digest = await _dockerhub_remote_metadata(
                    self.api.session,
                    image_ref,
                    architecture,
                    os_name,
                )
            except Exception as err:
                _LOGGER.warning("Docker Hub check failed for %s: %s", image_ref, err)
                remote_digest, remote_version, remote_config_digest = None, None, None

            latest_tag = None
            has_pinned_pending_for_service = False
            if repo and current_tag != "latest":
                try:
                    latest_tag = await _dockerhub_latest_semver_tag(self.api.session, repo, current_tag)
                except Exception as err:
                    _LOGGER.debug("Unable to resolve latest semver tag for %s: %s", image_ref, err)
                pinned_service = {
                    "service": service_name,
                    "image": image_ref,
                    "current_tag": current_tag,
                    "target_tag": latest_tag or current_tag,
                }
                self._pinned_services.append(pinned_service)
                if latest_tag:
                    has_pinned_pending_for_service = True
                    self._pinned_updates_pending = True
                    self._pinned_targets[service_name] = latest_tag

            local_image_id = _normalize_digest(image_json.get("Id"))
            local_digest = _normalize_digest(local_digest)
            remote_digest = _normalize_digest(remote_digest)
            remote_config_digest = _normalize_digest(remote_config_digest)

            # Prefer config-digest comparison (same object on both sides).
            digest_update = False
            if local_image_id and remote_config_digest:
                digest_update = local_image_id != remote_config_digest
            elif local_digest and remote_digest:
                digest_update = local_digest != remote_digest
            # Pinned tag upgrades are exposed via dedicated attributes/service,
            # and hidden from standard update state.
            tag_update = latest_tag is not None and not has_pinned_pending_for_service
            service_has_update = digest_update or tag_update
            any_update = any_update or service_has_update

            inferred_tag = _extract_tag(image_ref)
            installed_label = local_version or inferred_tag or "unknown"
            latest_label = (
                latest_tag
                or remote_version
                or installed_label
            )

            installed_versions.append(f"{service_name}={installed_label}")
            latest_versions.append(f"{service_name}={latest_label}")
            if service_has_update:
                updated_services.append((service_name, installed_label, latest_label))

            self._image_details.append(
                {
                    "service": service_name,
                    "image": image_ref,
                    "installed_version": installed_label,
                    "latest_version": latest_label,
                    "local_image_id": local_image_id,
                    "remote_config_digest": remote_config_digest,
                    "local_digest": local_digest,
                    "remote_digest": remote_digest,
                    "update_available": service_has_update,
                }
            )

        if len(installed_versions) == 1:
            self._attr_installed_version = installed_versions[0].split("=", 1)[1]
            self._attr_latest_version = latest_versions[0].split("=", 1)[1]
        elif installed_versions:
            if len(updated_services) == 1:
                _, from_version, to_version = updated_services[0]
                self._attr_installed_version = from_version
                self._attr_latest_version = to_version
            else:
                self._attr_installed_version = f"{len(installed_versions)} services"
                self._attr_latest_version = (
                    f"{len(updated_services)} updates"
                    if any_update
                    else f"{len(latest_versions)} services"
                )
        else:
            self._attr_installed_version = None
            self._attr_latest_version = None

    async def async_apply_pinned_updates(self) -> bool:
        if not self._pinned_targets:
            return False

        compose = yaml.safe_load(self._stack_file) or {}
        services = compose.get("services", {}) or {}
        changed = False

        for service_name, target_tag in self._pinned_targets.items():
            service = services.get(service_name) or {}
            image_ref = service.get("image")
            if not image_ref:
                continue
            new_ref = _set_tag(image_ref, target_tag)
            if new_ref != image_ref:
                service["image"] = new_ref
                changed = True

        if not changed:
            return False

        new_stack_file = yaml.safe_dump(compose, sort_keys=False)
        await self.api.update_stack(
            stack_id=self.stack_id,
            endpoint_id=self.endpoint_id,
            stack_file_content=new_stack_file,
        )
        self._stack_file = new_stack_file
        await self.async_update()
        return True

    async def async_install(self, version, backup, **kwargs) -> None:
        await self.api.update_stack(
            stack_id=self.stack_id,
            endpoint_id=self.endpoint_id,
            stack_file_content=self._stack_file,
        )
        for attempt in range(INSTALL_REFRESH_ATTEMPTS):
            await self.async_update()
            if self._attr_installed_version == self._attr_latest_version:
                return
            if attempt < INSTALL_REFRESH_ATTEMPTS - 1:
                await asyncio.sleep(INSTALL_REFRESH_DELAY_SECONDS)


async def async_setup_platform(hass, config, async_add_entities, discovery_info=None):
    session = async_get_clientsession(hass)

    api = PortainerAPI(
        base_url=config[CONF_PORTAINER_URL],
        token=config[CONF_ACCESS_TOKEN],
        verify_ssl=config[CONF_VERIFY_SSL],
        session=session,
    )

    stacks = await api.list_stacks()

    domain_data = hass.data.setdefault(DOMAIN, {})
    tracked_entities: dict[str, PortainerStackUpdateEntity] = domain_data.setdefault("entities", {})

    entities: list[PortainerStackUpdateEntity] = []

    for stack in stacks:
        if stack.get("Type") != 2:
            continue

        try:
            stack_file = await api.get_stack_file(stack["Id"])
        except Exception as err:
            _LOGGER.warning(
                "Unable to load stack file for %s during setup, creating entity anyway: %s",
                stack["Name"],
                err,
            )
            stack_file = ""

        entity = PortainerStackUpdateEntity(api, stack, stack_file)
        entities.append(entity)
        tracked_entities[entity._attr_unique_id] = entity

    async_add_entities(entities, True)

    if not hass.services.has_service(DOMAIN, SERVICE_RELOAD):

        async def _handle_reload_service(call) -> None:
            _LOGGER.info("Reload requested for %s integration", DOMAIN)

            try:
                latest_stacks = await api.list_stacks()
            except Exception as err:
                _LOGGER.warning("Unable to reload stacks list: %s", err)
                latest_stacks = []

            new_entities: list[PortainerStackUpdateEntity] = []
            for stack in latest_stacks:
                if stack.get("Type") != 2:
                    continue

                normalized = _normalize_stack_name(stack["Name"])
                unique_id = f"portainer_stack_update_{stack['EndpointId']}_{normalized}"
                if unique_id in tracked_entities:
                    continue

                try:
                    stack_file = await api.get_stack_file(stack["Id"])
                except Exception as err:
                    _LOGGER.warning(
                        "Unable to load stack file for %s during reload, creating entity anyway: %s",
                        stack["Name"],
                        err,
                    )
                    stack_file = ""

                entity = PortainerStackUpdateEntity(api, stack, stack_file)
                new_entities.append(entity)
                tracked_entities[entity._attr_unique_id] = entity

            if new_entities:
                async_add_entities(new_entities, True)

            for entity in list(tracked_entities.values()):
                try:
                    await entity.async_update()
                    entity.async_write_ha_state()
                except Exception as err:
                    _LOGGER.warning("Refresh failed for %s: %s", entity.stack_name, err)

        hass.services.async_register(DOMAIN, SERVICE_RELOAD, _handle_reload_service)

    if not hass.services.has_service(DOMAIN, SERVICE_UPDATE_PINNED):

        async def _handle_update_pinned_service(call) -> None:
            entity_id = call.data.get("entity_id")
            confirm = call.data.get("confirm", False)
            if not entity_id or not confirm:
                _LOGGER.warning(
                    "Service %s.%s requires entity_id and confirm=true",
                    DOMAIN,
                    SERVICE_UPDATE_PINNED,
                )
                return

            target = None
            for entity in tracked_entities.values():
                if getattr(entity, "entity_id", None) == entity_id:
                    target = entity
                    break

            if not target:
                _LOGGER.warning("Entity not found for %s: %s", SERVICE_UPDATE_PINNED, entity_id)
                return

            try:
                changed = await target.async_apply_pinned_updates()
                if changed:
                    target.async_write_ha_state()
            except Exception as err:
                _LOGGER.warning("Pinned update failed for %s: %s", target.stack_name, err)

        hass.services.async_register(
            DOMAIN,
            SERVICE_UPDATE_PINNED,
            _handle_update_pinned_service,
            schema=vol.Schema(
                {
                    vol.Required("entity_id"): cv.string,
                    vol.Required("confirm"): cv.boolean,
                }
            ),
        )
