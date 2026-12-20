#!/usr/bin/env python3
"""
三峽・板橋 輕量雲端排程：官方雷達圖、災害特報 & 24/7 雙軌自動延遲對帳學習
- 僅使用 Python 標準函式庫，免安裝套件，在公開 GitHub Repo 執行免費快速（不再抓取 15MB 雷達格點大檔）。
- 產出：
  1. data/radar_local.json : 氣象署 O-A0058-003 官方合成雷達圖連結 + W-C0033-001 縣市警特報
  2. data/weights.json     : 24/7 雲端延遲對帳訓練後的 5 家高解析降雨命中率 ＋ 6 家氣溫誤差統計與對帳日誌
  3. data/snapshots.json   : 雲端待批改的 +3h / +6h 預測考卷（內部暫存）
"""

import os
import re
import json
import math
import ssl
import urllib.request
import urllib.parse
from datetime import datetime, timezone, timedelta

TW_TZ = timezone(timedelta(hours=8))
DATA_DIR = "data"
RADAR_OUT = os.path.join(DATA_DIR, "radar_local.json")
WEIGHTS_OUT = os.path.join(DATA_DIR, "weights.json")
SNAPS_OUT = os.path.join(DATA_DIR, "snapshots.json")

CITIES = [
    {"id": "sanxia",  "name": "三峽", "lat": 24.9347, "lon": 121.3689, "elev": 40, "county": "新北市"},
    {"id": "banqiao", "name": "板橋", "lat": 25.0143, "lon": 121.4672, "elev": 10, "county": "新北市"},
]

# 短程降雨對帳專攻 5 家高解析物理模型 (5-13km)
RAIN_MODELS = [
    {"id": "jma",   "name": "日本", "tries": ["jma_seamless", "jma_msm"]},
    {"id": "ecmwf", "name": "歐洲", "tries": ["ecmwf_ifs", "ecmwf_ifs025"]},
    {"id": "ukmo",  "name": "英國", "tries": ["ukmo_global_deterministic_10km", "ukmo_seamless", "gem_seamless"]},
    {"id": "icon",  "name": "德國", "tries": ["icon_seamless", "icon_global"]},
    {"id": "gfs",   "name": "美國", "tries": ["gfs_seamless", "gfs_global"]},
]

# 氣溫對帳涵蓋全部 6 家模型（含歐洲 AI）
ALL_MODELS = RAIN_MODELS + [
    {"id": "aifs",  "name": "歐洲AI", "tries": ["ecmwf_aifs025", "ecmwf_aifs025_single"]},
]
RAIN_MODEL_IDS = {m["id"] for m in RAIN_MODELS}

POINT_RAIN_MM = 0.2
POINT_TRACE_MM = 0.05
AUTO_RAIN_CONFIRM_MM = 1.0
DECAY_FACTOR = 0.95
TEMP_DECAY_FACTOR = 0.94
TEMP_OUTLIER_MAX_DIFF = 8.0   # 氣溫對帳極端值保護（避開測站異常飆溫）
WX_TEMP_MAX_AGE_MIN = 95      # 氣象站每小時更新，允許 95 分鐘內實測


def now_tw():
    return datetime.now(TW_TZ)


def http_get_json(url, timeout=25):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "SanxiaBanqiaoWeatherBot/3.0 (GitHubActions)",
            "Accept": "application/json",
        },
    )
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw)


def haversine_km(lat1, lon1, lat2, lon2):
    R = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(math.radians(lat1))
        * math.cos(math.radians(lat2))
        * math.sin(dlon / 2) ** 2
    )
    return R * 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))


def load_json_file(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json_file(path, obj):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))


def parse_iso_dt(ts_str):
    if not ts_str or not isinstance(ts_str, str):
        return None
    s = ts_str.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TW_TZ)
        return dt.astimezone(TW_TZ)
    except ValueError:
        return None


def find_nested_key(obj, target_keys):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in target_keys and v is not None:
                return v
        for v in obj.values():
            res = find_nested_key(v, target_keys)
            if res is not None:
                return res
    elif isinstance(obj, list):
        for item in obj:
            res = find_nested_key(item, target_keys)
            if res is not None:
                return res
    return None


