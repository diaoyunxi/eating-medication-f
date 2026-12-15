#!/usr/bin/env python3
"""
UniHiker M10 智能服药提醒终端主程序
项目地址适配: https://my-website.ccwu.cc/eating-medication/family/
设备配对码: 275527387791320

本程序使用 Python 标准库 + UniHiker 原生 API (unihiker/pinpong) + pyttsx3 TTS,
不依赖 cv2、requests、schedule 等第三方库。
"""

import os
# 必须在导入 tkinter/unihiker 之前强制设置 DISPLAY（SSH 远程运行时需要）
os.environ["DISPLAY"] = os.environ.get("DISPLAY") or ":0"

import time
import json
import base64
import queue
import threading
import datetime
from datetime import timezone
import subprocess
import shlex
import traceback
import sys
import logging

logger = logging.getLogger(__name__)
import urllib.request
import urllib.error
from pathlib import Path

# 适配 UniHiker 平台
from unihiker import GUI
from pinpong.board import Board, Pin
from dfrobot_huskylensv2 import HuskylensV2_I2C, ALGORITHM_FACE_RECOGNITION

# ============== 配置区 ==============
BASE_URL = "https://my-website.ccwu.cc/eating-medication/family"
PAIR_CODE = "275527387791320"
DEVICE_ID = "m10_" + PAIR_CODE

# API 端点（兼容 BASE_URL 及其子页面）
API_REGISTER = f"{BASE_URL}/api/v1/public/device/register"
API_REMINDERS = f"{BASE_URL}/api/v1/public/device/schedule"
API_LOGS = f"{BASE_URL}/api/v1/public/device/message"
API_DRUG_QUERY = f"{BASE_URL}/api/v1/public/device/medication_plan"
API_REFILL = f"{BASE_URL}/api/v1/public/device/records"
API_EMERGENCY = f"{BASE_URL}/api/v1/public/device/message"

MEDICATION_DATA_DIR = os.environ.get("MEDICATION_DATA_DIR", "/root")
CONFIG_FILE = os.path.join(MEDICATION_DATA_DIR, "medication_config.json")
LOG_FILE = os.path.join(MEDICATION_DATA_DIR, "medication_local.log")
PHOTO_DIR = os.path.join(MEDICATION_DATA_DIR, "medication_photos")
QUEUE_FILE = os.path.join(MEDICATION_DATA_DIR, "medication_log_queue.json")

# 安全修复：WiFi 凭据从环境变量读取，禁止硬编码到源码中 (CWE-798)
# 部署时请设置环境变量：WIFI_SSID 和 WIFI_PASSWORD，或通过配置文件覆盖
WIFI_SSID = os.environ.get("WIFI_SSID", "")
WIFI_PASSWORD = os.environ.get("WIFI_PASSWORD", "")

# 硬件引脚
BUZZER_PIN = Pin.P25      # 蜂鸣器
BUTTON_TAKE_PIN = Pin.P21  # 已吃药按钮（~A，按下高电平，松开低电平）
BUTTON_REMIND_PIN = Pin.P27  # B键：直接启动吃药提醒（按下低电平）
BUTTON_EMERGENCY_PIN = Pin.P28  # A键：紧急呼叫（按下低电平，仅记录日志）

# 提醒音量递增参数（每 10 分钟递增一次）
VOLUME_INITIAL = 30
VOLUME_STEP = 15
VOLUME_MAX = 100
SNOOZE_MINUTES = 10

# USB 扬声器音量控制名称，留空则自动检测（常见值：Speaker / Headphone / PCM / Master）
VOLUME_CONTROL = ""

# TTS 语速（pyttsx3 rate 属性）
TTS_RATE = 200

# ============== 本地时区 ==============
# 服药提醒时间、按星期过滤、GUI 时钟都必须按用户所在地时间判断；
# 日志行与 API 的 timestamp 仍统一使用 UTC（便于服务端聚合）。
# 设备面向国内用户，默认 Asia/Shanghai；可通过 MEDICATION_TIMEZONE
# 设为任意 IANA 时区名（如 "UTC"、"America/New_York"）。
try:
    from zoneinfo import ZoneInfo
    LOCAL_TZ = ZoneInfo(os.environ.get("MEDICATION_TIMEZONE", "Asia/Shanghai"))
except Exception:  # pragma: no cover - 精简系统无 tzdata 时回退
    LOCAL_TZ = timezone(datetime.timedelta(hours=8), "Asia/Shanghai")


def local_now():
    """返回用户本地时区的当前时间，供所有面向用户的时间判断使用。"""
    return datetime.datetime.now(LOCAL_TZ)


# 定时循环间隔（秒）
CHECK_INTERVAL = 1

# 固定服药提醒时间（每天触发，HH:MM 格式）
FIXED_REMINDER_TIMES = ["09:00", "13:00", "17:00"]

# 人脸识别触发吃药提醒的 ID（HuskylensV2 识别到该 ID 时自动启动提醒）
FACE_TRIGGER_ID = 1

# 主界面时钟刷新间隔（秒）
CLOCK_REFRESH_INTERVAL = 1

# 人脸识别轮询间隔（秒）
FACE_POLL_INTERVAL = 0.3

# 同一人脸 ID 触发提醒的最短间隔（秒），避免重复触发
FACE_TRIGGER_COOLDOWN = 30

# ============== 全局状态 ==============
state = {
    "online": False,
    "last_sync": None,
    "reminders": [],          # 服药提醒列表
    "medicines": [],          # 药品库存
    "active_alerts": {},      # 当前活跃的提醒 {reminder_id: info}
    "current_volume": VOLUME_INITIAL,
    "camera_available": False,
    "triggered_fixed_times": set(),  # 当天已触发的固定提醒时间，避免重复触发
    "current_date": None,     # 当天日期字符串 YYYY-MM-DD，用于跨天重置触发记录
    "current_face_id": None,  # 当前识别到的人脸 ID（None 表示未识别到）
}

