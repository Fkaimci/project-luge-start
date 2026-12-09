import os
import tkinter as tk
import urllib.request
from datetime import datetime
from tkinter import filedialog, messagebox, ttk

import cv2
import matplotlib
import numpy as np

matplotlib.use("TkAgg")
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg, NavigationToolbar2Tk
from matplotlib.figure import Figure

import fake_data as fd
from storage import load_run, save_run
from video import find_video_event

import threading
import time
from PIL import Image, ImageTk

# True: Fake-Daten benutzen (GUI ohne echtes Video/CSV testen).
USE_FAKE = False

AXIS_COLORS = ["tab:blue", "tab:orange", "tab:green"]





# Daten
def fake_analyse(video_path, imu_csv):
    """Macht dasselbe dict wie pipeline.analyse, aber aus den Fake-Daten."""
    video = fd.truth_video()
    imu = fd.truth_imu()
    t = video["t"]
    t_imu = imu["t"] + fd.TRUE_OFFSET          # IMU-Zeit auf die Video-Uhr schieben
    a = np.column_stack([np.interp(t, t_imu, imu["a"][:, k]) for k in range(3)])
    w = np.column_stack([np.interp(t, t_imu, imu["w"][:, k]) for k in range(3)])
    return {"t": t, "x": video["x"], "y": video["y"], "a": a, "w": w,
            "v": np.interp(t, t_imu, imu["v"]), "offset": fd.TRUE_OFFSET}


def get_sync_time(data):
    """Zeitpunkt des Sync-Events (Video-Uhr)"""
    if "event" in data:
        return data["event"]
    try:
        event = find_video_event(data["t"], data["x"])
    except (IndexError, ValueError):            # kein Event gefunden -> ohne rote Linie zeichnen
        return None
    t, v = data["t"], data["v"]
    i = np.where(np.sign(v[:-1]) * np.sign(v[1:]) < 0)[0]
    if len(i):
        crossings = t[i] - v[i] * (t[i + 1] - t[i]) / (v[i + 1] - v[i])
        nearest = crossings[np.argmin(np.abs(crossings - event))]
        if abs(nearest - event) < 1.0:
            return float(nearest)
    return event


def _start_value(values):
    """Wert am Anfang (erste gültige Samples), damit der Weg bei 0 beginnt."""
    ok = values[~np.isnan(values)]
    return ok[:5].mean() if len(ok) else 0.0


# Plots
def draw_signals(fig, canvas, data, markers, pose=None):
    """selben Zeitachse Rückgabe Liste der senkrechten Linien für die aktuelle Videozeit (eine pro Plot)."""
    fig.clear()
    rows = 3 if pose is not None else 2          # Weg + v (+ Pose)
    axes = fig.subplots(rows, 1, sharex=True)
    ax_pos, ax_v = axes[:2]
    t = data["t"]

    # Kamera: Weg in x und y ab Startposition
    ax_pos.plot(t, data["x"] - _start_value(data["x"]), color=AXIS_COLORS[0], label="x (Kamera)")
    ax_pos.plot(t, data["y"] - _start_value(data["y"]), color=AXIS_COLORS[1], label="y (Kamera)")
    ax_pos.set_ylabel("Weg [m]")

    # IMU: Geschwindigkeit
    ax_v.plot(t, data["v"], color="tab:purple", label="v_x (IMU)")
    ax_v.set_ylabel("v [m/s]")

    if pose is not None:
        ax_p = axes[2]
        for name, color in [("Knie", "tab:red"), ("Hüfte", "tab:brown"), ("Ellbogen", "tab:gray")]:
            ax_p.plot(pose["t"], pose[name], color=color, label=name)
        ax_p.set_ylabel("Winkel [°]")

    if pose is not None:
        ax_p = axes[4]
        for name, color in [("Knie", "tab:red"), ("Hüfte", "tab:brown"), ("Ellbogen", "tab:gray")]:
            ax_p.plot(pose["t"], pose[name], color=color, label=name)
        ax_p.set_ylabel("Winkel [°]")

    axes[-1].set_xlabel("Zeit [s] (Video-Uhr)")

    # Sync-Event (rot), Marker (grün), aktuelle Videozeit (schwarz)
    sync_time = get_sync_time(data)
    cursor_lines = []
    for ax in axes:
        if sync_time is not None:
            ax.axvline(sync_time, color="red", linestyle="--", linewidth=1)
        for time in markers.values():
            ax.axvline(time, color="green", linewidth=1.2)
        cursor_lines.append(ax.axvline(t[0], color="black", linewidth=1))
        ax.grid(alpha=0.3)
        ax.legend(loc="upper left", fontsize=7, ncol=3)
    for name, time in markers.items():          # Marker-Notiz unten in den ersten Plot schreiben
        ax_pos.annotate(name, (time, 0), xycoords=("data", "axes fraction"), xytext=(3, 4),
                        textcoords="offset points", color="green", fontsize=8)

    title = f"Versatz IMU -> Video: {data['offset']:.3f} s"
    if "scale" in data:
        title += f"   |   Zeitfaktor {data['scale']:.2f}"
    if sync_time is not None:
        title += f"   |   rot = Sync-Event ({sync_time:.2f} s)"
    title += "   |   grün = Marker   |   schwarz = Video"
    ax_pos.set_title(title, fontsize=9)
    fig.tight_layout()
    canvas.draw()
    return cursor_lines