# =========================================================
# 1. 氣象署官方合成雷達圖 (O-A0058-003) 與警特報 (W-C0033-001)
# =========================================================
def fetch_cwa_radar_image_info(api_key):
    enc = urllib.parse.quote(api_key, safe="")
    for ds in ("O-A0058-003", "O-A0058-001"):
        url = f"https://opendata.cwa.gov.tw/fileapi/v1/opendataapi/{ds}?Authorization={enc}&downloadType=WEB&format=JSON"
        try:
            j = http_get_json(url, timeout=20)
            purl = find_nested_key(j, {"ProductURL", "productURL", "uri", "URI"})
            if isinstance(purl, str) and purl.startswith("http"):
                t_val = find_nested_key(j, {"DateTime", "obsTime", "ObsTime", "DataTime"})
                obs_t = ""
                if isinstance(t_val, str):
                    obs_t = t_val
                elif isinstance(t_val, dict):
                    obs_t = str(t_val.get("DateTime") or t_val.get("obsTime") or "")
                return purl, obs_t
        except Exception:
            continue
    return "", ""


def fetch_cwa_warnings(api_key):
    enc = urllib.parse.quote(api_key, safe="")
    url = f"https://opendata.cwa.gov.tw/api/v1/rest/datastore/W-C0033-001?Authorization={enc}&format=JSON"
    out = {}
    try:
        j = http_get_json(url, timeout=20)
        locs = (j.get("records") or {}).get("location") or []
        for loc in locs:
            cname = str(loc.get("locationName") or "").strip()
            hazards = (loc.get("hazardConditions") or {}).get("hazards") or []
            items = []
            for hz in hazards:
                info = hz.get("info") or {}
                phen = str(info.get("phenomena") or "").strip()
                sig = str(info.get("significance") or "").strip()
                if phen:
                    items.append(f"{phen}{sig}")
            if cname and items:
                out[cname] = items
        return out, True
    except Exception:
        return out, False


def build_radar_payload(now, radar_img_url, radar_obs_time, warnings, warnings_ok, prev_radar):
    prev = prev_radar if isinstance(prev_radar, dict) else {}
    eff_img = radar_img_url or prev.get("radar_img_url", "")
    eff_obs = radar_obs_time or (prev.get("obs_time", "") if not radar_img_url else now.isoformat(timespec="seconds"))
    eff_warns = warnings if warnings_ok else prev.get("warnings", {})
    return {
        "updated_at": now.isoformat(timespec="seconds"),
        "obs_time": eff_obs,
        "radar_img_url": eff_img,
        "warnings": eff_warns,
    }


# =========================================================
# 2. 氣象署實測站 (O-A0002-001 雨量 / O-A0001-001 氣溫)
# =========================================================
def parse_cwa_rain_val(v):
    if v is None:
        return None
    if str(v).strip().upper() == "T":
        return 0.05
    try:
        n = float(v)
    except ValueError:
        return None
    if -998.5 <= n <= -997.5:
        return 0.0
    return None if n < 0 else n


