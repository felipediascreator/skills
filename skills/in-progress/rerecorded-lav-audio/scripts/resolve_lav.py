"""DaVinci Resolve side of the rerecorded-lav-audio skill.

Import it from an interpreter that already has `resolve` and `project`:

    import json, sys
    sys.path.insert(0, "<skill>/scripts")
    import resolve_lav
    plan = json.load(open("<plan.json>"))
    result = resolve_lav.place(resolve, project, plan, dry_run=True)

Every name and time comes from the plan. Times are seconds from the first frame
of the source file, never timecode. Standard library only.
"""

import re
from fractions import Fraction

# Names valid both as a clip colour and as a marker colour.
SHARED_COLORS = ("Blue", "Green", "Pink", "Purple", "Yellow")
AUDIO_ONLY = 2


class PlanError(Exception):
    """The plan does not fit the project. Raised before anything is changed."""


class ApplyError(Exception):
    """Resolve refused an edit on the new timeline. The source timeline is untouched."""


# --- Time -------------------------------------------------------------------


def exact_fps(value):
    """29.97 -> 30000/1001. Resolve reports NTSC rates rounded."""
    fps = float(str(value).split()[0])
    nominal = round(fps)
    ntsc = Fraction(nominal * 1000, 1001)
    if abs(fps - nominal) > 0.001 and abs(fps - float(ntsc)) < 0.01:
        return ntsc
    return Fraction(fps).limit_denominator(1000)


def to_frames(seconds, fps):
    """Exact, unrounded frame position of a plan time."""
    return Fraction(str(seconds)) * fps