lock = threading.Lock()
# 离线日志队列专用锁：queue_local_log 与 flush_local_logs 必须互斥地做「读-改-写」，
# 否则 flush 末尾的 os.replace 会覆盖掉上传期间新追加的日志。
queue_lock = threading.Lock()
_flush_lock = threading.Lock()

# 每个活跃提醒对应一个 Event，confirm_take 时 set() 以立即唤醒 alert_loop
_alert_cancel_events: dict = {}

gui = None
buzzer = None
button_take = None
button_emergency = None
button_remind = None
huskylens = None  # HuskylensV2 I2C 人脸识别模块

# ============== 工具函数 ==============

def log(msg, level="INFO"):
    line = f"[{datetime.datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')}] [{level}] {msg}"
    print(line)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception as _e:
        print(f"[LOG-ERROR] {_e}")


def ensure_dirs():
    Path(PHOTO_DIR).mkdir(parents=True, exist_ok=True)


def load_config():
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            log(f"读取配置失败: {e}", "ERROR")
    return {}


def save_config(cfg):
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.chmod(CONFIG_FILE, 0o600)  # 仅属主可读写，防止其他用户读取敏感配置
    except Exception as e:
        log(f"保存配置失败: {e}", "ERROR")


def connect_wifi(ssid, password):
    """连接 WiFi，返回是否成功。

    安全修复：密码通过 stdin 传入 nmcli --ask 模式，避免在 /proc/*/cmdline 中暴露。
    """
    if not ssid:
        return False
    try:
        # 使用 --ask 模式通过 stdin 传入密码，防止密码出现在进程列表中
        cmd = ["nmcli", "--ask", "dev", "wifi", "connect", ssid]
        prompt_answers = f"Password: {password}\n"
        r = subprocess.run(
            cmd, shell=False, input=prompt_answers,
            capture_output=True, text=True, timeout=30,
        )
        ok = r.returncode == 0 or "successfully" in r.stdout.lower() or "已激活" in r.stdout
        log(f"WiFi 连接: {r.stdout.strip()}")
        return ok
    except Exception as e:
        log(f"WiFi 连接异常: {e}", "ERROR")
        return False


# 连通性探测地址：默认取业务服务器 origin，可用 NETWORK_PROBE_URL 覆盖
NETWORK_PROBE_URL = os.environ.get("NETWORK_PROBE_URL", "").strip()


def _probe_url():
    """返回用于连通性探测的 URL（默认 BASE_URL 的 origin）。"""
    if NETWORK_PROBE_URL:
        return NETWORK_PROBE_URL
    from urllib.parse import urlparse
    p = urlparse(BASE_URL)
    return f"{p.scheme}://{p.netloc}/"


def check_network():
    """检查到业务服务器的连通性（不依赖第三方站点）。

    原实现探测 https://www.google.com；设备部署在国内网络时该地址不可达，
    check_network() 恒为 False：init_network() 永不注册/同步/上传，
    main_loop() 每 30 秒的「网络恢复」检查也永远无法把 state["online"] 置回 True。

    判定标准是能否与业务服务器完成一次 HTTP 往返，因此 4xx/5xx 也算连通
    （链路已通，业务接口是否可用由 http_request() 单独校验）。
    """
    probe = _probe_url()
    try:
        with urllib.request.urlopen(probe, timeout=5) as resp:
            # 读取少量数据确认响应有效，然后上下文管理器自动关闭连接
            resp.read(1)
            return True
    except urllib.error.HTTPError:
        # 服务器返回了 HTTP 错误码，说明 TCP/TLS/HTTP 链路是通的
        return True
    except Exception:
        return False


def detect_volume_control():
    """自动检测可用的 ALSA 音量控制，优先 USB 声卡的 Speaker/Headphone/PCM"""
    try:
        r = subprocess.run(["aplay", "-l"], shell=False, capture_output=True, text=True, timeout=5)
        cards_output = r.stdout
        usb_card = None
        for line in cards_output.splitlines():
            if "USB" in line.upper() and line.lower().startswith("card "):
                try:
                    usb_card = int(line.split(':')[0].replace("card ", "").strip())
                    break
                except Exception:
                    continue

        controls = ["Speaker", "Headphone", "PCM", "Master", "Digital"]

        def control_exists(card_arg, ctrl):
            cmd = shlex.split(f"amixer {card_arg} scontrols") if card_arg else ["amixer", "scontrols"]
            rr = subprocess.run(cmd, shell=False, capture_output=True, text=True, timeout=3)
            return ctrl.lower() in rr.stdout.lower()

        if usb_card is not None:
            card_arg = f"-c {usb_card}"
            for ctrl in controls:
                if control_exists(card_arg, ctrl):
                    return f"{card_arg} set {ctrl}"

        for ctrl in controls:
            if control_exists("", ctrl):
                return f"set {ctrl}"
    except Exception as e:
        log(f"检测音量控制失败: {e}", "WARNING")
    return "set PCM"


_volume_control_cmd = None
_volume_control_lock = threading.Lock()


def set_system_volume(vol):
    """设置 USB 扬声器系统音量（amixer），自动检测并缓存可用的 ALSA 控制"""
    global _volume_control_cmd
    with _volume_control_lock:
        if not _volume_control_cmd:
            _volume_control_cmd = VOLUME_CONTROL if VOLUME_CONTROL else detect_volume_control()
    try:
        vol = int(vol)
        cmd = ["amixer"] + _volume_control_cmd.split() + [f"{vol}%"]
        subprocess.run(cmd, shell=False, timeout=5)
    except ValueError:
        log(f"音量值无效: {vol}", "WARNING")
    except Exception as e:
        log(f"设置音量失败: {e}", "ERROR")


