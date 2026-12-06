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

- `0001-app-scene-detection.patch`: a scene started **outside** Home Assistant
  (Govee app, app schedules, voice assistants) shows in the scene select and as
  the light's `effect`. Upstream keeps both at *None* in that case, so
  automations can't tell a scene is running and overwrite it.

  The light reports its mode itself in the AWS IoT push, as the frame
  `aa 05 <mode> <code lo> <code hi>`: mode `04` is a scene, the code is its
  `sceneCode` from Govee's public scene library
  (`app2.govee.com/appsku/v1/light-effect-libraries?sku=<SKU>`, fetched once per
  model). Its `(sceneId, scenceParamId)` is the `{id, paramId}` of the
  Developer API catalog the select is built from. Any other mode clears the
  scene. A code missing from the library (DIY scenes, snapshots) shows as
  `Scene <code>` in the effect, with the select on *None*.

  Upstream already reads this frame for DreamView on the H66A0/H6099
  (`update_dreamview_from_frames`); the patch reads it for every light with
  scenes. New code lives in `app_scene.py`; the coordinator gets two small
  hooks. Tests: `tests/test_fork_app_scene.py` (golden frames from an H60A1
  and an H1A43).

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
