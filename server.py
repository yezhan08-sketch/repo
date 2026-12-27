"""ESP32 資料接收與顯示伺服器
安裝: pip install flask
執行: python server.py  →  瀏覽器開 http://localhost:5000
"""
import hmac, json, os, threading, time, urllib.parse, urllib.request
from flask import Flask, jsonify, request, Response

app = Flask(__name__)
DATA_FILE = os.environ.get("DATA_FILE", "data.json")
# 對外公開時務必設定這兩個環境變數
API_KEY = os.environ.get("API_KEY", "")            # ESP32 上傳用的金鑰
VIEW_PASSWORD = os.environ.get("VIEW_PASSWORD", "")  # 看網頁用的密碼（帳號任意）
# 異常通知（Telegram）：到 Railway 的 Variables 新增這兩個。沒設定就不會發送
TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "")
MAX_RECORDS = 6000  # 以 15 秒一筆約 25 小時
CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(DATA_FILE)), "config.json")
PLANT_TYPES = {"succulent", "foliage", "herb", "fern", "flower", "custom"}
# 各類型的土壤濕度範圍（% ）。非「自訂」類型一律以這裡為準，ESP32 讀到的就是這個值
PRESET_RANGE = {"succulent": (15, 40), "foliage": (35, 65), "herb": (45, 75), "fern": (55, 85), "flower": (40, 70)}
# 禁止自動澆水的規則（高溫、低溫、悶濕時不澆水）；ESP32 會跟著澆水門檻一起讀取
DEFAULT_RULES = {"on": True, "hot": 0, "mid_s": 11, "mid_e": 15, "mid_t": 28, "cold": 10,
                 "night_s": 17, "night_e": 7, "night_c": 15, "humid": 85, "emerg": 0,
                 "cold_on": 0, "night_on": 0}
RULE_LIMITS = {"hot": (0, 50), "mid_s": (0, 23), "mid_e": (1, 24), "mid_t": (15, 45), "cold": (-10, 20),
               "night_s": (0, 23), "night_e": (0, 23), "night_c": (-5, 30), "humid": (50, 100), "emerg": (0, 30),
               "cold_on": (0, 1), "night_on": (0, 1)}
DEFAULT_NOTIFY = {"on": True, "offline": 5, "dry": 60, "nowater": True}   # 離線幾分鐘、過乾幾分鐘才通知
NOTIFY_LIMITS = {"offline": (2, 120), "dry": (10, 720)}
DEFAULT_CONFIG = {"name": "我的植物", "type": "foliage", "low": 35, "high": 65, "rules": DEFAULT_RULES,
                  "notify": DEFAULT_NOTIFY, "ver": 0}


def clean_notify(n):
    if not isinstance(n, dict):
        return None, "通知設定格式不正確"
    out = {"on": bool(n.get("on", True)), "nowater": bool(n.get("nowater", True))}
    for k, (lo, hi) in NOTIFY_LIMITS.items():
        try:
            v = int(n.get(k, DEFAULT_NOTIFY[k]))
        except (TypeError, ValueError):
            return None, "通知的分鐘數必須是整數"
        if not lo <= v <= hi:
            return None, "通知分鐘數超出範圍（%s 需介於 %d~%d）" % (k, lo, hi)
        out[k] = v
    return out, None


def clean_rules(r):
    """驗證規則，回傳 (規則, 錯誤訊息)"""
    if not isinstance(r, dict):
        return None, "規則格式不正確"
    out = {"on": bool(r.get("on", True))}
    for k, (lo, hi) in RULE_LIMITS.items():
        try:
            v = int(r.get(k, DEFAULT_RULES[k]))
        except (TypeError, ValueError):
            return None, "規則欄位必須是整數"
        if not lo <= v <= hi:
            return None, "規則數值超出範圍（%s 需介於 %d~%d）" % (k, lo, hi)
        out[k] = v
    if out["mid_s"] >= out["mid_e"]:
        return None, "正午時段的開始時間必須早於結束時間"
    if out["night_s"] == out["night_e"]:
        return None, "夜間時段的開始與結束時間不能相同"
    if out["hot"] and out["hot"] < 20:
        return None, "全天高溫門檻需為 0（停用）或 20~50"
    if out["hot"] and out["cold"] >= out["hot"]:
        return None, "低溫門檻必須小於高溫門檻"
    return out, None


def normalize(c):
    if c["type"] in PRESET_RANGE:
        c["low"], c["high"] = PRESET_RANGE[c["type"]]
    return c
lock = threading.Lock()
records = []
water_cmd = {"id": 0, "ts": 0}   # 待執行的遠端澆水指令；ESP32 領到並開始澆水後清除
remote_times = []                 # 近 24 小時的遠端澆水要求時間，用來限制次數
WATER_CMD_TTL_MS = 30000          # 指令 30 秒內沒被領走就作廢
COOLDOWN_MS = 5 * 60 * 1000       # 遠端澆水：每澆一次要等 5 分鐘（只算遠端，不受實體按鈕影響）
last_remote_ts = 0                # 最近一次「遠端」澆水（開始或結束）的時間；實體按鈕的冷卻由 ESP32 自己算，互不影響
REMOTE_MAX_PER_DAY = 5            # 每天最多遠端澆水次數
live = None            # 最新一筆（即時顯示用，不一定存進歷史）
HISTORY_GAP_MS = 15000  # 歷史紀錄最少相隔 15 秒才存一筆，ESP32 即使 5 秒傳一次也不會塞滿空間

if os.path.exists(DATA_FILE):
    try:
        with open(DATA_FILE, encoding="utf-8") as f:
            records = json.load(f)
    except Exception:
        records = []


def same(a, b):
    return hmac.compare_digest(a.encode(), b.encode())


@app.before_request
def auth():
    if (request.method, request.path) in {("POST", "/api/data"), ("GET", "/api/device-config")}:
        if API_KEY and not same(request.headers.get("X-API-Key", ""), API_KEY):
            return jsonify(error="API key 錯誤"), 401
        return
    if VIEW_PASSWORD:
        a = request.authorization
        if not a or not same(a.password or "", VIEW_PASSWORD):
            return Response("請輸入密碼", 401,
                            {"WWW-Authenticate": 'Basic realm="ESP32"'})


def load_config():
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            c = json.load(f)
        merged = normalize({**DEFAULT_CONFIG, **{k: c[k] for k in DEFAULT_CONFIG if k in c}})
        rules, err = clean_rules({**DEFAULT_RULES, **(merged.get("rules") or {})})
        merged["rules"] = rules if not err else dict(DEFAULT_RULES)
        nt, err = clean_notify({**DEFAULT_NOTIFY, **(merged.get("notify") or {})})
        merged["notify"] = nt if not err else dict(DEFAULT_NOTIFY)
        merged["ver"] = int(merged.get("ver") or 0)
        return merged
    except Exception:
        return {**DEFAULT_CONFIG, "rules": dict(DEFAULT_RULES), "notify": dict(DEFAULT_NOTIFY)}


config = load_config()


def cfg_out():
    return {**config, "tg": bool(TG_TOKEN and TG_CHAT)}   # tg：伺服器有沒有設定 Telegram（不會洩漏金鑰）


@app.get("/api/config")
def get_config():
    with lock:
        return jsonify(cfg_out())


@app.get("/api/device-config")
def device_config():
    # 給 ESP32 讀取澆水門檻；驗證在 before_request 用 X-API-Key 處理
    with lock:
        r = config["rules"]
        flat = {"r_" + k: v for k, v in r.items() if k != "on"}
        return jsonify(low=config["low"], high=config["high"], ver=config["ver"], r_on=1 if r["on"] else 0, **flat)


@app.post("/api/config")
def set_config():
    d = request.get_json(silent=True)
    if not isinstance(d, dict):
        return jsonify(error="請送出 JSON 物件"), 400
    name = str(d.get("name", "")).strip()[:20] or DEFAULT_CONFIG["name"]
    ptype = d.get("type")
    if ptype not in PLANT_TYPES:
        return jsonify(error="植物類型不正確"), 400
    if ptype in PRESET_RANGE:
        low, high = PRESET_RANGE[ptype]
    else:
        try:
            low, high = int(d.get("low")), int(d.get("high"))
        except (TypeError, ValueError):
            return jsonify(error="門檻必須是整數"), 400
        if not (5 <= low <= 80):
            return jsonify(error="太乾門檻需介於 5~80（ESP32 只接受這個範圍）"), 400
        if not (low < high <= 100):
            return jsonify(error="偏濕門檻必須大於太乾門檻，且不超過 100"), 400
    new = normalize({"name": name, "type": ptype, "low": low, "high": high})
    rules_in = d.get("rules")
    if rules_in is not None:
        rules, err = clean_rules(rules_in)
        if err:
            return jsonify(error=err), 400
        new["rules"] = rules
    notify_in = d.get("notify")
    if notify_in is not None:
        nt, err = clean_notify(notify_in)
        if err:
            return jsonify(error=err), 400
        new["notify"] = nt
    with lock:
        new["ver"] = config["ver"] + 1   # 每次儲存加 1，ESP32 回報讀到哪一版，網頁據此顯示是否已同步
        config.update(new)
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(config, f, ensure_ascii=False)
        return jsonify(cfg_out())