# ============== TTS 语音播报（pyttsx3 + 队列，参考老年端 speech.py） ==============

_speech_engine = None
_speak_queue = queue.Queue(maxsize=100)
_speech_stop_event = threading.Event()
_speech_thread = None
_speech_lock = threading.Lock()


def init_speech():
    """初始化 pyttsx3 TTS 引擎并启动后台播报线程"""
    global _speech_engine, _speech_thread
    try:
        import pyttsx3
        _speech_engine = pyttsx3.init()
        _speech_engine.setProperty('volume', VOLUME_INITIAL / 100)
        _speech_engine.setProperty('rate', TTS_RATE)
        log("pyttsx3 TTS 引擎初始化成功")
    except Exception as e:
        log(f"pyttsx3 初始化失败，将回退到 espeak: {e}", "WARNING")
        _speech_engine = None

    _speech_thread = threading.Thread(target=_speak_worker, daemon=True)
    _speech_thread.start()


def _speak_worker():
    """TTS 后台工作线程：从队列取出文本并播报，避免阻塞主线程"""
    global _speech_engine
    while not _speech_stop_event.is_set():
        try:
            item = _speak_queue.get(timeout=1)
            if item is None:
                break
            text, volume = item
            vol = volume if volume is not None else state.get("current_volume", VOLUME_INITIAL)

            # 先设置 USB 扬声器系统音量
            set_system_volume(vol)

            if _speech_engine:
                try:
                    with _speech_lock:
                        _speech_engine.setProperty('volume', vol / 100)
                        _speech_engine.say(text)
                        _speech_engine.runAndWait()
                except Exception as e:
                    log(f"pyttsx3 播报失败: {e}", "ERROR")
                    # 尝试重新初始化引擎（在锁内，防止竞态）
                    with _speech_lock:
                        try:
                            import pyttsx3
                            _speech_engine = pyttsx3.init()
                            _speech_engine.setProperty('rate', TTS_RATE)
                        except Exception:
                            _speech_engine = None

            else:
                # 回退到 espeak
                try:
                    subprocess.run(["espeak", "-v", "zh", text], timeout=30)
                except Exception as e:
                    log(f"espeak 回退播报失败: {e}", "ERROR")

            log(f"语音播报: {text} (音量 {vol})")
        except queue.Empty:
            continue
        except Exception as e:
            log(f"TTS 工作线程异常: {e}", "ERROR")
            time.sleep(1)


def tts_speak(text, volume=None):
    """语音播报（非阻塞，加入队列由后台线程处理）"""
    if _speak_queue.full():
        try:
            _speak_queue.get_nowait()  # 丢弃最旧的条目防止内存泄漏
        except queue.Empty:
            pass
        log("TTS 队列已满，丢弃最旧的播报条目", "WARNING")
    _speak_queue.put((text, volume))


def stop_speech():
    """停止 TTS 服务"""
    _speech_stop_event.set()
    _speak_queue.put(None)
    if _speech_engine:
        try:
            _speech_engine.stop()
        except Exception as _e:
            log(f"TTS stop failed: {_e}", "DEBUG")
    log("TTS 服务已停止")


def buzzer_beep(times=1, duration=0.2):
    """蜂鸣器提示，优先使用 pinpong 板载蜂鸣器音效，回退到数字引脚"""
    try:
        if hasattr(buzzer, "play"):
            # 使用 pinpong 板载蜂鸣器音效（BA_DING）
            for _ in range(times):
                buzzer.play(buzzer.BA_DING, buzzer.Once)
                time.sleep(duration)
        else:
            # 回退到数字引脚控制
            for _ in range(times):
                buzzer.write_digital(1)
                time.sleep(duration)
                buzzer.write_digital(0)
                time.sleep(0.1)
    except Exception as e:
        log(f"蜂鸣器异常: {e}", "ERROR")


def capture_photo(filename=None):
    """使用系统 fswebcam 命令拍照，不依赖 cv2"""
    if filename is None:
        filename = f"{datetime.datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.jpg"
    path = os.path.join(PHOTO_DIR, filename)
    try:
        # 优先使用 fswebcam（Linux 下 USB/CSI 摄像头通用）
        cmd = ["fswebcam", "-r", "640x480", "--no-banner", path]
        r = subprocess.run(cmd, shell=False, capture_output=True, timeout=10)
        if r.returncode == 0 and os.path.exists(path) and os.path.getsize(path) > 0:
            return path
        log(f"fswebcam 失败: {r.stderr.decode('utf-8', errors='ignore')}", "WARNING")
    except Exception as e:
        log(f"拍照失败: {e}", "ERROR")
    return None


def image_to_base64(path):
    try:
        with open(path, "rb") as f:
            return base64.b64encode(f.read()).decode("utf-8")
    except Exception:
        return None


# ============== 网络通信（仅使用 urllib） ==============

def http_request(url, payload=None, timeout=15):
    """封装 urllib，payload 为 dict 时 POST，否则 GET。
    添加 HTTP 状态码校验：仅 2xx 视为成功，非 2xx 记录警告并返回 None。
    安全校验：仅允许 http/https scheme，防止 file:// 等协议滥用 (CWE-22, S310)。
    """
    from urllib.parse import urlparse
    parsed = urlparse(url)
    if parsed.scheme not in ('http', 'https'):
        log(f"拒绝非 HTTP(S) URL scheme: {parsed.scheme!r} — {url}", "ERROR")
        return None
    try:
        headers = {"Content-Type": "application/json"}
        data = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            status = resp.status
            if status < 200 or status >= 300:
                log(f"HTTP 非成功状态码 {status} {url}", "WARNING")
                return None
            body = resp.read().decode("utf-8")
            return json.loads(body) if body else None
    except urllib.error.HTTPError as e:
        log(f"HTTP 错误 {e.code} {url}: {e.reason}", "ERROR")
        return None
    except Exception as e:
        log(f"HTTP 请求失败 {url}: {e}", "ERROR")
        return None


