#!/usr/bin/env python3
"""Measure and treat lav recordings outside Resolve. Needs numpy. WAV files only.

  lav_audio.py spectrum FILE [--range START END]
  lav_audio.py edges FILE TIME [TIME ...]
  lav_audio.py match-eq SOURCE OUT --reference FILE [FILE ...] [--range START END]
  lav_audio.py check-fit RENDER --source TREATED --report place.json --render-start FRAME
"""

import argparse
import json
import os
import struct
import sys

import numpy as np

FRAME, HOP = 4096, 2048
CENTERS = 1000 * 2.0 ** (np.arange(-10, 13) / 3)  # 1/3 octave, 99 Hz to 16 kHz
TAPS = 4097


# --- WAV --------------------------------------------------------------------


def read_wav(path):
    """Mono float64 samples and sample rate. PCM 16/24/32 and float 32/64."""
    with open(path, "rb") as f:
        data = f.read()
    if data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise SystemExit(f"{path}: not a RIFF/WAVE file, convert it first")
    pos, fmt, body = 12, None, None
    while pos + 8 <= len(data):
        tag, size = data[pos:pos + 4], struct.unpack_from("<I", data, pos + 4)[0]
        if tag == b"fmt ":
            fmt = data[pos + 8:pos + 8 + size]
        elif tag == b"data":
            body = data[pos + 8:pos + 8 + size]
        pos += 8 + size + size % 2
    if fmt is None or body is None:
        raise SystemExit(f"{path}: missing fmt or data chunk")
    code, channels, rate, _, align, bits = struct.unpack_from("<HHIIHH", fmt)
    if code == 0xFFFE:  # extensible: the real code opens the subformat GUID
        code = struct.unpack_from("<H", fmt, 24)[0]
    body = body[:len(body) // align * align]
    if (code, bits) in ((3, 32), (3, 64)):
        x = np.frombuffer(body, f"<f{bits // 8}").astype(float)
    elif (code, bits) in ((1, 16), (1, 32)):
        x = np.frombuffer(body, f"<i{bits // 8}") / 2.0 ** (bits - 1)
    elif (code, bits) == (1, 24):
        b = np.frombuffer(body, np.uint8).reshape(-1, 3).astype(np.int32)
        x = ((b[:, 0] << 8 | b[:, 1] << 16 | b[:, 2] << 24) >> 8) / 2.0 ** 23
    else:
        raise SystemExit(f"{path}: unsupported WAV format {code} at {bits} bits")
    return x.reshape(-1, channels).mean(axis=1), rate


def write_wav(path, x, rate):
    """Mono 32-bit float. Refuses to replace a file."""
    body = x.astype("<f4").tobytes()
    head = b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 3, 1, rate, rate * 4, 4, 32)
    head += b"fact" + struct.pack("<II", 4, len(x)) + b"data" + struct.pack("<I", len(body))
    with open(path, "xb") as f:
        f.write(b"RIFF" + struct.pack("<I", len(head) + len(body)) + head + body)


def cut(x, rate, span):
    return x if span is None else x[int(span[0] * rate):int(span[1] * rate)]


def db(power):
    return 10 * np.log10(np.maximum(power, 1e-20))


# --- Spectrum ---------------------------------------------------------------


def analyze(signals, rate):
    """Speech level, noise floor, and 1/3-octave curves of speech and of silence."""
    window = np.hanning(FRAME)
    levels, spectra = [], []
    for x in signals:
        for i in range(0, len(x) - FRAME + 1, HOP):
            frame = x[i:i + FRAME]
            levels.append(db(np.mean(frame ** 2)))
            spectra.append((np.abs(np.fft.rfft(frame * window)) ** 2).astype(np.float32))
    if not levels:
        raise SystemExit("recording is too short to analyze")
    levels, spectra = np.array(levels), np.array(spectra)
    floor = np.percentile(levels, 10)
    speech, quiet = levels > floor + 20, levels < floor + 3
    if speech.sum() < 20:
        raise SystemExit("under 1 s of audio stands 20 dB above the noise floor: not a usable speech recording")
    freqs = np.fft.rfftfreq(FRAME, 1 / rate)

    def bands(mask):
        mean = spectra[mask].mean(axis=0)
        return np.array([db(mean[(freqs >= c / 2 ** (1 / 6)) & (freqs < c * 2 ** (1 / 6))].sum()) for c in CENTERS])

    silence = db(spectra[quiet].mean(axis=0))
    tones = []
    for k in range(12, len(freqs) - 12):
        around = np.concatenate([silence[k - 12:k - 2], silence[k + 3:k + 13]])
        excess = silence[k] - np.median(around)
        if 40 <= freqs[k] <= 16000 and excess > 8 and silence[k] == silence[k - 1:k + 2].max():
            tones.append((round(float(freqs[k])), round(float(excess))))
    return {"speech_db": float(db(np.mean(10 ** (levels[speech] / 10)))), "floor_db": float(floor),
            "peak_db": float(max(db(np.max(x ** 2)) for x in signals)),
            "speech": bands(speech), "silence": bands(quiet), "tones": tones}


