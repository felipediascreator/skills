"""Runs without Resolve: python3 -m unittest discover -s tests (needs numpy).

FakeResolve stands in for the scripting API. It proves the placement logic, not
that Resolve behaves the same way.
"""

import copy
import os
import struct
import sys
import tempfile
import unittest

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import lav_audio
import resolve_lav

FPS = 30000 / 1001


class Clip:
    def __init__(self, name, fps=29.97, start_tc="00:00:00:00", transcription=None):
        self.name, self.transcription = name, transcription
        self.props = {"FPS": fps, "File Path": f"/media/{name}", "Start TC": start_tc}

    def GetName(self): return self.name
    def GetUniqueId(self): return self.props["File Path"]
    def GetClipProperty(self, key): return self.props[key]
    def GetTranscription(self): return self.transcription


class Item:
    def __init__(self, clip, start, offset, duration):
        self.clip, self.start, self.offset, self.duration = clip, start, offset, duration
        self.name, self.color, self.enabled, self.speed = clip.name, "", True, 100.0
        self.isolation = {"isEnabled": False, "amount": 0}

    def GetMediaPoolItem(self): return self.clip
    def GetName(self): return self.name
    def SetName(self, name): self.name = name
    def GetStart(self): return self.start
    def GetEnd(self): return self.start + self.duration
    def GetLeftOffset(self): return self.offset
    def GetSpeed(self): return {"Percentage": self.speed}
    def GetClipColor(self): return self.color
    def SetClipColor(self, color): self.color = color
    def GetClipEnabled(self): return self.enabled
    def SetClipEnabled(self, enabled): self.enabled = enabled
    def GetVoiceIsolationState(self): return self.isolation
    def SetVoiceIsolationState(self, state): self.isolation = state


class Timeline:
    def __init__(self, project, name, tracks):
        self.project, self.name, self.tracks = project, name, tracks
        self.markers, self.track_names = {}, {}

    def GetName(self): return self.name
    def GetSettings(self): return {"timelineFrameRate": "29.97"}
    def GetStartFrame(self): return 107892
    def GetTrackCount(self, kind): return len(self.tracks[kind])
    def GetItemListInTrack(self, kind, index): return list(self.tracks[kind][index - 1])
    def SetTrackName(self, kind, index, name): self.track_names[index] = name
    def GetMarkers(self): return self.markers

    def AddMarker(self, frame, color, name, note, duration):
        if frame in self.markers:
            return False
        self.markers[frame] = (color, name)
        return True

    def AddTrack(self, kind, sub):
        self.tracks[kind].append([])
        return True

    def DeleteClips(self, items):
        for track in self.tracks["audio"]:
            track[:] = [i for i in track if i not in items]
        return True

    def DuplicateTimeline(self, name):
        tracks = {k: [[copy.copy(i) for i in t] for t in v] for k, v in self.tracks.items()}
        new = Timeline(self.project, name, tracks)
        new.markers = dict(self.markers)
        self.project.timelines.append(new)
        return new


class Project:
    def __init__(self, clips, inclusive):
        self.clips, self.inclusive, self.timelines, self.current = clips, inclusive, [], None

    # Project, media pool, root folder and project manager in one.
    def GetMediaPool(self): return self
    def GetRootFolder(self): return self
    def GetProjectManager(self): return self
    def GetSubFolderList(self): return []
    def GetClipList(self): return self.clips
    def SaveProject(self): return True
    def GetTimelineCount(self): return len(self.timelines)
    def GetTimelineByIndex(self, index): return self.timelines[index - 1]

    def SetCurrentTimeline(self, timeline):
        self.current = timeline
        return True

    def AppendToTimeline(self, infos):
        info = infos[0]
        length = info["endFrame"] - info["startFrame"] + self.inclusive
        item = Item(info["mediaPoolItem"], info["recordFrame"], info["startFrame"], length)
        track = self.current.tracks["audio"][info["trackIndex"] - 1]
        if any(item.start < o.GetEnd() and o.start < item.GetEnd() for o in track):
            return [None]
        track.append(item)
        return [item]


