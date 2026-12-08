"""IMU: Movella/Xsens-DOT-Daten -> a, w, v.               Gehört: Franka

Schnittstelle (nicht ändern ohne Absprache):
    iter_imu(source)      -> liefert pro Sample (t, a, w)   t [s], a (3,) [m/s²], w (3,) [rad/s]
    load_imu(csv_path)    -> {"t", "a", "w", "v"}   a, w: (n, 3), v: (n,) Geschwindigkeit in x [m/s]
    find_imu_event(t, v)  -> Zeitpunkt [s] des Umkehrpunkts (v ≈ 0)
"""
import csv

import numpy as np

REST_S = 0.25        # s: so lange steht der Schlitten am Anfang still -> daraus die Erdbeschleunigung schätzen


def _read_rows(csv_path):
    """Liest die Movella-CSV. Echte Exporte haben oben ein paar Info-Zeilen (DeviceTag, Firmware ...),
    deshalb suchen wir zuerst die Kopfzeile, in der 'SampleTimeFine' steht."""
    with open(csv_path, newline="", encoding="utf-8-sig") as f:
        reader = csv.reader(f)
        header = None
        for row in reader:
            names = [c.strip() for c in row]
            if "SampleTimeFine" in names:
                header = names
                break
        if header is None:
            raise ValueError(f"{csv_path}: keine Kopfzeile mit 'SampleTimeFine' gefunden")

        rows = []
        for row in reader:
            if not row or len(row) < len(header):
                continue                              # leere/kaputte Zeile überspringen
            try:
                rows.append([float(c) if c.strip() else np.nan for c in row[:len(header)]])
            except ValueError:
                continue                              # Textzeile mitten in der Datei
    return header, np.array(rows)


def iter_imu(source):
    header, rows = _read_rows(source)
    col = {name: i for i, name in enumerate(header)}

    # ---------- Zeit: µs -> s, bei 0 starten ----------
    # SampleTimeFine ist ein 32-bit-Zähler und springt nach ~71 min wieder auf 0 -> Sprünge zurück reparieren
    # Movella schreibt als erste Zeile oft nur Nullen für Acc/Gyr (Sensor noch nicht bereit) -> weglassen,
    # sonst ist die geschätzte Erdbeschleunigung falsch und v driftet.
    acc_cols = [col[n] for n in ("FreeAcc_X", "FreeAcc_Y", "FreeAcc_Z", "Acc_X", "Acc_Y", "Acc_Z") if n in col]
    rows = rows[np.any(rows[:, acc_cols] != 0, axis=1)]

    t_us = rows[:, col["SampleTimeFine"]].copy()
    jumps = np.diff(t_us) < 0
    t_us[1:] += np.cumsum(jumps) * 2 ** 32
    t = (t_us - t_us[0]) / 1e6

    # ---------- Beschleunigung ohne Erdbeschleunigung ----------
    if "FreeAcc_X" in col:
        # Movella rechnet die Erdbeschleunigung schon selbst heraus ("free acceleration")
        a = rows[:, [col["FreeAcc_X"], col["FreeAcc_Y"], col["FreeAcc_Z"]]]
    else:
        # Rohe Beschleunigung: am Anfang steht der Sensor still, dort misst er nur die Erdbeschleunigung.
        # Diesen Vektor ziehen wir überall ab (funktioniert auch, wenn der Sensor etwas schief montiert ist).
        a = rows[:, [col["Acc_X"], col["Acc_Y"], col["Acc_Z"]]]
        rest = t < REST_S
        g = np.nanmean(a[rest], axis=0) if rest.any() else np.array([0.0, 0.0, 9.81])
        a = a - g

    # ---------- Drehrate: deg/s -> rad/s ----------
    w = np.radians(rows[:, [col["Gyr_X"], col["Gyr_Y"], col["Gyr_Z"]]])

    for ti, ai, wi in zip(t, a, w):
        yield ti, ai, wi


def integrate_velocity(t, a_x):
    """v aus a: Trapezregel (Mittelwert von zwei Nachbar-Samples mal Zeitschritt), Start bei v = 0."""
    t, a_x = np.asarray(t, float), np.asarray(a_x, float)
    a_x = np.nan_to_num(a_x)                         # fehlende Samples zählen als 0
    dv = (a_x[1:] + a_x[:-1]) / 2 * np.diff(t)
    return np.concatenate([[0.0], np.cumsum(dv)])


def load_imu(csv_path):
    """Ganze Datei auf einmal: sammelt iter_imu ein und rechnet v dazu."""
    t, a, w = [], [], []
    for ti, ai, wi in iter_imu(csv_path):
        t.append(ti); a.append(ai); w.append(wi)
    t, a, w = np.array(t), np.array(a), np.array(w)
    return {"t": t, "a": a, "w": w, "v": integrate_velocity(t, a[:, 0])}


def find_imu_event(t, v):
    """Umkehrpunkt direkt vor dem Abstoß: der letzte Wechsel von v < 0 (zurück) auf v >= 0 (vor)
    vor dem Maximum der Geschwindigkeit. Nicht irgendeine Nullstelle, sondern die letzte vor dem Abstoß."""
    t, v = np.asarray(t, float), np.asarray(v, float)
    if v[np.argmax(np.abs(v))] < 0:                  # Sensor andersherum montiert -> Vorzeichen drehen
        v = -v
    push = np.argmax(v)                              # Abstoß: hier ist der Schlitten am schnellsten
    vor = v[:push + 1]
    wechsel = np.where((vor[:-1] < 0) & (vor[1:] >= 0))[0]
    if len(wechsel) == 0:
        raise ValueError("kein Umkehrpunkt (v von - nach +) vor dem Abstoß gefunden")
    i = wechsel[-1]
    # genau zwischen den zwei Samples die Nullstelle suchen (lineare Interpolation)
    return float(t[i] + (0 - v[i]) * (t[i + 1] - t[i]) / (v[i + 1] - v[i]))
