import network
import socket
import time
import machine
import config
import json
import struct
import os
from machine import Pin, PWM
import dht
from hardware.led import RgbLed
from hardware.rfid_reader import RfidReader
from hardware.sensors import LightSensor

# ==================== 連線模式 (wifi / ble) ====================
# 模式存在 mode.txt，切換後會自動重開機。
# 兩種模式都在同一個網頁(index.html)裡切換，不需要實體按鈕。
MODE_FILE = "mode.txt"
MODE_BTN_PIN = None       # 沒有按鈕就維持 None；若外接按鈕(接 GND)，填腳位即可，長按 2 秒切換
# 安全網: 藍牙模式下若超過這個時間「完全沒有人連上」，自動回到 WiFi (0 = 關閉)
BLE_IDLE_RETURN_MS = 0

WIFI_SSID = "124"
WIFI_PASSWORD = "5201314aa"
AP_SSID = "LD2410-Fall"   # 連不上路由器時，自動改開熱點
AP_PASSWORD = "12345678"  # 至少 8 個字元
BLE_NAME = "LD2410-Fall"


def load_mode():
    try:
        with open(MODE_FILE) as f:
            m = f.read().strip()
        return m if m in ("wifi", "ble") else "wifi"
    except OSError:
        return "wifi"


def switch_mode(m):
    try:
        with open(MODE_FILE, "w") as f:
            f.write(m)
    except OSError as e:
        print("寫入 mode.txt 失敗:", e)
        return
    print("切換模式 ->", m, "，重新開機")
    time.sleep_ms(300)
    machine.reset()


run_mode = load_mode()

# ==================== 看門狗 ====================
wdt = None


def feed():
    if wdt:
        wdt.feed()


def nap(ms):
    """可餵狗的睡眠"""
    while ms > 0:
        step = min(ms, 100)
        time.sleep_ms(step)
        feed()
        ms -= step


# ==================== 全局狀態 ====================
buffer = b""
uart = None
latest_distance = 0
latest_state = "none"
move_energy = [0] * 9
static_energy = [0] * 9
is_fall_detected = False
last_beep_time = 0
dist_history = []

# ---------- 數值平滑參數 ----------
DIST_WINDOW = 3        # 距離取最近幾筆的中位數
DIST_ALPHA = 0.7       # 距離指數平滑 (越大越即時)
DIST_JUMP = 30         # 距離變化超過此值(cm)視為真的移動，直接跟上
ENERGY_ALPHA = 0.7     # 圖表能量平滑
FALL_ALPHA = 0.5       # 跌倒判斷用的運動能量平滑 (擋掉單幀雜訊)
HOLD_MS = 800          # 目標短暫消失時，保留上一個距離多久
smooth_dist = 0
no_target_since = 0
move_smooth = 0

# ---------- 跌倒偵測參數 ----------
# 流程: 衝擊(短暫高能量動作) -> 動作驟停 -> 持續靜止確認 -> 警報 -> 持續動作才解除
# 展示時想快一點，可把 CONFIRM_STILL_MS 改成 8000
IMPACT_ENERGY = 70       # 運動能量 >= 此值視為「大動作」
QUIET_ENERGY = 25        # 運動能量 <= 此值視為「動作停止」
BURST_MIN_MS = 400       # 大動作最短持續時間
BURST_MAX_MS = 2500      # 超過此時間 = 走路/運動，不算跌倒
CONFIRM_STILL_MS = 20000 # 衝擊後需持續靜止多久才發警報
RECOVER_ENERGY = 40      # 運動能量 >= 此值視為「有在動」
RECOVER_MS = 1500        # 確認期間持續動作多久就取消
RECOVER_GAP_MS = 600     # 動作中斷短於此時間不重新計時 (容許掉幀)
ALARM_CLEAR_MS = 3000    # 警報中持續動作多久才解除
LOST_CANCEL_MS = 3000    # 確認期間目標消失多久就取消
ALARM_LOST_MS = 5000     # 警報中目標消失多久就解除
# 舊規則: 距離 < LOW_THRESHOLD cm 持續 CONFIRM_MS 就警報 (誤報多，預設關閉)
NEAR_RULE = False
LOW_THRESHOLD = 50
CONFIRM_MS = 1000