def fetch_cwa_ground_truth(api_key):
    enc = urllib.parse.quote(api_key, safe="")
    rain_stations = []
    wx_stations = []
    try:
        rj = http_get_json(
            f"https://opendata.cwa.gov.tw/api/v1/rest/datastore/O-A0002-001?Authorization={enc}&format=JSON",
            timeout=25,
        )
        for st in (rj.get("records") or {}).get("Station") or []:
            coords = (st.get("GeoInfo") or {}).get("Coordinates") or []
            wgs = next((c for c in coords if "WGS84" in str(c.get("CoordinateName", "")).upper()), coords[0] if coords else None)
            if not wgs:
                continue
            try:
                la, lo = float(wgs["StationLatitude"]), float(wgs["StationLongitude"])
            except Exception:
                continue
            re_el = st.get("RainfallElement") or {}
            p10 = parse_cwa_rain_val((re_el.get("Past10Min") or {}).get("Precipitation"))
            p1h = parse_cwa_rain_val((re_el.get("Past1hr") or {}).get("Precipitation"))
            if p10 is None and p1h is None:
                continue
            rain_stations.append({
                "name": st.get("StationName") or "測站",
                "obs": (st.get("ObsTime") or {}).get("DateTime") or "",
                "lat": la,
                "lon": lo,
                "p10": p10 or 0.0,
                "p1h": p1h or 0.0,
            })
    except Exception:
        pass

    try:
        wj = http_get_json(
            f"https://opendata.cwa.gov.tw/api/v1/rest/datastore/O-A0001-001?Authorization={enc}&format=JSON",
            timeout=25,
        )
        for st in (wj.get("records") or {}).get("Station") or []:
            coords = (st.get("GeoInfo") or {}).get("Coordinates") or []
            wgs = next((c for c in coords if "WGS84" in str(c.get("CoordinateName", "")).upper()), coords[0] if coords else None)
            if not wgs:
                continue
            try:
                la, lo = float(wgs["StationLatitude"]), float(wgs["StationLongitude"])
                we = st.get("WeatherElement") or {}
                temp = float(we.get("AirTemperature"))
                if temp < -40 or temp > 55:
                    continue
                hum_raw = we.get("RelativeHumidity")
                hum = int(round(float(hum_raw))) if hum_raw is not None and 0 <= float(hum_raw) <= 100 else None
                wx_txt = str(we.get("Weather") or "").strip()
                if wx_txt == "-99":
                    wx_txt = ""
                wx_stations.append({
                    "name": st.get("StationName") or "",
                    "obs": (st.get("ObsTime") or {}).get("DateTime") or "",
                    "lat": la,
                    "lon": lo,
                    "temp": temp,
                    "hum": hum,
                    "weather": wx_txt,
                })
            except Exception:
                continue
    except Exception:
        pass

    return rain_stations, wx_stations


def nearest_ground_summary(city, rain_stations, wx_stations):
    max10, max1h = 0.0, 0.0
    if rain_stations:
        ranked = sorted(
            [(haversine_km(city["lat"], city["lon"], s["lat"], s["lon"]), s) for s in rain_stations],
            key=lambda x: x[0],
        )
        picked = [x for x in ranked if x[0] <= 8.0][:3] or ranked[:3]
        max10 = max(x[1]["p10"] for x in picked)
        max1h = max(x[1]["p1h"] for x in picked)
    n_wx = None
    if wx_stations:
        bw = min(wx_stations, key=lambda s: haversine_km(city["lat"], city["lon"], s["lat"], s["lon"]))
        if haversine_km(city["lat"], city["lon"], bw["lat"], bw["lon"]) <= 12.0:
            n_wx = bw
    if not rain_stations and not n_wx:
        return None
    return {"max10": max10, "max1h": max1h, "wx": n_wx}


# =========================================================
# 3. 24/7 雲端雙軌自動延遲對帳學習 (data/weights.json + snapshots.json)
# =========================================================
def is_rain_wmo(code):
    return code is not None and ((51 <= code <= 67) or (80 <= code <= 82) or (95 <= code <= 99))


def detect_state(mm, code):
    if mm is not None:
        if mm >= POINT_RAIN_MM:
            return "rain"
        if mm >= POINT_TRACE_MM or (is_rain_wmo(code) and mm >= 0.01):
            return "trace"
        return "dry"
    return "rain" if is_rain_wmo(code) else "dry"


