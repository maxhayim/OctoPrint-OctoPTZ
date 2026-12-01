# Generic HTTP and MQTT cameras

The generic HTTP and MQTT drivers can steer almost anything: a camera with an undocumented CGI API, an ESPHome or Tasmota servo head, a Home Assistant script. You describe each action as a template. HTTP and MQTT can't report what a camera can do, so you also tick its capabilities by hand under **This camera supports**.

## Template fields

| Field | Value |
|---|---|
| `{pan}` `{tilt}` `{zoom}` | −1…1 (zoom 0…1); speeds for `continuous`, targets for `absolute`, deltas for `relative` |
| `{speed}` | 0…1 |
| `{speed_int}` | 0…100 |
| `{pan_dir}` `{tilt_dir}` `{zoom_dir}` | −1, 0 or 1 |
| `{preset}` | preset token (letters and digits only) |

Numbers are written with four decimals (`0.5000`). Any other field name is refused. In URL paths, values are URL-encoded; in bodies they are JSON-escaped. Write literal braces as `{{` and `}}`.

## Actions

`continuous`, `stop`, `absolute`, `relative`, `goto_preset`, `set_preset`, `position`

Leave out the actions your device can't do. OctoPTZ then hides the controls that need them.

## HTTP example (ESPHome pan-tilt head)

```json
{
  "continuous": {"method": "POST", "path": "/number/pan_speed/set?value={pan}"},
  "stop":       {"method": "POST", "path": "/button/stop/press"},
  "absolute":   {"method": "POST", "path": "/ptz", "body": "{{\"pan\": {pan}, \"tilt\": {tilt}}}",
                 "content_type": "application/json"},
  "position":   {"method": "GET", "path": "/ptz/state",
                 "pan_field": "pan", "tilt_field": "tilt"}
}
```

- Paths must be on the configured host. Full URLs and redirects are refused.
- `position` reads numbers from the JSON reply. Use `pan_field`, `tilt_field` and `zoom_field` with dotted paths (`status.0.pan`); values must already be in −1…1.

## MQTT example

```json
{
  "continuous": {"topic": "pantilt/cmd/move", "payload": "{{\"pan\": {pan}, \"tilt\": {tilt}}}"},
  "stop":       {"topic": "pantilt/cmd/stop", "payload": "1"},
  "absolute":   {"topic": "pantilt/cmd/goto", "payload": "{pan},{tilt}", "qos": 1}
}
```

- Command topics may not contain `+` or `#`.
- **Position state topic:** a topic carrying JSON like `{"pan": 0.2, "tilt": -0.1}`. Setting it turns on position feedback, which makes OctoPTZ's own presets and bounds checks possible.
