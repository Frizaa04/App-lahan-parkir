"""
Backend Parkir Cerdas - Flask + OpenCV + SQLite
Jalankan:  python app.py   lalu buka http://localhost:5000
Dependensi: pip install flask opencv-python requests
"""
import os
import sqlite3
import threading
import time
from datetime import datetime

import cv2
import requests
from flask import Flask, Response, jsonify, render_template_string, request

# ================== KONFIGURASI ==================
ESP32_IP = "10.209.2.85"
CAM_URL = "http://10.209.2.21:8080/video"
KAPASITAS = 5
JARAK_DETEKSI_CM = 15      # kendaraan dianggap ada jika jarak < ini (sesuaikan di maket)
KONFIRMASI_BACA = 3        # jumlah pembacaan beruntun agar dianggap valid (anti-noise)
POLL_INTERVAL = 0.15       # detik
DELAY_FOTO = 20            # detik setelah kejadian
DB_PATH = "parkir.db"
SNAP_DIR = os.path.join("static", "snapshots")
# =================================================

os.makedirs(SNAP_DIR, exist_ok=True)
app = Flask(__name__)
ESP = f"http://{ESP32_IP}"

lock = threading.Lock()
state = {
    "terpakai": 0,
    "a": None, "b": None,
    "esp_online": False,
    "cam_online": False,
    "log": [],              # log singkat untuk dashboard
}