def fetch_openmeteo_hourly_preds(city):
    preds_by_hour = {}  # hour_iso -> {model_id: {state, mm, temp}}
    for m in ALL_MODELS:
        for slug in m["tries"]:
            url = (
                f"https://api.open-meteo.com/v1/forecast?latitude={city['lat']}&longitude={city['lon']}"
                f"&elevation={city['elev']}&hourly=temperature_2m,precipitation,weather_code"
                f"&timezone=Asia%2FTaipei&forecast_days=2&models={urllib.parse.quote(slug)}"
            )
            try:
                d = http_get_json(url, timeout=15)
                hr = d.get("hourly") or {}
                times = hr.get("time") or []
                tps = hr.get("temperature_2m") or []
                mms = hr.get("precipitation") or []
                cds = hr.get("weather_code") or []
                if times and len(times) == len(mms):
                    for idx, tstr in enumerate(times):
                        mm = mms[idx] if idx < len(mms) else 0.0
                        cd = cds[idx] if idx < len(cds) else 3
                        tp = tps[idx] if idx < len(tps) else None
                        preds_by_hour.setdefault(tstr, {})[m["id"]] = {
                            "state": detect_state(mm, cd),
                            "mm": round(float(mm or 0.0), 2),
                            "temp": round(float(tp), 1) if tp is not None else None,
                        }
                    break
            except Exception:
                continue
    return preds_by_hour


def ensure_city_weight_rec(wdata, cid):
    cities_map = wdata.setdefault("cities", {})
    if cid not in cities_map:
        cities_map[cid] = {
            "scores": {m["id"]: {"hits": 0.0, "total": 0.0} for m in RAIN_MODELS},
            "tempScores": {m["id"]: {"biasSum": 0.0, "absErrSum": 0.0, "total": 0.0} for m in ALL_MODELS},
            "autoCount": 0,
            "tempCount": 0,
            "gradedTargets": {},
            "tempGradedTargets": {},
            "logs": [],
        }
    rec = cities_map[cid]
    for m in RAIN_MODELS:
        rec.setdefault("scores", {}).setdefault(m["id"], {"hits": 0.0, "total": 0.0})
    for m in ALL_MODELS:
        rec.setdefault("tempScores", {}).setdefault(m["id"], {"biasSum": 0.0, "absErrSum": 0.0, "total": 0.0})
    rec.setdefault("autoCount", 0)
    rec.setdefault("tempCount", 0)
    rec.setdefault("gradedTargets", {})
    rec.setdefault("tempGradedTargets", {})
    rec.setdefault("logs", [])
    return rec