def register_device():
    payload = {
        "device_id": DEVICE_ID,
        "pair_code": PAIR_CODE,
        "model": "unihiker_m10",
        "base_url": BASE_URL,
    }
    resp = http_request(API_REGISTER, payload)
    if resp and resp.get("code") == 0:
        log("设备注册成功")
        return True
    log(f"设备注册失败: {resp}", "ERROR")
    return False


def sync_reminders():
    url = f"{API_REMINDERS}/{DEVICE_ID}"
    resp = http_request(url)
    if resp and resp.get("code") == 0:
        with lock:
            state["reminders"] = resp.get("data", {}).get("reminders", [])
            state["medicines"] = resp.get("data", {}).get("medicines", [])
            state["last_sync"] = datetime.datetime.now(timezone.utc).isoformat()
        log(f"同步提醒: {len(state['reminders'])} 条")
        return True
    return False


def upload_log(event_type, detail, photo_path=None):
    payload = {
        "device_id": DEVICE_ID,
        "pair_code": PAIR_CODE,
        "event_type": event_type,
        "detail": detail,
        "timestamp": datetime.datetime.now(timezone.utc).isoformat(),
    }
    if photo_path and os.path.exists(photo_path):
        payload["photo"] = image_to_base64(photo_path)
    resp = http_request(API_LOGS, payload)
    if resp and resp.get("code") == 0:
        log(f"日志上传成功: {event_type}")
        return True
    # 离线时写入本地队列
    queue_local_log(payload)
    return False


def _queue_tmp_path():
    """每次写入用独立临时文件，避免两个线程共用同一个 .tmp 互相截断。"""
    return f"{QUEUE_FILE}.tmp.{os.getpid()}.{threading.get_ident()}"


def _read_queue():
    if not os.path.exists(QUEUE_FILE):
        return []
    try:
        with open(QUEUE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _write_queue(items):
    # 使用临时文件 + os.replace 原子写入，防止断电/崩溃导致队列文件损坏
    tmp_path = _queue_tmp_path()
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False)
    os.replace(tmp_path, QUEUE_FILE)


def queue_local_log(payload):
    try:
        with queue_lock:
            items = _read_queue()
            items.append(payload)
            _write_queue(items)
    except Exception as e:
        log(f"本地日志队列写入失败: {e}", "ERROR")


def flush_local_logs():
    if not os.path.exists(QUEUE_FILE):
        return
    # 两个 flush 并发时后者直接跳过，避免互相把队列当成「期间新增」而重复上传
    if not _flush_lock.acquire(blocking=False):
        return
    try:
        with queue_lock:
            queue = _read_queue()
        if not queue:
            return

        remain = []
        for payload in queue:
            resp = http_request(API_LOGS, payload)
            if not (resp and resp.get("code") == 0):
                remain.append(payload)

        # 只回写「本次快照中失败的条目」+「上传期间新追加的条目」。
        # 原实现在上传完成后无条件 os.replace(remain)，会把上传期间
        # queue_local_log() 写入的新日志整批覆盖掉（离线服药记录丢失）。
        # 网络 I/O 放在锁外，避免 15s × N 的阻塞拖住业务线程写日志。
        with queue_lock:
            current = _read_queue()
            new_items = current[len(queue):] if len(current) >= len(queue) else []
            _write_queue(remain + new_items)
        log(f"刷新本地日志: 成功 {len(queue) - len(remain)}, 剩余 {len(remain)}, "
            f"期间新增 {len(new_items)}")
    except Exception as e:
        log(f"刷新本地日志失败: {e}", "ERROR")
    finally:
        _flush_lock.release()


def query_drug_by_ocr(text):
    payload = {"device_id": DEVICE_ID, "pair_code": PAIR_CODE, "text": text}
    return http_request(API_DRUG_QUERY, payload)


def query_refill(medicine_id):
    payload = {"device_id": DEVICE_ID, "pair_code": PAIR_CODE, "medicine_id": medicine_id}
    return http_request(API_REFILL, payload)


def notify_emergency(contact="120"):
    payload = {
        "device_id": DEVICE_ID,
        "pair_code": PAIR_CODE,
        "contact": contact,
        "timestamp": datetime.datetime.now(timezone.utc).isoformat(),
    }
    resp = http_request(API_EMERGENCY, payload)
    if resp and resp.get("code") == 0:
        tts_speak("紧急通知已发送给家属")
        return True
    tts_speak("紧急通知发送失败，请手动拨打 120")
    return False


# ============== 提醒核心 ==============

def reset_fixed_trigger_if_new_day():
    """跨天时清空当日已触发固定提醒记录，避免第二天漏触发"""
    today = local_now().strftime("%Y-%m-%d")
    if state["current_date"] != today:
        state["current_date"] = today
        state["triggered_fixed_times"] = set()
        log(f"日期切换到 {today}，已重置固定提醒触发记录")