def move_lines(state, canvas, t):
    """Schiebt die schwarzen Linien (aktuelle Videozeit) in allen Plots auf t."""
    for line in state["lines"]:
        line.set_xdata([t, t])
    canvas.draw_idle()

# Video-Panel: Bild, Slider, Play/Pause, Frame-Sprung

# Verbindungen zwischen den Pose-Punkten (MediaPipe-Nummern) für das Skelett
SKELETON = [(11, 12), (11, 13), (13, 15), (12, 14), (14, 16), (11, 23), (12, 24), (23, 24),
            (23, 25), (25, 27), (24, 26), (26, 28)]


class VideoPanel:
    """Zeigt ein Video in `parent`. seek(t) springt zur Zeit t [s]; on_seek(t) meldet jede neue Zeit."""

    def __init__(self, parent, video_path, on_seek=None):
        self.cap = cv2.VideoCapture(video_path)
        if not self.cap.isOpened():
            raise OSError(f"Video lässt sich nicht öffnen: {video_path}")
        self.fps = self.cap.get(cv2.CAP_PROP_FPS) or 30.0
        self.n_frames = int(self.cap.get(cv2.CAP_PROP_FRAME_COUNT))
        self.on_seek = on_seek
        self.parent = parent
        self.frame_nr = -1                       # welcher Frame gerade im Bild ist
        self.next_read = 0                       # welchen Frame cap.read() als Nächstes liefert
        self.playing = False
        self.pose_points = None                  # Liste: pro Frame (33, 2) Pixel oder None

        # Bild
        self.fig = Figure(figsize=(4, 2.6), dpi=100)
        self.ax = self.fig.add_axes([0, 0, 1, 0.92])
        self.ax.axis("off")
        self.image = None
        self.skeleton_lines = []
        self.canvas = FigureCanvasTkAgg(self.fig, master=parent)
        self.canvas.get_tk_widget().pack(fill="both", expand=True)

        # Slider in Sekunden
        duration = max(self.n_frames - 1, 0) / self.fps
        self.time_var = tk.DoubleVar(value=0.0)
        self.slider = tk.Scale(parent, from_=0, to=duration, resolution=0.001, orient=tk.HORIZONTAL,
                               variable=self.time_var, label="Zeit [s]",
                               command=lambda value: self.seek(float(value)))
        self.slider.pack(fill="x", padx=5)

        # Knöpfe: Frame zurück, Play, Frame vor
        row = tk.Frame(parent)
        row.pack(pady=3)
        tk.Button(row, text="◀ Frame", command=lambda: self.show_frame(self.frame_nr - 1)).pack(side="left")
        self.play_button = tk.Button(row, text="Play", width=6, command=self.toggle_play)
        self.play_button.pack(side="left", padx=3)
        tk.Button(row, text="Frame ▶", command=lambda: self.show_frame(self.frame_nr + 1)).pack(side="left")

        # Sprung zu einer Frame-Nummer
        jump = tk.Frame(parent)
        jump.pack(pady=(0, 5))
        tk.Label(jump, text="Frame:").pack(side="left")
        self.frame_var = tk.StringVar(value="0")
        entry = tk.Spinbox(jump, from_=0, to=max(self.n_frames - 1, 0), width=7, textvariable=self.frame_var,
                           command=self._jump_to_entry)
        entry.pack(side="left")
        entry.bind("<Return>", lambda event: self._jump_to_entry())
        tk.Button(jump, text="Springen", command=self._jump_to_entry).pack(side="left", padx=3)
        tk.Label(jump, text=f"von {self.n_frames} ({self.fps:.0f} fps)").pack(side="left")

        self.show_frame(0)

    #Bild holen und zeigen
    def show_frame(self, nr):
        nr = int(np.clip(nr, 0, max(self.n_frames - 1, 0)))
        if nr != self.next_read:                 # nur bei Sprüngen neu positionieren (der Reihe nach ist schneller)
            self.cap.set(cv2.CAP_PROP_POS_FRAMES, nr)
        ok, frame = self.cap.read()
        if not ok:
            return
        self.next_read = nr + 1
        self.frame_nr = nr
        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)     # OpenCV: BGR, Matplotlib: RGB
        if self.image is None:
            self.image = self.ax.imshow(rgb)
        else:
            self.image.set_data(rgb)
        self._draw_skeleton()
        t = nr / self.fps
        self.ax.set_title(f"Frame {nr}   t = {t:.3f} s", fontsize=9)
        self.canvas.draw_idle()

        self.time_var.set(round(t, 3))           # Slider und Eingabefeld mitziehen
        self.frame_var.set(str(nr))
        if self.on_seek is not None:
            self.on_seek(t)                      # z. B. schwarze Linie in den Plots

    def seek(self, t):
        """Springt zur Zeit t [s] (Video-Uhr = Zeitachse der synchronen Signale)."""
        nr = int(round(t * self.fps))
        if nr != self.frame_nr:
            self.show_frame(nr)

    def current_time(self):
        return self.frame_nr / self.fps

    def _jump_to_entry(self):
        try:
            self.show_frame(int(self.frame_var.get()))
        except ValueError:
            messagebox.showwarning("Frame", "Bitte eine ganze Zahl eingeben.")

    #Abspielen
    def toggle_play(self):
        self.playing = not self.playing
        self.play_button.config(text="Pause" if self.playing else "Play")
        if self.playing:
            self._play_step()

    def _play_step(self):
        if not self.playing:
            return
        if self.frame_nr >= self.n_frames - 1:   # Ende erreicht
            self.toggle_play()
            return
        self.show_frame(self.frame_nr + 1)
        self.parent.after(int(1000 / self.fps), self._play_step)

    #Pose-Skelett
    def set_pose(self, points):
        self.pose_points = points
        self._draw_skeleton()
        self.canvas.draw_idle()

    def _draw_skeleton(self):
        for line in self.skeleton_lines:
            line.remove()
        self.skeleton_lines = []
        if self.pose_points is None or not 0 <= self.frame_nr < len(self.pose_points):
            return
        p = self.pose_points[self.frame_nr]
        if p is None:
            return
        for i, j in SKELETON:
            self.skeleton_lines += self.ax.plot([p[i, 0], p[j, 0]], [p[i, 1], p[j, 1]], color="lime", lw=2)

    def close(self):
        self.playing = False
        self.cap.release()