def build(inclusive=0):
    camera, lav, other = Clip("camera.mp4"), Clip("retake.wav"), Clip("other.mp4")
    project = Project([camera, lav, other], inclusive)
    start = 107892
    # The picture starts 100 frames into the clip; another clip follows directly.
    tracks = {"video": [[Item(camera, start, 100, 2900), Item(other, start + 2900, 0, 500)]],
              "audio": [[Item(camera, start, 100, 2900), Item(other, start + 2900, 0, 500)]]}
    tracks["audio"][0][0].enabled = False
    project.timelines.append(Timeline(project, "edit", tracks))
    plan = {
        "source_timeline": "edit", "new_timeline": "edit fixed", "original_clip": "camera.mp4",
        "rerecorded_clip": "retake.wav", "track_name": "RETAKE",
        "camera_audio": {"tracks": [1], "cut_in": 19.5, "cut_out": 40.0},
        "lines": [
            {"name": "second", "src_in": 5.0, "src_out": 8.0, "onset": 5.1, "target": 22.5},
            {"name": "first", "src_in": 1.0, "src_out": 4.0, "onset": 1.1, "target": 20.0},
        ]}
    return project, plan


class PlaceTest(unittest.TestCase):
    def test_builds_the_plan_and_leaves_the_source_alone(self):
        for inclusive in (0, 1):
            with self.subTest(inclusive=inclusive):
                project, plan = build(inclusive)
                source = project.timelines[0]
                before = resolve_lav.snapshot(source)
                report = resolve_lav.place(project, project, plan)
                self.assertEqual(resolve_lav.snapshot(source), before)
                new = project.timelines[1]
                first, second = new.GetItemListInTrack("audio", 2)
                self.assertEqual([first.name, second.name], ["first", "second"])
                self.assertEqual(first.start, 107892 - 100 + round(19.9 * FPS))
                self.assertEqual(second.start, first.GetEnd())  # pushed, not overlapped
                self.assertAlmostEqual(report["lines"][1]["drift_s"], 0.5, delta=0.04)
                self.assertEqual({first.color, second.color}, {"Purple"})
                self.assertEqual(sorted(new.markers), [first.start - 107892, second.start - 107892])
                kept = [i for i in new.GetItemListInTrack("audio", 1) if i.clip.name == "camera.mp4"]
                self.assertEqual([(i.offset, i.duration) for i in kept],
                                 [(100, round(19.5 * FPS) - 100), (round(40 * FPS), 3000 - round(40 * FPS))])
                self.assertFalse(any(i.enabled for i in kept))

    def test_dry_run_changes_nothing(self):
        project, plan = build()
        resolve_lav.place(project, project, plan, dry_run=True)
        self.assertEqual(len(project.timelines), 1)

    def test_occupied_marker_frame_moves_the_marker(self):
        project, plan = build()
        frame = round(19.9 * FPS) - 100
        project.timelines[0].markers[frame] = ("Red", "mine")
        resolve_lav.place(project, project, plan)
        self.assertEqual(project.timelines[1].markers[frame], ("Red", "mine"))
        self.assertEqual(project.timelines[1].markers[frame + 1], ("Purple", "first"))

    def test_bad_plans_stop_before_any_change(self):
        def camera(**change): return lambda p, plan: plan["camera_audio"].update(change)
        def line(**change): return lambda p, plan: plan["lines"][0].update(change)
        cases = {
            "existing name": lambda p, plan: plan.update(new_timeline="edit"),
            "unknown clip": lambda p, plan: plan.update(rerecorded_clip="nope.wav"),
            "two clips": lambda p, plan: p.clips.append(Clip("retake.wav")),
            "wrong colour": lambda p, plan: plan.update(color="Red"),
            "camera under a line": camera(cut_out=24.0),
            "cut misses": camera(cut_in=200, cut_out=210),
            "target not in the edit": line(target=2.0),
            "too much drift": lambda p, plan: plan.update(max_drift_s=0.1),
            "backwards line": line(src_out=4.0),
            "other frame rate": lambda p, plan: p.clips[1].props.update(FPS=25.0),
            "retimed": lambda p, plan: setattr(p.timelines[0].tracks["video"][0][0], "speed", 50.0),
        }
        for name, change in cases.items():
            with self.subTest(name):
                project, plan = build()
                change(project, plan)
                with self.assertRaises(resolve_lav.PlanError):
                    resolve_lav.place(project, project, plan)
                self.assertEqual(len(project.timelines), 1)


