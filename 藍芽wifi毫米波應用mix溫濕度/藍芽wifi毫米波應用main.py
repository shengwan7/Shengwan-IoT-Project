import network
import socket
import time
import machine
import config
import json
import struct
import os
from machine import Pin, PWM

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
    """恢復出廠設定 -> 重啟 -> 重新開啟工程模式"""
    global current_baud
    if not enter_config():
        return False
    if not _ok(send_cmd(0x00A2)):
        send_cmd(0x00FE)
        return False
    send_cmd(0x00A3)  # 重啟模組
    nap(2000)
    init_uart(256000)  # 出廠預設波特率
    current_baud = 256000
    nap(200)
    set_engine_mode(is_engine_mode)
    _ = read_radar_params()
    print("🔄 雷達已重置為出廠設定")
    return True


BAUD_INDEX = {9600: 1, 19200: 2, 38400: 3, 57600: 4,
              115200: 5, 230400: 6, 256000: 7, 460800: 8}


def connect_baud(baud):
    """連接到指定波特率；失敗會回到原本波特率。"""
    global current_baud
    if baud not in BAUD_INDEX:
        return False
    if baud == current_baud:
        if enter_config():
            send_cmd(0x00FE)
            return True
        return False
    old = current_baud
    # 1) 雷達可能本來就在新波特率
    init_uart(baud)
    if enter_config():
        send_cmd(0x00FE)
        current_baud = baud
        set_engine_mode(is_engine_mode)
        print("✅ 已連接, 波特率", baud)
        return True
    # 2) 用舊波特率叫雷達改波特率 (重啟後生效)
    init_uart(old)
    if not enter_config():
        print("❌ 與雷達通訊失敗，維持", old)
        return False
    if not _ok(send_cmd(0x00A1, struct.pack('<H', BAUD_INDEX[baud]))):
        send_cmd(0x00FE)
        print("❌ 雷達拒絕修改波特率，維持", old)
        return False
    send_cmd(0x00A3)
    nap(1500)
    init_uart(baud)
    current_baud = baud
    set_engine_mode(is_engine_mode)
    print("✅ 雷達波特率已改為", baud)
    return True


def detect_baud():
    """先用 256000，連不上再依序試其他波特率。找不到回傳 None"""
    global current_baud
    for b in (256000, 115200, 460800, 230400, 57600, 38400, 19200, 9600):
        init_uart(b)
        if _ok(send_cmd(0x00FF, b'\x01\x00', 400)):
            send_cmd(0x00FE)
            current_baud = b
            return b
    init_uart(256000)
    current_baud = 256000
    return None


# ==================== 跌倒偵測與資料封包解析 ====================
def _fall_cancel(msg):
    global fall_stage, burst_start, recover_t0, gap_t0, lost_t0
    fall_stage = 0
    burst_start = 0
    recover_t0 = 0
    gap_t0 = 0
    lost_t0 = 0
    print("跌倒偵測:", msg)


def fall_soft_reset():
    """監控中才重置「大動作」偵測；確認中/警報中的計時用絕對時間，不受影響"""
    global burst_start, prev_raw_e
    if fall_stage == 0:
        burst_start = 0
        prev_raw_e = 0


def ack_alarm():
    """手動解除警報 (網頁/手機按鈕)"""
    global near_alarm, near_start, is_fall_detected
    _fall_cancel("手動解除")
    near_alarm = False
    near_start = 0
    is_fall_detected = False


