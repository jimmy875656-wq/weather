#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
超準氣象 v58 長短雙軌雲端引擎 (update_weather.py)
----------------------------------------------------------------
功能：
1. 抓取氣象署合成雷達圖 (O-A0058-003) 與縣市警特報 (W-C0033-001) -> data/radar_local.json
2. 抓取氣象署雨量站 (O-A0002-001，含 Past10Min/Past1hr/Past3hr/Now) 與氣象站 (O-A0001-001)
3. 24/7 短線雙軌自動對帳 (3h / 6h 降雨 + 氣溫 MAE/偏差) -> data/weights.json（完全保留既有紀錄）
4. 防跨日歸零每日實測峰值追蹤 (dailyObs，存在 data/snapshots.json 內免改 GitHub Actions workflow)
5. 長線自動對帳 (3 天後 / 5 天後 全日總雨量與高低溫)，含跨午夜寬容給分與全晴免灌水保護
   -> 新增寫入 weights.json 的 longScores / longTempScores / longCount / longLogs（完全向下相容）
"""

import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

TZ_TW = timezone(timedelta(hours=8))

DATA_DIR = "data"
RADAR_FILE = os.path.join(DATA_DIR, "radar_local.json")
WEIGHTS_FILE = os.path.join(DATA_DIR, "weights.json")
SNAPS_FILE = os.path.join(DATA_DIR, "snapshots.json")

DECAY_SHORT_RAIN = 0.95
DECAY_SHORT_TEMP = 0.97
DECAY_LONG_RAIN = 0.96
DECAY_LONG_TEMP = 0.97

CITIES = [
    {"id": "sanxia",  "name": "三峽", "lat": 24.9347, "lon": 121.3689, "elev": 40, "county": "新北市"},
    {"id": "banqiao", "name": "板橋", "lat": 25.0143, "lon": 121.4672, "elev": 10, "county": "新北市"},
]

MODELS = [
    {"id": "jma",   "name": "日本",   "short": "日", "rainShort": True,  "tries": ["jma_seamless", "jma_msm"]},
    {"id": "ecmwf", "name": "歐洲",   "short": "歐", "rainShort": True,  "tries": ["ecmwf_ifs", "ecmwf_ifs025"]},
    {"id": "aifs",  "name": "歐洲AI", "short": "AI", "rainShort": False, "tries": ["ecmwf_aifs025", "ecmwf_aifs025_single"]},
    {"id": "ukmo",  "name": "英國",   "short": "英", "rainShort": True,  "tries": ["ukmo_global_deterministic_10km", "ukmo_seamless", "gem_seamless"]},
    {"id": "icon",  "name": "德國",   "short": "德", "rainShort": True,  "tries": ["icon_seamless", "icon_global"]},
    {"id": "gfs",   "name": "美國",   "short": "美", "rainShort": True,  "tries": ["gfs_seamless", "gfs_global"]},
]

# 與前端一致的雨量門檻
HOURLY_RAIN_MM = 0.30
HOURLY_TRACE_MM = 0.10
DAILY_RAIN_MM = 1.00
DAILY_TRACE_MM = 0.20


def now_tw():
    return datetime.now(TZ_TW)


def iso_tw(dt=None):
    return (dt or now_tw()).isoformat(timespec="seconds")


def load_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"[WARN] 讀取 {path} 失敗，改用預設值: {e}")
        return default


def save_json(path, obj):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def fetch_json(url, timeout=18, retries=3):
    last_err = None
    headers = {"User-Agent": "UltraWeatherCloud/58 (+https://github.com/jimmy875656-wq/weather)"}
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw)
        except Exception as e:
            last_err = e
            if attempt < retries - 1:
                time.sleep(1.2 * (attempt + 1))
    raise RuntimeError(f"GET 失敗 ({url[:80]}...): {last_err}")


def haversine_km(lat1, lon1, lat2, lon2):
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def parse_rain_val(v):
    if v is None:
        return None
    try:
        n = float(v)
    except (ValueError, TypeError):
        return None
    if math.isnan(n):
        return None
    if -998.5 <= n <= -997.5:
        return 0.0
    return None if n < 0 else n


def extract_wgs84(station):
    geo = station.get("GeoInfo") or {}
    coords = geo.get("Coordinates") or []
    wgs = None
    for c in coords:
        if "WGS84" in str(c.get("CoordinateName") or "").upper():
            wgs = c
            break
    if not wgs and coords:
        wgs = coords[0]
    if not wgs:
        return None
    try:
        lat = float(wgs.get("StationLatitude"))
        lon = float(wgs.get("StationLongitude"))
        if 20.0 <= lat <= 27.0 and 118.0 <= lon <= 124.0:
            return lat, lon
    except (ValueError, TypeError):
        pass
    return None


def is_rain_wmo(code):
    try:
        c = int(code)
    except (ValueError, TypeError):
        return False
    return (51 <= c <= 67) or (80 <= c <= 86) or (95 <= c <= 99)


def detect_hourly_state(mm, code):
    if mm >= HOURLY_RAIN_MM:
        return "rain"
    if mm >= HOURLY_TRACE_MM or is_rain_wmo(code):
        return "trace"
    return "dry"


def detect_daily_state(mm, code):
    if mm >= DAILY_RAIN_MM:
        return "rain"
    if mm >= DAILY_TRACE_MM or is_rain_wmo(code):
        return "trace"
    return "dry"


# =========================================================
# 1. 氣象署雷達圖與特報 -> data/radar_local.json
# =========================================================
def fetch_radar_and_warnings(api_key):
    prev = load_json(RADAR_FILE, {})
    radar_url = prev.get("radar_img_url", "")
    obs_time = prev.get("obs_time", "")
    warnings_map = prev.get("warnings") if isinstance(prev.get("warnings"), dict) else {}

    # 合成雷達圖 O-A0058-003
    try:
        u = f"https://opendata.cwa.gov.tw/fileapi/v1/opendataapi/O-A0058-003?Authorization={urllib.parse.quote(api_key)}&downloadType=WEB&format=JSON"
        j = fetch_json(u, timeout=18, retries=2)
        cwa = j.get("cwaopendata") or {}
        ds = cwa.get("dataset") or {}
        res = ds.get("resource") or {}
        if res.get("uri"):
            radar_url = str(res["uri"])
        t_obs = (ds.get("DateTime") or (ds.get("time") or {}).get("obsTime") or "")
        if t_obs:
            obs_time = str(t_obs)
        print(f"[OK] 雷達圖連結更新: {obs_time}")
    except Exception as e:
        print(f"[WARN] 雷達圖 O-A0058-003 略過（保留前值）: {e}")

    # 縣市警特報 W-C0033-001
    try:
        u = f"https://opendata.cwa.gov.tw/api/v1/rest/datastore/W-C0033-001?Authorization={urllib.parse.quote(api_key)}"
        j = fetch_json(u, timeout=18, retries=2)
        if str(j.get("success", "")).lower() == "true":
            w_out = {}
            locs = (j.get("records") or {}).get("location") or []
            for loc in locs:
                cname = loc.get("locationName") or ""
                if not cname:
                    continue
                hzs = ((loc.get("hazardConditions") or {}).get("hazards")) or []
                items = []
                for h in hzs:
                    info = h.get("info") or {}
                    p = info.get("phenomena") or ""
                    s = info.get("significance") or ""
                    txt = (p + s).strip()
                    if txt and txt not in items:
                        items.append(txt)
                if items:
                    w_out[cname] = items
            warnings_map = w_out
            print(f"[OK] 警特報更新: {len(warnings_map)} 縣市生效")
    except Exception as e:
        print(f"[WARN] 警特報 W-C0033-001 略過（保留前值）: {e}")

    out = {
        "updated_at": iso_tw(),
        "obs_time": obs_time,
        "radar_img_url": radar_url,
        "warnings": warnings_map,
    }
    save_json(RADAR_FILE, out)
    return out


# =========================================================
# 2. 氣象署即時雨量與氣溫觀測 (O-A0002-001 / O-A0001-001)
# =========================================================
def fetch_cwa_observations(api_key):
    rain_stations = []
    wx_stations = []

    u_rain = f"https://opendata.cwa.gov.tw/api/v1/rest/datastore/O-A0002-001?Authorization={urllib.parse.quote(api_key)}"
    jr = fetch_json(u_rain, timeout=22, retries=3)
    for st in (jr.get("records") or {}).get("Station") or []:
        pos = extract_wgs84(st)
        if not pos:
            continue
        re_el = st.get("RainfallElement") or {}
        p10 = parse_rain_val((re_el.get("Past10Min") or {}).get("Precipitation"))
        p1h = parse_rain_val((re_el.get("Past1hr") or {}).get("Precipitation"))
        p3h = parse_rain_val((re_el.get("Past3hr") or {}).get("Precipitation"))
        pday = parse_rain_val((re_el.get("Now") or {}).get("Precipitation"))
        if p10 is None and p1h is None:
            continue
        rain_stations.append({
            "name": st.get("StationName") or "測站",
            "obs": (st.get("ObsTime") or {}).get("DateTime") or "",
            "lat": pos[0], "lon": pos[1],
            "p10": p10 or 0.0, "p1h": p1h or 0.0, "p3h": p3h or 0.0, "pDay": pday or 0.0,
        })

    u_wx = f"https://opendata.cwa.gov.tw/api/v1/rest/datastore/O-A0001-001?Authorization={urllib.parse.quote(api_key)}"
    jw = fetch_json(u_wx, timeout=22, retries=3)
    for st in (jw.get("records") or {}).get("Station") or []:
        pos = extract_wgs84(st)
        if not pos:
            continue
        we = st.get("WeatherElement") or {}
        try:
            temp = float(we.get("AirTemperature"))
        except (ValueError, TypeError):
            continue
        if temp <= -50 or temp >= 60:
            continue
        wx_stations.append({
            "name": st.get("StationName") or "氣象站",
            "obs": (st.get("ObsTime") or {}).get("DateTime") or "",
            "lat": pos[0], "lon": pos[1],
            "temp": temp,
            "weather": str(we.get("Weather") or ""),
        })

    print(f"[OK] 氣象署觀測: 雨量站 {len(rain_stations)} 座, 氣象站 {len(wx_stations)} 座")
    return rain_stations, wx_stations


def summarize_city_cwa(city, rain_stations, wx_stations):
    near_r = []
    for st in rain_stations:
        if abs(st["lat"] - city["lat"]) > 0.25 or abs(st["lon"] - city["lon"]) > 0.25:
            continue
        d = haversine_km(city["lat"], city["lon"], st["lat"], st["lon"])
        near_r.append((d, st))
    near_r.sort(key=lambda x: x[0])
    top3 = near_r[:3]
    picked = [x for x in top3 if x[0] <= 8.0] or top3

    max10 = max((x[1]["p10"] for x in picked), default=0.0)
    max1h = max((x[1]["p1h"] for x in picked), default=0.0)
    max3h = max((x[1]["p3h"] for x in picked), default=0.0)
    max_day = max((x[1]["pDay"] for x in picked), default=0.0)

    best_wx = None
    best_dist = 12.001
    for st in wx_stations:
        if abs(st["lat"] - city["lat"]) > 0.14 or abs(st["lon"] - city["lon"]) > 0.15:
            continue
        d = haversine_km(city["lat"], city["lon"], st["lat"], st["lon"])
        if d < best_dist:
            best_dist = d
            best_wx = st

    return {
        "max10": max10,
        "max1h": max1h,
        "max3h": max3h,
        "maxDay": max_day,
        "temp": best_wx["temp"] if best_wx else None,
        "weather": best_wx["weather"] if best_wx else "",
        "wxName": best_wx["name"] if best_wx else "",
        "hasRain": len(picked) > 0,
    }


# =========================================================
# 3. 抓取 Open-Meteo 6 家模型 (單次請求同時取 hourly + daily)
# =========================================================
def fetch_openmeteo_city_preds(city):
    """回傳 { model_id: { 'hourly': {iso: {state, mm, temp}}, 'daily': {date: {state, mm, low, high}} } }"""
    out = {}
    base_qs = (
        f"latitude={city['lat']}&longitude={city['lon']}"
        f"&hourly=temperature_2m,precipitation,weather_code"
        f"&daily=temperature_2m_max,temperature_2m_min,precipitation_sum,weather_code"
        f"&timezone=Asia%2FTaipei&forecast_days=7"
    )
    for m in MODELS:
        parsed = None
        for slug in m["tries"]:
            url = f"https://api.open-meteo.com/v1/forecast?{base_qs}&models={urllib.parse.quote(slug)}"
            try:
                j = fetch_json(url, timeout=16, retries=2)
                hr = j.get("hourly") or {}
                dy = j.get("daily") or {}
                ht = hr.get("time") or []
                if not ht:
                    continue
                h_temp = hr.get("temperature_2m") or []
                h_mm = hr.get("precipitation") or []
                h_cd = hr.get("weather_code") or []

                h_map = {}
                for idx, ts in enumerate(ht):
                    mm = float(h_mm[idx]) if idx < len(h_mm) and h_mm[idx] is not None else 0.0
                    cd = h_cd[idx] if idx < len(h_cd) and h_cd[idx] is not None else 3
                    tp = float(h_temp[idx]) if idx < len(h_temp) and h_temp[idx] is not None else None
                    h_map[ts] = {
                        "state": detect_hourly_state(mm, cd),
                        "mm": round(mm, 2),
                        "temp": round(tp, 2) if tp is not None else None,
                    }

                d_map = {}
                dt_list = dy.get("time") or []
                d_lo = dy.get("temperature_2m_min") or []
                d_hi = dy.get("temperature_2m_max") or []
                d_mm = dy.get("precipitation_sum") or []
                d_cd = dy.get("weather_code") or []
                for idx, ds in enumerate(dt_list):
                    lo = d_lo[idx] if idx < len(d_lo) else None
                    hi = d_hi[idx] if idx < len(d_hi) else None
                    if lo is None or hi is None:
                        continue
                    mm = float(d_mm[idx]) if idx < len(d_mm) and d_mm[idx] is not None else 0.0
                    cd = d_cd[idx] if idx < len(d_cd) and d_cd[idx] is not None else 3
                    d_map[ds] = {
                        "state": detect_daily_state(mm, cd),
                        "mm": round(mm, 2),
                        "low": round(float(lo), 1),
                        "high": round(float(hi), 1),
                    }
                parsed = {"hourly": h_map, "daily": d_map, "slug": slug}
                break
            except Exception as e:
                print(f"[WARN] {city['id']}/{m['id']}({slug}) 抓取失敗: {e}")
        if parsed:
            out[m["id"]] = parsed
    return out


# =========================================================
# 4. 雲端長短雙軌學習 (完全向下相容既有 weights.json / snapshots.json)
# =========================================================
def ensure_city_weight_rec(weights, cid):
    cities_map = weights.setdefault("cities", {})
    rec = cities_map.setdefault(cid, {})
    scores = rec.setdefault("scores", {})
    t_scores = rec.setdefault("tempScores", {})
    l_scores = rec.setdefault("longScores", {})
    lt_scores = rec.setdefault("longTempScores", {})
    for m in MODELS:
        mid = m["id"]
        scores.setdefault(mid, {"hits": 0.0, "total": 0.0})
        t_scores.setdefault(mid, {"biasSum": 0.0, "absErrSum": 0.0, "total": 0.0})
        l_scores.setdefault(mid, {"hits": 0.0, "total": 0.0})
        lt_scores.setdefault(mid, {"biasSum": 0.0, "absErrSum": 0.0, "total": 0.0})
    rec.setdefault("autoCount", 0)
    rec.setdefault("tempCount", 0)
    rec.setdefault("pendingCount", 0)
    rec.setdefault("gradedTargets", {})
    rec.setdefault("logs", [])
    rec.setdefault("longCount", 0)
    rec.setdefault("longTempCount", 0)
    rec.setdefault("longPendingCount", 0)
    rec.setdefault("longGradedTargets", {})
    rec.setdefault("longLogs", [])
    return rec


def load_snapshots_store():
    """同時相容舊版 list 格式與新版 dict 格式，無痛升級零遺失"""
    raw = load_json(SNAPS_FILE, None)
    if isinstance(raw, list):
        return {"snaps": raw, "longSnaps": [], "dailyObs": {}}
    if isinstance(raw, dict):
        return {
            "snaps": raw.get("snaps") if isinstance(raw.get("snaps"), list) else [],
            "longSnaps": raw.get("longSnaps") if isinstance(raw.get("longSnaps"), list) else [],
            "dailyObs": raw.get("dailyObs") if isinstance(raw.get("dailyObs"), dict) else {},
        }
    return {"snaps": [], "longSnaps": [], "dailyObs": {}}


def update_daily_obs_peak(daily_obs, cid, cwa, now_dt):
    """
    防跨日歸零機制：每次排程更新當日觀測到的最大累積雨量與最高／最低溫。
    即使隔天 00:05 排程延遲、氣象署 Now 已歸零，昨日峰值仍已安全鎖定。
    """
    today_str = now_dt.strftime("%Y-%m-%d")
    c_map = daily_obs.setdefault(cid, {})
    rec = c_map.setdefault(today_str, {
        "maxDayRain": 0.0,
        "max1hRain": 0.0,
        "minTemp": None,
        "maxTemp": None,
        "obsCount": 0,
    })
    if cwa.get("hasRain"):
        # 避免凌晨 00:00~00:15 抓到氣象署尚未歸零的前一日殘值誤算進新的一天
        if not (now_dt.hour == 0 and now_dt.minute < 15 and cwa["maxDay"] > cwa["max1h"] + 1.0):
            rec["maxDayRain"] = round(max(float(rec.get("maxDayRain", 0.0)), float(cwa["maxDay"])), 2)
        rec["max1hRain"] = round(max(float(rec.get("max1hRain", 0.0)), float(cwa["max1h"])), 2)
    tp = cwa.get("temp")
    if tp is not None:
        if rec["minTemp"] is None or tp < rec["minTemp"]:
            rec["minTemp"] = round(float(tp), 1)
        if rec["maxTemp"] is None or tp > rec["maxTemp"]:
            rec["maxTemp"] = round(float(tp), 1)
    rec["obsCount"] = int(rec.get("obsCount", 0)) + 1

    # 僅保留最近 10 天觀測峰值
    cutoff = (now_dt - timedelta(days=10)).strftime("%Y-%m-%d")
    for dk in list(c_map.keys()):
        if dk < cutoff:
            del c_map[dk]


def decay_rain_map(score_map, factor):
    for m in MODELS:
        s = score_map.get(m["id"])
        if s and s.get("total", 0) > 0:
            s["hits"] = round(s["hits"] * factor, 4)
            s["total"] = round(s["total"] * factor, 4)


def decay_temp_map(temp_map, factor):
    for m in MODELS:
        s = temp_map.get(m["id"])
        if s and s.get("total", 0) > 0:
            s["biasSum"] = round(s["biasSum"] * factor, 4)
            s["absErrSum"] = round(s["absErrSum"] * factor, 4)
            s["total"] = round(s["total"] * factor, 4)


def trim_dict_by_ts(d, keep=60):
    if len(d) <= keep:
        return d
    items = sorted(d.items(), key=lambda kv: kv[1], reverse=True)[:keep]
    return dict(items)


def grade_short_snapshots(store, weights, city_cwa, now_dt):
    now_ms = int(now_dt.timestamp() * 1000)
    snaps = store["snaps"]
    graded_any = 0

    for snap in snaps:
        if snap.get("graded"):
            continue
        cid = snap.get("cityId")
        cwa = city_cwa.get(cid)
        if not cwa or not cwa.get("hasRain"):
            continue
        t_ms = int(snap.get("targetMs", 0))
        if now_ms < t_ms + 20 * 60000:
            continue
        if now_ms > t_ms + 110 * 60000:
            snap["graded"] = True
            continue

        rec = ensure_city_weight_rec(weights, cid)
        t_iso = str(snap.get("targetIso") or "")
        t_key = t_iso[:13]  # YYYY-MM-DDTHH
        if t_key in rec["gradedTargets"]:
            snap["graded"] = True
            continue

        preds = snap.get("preds") or {}
        temps = snap.get("temps") or {}

        # --- 1) 短線氣溫對帳 (只要有實測溫度即計分) ---
        act_temp = cwa.get("temp")
        if act_temp is not None and temps:
            decay_temp_map(rec["tempScores"], DECAY_SHORT_TEMP)
            t_hit_any = False
            for m in MODELS:
                pt = temps.get(m["id"])
                if pt is None:
                    continue
                err = float(pt) - float(act_temp)
                if abs(err) > 15.0:
                    continue
                ts = rec["tempScores"][m["id"]]
                ts["biasSum"] = round(ts["biasSum"] + err, 4)
                ts["absErrSum"] = round(ts["absErrSum"] + abs(err), 4)
                ts["total"] = round(ts["total"] + 1.0, 4)
                t_hit_any = True
            if t_hit_any:
                rec["tempCount"] = int(rec.get("tempCount", 0)) + 1

        # --- 2) 短線降雨對帳 (避開毛毛雨模糊灰區 & 全晴免灌水) ---
        max1h = float(cwa.get("max1h", 0.0))
        wx_rain = ("雨" in str(cwa.get("weather") or ""))
        act_state = None
        if max1h >= 0.5:
            act_state = "rain"
        elif max1h == 0.0 and not wx_rain:
            act_state = "dry"

        r_pred = sum(1 for m in MODELS if m["rainShort"] and preds.get(m["id"]) == "rain")
        t_pred = sum(1 for m in MODELS if m["rainShort"] and preds.get(m["id"]) == "trace")

        if act_state == "rain" or (act_state == "dry" and (r_pred > 0 or t_pred > 0)):
            decay_rain_map(rec["scores"], DECAY_SHORT_RAIN)
            marks = []
            for m in MODELS:
                mid = m["id"]
                p = preds.get(mid)
                if not m["rainShort"] or not p:
                    continue
                if act_state == "rain":
                    pts = 1.0 if p == "rain" else (0.5 if p == "trace" else 0.0)
                else:
                    pts = 1.0 if p == "dry" else (0.6 if p == "trace" else 0.0)
                rec["scores"][mid]["hits"] = round(rec["scores"][mid]["hits"] + pts, 4)
                rec["scores"][mid]["total"] = round(rec["scores"][mid]["total"] + 1.0, 4)
                mk = "✓" if pts >= 0.99 else ("△" if pts >= 0.4 else "✗")
                marks.append(f"{m['short']}{mk}")

            rec["autoCount"] = int(rec.get("autoCount", 0)) + 1
            mm_label = f"{max1h:.1f}mm" if act_state == "rain" else "無雨"
            dt_lbl = t_iso[5:16].replace("-", "/").replace("T", " ")
            lead = snap.get("lead", 3)
            log_txt = f"[雲端] {dt_lbl}（{lead}h前）實測{mm_label} → {' '.join(marks)}"
            rec["logs"].insert(0, {"ts": now_ms, "text": log_txt})
            rec["logs"] = rec["logs"][:8]
            graded_any += 1

        rec["gradedTargets"][t_key] = now_ms
        rec["gradedTargets"] = trim_dict_by_ts(rec["gradedTargets"], 60)
        snap["graded"] = True

    # 清理超過 36 小時或已批改的短線考卷
    keep_snaps = []
    for s in snaps:
        if s.get("graded"):
            continue
        if now_ms - int(s.get("targetMs", 0)) > 120 * 60000:
            continue
        keep_snaps.append(s)
    store["snaps"] = keep_snaps[-80:]
    return graded_any


def save_short_snapshots(store, city_preds, now_dt):
    snaps = store["snaps"]
    existing_ids = {s.get("id") for s in snaps}
    base_hr = now_dt.replace(minute=0, second=0, microsecond=0)

    for city in CITIES:
        cid = city["id"]
        mp = city_preds.get(cid) or {}
        if not mp:
            continue
        for lead in (3, 6):
            tgt_dt = base_hr + timedelta(hours=lead)
            t_iso = tgt_dt.strftime("%Y-%m-%dT%H:00")
            sid = f"{cid}_{t_iso}_{lead}h"
            if sid in existing_ids:
                continue
            preds = {}
            temps = {}
            for m in MODELS:
                mid = m["id"]
                h_rec = (mp.get(mid) or {}).get("hourly", {}).get(t_iso)
                if not h_rec:
                    continue
                preds[mid] = h_rec["state"]
                if h_rec.get("temp") is not None:
                    temps[mid] = h_rec["temp"]
            if len(preds) >= 3:
                snaps.append({
                    "id": sid,
                    "cityId": cid,
                    "targetIso": t_iso,
                    "targetMs": int(tgt_dt.timestamp() * 1000),
                    "lead": lead,
                    "preds": preds,
                    "temps": temps,
                    "graded": False,
                })
                existing_ids.add(sid)
    store["snaps"] = snaps[-80:]


def save_long_snapshots(store, city_preds, now_dt):
    """
    每天發一次「3 天後 (D3)」與「5 天後 (D5)」的長線考卷。
    為了讓當天白天剛出爐的主報能入卷，於台北時間 12:00 後建立（若當日還沒建過即建）。
    """
    if now_dt.hour < 12:
        return
    long_snaps = store["longSnaps"]
    existing_ids = {s.get("id") for s in long_snaps}
    today = now_dt.date()

    for city in CITIES:
        cid = city["id"]
        mp = city_preds.get(cid) or {}
        if not mp:
            continue
        for lead_days in (3, 5):
            tgt_date = (today + timedelta(days=lead_days)).strftime("%Y-%m-%d")
            sid = f"{cid}_{tgt_date}_D{lead_days}"
            if sid in existing_ids:
                continue
            preds = {}
            for m in MODELS:
                mid = m["id"]
                d_rec = (mp.get(mid) or {}).get("daily", {}).get(tgt_date)
                if d_rec:
                    preds[mid] = d_rec
            if len(preds) >= 4:
                long_snaps.append({
                    "id": sid,
                    "cityId": cid,
                    "targetDate": tgt_date,
                    "leadDays": lead_days,
                    "createdDate": today.strftime("%Y-%m-%d"),
                    "preds": preds,
                    "graded": False,
                })
                existing_ids.add(sid)
                print(f"[OK] 建立長線考卷: {sid} ({len(preds)} 家模型)")
    store["longSnaps"] = long_snaps[-60:]


def grade_long_snapshots(store, weights, now_dt):
    """
    當目標日已完整結束（today > targetDate），取用 dailyObs 中累積好的當日峰值來批改。
    包含 4 項安全護欄：
    1. 不靠午夜壓線抓 Now，直接取前一日整天觀測峰值 maxDayRain / max1hRain
    2. 確認前一日有完整觀測（obsCount >= 12）才判定「無雨」與「高低溫」
    3. 全模型皆預測無雨且實際無雨時跳過降雨計分，避免乾季分數灌水
    4. 跨午夜寬容：目標日無雨但前一天或後一天有 >= 2mm 顯著降雨，猜雨模型給 0.35 寬容分
    """
    now_ms = int(now_dt.timestamp() * 1000)
    today_str = now_dt.strftime("%Y-%m-%d")
    daily_obs = store["dailyObs"]
    long_snaps = store["longSnaps"]
    graded_any = 0

    for snap in long_snaps:
        if snap.get("graded"):
            continue
        t_date = str(snap.get("targetDate") or "")
        if not t_date or today_str <= t_date:
            continue  # 目標日還沒結束

        # 超過目標日 3 天還沒資料就標記過期
        t_dt = datetime.strptime(t_date, "%Y-%m-%d").date()
        if (now_dt.date() - t_dt).days > 3:
            snap["graded"] = True
            continue

        cid = snap.get("cityId")
        c_obs = (daily_obs.get(cid) or {}).get(t_date)
        if not c_obs:
            continue

        rec = ensure_city_weight_rec(weights, cid)
        lead = int(snap.get("leadDays", 3))
        tk = f"{t_date}_D{lead}"
        if tk in rec["longGradedTargets"]:
            snap["graded"] = True
            continue

        obs_cnt = int(c_obs.get("obsCount", 0))
        act_mm = max(float(c_obs.get("maxDayRain", 0.0)), float(c_obs.get("max1hRain", 0.0)))
        preds = snap.get("preds") or {}

        # --- 1) 長線高低溫對帳 (需整日觀測樣本足夠 obsCount >= 12) ---
        act_lo = c_obs.get("minTemp")
        act_hi = c_obs.get("maxTemp")
        if obs_cnt >= 12 and act_lo is not None and act_hi is not None:
            decay_temp_map(rec["longTempScores"], DECAY_LONG_TEMP)
            lt_any = False
            for m in MODELS:
                p = preds.get(m["id"])
                if not p or p.get("low") is None or p.get("high") is None:
                    continue
                err_lo = float(p["low"]) - float(act_lo)
                err_hi = float(p["high"]) - float(act_hi)
                bias = (err_lo + err_hi) / 2.0
                abs_err = (abs(err_lo) + abs(err_hi)) / 2.0
                if abs_err > 15.0:
                    continue
                ts = rec["longTempScores"][m["id"]]
                ts["biasSum"] = round(ts["biasSum"] + bias, 4)
                ts["absErrSum"] = round(ts["absErrSum"] + abs_err, 4)
                ts["total"] = round(ts["total"] + 1.0, 4)
                lt_any = True
            if lt_any:
                rec["longTempCount"] = int(rec.get("longTempCount", 0)) + 1

        # --- 2) 長線降雨對帳 ---
        # 若要判「無雨」，需確認當天有穩定追蹤 (obsCount >= 12)；若已經測到顯著雨量則直接成立
        can_grade_rain = (act_mm >= 0.5) or (obs_cnt >= 12)
        if can_grade_rain:
            if act_mm >= 2.0:
                act_state, ev_weight = "rain", 1.0
            elif act_mm >= 0.5:
                act_state, ev_weight = "light", 0.6
            else:
                act_state, ev_weight = "dry", 1.0

            r_pred = sum(1 for m in MODELS if (preds.get(m["id"]) or {}).get("state") == "rain")
            t_pred = sum(1 for m in MODELS if (preds.get(m["id"]) or {}).get("state") == "trace")

            # 檢查前後日是否有顯著降雨（跨午夜邊界保護）
            prev_d = (t_dt - timedelta(days=1)).strftime("%Y-%m-%d")
            next_d = (t_dt + timedelta(days=1)).strftime("%Y-%m-%d")
            adj_rain = False
            for ad in (prev_d, next_d):
                ao = (daily_obs.get(cid) or {}).get(ad)
                if ao and max(float(ao.get("maxDayRain", 0.0)), float(ao.get("max1hRain", 0.0))) >= 2.0:
                    adj_rain = True
                    break

            if act_state in ("rain", "light") or (act_state == "dry" and (r_pred > 0 or t_pred > 0)):
                decay_rain_map(rec["longScores"], DECAY_LONG_RAIN)
                marks = []
                for m in MODELS:
                    mid = m["id"]
                    p = preds.get(mid)
                    if not p:
                        continue
                    pst = p.get("state")
                    if act_state == "rain":
                        pts = 1.0 if pst == "rain" else (0.45 if pst == "trace" else 0.0)
                    elif act_state == "light":
                        pts = 1.0 if pst in ("rain", "trace") else 0.35
                    else:
                        if pst == "dry":
                            pts = 1.0
                        elif pst == "trace":
                            pts = 0.65
                        else:
                            pts = 0.35 if adj_rain else 0.0
                    rec["longScores"][mid]["hits"] = round(rec["longScores"][mid]["hits"] + pts * ev_weight, 4)
                    rec["longScores"][mid]["total"] = round(rec["longScores"][mid]["total"] + ev_weight, 4)
                    mk = "✓" if pts >= 0.99 else ("△" if pts >= 0.35 else "✗")
                    marks.append(f"{m['short']}{mk}")

                rec["longCount"] = int(rec.get("longCount", 0)) + 1
                md = t_date[5:].replace("-", "/")
                mm_lbl = f"{act_mm:.1f}mm" if act_mm >= 0.5 else "無雨"
                t_lbl = f" {int(round(act_lo))}°/{int(round(act_hi))}°" if (obs_cnt >= 12 and act_lo is not None and act_hi is not None) else ""
                log_txt = f"[長線] {md}（{lead}天前）實測{mm_lbl}{t_lbl} → {' '.join(marks)}"
                rec["longLogs"].insert(0, {"ts": now_ms, "text": log_txt})
                rec["longLogs"] = rec["longLogs"][:8]
                graded_any += 1
                print(f"[OK] 長線批改完成 ({cid}): {log_txt}")

        rec["longGradedTargets"][tk] = now_ms
        rec["longGradedTargets"] = trim_dict_by_ts(rec["longGradedTargets"], 60)
        snap["graded"] = True

    # 清理已批改或超過 8 天的長線考卷
    cutoff_date = (now_dt.date() - timedelta(days=8)).strftime("%Y-%m-%d")
    store["longSnaps"] = [
        s for s in long_snaps
        if not s.get("graded") and str(s.get("targetDate") or "") >= cutoff_date
    ][-60:]
    return graded_any


def run_cloud_auto_training(api_key):
    now_dt = now_tw()
    rain_stations, wx_stations = fetch_cwa_observations(api_key)
    city_cwa = {c["id"]: summarize_city_cwa(c, rain_stations, wx_stations) for c in CITIES}

    weights = load_json(WEIGHTS_FILE, {"updated_at": iso_tw(now_dt), "cities": {}})
    store = load_snapshots_store()

    # 1. 更新今日觀測峰值 (防跨日歸零)
    for c in CITIES:
        ensure_city_weight_rec(weights, c["id"])
        update_daily_obs_peak(store["dailyObs"], c["id"], city_cwa[c["id"]], now_dt)

    # 2. 批改到期的短線 (3h/6h) 與長線 (3d/5d) 考卷
    g_short = grade_short_snapshots(store, weights, city_cwa, now_dt)
    g_long = grade_long_snapshots(store, weights, now_dt)

    # 3. 抓取最新 6 家模型預報並建立新考卷 (單次抓取同時服務短線＋長線)
    city_preds = {c["id"]: fetch_openmeteo_city_preds(c) for c in CITIES}
    save_short_snapshots(store, city_preds, now_dt)
    save_long_snapshots(store, city_preds, now_dt)

    # 4. 更新各城市待批改考卷數
    for c in CITIES:
        cid = c["id"]
        rec = ensure_city_weight_rec(weights, cid)
        rec["pendingCount"] = sum(1 for s in store["snaps"] if not s.get("graded") and s.get("cityId") == cid)
        rec["longPendingCount"] = sum(1 for s in store["longSnaps"] if not s.get("graded") and s.get("cityId") == cid)

    weights["updated_at"] = iso_tw(now_dt)
    save_json(WEIGHTS_FILE, weights)
    save_json(SNAPS_FILE, store)
    print(f"[DONE] 雲端長短雙軌學習完成：短線批改 {g_short} 筆、長線批改 {g_long} 筆")


def main():
    api_key = (os.environ.get("CWA_API_KEY") or os.environ.get("CWA_KEY") or "").strip()
    if not api_key:
        print("[ERROR] 缺少環境變數 CWA_API_KEY，請確認 GitHub Secrets 設定。", file=sys.stderr)
        sys.exit(1)

    os.makedirs(DATA_DIR, exist_ok=True)
    fetch_radar_and_warnings(api_key)
    try:
        run_cloud_auto_training(api_key)
    except Exception as e:
        print(f"[ERROR] 雲端自動學習流程異常: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