class FinishTest(unittest.TestCase):
    """Only that the calls are formed as intended. Neither step has met Resolve."""

    def test_normalize_moves_each_recording_as_a_group(self):
        project, plan = build()
        resolve_lav.place(project, project, plan)
        timeline, calls = project.timelines[1], []
        project.NORMALIZE_AUDIO_SET_LEVEL_RELATIVE = "relative"
        timeline.GetNormalizeAudioModes = lambda: ["ITU-R BS.1770-4"]
        timeline.NormalizeAudioLevel = lambda items, options: calls.append((len(items), options)) or True
        Item.AnalyzeAudioLevels = lambda self, mode: {"Integrated": -20.0}
        self.addCleanup(delattr, Item, "AnalyzeAudioLevels")
        out = resolve_lav.normalize(project, project, "edit fixed", [2], -16.0, "ITU-R BS.1770-4")
        self.assertEqual([(g["clip"], len(g["after"])) for g in out], [("retake.wav", 2)])
        self.assertEqual(calls, [(2, {"normalizationMode": "ITU-R BS.1770-4", "targetLoudness": -16.0,
                                      "setLevelMode": "relative"})])
        with self.assertRaises(resolve_lav.PlanError):
            resolve_lav.normalize(project, project, "edit fixed", [2], -16.0, "loud")

    def test_render_starts_only_its_own_job(self):
        project, _ = build()
        settings, started = {}, []
        project.SetRenderSettings = lambda s: settings.update(s) or True
        project.AddRenderJob = lambda: "job-7"
        project.StartRendering = lambda jobs: started.extend(jobs) or True
        self.assertEqual(resolve_lav.render_audio(project, "edit", 1000, 1300, "/out", "fit"), "job-7")
        self.assertEqual((settings["MarkIn"], settings["MarkOut"], started), (1000, 1299, ["job-7"]))


class TimeTest(unittest.TestCase):
    def test_rates(self):
        self.assertEqual(resolve_lav.exact_fps("29.97"), resolve_lav.Fraction(30000, 1001))
        self.assertEqual(resolve_lav.exact_fps(23.976), resolve_lav.Fraction(24000, 1001))
        self.assertEqual(resolve_lav.exact_fps("25"), 25)

    def test_drop_frame(self):
        fps = resolve_lav.exact_fps(29.97)
        self.assertEqual(resolve_lav.timecode_to_frames("00:01:00;02", fps), 1800)
        self.assertEqual(resolve_lav.timecode_to_frames("00:10:00;00", fps), 17982)
        self.assertEqual(resolve_lav.timecode_to_frames("00:01:00:00", fps), 1800)

    def test_words_count_from_the_first_frame(self):
        segments = [{"words": [{"start": "00:10:01;00", "end": "00:10:02;00", "text": " Back, "},
                               {"start": "00:10:03;00", "end": "00:10:04;00", "text": "(...)"}]}]
        project = Project([Clip("a.mp4", start_tc="00:10:00;00", transcription={"segments": segments})], 0)
        self.assertEqual(resolve_lav.words(project, "a.mp4"), [[1.001, 2.002, "Back,"]])


RATE = 48000


def voice(seconds=24, seed=1):
    """Noise with a voice-like slope, in 1.5 s lines with 0.5 s pauses, over a quiet floor."""
    rng = np.random.default_rng(seed)
    n = seconds * RATE
    freqs = np.fft.rfftfreq(n, 1 / RATE)
    x = np.fft.irfft(np.fft.rfft(rng.standard_normal(n)) / (1 + (freqs / 900) ** 1.2), n)
    t = np.arange(n) / RATE
    x *= (t % 2 >= 0.5) * (0.7 + 0.3 * np.sin(2 * np.pi * 4 * t))
    return 0.05 * x / np.sqrt(np.mean(x ** 2)) + 1e-5 * rng.standard_normal(n)


def muffle(x):
    """A mic moved outside the shirt: dull top, boomy bottom, 6 dB quieter."""
    freqs = np.fft.rfftfreq(len(x), 1 / RATE)
    gain = -11 * np.exp(-np.log2(np.maximum(freqs, 1) / 3500) ** 2) + 6 * np.exp(-np.log2(np.maximum(freqs, 1) / 125) ** 2)
    return np.fft.irfft(np.fft.rfft(x) * 10 ** (gain / 20), len(x)) / 2