def update_fall(now, state, raw_e, sm_e):
    global fall_stage, burst_start, still_t0, recover_t0, gap_t0, lost_t0
    global prev_raw_e, near_start, near_alarm, is_fall_detected
    t = now or 1  # 0 當作「未啟動」

    if fall_stage == 0:
        if burst_start == 0:
            # 原始能量由低往上衝過門檻 = 一次大動作開始
            if raw_e >= IMPACT_ENERGY and prev_raw_e < IMPACT_ENERGY:
                burst_start = t
        else:
            dur = time.ticks_diff(now, burst_start)
            if sm_e <= QUIET_ENERGY:
                burst_start = 0
                if BURST_MIN_MS <= dur <= BURST_MAX_MS and state > 0:
                    fall_stage = 1
                    still_t0 = t
                    recover_t0 = 0
                    gap_t0 = 0
                    lost_t0 = 0
                    print("⚠️ 疑似跌倒: 大動作 %d ms 後驟停，開始靜止確認" % dur)
            elif dur > BURST_MAX_MS:
                burst_start = 0  # 持續動作 = 走路/運動
    else:
        # 目標消失
        if state == 0:
            if lost_t0 == 0:
                lost_t0 = t
            elif time.ticks_diff(now, lost_t0) > (LOST_CANCEL_MS if fall_stage == 1 else ALARM_LOST_MS):
                _fall_cancel("目標消失，解除")
        else:
            lost_t0 = 0
        # 持續動作 = 人自己起來了 (容許短暫掉幀)
        if fall_stage:
            if sm_e >= RECOVER_ENERGY:
                gap_t0 = 0
                if recover_t0 == 0:
                    recover_t0 = t
                elif time.ticks_diff(now, recover_t0) > (RECOVER_MS if fall_stage == 1 else ALARM_CLEAR_MS):
                    _fall_cancel("偵測到持續動作，解除")
            elif recover_t0 != 0:
                if gap_t0 == 0:
                    gap_t0 = t
                elif time.ticks_diff(now, gap_t0) > RECOVER_GAP_MS:
                    recover_t0 = 0
                    gap_t0 = 0
        # 靜止夠久 -> 警報
        if fall_stage == 1 and time.ticks_diff(now, still_t0) >= CONFIRM_STILL_MS:
            fall_stage = 2
            print("🚨 跌倒警報!")
    prev_raw_e = raw_e

    # 舊規則 (可選)
    if NEAR_RULE and state > 0 and latest_distance < LOW_THRESHOLD:
        if near_start == 0:
            near_start = t
        elif time.ticks_diff(now, near_start) > CONFIRM_MS:
            near_alarm = True
    elif not NEAR_RULE or state == 0 or latest_distance > LOW_THRESHOLD + 20:
        near_start = 0
        near_alarm = False

    is_fall_detected = (fall_stage == 2) or near_alarm