fall_stage = 0           # 0 監控中, 1 疑似跌倒確認中, 2 警報中
burst_start = 0
still_t0 = 0
recover_t0 = 0
gap_t0 = 0
lost_t0 = 0
prev_raw_e = 0
near_start = 0
near_alarm = False

is_engine_mode = True
current_baud = 256000

# 雷達硬體真實參數 (LD2410 共 9 個距離門: 0~8, 每門 0.75m)
radar_params = {
    "moving_rg": 8,
    "motionless_rg": 8,
    "delay_s": 3,
    "move_sens": [50] * 9,
    "static_sens": [50] * 9,
}


# ==================== 硬體初始化 ====================
def init_uart(baudrate):
    global uart, buffer
    if uart:
        uart.deinit()
    uart = machine.UART(config.RADAR_UART_ID, baudrate=baudrate,
                        tx=Pin(config.RADAR_UART_TX_PIN),
                        rx=Pin(config.RADAR_UART_RX_PIN),
                        rxbuf=2048)
    buffer = b""


init_uart(256000)
# ==================== 舊專案硬體初始化 ====================
rgb_led = None
light_sensor = None
rfid_reader = None
rfid_uid = ""

if run_mode == "wifi":
    try:
        rgb_led = RgbLed()
        rgb_led.on(7)
    except Exception as e:
        print("LED 初始化失敗:", e)
    try:
        light_sensor = LightSensor()
    except Exception as e:
        print("光敏初始化失敗:", e)
    try:
        rfid_reader = RfidReader()
    except Exception as e:
        print("RFID 初始化失敗:", e)
# ==================== 溫濕度初始化 ====================
dht_sensor = None
latest_temp = 0
latest_humi = 0

if run_mode == "wifi":
    try:
        dht_sensor = dht.DHT11(Pin(config.DHT11_PIN))
        print("✅ 溫濕度感測器初始化成功")
    except Exception as e:
        print("❌ 溫濕度感測器初始化失敗:", e)

buzzer = PWM(Pin(config.BUZZER_PIN))
buzzer.duty(0)

mode_btn = None
if MODE_BTN_PIN is not None:
    try:
        mode_btn = Pin(MODE_BTN_PIN, Pin.IN, Pin.PULL_UP)
    except Exception:
        mode_btn = None
btn_t0 = 0

# ==================== 雷達命令層 ====================
CMD_HEAD = b'\xfd\xfc\xfb\xfa'
CMD_TAIL = b'\x04\x03\x02\x01'
ALL_GATES = b'\xff\xff\xff\xff'


def _frame(cmd, value=b''):
    data = struct.pack('<H', cmd) + value
    return CMD_HEAD + struct.pack('<H', len(data)) + data + CMD_TAIL


def _wait_ack(cmd, timeout_ms=800):
    """等待指定命令的 ACK，回傳從命令字開始的資料 (含 status)，逾時回傳 None"""
    want = cmd | 0x0100
    buf = b""
    t0 = time.ticks_ms()
    while time.ticks_diff(time.ticks_ms(), t0) < timeout_ms:
        feed()
        if uart.any():
            buf += uart.read()
            while True:
                i = buf.find(CMD_HEAD)
                if i < 0:
                    buf = buf[-3:]
                    break
                if len(buf) < i + 6:
                    buf = buf[i:]
                    break
                ln = buf[i + 4] | (buf[i + 5] << 8)
                end = i + 6 + ln + 4
                if len(buf) < end:
                    buf = buf[i:]
                    break
                data = buf[i + 6:i + 6 + ln]
                buf = buf[end:]
                if len(data) >= 2 and (data[0] | (data[1] << 8)) == want:
                    return data
        time.sleep_ms(10)
    return None


def send_cmd(cmd, value=b'', timeout_ms=800):
    global buffer
    buffer = b""
    while uart.any():
        uart.read()
    uart.write(_frame(cmd, value))
    return _wait_ack(cmd, timeout_ms)


def _ok(ack):
    return ack is not None and len(ack) >= 4 and ack[2] == 0 and ack[3] == 0


def enter_config():
    return _ok(send_cmd(0x00FF, b'\x01\x00'))