def run_cloud_auto_training(rain_stations, wx_stations):
    now = now_tw()
    now_ms = int(now.timestamp() * 1000)
    hour_key = now.strftime("%Y-%m-%dT%H:00")

    wdata = load_json_file(WEIGHTS_OUT, {"updated_at": "", "last_snapshot_hour": "", "cities": {}})
    snaps = load_json_file(SNAPS_OUT, [])
    if not isinstance(snaps, list):
        snaps = []

    # A. 每小時整點批次自動存 +3h 與 +6h 預測考卷（節省外部請求，每小時只抓 1 次）
    if wdata.get("last_snapshot_hour") != hour_key:
        snaps = [s for s in snaps if isinstance(s, dict) and (now_ms - s.get("targetMs", 0)) < 36 * 3600 * 1000]
        for city in CITIES:
            hourly_map = fetch_openmeteo_hourly_preds(city)
            for lead in (3, 6):
                target_dt = (now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=lead))
                target_iso = target_dt.strftime("%Y-%m-%dT%H:00")
                snap_id = f"{city['id']}_{target_iso}_L{lead}"
                if any(s.get("id") == snap_id for s in snaps):
                    continue
                preds = hourly_map.get(target_iso) or {}
                if len(preds) >= 3:
                    snaps.append({
                        "id": snap_id,
                        "cityId": city["id"],
                        "targetIso": target_iso,
                        "targetMs": int(target_dt.timestamp() * 1000),
                        "lead": lead,
                        "preds": preds,
                        "graded": False,
                    })
        if len(snaps) > 120:
            snaps = snaps[-120:]
        wdata["last_snapshot_hour"] = hour_key

    # B. 用最新氣象署實測自動批改到期考卷（雙軌：全天候氣溫誤差對帳 ＋ 關鍵局降雨命中對帳）
    if rain_stations or wx_stations:
        for s in sorted(snaps, key=lambda x: x.get("lead", 0), reverse=True):
            if s.get("graded"):
                continue
            tms = s.get("targetMs", 0)
            if now_ms > tms + 110 * 60 * 1000:
                s["graded"] = True
                continue
            if now_ms < tms + 20 * 60 * 1000:
                continue
            city = next((c for c in CITIES if c["id"] == s.get("cityId")), None)
            if not city:
                continue
            gt_sum = nearest_ground_summary(city, rain_stations, wx_stations)
            if not gt_sum:
                continue
            rec = ensure_city_weight_rec(wdata, city["id"])
            t_iso = s.get("targetIso", "")
            preds = s.get("preds") or {}
            if len(preds) < 3:
                s["graded"] = True
                continue

            wx = gt_sum["wx"]

            # B1. 氣溫誤差對帳（晴雨皆可對帳，累積各模型偏冷/偏暖趨勢與 MAE）
            if wx and isinstance(wx.get("temp"), (int, float)) and t_iso not in rec["tempGradedTargets"]:
                wx_dt = parse_iso_dt(wx.get("obs"))
                wx_fresh = (wx_dt is None) or (-10.0 <= (now - wx_dt).total_seconds() / 60.0 <= WX_TEMP_MAX_AGE_MIN)
                if wx_fresh:
                    obs_t = float(wx["temp"])
                    valid_t_items = [
                        (mid, float(pval["temp"]) - obs_t)
                        for mid, pval in preds.items()
                        if mid in rec["tempScores"]
                        and isinstance(pval.get("temp"), (int, float))
                        and abs(float(pval["temp"]) - obs_t) <= TEMP_OUTLIER_MAX_DIFF
                    ]
                    if len(valid_t_items) >= 3:
                        for m in ALL_MODELS:
                            ts_rec = rec["tempScores"][m["id"]]
                            if ts_rec["total"] > 0:
                                ts_rec["biasSum"] = round(ts_rec["biasSum"] * TEMP_DECAY_FACTOR, 4)
                                ts_rec["absErrSum"] = round(ts_rec["absErrSum"] * TEMP_DECAY_FACTOR, 4)
                                ts_rec["total"] = round(ts_rec["total"] * TEMP_DECAY_FACTOR, 4)
                        for mid, err in valid_t_items:
                            ts_rec = rec["tempScores"][mid]
                            ts_rec["biasSum"] = round(ts_rec["biasSum"] + err, 4)
                            ts_rec["absErrSum"] = round(ts_rec["absErrSum"] + abs(err), 4)
                            ts_rec["total"] = round(ts_rec["total"] + 1.0, 4)
                        rec["tempCount"] += 1
                        rec["tempGradedTargets"][t_iso] = now_ms
                        if len(rec["tempGradedTargets"]) > 48:
                            oldest_t = sorted(rec["tempGradedTargets"].items(), key=lambda x: x[1])[: len(rec["tempGradedTargets"]) - 48]
                            for k, _ in oldest_t:
                                rec["tempGradedTargets"].pop(k, None)

            # B2. 降雨命中對帳（僅採 5 家高解析物理模型，關鍵局防洗分 + 高濕死角保護）
            if not rain_stations or t_iso in rec["gradedTargets"]:
                s["graded"] = True
                continue

            rain_preds = {mid: pv for mid, pv in preds.items() if mid in RAIN_MODEL_IDS}
            if len(rain_preds) < 3:
                s["graded"] = True
                continue

            c1h = gt_sum["max1h"]
            r_pred = sum(1 for v in rain_preds.values() if v.get("state") == "rain")
            is_humid_gray = (c1h == 0.0) and wx and (
                (wx.get("hum") is not None and wx["hum"] >= 85)
                or bool(re.search(r"雨|陰|霧", wx.get("weather") or ""))
            )

            gt_label, gw = None, 1.0
            if c1h >= AUTO_RAIN_CONFIRM_MM:
                gt_label = "rain"
            elif c1h == 0.0:
                if r_pred == 0 or is_humid_gray:
                    s["graded"] = True
                    continue
                gt_label = "dry"
            else:
                if r_pred == 0 or r_pred == len(rain_preds):
                    s["graded"] = True
                    continue
                gt_label, gw = "light", 0.5

            # 指數衰減舊分
            for m in RAIN_MODELS:
                sc = rec["scores"][m["id"]]
                if sc["total"] > 0:
                    sc["hits"] = round(sc["hits"] * DECAY_FACTOR, 4)
                    sc["total"] = round(sc["total"] * DECAY_FACTOR, 4)

            marks = []
            for mid, pval in rain_preds.items():
                if mid not in rec["scores"]:
                    continue
                st = pval.get("state", "dry")
                if gt_label == "rain":
                    hit = 1.0 if st == "rain" else (0.4 if st == "trace" else 0.0)
                elif gt_label == "dry":
                    hit = 1.0 if st == "dry" else (0.5 if st == "trace" else 0.0)
                else:
                    hit = 1.0 if st == "rain" else (0.8 if st == "trace" else 0.2)
                rec["scores"][mid]["hits"] = round(rec["scores"][mid]["hits"] + hit * gw, 4)
                rec["scores"][mid]["total"] = round(rec["scores"][mid]["total"] + gw, 4)
                mname = next((m["name"][0] for m in RAIN_MODELS if m["id"] == mid), mid)
                marks.append(f"{mname}{'✓' if hit >= 0.7 else ('△' if hit >= 0.4 else '✗')}")

            rec["autoCount"] += 1
            rec["gradedTargets"][t_iso] = now_ms
            if len(rec["gradedTargets"]) > 40:
                oldest = sorted(rec["gradedTargets"].items(), key=lambda x: x[1])[: len(rec["gradedTargets"]) - 40]
                for k, _ in oldest:
                    rec["gradedTargets"].pop(k, None)

            short_dt = f"{t_iso[5:10].replace('-', '/')} {t_iso[11:16]}"
            rec["logs"].insert(0, {"ts": now_ms, "text": f"[雲端] {short_dt}（{s['lead']}h前）實測 {c1h:.1f}mm → {' '.join(marks)}"})
            rec["logs"] = rec["logs"][:8]
            s["graded"] = True

    for city in CITIES:
        rec = ensure_city_weight_rec(wdata, city["id"])
        rec["pendingCount"] = sum(
            1 for s in snaps
            if not s.get("graded") and s.get("cityId") == city["id"] and now_ms <= s.get("targetMs", 0) + 110 * 60 * 1000
        )

    wdata["updated_at"] = now.isoformat(timespec="seconds")
    save_json_file(WEIGHTS_OUT, wdata)
    save_json_file(SNAPS_OUT, snaps)