def save():
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(records, f, ensure_ascii=False)


@app.post("/api/data")
def upload():
    d = request.get_json(silent=True)
    if not isinstance(d, dict):
        return jsonify(error="請送出 JSON 物件"), 400
    rec = {
        "ts": int(time.time() * 1000),
        "device": str(d.get("device", "esp32")),
        # 除了 device 以外的數字欄位都會被記錄與顯示
        "values": {k: v for k, v in d.items()
                   if k != "device" and isinstance(v, (int, float)) and not isinstance(v, bool)},
    }
    global live
    global last_remote_ts
    v = rec["values"]
    if v.get("water_src") == 3:
        last_remote_ts = rec["ts"]
    if v.get("water_src") == 3 and v.get("watering") == 1:
        water_cmd["id"] = 0                       # ESP32 已經開始遠端澆水，指令完成
        notify("💧 遠端澆水已執行（3 秒）")
    with lock:
        live = rec
        # 澆水開始／結束的通知一定存；一般數據至少相隔 15 秒才存進歷史
        if "water_src" in rec["values"] or not records or rec["ts"] - records[-1]["ts"] >= HISTORY_GAP_MS:
            records.append(rec)
            del records[:-MAX_RECORDS]
            save()
    now = rec["ts"]
    pending = water_cmd["id"] if water_cmd["id"] and now - water_cmd["ts"] < WATER_CMD_TTL_MS else 0
    return jsonify(ok=True, water_cmd=pending)   # ESP32 每次上傳順便領取「待執行的遠端澆水」


def send_tg(text):
    """送出 Telegram 訊息，回傳 (成功與否, 錯誤訊息)"""
    if not (TG_TOKEN and TG_CHAT):
        return False, "伺服器還沒有設定 TELEGRAM_BOT_TOKEN 與 TELEGRAM_CHAT_ID"
    try:
        data = urllib.parse.urlencode({"chat_id": TG_CHAT, "text": text}).encode()
        req = urllib.request.Request("https://api.telegram.org/bot%s/sendMessage" % TG_TOKEN, data=data)
        with urllib.request.urlopen(req, timeout=10) as r:
            return (r.status == 200), "" if r.status == 200 else "HTTP %d" % r.status
    except Exception as e:
        return False, "發送失敗：%s" % type(e).__name__   # 不輸出完整錯誤，避免網址裡的金鑰被記錄


def notify(text):
    """在背景發送通知（不拖慢 ESP32 的上傳）。沒開啟通知或沒設定 Telegram 就略過"""
    if not (config.get("notify", {}).get("on") and TG_TOKEN and TG_CHAT):
        return
    threading.Thread(target=send_tg, args=("🌱 " + config["name"] + "\n" + text,), daemon=True).start()


def csrf_ok():
    # 網頁帶著瀏覽器記住的密碼，別的網站也可能偷偷送出請求；要求自訂標頭可以擋掉這種跨站請求
    return request.headers.get("X-Requested-With") == "plant"


