<img width="1200" height="400" alt="logo" src="https://github.com/user-attachments/assets/170097d1-0ebe-4684-a2e6-22d17464bbda" />


Analyse des Rodelstarts mit Video und IMU: Die GUI trackt zwei ArUco-Marker am Schlitten im Video, liest die Daten eines Xsens/Movella-DOT-Sensors (CSV) und legt beide Signale automatisch auf eine gemeinsame Zeitachse.

---

## Quick Start

### 1. Umgebung einrichten (Windows)

Voraussetzung: Python 3.10 oder neuer (mit tkinter, ist im normalen Windows-Installer dabei).

```bat
git clone https://github.com/Fkaimci/project-luge-start.git
cd project-luge-start

python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

> **Wichtig:** Für die ArUco-Erkennung braucht es `opencv-contrib-python`, nicht das normale `opencv-python`. Steht so in `requirements.txt`. Wenn beide installiert sind, gibt es Konflikte (`cv2.aruco` fehlt). Dann:
> ```bat
> pip uninstall opencv-python opencv-contrib-python
> pip install opencv-contrib-python
> ```

macOS/Linux: statt `.venv\Scripts\activate` den Befehl `source .venv/bin/activate` verwenden.

### 2. Projekt starten

```bat
python main.py
```

1. Es öffnen sich nacheiander zwei Datei-Dialoge: zuerst das **Video** (`.mp4`, `.mov`, `.avi`), dann die **IMU-CSV** (Movella-Export).
   Zum Ausprobieren liegen Beispiel-Aufnahmen im Repo, z. B. `data/VIDEO/best_try_3.mov` + `data/CSV/best_try_3.csv`.
2. Im Tab **Measurement** auf **Analysieren** klicken. Das Video wird Frame für Frame getrackt (dauert etwas), danach erscheinen x und v untereinander auf einer Zeitachse, mit dem Sync-Event als Linie.
3. Optional Marker setzen (Klick in den Plot oder „Marker bei Videozeit“) und mit **Speichern** sichern.
4. Im Tab **Analysis** mit **Messung laden…** eine gespeicherte Messung öffnen (z. B. den Ordner `data/`, dort liegt eine Beispiel-Messung).

Keine eigenen Daten zur Hand? Testdaten mit bekannter Lösung erzeugen:

```bat
python fake_data.py
```

Das schreibt `data/fake/video.mp4` und `data/fake/imu.csv`, die man in `main.py` auswählen kann.

---

## Eine eigene Messung aufnehmen

Empfohlene Reihenfolge, damit die Synchronisation sicher klappt:

1. ArUco-Marker **ID 5 cm Kantenlänge** (Dictionary `DICT_6X6_250`, Vorlage: `marker_0.png` und `marker_1.png`) gut sichtbar seitlich am Schlitten anbringen.
2. **Zuerst die Xsens-Aufnahme** in der Movella-App starten.
3. Schlitten **1–2 s ruhig stehen lassen**.
4. **Dann die Kamera starten**: entweder extern (Handy, auch Slow-Motion geht) oder direkt in der GUI über **● Video aufnehmen…** (Webcam/USB-Kamera, Kamera-Nr. wählbar). Aufnahmen landen im Ordner `aufnahmen/`.
5. Start fahren.
6. **Kamera vor dem Xsens stoppen**, damit die IMU das ganze Video abdeckt.
7. CSV aus der Movella-App exportieren und zusammen mit dem Video in der GUI analysieren. Nach einer Aufnahme in der GUI wird direkt nach der passenden CSV gefragt.

---

## Wie die Synchronisation funktioniert

`sync.py` sucht automatisch **Zeitfaktor** und **Versatz** zwischen Video- und IMU-Uhr:

1. **Grob:** Der Video-Weg wird mit dem aus der IMU integrierten Weg korreliert, über viele Zeitfaktoren hinweg.
2. **Fein:** Umkehrpunkte im Video werden den Nulldurchgängen von v aus der IMU zugeordnet, dann wird eine Gerade durchgelegt.
3. **Exakt:** Das Sync-Event (letzte maximale Streckung vor dem Abstoß) wird genau auf den nächsten Nulldurchgang von v gelegt.
4. Beide Signale werden auf eine gemeinsame Zeitachse (Video-Uhr) resampled.

Passt die Korrelation nicht, fällt `sync.py` auf die einfache Variante zurück: Zeitfaktor 1, Versatz = Video-Event − IMU-Event.

Alle Werte in SI-Einheiten: `t` in s, Weg in m, `v` in m/s, `a` in m/s², `w` in rad/s.

---

## Projektstruktur

| Datei | Inhalt |
|---|---|
| `main.py` | Startpunkt: Datei-Dialoge, dann GUI |
| `GUI.py` | tkinter-GUI mit Tabs Measurement und Analysis, Video-Player, Live-Videoaufnahme |
| `pipeline.py` | `analyse(video, csv)`: verbindet Video, IMU und Sync. Die GUI ruft nur diese Funktion auf |
| `video.py` | ArUco-Tracking → Position x, y in Metern, Video-Event |
| `imu.py` | Movella-CSV lesen, a ohne Erdbeschleunigung, w in rad/s, v durch Integration, IMU-Event |
| `sync.py` | Zeitfaktor + Versatz schätzen, gemeinsame Zeitachse |
| `storage.py` | Messung speichern/laden (`video.mp4`, `signals.csv`, `meta.json`) |
| `fake_data.py` | Testvideo + Test-CSV mit bekannter Lösung |
| `check.py` | Prüft alle Teile gegen die Fake-Daten |
| `marker_0.png`, `marker_1.png` | ArUco-Marker zum Ausdrucken |
| `data/VIDEO`, `data/CSV` | Beispiel-Aufnahmen |
| `plots/` | Beispiel-Plots |

### Format einer gespeicherten Messung

```
<Ordner>/
├── video.mp4     Kopie des Videos
├── signals.csv   t,x,y,ax,ay,az,wx,wy,wz,v
└── meta.json     {"offset": ..., "markers": {"1st push": ...}}
```

---

## Tests

```bat
python check.py
```

Erzeugt die Fake-Daten und prüft Tracking, IMU, Sync, Speichern und den ganzen Ablauf. Jede Zeile sollte `OK` zeigen.

---

## Fehlerbehebung

| Problem | Lösung |
|---|---|
| `AttributeError: module 'cv2' has no attribute 'aruco'` | `opencv-contrib-python` statt `opencv-python` installieren (siehe oben) |
| „Analyse fehlgeschlagen“ | Marker-ID 0,1 und 5 cm prüfen, Marker müssen im Video gut sichtbar sein; CSV muss ein Movella-Export mit Spalte `SampleTimeFine` sein |
| Kamera lässt sich nicht öffnen | Im Aufnahme-Fenster eine andere Kamera-Nr. (0, 1, 2 …) probieren |
| Sync-Event fehlt oder ist falsch | Schlitten am Anfang länger ruhig halten, Reihenfolge Xsens → Kamera → Kamera stopp → Xsens stopp einhalten |

---

Projekt im Kurs Artificial Intelligence am MCI.

Verwendete Bibliotheken: OpenCV (ArUco), NumPy, SciPy, Matplotlib, tkinter.