def new_player(box, video_path, state, canvas, old_player):
    """Alten Player wegräumen und einen neuen in `box` bauen, der die Linien in `canvas` mitbewegt."""
    if old_player is not None:
        old_player.close()
    for widget in box.winfo_children():
        widget.destroy()
    return VideoPanel(box, video_path, on_seek=lambda t: move_lines(state, canvas, t))


# Pose Estimation
POSE_MODEL_URL = ("https://storage.googleapis.com/mediapipe-models/pose_landmarker/"
                  "pose_landmarker_lite/float16/latest/pose_landmarker_lite.task")
POSE_MODEL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "models", "pose_landmarker_lite.task")


def _angle(a, b, c):
    """Winkel bei Punkt b zwischen den Strecken b->a und b->c, in Grad."""
    ba, bc = a - b, c - b
    cos = np.dot(ba, bc) / (np.linalg.norm(ba) * np.linalg.norm(bc) + 1e-9)
    return np.degrees(np.arccos(np.clip(cos, -1, 1)))


def estimate_pose(video_path, progress=None):
    """Läuft einmal durchs Video und schätzt pro Frame die Körperpunkte (MediaPipe Pose).

    Rückgabe: {"t", "Knie", "Hüfte", "Ellbogen", "points"}
        Winkel in Grad (nan, wenn keine Person erkannt), points: pro Frame (33, 2) Pixel oder None.
    Es wird die Körperseite genommen, die die Kamera besser sieht.
    """
    import mediapipe as mp  
    from mediapipe.tasks.python import BaseOptions, vision

    if not os.path.exists(POSE_MODEL):           # Modell beim ersten Mal herunterladen (~6 MB)
        os.makedirs(os.path.dirname(POSE_MODEL), exist_ok=True)
        urllib.request.urlretrieve(POSE_MODEL_URL, POSE_MODEL)

    options = vision.PoseLandmarkerOptions(base_options=BaseOptions(model_asset_path=POSE_MODEL),
                                           running_mode=vision.RunningMode.VIDEO)
    cap = cv2.VideoCapture(video_path)
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    n_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    t, knee, hip, elbow, points = [], [], [], [], []
    with vision.PoseLandmarker.create_from_options(options) as landmarker:
        nr = 0
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            h, w = frame.shape[:2]
            image = mp.Image(image_format=mp.ImageFormat.SRGB, data=cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
            result = landmarker.detect_for_video(image, int(nr * 1000 / fps))
            t.append(nr / fps)
            if result.pose_landmarks:
                lm = result.pose_landmarks[0]
                p = np.array([[q.x * w, q.y * h] for q in lm])
                vis = np.array([q.visibility or 0 for q in lm])
                # linke Seite: Schulter 11, Ellbogen 13, Handgelenk 15, Hüfte 23, Knie 25, Knöchel 27
                # rechte Seite: jeweils +1
                s = 0 if vis[[11, 13, 23, 25]].sum() >= vis[[12, 14, 24, 26]].sum() else 1
                knee.append(_angle(p[23 + s], p[25 + s], p[27 + s]))
                hip.append(_angle(p[11 + s], p[23 + s], p[25 + s]))
                elbow.append(_angle(p[11 + s], p[13 + s], p[15 + s]))
                points.append(p)
            else:
                knee.append(np.nan); hip.append(np.nan); elbow.append(np.nan); points.append(None)
            nr += 1
            if progress is not None and nr % 10 == 0:
                progress(nr, n_frames)
    cap.release()
    return {"t": np.array(t), "Knie": np.array(knee), "Hüfte": np.array(hip),
            "Ellbogen": np.array(elbow), "points": points}


# Fenster
def unique_name(markers, name):
    """Gibt es die Marker-Notiz schon, wird ' (2)', ' (3)' ... angehängt."""
    new, k = name, 2
    while new in markers:
        new, k = f"{name} ({k})", k + 1
    return new


def fill_marker_list(listbox, markers):
    listbox.delete(0, tk.END)
    for name, time in sorted(markers.items(), key=lambda item: item[1]):
        listbox.insert(tk.END, f"{time:7.3f} s   {name}")

# Video live aufnehmen (Webcam / angeschlossene Kamera)
def open_recorder(window, on_done):
    rec = tk.Toplevel(window)
    rec.title("Video aufnehmen")
    rec.geometry("760x620")
    rec.transient(window)

    state = {"cap": None, "writer": None, "running": False, "recording": False,
             "frame": None, "n": 0, "t_start": 0.0, "path": None, "thread": None, "photo": None}

    top = tk.Frame(rec)
    top.pack(fill="x", padx=10, pady=5)
    tk.Label(top, text="Kamera Nr.:").pack(side="left")
    cam_var = tk.StringVar(value="0")
    tk.Spinbox(top, from_=0, to=5, width=4, textvariable=cam_var).pack(side="left")
    tk.Label(rec, text="Tipp: zuerst die IMU-Aufnahme in der Movella-App starten, dann hier aufnehmen.\n"
                       "Den ArUco-Marker (ID 0, 5 cm) gut sichtbar am Schlitten anbringen.",
             justify="left", fg="gray30").pack(anchor="w", padx=10)

    preview = tk.Label(rec, bg="black")
    preview.pack(fill="both", expand=True, padx=10, pady=5)
    info = tk.StringVar(value="Kamera wird geöffnet ...")
    tk.Label(rec, textvariable=info, anchor="w").pack(fill="x", padx=10)
    row = tk.Frame(rec)
    row.pack(pady=8)

    def reader():
        """Läuft im Hintergrund: Bild holen, beim Aufnehmen in die Datei schreiben."""
        while state["running"]:
            ok, frame = state["cap"].read()
            if not ok:
                time.sleep(0.01)
                continue
            if state["recording"] and state["writer"] is not None:
                state["writer"].write(frame)
                state["n"] += 1
            state["frame"] = frame

    def open_camera():
        close_camera()
        cap = cv2.VideoCapture(int(cam_var.get()))
        if not cap.isOpened():
            info.set(f"Kamera {cam_var.get()} lässt sich nicht öffnen. Andere Nummer probieren.")
            return
        state["cap"], state["running"] = cap, True
        state["thread"] = threading.Thread(target=reader, daemon=True)
        state["thread"].start()
        info.set(f"Kamera {cam_var.get()} offen. 'Aufnahme starten' drücken.")

    def close_camera():
        state["running"] = False
        if state["thread"] is not None:
            state["thread"].join(timeout=1)
        if state["cap"] is not None:
            state["cap"].release()
        state.update(cap=None, thread=None, frame=None)

    def show_preview():
        """Alle 30 ms das neueste Bild anzeigen (verkleinert)."""
        if not rec.winfo_exists():
            return
        frame = state["frame"]
        if frame is not None:
            h, w = frame.shape[:2]
            k = min(720 / w, 440 / h)
            small = cv2.resize(frame, (int(w * k), int(h * k)))
            if state["recording"]:
                cv2.circle(small, (20, 20), 8, (0, 0, 255), -1)      # roter Punkt = es wird aufgenommen
                secs = time.time() - state["t_start"]
                cv2.putText(small, f"REC {secs:5.1f} s", (35, 27), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 0, 255), 2)
            rgb = cv2.cvtColor(small, cv2.COLOR_BGR2RGB)
            state["photo"] = ImageTk.PhotoImage(Image.fromarray(rgb))  # Referenz merken, sonst verschwindet das Bild
            preview.config(image=state["photo"])
        rec.after(30, show_preview)

    def start_recording():
        if state["cap"] is None or state["frame"] is None:
            messagebox.showwarning("Keine Kamera", "Es kommt noch kein Bild von der Kamera.", parent=rec)
            return
        os.makedirs("aufnahmen", exist_ok=True)
        path = os.path.abspath(os.path.join("aufnahmen", datetime.now().strftime("Aufnahme_%Y-%m-%d_%H-%M-%S.mp4")))
        h, w = state["frame"].shape[:2]
        fps = state["cap"].get(cv2.CAP_PROP_FPS)
        fps = fps if 1 < fps < 300 else 30.0      # Webcams melden oft 0 -> 30 annehmen
        state["writer"] = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"mp4v"), fps, (w, h))
        state.update(path=path, n=0, t_start=time.time(), recording=True)
        start_button.config(state="disabled")
        stop_button.config(state="normal")
        info.set(f"Aufnahme läuft ({w}x{h}, {fps:.0f} fps) ... -> {path}")

    def stop_recording():
        if not state["recording"]:
            return
        state["recording"] = False
        time.sleep(0.05)                           # letztes Bild fertig schreiben lassen
        state["writer"].release()
        state["writer"] = None
        secs = time.time() - state["t_start"]
        real_fps = state["n"] / secs if secs > 0 else 0
        start_button.config(state="normal")
        stop_button.config(state="disabled")
        info.set(f"Gespeichert: {state['n']} Bilder in {secs:.1f} s (echt {real_fps:.1f} fps).")
        # Hinweis: Weicht die echte Bildrate von der in der Datei ab, gleicht sync.py das über den
        # Zeitfaktor automatisch aus (wie bei Slow-Motion).
        if messagebox.askyesno("Aufnahme fertig", f"Video gespeichert:\n{state['path']}\n\n"
                               "Dieses Video jetzt für die Analyse verwenden?", parent=rec):
            path = state["path"]
            on_close()
            on_done(path)

    def on_close():
        if state["recording"]:
            stop_recording_silent()
        close_camera()
        rec.destroy()

    def stop_recording_silent():
        state["recording"] = False
        time.sleep(0.05)
        if state["writer"] is not None:
            state["writer"].release()
            state["writer"] = None

    tk.Button(row, text="Kamera öffnen", command=open_camera).pack(side="left", padx=3)
    start_button = tk.Button(row, text="● Aufnahme starten", fg="red", command=start_recording)
    start_button.pack(side="left", padx=3)
    stop_button = tk.Button(row, text="■ Stopp", command=stop_recording, state="disabled")
    stop_button.pack(side="left", padx=3)
    tk.Button(row, text="Schließen", command=on_close).pack(side="left", padx=3)
    rec.protocol("WM_DELETE_WINDOW", on_close)

    open_camera()
    show_preview()


