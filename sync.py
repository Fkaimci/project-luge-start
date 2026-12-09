"""Sync: Video und IMU auf eine Zeitachse.                 Gehört: Franka

Schnittstelle (nicht ändern ohne Absprache):
    synchronize(video, imu) -> {"t", "x", "y", "a", "w", "v", "offset"}
        video, imu: dicts aus video.track_video / imu.load_imu
        offset [s]: so viel wird zur IMU-Zeit addiert
        alle Signale auf derselben Zeitachse t (nur der Bereich, wo beide Daten haben)

Idee des Kunden: Event im Video = Event in der IMU. Nur verschieben, Form bleibt.
Vorlage: mci-luge-start/sync.py (resample_to_common_time).
"""
import numpy as np

from imu import find_imu_event
from video import find_video_event
from scipy.signal import correlate, find_peaks 


SCALES = np.geomspace(0.25, 10, 400)   # welche Zeitfaktoren grob durchprobiert werden
MIN_OVERLAP = 0.5                      # mind. so viel vom kürzeren Signal muss sich überlappen


def _resample(t_new, t_old, values):
    """np.interp für 1 Spalte oder mehrere Spalten (a, w haben 3)"""
    values = np.asarray(values, float)
    if values.ndim == 1:
        return np.interp(t_new, t_old, values)
    return np.column_stack([np.interp(t_new, t_old, values[:, k]) for k in range(values.shape[1])])


def _fill_nan(t, x):
    """Lücken (Frames ohne Marker) linear füllen, damit man rechnen kann"""
    ok = ~np.isnan(x)
    return np.interp(t, t[ok], x[ok])