def check_fixed_reminders():
    """检查固定服药提醒时间（9:00 / 13:00 / 17:00），每天每个时间点仅触发一次"""
    reset_fixed_trigger_if_new_day()
    now_str = local_now().strftime("%H:%M")
    for t in FIXED_REMINDER_TIMES:
        if t == now_str and t not in state["triggered_fixed_times"]:
            state["triggered_fixed_times"].add(t)
            reminder = {
                "id": f"fixed_{t}",
                "user_name": "老人",
                "medicine_name": "药品",
                "dose": "1次",
                "medicine_id": None,
                "dose_count": 1,
            }
            log(f"触发固定时间提醒: {t}")
            trigger_alert(reminder)


def check_reminders():
    now = local_now()
    now_str = now.strftime("%H:%M")
    weekday = now.weekday() + 1

    # 在锁内拷贝提醒列表，防止 sync_reminders 并发修改导致迭代异常
    with lock:
        reminders_copy = list(state["reminders"])

    for r in reminders_copy:
        tid = r.get("id")
        times = r.get("times", [])
        days = r.get("days", [1, 2, 3, 4, 5, 6, 7])
        if weekday not in days:
            continue
        for t in times:
            if t == now_str and tid not in state["active_alerts"]:
                trigger_alert(r)


def trigger_alert(reminder):
    tid = reminder.get("id")
    name = reminder.get("user_name", "老人")
    drug = reminder.get("medicine_name", "药品")
    dose = reminder.get("dose", "")
    with lock:
        # 同一 tid 已在活跃提醒中时，不要重复启动 alert_loop 线程，
        # 否则会出现多个线程同时蜂鸣/播报，音量叠加且无法通过一次确认全部停止。
        if tid in state["active_alerts"]:
            log(f"提醒已在进行中，忽略重复触发: {tid}")
            return
        state["active_alerts"][tid] = {
            "started_at": datetime.datetime.now(timezone.utc),
            "volume": VOLUME_INITIAL,
            "reminder": reminder,
        }
    # 启动提醒时按当前识别到的人脸 ID 呼叫：id{X}老人来吃药
    face_id = state.get("current_face_id")
    if face_id is not None:
        call_msg = f"id{face_id}老人来吃药"
    else:
        call_msg = f"{name}来吃药"
    log(f"触发提醒: {call_msg}")
    update_gui_reminder(name, drug, dose)
    tts_speak(call_msg)
    threading.Thread(target=alert_loop, args=(tid,), daemon=True).start()


def alert_loop(tid):
    cancel_event = _alert_cancel_events.get(tid)
    if cancel_event is None:
        cancel_event = threading.Event()
        _alert_cancel_events[tid] = cancel_event
    while tid in state["active_alerts"]:
        info = state["active_alerts"][tid]
        volume = info["volume"]
        reminder = info["reminder"]
        drug = reminder.get("medicine_name", "药品")
        dose = reminder.get("dose", "")
        msg = f"吃{drug}{dose}"
        buzzer_beep(times=3, duration=0.3)
        tts_speak(msg, volume=volume)
        # 每 10 分钟增大音量；使用 Event.wait 替代 time.sleep，
        # 当 confirm_take 调用 cancel_event.set() 时可立即退出循环
        if cancel_event.wait(timeout=SNOOZE_MINUTES * 60):
            break  # 提醒已被确认，退出循环
        if tid in state["active_alerts"]:
            info["volume"] = min(volume + VOLUME_STEP, VOLUME_MAX)
    # 清理 cancel event
    _alert_cancel_events.pop(tid, None)


def confirm_take(tid=None):
    """确认服药：拍照上传（无摄像头则跳过）并停止提醒，返回主页"""
    photo_path = None
    if state.get("camera_available"):
        photo_path = capture_photo(filename=f"take_{datetime.datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.jpg")
    if tid and tid in state["active_alerts"]:
        # 先唤醒 alert_loop 线程使其立即退出，再从 active_alerts 中删除
        cancel_event = _alert_cancel_events.get(tid)
        if cancel_event:
            cancel_event.set()
        with lock:
            reminder = state["active_alerts"].pop(tid, {}).get("reminder", {})
    else:
        reminder = {}

    detail = {
        "action": "confirm_take",
        "medicine": reminder.get("medicine_name", ""),
        "user": reminder.get("user_name", ""),
        "photo_path": photo_path,
    }
    upload_log("confirm_take", detail, photo_path)
    tts_speak("已记录服药")
    update_gui_home()
    update_stock(reminder.get("medicine_id"), reminder.get("dose_count", 1))


def update_stock(medicine_id, used_count):
    if not medicine_id:
        return
    need_save = False
    need_low_alert = None
    with lock:
        for m in state["medicines"]:
            if m.get("id") == medicine_id:
                m["remaining"] = max(0, m.get("remaining", 0) - used_count)
                threshold = m.get("threshold", 5) * m.get("daily_count", 1)
                if m["remaining"] < threshold:
                    need_low_alert = m.copy()
                need_save = True
                break
    # I/O 和线程创建移至锁外，避免长时间持有全局锁导致线程饥饿
    if need_save:
        cfg = load_config()
        with lock:
            cfg["medicines"] = state["medicines"]
        save_config(cfg)
    if need_low_alert:
        threading.Thread(target=low_stock_alert, args=(need_low_alert,), daemon=True).start()


def low_stock_alert(medicine):
    msg = f"{medicine.get('name')} 余量不足，请及时补药"
    log(msg)
    tts_speak(msg)
    update_gui_status(msg, alert=True)
    if state["online"]:
        resp = query_refill(medicine.get("id"))
        if resp and resp.get("data"):
            cheapest = resp["data"]
            buy_msg = f"最优购: {cheapest.get('name')}，价格 {cheapest.get('price')} 元"
            tts_speak(buy_msg)


# ============== AI 药物识别 ==============