class AudioTest(unittest.TestCase):
    def test_match_eq_recovers_the_reference_without_moving_audio(self):
        source = muffle(voice(seed=2))
        reference = lav_audio.analyze([voice(seed=1)], RATE)
        out, r = lav_audio.match_eq(source, RATE, reference, None, 16, 80)
        voiced = r["voiced"]
        self.assertGreater(np.abs(lav_audio.difference(reference, r["before"])[voiced]).max(), 8)
        self.assertLess(np.abs(lav_audio.difference(reference, r["after"])[voiced]).max(), 1.5)
        self.assertAlmostEqual(r["after"]["speech_db"], reference["speech_db"], delta=0.5)
        lag, _ = lav_audio.locate(source[RATE:3 * RATE], out[RATE - 500:3 * RATE + 500])
        self.assertLessEqual(abs(lag - 500), 2)

    def test_peak_is_capped(self):
        loud = lav_audio.analyze([voice() * 8], RATE)
        _, r = lav_audio.match_eq(voice(seed=2), RATE, loud, None, 16, 80)
        self.assertLessEqual(r["after"]["peak_db"], -0.99)

    def test_hum_is_reported(self):
        x = voice()
        hum = 1e-3 * np.sin(2 * np.pi * 1000 * np.arange(len(x)) / RATE)
        self.assertEqual(lav_audio.analyze([x], RATE)["tones"], [])
        self.assertTrue(any(abs(hz - 1000) < 15 for hz, _ in lav_audio.analyze([x + hum], RATE)["tones"]))

    def test_edges(self):
        row, missing = lav_audio.edges(voice(), RATE, [4.3, 5.2], 0.6, 20)
        self.assertAlmostEqual(row["onset"], 4.5, delta=0.02)
        self.assertAlmostEqual(row["end"], 4.0, delta=0.02)
        self.assertIsNone(missing["onset"])

    def test_check_fit_measures_each_line(self):
        source = voice()
        fps = [30000, 1001]
        report = {"fps": fps, "lines": [
            {"name": n, "src_start": s, "src_end": s + 60, "record_start": 1000 + r}
            for n, s, r in (("good", 15, 30), ("late", 135, 150), ("missing", 255, 300), ("outside", 375, 900))]}
        render = np.zeros(14 * RATE)
        for line, shift in zip(report["lines"][:2], (0, 0.1)):
            a, b = (round(line[k] / FPS * RATE) for k in ("src_start", "src_end"))
            at = round(((line["record_start"] - 1000) / FPS + shift) * RATE)
            render[at:at + b - a] += 0.4 * source[a:b]
        render += 0.002 * np.random.default_rng(9).standard_normal(len(render))
        good, late, missing, outside = lav_audio.check_fit(render, source, RATE, report, 1000)
        self.assertTrue(good["ok"])
        self.assertAlmostEqual(late["offset_ms"], 100, delta=1)
        self.assertFalse(late["ok"] or missing["ok"] or outside["ok"])


class WavTest(unittest.TestCase):
    def test_formats(self):
        x = 0.5 * np.sin(np.arange(1001) / 9)
        i24 = (x * 2 ** 23).astype("<i4").view(np.uint8).reshape(-1, 4)[:, :3].tobytes()
        guid = b"\x00\x00\x00\x00\x10\x00\x80\x00\x00\xaa\x00\x38\x9b\x71"
        cases = [(1, 16, (x * 2 ** 15).astype("<i2").tobytes(), b""), (1, 24, i24, b""),
                 (1, 32, (x * 2 ** 31).astype("<i4").tobytes(), b""), (3, 32, x.astype("<f4").tobytes(), b""),
                 (0xFFFE, 24, i24, struct.pack("<HHIH", 22, 24, 4, 1) + guid)]
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "a.wav")
            for code, bits, body, extra in cases:
                fmt = struct.pack("<HHIIHH", code, 1, RATE, RATE * bits // 8, bits // 8, bits) + extra
                chunks = b"junk\x03\x00\x00\x00abc\x00" + b"fmt " + struct.pack("<I", len(fmt)) + fmt
                chunks += b"data" + struct.pack("<I", len(body)) + body
                with open(path, "wb") as f:
                    f.write(b"RIFF" + struct.pack("<I", 4 + len(chunks)) + b"WAVE" + chunks)
                y, rate = lav_audio.read_wav(path)
                self.assertEqual(rate, RATE)
                np.testing.assert_allclose(y, x, atol=1e-4)

    def test_write_round_trips_and_never_replaces(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "out.wav")
            lav_audio.write_wav(path, np.linspace(-1, 1, 99), RATE)
            np.testing.assert_allclose(lav_audio.read_wav(path)[0], np.linspace(-1, 1, 99), atol=1e-6)
            with self.assertRaises(FileExistsError):
                lav_audio.write_wav(path, np.zeros(3), RATE)


if __name__ == "__main__":
    unittest.main()
