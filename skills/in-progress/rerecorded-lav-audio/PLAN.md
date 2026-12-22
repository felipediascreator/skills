# Plan format

One JSON file per retake. Times are seconds from the first frame of the source file, not timecode.

```json
{
  "source_timeline": "Edit v3",
  "new_timeline": "Edit v4 retake",
  "original_clip": "camera-clip.mp4",
  "rerecorded_clip": "retake-eq.wav",
  "track_name": "RETAKE lav (EQ)",
  "color": "Purple",
  "max_drift_s": 1.0,
  "camera_audio": { "tracks": [2], "cut_in": 12.0, "cut_out": 31.5 },
  "lines": [
    { "name": "Open the menu", "src_in": 4.02, "src_out": 7.9, "onset": 4.1, "target": 12.35 }
  ]
}
```

| Field | Meaning |
| --- | --- |
| `source_timeline`, `new_timeline` | The timeline to copy, and a name not in use yet |
| `original_clip`, `rerecorded_clip` | Exact media pool name, or the file path if the name is not unique |
| `color` | Optional. `Blue`, `Green`, `Pink`, `Purple` or `Yellow`: the names Resolve accepts for clips and markers both |
| `track_type` | Optional. Format of the new track, `mono` by default |
| `max_drift_s` | Optional. The most a line may be pushed late before the plan is refused, 1.0 by default |
| `camera_audio.tracks` | Audio tracks holding the original clip's sound |
| `camera_audio.cut_in`, `cut_out` | The part of the original clip to silence. It must cover every line, including any pushed later |
| `src_in`, `src_out` | The piece of the retake to use: about 0.08 s before the first sound, and 0.1 s after the last |
| `onset` | When the first sound of the line happens in the retake |
| `target` | When the first sound of the original line happens in the original clip |

The retake, the original clip and the timeline must share a frame rate, and the original clip must play at normal speed.
