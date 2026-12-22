---
name: rerecorded-lav-audio
description: "Fit rerecorded lav narration (lapela regravado) into a DaVinci Resolve edit: each line placed where the original line starts, camera audio removed underneath, timbre matched by EQ. Use when the user has a retake, pickup or ADR recording to drop into an existing timeline, or wants a second lav recording to sound like the first (e.g. DJI Mic files from different days)."
---

# Rerecorded Lav Audio

A **retake** replaces the sound of lines whose picture is already approved. The picture never moves: every line starts where the original line starts. All work happens on a duplicate timeline, and every original recording stays as it was.

`scripts/lav_audio.py` measures and treats WAV files (needs `numpy`; run `--help`). `scripts/resolve_lav.py` edits Resolve and is imported, as its docstring shows, by a script with filesystem access and `resolve` and `project` in scope. Both take every name and time as input: keep the user's names, times and media in the plan file, outside this skill.

**Status.** Steps 1 to 4 are how a real 21-line retake was built in Resolve 21.2, but by hand-written scripts and hand-tuned EQ. The scripts here generalise that and have only run against a fake Resolve and synthetic audio. Steps 5 and 6 have never been completed on a real project. Tell the user which of these you are relying on.

## 1. Choose the takes

Transcribe the original clip and each retake file with `TranscribeAudio()`, one clip at a time, polling `project.GetTranscribeAudioStatus()` until `Complete`. It returns `False` on the Deliver page: call `resolve.OpenPage("media")` first. `resolve_lav.words(project, clip_name)` then gives each word in seconds from the first frame.

Match every original line to a take. People restart, repeat the script in several passes, and slip in setup tests. Prefer the latest clean take of a line. Where the speaker improved the wording on purpose, use it and put that in the line's `name`, so it shows on the timeline.

Done when every original line in the span has one take, or the user knows it has none.

## 2. Match the timbre

Ask how the lav was worn each time. A mic outside the shirt and one under it differ by 10 dB or more in the 2 to 4 kHz range, and that explains the mismatch before any fault does.

Take as `--reference` the recordings that carry most of the video, then run `lav_audio.py match-eq` into a new file. Read its table:

- Largest difference left: aim for 3 dB or less.
- Noise floor after: no higher than the reference's. Heavy treble boost lifts hiss; lower `--max-gain` if it does.
- Steady tones: hum or whine the reference lacks needs its own fix, not EQ.

Import the treated file into its own bin. It keeps the raw file's timing, so times measured on either are valid for both.

## 3. Write the plan

Transcription times are rough. Refine each line's start and end, in both the retake and the original audio, with `lav_audio.py edges`, then write the plan in the format in [`PLAN.md`](PLAN.md). For a camera's own audio, extract a WAV first, and lower `--above` if the room is noisy.

Run `resolve_lav.place(..., dry_run=True)`. It changes nothing and refuses a plan that would overlap lines, leave camera audio under a line, or miss the picture. A line that runs into the next one pushes it later, reported as `drift_s`. For each drift over about 0.2 s, try a tighter `src_out` or a shorter take, and tell the user about what remains.

Done when the dry run passes and every remaining drift is one you would defend.

## 4. Build the timeline

Run `place` for real and save the returned report as JSON. It duplicates the source timeline, puts the lines on their own track with a colour and a marker each, cuts the camera audio only between `cut_in` and `cut_out`, reads everything back, and saves the project.

On `ApplyError`, the half-built duplicate stays for inspection. Fix the cause and run again under a new `new_timeline` name; deleting the failed one is the user's call.

Camera audio is rebuilt from its source file, so clip volume, fades and clip EQ on those pieces are lost. Check the source timeline for them and tell the user what to reapply.

## 5. Even out the volume (unproven)

Run `resolve_lav.normalize` over every lav track, the retake and the original recordings alike. Agree the target with the user: it depends on where the video is published. Each recording moves as one group, so check the `after` readings: recordings should land within 1 LU of each other, with true peak at or below -1 dBTP. If they do not, report the numbers rather than calling the step done.

## 6. Render and check the fit (unproven)

Render the replaced span at the retake's sample rate with `resolve_lav.render_audio`, poll `project.GetRenderJobStatus(job)`, then run `lav_audio.py check-fit` on the WAV with the report from step 4. It measures where each line landed, and passes a line within one frame.

That proves the lines are where the plan put them. It cannot tell whether the words suit the picture. Have the user watch the span, starting with lines that name an action on screen ("press here", "back") and lines with drift.

Done when `check-fit` passes and the user has watched it.
