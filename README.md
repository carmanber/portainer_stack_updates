# Portainer Stack Updates

Home Assistant custom integration that exposes Portainer Compose stacks as `update` entities.
Goal: make it easy to update your Portainer stacks directly from Home Assistant.

## Features

- One update entity per Portainer Compose stack.
- Digest-based update detection for `latest` tags.
- Semver tag detection for pinned tags (for example `4.6 -> 4.7`).
- Service to reload entities and states.
- Service to apply pinned-tag updates with explicit confirmation.

## Important definitions and scope

- `Pinned tag` means the user explicitly forced a container image version in compose
  (for example `image: rommapp/romm:4.6` instead of `:latest`).
- This integration currently works only with:
  - Portainer stacks of type **Compose**
  - Images hosted on **Docker Hub** repositories

## Installation (HACS)

1. Add this repository in HACS as a custom repository (`Integration`).
2. Install **Portainer Stack Updates**.
3. Restart Home Assistant.

## Configuration (configuration.yaml)

```yaml
update:
  - platform: portainer_stack_updates
    portainer_url: "https://YOUR_PORTAINER:9443"
    access_token: "YOUR_PORTAINER_API_KEY"
    verify_ssl: false
```

## Services

- `portainer_stack_updates.reload`
Reload stack entities and refresh update states.

- `portainer_stack_updates.update_pinned`
Apply pinned tag updates for one entity.

Example:

```yaml
service: portainer_stack_updates.update_pinned
data:
  entity_id: update.portainer_romm
  confirm: true
```

## Notes

- The native Home Assistant `Update` button redeploys the current compose content.
- For pinned tags, use `update_pinned` to rewrite compose image tags before redeploy.
- Warning: you are responsible for backing up your Docker Compose stack definition
  before running updates. In case of unexpected behavior, recovery depends on your
  own backup/rollback process.
