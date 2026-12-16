# Webcams

Last updated: 2026-12-16

## Scope

Webcams and public cameras are `camera-network` capabilities. They are used when a user asks for visual confirmation, traffic-camera context, beach views, ski conditions, airport views, port views, or similar live-scene requests.

## Windy Webcams

- Manifest: `data/catalog/cameras/windy_webcams.json`
- Provider key: `WINDY_WEBCAMS_API_KEY`
- Official docs: `https://api.windy.com/webcams/docs`

Rules:

- Send the key from backend provider code using `x-windy-api-key`.
- Preview image URL tokens expire and must be refreshed when loading the page.
- Do not embed live feeds unless the provider explicitly allows embedding.
- When embedding is disallowed or unknown, render metadata, stale state, and official links only.
- Missing credentials must surface as an unavailable capability with its reason.

## Public Camera Templates

Disabled templates exist for:

- DOT traffic cameras
- public transport cameras
- tourism webcams
- ski resort webcams
- port and airport webcams
- environmental monitoring cameras

These templates remain disabled until feed URL, attribution, license, embedding permission, freshness policy, and runtime profile are configured.

## Rendering Rules

- Camera dots render only for permitted, renderable camera layers (`camera-points`, unclustered).
- Clicking a dot opens the shared map details panel with the camera name, provider,
  stale state, and a link to the official page. Preview images are not displayed.
