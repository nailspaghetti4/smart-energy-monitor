import math
import re
import subprocess
import threading
import time
from collections import deque
from flask import Flask, jsonify, render_template
import spidev

app = Flask(__name__)

# --- ค่าพารามิเตอร์ระบบ (Calibration & Constants) ---
SPI_BUS = 0
SPI_DEVICE = 0          # CE0 (GPIO 8)
ADC_CHANNEL = 0         # CH0 ของ MCP3008
V_REF = 3.3             # แรงดันอ้างอิง 3.3V
ADC_MAX = 1024.0        # ความละเอียด 10-bit (0-1023)
SENSOR_RATIO = 10.0     # SCT-013 รุ่น 10A / 1V
MAINS_VOLTAGE = 220.0   # แรงดันไฟบ้าน 220V
SAMPLE_WINDOW = 0.40    # สุ่มเก็บคลื่น 0.40 วินาที (20 ลูกคลื่นที่ 50Hz)
NOISE_CUTOFF = 0.055    # ตัดสัญญาณรบกวนต่ำกว่า 0.055A (~12W)
EMA_ALPHA = 0.25        # ค่าความไวของตัวกรอง EMA (0.25 ใหม่ + 0.75 เก่า)

# --- ตัวแปรสถานะส่วนกลาง (Shared State) ---
state_lock = threading.Lock()
sensor_data = {
    "current": 0.0,
    "watts": 0.0,
    "peak_surge": 0.0,
    "energy_kwh": 0.0,
    "midpoint": 512,
    "session_start": time.time(),
    "history": deque([0.0] * 120, maxlen=120),  # เก็บย้อนหลัง 60 วินาที (ทุก 0.5s)
    "tunnel_url": ""
}


def init_spi():
    spi = spidev.SpiDev()
    spi.open(SPI_BUS, SPI_DEVICE)
    spi.max_speed_hz = 1000000  # 1 MHz
    spi.mode = 0
    return spi


def read_adc(spi, channel):
    resp = spi.xfer2([1, (8 + channel) << 4, 0])
    return ((resp[1] & 3) << 8) + resp[2]


def sensor_worker():
    """อ่านค่าจาก MCP3008 คำนวณ True RMS, กรอง EMA และสะสมหน่วยไฟฟ้า"""
    spi = init_spi()
    i_prev = 0.0
    last_calc_time = time.time()
    last_history_push = time.time()

    while True:
        samples = []
        t_start = time.time()

        # เก็บตัวอย่างคลื่น AC เป็นเวลา 0.40 วินาที
        while (time.time() - t_start) < SAMPLE_WINDOW:
            samples.append(read_adc(spi, ADC_CHANNEL))

        now = time.time()
        dt = now - last_calc_time
        last_calc_time = now

        if not samples:
            continue

        # คำนวณจุดกึ่งกลาง (1.65V DC Offset ~ 506-512) และค่า True RMS
        midpoint = sum(samples) / len(samples)
        sum_sq = sum((s - midpoint) ** 2 for s in samples)
        adc_rms = math.sqrt(sum_sq / len(samples))

        # แปลงเป็นกระแสไฟฟ้า (A) และตัด Noise พื้นฐาน
        i_rms = (adc_rms / ADC_MAX) * V_REF * SENSOR_RATIO
        if i_rms < NOISE_CUTOFF:
            i_rms = 0.0

        # กรองสัญญาณด้วย Exponential Moving Average (EMA)
        i_smooth = (EMA_ALPHA * i_rms) + ((1.0 - EMA_ALPHA) * i_prev)
        if i_rms == 0.0 and i_smooth < NOISE_CUTOFF:
            i_smooth = 0.0
        i_prev = i_smooth

        watts = MAINS_VOLTAGE * i_smooth

        with state_lock:
            sensor_data["current"] = round(i_smooth, 2)
            sensor_data["watts"] = round(watts, 1)
            sensor_data["midpoint"] = int(round(midpoint))

            if watts > sensor_data["peak_surge"]:
                sensor_data["peak_surge"] = round(watts, 1)

            # สะสมพลังงานไฟฟ้า (kWh)
            sensor_data["energy_kwh"] += (watts / 1000.0) * (dt / 3600.0)

            # อัปเดตกราฟทุก 0.5 วินาที
            if (now - last_history_push) >= 0.5:
                sensor_data["history"].append(round(watts, 1))
                last_history_push = now


def cloudflare_worker():
    """เปิด Cloudflare Tunnel อัตโนมัติและดึงลิงก์ .trycloudflare.com"""
    while True:
        try:
            proc = subprocess.Popen(
                ["cloudflared", "tunnel", "--url", "http://localhost:5000"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True
            )
            for line in proc.stdout:
                match = re.search(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com", line)
                if match:
                    with state_lock:
                        sensor_data["tunnel_url"] = match.group(0)
            proc.wait()
        except Exception:
            pass
        time.sleep(5)


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/data")
def get_data():
    with state_lock:
        elapsed = int(time.time() - sensor_data["session_start"])
        return jsonify({
            "current": sensor_data["current"],
            "watts": sensor_data["watts"],
            "peak_surge": sensor_data["peak_surge"],
            "energy_kwh": round(sensor_data["energy_kwh"], 5),
            "midpoint": sensor_data["midpoint"],
            "elapsed_seconds": elapsed,
            "history": list(sensor_data["history"]),
            "tunnel_url": sensor_data["tunnel_url"]
        })


@app.route("/api/reset", methods=["POST"])
def reset_data():
    with state_lock:
        sensor_data["peak_surge"] = 0.0
        sensor_data["energy_kwh"] = 0.0
        sensor_data["session_start"] = time.time()
    return jsonify({"status": "ok"})


if __name__ == "__main__":
    threading.Thread(target=sensor_worker, daemon=True).start()
    threading.Thread(target=cloudflare_worker, daemon=True).start()
    app.run(host="0.0.0.0", port=5000, debug=False)