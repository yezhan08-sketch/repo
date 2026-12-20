"""ESP32 資料接收與顯示伺服器
安裝: pip install flask
執行: python server.py  →  瀏覽器開 http://localhost:5000
"""
import hmac, json, os, threading, time
from flask import Flask, jsonify, request, Response

app = Flask(__name__)
DATA_FILE = os.environ.get("DATA_FILE", "data.json")
# 對外公開時務必設定這兩個環境變數
API_KEY = os.environ.get("API_KEY", "")            # ESP32 上傳用的金鑰
VIEW_PASSWORD = os.environ.get("VIEW_PASSWORD", "")  # 看網頁用的密碼（帳號任意）
MAX_RECORDS = 2000
lock = threading.Lock()
records = []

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
    if request.method == "POST" and request.path == "/api/data":
        if API_KEY and not same(request.headers.get("X-API-Key", ""), API_KEY):
            return jsonify(error="API key 錯誤"), 401
        return
    if VIEW_PASSWORD:
        a = request.authorization
        if not a or not same(a.password or "", VIEW_PASSWORD):
            return Response("請輸入密碼", 401,
                            {"WWW-Authenticate": 'Basic realm="ESP32"'})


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
    with lock:
        records.append(rec)
        del records[:-MAX_RECORDS]
        save()
    return jsonify(ok=True)


@app.get("/api/data")
def read():
    limit = min(int(request.args.get("limit", 200)), MAX_RECORDS)
    with lock:
        return jsonify(records[-limit:])


@app.post("/api/clear")
def clear():
    with lock:
        records.clear()
        save()
    return jsonify(ok=True)


PAGE = r"""<!DOCTYPE html>
<html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ESP32 即時資料</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.1/dist/chart.umd.min.js"></script>
<style>
:root{--bg:#f5f6f8;--card:#fff;--text:#1d2330;--muted:#6b7385;--line:#e3e6ec;--ok:#1a9d57;--bad:#d64545}
@media(prefers-color-scheme:dark){:root{--bg:#12151c;--card:#1b2030;--text:#e8ebf2;--muted:#8d96ab;--line:#2a3045}}
*{box-sizing:border-box}
body{margin:0;padding:16px;background:var(--bg);color:var(--text);font-family:system-ui,"Noto Sans TC",sans-serif}
.wrap{max-width:960px;margin:0 auto}
header{display:flex;justify-content:space-between;align-items:center;margin-bottom:14px}
h1{font-size:20px;margin:0}
#status{font-size:13px;color:var(--muted)}
#status::before{content:"";display:inline-block;width:9px;height:9px;border-radius:50%;background:var(--bad);margin-right:6px}
#status.on::before{background:var(--ok)}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:14px}
.card,.box{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px}
.card .k{font-size:13px;color:var(--muted)}
.card .v{font-size:28px;font-weight:600;margin-top:4px}
.box{margin-bottom:14px}
.chart{position:relative;height:300px}
.tablewrap{overflow-x:auto;max-height:260px;overflow-y:auto}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line);white-space:nowrap}
button{background:none;border:1px solid var(--line);color:var(--muted);border-radius:8px;padding:4px 10px;cursor:pointer}
</style></head>
<body><div class="wrap">
<header><h1>ESP32 即時資料</h1><span id="status">等待資料…</span></header>
<div class="cards" id="cards"></div>
<div class="box"><div class="chart"><canvas id="chart"></canvas></div></div>
<div class="box"><div style="display:flex;justify-content:space-between;margin-bottom:8px">
<strong>最近紀錄</strong><button id="clear">清除全部資料</button></div>
<div class="tablewrap"><table id="table"></table></div></div>
</div>
<script>
const COLORS=["#e5484d","#3b82f6","#16a34a","#f59e0b","#8b5cf6","#06b6d4"];
let chart;
function fmt(ts){return new Date(ts).toLocaleTimeString("zh-TW",{hour12:false})}
async function refresh(){
  let data;
  try{data=await (await fetch("/api/data?limit=200")).json()}catch(e){return}
  const st=document.getElementById("status");
  if(!data.length){st.textContent="尚未收到資料";st.className="";return}
  const last=data[data.length-1];
  const online=Date.now()-last.ts<30000;
  st.className=online?"on":"";
  st.textContent=(online?"線上 · ":"離線 · ")+last.device+" · 最後更新 "+fmt(last.ts);
  const keys=[...new Set(data.flatMap(r=>Object.keys(r.values)))];
  document.getElementById("cards").innerHTML=keys.map(k=>
    `<div class="card"><div class="k">${k}</div><div class="v">${last.values[k]??"-"}</div></div>`).join("");
  const datasets=keys.map((k,i)=>({label:k,data:data.map(r=>r.values[k]??null),
    borderColor:COLORS[i%COLORS.length],backgroundColor:COLORS[i%COLORS.length],
    tension:.3,pointRadius:0,borderWidth:2,spanGaps:true}));
  const labels=data.map(r=>fmt(r.ts));
  if(!chart){
    chart=new Chart(document.getElementById("chart"),{type:"line",data:{labels,datasets},
      options:{responsive:true,maintainAspectRatio:false,animation:false,
      interaction:{mode:"index",intersect:false},scales:{x:{ticks:{maxTicksLimit:8}}}}});
  }else{chart.data.labels=labels;chart.data.datasets=datasets;chart.update()}
  document.getElementById("table").innerHTML=
    "<tr><th>時間</th><th>裝置</th>"+keys.map(k=>`<th>${k}</th>`).join("")+"</tr>"+
    data.slice(-30).reverse().map(r=>`<tr><td>${fmt(r.ts)}</td><td>${r.device}</td>`+
      keys.map(k=>`<td>${r.values[k]??"-"}</td>`).join("")+"</tr>").join("");
}
document.getElementById("clear").onclick=async()=>{
  if(confirm("確定要清除所有資料？")){await fetch("/api/clear",{method:"POST"});chart&&chart.destroy();chart=null;refresh()}};
refresh();setInterval(refresh,3000);
</script></body></html>"""


@app.get("/")
def index():
    return Response(PAGE, mimetype="text/html")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