# ---------------- DATABASE ----------------
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS events(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            waktu TEXT NOT NULL,
            jenis TEXT NOT NULL,          -- MASUK / KELUAR
            terpakai INTEGER NOT NULL,
            foto TEXT                     -- diisi setelah snapshot (20 dtk kemudian)
        )""")
        row = c.execute("SELECT terpakai FROM events ORDER BY id DESC LIMIT 1").fetchone()
        if row:                           # pulihkan hitungan setelah restart
            state["terpakai"] = min(row["terpakai"], KAPASITAS)


def catat_event(jenis, terpakai):
    waktu = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with db() as c:
        cur = c.execute("INSERT INTO events(waktu, jenis, terpakai) VALUES(?,?,?)",
                        (waktu, jenis, terpakai))
        return cur.lastrowid


def log(msg):
    line = f"{datetime.now():%H:%M:%S} {msg}"
    print(line)
    with lock:
        state["log"] = ([line] + state["log"])[:20]


# ---------------- KAMERA ----------------
class Kamera:
    """Thread pembaca frame terus-menerus supaya buffer tidak basi;
    snapshot hanya menyimpan frame terakhir (tanpa deteksi objek)."""

    def __init__(self, url):
        self.url = url
        self.frame = None
        self.flock = threading.Lock()
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            cap = cv2.VideoCapture(self.url)
            if not cap.isOpened():
                state["cam_online"] = False
                time.sleep(3)
                continue
            state["cam_online"] = True
            while True:
                ok, f = cap.read()
                if not ok:
                    break
                with self.flock:
                    self.frame = f
            cap.release()
            state["cam_online"] = False
            time.sleep(2)

    def ambil(self):
        with self.flock:
            return None if self.frame is None else self.frame.copy()


kamera = Kamera(CAM_URL)


def ambil_snapshot(event_id):
    frame = kamera.ambil()
    if frame is None:
        log(f"Snapshot event #{event_id} gagal: kamera offline")
        return
    nama = f"event_{event_id}_{datetime.now():%Y%m%d_%H%M%S}.jpg"
    cv2.imwrite(os.path.join(SNAP_DIR, nama), frame, [cv2.IMWRITE_JPEG_QUALITY, 85])
    with db() as c:
        c.execute("UPDATE events SET foto=? WHERE id=?", (nama, event_id))
    log(f"Snapshot tersimpan: {nama}")


def jadwalkan_snapshot(event_id):
    t = threading.Timer(DELAY_FOTO, ambil_snapshot, args=(event_id,))
    t.daemon = True
    t.start()


# ---------------- KOMUNIKASI ESP32 ----------------
def esp_get(path, timeout=2):
    try:
        r = requests.get(ESP + path, timeout=timeout)
        r.raise_for_status()
        return r.json()
    except Exception:
        return None


def sinkron_slot():
    """Kirim slot_terpakai ke ESP32 (retry 3x)."""
    for _ in range(3):
        if esp_get(f"/set_slot?val={state['terpakai']}"):
            return True
        time.sleep(0.2)
    log("PERINGATAN: sinkron slot ke ESP32 gagal")
    return False


def buka_palang():

    def _kirim():
        r = esp_get("/buka_palang", timeout=3)
        log("Perintah buka palang " + ("TERKIRIM" if r else "GAGAL (ESP32 tidak merespons)"))
    threading.Thread(target=_kirim, daemon=True).start()


# ---------------- LOOP DETEKSI ----------------
def adalah_kendaraan(jarak):
    return jarak is not None and 0 < jarak < JARAK_DETEKSI_CM


def loop_sensor():
    hit = {"a": 0, "b": 0}      # hitungan beruntun ada kendaraan
    clear = {"a": 0, "b": 0}    # hitungan beruntun kosong
    armed = {"a": True, "b": True}

    while True:
        data = esp_get("/sensor")
        if data is None:
            state["esp_online"] = False
            time.sleep(1)
            continue
        state["esp_online"] = True
        state["a"], state["b"] = data.get("a"), data.get("b")

        for k in ("a", "b"):
            if adalah_kendaraan(data.get(k)):
                hit[k] += 1; clear[k] = 0
            else:
                clear[k] += 1; hit[k] = 0

            # re-arm hanya setelah sensor kosong beberapa kali (1 kendaraan = 1 kejadian)
            if not armed[k] and clear[k] >= KONFIRMASI_BACA * 2:
                armed[k] = True

            if armed[k] and hit[k] >= KONFIRMASI_BACA:
                armed[k] = False
                if k == "a":
                    proses_masuk()
                else:
                    proses_keluar()

        time.sleep(POLL_INTERVAL)


def proses_masuk():
    with lock:
        if state["terpakai"] >= KAPASITAS:
            penuh = True
        else:
            penuh = False
            state["terpakai"] += 1
            n = state["terpakai"]
    if penuh:
        log("Kendaraan terdeteksi di pintu masuk, tetapi parkiran PENUH - palang tetap tertutup")
        return
    sinkron_slot()
    buka_palang()
    eid = catat_event("MASUK", n)
    jadwalkan_snapshot(eid)
    log(f"MASUK  -> terpakai {n}/{KAPASITAS}")


def proses_keluar():
    with lock:
        if state["terpakai"] <= 0:
            kosong = True
        else:
            kosong = False
            state["terpakai"] -= 1
            n = state["terpakai"]
    if kosong:
        log("Sensor keluar aktif tetapi hitungan sudah 0 - diabaikan")
        return
    sinkron_slot()
    eid = catat_event("KELUAR", n)
    jadwalkan_snapshot(eid)
    log(f"KELUAR -> terpakai {n}/{KAPASITAS}")


# ---------------- ROUTES ----------------
HTML = """
<!doctype html><html lang="id"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Parkir Cerdas</title>
<style>
 body{font-family:system-ui,sans-serif;margin:0;background:#f3f4f6;color:#111}
 header{background:#1f2937;color:#fff;padding:14px 20px;font-size:18px}
 main{max-width:1100px;margin:auto;padding:16px;display:grid;gap:16px;grid-template-columns:1fr 1fr}
 @media(max-width:800px){main{grid-template-columns:1fr}}
 .card{background:#fff;border-radius:10px;padding:16px;box-shadow:0 1px 3px #0002}
 .full{grid-column:1/-1}
 .slots{display:flex;gap:8px;margin:10px 0}
 .slot{flex:1;height:48px;border-radius:8px;background:#22c55e;color:#fff;display:flex;align-items:center;justify-content:center;font-weight:600}
 .slot.p{background:#ef4444}
 .big{font-size:42px;font-weight:700}
 img.live{width:100%;border-radius:8px;background:#000}
 table{width:100%;border-collapse:collapse;font-size:14px}
 th,td{padding:6px 8px;border-bottom:1px solid #e5e7eb;text-align:left}
 td img{height:56px;border-radius:4px}
 .b{padding:2px 8px;border-radius:99px;font-size:12px;color:#fff}
 .MASUK{background:#2563eb}.KELUAR{background:#d97706}
 .dot{display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:4px}
 pre{background:#111;color:#9ca3af;padding:10px;border-radius:8px;font-size:12px;max-height:160px;overflow:auto;margin:0}
 button{padding:6px 12px;border:0;border-radius:6px;background:#374151;color:#fff;cursor:pointer}
</style></head><body>
<header>🅿️ Dashboard Parkir Cerdas</header>
<main>
 <div class="card">
  <div>Terpakai</div><div class="big"><span id="terpakai">-</span> / <span id="kap">-</span></div>
  <div class="slots" id="slots"></div>
  <div>Sisa slot: <b id="sisa">-</b></div>
  <p>
   <span class="dot" id="espdot"></span>ESP32 &nbsp;
   <span class="dot" id="camdot"></span>Kamera<br>
   Sensor A: <b id="sa">-</b> cm &nbsp; Sensor B: <b id="sb">-</b> cm
  </p>
  <button onclick="koreksi()">Koreksi jumlah manual</button>
 </div>
 <div class="card"><img class="live" src="/video_feed" alt="Live kamera"></div>
 <div class="card full"><b>Log</b><pre id="log"></pre></div>
 <div class="card full"><b>Riwayat Kejadian</b>
  <table><thead><tr><th>Waktu</th><th>Kejadian</th><th>Terpakai</th><th>Foto</th></tr></thead>
  <tbody id="rows"></tbody></table></div>
</main>
<script>
async function refresh(){
  try{
    const s=await (await fetch('/api/status')).json();
    terpakai.textContent=s.terpakai; kap.textContent=s.kapasitas;
    sisa.textContent=s.kapasitas-s.terpakai;
    sa.textContent=s.a??'-'; sb.textContent=s.b??'-';
    espdot.style.background=s.esp_online?'#22c55e':'#ef4444';
    camdot.style.background=s.cam_online?'#22c55e':'#ef4444';
    slots.innerHTML=Array.from({length:s.kapasitas},(_,i)=>
      `<div class="slot ${i<s.terpakai?'p':''}">${i+1}</div>`).join('');
    log.textContent=s.log.join('\\n');
    const h=await (await fetch('/api/history')).json();
    rows.innerHTML=h.map(r=>`<tr><td>${r.waktu}</td>
      <td><span class="b ${r.jenis}">${r.jenis}</span></td><td>${r.terpakai}</td>
      <td>${r.foto?`<a href="/static/snapshots/${r.foto}" target="_blank"><img src="/static/snapshots/${r.foto}"></a>`:'<i>menunggu foto…</i>'}</td></tr>`).join('');
  }catch(e){}
}
async function koreksi(){
  const v=prompt('Jumlah terpakai yang benar (0-'+kap.textContent+'):');
  if(v===null)return;
  await fetch('/api/koreksi?val='+encodeURIComponent(v),{method:'POST'});
  refresh();
}
setInterval(refresh,1500); refresh();
</script></body></html>
"""


@app.route("/")
def index():
    return render_template_string(HTML)


@app.route("/api/status")
def api_status():
    with lock:
        return jsonify({**{k: state[k] for k in
                           ("terpakai", "a", "b", "esp_online", "cam_online", "log")},
                        "kapasitas": KAPASITAS})


@app.route("/api/history")
def api_history():
    with db() as c:
        rows = c.execute("SELECT * FROM events ORDER BY id DESC LIMIT 50").fetchall()
    return jsonify([dict(r) for r in rows])


@app.route("/api/koreksi", methods=["POST"])
def api_koreksi():
    """Koreksi manual jika hitungan meleset (mis. sensor salah baca)."""
    try:
        v = int(request.args.get("val", ""))
    except ValueError:
        return jsonify(ok=False, err="val harus angka"), 400
    if not 0 <= v <= KAPASITAS:
        return jsonify(ok=False, err="di luar rentang"), 400
    with lock:
        state["terpakai"] = v
    sinkron_slot()
    log(f"Koreksi manual -> terpakai {v}/{KAPASITAS}")
    return jsonify(ok=True, terpakai=v)


def mjpeg():
    while True:
        f = kamera.ambil()
        if f is not None:
            f = cv2.resize(f, (640, int(640 * f.shape[0] / f.shape[1])))
            ok, buf = cv2.imencode(".jpg", f, [cv2.IMWRITE_JPEG_QUALITY, 70])
            if ok:
                yield (b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + buf.tobytes() + b"\r\n")
        time.sleep(0.1)  # ~10 fps untuk dashboard, ringan untuk laptop


@app.route("/video_feed")
def video_feed():
    return Response(mjpeg(), mimetype="multipart/x-mixed-replace; boundary=frame")


if __name__ == "__main__":
    init_db()
    sinkron_slot()  # sinkronkan nilai pulihan ke ESP32 saat start
    threading.Thread(target=loop_sensor, daemon=True).start()
    app.run(host="0.0.0.0", port=5000, threaded=True, debug=False)