def recognize_medicine():
    if not state.get("camera_available"):
        tts_speak("摄像头未就绪，请手动核对药品")
        update_gui_home()
        return
    update_gui_status("正在识别药品...")
    photo_path = capture_photo(filename=f"ocr_{datetime.datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.jpg")
    if not photo_path:
        tts_speak("摄像头未就绪")
        update_gui_home()
        return

    text = ""
    # 尝试使用 pytesseract（如果设备已安装）
    try:
        import pytesseract
        from PIL import Image
        with Image.open(photo_path) as im:
            img = im.convert("L")
            text = pytesseract.image_to_string(img, lang="chi_sim+eng")
        log(f"OCR 结果: {text.strip()}")
    except Exception as e:
        log(f"OCR 失败或未安装 tesseract: {e}", "WARNING")
        text = ""

    if state["online"] and text.strip():
        resp = query_drug_by_ocr(text.strip())
        if resp and resp.get("code") == 0:
            info = resp.get("data", {})
            speak = f"这是 {info.get('name')}，{info.get('usage')}，每次 {info.get('dose')}"
            update_gui_status(speak)
            tts_speak(speak)
            return
    tts_speak("未能识别药品，请手动核对说明书")


# ============== 余量监测 ==============

# 已触发余量告警的药品 ID 集合，防止 calculate_remaining_days 重复创建线程 (CWE-400)
_low_stock_alerted_ids = set()

def calculate_remaining_days():
    global _low_stock_alerted_ids
    with lock:
        current_ids = set()
        for m in state["medicines"]:
            total = m.get("remaining", 0)
            per_time = m.get("per_time", 1)
            freq = m.get("frequency_per_day", 1)
            daily = per_time * freq
            if daily > 0:
                m["remaining_days"] = int(total / daily)
            else:
                m["remaining_days"] = 999
            med_id = m.get("id") or m.get("name")
            if med_id is not None:
                current_ids.add(med_id)
            if m["remaining_days"] < 5 and med_id not in _low_stock_alerted_ids:
                _low_stock_alerted_ids.add(med_id)
                threading.Thread(target=low_stock_alert, args=(m,), daemon=True).start()
        # 清理已恢复库存的药品告警状态，允许下次再次触发
        _low_stock_alerted_ids &= current_ids


# ============== GUI 更新 ==============

# GUI 模式与可刷新时钟对象（仅主页模式刷新，避免与提醒/状态界面冲突）
_gui_mode = "home"            # home / status / reminder
_clock_date_obj = None        # 主页日期文本对象（可 config 更新）
_clock_time_obj = None        # 主页时分秒文本对象（可 config 更新）
_clock_stop_event = threading.Event()

# 人脸 ID 右下角显示对象（所有界面均显示，由 face_thread 更新内容）
_face_id_obj = None
_face_id_stop_event = threading.Event()


def _format_date(now):
    return now.strftime("%Y-%m-%d")


def _format_time(now):
    return now.strftime("%H:%M:%S")


def _draw_face_id_label():
    """在屏幕右下角绘制人脸 ID 文本对象（小字号），供 face_thread 实时更新。
    无识别到人脸时文本为空（不显示）。每次 gui.clear() 后需重新调用。"""
    global _face_id_obj
    if not gui:
        return
    try:
        face_id = state.get("current_face_id")
        text = f"id{face_id}" if face_id is not None else ""
        _face_id_obj = gui.draw_text(
            x=238, y=238, text=text, font_size=10,
            color="#0066CC", origin="bottom_right",
        )
    except Exception as e:
        log(f"绘制人脸 ID 标签失败: {e}", "WARNING")


def _update_face_id_display(face_id):
    """更新屏幕右下角人脸 ID 显示（无 ID 时清空文本）"""
    if not gui or _face_id_obj is None:
        return
    try:
        text = f"id{face_id}" if face_id is not None else ""
        _face_id_obj.config(text=text)
    except Exception as _e:
        log(f"Face ID display update failed: {_e}", "DEBUG")


def update_gui_status(text, alert=False):
    """临时状态界面（不显示时钟，时钟线程会跳过非 home 模式）"""
    global _gui_mode
    if not gui:
        return
    try:
        _gui_mode = "status"
        color = "#FF4444" if alert else "#333333"
        gui.clear()
        gui.draw_text(x=120, y=40, text="智能服药提醒", font_size=20, color="#000000", origin="center")
        gui.draw_text(x=120, y=100, text=text, font_size=16, color=color, origin="center")
        status = "在线" if state["online"] else "离线模式"
        gui.draw_text(x=120, y=200, text=status, font_size=14, color="#666666", origin="center")
        _draw_face_id_label()
    except Exception as e:
        log(f"GUI 更新失败: {e}", "ERROR")


def update_gui_home():
    """返回主页界面，绘制日期与时分秒（由 clock_thread 每秒刷新）"""
    global _gui_mode, _clock_date_obj, _clock_time_obj
    if not gui:
        return
    try:
        gui.clear()
        _clock_date_obj = None
        _clock_time_obj = None
        gui.draw_text(x=120, y=30, text="智能服药提醒", font_size=18, color="#000000", origin="center")
        status = "在线" if state["online"] else "离线模式"
        gui.draw_text(x=120, y=65, text=status, font_size=12, color="#666666", origin="center")
        now = datetime.datetime.now(timezone.utc)
        # 日期行
        _clock_date_obj = gui.draw_text(
            x=120, y=120, text=_format_date(now),
            font_size=16, color="#333333", origin="center",
        )
        # 时分秒行（醒目蓝色）
        _clock_time_obj = gui.draw_text(
            x=120, y=165, text=_format_time(now),
            font_size=24, color="#0050FF", origin="center",
        )
        gui.draw_text(x=120, y=220, text="B键启动提醒 A键紧急", font_size=11, color="#666666", origin="center")
        _draw_face_id_label()
        _gui_mode = "home"
    except Exception as e:
        log(f"GUI 更新失败: {e}", "ERROR")