def create_gui(video_path, imu_csv):
    window = tk.Tk()
    window.title("Luge Start: Video + IMU")
    window.geometry("1400x900")

    notebook = ttk.Notebook(window)
    notebook.pack(fill="both", expand=True, padx=10, pady=10)
    measurement_tab = ttk.Frame(notebook)
    analysis_tab = ttk.Frame(notebook)
    notebook.add(measurement_tab, text="Measurement")
    notebook.add(analysis_tab, text="Analysis")

    #dicts
    files = {"video": video_path, "imu": imu_csv}
    meas = {"data": None, "markers": {}, "lines": [], "player": None}
    ana = {"data": None, "markers": {}, "lines": [], "player": None, "video": None, "pose": None}

    # Measurement-Tab
    files_text = tk.StringVar()

    def show_files():
        files_text.set(f"Video: {files['video']}\nIMU:   {files['imu']}")

    show_files()
    tk.Label(measurement_tab, textvariable=files_text, justify="left", anchor="w").pack(fill="x", padx=10, pady=5)

    buttons = tk.Frame(measurement_tab)
    buttons.pack(fill="x", padx=10)
    status = tk.StringVar(value="'Analysieren' startet Tracking, IMU-Auswertung und Synchronisation.")
    tk.Label(measurement_tab, textvariable=status, anchor="w", relief="sunken").pack(fill="x", side="bottom")

    body = tk.PanedWindow(measurement_tab, orient=tk.HORIZONTAL, sashrelief=tk.RAISED)
    body.pack(fill="both", expand=True, padx=10, pady=5)
    plot_frame = tk.Frame(body)
    side_frame = tk.Frame(body, width=430)
    body.add(plot_frame, stretch="always")
    body.add(side_frame, stretch="never")

    fig = Figure(figsize=(9, 7), dpi=100)
    canvas = FigureCanvasTkAgg(fig, master=plot_frame)
    NavigationToolbar2Tk(canvas, plot_frame).update()       # Zoom/Verschieben/Bild speichern
    canvas.get_tk_widget().pack(fill="both", expand=True)

    video_box = tk.LabelFrame(side_frame, text="Synchrones Video")
    video_box.pack(fill="both", expand=True)
    tk.Label(video_box, text="Erscheint nach 'Analysieren'").pack(pady=20)

    #Marker-Bereich
    marker_box = tk.LabelFrame(side_frame, text="Marker (werden mitgespeichert)")
    marker_box.pack(fill="x", pady=(5, 0))
    tk.Label(marker_box, text="Notiz:").grid(row=0, column=0, sticky="w", padx=5)
    marker_name = tk.StringVar(value="1st push on the ice")
    tk.Entry(marker_box, textvariable=marker_name, width=30).grid(row=0, column=1, columnspan=2, sticky="we", padx=5)

    click_mode = tk.StringVar(value="video")
    tk.Label(marker_box, text="Klick in den Plot:").grid(row=1, column=0, sticky="w", padx=5)
    tk.Radiobutton(marker_box, text="Video springt hin", variable=click_mode, value="video").grid(
        row=1, column=1, sticky="w")
    tk.Radiobutton(marker_box, text="Marker setzen", variable=click_mode, value="marker").grid(
        row=1, column=2, sticky="w")

    marker_list = tk.Listbox(marker_box, height=5)
    marker_list.grid(row=2, column=0, columnspan=3, sticky="we", padx=5, pady=3)
    marker_buttons = tk.Frame(marker_box)
    marker_buttons.grid(row=3, column=0, columnspan=3, pady=(0, 5))
    marker_box.columnconfigure(1, weight=1)

    def redraw_measurement():
        meas["lines"] = draw_signals(fig, canvas, meas["data"], meas["markers"])
        if meas["player"] is not None:
            move_lines(meas, canvas, meas["player"].current_time())
        fill_marker_list(marker_list, meas["markers"])

    def add_marker(time):
        if meas["data"] is None:
            return
        name = marker_name.get().strip()
        if not name:
            messagebox.showwarning("Notiz fehlt", "Bitte zuerst eine Notiz für den Marker eingeben.")
            return
        name = unique_name(meas["markers"], name)
        meas["markers"][name] = round(float(time), 3)
        redraw_measurement()
        status.set(f"Marker '{name}' bei {time:.3f} s gesetzt.")

    def add_marker_at_video():
        if meas["player"] is not None:
            add_marker(meas["player"].current_time())

    def delete_marker():
        selection = marker_list.curselection()
        if selection:
            name = marker_list.get(selection[0]).split(" s   ", 1)[1]
            meas["markers"].pop(name, None)
            redraw_measurement()

    def on_marker_select(event):
        selection = marker_list.curselection()
        if selection and meas["player"] is not None:
            meas["player"].seek(float(marker_list.get(selection[0]).split(" s", 1)[0]))

    marker_list.bind("<Double-Button-1>", on_marker_select)
    tk.Button(marker_buttons, text="Marker bei Videozeit", command=add_marker_at_video).pack(side="left")
    tk.Button(marker_buttons, text="Marker löschen", command=delete_marker).pack(side="left", padx=5)

    #Buttons oben
    def choose_files():
        video = filedialog.askopenfilename(title="Video wählen",
                                           filetypes=[("Video", "*.mp4 *.mov *.avi"), ("Alle Dateien", "*.*")])
        if not video:
            return
        csv = filedialog.askopenfilename(title="IMU-CSV wählen",
                                         filetypes=[("CSV", "*.csv"), ("Alle Dateien", "*.*")])
        if not csv:
            return
        files["video"], files["imu"] = video, csv
        show_files()
        status.set("Neue Dateien gewählt. Bitte 'Analysieren' klicken.")

    def on_analyse():
        status.set("Analysiere ... (Video wird Frame für Frame getrackt, das dauert etwas)")
        window.config(cursor="watch")
        window.update()                          # Text sofort zeigen, bevor die Analyse rechnet
        try:
            if USE_FAKE:
                data = fake_analyse(files["video"], files["imu"])
            else:
                from pipeline import analyse
                data = analyse(files["video"], files["imu"])
            meas["data"] = data
            meas["markers"] = {}
            meas["player"] = new_player(video_box, files["video"], meas, canvas, meas["player"])
        except Exception as e:
            messagebox.showerror("Analyse fehlgeschlagen", f"{type(e).__name__}: {e}")
            status.set("Analyse fehlgeschlagen. Dateien prüfen (Marker-ID 0, 5 cm; Movella-CSV).")
            return
        finally:
            window.config(cursor="")
        redraw_measurement()
        status.set(f"Analyse fertig: Zeitfaktor {data.get('scale', 1):.2f} (1 = normales Video, ~4 = Slow-Motion), "
                   f"Versatz IMU -> Video = {data['offset']:.3f} s, "
                   f"{len(data['t'])} Samples von {data['t'][0]:.2f} bis {data['t'][-1]:.2f} s.")

    def on_plot_click(event):
        # event.xdata ist die Zeit an der Klickstelle
        if meas["data"] is None or event.xdata is None or event.inaxes is None:
            return
        if canvas.toolbar is not None and canvas.toolbar.mode:   # Zoom/Pan aktiv -> Klick nicht verwenden
            return
        if click_mode.get() == "marker":
            add_marker(event.xdata)
        elif meas["player"] is not None:
            meas["player"].seek(event.xdata)

    canvas.mpl_connect("button_press_event", on_plot_click)

    def on_save():
        if meas["data"] is None:
            messagebox.showwarning("Keine Daten", "Bitte zuerst 'Analysieren' klicken.")
            return
        save_window = tk.Toplevel(window)
        save_window.title("Messung speichern")
        save_window.geometry("480x210")
        save_window.transient(window)

        # Vorschlag für den Namen
        name = tk.StringVar(value=datetime.now().strftime("Messung_%Y-%m-%d_%H-%M-%S"))
        base_folder = tk.StringVar(value=os.path.abspath("messungen"))

        tk.Label(save_window, text="Name der Messung").pack(anchor="w", padx=10, pady=(10, 0))
        tk.Entry(save_window, textvariable=name, width=40).pack(fill="x", padx=10)
        tk.Label(save_window, text="Speichern in Ordner").pack(anchor="w", padx=10, pady=(10, 0))
        folder_row = tk.Frame(save_window)
        folder_row.pack(fill="x", padx=10)
        tk.Label(folder_row, textvariable=base_folder, anchor="w").pack(side="left", fill="x", expand=True)

        def choose_folder():
            path = filedialog.askdirectory(title="Ordner wählen", parent=save_window)
            if path:
                base_folder.set(path)

        def do_save():
            run_name = name.get().strip()
            if not run_name:
                messagebox.showwarning("Name fehlt", "Bitte einen Namen eingeben.", parent=save_window)
                return
            folder = os.path.join(base_folder.get(), run_name)
            if os.path.exists(folder):
                messagebox.showwarning("Gibt es schon", f"'{run_name}' gibt es schon.\nBitte anderen Namen wählen.",
                                       parent=save_window)
                return
            save_run(folder, meas["data"], files["video"], meas["markers"])
            save_window.destroy()
            status.set(f"Gespeichert in {folder} (Video, Signale, Versatz, {len(meas['markers'])} Marker)")

        tk.Button(folder_row, text="Ändern…", command=choose_folder).pack(side="right")
        tk.Button(save_window, text="Speichern", command=do_save).pack(pady=15)

    def on_recorded(path):
        files["video"] = path
        csv = filedialog.askopenfilename(title="IMU-CSV zu dieser Aufnahme wählen",
                                             filetypes=[("CSV", "*.csv"), ("Alle Dateien", "*.*")])
        if csv:
            files["imu"] = csv
        show_files()
        status.set("Aufnahme übernommen. Bitte 'Analysieren' klicken.")

    tk.Button(buttons, text="Dateien wählen…", command=choose_files).pack(side="left")
    tk.Button(buttons, text="● Video aufnehmen…", command=lambda: open_recorder(window, on_recorded)).pack(side="left", padx=(5, 0))
    tk.Button(buttons, text="Analysieren", command=on_analyse).pack(side="left", padx=5)
    tk.Button(buttons, text="Speichern", command=on_save).pack(side="left")

    # Analysis-Tab
    load_row = tk.Frame(analysis_tab)
    load_row.pack(fill="x", padx=10, pady=5)
    run_info = tk.StringVar(value="Noch keine Messung geladen.")

    body2 = tk.PanedWindow(analysis_tab, orient=tk.HORIZONTAL, sashrelief=tk.RAISED)
    body2.pack(fill="both", expand=True, padx=10, pady=5)
    plot_frame2 = tk.Frame(body2)
    side_frame2 = tk.Frame(body2, width=430)
    body2.add(plot_frame2, stretch="always")
    body2.add(side_frame2, stretch="never")

    fig2 = Figure(figsize=(9, 7), dpi=100)
    canvas2 = FigureCanvasTkAgg(fig2, master=plot_frame2)
    NavigationToolbar2Tk(canvas2, plot_frame2).update()
    canvas2.get_tk_widget().pack(fill="both", expand=True)

    video_box2 = tk.LabelFrame(side_frame2, text="Video-Player (Klick in den Plot = hinspringen)")
    tk.Label(video_box2, text="Erst eine Messung laden").pack(pady=20)

    info_box = tk.LabelFrame(side_frame2, text="Marker der Messung (Doppelklick = hinspringen)")
    marker_list2 = tk.Listbox(info_box, height=4)
    marker_list2.pack(fill="x", padx=5, pady=3)

    pose_box = tk.LabelFrame(side_frame2, text="Pose Estimation")
    show_skeleton = tk.BooleanVar(value=True)
    pose_status = tk.StringVar(value="Gelenkwinkel (Knie, Hüfte, Ellbogen) aus dem Video schätzen.")

    def redraw_analysis():
        ana["lines"] = draw_signals(fig2, canvas2, ana["data"], ana["markers"], ana["pose"])
        if ana["player"] is not None:
            move_lines(ana, canvas2, ana["player"].current_time())

    def on_load():
        folder = filedialog.askdirectory(title="Gespeicherte Messung wählen")
        if not folder:
            return
        try:
            data, saved_video, saved_markers = load_run(folder)
            ana.update(data=data, markers=saved_markers, video=saved_video, pose=None)
            ana["player"] = new_player(video_box2, saved_video, ana, canvas2, ana["player"])
        except (OSError, ValueError, KeyError) as e:
            messagebox.showerror("Laden fehlgeschlagen", f"Keine gespeicherte Messung in\n{folder}\n\n{e}")
            return
        redraw_analysis()
        fill_marker_list(marker_list2, saved_markers)
        run_info.set(f"{os.path.basename(folder)}   |   Versatz {data['offset']:.3f} s   |   "
                     f"Dauer {data['t'][-1] - data['t'][0]:.2f} s   |   "
                     f"v_max (IMU) {np.nanmax(data['v']):.2f} m/s   |   {len(saved_markers)} Marker")
        pose_status.set("Gelenkwinkel (Knie, Hüfte, Ellbogen) aus dem Video schätzen.")

    def on_marker2_select(event):
        selection = marker_list2.curselection()
        if selection and ana["player"] is not None:
            ana["player"].seek(float(marker_list2.get(selection[0]).split(" s", 1)[0]))

    marker_list2.bind("<Double-Button-1>", on_marker2_select)

    def on_plot2_click(event):
        # Klick in den Plot -> Video springt an diese Zeit, Linie zeigt die Stelle
        if ana["player"] is None or event.xdata is None or event.inaxes is None:
            return
        if canvas2.toolbar is not None and canvas2.toolbar.mode:
            return
        ana["player"].seek(event.xdata)

    canvas2.mpl_connect("button_press_event", on_plot2_click)

    def on_toggle_skeleton():
        if ana["player"] is not None:
            points = ana["pose"]["points"] if ana["pose"] is not None and show_skeleton.get() else None
            ana["player"].set_pose(points)

    def on_pose():
        if ana["video"] is None:
            messagebox.showwarning("Keine Messung", "Bitte zuerst eine Messung laden.")
            return
        try:
            import mediapipe
        except ImportError:
            messagebox.showerror("mediapipe fehlt", "Für Pose Estimation bitte installieren:\n\npip install mediapipe")
            return

        def progress(nr, total):
            pose_status.set(f"Pose: Frame {nr} von {total} ...")
            window.update()

        window.config(cursor="watch")
        try:
            ana["pose"] = estimate_pose(ana["video"], progress)
        except Exception as e:
            messagebox.showerror("Pose Estimation fehlgeschlagen", f"{type(e).__name__}: {e}")
            pose_status.set("Pose Estimation fehlgeschlagen.")
            return
        finally:
            window.config(cursor="")
        found = sum(p is not None for p in ana["pose"]["points"])
        pose_status.set(f"Person in {found} von {len(ana['pose']['points'])} Frames erkannt.")
        redraw_analysis()
        on_toggle_skeleton()

    tk.Button(pose_box, text="Pose schätzen", command=on_pose).pack(side="left", padx=5, pady=3)
    tk.Checkbutton(pose_box, text="Skelett im Video", variable=show_skeleton,
                   command=on_toggle_skeleton).pack(side="left")
    # Reihenfolge: zuerst die Teile unten festmachen, dann bekommt das Video den restlichen Platz
    tk.Label(side_frame2, textvariable=pose_status, anchor="w", wraplength=420, justify="left").pack(
        side="bottom", fill="x")
    pose_box.pack(side="bottom", fill="x", pady=(5, 0))
    info_box.pack(side="bottom", fill="x", pady=(5, 0))
    video_box2.pack(fill="both", expand=True)

    tk.Button(load_row, text="Messung laden…", command=on_load).pack(side="left")
    tk.Label(load_row, textvariable=run_info, anchor="w").pack(side="left", padx=10)

    window.mainloop()