def show(label, a):
    print(f"{label}: speech {a['speech_db']:.1f} dBFS, floor {a['floor_db']:.1f} dBFS, peak {a['peak_db']:.1f} dBFS")
    print("  steady tones in silence:", ", ".join(f"{hz} Hz (+{ex} dB)" for hz, ex in a["tones"]) or "none")


# --- EQ ---------------------------------------------------------------------


def difference(reference, source):
    """Reference minus source per band, with overall level removed."""
    diff = reference["speech"] - source["speech"]
    return diff - np.median(diff[(CENTERS >= 200) & (CENTERS <= 4000)])


def apply_curve(x, rate, gains, highpass):
    """Zero-phase FIR through the band gains, so no word moves in time."""
    freqs = np.fft.rfftfreq(2 * (TAPS - 1), 1 / rate)
    curve = np.interp(np.log(np.maximum(freqs, 1.0)), np.log(CENTERS), gains)
    magnitude = 10 ** (curve / 20) / np.sqrt(1 + (highpass / np.maximum(freqs, 0.1)) ** 8)
    half = TAPS // 2
    fir = np.roll(np.fft.irfft(magnitude), half)[:TAPS] * np.hanning(TAPS)
    size = 1 << 17
    step, kernel = size - TAPS + 1, np.fft.rfft(fir, size)
    out = np.zeros(len(x) + size)
    for i in range(0, len(x), step):
        out[i:i + size] += np.fft.irfft(np.fft.rfft(x[i:i + step], size) * kernel, size)
    return out[half:half + len(x)]


def match_eq(x, rate, reference, span, max_gain, highpass):
    """Gains that bring x's speech curve to the reference, and the treated signal."""
    source = analyze([cut(x, rate, span)], rate)
    # A band where either recording is mostly noise says nothing about the voice.
    voiced = np.minimum(source["speech"] - source["silence"], reference["speech"] - reference["silence"]) > 6
    if voiced.sum() < 8:
        raise SystemExit("too few bands stand above the noise to match the timbre")
    gains, out, now = np.zeros(len(CENTERS)), x, source
    for _ in range(4):
        error = np.interp(np.log(CENTERS), np.log(CENTERS[voiced]), difference(reference, now)[voiced])
        gains = np.clip(gains + error, -max_gain, max_gain)
        out = apply_curve(x, rate, gains, highpass)
        now = analyze([cut(out, rate, span)], rate)
    level = reference["speech_db"] - now["speech_db"]
    level = min(level, -1.0 - float(db(np.max(out ** 2))))
    out = out * 10 ** (level / 20)
    after = analyze([cut(out, rate, span)], rate)
    return out, {"voiced": voiced, "gains": gains, "level_db": level, "before": source, "after": after}


# --- Edges ------------------------------------------------------------------


def edges(x, rate, times, search, above):
    """For each rough time, the nearest place speech starts and the nearest it stops."""
    hop = rate // 100
    count = len(x) // hop
    level = db(np.mean(x[:count * hop].reshape(count, hop) ** 2, axis=1))
    loud = level > np.percentile(level, 10) + above
    starts = [i for i in range(count) if loud[i] and not loud[max(0, i - 12):i].any()]
    stops = [i + 1 for i in range(count) if loud[i] and not loud[i + 1:i + 13].any()]
    out = []
    for t in times:
        row = {"time": t}
        for key, found in (("onset", starts), ("end", stops)):
            near = [i / 100 for i in found if abs(i / 100 - t) <= search]
            row[key] = min(near, key=lambda s: abs(s - t)) if near else None
        out.append(row)
    return out


# --- Fit --------------------------------------------------------------------


def locate(segment, region):
    """Lag in samples where segment best matches region, and the correlation there."""
    size = len(region) + len(segment)
    cross = np.fft.irfft(np.fft.rfft(region, size) * np.conj(np.fft.rfft(segment, size)), size)
    cross = cross[:len(region) - len(segment) + 1]
    energy = np.concatenate([[0.0], np.cumsum(region ** 2)])
    energy = energy[len(segment):] - energy[:-len(segment)]
    score = cross / np.sqrt(np.maximum(energy * np.sum(segment ** 2), 1e-20))
    lag = int(np.argmax(score))
    return lag, float(score[lag])