def update_gui_reminder(name, drug, dose):
    """显示吃药提醒界面（分两行避免文字过长换行）"""
    global _gui_mode
    if not gui:
        return
    try:
        _gui_mode = "reminder"
        gui.clear()
        gui.draw_text(x=120, y=40, text="该吃药了", font_size=20, color="#FF0000", origin="center")
        gui.draw_text(x=120, y=100, text=f"{name}，该吃 {drug}", font_size=16, color="#FF4444", origin="center")
        gui.draw_text(x=120, y=140, text=f"每次 {dose}", font_size=16, color="#FF4444", origin="center")
        gui.draw_text(x=120, y=220, text="按~A键确认已吃药", font_size=12, color="#666666", origin="center")
        _draw_face_id_label()
    except Exception as e:
        log(f"GUI 更新失败: {e}", "ERROR")


def clock_thread():
    """后台时钟刷新线程：仅在主页模式时每秒更新日期与时分秒文本对象"""
    while not _clock_stop_event.is_set():
        try:
            if gui and _gui_mode == "home":
                now = local_now()
                if _clock_time_obj is not None:
                    try:
                        _clock_time_obj.config(text=_format_time(now))
                    except Exception as _e:
                        log(f"Clock time update failed: {_e}", "DEBUG")
                if _clock_date_obj is not None:
                    try:
                        _clock_date_obj.config(text=_format_date(now))
                    except Exception as _e:
                        log(f"Clock date update failed: {_e}", "DEBUG")
        except Exception as e:
            log(f"时钟刷新失败: {e}", "WARNING")
        time.sleep(CLOCK_REFRESH_INTERVAL)


def face_thread():
    """后台人脸识别线程：持续读取 HuskylensV2 人脸识别结果，
    更新屏幕右下角 ID 显示，并在识别到 FACE_TRIGGER_ID 时触发吃药提醒。"""
    last_trigger_time = 0
    while not _face_id_stop_event.is_set():
        face_id = None
        try:
            if huskylens:
                huskylens.getResult(ALGORITHM_FACE_RECOGNITION)
                if huskylens.available(ALGORITHM_FACE_RECOGNITION):
                    center = huskylens.getCachedCenterResult(ALGORITHM_FACE_RECOGNITION)
                    if center:
                        rid = getattr(center, "ID", -1)
                        if rid and rid > 0:
                            face_id = rid
        except Exception as e:
            log(f"人脸识别读取失败: {e}", "WARNING")
        # 更新状态与屏幕右下角显示
        state["current_face_id"] = face_id
        _update_face_id_display(face_id)
        # 识别到指定 ID 时触发吃药提醒（冷却时间内不重复触发）
        now = time.time()
        if face_id == FACE_TRIGGER_ID and now - last_trigger_time > FACE_TRIGGER_COOLDOWN:
            if not state["active_alerts"]:
                last_trigger_time = now
                log(f"识别到 id{face_id}，触发吃药提醒")
                trigger_alert({
                    "id": f"face_{face_id}",
                    "user_name": f"id{face_id}老人",
                    "medicine_name": "测试药品",
                    "dose": "1粒",
                    "medicine_id": None,
                    "dose_count": 1,
                })
        time.sleep(FACE_POLL_INTERVAL)


# ============== 按钮处理 ==============

def on_take_button_pressed():
    """P21 已吃药按钮（~A）：仅在吃药提醒时确认已吃药"""
    log("已吃药按钮被按下")
    # 在锁内获取快照，防止 alert_loop 线程并发修改 active_alerts 导致 KeyError (CWE-362)
    with lock:
        active = dict(state["active_alerts"])
    if active:
        tid = next(iter(active))
        confirm_take(tid)


def on_emergency_button_pressed():
    """P28 A键：紧急呼叫（仅记录日志，不鸣叫，联网功能后续再接入）"""
    log("紧急按钮被按下（仅记录日志，联网呼叫功能待后续接入）", "WARNING")
    update_gui_status("已记录紧急呼叫", alert=True)


def on_remind_button_pressed():
    """P27 B键：直接启动吃药提醒"""
    log("提醒按钮被按下，直接启动吃药提醒")
    # 修复：使用带时间戳的唯一 ID，防止多次按压 B 键时因 ID 相同
    # 被 trigger_alert 的 active_alerts 检查静默忽略（CWE-682）
    unique_id = f"manual_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}"
    manual_reminder = {
        "id": unique_id,
        "user_name": "老人",
        "medicine_name": "测试药品",
        "dose": "1粒",
        "medicine_id": None,
        "dose_count": 1,
    }
    trigger_alert(manual_reminder)


# ============== 初始化与主循环 ==============