def with_config(fn, *args):
    """進入設定模式 -> 執行 fn -> 離開設定模式"""
    if not enter_config():
        nap(100)
        if not enter_config():
            print("❌ 無法進入雷達設定模式")
            return None
    try:
        return fn(*args)
    finally:
        send_cmd(0x00FE)
        fall_soft_reset()  # 設定期間沒在收資料，避免跌倒計時被誤算


def _set_engine(enable):
    return _ok(send_cmd(0x0062 if enable else 0x0063))


def set_engine_mode(enable):
    return bool(with_config(_set_engine, enable))


def _read_params():
    ack = send_cmd(0x0061)
    if not _ok(ack) or len(ack) < 28 or ack[4] != 0xAA:
        return False
    radar_params["moving_rg"] = ack[6]
    radar_params["motionless_rg"] = ack[7]
    radar_params["move_sens"] = list(ack[8:17])
    radar_params["static_sens"] = list(ack[17:26])
    radar_params["delay_s"] = ack[26] | (ack[27] << 8)
    return True


def read_radar_params():
    ok = bool(with_config(_read_params))
    if ok:
        print("📡 讀取成功", radar_params)
    else:
        print("❌ 讀取雷達參數失敗")
    return ok


def _clamp(v, lo, hi):
    return max(lo, min(hi, int(v)))


def _write_sens_gate(gate, m, s):
    """gate=None 代表所有距離門"""
    g = ALL_GATES if gate is None else struct.pack('<I', gate)
    val = (struct.pack('<H', 0) + g +
           struct.pack('<HI', 1, m) +
           struct.pack('<HI', 2, s))
    return _ok(send_cmd(0x0064, val))


def _apply_config(m, s, d, ms, ss):
    val = (struct.pack('<HI', 0, m) +
           struct.pack('<HI', 1, s) +
           struct.pack('<HI', 2, d))
    if not _ok(send_cmd(0x0060, val)):
        return False
    radar_params["moving_rg"], radar_params["motionless_rg"], radar_params["delay_s"] = m, s, d
    if ms is not None and ss is not None:
        if not _write_sens_gate(None, ms, ss):
            return False
        _read_params()
    return True


def _apply_sens_all(ms, ss):
    if not _write_sens_gate(None, ms, ss):
        return False
    _read_params()
    return True


def set_sensitivity_all(ms, ss):
    ms = _clamp(ms, 1, 100)
    ss = _clamp(ss, 1, 100)
    ok = bool(with_config(_apply_sens_all, ms, ss))
    print("✅ 靈敏度寫入成功 (運動 %d / 靜止 %d)" % (ms, ss) if ok else "❌ 靈敏度寫入失敗")
    return ok


def set_radar_params(moving_rg, motionless_rg, delay_s, ms=None, ss=None):
    m = _clamp(moving_rg, 2, 8)
    s = _clamp(motionless_rg, 2, 8)
    d = _clamp(delay_s, 0, 65535)
    if ms is not None and ss is not None:
        ms = _clamp(ms, 1, 100)
        ss = _clamp(ss, 1, 100)
    ok = bool(with_config(_apply_config, m, s, d, ms, ss))
    print("✅ 基本參數寫入成功" if ok else "❌ 基本參數寫入失敗")
    return ok


def _apply_adv(m_list, s_list):
    """逐門寫入；靜止第 0、1 門雷達可能不收非 0 值，被拒絕就改寫 0 並繼續"""
    fail = 0
    for i in range(9):
        ok = _write_sens_gate(i, m_list[i], s_list[i])
        if not ok and i < 2:
            ok = _write_sens_gate(i, m_list[i], 0)
        if not ok:
           fail += 1
            print("⚠️ 距離門", i, "寫入失敗")
    _read_params()  # 讀回雷達真實值
    return fail <= 2


def set_advanced_sensitivity(m_list, s_list):
    m_list = [_clamp(x, 0, 100) for x in m_list]
    s_list = [_clamp(x, 0, 100) for x in s_list]
    while len(m_list) < 9:
        m_list.append(m_list[-1])
    while len(s_list) < 9:
        s_list.append(s_list[-1])
    ok = bool(with_config(_apply_adv, m_list, s_list))
    print("✅ 進階靈敏度寫入成功" if ok else "❌ 進階靈敏度寫入失敗")
    return ok


def reset_radar():
    """恢復出廠設定 