def handle_data_frame(d, now):
    global move_energy, static_energy, latest_distance, latest_state, dist_history
    global smooth_dist, no_target_since, move_smooth
    # d: header/length 之後、tail 之前的資料
    if len(d) < 11 or d[1] != 0xAA:
        return
    if d[0] == 0x01 and len(d) >= 31:  # 工程模式: 能量做指數平滑
        move_energy = [round(o + ENERGY_ALPHA * (n - o)) for o, n in zip(move_energy, d[13:22])]
        static_energy = [round(o + ENERGY_ALPHA * (n - o)) for o, n in zip(static_energy, d[22:31])]

    state = d[2]  # 0 無人, 1 運動, 2 靜止, 3 運動+靜止
    raw_distance = d[9] | (d[10] << 8)  # 探測距離 (cm)
    raw_e = d[5]  # 運動目標能量 0~100
    move_smooth = round(move_smooth + FALL_ALPHA * (raw_e - move_smooth))

    if state > 0:
        no_target_since = 0
        if raw_distance > 0:
            dist_history.append(raw_distance)
            if len(dist_history) > DIST_WINDOW:
                dist_history.pop(0)
            med = sorted(dist_history)[len(dist_history) // 2]
            if smooth_dist == 0 or abs(med - smooth_dist) >= DIST_JUMP:
                smooth_dist = med
            else:
                smooth_dist = round(smooth_dist + DIST_ALPHA * (med - smooth_dist))
            latest_distance = smooth_dist
        latest_state = "stationary" if state == 2 else "moving"
    else:
        if no_target_since == 0:
            no_target_since = now or 1
        if time.ticks_diff(now, no_target_since) >= HOLD_MS:
            latest_distance = 0
            latest_state = "none"
            dist_history = []
            smooth_dist = 0

    update_fall(now, state, raw_e, move_smooth)


def process_buffer(now):
    global buffer
    while True:
        i = buffer.find(b'\xf4\xf3\xf2\xf1')
        if i < 0:
            buffer = buffer[-3:]
            return
        if i > 0:
            buffer = buffer[i:]
        if len(buffer) < 6:
            return
        ln = buffer[4] | (buffer[5] << 8)
        if ln > 64:
            buffer = buffer[4:]
            continue
        total = 6 + ln + 4
        if len(buffer) < total:
            return
        if buffer[total - 4:total] != b'\xf8\xf7\xf6\xf5':
            buffer = buffer[4:]
            continue
        handle_data_frame(buffer[6:6 + ln], now)
        buffer = buffer[total:]


# ==================== 開機: 雷達初始化 ====================
try:
    found = detect_baud()
    if found is None:
        print("❌ 找不到雷達，請檢查接線 / 供電")
    else:
        if found != 256000:
            print("雷達目前波特率", found, "，改回 256000")
            connect_baud(256000)
        set_engine_mode(is_engine_mode)
        read_radar_params()  # 先讀一次，網頁開啟時直接用快取，不打斷監控
except Exception as e:
    print("初始化雷達失敗:", e)

# ==================== WiFi 模式 ====================
wlan = network.WLAN(network.STA_IF)
ap = network.WLAN(network.AP_IF)
net_mode = "none"   # sta / ap
last_wifi_check = 0
srv = None


def start_ap():
    global net_mode
    wlan.active(False)
    ap.active(True)
    ap.config(essid=AP_SSID, password=AP_PASSWORD, authmode=network.AUTH_WPA_WPA2_PSK)
    net_mode = "ap"
    print("✅ 熱點:", AP_SSID, " 網址: http://" + ap.ifconfig()[0])


def start_wifi():
    global net_mode
    ap.active(False)
    wlan.active(True)
    wlan.connect(WIFI_SSID, WIFI_PASSWORD)
    for _ in range(40):
        if wlan.isconnected():
            break
        time.sleep(0.5)
    if wlan.isconnected():
        net_mode = "sta"
        print("✅ 網址: http://" + wlan.ifconfig()[0])
    else:
        print("❌ WiFi 連線失敗，改開熱點")
        start_ap()


def wifi_tick(now):
    """STA 模式斷線自動重連"""
    global last_wifi_check
    if net_mode == "sta" and time.ticks_diff(now, last_wifi_check) > 10000:
        last_wifi_check = now
        if not wlan.isconnected():
            print("WiFi 斷線，重新連線")
            wlan.connect(WIFI_SSID, WIFI_PASSWORD)


def send_all(c, data):
    mv = memoryview(data)
    n = 0
    total = len(data)
    tries = 0
    while n < total:
        try:
            sent = c.send(mv[n:n + 1024])
        except OSError as e:
            if e.args and e.args[0] == 11 and tries < 50:  # EAGAIN
                tries += 1
                time.sleep_ms(10)
                continue
            break
        if sent:
            n += sent
            tries = 0
        else:
            tries += 1
            if tries > 50:
                break
            time.sleep_ms(10)


def respond(c, body, ctype='text/plain', status='200 OK'):
    if isinstance(body, str):
        body = body.encode('utf-8')
    hdr = ('HTTP/1.1 %s\r\nContent-Type: %s; charset=utf-8\r\n'
           'Content-Length: %d\r\nCache-Control: no-store\r\n'
           'Access-Control-Allow-Origin: *\r\n'
           'Connection: close\r\n\r\n') % (status, ctype, len(body))
    send_all(c, hdr.encode('utf-8'))
    send_all(c, body)


def send_file(c, path, ctype):
    """從 flash 分段送出檔案，不佔 RAM"""
    try:
        size = os.stat(path)[6]
    except OSError:
        respond(c, path + ' 不存在，請把檔案上傳到 ESP32', status='404 Not Found')
        return
    hdr = ('HTTP/1.1 200 OK\r\nContent-Type: %s; charset=utf-8\r\n'
           'Content-Length: %d\r\nCache-Control: no-store\r\n'
           'Connection: close\r\n\r\n') % (ctype, size)
    send_all(c, hdr.encode('utf-8'))
    with open(path, 'rb') as f:
        while True:
            chunk = f.read(1024)
            if not chunk:
                break
            send_all(c, chunk)
            feed()


def respond_result(c, ok):
    if ok:
        respond(c, 'OK')
    else:
        respond(c, 'FAIL', status='500 Internal Server Error')


def parse_request(req):
    try:
        target = req.split('\r\n', 1)[0].split(' ')[1]
    except Exception:
        return None, {}
    if '?' in target:
        path, q = target.split('?', 1)
    else:
        path, q = target, ''
    params = {}
    for kv in q.split('&'):
        if '=' in kv:
            k, v = kv.split('=', 1)
            params[k] = v
    return path, params


def handle_client(c):
    global is_engine_mode
    switch_to = None
    try:
        c.settimeout(2)
        req = c.recv(1024).decode('utf-8')
        path, p = parse_request(req)

        if path == '/api':
            respond(c, json.dumps({
                "distance": latest_distance, "state": latest_state,
                "fall": is_fall_detected, "move_energy": move_energy,
                "static_energy": static_energy, "engine_mode": is_engine_mode
            }), 'application/json')

        elif path == '/get_params':
            info = dict(radar_params)
            info['baud'] = current_baud
            respond(c, json.dumps(info), 'application/json')

        elif path == '/read':
            respond_result(c, read_radar_params())

        elif path == '/reset':
            respond_result(c, reset_radar())

        elif path == '/setbaud':
            respond_result(c, connect_baud(int(p['b'])))

        elif path == '/engine':
            enable = p.get('enable') == 'true'
            ok = set_engine_mode(enable)
            if ok:
                is_engine_mode = enable
            respond_result(c, ok)

        elif path == '/adv_sens':
            m_list = [int(x) for x in p['m'].split(',')]
            s_list = [int(x) for x in p['s'].split(',')]
            respond_result(c, set_advanced_sensitivity(m_list, s_list))

        elif path == '/sens':
            respond_result(c, set_sensitivity_all(int(p['ms']), int(p['ss'])))

        elif path == '/config':
            ms = int(p['ms']) if 'ms' in p else None
            ss = int(p['ss']) if 'ss' in p else None
            respond_result(c, set_radar_params(int(p['m']), int(p['s']), int(p['d']), ms, ss))

        elif path == '/ack':
            ack_alarm()
            respond(c, 'OK')

        elif path == '/mode':
            respond(c, 'OK')
            switch_to = 'ble' if p.get('m') == 'ble' else 'wifi'

        elif path == '/':
            send_file(c, 'index.html', 'text/html')

        else:
            respond(c, 'Not Found', status='404 Not Found')

    except Exception as e:
        print("請求處理錯誤:", e)
        try:
            respond(c, 'ERROR', status='500 Internal Server Error')
        except Exception:
            pass
    finally:
        try:
            c.close()
        except Exception:
            pass
    if switch_to:
        switch_mode(switch_to)


# ==================== BLE 模式 ====================
# 服務 UUID 6e400001-...
#   DATA   (…0002) notify/read : 4 bytes  <狀態(0無人 1運動 2靜止), 距離cm(uint16), 跌倒(0/1)>
#   ENERGY (…0004) notify/read : 18 bytes  運動能量 9 門 + 靜止能量 9 門
#   CMD    (…0003) write       : 1 byte    0x01 切回 WiFi, 0x02 解除警報
class BLEServer:
    def __init__(self, name):
        import bluetooth
        self.bt = bluetooth
        self.conns = set()
        self.cmd = 0
        self.ble = bluetooth.BLE()
        self.ble.active(True)
        try:
            self.ble.config(gap_name=name)
        except Exception:
            pass
        self.ble.irq(self._irq)
        U = bluetooth.UUID
        svc = (U("6e400001-b5a3-f393-e0a9-e50e24dcca9e"), (
            (U("6e400002-b5a3-f393-e0a9-e50e24dcca9e"), 0x0002 | 0x0010),
            (U("6e400004-b5a3-f393-e0a9-e50e24dcca9e"), 0x0002 | 0x0010),
            (U("6e400003-b5a3-f393-e0a9-e50e24dcca9e"), 0x0004 | 0x0008),
        ))
        ((self.h_data, self.h_energy, self.h_cmd),) = self.ble.gatts_register_services((svc,))
        n = name.encode()
        self.adv = b'\x02\x01\x06' + bytes([len(n) + 1, 0x09]) + n
        self._advertise()
        try:
            print("藍牙位址:", ':'.join('%02X' % b for b in self.ble.config('mac')[1]))
        except Exception:
            pass

    def _advertise(self):
        self.ble.gap_advertise(100000, adv_data=self.adv)

    def _irq(self, event, data):
        if event == 1:            # 手機連上
            self.conns.add(data[0])
            print("📱 藍牙已連上")
        elif event == 2:          # 斷線 -> 重新廣播
            self.conns.discard(data[0])
            print("📴 藍牙已斷線，重新廣播")
            self._advertise()
        elif event == 3:          # 收到寫入: 只記錄，主迴圈再處理
            if data[1] == self.h_cmd:
                v = self.ble.gatts_read(self.h_cmd)
                if v:
                    self.cmd = v[0]

    def notify(self, state, dist, fall, me, se):
        s = {"none": 0, "moving": 1, "stationary": 2}.get(state, 0)
        d1 = struct.pack('<BHB', s, dist & 0xFFFF, 1 if fall else 0)
        d2 = bytes(max(0, min(255, int(x))) for x in (me + se))
        self.ble.gatts_write(self.h_data, d1)
        self.ble.gatts_write(self.h_energy, d2)
        for c in list(self.conns):
            try:
                self.ble.gatts_notify(c, self.h_data, d1)
                self.ble.gatts_notify(c, self.h_energy, d2)
            except OSError:
                self.conns.discard(c)


ble_server = None
last_ble = 0
ble_active_t = 0


def ble_tick(now):
    global last_ble, ble_active_t
    if ble_server.conns or ble_active_t == 0:
        ble_active_t = now or 1
    elif BLE_IDLE_RETURN_MS and time.ticks_diff(now, ble_active_t) > BLE_IDLE_RETURN_MS:
        print("藍牙閒置太久，回到 WiFi 模式")
        switch_mode("wifi")
    if time.ticks_diff(now, last_ble) >= 300:
        last_ble = now
        ble_server.notify(latest_state, latest_distance, is_fall_detected,
                          move_energy, static_energy)
    c = ble_server.cmd
    if c:
        ble_server.cmd = 0
        if c == 1:
            switch_mode("wifi")
        elif c == 2:
            ack_alarm()


# ==================== 依模式啟動 ====================
if run_mode == "ble":
    wlan.active(False)
    ap.active(False)
    ble_server = BLEServer(BLE_NAME)
    print("✅ 藍牙模式，裝置名稱:", BLE_NAME)
else:
    start_wifi()
    addr = socket.getaddrinfo('0.0.0.0', 80)[0][-1]
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(addr)
    srv.listen(5)
    srv.setblocking(False)

wdt = machine.WDT(timeout=10000)

# ==================== 主迴圈 ====================
while True:
    feed()
    current_time = time.ticks_ms()

    try:
        if uart.any():
            data = uart.read()
            if data:
                buffer += data
                process_buffer(current_time)
                if len(buffer) > 2048:
                    buffer = b""
    except Exception as e:
        print("UART 處理錯誤:", e)
        buffer = b""

    # 跌倒蜂鳴器
    if is_fall_detected:
        if time.ticks_diff(current_time, last_beep_time) > 400:
            if buzzer.duty() == 0:
                buzzer.freq(2000)
                buzzer.duty(512)
            else:
                buzzer.duty(0)
            last_beep_time = current_time
    else:
        buzzer.duty(0)

    if run_mode == "ble":
        try:
            ble_tick(current_time)
        except Exception as e:
            print("BLE 錯誤:", e)
    else:
        wifi_tick(current_time)
        try:
            client, _ = srv.accept()
        except OSError:
            client = None
        if client:
            handle_client(client)

    # (選用) 外接按鈕長按 2 秒切換模式；MODE_BTN_PIN = None 時不啟用
    if mode_btn is not None:
        if mode_btn.value() == 0:
            if btn_t0 == 0:
                btn_t0 = current_time or 1
            elif time.ticks_diff(current_time, btn_t0) > 2000:
                switch_mode("wifi" if run_mode == "ble" else "ble")
        else:
            btn_t0 = 0

    time.sleep_ms(20)