def _smooth(x, n):
    """Gleitender Mittelwert über n Samples (Rauschen im Video-Weg raus)"""
    if n < 2:
        return x
    pad = np.pad(x, n // 2, mode="edge")
    return np.convolve(pad, np.ones(n) / n, mode="valid")[:len(x)]


def _imu_position(t, v):
    """Weg aus v (Trapezregel). Nur für die Form, der Absolutwert ist egal"""
    return np.concatenate([[0.0], np.cumsum((v[1:] + v[:-1]) / 2 * np.diff(t))])


def _ncc(a, b, min_overlap):
    """Korrelation von a und b für jede Verschiebung (schnell über FFT).
    r[k] gehört zur Verschiebung k - (len(b) - 1): b[j] liegt auf a[j + k - (len(b)-1)]."""
    ones_a, ones_b = np.ones_like(a), np.ones_like(b)
    n = np.round(correlate(ones_a, ones_b, method="fft"))
    sa, sb = correlate(a, ones_b, method="fft"), correlate(ones_a, b, method="fft")
    saa, sbb = correlate(a * a, ones_b, method="fft"), correlate(ones_a, b * b, method="fft")
    sab = correlate(a, b, method="fft")
    with np.errstate(divide="ignore", invalid="ignore"):
        cov = sab - sa * sb / n
        var = (saa - sa ** 2 / n) * (sbb - sb ** 2 / n)
        r = cov / np.sqrt(var)
    r[(n < min_overlap) | ~np.isfinite(r) | (var <= 1e-12)] = 0
    return r


def estimate_scale_offset(t_vid, x_vid, t_imu, v_imu):
    """Schritt 1 (grob): bester Faktor und Versatz, sodass der IMU-Weg zum Video-Weg passt.
    Rückgabe: (scale, offset, r)  mit r = Korrelation (1 = perfekt, Vorzeichen egal)."""
    dt = np.median(np.diff(t_vid))
    a = _smooth(_fill_nan(t_vid, x_vid), 5)
    a = np.interp(np.arange(t_vid[0], t_vid[-1], dt), t_vid, a)
    pos = _imu_position(t_imu, v_imu)
    best = (1.0, 0.0, 0.0)
    for s in SCALES:
        tb = np.arange(0, s * (t_imu[-1] - t_imu[0]), dt)
        if len(tb) < 10:
            continue
        b = np.interp(tb, s * (t_imu - t_imu[0]), pos)
        r = np.abs(_ncc(a, b, MIN_OVERLAP * min(len(a), len(b))))
        k = int(np.argmax(r))
        if r[k] > best[2]:
            lag = k - (len(b) - 1)
            best = (s, t_vid[0] + lag * dt - s * t_imu[0], r[k])
    return best


def _video_turning_points(t, x):
    """Zeiten aller deutlichen Maxima und Minima des Video-Wegs."""
    xs = _smooth(_fill_nan(t, x), max(3, int(round(0.2 / np.median(np.diff(t))))))  # ~0,2 s glätten
    prom = 0.15 * (np.nanmax(xs) - np.nanmin(xs))                                   # nur echte Umkehrpunkte
    idx = np.concatenate([find_peaks(xs, prominence=prom)[0], find_peaks(-xs, prominence=prom)[0]])
    return np.sort(t[idx])


def _zero_crossings(t, v):
    """Alle Zeitpunkte, an denen v das Vorzeichen wechselt (linear interpoliert)"""
    i = np.where(np.sign(v[:-1]) * np.sign(v[1:]) < 0)[0]
    return t[i] - v[i] * (t[i + 1] - t[i]) / (v[i + 1] - v[i])


def _refine(turns, crossings_imu, scale, offset, tol):
    """Schritt 2 (fein): Paare (Video-Umkehrpunkt, IMU-Nulldurchgang) -> Gerade durchlegen."""
    pairs = []
    for tv in turns:
        mapped = scale * crossings_imu + offset
        if len(mapped) == 0:
            break
        j = int(np.argmin(np.abs(mapped - tv)))
        if abs(mapped[j] - tv) < tol:
            pairs.append((crossings_imu[j], tv))
    if len(pairs) >= 3:
        ti, tv = np.array(pairs).T
        new_scale, new_offset = np.polyfit(ti, tv, 1)
        if 0.8 * scale < new_scale < 1.25 * scale:      # nur annehmen, wenn es zur groben Schätzung passt
            return new_scale, new_offset
    return scale, offset


def synchronize(video, imu):
    t_vid, x_vid = np.asarray(video["t"], float), np.asarray(video["x"], float)
    t_imu, v_imu = np.asarray(imu["t"], float), np.asarray(imu["v"], float)

    # 1) grob: Faktor + Versatz über Korrelation der Wege
    scale, offset, r = estimate_scale_offset(t_vid, x_vid, t_imu, v_imu)
    if r < 0.5:
        # Wege passen nicht zusammen -> wie bisher: normales Video, nur über die Events verschieben
        scale, offset = 1.0, find_video_event(t_vid, x_vid) - find_imu_event(t_imu, v_imu)

    # 2) fein: Umkehrpunkte im Video <-> Nulldurchgänge von v
    crossings = _zero_crossings(t_imu, v_imu)
    turns = _video_turning_points(t_vid, x_vid)
    scale, offset = _refine(turns, crossings, scale, offset, tol=0.4 * scale)
    scale, offset = _refine(turns, crossings, scale, offset, tol=0.15 * scale)

    # 3) exakt: Sync-Event (letzte max. Streckung) genau auf den nächsten Nulldurchgang von v legen
    event = find_video_event(t_vid, x_vid)
    if len(crossings):
        mapped = scale * crossings + offset
        j = int(np.argmin(np.abs(mapped - event)))
        if abs(mapped[j] - event) < 0.3 * scale:
            offset += event - mapped[j]

    # 4) gemeinsame Zeitachse (Video-Uhr), nur wo beide Daten haben, Schritt = die feinere der beiden
    t_imu_v = scale * t_imu + offset
    start, end = max(t_vid[0], t_imu_v[0]), min(t_vid[-1], t_imu_v[-1])
    if end <= start:
        raise ValueError("Video und IMU überlappen nach dem Synchronisieren nicht")
    dt = min(np.median(np.diff(t_vid)), np.median(np.diff(t_imu_v)))
    t = np.arange(start, end + dt / 2, dt)
    t = t[t <= end]

    return {
        "t": t,
        "x": _resample(t, t_vid, x_vid),
        "y": _resample(t, t_vid, video["y"]),
        "a": _resample(t, t_imu_v, imu["a"]),
        "w": _resample(t, t_imu_v, imu["w"]),
        "v": _resample(t, t_imu_v, v_imu),
        "offset": float(offset),
        "scale": float(scale),
        "event": float(event),
    }