def init_hardware():
    global buzzer, button_take, button_emergency, button_remind, gui, huskylens
    # 先全部初始化为 None，确保 Board().begin() 异常时后续代码不会触发 NameError
    buzzer = None
    button_take = None
    button_emergency = None
    button_remind = None
    gui = None
    huskylens = None
    try:
        Board().begin()
        # 优先使用 pinpong 板载蜂鸣器（支持音效），回退到数字引脚
        try:
            from pinpong.extension.unihiker import buzzer as _buzzer
            buzzer = _buzzer
            log("使用 pinpong 板载蜂鸣器（音效模式）")
        except ImportError:
            buzzer = Pin(BUZZER_PIN, Pin.OUT)
            log("使用数字引脚蜂鸣器（兼容模式）")
        button_take = Pin(BUTTON_TAKE_PIN, Pin.IN)
        button_emergency = Pin(BUTTON_EMERGENCY_PIN, Pin.IN)
        button_remind = Pin(BUTTON_REMIND_PIN, Pin.IN)
        # HuskylensV2 I2C 人脸识别初始化
        try:
            huskylens = HuskylensV2_I2C()
            huskylens.knock()
            huskylens.switchAlgorithm(ALGORITHM_FACE_RECOGNITION)
            log("HuskylensV2 人脸识别初始化成功（I2C, FACE_RECOGNITION）")
        except Exception as e:
            log(f"HuskylensV2 初始化失败，人脸识别不可用: {e}", "WARNING")
            huskylens = None
        try:
            gui = GUI()
            log("GUI 初始化成功")
        except Exception as e:
            log(f"GUI 初始化失败，将以无界面模式运行: {e}", "WARNING")
            gui = None
        # 检测摄像头是否可用（通过 fswebcam 能否执行）
        r = subprocess.run(["which", "fswebcam"], shell=False, capture_output=True)
        state["camera_available"] = r.returncode == 0
        log("硬件初始化完成")
    except Exception as e:
        log(f"硬件初始化异常: {e}", "ERROR")


def init_network():
    cfg = load_config()
    ssid = cfg.get("wifi_ssid", WIFI_SSID)
    pwd = cfg.get("wifi_password", WIFI_PASSWORD)
    if ssid and connect_wifi(ssid, pwd):
        state["online"] = check_network()
        if state["online"]:
            register_device()
            sync_reminders()
            flush_local_logs()
    else:
        state["online"] = False
    log(f"网络状态: {'在线' if state['online'] else '离线'}")


def button_thread():
    last_take = 0
    last_emergency = 0
    last_remind = 0
    while True:
        try:
            now = time.time()
            # P21 已吃药按钮（~A）：按下高电平（1），松开低电平（0）
            if button_take and button_take.read_digital() == 1 and now - last_take > 2:
                last_take = now
                on_take_button_pressed()
            # P27 B键启动吃药提醒：按下低电平（0）
            if button_remind and button_remind.read_digital() == 0 and now - last_remind > 3:
                last_remind = now
                on_remind_button_pressed()
            # P28 A键紧急呼叫：按下低电平（0），仅记录日志
            if button_emergency and button_emergency.read_digital() == 0 and now - last_emergency > 3:
                last_emergency = now
                on_emergency_button_pressed()
        except Exception as e:
            log(f"按钮线程硬件读取异常（将在 0.5s 后重试）: {e}", "WARNING")
            time.sleep(0.5)
        time.sleep(0.1)


def main_loop():
    """用 time 循环替代 schedule"""
    last_minute = ""
    last_hour = -1
    last_stock_check = 0
    last_flush = 0
    last_network_check = 0

    while True:
        now = local_now()
        now_str = now.strftime("%H:%M")

        # 每分钟检查提醒（含固定时间提醒 9:00/13:00/17:00）
        if now_str != last_minute:
            last_minute = now_str
            check_reminders()
            check_fixed_reminders()

        # 每小时同步一次数据
        if now.hour != last_hour:
            last_hour = now.hour
            if state["online"]:
                sync_reminders()

        # 每 6 小时检查库存
        if time.time() - last_stock_check > 6 * 3600:
            last_stock_check = time.time()
            calculate_remaining_days()

        # 每 30 分钟刷新离线日志
        if time.time() - last_flush > 30 * 60:
            last_flush = time.time()
            if state["online"]:
                flush_local_logs()

        # 定期（每 30 秒）检查网络恢复，使用计时器替代 now.second % 30
        # 原实现依赖秒数取模，循环体耗时不稳定时可能跳过检查窗口 (CWE-682)
        if not state["online"] and time.time() - last_network_check > 30:
            last_network_check = time.time()
            if check_network():
                state["online"] = True
                register_device()
                sync_reminders()
                flush_local_logs()
                update_gui_status("网络已恢复")

        time.sleep(CHECK_INTERVAL)


def _graceful_shutdown(signum, frame):
    """SIGTERM 信号处理器：优雅关闭，保存当前状态并刷新离线日志。"""
    import signal
    signal.signal(signal.SIGTERM, signal.SIG_IGN)  # 防止重复触发
    print("[main] 收到 SIGTERM，正在优雅关闭...")
    # save_config(cfg) 需要配置字典；原实现无参调用必然抛 TypeError，
    # 又被 except Exception: pass 吞掉，导致关闭时状态从未落盘。
    # 信号处理器里不取全局 lock（可能死锁），只做 list 浅拷贝。
    try:
        cfg = load_config()
        cfg["medicines"] = list(state["medicines"])
        cfg["reminders"] = list(state["reminders"])
        save_config(cfg)
    except Exception as e:
        print(f"[main] 状态保存失败: {e}")
    try:
        flush_local_logs()
    except Exception as e:
        print(f"[main] 离线日志刷新失败: {e}")
    print("[main] 优雅关闭完成")
    sys.exit(0)


def main():
    ensure_dirs()
    log("程序启动")
    init_hardware()
    init_speech()
    update_gui_status("正在连接网络...")
    init_network()

    threading.Thread(target=button_thread, daemon=True).start()
    # 启动主界面时钟刷新线程（每秒更新年月日时分秒）
    threading.Thread(target=clock_thread, daemon=True).start()
    # 启动人脸识别线程（持续读取 HuskylensV2 人脸 ID 并更新屏幕右下角显示）
    threading.Thread(target=face_thread, daemon=True).start()

    update_gui_home()
    tts_speak("智能服药提醒已启动")

    main_loop()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("用户中断")
    except Exception:
        log(f"主程序异常: {traceback.format_exc()}", "CRITICAL")
    finally:
        stop_speech()