def check_fit(render, source, rate, report, render_start, search=0.5):
    """Measured offset of every placed line in the render, in milliseconds."""
    fps = report["fps"][0] / report["fps"][1]
    pad = int(search * rate)
    padded = np.concatenate([np.zeros(pad), render, np.zeros(pad)])
    rows = []
    for line in report["lines"]:
        segment = source[round(line["src_start"] / fps * rate):round(line["src_end"] / fps * rate)]
        begin = round((line["record_start"] - render_start) / fps * rate)
        region = padded[max(begin, 0):begin + len(segment) + 2 * pad]
        if begin < 0 or len(region) < len(segment) + pad:
            rows.append({"name": line["name"], "ok": False, "why": "outside the render"})
            continue
        lag, score = locate(segment, region)
        offset = (lag - pad) / rate
        ok = score >= 0.5 and abs(offset) <= 1 / fps
        rows.append({"name": line["name"], "ok": ok, "offset_ms": round(offset * 1000, 1), "match": round(score, 2)})
    return rows


# --- CLI --------------------------------------------------------------------


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("spectrum")
    p.add_argument("file")
    p.add_argument("--range", nargs=2, type=float)
    p = sub.add_parser("edges")
    p.add_argument("file")
    p.add_argument("times", nargs="+", type=float)
    p.add_argument("--search", type=float, default=0.6, help="seconds to look either side")
    p.add_argument("--above", type=float, default=20, help="dB over the noise floor that counts as speech")
    p = sub.add_parser("match-eq")
    p.add_argument("source")
    p.add_argument("out")
    p.add_argument("--reference", nargs="+", required=True)
    p.add_argument("--range", nargs=2, type=float, help="part of SOURCE to measure; all of it is treated")
    p.add_argument("--max-gain", type=float, default=16)
    p.add_argument("--highpass", type=float, default=80)
    p = sub.add_parser("check-fit")
    p.add_argument("render")
    p.add_argument("--source", required=True)
    p.add_argument("--report", required=True)
    p.add_argument("--render-start", type=int, required=True, help="timeline frame the render starts at")
    args = parser.parse_args()

    if args.command == "check-fit":
        render, rate = read_wav(args.render)
        source, source_rate = read_wav(args.source)
        if rate != source_rate:
            raise SystemExit(f"render is {rate} Hz, source is {source_rate} Hz: render at the source rate")
        with open(args.report) as f:
            rows = check_fit(render, source, rate, json.load(f), args.render_start)
        for row in rows:
            print(json.dumps(row, ensure_ascii=False))
        sys.exit(0 if all(row["ok"] for row in rows) else 1)

    x, rate = read_wav(args.source if args.command == "match-eq" else args.file)
    if args.command == "spectrum":
        a = analyze([cut(x, rate, args.range)], rate)
        show(args.file, a)
        for c, s, q in zip(CENTERS, a["speech"], a["silence"]):
            print(f"  {c:7.0f} Hz  speech {s:6.1f}  silence {q:6.1f}")
    elif args.command == "edges":
        for row in edges(x, rate, args.times, args.search, args.above):
            print(json.dumps(row))
    else:
        if os.path.exists(args.out):
            raise SystemExit(f"{args.out} exists; choose another name")
        signals = []
        for path in args.reference:
            y, reference_rate = read_wav(path)
            if reference_rate != rate:
                raise SystemExit(f"{path} is {reference_rate} Hz, source is {rate} Hz")
            signals.append(y)
        reference = analyze(signals, rate)
        out, r = match_eq(x, rate, reference, args.range, args.max_gain, args.highpass)
        write_wav(args.out, out, rate)
        show("reference", reference)
        show("before", r["before"])
        show("after", r["after"])
        left, was = difference(reference, r["after"]), difference(reference, r["before"])
        for c, v, w, g, e in zip(CENTERS, r["voiced"], was, r["gains"], left):
            print(f"  {c:7.0f} Hz  was {w:+6.1f}  eq {g:+6.1f}  left {e:+6.1f}" + ("" if v else "  (noise, not matched)"))
        voiced = r["voiced"]
        print(f"largest difference: {np.abs(was[voiced]).max():.1f} dB before, {np.abs(left[voiced]).max():.1f} dB after")
        print(f"level {r['level_db']:+.1f} dB, wrote {args.out}")


if __name__ == "__main__":
    main()