def main():
    api_key = (os.environ.get("CWA_API_KEY") or "").strip()
    if not api_key:
        print("ERROR: Missing CWA_API_KEY environment variable.")
        return

    now = now_tw()
    prev_radar = load_json_file(RADAR_OUT, None)

    # 1. 抓氣象署官方合成雷達圖 URL 與縣市警特報（極速輕量，不再抓 15MB 格點大檔）
    radar_img_url, radar_obs_time = fetch_cwa_radar_image_info(api_key)
    warnings, warnings_ok = fetch_cwa_warnings(api_key)
    radar_payload = build_radar_payload(now, radar_img_url, radar_obs_time, warnings, warnings_ok, prev_radar)
    save_json_file(RADAR_OUT, radar_payload)
    print(f"Saved {RADAR_OUT} ({os.path.getsize(RADAR_OUT)} bytes, img_ok={bool(radar_payload['radar_img_url'])})")

    # 2. 抓實測站並執行 24/7 雲端雙軌自動延遲對帳學習
    rain_st, wx_st = fetch_cwa_ground_truth(api_key)
    print(f"Fetched CWA stations: rain={len(rain_st)}, wx={len(wx_st)}")
    run_cloud_auto_training(rain_st, wx_st)
    print(f"Saved {WEIGHTS_OUT} ({os.path.getsize(WEIGHTS_OUT)} bytes)")


if __name__ == "__main__":
    main()
