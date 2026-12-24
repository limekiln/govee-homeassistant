# Govee Cloud Integration – patched build

Patched build of [lasswellt/govee-homeassistant](https://github.com/lasswellt/govee-homeassistant)
for Home Assistant. The `fork` branch holds only a build workflow and patches.
Every day the workflow takes the newest upstream release, applies the files in
`patches/`, runs the fork's tests and upstream's whole test suite, and publishes
the result here as a release **with the same tag** (`v2026.11.3`, ...).

Install it in Home Assistant's marketplace (or HACS) as a custom repository,
category *Integration*. Updates then appear like upstream's, one day later at
most. Each release tag is an orphan commit that holds only
`custom_components/govee`, `hacs.json`, `LICENSE.txt` and this README.

## Patches

Since v2026.12.2 upstream itself shows scenes started **outside** Home Assistant
(Govee app, app schedules, voice assistants) in the scene select and the light's
`effect` ([#337](https://github.com/lasswellt/govee-homeassistant/issues/337)),
for the models on its list. The patches add what is missing there:

- `0001-scene-models.patch`: adds the H1401 and H6006 to upstream's list. The
  H6006 reports plain light as mode 13 (`aa 05 0d`), which upstream does not
  count as the end of a scene, so that mode is added too. Tests:
  `tests/test_fork_scene_models.py` (captured frames).
- `0002-status-query-after-ack.patch`: makes the detection fast. A command from
  the app is acknowledged at once with a push that names no scene; the scene
  only comes with the next status reply, up to `mqtt_status_interval` (300 s)
  later, and circadian lighting can overwrite it meanwhile. So the light is
  asked for its status 1.5 s after an acknowledgement (an MQTT query, no cloud
  API budget), at most every 4 s per light. Opening the lamp's page in the app
  is acknowledged as well, so a query always follows the *last* acknowledgement.
  Also loads the scene library at a light's first push instead of its first
  scene. New code is in `scene_query.py`, with small hooks in the coordinator.
  Tests: `tests/test_fork_scene_query.py`.

Both can go once upstream covers them. Up to v2026.12.1 the fork had its own
scene detection (`app_scene.py`), which upstream's replaced.

Patches are applied in file-name order with `git apply`. To change one, work
on a branch based on the upstream tag and regenerate them with
`git format-patch <tag>`.

## When a build fails

Nothing is published, so Home Assistant stays on the last good release; GitHub
mails the failed run. Usually an upstream change touched the patched lines.
Rebase the patch on the new tag, run the tests, replace the file in `patches/`
and start the workflow by hand (Actions → Build patched release → Run
workflow). An existing release is rebuilt only with *force*.

`built-versions.txt` lists every build. Its commits also keep the repository
active, so GitHub does not disable the daily schedule.