@app.post("/api/water")
def remote_water():
    if not csrf_ok():
        return jsonify(error="請從網頁操作"), 403
    now = int(time.time() * 1000)
    with lock:
        if not live or now - live["ts"] > 30000:
            return jsonify(error="ESP32 目前離線，無法澆水"), 409
        if water_cmd["id"] and now - water_cmd["ts"] < WATER_CMD_TTL_MS:
            return jsonify(error="已經有一個澆水指令在等待 ESP32 執行"), 409
        recent = [t for t in remote_times if now - t < 86400e3]
        left = COOLDOWN_MS - (now - max([last_remote_ts] + recent))
        if left > 0:
            return jsonify(error="剛澆過水，還要等 %d 分 %d 秒" % (left // 60000, left % 60000 // 1000 + 1), cooldown_left=left), 429
        if len(recent) >= REMOTE_MAX_PER_DAY:
            return jsonify(error="今天遠端澆水已達 %d 次上限" % REMOTE_MAX_PER_DAY), 429
        recent.append(now)
        remote_times[:] = recent
        water_cmd["id"] = int(now / 1000) % 2000000000
        water_cmd["ts"] = now
    return jsonify(ok=True)


@app.post("/api/notify-test")
def notify_test():
    if not csrf_ok():
        return jsonify(error="請從網頁操作"), 403
    ok, err = send_tg("🌱 " + config["name"] + "\n✅ 測試通知：Telegram 通知設定成功！")
    return (jsonify(ok=True), 200) if ok else (jsonify(error=err), 400)


# ---------- 異常偵測（背景執行緒，每 30 秒檢查一次）----------
BLOCK_NAMES = {1: "高溫", 2: "烈日正午", 3: "低溫", 4: "傍晚／深夜低溫", 5: "傍晚／深夜悶濕"}
alert = {"offline": False, "dry_since": None, "dry_alert": 0, "nowater_alert": 0, "seen": set(), "checks": []}


def check_alerts():
    now = int(time.time() * 1000)
    with lock:
        nt = dict(config["notify"])
        high = config["high"]
        last = live or (records[-1] if records else None)
        recent = [r for r in records[-400:] if now - r["ts"] < 20 * 60e3]
    if not nt["on"] or not last:
        return
    age = now - last["ts"]
    v = last["values"]

    # 1) 離線 / 恢復
    if age > nt["offline"] * 60e3:
        if not alert["offline"]:
            alert["offline"] = True
            notify("⚠️ ESP32 已經 %d 分鐘沒有回報（可能斷電或 WiFi 斷線）" % (age // 60000))
        return
    if alert["offline"]:
        alert["offline"] = False
        notify("✅ ESP32 已經恢復連線")

    # 2) 土壤太乾太久
    soil, low = v.get("soil"), v.get("soil_low", config["low"])
    if soil is not None and soil < low:
        alert["dry_since"] = alert["dry_since"] or now
        if now - alert["dry_since"] >= nt["dry"] * 60e3 and now - alert["dry_alert"] > 6 * 3600e3:
            alert["dry_alert"] = now
            why = BLOCK_NAMES.get(int(v.get("water_block", 0)))
            notify("🏜️ 土壤已經乾了超過 %d 分鐘（目前 %s%%，門檻 %s%%）%s" % (
                nt["dry"], soil, low, "\n原因：自動澆水被暫停（" + why + "）" if why else "\n請檢查水箱、水泵和水管"))
    else:
        alert["dry_since"] = None

    # 3) 澆水後土壤沒有變濕（水箱沒水、水管脫落、水泵故障）
    if nt["nowater"]:
        for r in recent:
            rv = r["values"]
            if rv.get("water_src") and rv.get("watering") == 0 and r["ts"] not in alert["seen"] and rv.get("soil") is not None:
                alert["seen"].add(r["ts"])
                alert["checks"].append((r["ts"] + 6 * 60e3, rv["soil"]))
        due = [c for c in alert["checks"] if now >= c[0]]
        alert["checks"] = [c for c in alert["checks"] if now < c[0]]
        if due and soil is not None and now - alert["nowater_alert"] > 3600e3:
            _, base = due[-1]
            if base < high and soil - base < 2:
                alert["nowater_alert"] = now
                notify("🚰 澆水 6 分鐘後，土壤濕度沒有上升（%s%% → %s%%）\n可能水箱沒水、水管脫落或水泵故障，請檢查" % (base, soil))


def monitor():
    while True:
        time.sleep(30)
        try:
            check_alerts()
        except Exception:
            pass


if not os.environ.get("NO_MONITOR"):
    threading.Thread(target=monitor, daemon=True).start()


@app.get("/api/data")
def read():
    try:
        limit = max(1, min(int(request.args.get("limit", 200)), MAX_RECORDS))
    except ValueError:
        limit = 200
    with lock:
        out = records[-limit:]
        if live is not None and (not out or live["ts"] > out[-1]["ts"]):
            out = out + [live]   # 附上最新一筆，網頁看起來是即時的
        return jsonify(out)


@app.post("/api/clear")
def clear():
    global live
    with lock:
        records.clear()
        live = None
        save()
    return jsonify(ok=True)


PAGE = r"""<!DOCTYPE html>
<html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>我的植物</title>
<link rel="icon" href="data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 100 100%22><text y=%22.9em%22 font-size=%2290%22>🌱</text></svg>">
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.1/dist/chart.umd.min.js"></script>
<style>
:root{
  --bg1:#eef6ea;--bg2:#f8fbf5;--card:#ffffff;--text:#1f2d1f;--muted:#6b7d6b;--line:#dce7d8;
  --ok:#3f9b4f;--dry:#e07a3f;--wet:#3b82c4;--sun:#e0a82e;--temp:#d9534f;--hum:#3b82c4;
}
@media(prefers-color-scheme:dark){:root{
  --bg1:#0e1611;--bg2:#121c15;--card:#18241b;--text:#e6efe6;--muted:#93a593;--line:#26372b;
  --ok:#5cc16d;--dry:#f09156;--wet:#5fa3e0;--sun:#f0c04a;--temp:#ef7470;--hum:#5fa3e0;
}}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;color:var(--text);
  background:linear-gradient(180deg,var(--bg1),var(--bg2));
  font-family:system-ui,"Noto Sans TC","PingFang TC","Microsoft JhengHei",sans-serif}
.wrap{max-width:1000px;margin:0 auto;padding:18px 16px 40px}
header{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;margin-bottom:16px}
h1{margin:0;font-size:24px;letter-spacing:.5px}
h1 span{margin-right:6px}
#status{font-size:13px;color:var(--muted);background:var(--card);border:1px solid var(--line);
  padding:5px 12px;border-radius:999px}
#status::before{content:"";display:inline-block;width:8px;height:8px;border-radius:50%;
  background:var(--dry);margin-right:7px}
#status.on::before{background:var(--ok)}
.top{display:grid;grid-template-columns:minmax(260px,340px) 1fr;gap:14px;margin-bottom:14px}
.card{background:var(--card);border:1px solid var(--line);border-radius:18px;padding:16px;
  box-shadow:0 1px 3px rgba(0,0,0,.04)}
.gaugebox{display:flex;flex-direction:column;align-items:center;justify-content:center;text-align:center}
.gaugebox .title{font-size:14px;color:var(--muted);margin-bottom:6px}
.ring{position:relative;width:200px;height:200px}
.ring svg{width:100%;height:100%;transform:rotate(-90deg)}
.ring .bg{stroke:var(--line)}
.ring .arc{transition:stroke-dasharray .6s ease,stroke .4s}
.ring .mid{position:absolute;inset:0;display:flex;flex-direction:column;align-items:center;justify-content:center}
.ring .num{font-size:46px;font-weight:700;line-height:1}
.ring .num small{font-size:20px;font-weight:500;color:var(--muted)}
.v2{font-size:17px;line-height:1.7;margin-top:4px}.v2 b{font-size:24px}
#remoteBtn{margin-top:10px;background:#1976d2;color:#fff;border:0;border-radius:24px;padding:10px 22px;font-size:15px;font-weight:700;cursor:pointer}
#remoteBtn:disabled{background:var(--line);color:var(--muted);cursor:not-allowed}
#remoteBtn.arm{background:#e65100;animation:pulse .8s ease-in-out infinite}
@keyframes pulse{50%{transform:scale(1.05)}}
#remoteMsg{margin-top:6px;font-size:12.5px;color:var(--muted);min-height:16px;text-align:center}
.rules h4 + .hint + .chk{margin-top:6px}
#nTg{font-size:12.5px;color:var(--muted)}
#waterBanner{position:fixed;top:12px;left:50%;transform:translateX(-50%) translateY(-90px);z-index:50;
  background:#1976d2;color:#fff;padding:10px 20px;border-radius:30px;font-weight:700;font-size:16px;
  box-shadow:0 6px 20px rgba(25,118,210,.4);transition:transform .35s ease;pointer-events:none;white-space:nowrap}
#waterBanner.show{transform:translateX(-50%) translateY(0)}
#waterNote{margin-top:8px;font-size:13px;color:var(--muted);min-height:18px;text-align:center}
#waterNote.go{color:#1976d2;font-weight:700;font-size:15px}
#waterNote .drop{display:inline-block;animation:drip 1s ease-in infinite}
#waterNote .drop:nth-child(2){animation-delay:.33s}#waterNote .drop:nth-child(3){animation-delay:.66s}
@keyframes drip{0%{transform:translateY(-6px);opacity:0}30%{opacity:1}100%{transform:translateY(8px);opacity:0}}
#waterBar{height:6px;border-radius:3px;background:var(--line);margin:6px auto 0;width:160px;overflow:hidden;display:none}
#waterBar i{display:block;height:100%;width:0;background:#1976d2;transition:width 1s linear}
.ring.watering .arc{stroke:#1976d2}
@media (prefers-reduced-motion:reduce){#waterNote .drop{animation:none}}
#soilText{margin-top:10px;font-size:17px;font-weight:600}
#soilHint{font-size:13px;color:var(--muted);margin-top:2px}
#syncNote{font-size:12px;color:var(--muted);margin-top:8px}
#syncNote.ok{color:var(--ok)}
#blockNote{font-size:12px;color:var(--dry);margin-top:4px}
.grid{display:grid;grid-template-columns:repeat(2,1fr);gap:14px}
.small .k{font-size:14px;color:var(--muted)}
.small .v{font-size:34px;font-weight:700;margin-top:6px}
.small .v small{font-size:15px;font-weight:500;color:var(--muted);margin-left:3px}
.sec{margin-bottom:14px}
.sechead{display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;flex-wrap:wrap;gap:6px}
.sechead strong{font-size:16px}
.seg{display:flex;border:1px solid var(--line);border-radius:10px;overflow:hidden}
.seg button{border:0;background:none;color:var(--muted);padding:5px 12px;cursor:pointer;font-size:13px}
.seg button.on{background:var(--ok);color:#fff}
.chart{position:relative;height:250px}
.chart.short{height:200px}
.tablewrap{overflow-x:auto;max-height:280px;overflow-y:auto}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{text-align:left;padding:7px 10px;border-bottom:1px solid var(--line);white-space:nowrap}
th{color:var(--muted);font-weight:600;position:sticky;top:0;background:var(--card)}
.foot{display:flex;justify-content:space-between;align-items:center;font-size:12px;color:var(--muted);margin-top:6px}
.foot button{background:none;border:1px solid var(--line);color:var(--muted);border-radius:8px;padding:4px 10px;cursor:pointer}
.hbtn{background:var(--card);border:1px solid var(--line);color:var(--text);border-radius:999px;padding:5px 12px;font-size:13px;cursor:pointer}
.hright{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
#cfg{margin-bottom:14px}
.cfgrow{display:flex;gap:12px;flex-wrap:wrap;margin-bottom:10px;align-items:flex-end}
.cfgrow label{display:flex;flex-direction:column;gap:4px;font-size:13px;color:var(--muted);flex:1;min-width:140px}
.cfgrow input,.cfgrow select{font:inherit;color:var(--text);background:var(--bg2);border:1px solid var(--line);border-radius:10px;padding:8px 10px}
.cfgrow input:disabled{opacity:.55}
.rules{border-top:1px solid var(--line);padding-top:12px;margin-bottom:10px}
.rules h4{margin:0 0 4px;font-size:14px}
.rules .hint{font-size:12px;color:var(--muted);margin-bottom:10px;line-height:1.6}
.chk{display:flex!important;flex-direction:row!important;align-items:center;gap:8px;color:var(--text)!important;font-size:14px!important;margin-bottom:10px}
.chk input{width:18px;height:18px}
.rgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(190px,1fr));gap:10px}
.rgrid label{display:flex;flex-direction:column;gap:4px;font-size:12px;color:var(--muted)}
.rgrid input{font:inherit;color:var(--text);background:var(--bg2);border:1px solid var(--line);border-radius:10px;padding:7px 10px}
#rReset,#nTest{background:none;border:1px solid var(--line);color:var(--muted);border-radius:8px;padding:4px 10px;cursor:pointer;font-size:12px;margin-top:10px}
#cfgInfo{font-size:13px;color:var(--muted);line-height:1.7;margin-bottom:10px}
#cfgInfo b{color:var(--text)}
#cfgSave{background:var(--ok);color:#fff;border:0;border-radius:10px;padding:8px 18px;cursor:pointer;font-size:14px}
#cfgMsg{font-size:13px;color:var(--muted)}
.tag{display:inline-block;margin-top:6px;font-size:12px;border-radius:999px;padding:2px 9px}
.tag:empty{display:none}
.tag.good{background:color-mix(in srgb,var(--ok) 18%,transparent);color:var(--ok)}
.tag.cold{background:color-mix(in srgb,var(--wet) 18%,transparent);color:var(--wet)}
.tag.hot{background:color-mix(in srgb,var(--temp) 18%,transparent);color:var(--temp)}
.tag.dim{background:color-mix(in srgb,var(--sun) 22%,transparent);color:var(--sun)}
#typeBadge{font-size:13px;color:var(--muted);margin-left:4px;font-weight:400}
.info{display:grid;grid-template-columns:auto 1fr;gap:24px;align-items:center;margin-bottom:14px}
.clockbox{padding-right:24px;border-right:1px solid var(--line)}
.time{font-size:52px;font-weight:700;line-height:1;letter-spacing:1px}
.time small{font-size:22px;font-weight:500;color:var(--muted);letter-spacing:0}
#date{margin-top:8px;font-size:14px;color:var(--muted)}
.wx{display:flex;align-items:center;gap:18px;flex-wrap:wrap}
.wxmain{display:flex;align-items:center;gap:10px}
.wxicon{font-size:46px;line-height:1}
.wxtemp{font-size:34px;font-weight:700;line-height:1}
.wxtemp small{font-size:16px;font-weight:500;color:var(--muted)}
#wxDesc{font-size:14px;color:var(--muted);margin-top:4px}
.wxmeta{font-size:13px;color:var(--muted);line-height:1.8}
.wxmeta b{color:var(--text);font-weight:600}
#wxPlace{color:var(--text);font-weight:600;font-size:14px}
.wxmsg{font-size:14px;color:var(--muted)}
#wxCard{margin-bottom:14px}
#wxCard h3{margin:0 0 10px;font-size:15px}
.wxdays{display:grid;grid-template-columns:repeat(7,1fr);gap:8px}
.wxd{text-align:center;padding:8px 2px;border-radius:12px;background:color-mix(in srgb,var(--line) 35%,transparent);font-size:12.5px;line-height:1.5}
.wxd.today{outline:2px solid var(--accent,#43a047);background:color-mix(in srgb,#43a047 12%,transparent)}
.wxd .dn{color:var(--muted);font-weight:600}
.wxd .di{font-size:26px;line-height:1.3}
.wxd .dt b{font-weight:700}
.wxd .dr{color:#1976d2}
.wxd.past{opacity:.85}
.wxd{cursor:pointer;transition:transform .12s}
.wxd:hover{transform:translateY(-2px)}
.wxd.sel{background:color-mix(in srgb,#43a047 22%,transparent);outline:2px solid #66e07a;animation:glow 1.6s ease-in-out infinite}
@keyframes glow{0%,100%{box-shadow:0 0 6px 1px rgba(102,224,122,.55),0 0 0 0 rgba(102,224,122,0)}50%{box-shadow:0 0 18px 5px rgba(102,224,122,.85)}}
@media (prefers-reduced-motion:reduce){.wxd.sel{animation:none;box-shadow:0 0 14px 3px rgba(102,224,122,.8)}}
#wxHourBox{margin-top:4px;padding:2px 10px 6px;border-radius:14px;border:1.5px solid #66e07a;box-shadow:0 0 14px rgba(102,224,122,.45);animation:fadein .25s ease}
@keyframes fadein{from{opacity:0;transform:translateY(-4px)}to{opacity:1;transform:none}}
#wxHourTitle{margin:14px 0 8px;font-size:14px;font-weight:600}
.wxh{display:flex;gap:6px;overflow-x:auto;padding-bottom:6px;scroll-behavior:smooth}
.wxh div.h{flex:0 0 58px;text-align:center;padding:6px 2px;border-radius:10px;background:color-mix(in srgb,var(--line) 30%,transparent);font-size:12px;line-height:1.5}
.wxh div.h.now{outline:2px solid #43a047}
.wxh .hn{color:var(--muted);font-weight:600}
.wxh .hi{font-size:20px;line-height:1.3}
.wxh .hr{color:#1976d2}
.wxh .hh{color:var(--muted);font-size:11px}
#wxRainSum{margin-top:10px;font-size:13px;color:var(--muted)}
@media(max-width:560px){.wxdays{grid-template-columns:repeat(4,1fr)}}
.wxmsg button{margin-left:8px;border:1px solid var(--line);background:none;color:var(--ok);border-radius:8px;padding:3px 10px;cursor:pointer}
@media(max-width:720px){.top{grid-template-columns:1fr}.small .v{font-size:28px}
.info{grid-template-columns:1fr;gap:14px}.clockbox{padding-right:0;border-right:0;border-bottom:1px solid var(--line);padding-bottom:12px}.time{font-size:44px}}
</style></head>
<body><div class="wrap">
<header>
  <h1><span>🌱</span><b id="name"></b><span id="typeBadge"></span></h1>
  <div class="hright"><div id="status">等待資料…</div><button class="hbtn" id="cfgBtn">⚙️ 植物設定</button></div>
</header>

<div class="card" id="cfg" hidden>
  <div class="cfgrow">
    <label>植物名稱<input id="cfgName" maxlength="20" placeholder="例如：小綠"></label>
    <label>植物類型<select id="cfgType"></select></label>
  </div>
  <div class="cfgrow">
    <label>太乾門檻（%，會同步給 ESP32）<input id="cfgLow" type="number" min="5" max="80"></label>
    <label>偏濕門檻（%）<input id="cfgHigh" type="number" min="1" max="100"></label>
  </div>
  <div class="rules">
    <h4>🚫 禁止自動澆水的條件</h4>
    <div class="hint">高溫、低溫、悶濕時澆水容易傷根或爛根。條件成立時 ESP32 會暫停<b>自動</b>澆水，條件解除後立刻補澆；手動按鈕不受影響。時段規則需要 ESP32 取得時間（連網校時或接時鐘模組）。</div>
    <label class="chk"><input type="checkbox" id="rOn"> 啟用禁澆規則</label>
    <div class="rgrid">
      <label>全天高溫禁澆：溫度 ≥（°C，0 = 停用）<input id="rHot" type="number"></label>
      <label class="chk"><input type="checkbox" id="rColdOn"> 啟用低溫禁澆</label>
      <label>低溫禁澆：溫度 ≤（°C，任何時間）<input id="rCold" type="number"></label>
      <label>正午時段 開始（時，0~23）<input id="rMidS" type="number"></label>
      <label>正午時段 結束（時，不含）<input id="rMidE" type="number"></label>
      <label>正午禁澆：溫度 ≥（°C）<input id="rMidT" type="number"></label>
      <label class="chk"><input type="checkbox" id="rNightOn"> 啟用夜間禁澆（低溫／悶濕）</label>
      <label>夜間時段 開始（時，可跨午夜）<input id="rNightS" type="number"></label>
      <label>夜間時段 結束（時）<input id="rNightE" type="number"></label>
      <label>夜間低溫禁澆：溫度 ≤（°C）<input id="rNightC" type="number"></label>
      <label>夜間悶濕禁澆：空氣濕度 ≥（%）<input id="rHumid" type="number"></label>
      <label>緊急澆水：土壤低於（%，0 = 不啟用）<input id="rEmerg" type="number"></label>
    </div>
    <button id="rReset" type="button">還原預設規則</button>
  </div>
  <div class="rules">
    <h4>🔔 異常通知（Telegram）</h4>
    <div class="hint">ESP32 離線、土壤太乾太久、澆水後沒變濕時，會傳訊息到你的 Telegram。<span id="nTg"></span></div>
    <label class="chk"><input type="checkbox" id="nOn"> 啟用通知</label>
    <div class="rgrid">
      <label>離線多久通知（分鐘）<input id="nOffline" type="number"></label>
      <label>土壤太乾多久通知（分鐘）<input id="nDry" type="number"></label>
      <label class="chk"><input type="checkbox" id="nNoWater"> 澆水後沒變濕也通知</label>
    </div>
    <button id="nTest" type="button">傳送測試通知</button> <span id="nTestMsg"></span>
  </div>
  <div id="cfgInfo"></div>
  <div class="cfgrow"><button id="cfgSave">儲存設定</button><span id="cfgMsg"></span></div>
</div>

<div class="card info">
  <div class="clockbox">
    <div class="time"><span id="clock">--:--</span><small id="sec">:--</small></div>
    <div id="date"></div>
  </div>
  <div class="wx">
    <div class="wxmain" id="wxMain" hidden>
      <span class="wxicon" id="wxIcon">🌤️</span>
      <div><div class="wxtemp"><span id="wxT">--</span><small>°C</small></div><div id="wxDesc"></div></div>
    </div>
    <div class="wxmeta" id="wxMeta" hidden>
      <div id="wxPlace">📍 --</div>
      <div>體感 <b id="wxFeel">--</b>°C ・ 濕度 <b id="wxH">--</b>% ・ 風速 <b id="wxWind">--</b> km/h</div>
      <div>今日 <b id="wxLo">--</b>~<b id="wxHi">--</b>°C ・ 降雨機率 <b id="wxRain">--</b>%</div>
    </div>
    <div class="wxmsg" id="wxMsg">取得天氣中…</div>
  </div>
</div>

<div class="card" id="wxCard" hidden>
  <h3>🌦️ 近幾天天氣 <small style="font-weight:400;color:var(--muted)">（前 3 天、今天、未來 3 天，點一天看每小時，再點一次收起）</small></h3>
  <div class="wxdays" id="wxDays"></div>
  <div id="wxHourBox" hidden>
    <div id="wxHourTitle"></div>
    <div class="wxh" id="wxHours"></div>
  </div>
  <div id="wxRainSum"></div>
</div>

<div id="waterBanner"></div>
<div class="top">
  <div class="card gaugebox">
    <div class="title">土壤濕度</div>
    <div class="ring">
      <svg viewBox="0 0 160 160">
        <circle class="bg" cx="80" cy="80" r="70" fill="none" stroke-width="14"/>
        <circle class="arc" id="arc" cx="80" cy="80" r="70" fill="none" stroke-width="14" stroke-linecap="round" stroke-dasharray="0 440"/>
      </svg>
      <div class="mid"><div class="num"><span id="pct">--</span><small>%</small></div></div>
    </div>
    <div id="soilText">等待資料</div>
    <div id="soilHint"></div>
    <div id="syncNote"></div>
    <div id="blockNote"></div>
    <div id="waterNote"></div>
    <div id="waterBar"><i></i></div>
    <button id="remoteBtn" type="button" disabled>💧 遠端澆水（3 秒）</button>
    <div id="remoteMsg"></div>
  </div>
  <div class="grid">
    <div class="card small"><div class="k">🌡️ 溫度</div><div class="v"><span id="t">--</span><small>°C</small></div><span class="tag" id="tTag"></span></div>
    <div class="card small"><div class="k">💧 空氣濕度</div><div class="v"><span id="h">--</span><small>%</small></div></div>
    <div class="card small"><div class="k">☀️ 光照</div><div class="v"><span id="l">--</span><small>%</small></div><span class="tag" id="lTag"></span></div>
    <div class="card small"><div class="k">🚿 今日澆水</div><div class="v2"><div>🖐️ 手動 <b id="wm">--</b> 次</div><div>🤖 自動 <b id="wa">--</b> 次</div><div>🌐 遠端 <b id="wr">--</b> 次</div></div></div>
  </div>
</div>

<div class="card sec">
  <div class="sechead"><strong>土壤濕度趨勢</strong>
    <div class="seg" id="seg"><button data-r="1" class="on">1 小時</button><button data-r="6">6 小時</button><button data-r="24">24 小時</button></div>
  </div>
  <div class="chart"><canvas id="cSoil"></canvas></div>
</div>

<div class="card sec">
  <div class="sechead"><strong>🌡️ 溫度趨勢</strong></div>
  <div class="chart short"><canvas id="cTemp"></canvas></div>
</div>

<div class="card sec">
  <div class="sechead"><strong>💧 空氣濕度趨勢</strong></div>
  <div class="chart short"><canvas id="cHum"></canvas></div>
</div>

<div class="card sec">
  <div class="sechead"><strong>☀️ 光照趨勢</strong></div>
  <div class="chart short"><canvas id="cLight"></canvas></div>
</div>

<div class="card sec">
  <div class="sechead"><strong>最近紀錄</strong></div>
  <div class="tablewrap"><table id="table"></table></div>
  <div class="foot"><span>資料每 3 秒自動更新</span><button id="clear">清除全部資料</button></div>
</div>
</div>

<script>
// 各類型的一般建議值（粗略參考；土壤 % 取決於你的感測器校準，請依實際植物微調）
const PROFILES = {
  succulent:{label:"多肉・仙人掌",low:15,high:40,tmin:10,tmax:32,lmin:50,tip:"喜歡乾燥與強光，土壤乾透再澆，寧可少水不要多水。"},
  foliage:{label:"觀葉植物",low:35,high:65,tmin:18,tmax:30,lmin:25,tip:"土壤表面乾了再澆，避免長期積水造成爛根。"},
  herb:{label:"香草・蔬菜",low:45,high:75,tmin:15,tmax:30,lmin:45,tip:"生長快、耗水多，土壤保持微濕，需要充足光照。"},
  fern:{label:"蕨類・喜濕植物",low:55,high:85,tmin:16,tmax:28,lmin:15,tip:"喜歡濕潤和散射光，不要讓土壤乾透。"},
  flower:{label:"開花植物",low:40,high:70,tmin:15,tmax:30,lmin:40,tip:"開花期需水量較大，光線不足會影響開花。"},
  custom:{label:"自訂",low:30,high:70,tmin:10,tmax:35,lmin:0,tip:"依你的植物自行設定門檻。"}
};
const RULE_DEFAULTS = { on: true, hot: 0, mid_s: 11, mid_e: 15, mid_t: 28, cold: 10, night_s: 17, night_e: 7, night_c: 15, humid: 85, emerg: 0, cold_on: 0, night_on: 0 };
const RULE_CHECKS = { cold_on: "rColdOn", night_on: "rNightOn" };
const RULE_FIELDS = { hot: "rHot", cold: "rCold", mid_s: "rMidS", mid_e: "rMidE", mid_t: "rMidT", night_s: "rNightS", night_e: "rNightE", night_c: "rNightC", humid: "rHumid", emerg: "rEmerg" };
let cfg = { name: "我的植物", type: "foliage", low: 35, high: 65, rules: RULE_DEFAULTS, ver: 0 };
let lastCfgVer = null, lastTimeOk = null;
let lastRemoteEvt = null, lastWaterEvt = null, lastSoilNow = null, lastOnline = false, remoteSentAt = 0, remoteArm = false, remoteTimer = null;   // 澆水動畫用
let lastBlock = 0;   // ESP32 回報的禁澆原因，0 = 可澆水
const BLOCKS = { 1: "高溫", 2: "烈日正午", 3: "低溫", 4: "傍晚／深夜低溫", 5: "傍晚／深夜悶濕" };
let lastSoilLow = null;   // ESP32 最近回報的實際澆水門檻
let SOIL_LOW = 35, SOIL_HIGH = 65;
function profile() {
  const p = Object.assign({}, PROFILES[cfg.type] || PROFILES.foliage);
  if (cfg.type === "custom") { p.low = cfg.low; p.high = cfg.high; }
  return p;
}
const RANGES = {1:{ms:3600e3,limit:300}, 6:{ms:21600e3,limit:1500}, 24:{ms:86400e3,limit:6000}};
let range = 1, cSoil = null, cTemp = null, cHum = null, cLight = null;

const $ = id => document.getElementById(id);
const css = n => getComputedStyle(document.documentElement).getPropertyValue(n).trim();
const pad = n => String(n).padStart(2, "0");
const hm = ts => { const d = new Date(ts); return pad(d.getHours()) + ":" + pad(d.getMinutes()); };
const hms = ts => hm(ts) + ":" + pad(new Date(ts).getSeconds());
const md = ts => { const d = new Date(ts); return (d.getMonth() + 1) + "/" + d.getDate() + " " + hm(ts); };
const val = (r, k) => (r.values && r.values[k] != null) ? r.values[k] : null;
const show = (id, v, d = 0) => { $(id).textContent = v == null ? "--" : Number(v).toFixed(d); };


function gauge(p) {
  const C = 2 * Math.PI * 70, arc = $("arc");
  let color, text, hint = "";
  if (p == null) {
    p = 0; color = css("--muted"); text = "沒有土壤資料"; $("pct").textContent = "--";
  } else {
    $("pct").textContent = Math.round(p);
    if (p < SOIL_LOW) { color = css("--dry"); text = "太乾了，需要澆水"; hint = "建議保持在 " + SOIL_LOW + "~" + SOIL_HIGH + "%"; }
    else if (p > SOIL_HIGH) { color = css("--wet"); text = "偏濕"; hint = "先不用澆水，建議 " + SOIL_LOW + "~" + SOIL_HIGH + "%"; }
    else { color = css("--ok"); text = "剛剛好"; hint = "適合範圍 " + SOIL_LOW + "~" + SOIL_HIGH + "%"; }
  }
  arc.style.stroke = color;
  arc.style.strokeDasharray = (C * p / 100) + " " + C;
  $("soilText").textContent = text;
  $("soilText").style.color = color;
  $("soilHint").textContent = hint;
}

function baseOpts(extraScales) {
  return {
    responsive: true, maintainAspectRatio: false, animation: false,
    interaction: { mode: "index", intersect: false },
    plugins: { legend: { labels: { usePointStyle: true, boxWidth: 8 } } },
    scales: Object.assign({ x: { grid: { display: false }, ticks: { maxTicksLimit: 6 } } }, extraScales)
  };
}

function initCharts() {
  Chart.defaults.color = css("--muted");
  Chart.defaults.borderColor = css("--line");
  Chart.defaults.font.family = 'system-ui,"Noto Sans TC","Microsoft JhengHei",sans-serif';
  const ok = css("--ok");
  cSoil = new Chart($("cSoil"), {
    type: "line",
    data: { labels: [], datasets: [
      { label: "土壤濕度 %", data: [], borderColor: ok, backgroundColor: ok + "33", fill: true, tension: .3, pointRadius: 0, borderWidth: 2.5 },
      { label: "澆水門檻", data: [], borderColor: css("--dry"), borderDash: [6, 5], pointRadius: 0, borderWidth: 1.5, fill: false }
    ]},
    options: baseOpts({ y: { min: 0, max: 100 } })
  });
  const one = (id, label, color, scales) => new Chart($(id), {
    type: "line",
    data: { labels: [], datasets: [{ label, data: [], borderColor: color, backgroundColor: color + "22", fill: true, tension: .3, pointRadius: 0, borderWidth: 2.5 }] },
    options: baseOpts(scales)
  });
  cTemp = one("cTemp", "溫度 °C", css("--temp"), { y: { grace: "10%" } });
  cHum = one("cHum", "空氣濕度 %", css("--hum"), { y: { min: 0, max: 100 } });
  cLight = one("cLight", "光照 %", css("--sun"), { y: { min: 0, max: 100 } });
}

function sample(arr, max = 300) {
  if (arr.length <= max) return arr;
  const step = Math.ceil(arr.length / max), out = [];
  for (let i = 0; i < arr.length; i += step) out.push(arr[i]);
  if (out[out.length - 1] !== arr[arr.length - 1]) out.push(arr[arr.length - 1]);
  return out;
}

async function refresh() {
  let all;
  try {
    const res = await fetch("/api/data?limit=" + RANGES[range].limit);
    if (!res.ok) return;
    all = await res.json();
  } catch (e) { return; }

  const st = $("status");
  if (!all.length) { st.className = ""; st.textContent = "尚未收到資料"; return; }

  const last = all[all.length - 1];
  const online = Date.now() - last.ts < 60000;
  st.className = online ? "on" : "";
  st.textContent = (online ? "線上" : "離線") + " · " + last.device + " · 最後更新 " + hms(last.ts);

  gauge(val(last, "soil"));
  show("t", val(last, "temperature"), 1);
  show("h", val(last, "humidity"), 0);
  show("l", val(last, "light"), 0);
  show("wm", val(last, "water_manual"), 0);
  show("wa", val(last, "water_auto"), 0);
  show("wr", val(last, "water_remote"), 0);
  lastSoilNow = val(last, "soil");
  lastOnline = online;
  applyTags(last);
  lastSoilLow = val(last, "soil_low");
  lastBlock = Number(val(last, "water_block") || 0);
  lastCfgVer = val(last, "cfg_ver");
  lastTimeOk = val(last, "time_ok");
  renderSync();
  renderBlock();
  lastWaterEvt = null; lastRemoteEvt = null;
  for (let i = all.length - 1; i >= 0 && !(lastWaterEvt && lastRemoteEvt); i--) {
    const s = Number(val(all[i], "water_src") || 0); if (!s) continue;
    const ev = { ts: all[i].ts, src: s, on: Number(val(all[i], "watering") || 0), sec: Number(val(all[i], "water_sec") || 0) };
    if (!lastWaterEvt) lastWaterEvt = ev;
    if (s === 3 && !lastRemoteEvt) lastRemoteEvt = ev;
  }
  renderWater();

  const shown = sample(all.filter(r => r.ts >= Date.now() - RANGES[range].ms));
  const labels = shown.map(r => range === 1 ? hm(r.ts) : md(r.ts));
  cSoil.data.labels = labels;
  cSoil.data.datasets[0].data = shown.map(r => val(r, "soil"));
  cSoil.data.datasets[1].data = shown.map(() => SOIL_LOW);
  cSoil.update();
  [[cTemp, "temperature"], [cHum, "humidity"], [cLight, "light"]].forEach(([c, k]) => {
    c.data.labels = labels;
    c.data.datasets[0].data = shown.map(r => val(r, k));
    c.update();
  });

  const f = v => v == null ? "-" : v;
  $("table").innerHTML =
    "<tr><th>時間</th><th>溫度 °C</th><th>空氣濕度 %</th><th>土壤濕度 %</th><th>光照 %</th><th>手動</th><th>自動</th><th>遠端</th></tr>" +
    all.slice(-20).reverse().map(r =>
      "<tr><td>" + hms(r.ts) + "</td><td>" + f(val(r, "temperature")) + "</td><td>" + f(val(r, "humidity")) +
      "</td><td>" + f(val(r, "soil")) + "</td><td>" + f(val(r, "light")) + "</td><td>" + f(val(r, "water_manual")) + "</td><td>" + f(val(r, "water_auto")) + "</td><td>" + f(val(r, "water_remote")) + "</td></tr>"
    ).join("");
}

$("seg").addEventListener("click", e => {
  const b = e.target.closest("button"); if (!b) return;
  range = Number(b.dataset.r);
  document.querySelectorAll("#seg button").forEach(x => x.classList.toggle("on", x === b));
  refresh();
});
$("clear").onclick = async () => {
  if (confirm("確定要清除所有資料？")) { await fetch("/api/clear", { method: "POST" }); refresh(); }
};

// ---------- 植物類型與設定 ----------
function setTag(id, text, cls) { const e = $(id); e.textContent = text; e.className = "tag " + cls; }
function applyTags(last) {
  const P = profile(), t = val(last, "temperature"), l = val(last, "light");
  if (t == null) setTag("tTag", "", "");
  else if (t < P.tmin) setTag("tTag", "偏冷（建議 " + P.tmin + "~" + P.tmax + "°C）", "cold");
  else if (t > P.tmax) setTag("tTag", "偏熱（建議 " + P.tmin + "~" + P.tmax + "°C）", "hot");
  else setTag("tTag", "溫度適合", "good");
  if (l == null) setTag("lTag", "", "");
  else if (l < P.lmin) setTag("lTag", "光線偏暗（建議 ≥ " + P.lmin + "%）", "dim");
  else setTag("lTag", "光線足夠", "good");
}

function fillPanel() {
  const sel = $("cfgType");
  if (!sel.options.length) {
    Object.keys(PROFILES).forEach(k => { const o = document.createElement("option"); o.value = k; o.textContent = PROFILES[k].label; sel.appendChild(o); });
  }
  sel.value = cfg.type;
  $("cfgName").value = cfg.name;
  fillRules(cfg.rules);
  const N = Object.assign({ on: true, offline: 5, dry: 60, nowater: true }, cfg.notify || {});
  $("nOn").checked = !!N.on; $("nOffline").value = N.offline; $("nDry").value = N.dry; $("nNoWater").checked = !!N.nowater;
  $("nTg").textContent = cfg.tg ? " ✅ 伺服器已設定 Telegram" : " ⚠️ 伺服器還沒設定 Telegram，請照說明設定";
  syncPanel(false);
}
function fillRules(r) {
  const R = Object.assign({}, RULE_DEFAULTS, r || {});
  $("rOn").checked = !!R.on;
  for (const k in RULE_FIELDS) $(RULE_FIELDS[k]).value = R[k];
  for (const k in RULE_CHECKS) $(RULE_CHECKS[k]).checked = !!R[k];
}
function readRules() {
  const r = { on: $("rOn").checked };
  for (const k in RULE_FIELDS) r[k] = Number($(RULE_FIELDS[k]).value);
  for (const k in RULE_CHECKS) r[k] = $(RULE_CHECKS[k]).checked ? 1 : 0;
  return r;
}
function syncPanel(fromUser) {
  const type = $("cfgType").value, P = PROFILES[type], custom = type === "custom";
  $("cfgLow").disabled = $("cfgHigh").disabled = !custom;
  if (!custom) { $("cfgLow").value = P.low; $("cfgHigh").value = P.high; }
  else { $("cfgLow").value = cfg.low; $("cfgHigh").value = cfg.high; }
  renderInfo();
}
function renderInfo() {
  const type = $("cfgType").value, P = PROFILES[type];
  $("cfgInfo").innerHTML = "<b>" + P.tip + "</b><br>建議溫度 " + P.tmin + "~" + P.tmax + "°C ・ 建議光照 ≥ " + P.lmin + "%<br>" +
    "儲存後，ESP32 約 1 分鐘內會自動讀取新的澆水門檻（低於 <b>" + $("cfgLow").value + "%</b> 才澆水）和禁澆規則，不用重新燒錄。";
}
function renderWater() {
  const n = $("waterNote"), bar = $("waterBar"), ring = document.querySelector(".ring");
  const e = lastWaterEvt, name = e ? ({ 1: "手動", 2: "自動", 3: "遠端" }[e.src] || "自動") : "自動";
  const age = e ? Date.now() - e.ts : 0;
  // 自動／遠端只澆 3 秒，網頁 2 秒才更新一次，所以結束後再多顯示 2.5 秒動畫，才不會錯過；手動按住澆水不顯示動畫
  const active = !!e && ((e.on === 1 && age < 15000) || (e.on === 0 && e.src !== 1 && age < 2500));
  ring.classList.toggle("watering", active);
  const rb = $("remoteBtn"), rm = $("remoteMsg");
  const cdLeft = lastRemoteEvt ? 300000 - (Date.now() - lastRemoteEvt.ts) : 0;   // 遠端澆水冷卻 5 分鐘（只算遠端；實體按鈕另外計算）
  const cooling = !active && cdLeft > 0;
  rb.disabled = !lastOnline || active || cooling || (remoteSentAt > 0 && Date.now() - remoteSentAt < 20000);
  if (cooling && !remoteArm) rb.textContent = "冷卻中 " + pad(Math.floor(cdLeft / 60000)) + ":" + pad(Math.floor(cdLeft % 60000 / 1000)) + "（5 分鐘後可再澆）";
  else if (!remoteArm && !rb.disabled) rb.textContent = "💧 遠端澆水（3 秒）";
  if (remoteSentAt) {
    if (e && e.src === 3 && e.ts >= remoteSentAt - 2000) { rm.textContent = "✓ 遠端澆水已執行"; remoteSentAt = 0; }
    else if (Date.now() - remoteSentAt > 20000) { rm.textContent = "ESP32 沒有執行（可能剛澆過水，請稍後再試）"; remoteSentAt = 0; }
  }
  const bn = $("waterBanner");
  bn.classList.toggle("show", active);
  if (active) bn.textContent = "💧 " + name + "澆水中…";
  if (active) {
    n.className = "go";
    n.innerHTML = "<span class='drop'>💧</span><span class='drop'>💧</span><span class='drop'>💧</span> " + name + "澆水中…";
    bar.style.display = "block";
    bar.firstElementChild.style.width = (e.on === 0 ? 100 : Math.min(100, age / 3000 * 100)) + "%";
  } else {
    n.className = "";
    bar.style.display = "none";
    n.textContent = e ? "最近一次澆水：" + hm(e.ts) + "（" + name + (e.sec ? " " + e.sec + " 秒" : "") + "）" : "";
  }
}
function resetRemote() { remoteArm = false; clearTimeout(remoteTimer); $("remoteBtn").classList.remove("arm"); $("remoteBtn").textContent = "💧 遠端澆水（3 秒）"; }
$("remoteBtn").onclick = async () => {
  const b = $("remoteBtn"), m = $("remoteMsg");
  if (!remoteArm) {
    remoteArm = true; b.classList.add("arm"); b.textContent = "再按一次確認澆水";
    const wet = lastSoilNow != null && lastSoilNow >= cfg.high;
    m.textContent = wet ? "⚠️ 土壤已經偏濕（" + lastSoilNow + "%），確定還要澆嗎？" : "5 秒內再按一次才會澆水";
    remoteTimer = setTimeout(() => { resetRemote(); m.textContent = ""; }, 5000);
    return;
  }
  resetRemote(); m.textContent = "送出中…";
  try {
    const r = await fetch("/api/water", { method: "POST", headers: { "X-Requested-With": "plant" } });
    const j = await r.json().catch(() => ({}));
    if (!r.ok) { m.textContent = "❌ " + (j.error || ("失敗 " + r.status)); return; }
    remoteSentAt = Date.now(); m.textContent = "✓ 已送出，等待 ESP32 執行（約 5 秒內開始）";
  } catch (e) { m.textContent = "❌ 送出失敗，請檢查網路"; }
};
function renderBlock() {
  let t = lastBlock > 0 ? "⏸ 暫停自動澆水：" + (BLOCKS[lastBlock] || "條件不適合") : "";
  if (lastTimeOk === 0) t += (t ? "　" : "") + "⚠️ ESP32 還沒取得時間，依時段的規則暫時不生效";
  $("blockNote").textContent = t;
}
function renderSync() {
  const n = $("syncNote");
  if (lastSoilLow == null) { n.className = ""; n.textContent = "ESP32 尚未回報澆水門檻（需燒錄新版程式）"; return; }
  const synced = lastCfgVer != null ? lastCfgVer === cfg.ver : lastSoilLow === cfg.low;
  if (synced) { n.className = "ok"; n.textContent = "✓ ESP32 已同步，低於 " + lastSoilLow + "% 才澆水"; }
  else { n.className = ""; n.textContent = "⏳ ESP32 目前用 " + lastSoilLow + "%，等待同步到 " + cfg.low + "%…"; }
}
function applyCfg() {
  const P = profile();
  SOIL_LOW = P.low; SOIL_HIGH = P.high;
  $("name").textContent = cfg.name || "我的植物";
  $("typeBadge").textContent = " · " + P.label;
  document.title = "🌱 " + (cfg.name || "我的植物");
  if ($("cfg").hidden) fillPanel();
  renderSync();
}
async function loadCfg() {
  try {
    const r = await fetch("/api/config");
    if (!r.ok) return;
    cfg = await r.json();
    applyCfg();
  } catch (e) {}
}
$("cfgBtn").onclick = () => { const c = $("cfg"); c.hidden = !c.hidden; if (!c.hidden) { fillPanel(); $("cfgMsg").textContent = ""; } };
$("cfgType").onchange = () => syncPanel(true);
$("cfgLow").oninput = renderInfo;
$("rReset").onclick = () => fillRules(RULE_DEFAULTS);
$("nTest").onclick = async () => {
  const m = $("nTestMsg"); m.textContent = "傳送中…";
  try {
    const r = await fetch("/api/notify-test", { method: "POST", headers: { "X-Requested-With": "plant" } });
    const j = await r.json().catch(() => ({}));
    m.textContent = r.ok ? "✓ 已送出，請看 Telegram" : "❌ " + (j.error || r.status);
  } catch (e) { m.textContent = "❌ 送出失敗"; }
};
$("cfgSave").onclick = async () => {
  const body = { name: $("cfgName").value.trim() || "我的植物", type: $("cfgType").value,
    low: Number($("cfgLow").value), high: Number($("cfgHigh").value), rules: readRules(),
    notify: { on: $("nOn").checked, offline: Number($("nOffline").value), dry: Number($("nDry").value), nowater: $("nNoWater").checked } };
  $("cfgMsg").textContent = "儲存中…";
  try {
    const r = await fetch("/api/config", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    const j = await r.json();
    if (!r.ok) { $("cfgMsg").textContent = "儲存失敗：" + (j.error || r.status); return; }
    cfg = j; $("cfg").hidden = true; applyCfg(); refresh();
  } catch (e) { $("cfgMsg").textContent = "儲存失敗，請檢查網路"; }
};

// ---------- 時間 ----------
function tick() {
  const d = new Date();
  $("clock").textContent = pad(d.getHours()) + ":" + pad(d.getMinutes());
  $("sec").textContent = ":" + pad(d.getSeconds());
  $("date").textContent = d.toLocaleDateString("zh-TW", { year: "numeric", month: "long", day: "numeric", weekday: "long" });
}

// ---------- 天氣（定位來自瀏覽器，天氣資料來自 Open-Meteo）----------
const WX = {
  0:["晴天","☀️"],1:["大致晴朗","🌤️"],2:["局部多雲","⛅"],3:["陰天","☁️"],
  45:["有霧","🌫️"],48:["霧凇","🌫️"],
  51:["小毛毛雨","🌦️"],53:["毛毛雨","🌦️"],55:["大毛毛雨","🌦️"],56:["凍毛毛雨","🌧️"],57:["凍毛毛雨","🌧️"],
  61:["小雨","🌧️"],63:["中雨","🌧️"],65:["大雨","🌧️"],66:["凍雨","🌧️"],67:["凍雨","🌧️"],
  71:["小雪","❄️"],73:["中雪","❄️"],75:["大雪","❄️"],77:["雪粒","❄️"],
  80:["陣雨","🌦️"],81:["強陣雨","🌧️"],82:["豪大陣雨","🌧️"],85:["陣雪","❄️"],86:["強陣雪","❄️"],
  95:["雷雨","⛈️"],96:["雷雨伴冰雹","⛈️"],99:["強雷雨伴冰雹","⛈️"]
};
let pos = null, placeName = null;

function getPos() {
  return new Promise((resolve, reject) => {
    if (!navigator.geolocation) return reject(new Error("unsupported"));
    navigator.geolocation.getCurrentPosition(
      p => resolve({ lat: p.coords.latitude, lon: p.coords.longitude }),
      reject, { timeout: 10000, maximumAge: 600000 });
  });
}

function wxMessage(text, retry) {
  $("wxMain").hidden = true; $("wxMeta").hidden = true;
  const m = $("wxMsg"); m.hidden = false; m.textContent = text;
  if (retry) {
    const b = document.createElement("button");
    b.textContent = "重試定位";
    b.onclick = () => { pos = null; m.textContent = "取得天氣中…"; loadWeather(); };
    m.appendChild(b);
  }
}

async function getPlaceName(lat, lon) {
  try {
    const r = await fetch("https://api.bigdatacloud.net/data/reverse-geocode-client?latitude=" + lat +
      "&longitude=" + lon + "&localityLanguage=zh");
    const j = await r.json();
    const parts = [j.principalSubdivision, j.locality || j.city].filter(Boolean);
    const name = [...new Set(parts)].join(" ");
    return name || "目前位置";
  } catch (e) { return "目前位置"; }
}

let wxData = null, wxSel = -1;   // wxSel：目前選中的那一天（陣列位置）
function renderDays() {
  const d = wxData.d, T = wxData.T;
  const names = ["日", "一", "二", "三", "四", "五", "六"];
  let html = "", past = 0, rainyDays = 0;
  for (let i = 0; i < d.time.length; i++) {
    const dt = new Date(d.time[i] + "T12:00:00");
    const label = i === T ? "今天" : i === T - 1 ? "昨天" : i === T + 1 ? "明天" : "週" + names[dt.getDay()];
    const info = WX[d.weather_code[i]] || ["", "🌡️"];
    const mm = d.precipitation_sum[i], pr = d.precipitation_probability_max[i];
    // 過去與今天顯示雨量（mm），未來顯示降雨機率
    const rain = i <= T ? (mm == null ? "--" : mm.toFixed(1) + " mm") : (pr == null ? "--" : pr + "%");
    if (i < T && mm != null) { past += mm; if (mm >= 10) rainyDays++; }
    html += "<div class='wxd" + (i === T ? " today" : "") + (i === wxSel ? " sel" : "") + (i < T ? " past" : "") + "' data-i='" + i + "' title='" + info[0] + "'>" +
      "<div class='dn'>" + label + "</div><div class='di'>" + info[1] + "</div>" +
      "<div class='dt'><b>" + Math.round(d.temperature_2m_max[i]) + "°</b> / " + Math.round(d.temperature_2m_min[i]) + "°</div>" +
      "<div class='dr'>💧 " + rain + "</div></div>";
  }
  $("wxDays").innerHTML = html;
  $("wxRainSum").textContent = "前 3 天累積雨量 " + past.toFixed(1) + " mm" +
    (rainyDays >= 2 ? "（連日有雨，土壤可能偏濕，自動澆水前請先確認）" : "");
  $("wxCard").hidden = false;
  renderHours();
}
$("wxDays").onclick = (ev) => {
  const el = ev.target.closest(".wxd");
  if (!el || !wxData) return;
  const i = Number(el.dataset.i);
  wxSel = (wxSel === i) ? -1 : i;   // 再點一次同一天就收起
  renderDays();
};
function renderHours() {
  const { d, h, T } = wxData, i = wxSel;
  $("wxHourBox").hidden = i < 0;   // 沒選中任何一天就不顯示每小時
  if (i < 0) return;
  const label = i === T ? "今天" : i === T - 1 ? "昨天" : i === T + 1 ? "明天" : "";
  const dt = new Date(d.time[i] + "T12:00:00");
  $("wxHourTitle").textContent = (label ? label + " " : "") + (dt.getMonth() + 1) + "/" + dt.getDate() + " 每小時天氣" + (i <= T ? "（雨量 mm）" : "（降雨機率）");
  if (!h) { $("wxHours").innerHTML = ""; return; }
  const nowH = new Date().getHours();
  let html = "";
  for (let k = 0; k < 24; k++) {
    const n = i * 24 + k;
    if (h.time[n] === undefined) break;
    const info = WX[h.weather_code[n]] || ["", "🌡️"];
    const t = h.temperature_2m[n], hum = h.relative_humidity_2m[n];
    const mm = h.precipitation[n], pr = h.precipitation_probability[n];
    const rain = i <= T ? (mm == null ? "--" : mm.toFixed(1)) : (pr == null ? "--" : pr + "%");
    html += "<div class='h" + (i === T && k === nowH ? " now" : "") + "' title='" + info[0] + "'>" +
      "<div class='hn'>" + String(k).padStart(2, "0") + "時</div><div class='hi'>" + info[1] + "</div>" +
      "<div><b>" + (t == null ? "--" : Math.round(t) + "°") + "</b></div>" +
      "<div class='hr'>💧" + rain + "</div><div class='hh'>濕度 " + (hum == null ? "--" : hum + "%") + "</div></div>";
  }
  $("wxHours").innerHTML = html;
  const nowEl = document.querySelector("#wxHours .now");
  if (nowEl) $("wxHours").scrollLeft = Math.max(0, nowEl.offsetLeft - 120);
  else $("wxHours").scrollLeft = (i === T || i < T) ? 6 * 64 : 6 * 64;   // 非今天：從早上 6 點附近開始看
}

async function loadWeather() {
  if (!pos) {
    try { pos = await getPos(); }
    catch (e) {
      wxMessage(e && e.code === 1 ? "沒有定位權限，請在瀏覽器允許此網站使用位置。" : "無法取得定位。", true);
      return;
    }
  }
  const lat = pos.lat.toFixed(2), lon = pos.lon.toFixed(2);  // 只取到小數 2 位（約 1 公里）
  try {
    const url = "https://api.open-meteo.com/v1/forecast?latitude=" + lat + "&longitude=" + lon +
      "&current=temperature_2m,relative_humidity_2m,apparent_temperature,weather_code,wind_speed_10m" +
      "&daily=weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,precipitation_sum" +
      "&hourly=temperature_2m,relative_humidity_2m,precipitation_probability,precipitation,weather_code&timezone=auto&past_days=3&forecast_days=4";
    const res = await fetch(url);
    if (!res.ok) throw new Error("http " + res.status);
    const j = await res.json();
    const c = j.current, d = j.daily;
    if (!placeName) placeName = await getPlaceName(lat, lon);
    const info = WX[c.weather_code] || ["天氣不明", "🌡️"];
    $("wxIcon").textContent = info[1];
    $("wxDesc").textContent = info[0];
    show("wxT", c.temperature_2m, 1);
    show("wxFeel", c.apparent_temperature, 1);
    show("wxH", c.relative_humidity_2m, 0);
    show("wxWind", c.wind_speed_10m, 0);
    const T = 3;   // past_days=3：陣列第 3 筆（從 0 算起）就是今天
    show("wxLo", d.temperature_2m_min[T], 0);
    show("wxHi", d.temperature_2m_max[T], 0);
    show("wxRain", d.precipitation_probability_max[T], 0);
    wxData = { d: d, h: j.hourly, T: T };
    if (wxSel >= d.time.length) wxSel = -1;
    renderDays();
    $("wxPlace").textContent = "📍 " + placeName;
    $("wxMain").hidden = false; $("wxMeta").hidden = false; $("wxMsg").hidden = true;
  } catch (e) {
    wxMessage("暫時抓不到天氣資料。", false);
  }
}

applyCfg();
loadCfg();
setInterval(loadCfg, 20000);
initCharts();
refresh();
setInterval(refresh, 2000);
tick();
setInterval(tick, 1000);
setInterval(renderWater, 500);
loadWeather();
setInterval(loadWeather, 15 * 60 * 1000);
</script></body></html>"""


@app.get("/")
def index():
    return Response(PAGE, mimetype="text/html")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