def timecode_to_frames(timecode, fps):
    """Frame count for a timecode. A semicolon marks drop-frame."""
    h, m, s, f = map(int, re.split("[:;]", timecode))
    nominal = round(fps)
    frames = (h * 3600 + m * 60 + s) * nominal + f
    if ";" in timecode:
        minutes = h * 60 + m
        frames -= (nominal // 15) * (minutes - minutes // 10)
    return frames


# --- Lookup -----------------------------------------------------------------


def _setting(owner, key):
    # A method missing from this Resolve version reads as None, not AttributeError.
    get_all = getattr(owner, "GetSettings", None)
    return get_all()[key] if get_all else owner.GetSetting(key)


def _timelines(project):
    found = (project.GetTimelineByIndex(i) for i in range(1, project.GetTimelineCount() + 1))
    return {t.GetName(): t for t in found}


def find_clip(project, name):
    """The one media pool clip whose name or file path is exactly `name`."""
    matches = []
    folders = [project.GetMediaPool().GetRootFolder()]
    while folders:
        folder = folders.pop()
        folders.extend(folder.GetSubFolderList() or [])
        for clip in folder.GetClipList() or []:
            if name in (clip.GetName(), clip.GetClipProperty("File Path")):
                matches.append(clip)
    if len(matches) != 1:
        raise PlanError(f"{len(matches)} media pool clips match {name!r}, need exactly 1 (use the file path)")
    return matches[0]


def _items_of(timeline, track_type, index, clip):
    uid = clip.GetUniqueId()
    for item in timeline.GetItemListInTrack(track_type, index) or []:
        source = item.GetMediaPoolItem()
        if source and source.GetUniqueId() == uid:
            yield item


def words(project, clip_name):
    """[[start_s, end_s, word], ...] from Resolve's transcription of a clip."""
    clip = find_clip(project, clip_name)
    fps = exact_fps(clip.GetClipProperty("FPS"))
    origin = timecode_to_frames(clip.GetClipProperty("Start TC"), fps)

    def seconds(timecode):
        return round(float((timecode_to_frames(timecode, fps) - origin) / fps), 3)

    out = []
    for segment in (clip.GetTranscription() or {}).get("segments", []):
        for word in segment.get("words", []):
            text = word["text"].strip()
            if text and text != "(...)":
                out.append([seconds(word["start"]), seconds(word["end"]), text])
    return out


def snapshot(timeline):
    """Where every item of a timeline sits: track, source clip, name, position."""
    def uid(item):
        clip = item.GetMediaPoolItem()
        return clip.GetUniqueId() if clip else None

    return [
        (kind, index, uid(item), item.GetName(), item.GetStart(), item.GetEnd(), item.GetLeftOffset())
        for kind in ("video", "audio")
        for index in range(1, timeline.GetTrackCount(kind) + 1)
        for item in timeline.GetItemListInTrack(kind, index) or []
    ]


# --- Planning (pure) --------------------------------------------------------


def layout_lines(lines, spans, fps, max_drift_s):
    """Turn lines in seconds into timeline frames, in order, never overlapping.

    `spans` are the picture's (record_start, source_start, duration) in frames.
    A line starts where the original line starts. If the previous one is still
    running, it is pushed later, and the push is reported as drift.
    """
    placed, previous_end = [], None
    for line in sorted(lines, key=lambda l: l["target"]):
        name = line["name"]
        if not line["src_in"] <= line["onset"] < line["src_out"]:
            raise PlanError(f"{name}: need src_in <= onset < src_out")
        target = to_frames(line["target"], fps)
        hits = {rec + target - src for rec, src, dur in spans if src <= target < src + dur}
        if len(hits) != 1:
            raise PlanError(f"{name}: target {line['target']}s appears {len(hits)} times in the picture, need 1")
        ideal = round(hits.pop() - to_frames(line["onset"], fps) + to_frames(line["src_in"], fps))
        start = ideal if previous_end is None else max(ideal, previous_end)
        src_start, src_end = round(to_frames(line["src_in"], fps)), round(to_frames(line["src_out"], fps))
        drift = round(float((start - ideal) / fps), 3)
        if drift > max_drift_s:
            raise PlanError(f"{name}: would land {drift}s late, over max_drift_s={max_drift_s}")
        previous_end = start + src_end - src_start
        placed.append({"name": name, "src_start": src_start, "src_end": src_end,
                       "record_start": start, "record_end": previous_end, "drift_s": drift})
    return placed


def cut_span(record, source, duration, cut_in, cut_out):
    """What is left of a clip once source frames [cut_in, cut_out) are removed."""
    end = source + duration
    pieces = [(source, min(end, cut_in)), (max(source, cut_out), end)]
    return [(record + a - source, a, b) for a, b in pieces if b > a]


# --- Applying ---------------------------------------------------------------


class _Appender:
    """Appends audio exactly src_end - src_start frames long.

    The API does not say whether endFrame is inclusive. The first append goes on
    the new, empty track, so its length is measured there and the correction is
    known before anything lands next to an existing clip.
    """

    def __init__(self, pool, timeline):
        self.pool, self.timeline, self.excess = pool, timeline, 0

    def append(self, clip, track, record, src_start, src_end):
        for _ in range(2):
            items = self.pool.AppendToTimeline([{
                "mediaPoolItem": clip, "startFrame": src_start, "endFrame": src_end - self.excess,
                "mediaType": AUDIO_ONLY, "trackIndex": track, "recordFrame": record,
            }])
            if not items or not items[0]:
                raise ApplyError(f"AppendToTimeline refused source frames {src_start}-{src_end} at {record} on A{track}")
            item = items[0]
            extra = item.GetEnd() - item.GetStart() - (src_end - src_start)
            if item.GetStart() == record and not extra:
                return item
            self.timeline.DeleteClips([item])
            self.excess += extra
        raise ApplyError(f"the item at {record} on A{track} came back with the wrong start or length")


def _mark(timeline, frame, color, name, note):
    taken = timeline.GetMarkers() or {}
    while frame in taken:  # one marker per frame
        frame += 1
    if not timeline.AddMarker(frame, color, name, note, 1):
        raise ApplyError(f"could not add marker {name!r} at frame {frame}")


def place(resolve, project, plan, dry_run=False):
    """Build plan["new_timeline"] from plan["source_timeline"]. See PLAN.md."""
    timelines = _timelines(project)
    source = timelines.get(plan["source_timeline"])
    if source is None:
        raise PlanError(f"no timeline {plan['source_timeline']!r}; found {sorted(timelines)}")
    if plan["new_timeline"] in timelines:
        raise PlanError(f"{plan['new_timeline']!r} already exists; pick a new name")
    color = plan.get("color", "Purple")
    if color not in SHARED_COLORS:
        raise PlanError(f"color must be one of {SHARED_COLORS}")

    original = find_clip(project, plan["original_clip"])
    rerecorded = find_clip(project, plan["rerecorded_clip"])
    fps = exact_fps(_setting(source, "timelineFrameRate"))
    for clip in (original, rerecorded):
        if exact_fps(clip.GetClipProperty("FPS")) != fps:
            raise PlanError(f"{clip.GetName()!r} is {clip.GetClipProperty('FPS')} fps, timeline is {float(fps):.3f}")

    spans = []
    for index in range(1, source.GetTrackCount("video") + 1):
        for item in _items_of(source, "video", index, original):
            if (item.GetSpeed() or {}).get("Percentage", 100.0) != 100.0:
                raise PlanError(f"{item.GetName()!r} is retimed; seconds cannot be mapped to the picture")
            spans.append((item.GetStart(), item.GetLeftOffset(), item.GetEnd() - item.GetStart()))
    if not spans:
        raise PlanError(f"{plan['original_clip']!r} is not on a video track of {plan['source_timeline']!r}")
    lines = layout_lines(plan["lines"], spans, fps, plan.get("max_drift_s", 1.0))

    camera = plan["camera_audio"]
    cut_in, cut_out = round(to_frames(camera["cut_in"], fps)), round(to_frames(camera["cut_out"], fps))
    kept = []
    for track in camera["tracks"]:
        touched = False
        for item in _items_of(source, "audio", track, original):
            start, offset = item.GetStart(), item.GetLeftOffset()
            pieces = cut_span(start, offset, item.GetEnd() - start, cut_in, cut_out)
            touched |= pieces != [(start, offset, offset + item.GetEnd() - start)]
            kept += [(track, record, a, b) for record, a, b in pieces]
        if not touched:
            raise PlanError(f"the cut removes nothing from A{track}; check camera_audio")
    for line in lines:
        for track, record, a, b in kept:
            if line["record_start"] < record + b - a and record < line["record_end"]:
                raise PlanError(f"{line['name']}: camera audio on A{track} would still play under it; widen the cut")

    report = {"timeline": plan["new_timeline"], "fps": [fps.numerator, fps.denominator],
              "timeline_start": source.GetStartFrame(), "lines": lines,
              "camera_kept": [{"track": t, "record_start": r, "record_end": r + b - a} for t, r, a, b in kept]}
    if dry_run:
        return report

    before = snapshot(source)
    timeline = source.DuplicateTimeline(plan["new_timeline"])
    if not timeline:
        raise ApplyError("DuplicateTimeline failed")
    # AppendToTimeline writes to the current timeline, whichever that is.
    if not project.SetCurrentTimeline(timeline):
        raise ApplyError("could not make the new timeline current")
    appender = _Appender(project.GetMediaPool(), timeline)

    if not timeline.AddTrack("audio", plan.get("track_type", "mono")):
        raise ApplyError("AddTrack failed")
    track = timeline.GetTrackCount("audio")
    timeline.SetTrackName("audio", track, plan["track_name"])
    for line in lines:
        item = appender.append(rerecorded, track, line["record_start"], line["src_start"], line["src_end"])
        item.SetName(line["name"])
        item.SetClipColor(color)
        _mark(timeline, line["record_start"] - timeline.GetStartFrame(), color, line["name"], plan["track_name"])

    for camera_track in camera["tracks"]:
        for old in list(_items_of(timeline, "audio", camera_track, original)):
            start, offset = old.GetStart(), old.GetLeftOffset()
            pieces = cut_span(start, offset, old.GetEnd() - start, cut_in, cut_out)
            if pieces == [(start, offset, offset + old.GetEnd() - start)]:
                continue
            name, old_color, enabled = old.GetName(), old.GetClipColor(), old.GetClipEnabled()
            isolation = old.GetVoiceIsolationState()
            if not timeline.DeleteClips([old]):
                raise ApplyError(f"could not remove camera audio on A{camera_track}")
            for record, a, b in pieces:
                piece = appender.append(original, camera_track, record, a, b)
                piece.SetName(name)
                if old_color:
                    piece.SetClipColor(old_color)
                piece.SetClipEnabled(enabled)
                if isolation and isolation.get("isEnabled"):
                    piece.SetVoiceIsolationState(isolation)

    # Read back: the API returning True is not proof the edit is there.
    on_track = [(i.GetStart(), i.GetEnd()) for i in timeline.GetItemListInTrack("audio", track)]
    if sorted(on_track) != [(l["record_start"], l["record_end"]) for l in lines]:
        raise ApplyError(f"track A{track} does not match the plan: {on_track}")
    camera_now = sorted((t, i.GetStart(), i.GetEnd()) for t in camera["tracks"]
                        for i in _items_of(timeline, "audio", t, original))
    if camera_now != sorted((t, r, r + b - a) for t, r, a, b in kept):
        raise ApplyError(f"camera audio does not match the plan: {camera_now}")
    edited = {("audio", t, original.GetUniqueId()) for t in camera["tracks"]}
    edited.add(("audio", track, rerecorded.GetUniqueId()))

    def untouched(rows):
        return [r for r in rows if r[:3] not in edited]

    if untouched(snapshot(timeline)) != untouched(before):
        raise ApplyError("something other than the planned items changed on the new timeline")
    if snapshot(source) != before:
        raise ApplyError("the source timeline changed: undo in Resolve before going on")
    report["track"] = track
    report["saved"] = bool(resolve.GetProjectManager().SaveProject())
    return report


# --- Not yet run against Resolve --------------------------------------------


def normalize(resolve, project, timeline_name, tracks, loudness, mode):
    """Bring each recording on `tracks` to `loudness`, keeping its lines' balance.

    `mode` is a name from timeline.GetNormalizeAudioModes(). Items are grouped
    by source file and each group moves together, so short lines are not levelled
    one by one.
    """
    timeline = _timelines(project)[timeline_name]
    modes = timeline.GetNormalizeAudioModes()
    if mode not in modes:
        raise PlanError(f"mode must be one of {modes}")
    groups = {}
    for track in tracks:
        for item in timeline.GetItemListInTrack("audio", track) or []:
            clip = item.GetMediaPoolItem()
            if clip:
                groups.setdefault(clip.GetUniqueId(), (clip.GetName(), []))[1].append(item)
    project.SetCurrentTimeline(timeline)
    out = []
    for name, items in groups.values():
        before = [i.AnalyzeAudioLevels(mode) for i in items]
        ok = timeline.NormalizeAudioLevel(items, {
            "normalizationMode": mode, "targetLoudness": loudness,
            "setLevelMode": resolve.NORMALIZE_AUDIO_SET_LEVEL_RELATIVE})
        after = [i.AnalyzeAudioLevels(mode) for i in items]
        out.append({"clip": name, "ok": bool(ok), "before": before, "after": after})
    return out


def render_audio(project, timeline_name, start_frame, end_frame, target_dir, file_name, codec=None):
    """Queue and start a WAV of [start_frame, end_frame). Returns the job id."""
    if not project.SetCurrentTimeline(_timelines(project)[timeline_name]):
        raise ApplyError("could not make the timeline current")
    settings = {
        "SelectAllFrames": False, "MarkIn": start_frame, "MarkOut": end_frame - 1,
        "TargetDir": target_dir, "CustomName": file_name, "ExportVideo": False, "ExportAudio": True,
        "AudioFormat": "wav", "AudioBitDepth": 24, "AudioSampleRate": 48000}
    if codec:
        settings["AudioCodec"] = codec
    if not project.SetRenderSettings(settings):
        raise ApplyError("SetRenderSettings refused the settings")
    job = project.AddRenderJob()
    if not job or not project.StartRendering([job]):
        raise ApplyError("the render did not start")
    return job
