from http.server import BaseHTTPRequestHandler
import json
import requests
import os
import random
import time
import re
import hmac
import hashlib
import zlib
import base64
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse
import redis
from redis.backoff import NoBackoff
from redis.retry import Retry

try:
    from .stations import STATION_MAP
except ImportError:
    from stations import STATION_MAP

# ================= 設定區 =================
CLIENT_ID = os.environ.get('TDX_ID')
CLIENT_SECRET = os.environ.get('TDX_SECRET')
KV_URL = os.environ.get('UPSTASH_REDIS_KV_URL') or os.environ.get('UPSTASH_REDIS_URL') or os.environ.get('KV_URL')

API_BASE_V3 = "https://tdx.transportdata.tw/api/basic/v3/Rail/TRA"
API_BASE_V2 = "https://tdx.transportdata.tw/api/basic/v2/Rail/TRA"
AUTH_URL = "https://tdx.transportdata.tw/auth/realms/TDXConnect/protocol/openid-connect/token"

TW_TZ = timezone(timedelta(hours=8))

# 共用同一條 HTTP 連線：函式「醒著」時，之後呼叫 TDX 不必重新做 TLS 握手
HTTP = requests.Session()
# (連線逾時, 讀取逾時) 秒：TDX 卡住時不要一直等
TDX_TIMEOUT = (3.05, 8)
ALERT_TIMEOUT = (2, 2)          # 營運公告只是附帶的，慢的話就先不等，不要拖住班次

# 開發者後台（只用來看使用者回報）
ADMIN_PASS = os.environ.get('ADMIN_PASS')
ADMIN_TOKEN_TTL = 1800          # 登入後 30 分鐘內有效（每次使用會延長）
LOGIN_MAX_FAILS = 5             # 同一個 IP 最多錯 5 次
LOGIN_LOCK_SECONDS = 900        # 錯太多次鎖 15 分鐘
LOGIN_GLOBAL_MAX_FAILS = 30     # 所有 IP 合計，防止換 IP 硬猜
MAX_BODY_BYTES = 32 * 1024      # 回報內容上限 32KB
REPORT_RATE_MAX = 20            # 同一個 IP 10 分鐘內最多 20 筆回報
REPORT_RATE_WINDOW = 600
REPORT_TTL = 604800             # 回報保留 7 天
REPORT_ID_RE = re.compile(r"^report:\d{8}_\d{6}_\d{4}$")

ROUTE_CACHE_TTL = 7200          # 時刻表快取 2 小時（TDX 時刻表約 4 小時更新一次；即時停駛靠營運通阻公告）
EMPTY_ROUTE_CACHE_TTL = 300     # TDX 回空的時刻表只快取 5 分鐘：常常是 TDX 暫時沒資料，不能當成「沒有直達車」卡 2 小時
GENERAL_KEY = "v3_general_tt"  # 定期時刻表（壓縮過），每日時刻表空的時候備援用
DAY_ALL_KEY = "v3_dayall_"      # + 日期：當天全部班次（壓縮過），起訖站查詢回空時的第一個備援
DAY_ALL_TTL = 2 * 3600
DAY_ALL_MIN = 300              # 當天全部班次平常約 900 班；比這個少就當成資料不完整，不能拿來斷定「沒有直達車」
NO_TRAIN_TTL = 1800            # 確定沒有直達車的路線快取 30 分鐘
EMPTY_PACKED_TTL = 300          # 整份時刻表 TDX 回空或失敗：5 分鐘內不再打，不然每條新路線都多打一次 TDX，連續查就撞 429
EMPTY_MARK = "-"
GENERAL_CACHE_TTL = 6 * 3600     # 定期時刻表很少變
GENERAL_ROUTE_TTL = 1800         # 用定期時刻表算出來的路線只快取 30 分鐘，TDX 每日時刻表恢復後很快換回來
WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
QUERY_RATE_MAX = 40            # 同一個 IP 每分鐘最多查詢幾次（正常使用遠低於這個數字）
QUERY_RATE_WINDOW = 60
OVERNIGHT_END = "04:00"         # 不知道列車幾點始發時，凌晨 4 點前的當成跨夜車（見 is_next_day）
RATE_LIMIT_WAIT = 0.8           # TDX 回 429（太頻繁）時，等這麼久再重試一次

ALERT_KEY = "tra_alert_v2"
ALERT_CACHE_TTL = 600           # 營運通阻公告快取 10 分鐘（TDX 公告平常很少變）
ALERT_FAIL_TTL = 300            # 抓不到時，5 分鐘內不再重試
ALERT_KEEP = 3600               # 抓不到時，先沿用一小時內抓到的公告

TOKEN_KEY = "tdx_token"
DELAY_KEY = "v3_tra_delay_data"
DELAY_CACHE_TTL = 120           # 誤點快取 2 分鐘（列車經過報點站才會更新，更短只是多打 TDX）

REDIS_TIMEOUT = 2               # 秒。沒設的話連線斷掉時會一直等，整個查詢跟著卡住
REDIS_PAUSE = 10                # Redis 沒反應就先跳過它 10 秒，不然同一次查詢裡每個讀寫都要再等一次
redis_pause_until = 0


def make_redis(url):
    # 重試一次：函式閒置太久時舊連線常常已經被關掉，換一條新的就好
    return redis.from_url(url, socket_connect_timeout=REDIS_TIMEOUT, socket_timeout=REDIS_TIMEOUT, retry=Retry(NoBackoff(), 1))


# 不在啟動時 ping：連線會在第一次下指令時才建立，省掉冷啟動多一趟來回
redis_client = None
if KV_URL:
    try:
        redis_client = make_redis(KV_URL)
    except Exception as e:
        print(f"Redis Init Error: {e}")
        redis_client = None
else:
    print("Warning: No Redis URL found.")


def redis_ready():
    return redis_client is not None and time.time() >= redis_pause_until


def redis_failed(what, e):
    global redis_pause_until
    redis_pause_until = time.time() + REDIS_PAUSE
    print(f"Redis {what} Error: {e}")


def _flag(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def is_suspended(info, dep_stop, arr_stop):
    """TDX 的停駛旗標：0 正常、1 停駛、2 部分停駛。
    整班停駛 → 不顯示；部分停駛時，只要出發站或抵達站那一段停駛也不顯示。"""
    flag = _flag(info.get('SuspendedFlag'))
    if flag == 1:
        return True
    if flag == 2:
        return _flag(dep_stop.get('SuspendedFlag')) == 1 or _flag(arr_stop.get('SuspendedFlag')) == 1
    return False


def is_next_day(info, stop_times, dep_time):
    """TDX 照「始發那天」編班次，半夜 12 點後才到的站也在同一天的清單裡，日期要加一天。
    有始發站的時間就直接比；清單裡沒有始發站，只能把凌晨 4 點前的當成跨夜。"""
    origin = info.get('StartingStationID')
    for stop in stop_times:
        if (stop.get('StationID') == origin) if origin else (stop.get('StopSequence') == 1):
            if stop.get('DepartureTime'):
                return dep_time < stop['DepartureTime']
    return dep_time < OVERNIGHT_END


def _text(v):
    """TDX 的文字欄位有時是字串，有時是 {Zh_tw, En}。"""
    if isinstance(v, dict):
        return str(v.get('Zh_tw') or v.get('En') or '').strip()
    return str(v or '').strip()


def parse_alerts(data, now_aware):
    """把 TDX 營運通阻資料整理成要顯示的公告；格式不認得就回傳空的。
    Status 1 視為正常營運（不顯示），其他狀態或沒有 Status 都當成異常。"""
    items = data.get('Alerts') if isinstance(data, dict) else data
    if not isinstance(items, list):
        return []
    out = []
    for a in items:
        if not isinstance(a, dict):
            continue
        title = _text(a.get('Title'))
        desc = _text(a.get('Description'))
        if not title and not desc:
            continue
        if _flag(a.get('Status')) == 1 or '營運正常' in title or '正常營運' in title:
            continue
        end = a.get('EndTime')
        if end:
            try:
                if datetime.fromisoformat(str(end)).astimezone(TW_TZ) < now_aware:
                    continue
            except ValueError:
                pass
        out.append({
            "title": (title or desc)[:80],
            "desc": desc[:600],
            "url": _text(a.get('AlertURL'))[:300] if str(a.get('AlertURL', '')).startswith('http') else ''
        })
    return out[:5]


def route_key(start_id, end_id, date_str):
    # v4：快取內容多了 {"general": …}／{"empty": …} 兩種格式。預覽版和正式站共用同一個 Redis，
    # 舊版程式讀到新格式會 500，所以換一個 key 前綴，新舊版各用各的。
    return f"v4_route_{start_id}_{end_id}_{date_str}"


def raw_summary(res):
    """「檢查 TDX」用：TDX 原始回應的狀態、大小、最上層欄位、日期與更新時間、開頭一段內容。"""
    body = res.text or ""
    out = {"status": res.status_code, "bytes": len(body.encode()), "head": body[:300]}
    try:
        d = res.json()
        if isinstance(d, dict):
            out["keys"] = {k: (f"list[{len(v)}]" if isinstance(v, list) else v) for k, v in d.items()
                           if isinstance(v, list) or k in ("TrainDate", "UpdateTime", "SrcUpdateTime", "UpdateInterval", "SrcUpdateInterval")}
        elif isinstance(d, list):
            out["keys"] = f"list[{len(d)}]"
    except Exception:
        pass
    return out


def compact_general(raw_list):
    """定期時刻表整份很大（約 900 班），只留查詢需要的欄位再壓縮，才放得進 Redis。"""
    out = []
    for it in raw_list:
        info = it.get('TrainInfo', {})
        sd = it.get('ServiceDay') or {}
        days = "".join("1" if sd.get(d, 1) else "0" for d in WEEKDAYS) if sd else "1111111"
        stops = [f"{st.get('StationID','')}|{st.get('ArrivalTime') or ''}|{st.get('DepartureTime') or ''}" for st in it.get('StopTimes', [])]
        out.append([info.get('TrainNo'), info.get('TrainTypeName', {}).get('Zh_tw', ''), days, stops, _flag(info.get('SuspendedFlag'))])
    return base64.b64encode(zlib.compress(json.dumps(out, ensure_ascii=False).encode())).decode()


def general_route(packed, start_id, end_id, date_str):
    """從壓縮的定期時刻表挑出這天有開、先停 start 再停 end 的班次，轉成跟每日時刻表一樣的格式。"""
    trains = json.loads(zlib.decompress(base64.b64decode(packed)))
    wd = datetime.strptime(date_str, "%Y-%m-%d").weekday()
    out = []
    for row in trains:
        no, type_zh, days, stops = row[:4]
        if len(days) == 7 and days[wd] != "1":
            continue
        if len(row) > 4 and row[4] == 1:  # 整班停駛（部分停駛無法判斷是哪幾站，照樣列出）
            continue
        ids = [x.split("|")[0] for x in stops]
        if start_id not in ids or end_id not in ids:
            continue
        i, j = ids.index(start_id), ids.index(end_id)
        if i >= j:
            continue
        _, _, dep = stops[i].split("|")
        _, arr, arr_dep = stops[j].split("|")
        dep = dep or stops[i].split("|")[1]
        arr = arr or arr_dep
        stop_times = [{"StationID": start_id, "DepartureTime": dep}, {"StationID": end_id, "ArrivalTime": arr}]
        if i > 0:  # 附上始發站，才知道到這站時是不是已經過了午夜
            stop_times.append({"StationID": ids[0], "DepartureTime": stops[0].split("|")[2]})
        out.append({"TrainInfo": {"TrainNo": no, "TrainTypeName": {"Zh_tw": type_zh}, "StartingStationID": ids[0]},
                    "StopTimes": stop_times})
    return out


def no_direct_train(packed, start_id, end_id):
    """當天全部班次裡確定沒有這條路線（整班停駛的也算有）。沒有資料、或班數少到像資料不完整，都不能斷定。"""
    try:
        trains = json.loads(zlib.decompress(base64.b64decode(packed)))
    except Exception:
        return False
    for row in trains:
        ids = [x.split("|")[0] for x in row[3]]
        if start_id in ids and end_id in ids[ids.index(start_id) + 1:]:
            return False
    return len(trains) >= DAY_ALL_MIN


def v2_od_to_v3(items, start_id, end_id):
    """v2 起訖站每日時刻表（DailyTrainInfo / OriginStopTime / DestinationStopTime）轉成 v3 的 TrainInfo / StopTimes。"""
    out = []
    if not isinstance(items, list):
        return out
    for it in items:
        if not isinstance(it, dict):
            continue
        info = it.get('DailyTrainInfo') or {}
        o = it.get('OriginStopTime') or {}
        d = it.get('DestinationStopTime') or {}
        if not info.get('TrainNo') or o.get('StationID') != start_id or d.get('StationID') != end_id:
            continue
        out.append({"TrainInfo": {"TrainNo": info.get('TrainNo'), "TrainTypeName": info.get('TrainTypeName') or {},
                                  "StartingStationID": info.get('StartingStationID'), "SuspendedFlag": info.get('SuspendedFlag')},
                    "StopTimes": [{"StationID": start_id, "StopSequence": o.get('StopSequence'), "DepartureTime": o.get('DepartureTime'), "SuspendedFlag": o.get('SuspendedFlag')},
                                  {"StationID": end_id, "ArrivalTime": d.get('ArrivalTime'), "SuspendedFlag": d.get('SuspendedFlag')}]})
    return out


def fetch_v2_od(start_id, end_id, date_str, get_headers):
    """v3 每日時刻表整個空掉時（2026-11-24 TDX「臺鐵靜態每日車次資料[Transform]」異常），v2 還有資料。失敗就回空。"""
    try:
        res = tdx_get(f"{API_BASE_V2}/DailyTimetable/OD/{start_id}/to/{end_id}/{date_str}", get_headers())
        if res.status_code != 200:
            print(f"v2 OD: {res.status_code}")
            return []
        return v2_od_to_v3(res.json(), start_id, end_id)
    except Exception as e:
        print(f"v2 OD failed: {e}")
        return []


def fetch_token():
    try:
        res = HTTP.post(AUTH_URL, data={'grant_type': 'client_credentials', 'client_id': CLIENT_ID, 'client_secret': CLIENT_SECRET}, timeout=TDX_TIMEOUT)
        if res.status_code != 200:
            return None
        data = res.json()
        token = data.get('access_token')
        if token:
            redis_set(TOKEN_KEY, token, max(data.get('expires_in', 86400) - 600, 60))
        return token
    except Exception:
        return None


def header_source(cached_token):
    """回傳 get_headers()。真的要打 TDX 才拿 token；同一次請求共用同一份，tdx_get 換了新 token 後面都跟著用。"""
    headers = {}
    def get_headers():
        if not headers:
            token = cached_token.decode('utf-8') if cached_token else fetch_token()
            if not token:
                raise Exception("Auth Failed")
            headers['authorization'] = f'Bearer {token}'
        return headers
    return get_headers


def tdx_get(url, headers, timeout=TDX_TIMEOUT):
    """打 TDX。429（請求太頻繁）等一下再試一次；401（存著的 token 提早失效）換一個新的再試一次。"""
    res = HTTP.get(url, headers=headers, timeout=timeout)
    if res.status_code == 429:
        time.sleep(RATE_LIMIT_WAIT)
        res = HTTP.get(url, headers=headers, timeout=timeout)
    elif res.status_code == 401:
        token = fetch_token()
        if token:
            headers['authorization'] = f'Bearer {token}'
            res = HTTP.get(url, headers=headers, timeout=timeout)
    return res


def redis_mget_and_count(keys, counter_key, window):
    """讀快取的同時把查詢次數 +1，一次 Redis 往返完成。回傳 ({key: bytes}, 次數)。"""
    if not redis_ready():
        return {}, 0
    # 每個時段用自己的 key：同一個 key 每次查詢都延長期限的話，一直有人查（例如宿舍共用 IP）就永遠不會歸零
    counter_key = f"{counter_key}:{int(time.time() // window)}"
    try:
        pipe = redis_client.pipeline(transaction=False)
        pipe.mget(keys)
        pipe.incr(counter_key)
        pipe.expire(counter_key, window)
        values, count, _ = pipe.execute()
        return {k: v for k, v in zip(keys, values) if v is not None}, int(count)
    except Exception as e:
        redis_failed("pipeline", e)
        return {}, 0


def read_packed(key):
    """Redis 裡的整份時刻表。沒有就回 None；剛問過 TDX、但 TDX 沒資料的話是 EMPTY_MARK。"""
    if not redis_ready():
        return None
    try:
        c = redis_client.get(key)
        return c.decode() if c else None
    except Exception as e:
        redis_failed(f"GET {key}", e)
        return None


def redis_set(key, value, ex):
    if not redis_ready():
        return
    try:
        redis_client.set(key, value, ex=ex)
    except Exception as e:
        redis_failed("SET", e)


class handler(BaseHTTPRequestHandler):

    def get_header_info(self, res):
        val = None
        for k, v in res.headers.items():
            if 'remaining' in k.lower(): val = v; break
        if val: return f"API(剩:{val})"
        return "API"

    def get_delays(self, cached_raw, get_headers):
        if cached_raw:
            try:
                return (json.loads(cached_raw), "Redis")
            except Exception:
                pass

        res = tdx_get(f"{API_BASE_V2}/LiveTrainDelay", get_headers())
        if res.status_code == 200:
            status_str = self.get_header_info(res)
            d_data = res.json()
            d_list = d_data.get('LiveTrainDelay', []) if isinstance(d_data, dict) else d_data
            new_delays = {t.get('TrainNo'): t.get('DelayTime', 0) for t in d_list}
            redis_set(DELAY_KEY, json.dumps(new_delays), DELAY_CACHE_TTL)
            return (new_delays, status_str)
        else:
            raise Exception(f"Delay Error: {res.status_code}")

    def fetch_alert_raw(self, get_headers):
        """先試 v3，再試 v2。回傳 (原始 JSON, 用到的版本)。"""
        last = None
        for base in (API_BASE_V3, API_BASE_V2):
            try:
                res = tdx_get(f"{base}/Alert", get_headers(), ALERT_TIMEOUT)
                if res.status_code == 200:
                    return res.json(), base.rsplit('/', 3)[-3]
                last = f"HTTP {res.status_code}"
            except requests.Timeout as e:
                last = str(e)
                break  # 已經等過一次了，不再等 v2
            except Exception as e:
                last = str(e)
        raise Exception(f"Alert Error: {last}")

    def get_alerts(self, cached_raw, get_headers, now_aware):
        """快取：got = 上次抓到的時間，next = 什麼時候再問 TDX。"""
        now = int(now_aware.timestamp())
        try:
            c = json.loads(cached_raw)
            got, next_ask, alerts = c["got"], c["next"], c["alerts"]
        except Exception:
            got, next_ask, alerts = 0, 0, []
        if now < next_ask:
            return alerts
        try:
            raw, _ = self.fetch_alert_raw(get_headers)
            got, next_ask, alerts = now, now + ALERT_CACHE_TTL, parse_alerts(raw, now_aware)
        except Exception as e:
            print(f"Alert fetch failed: {e}")
            next_ask = now + ALERT_FAIL_TTL
            if now - got > ALERT_KEEP:  # 抓失敗不代表狀況解除了，一小時內抓到的先繼續顯示
                alerts = []
        redis_set(ALERT_KEY, json.dumps({"got": got, "next": next_ask, "alerts": alerts}, ensure_ascii=False), ALERT_KEEP + ALERT_CACHE_TTL)
        return alerts

    def get_route_timetable(self, start_id, end_id, date_str, cached_raw, get_headers):
        if cached_raw:
            try:
                val = json.loads(cached_raw)
                if isinstance(val, dict) and val.get("empty"):
                    if not val.get("sure"):
                        self.no_data = True
                    return ([], "Redis")
                if isinstance(val, dict) and "general" in val:
                    self.used_general = True
                    return (val["general"], "Redis/General")
                # 舊版把 TDX 回的空清單也快取 2 小時；空的 list 一律當成沒快取，重新問 TDX
                if isinstance(val, list) and val:
                    return (val, "Redis")
            except Exception:
                pass

        res = tdx_get(f"{API_BASE_V3}/DailyTrainTimetable/OD/{start_id}/to/{end_id}/{date_str}", get_headers())
        if res.status_code == 200:
            status_str = self.get_header_info(res)
            raw_list = res.json().get('TrainTimetables') or []
            if raw_list:
                redis_set(route_key(start_id, end_id, date_str), json.dumps(raw_list), ROUTE_CACHE_TTL)
                return (raw_list, status_str)
            # 空的有兩種：真的沒有直達車，或 TDX 沒資料。Redis 裡有當天全部班次的話先看它，確定沒有就不用再問 TDX
            # （免費版每分鐘只能問 5 次，原本查一次這種路線就用掉 4 次，後面的人都查不到）
            if no_direct_train(read_packed(DAY_ALL_KEY + date_str), start_id, end_id):
                redis_set(route_key(start_id, end_id, date_str), json.dumps({"empty": True, "sure": True}), NO_TRAIN_TTL)
                return ([], status_str)
            # v3 每日時刻表整個空掉（2026-11-23 起全部路線都 0 班）：先問 v2 每日時刻表（含當天停駛／加開）
            v2 = fetch_v2_od(start_id, end_id, date_str, get_headers)
            if v2:
                redis_set(route_key(start_id, end_id, date_str), json.dumps(v2), ROUTE_CACHE_TTL)
                return (v2, "API/v2")
            # v2 也沒有：改用定期時刻表，不要直接說沒有車
            gen, src = self.general_fallback(start_id, end_id, date_str, get_headers)
            if gen and src == "Daily":
                # 當天全部班次篩出來的就是正式的每日時刻表，照一般快取
                redis_set(route_key(start_id, end_id, date_str), json.dumps(gen), ROUTE_CACHE_TTL)
                return (gen, "API/Daily")
            if gen:
                self.used_general = True
                redis_set(route_key(start_id, end_id, date_str), json.dumps({"general": gen}), GENERAL_ROUTE_TTL)
                return (gen, "General")
            sure = src == "Daily"  # 當天全部班次裡確定沒有
            if not sure:
                self.no_data = True
            redis_set(route_key(start_id, end_id, date_str), json.dumps({"empty": True, "sure": sure}), NO_TRAIN_TTL if sure else EMPTY_ROUTE_CACHE_TTL)
            return (raw_list, status_str)
        elif res.status_code == 429:
            # 重試後 TDX 還是嫌太頻繁：回給前端「查詢的人太多」，不要當成連線錯誤
            raise Exception("TDX Busy")
        else:
            raise Exception(f"Timetable Error: {res.status_code}")

    def packed_timetable(self, key, url, ttl, get_headers):
        """整份時刻表（當天全部班次或定期時刻表）：先看 Redis，沒有才打 TDX，壓縮後給所有路線共用。"""
        c = read_packed(key)
        if c:
            return None if c == EMPTY_MARK else c
        res = tdx_get(url, get_headers())
        if res.status_code != 200:
            print(f"{url}: {res.status_code}")
            if res.status_code != 429:  # 429 是太頻繁，不代表沒資料，不記
                redis_set(key, EMPTY_MARK, EMPTY_PACKED_TTL)
            return None
        raw = res.json().get('TrainTimetables') or []
        if not raw:
            redis_set(key, EMPTY_MARK, EMPTY_PACKED_TTL)
            return None
        packed = compact_general(raw)
        redis_set(key, packed, ttl)
        return packed

    def general_fallback(self, start_id, end_id, date_str, get_headers):
        """起訖站查詢回空時：先用當天全部班次自己篩；還是沒有再用定期時刻表。回傳 (班次, 來源)。
        ([], "Daily") 是當天全部班次裡確定沒有這條路線：不能再拿定期時刻表的班次出來，那些今天沒開。"""
        for key, url, ttl, src in (
            (DAY_ALL_KEY + date_str, f"{API_BASE_V3}/DailyTrainTimetable/TrainDate/{date_str}", DAY_ALL_TTL, "Daily"),
            (GENERAL_KEY, f"{API_BASE_V3}/GeneralTrainTimetable", GENERAL_CACHE_TTL, "General"),
        ):
            try:
                packed = self.packed_timetable(key, url, ttl, get_headers)
                if packed:
                    found = general_route(packed, start_id, end_id, date_str)
                    if found or (src == "Daily" and no_direct_train(packed, start_id, end_id)):
                        return (found, src)
            except Exception as e:
                print(f"{src} fallback failed: {e}")
        return ([], None)

    def process_daily_list(self, raw_list, date_str, start_id, end_id, delays, now_aware):
        processed = []
        today_start = now_aware.replace(hour=0, minute=0, second=0, microsecond=0)
        for item in raw_list:
            info = item.get('TrainInfo', {})
            no = info.get('TrainNo')
            raw_type = info.get('TrainTypeName', {}).get('Zh_tw', '')
            stop_times = item.get('StopTimes', [])
            dep_time, arr_time = None, None
            dep_stop, arr_stop = {}, {}
            for stop in stop_times:
                s_id = stop.get('StationID')
                if s_id == start_id: dep_time = stop.get('DepartureTime'); dep_stop = stop
                elif s_id == end_id: arr_time = stop.get('ArrivalTime'); arr_stop = stop
            if not dep_time or not arr_time: continue 

            dep_dt = datetime.strptime(f"{date_str} {dep_time}", "%Y-%m-%d %H:%M").replace(tzinfo=TW_TZ)
            arr_dt = datetime.strptime(f"{date_str} {arr_time}", "%Y-%m-%d %H:%M").replace(tzinfo=TW_TZ)
            if is_next_day(info, stop_times, dep_time):
                dep_dt += timedelta(days=1)
                arr_dt += timedelta(days=1)
            if arr_dt < dep_dt: arr_dt += timedelta(days=1)

            if is_suspended(info, dep_stop, arr_stop):
                # 凌晨也會讀昨天的清單，昨天就該開的那些不算在今天的停駛班數裡
                if dep_dt >= today_start:
                    self.suspended_count = getattr(self, 'suspended_count', 0) + 1
                continue

            display_type = raw_type
            type_color = "#ffffff"
            if "區間快" in raw_type: display_type, type_color = "區間快", "#0076B2"
            elif "區間" in raw_type: display_type, type_color = "區間車", "#0076B2"
            elif "普悠瑪" in raw_type: display_type, type_color = "普悠瑪", "#9C1637"
            elif "太魯閣" in raw_type: display_type, type_color = "太魯閣", "#9C1637"
            # 「自強(DMU2800、2900、3000型…)」是柴聯自強號，不是新自強 EMU3000
            elif "3000" in raw_type and "DMU" not in raw_type: display_type, type_color = "自強3000", "#ffffff"
            elif "自強" in raw_type: display_type, type_color = "自強號", "#DF3F1F"
            elif "莒光" in raw_type: display_type, type_color = "莒光號", "#FF8C00"

            raw_delay = _flag(delays.get(no))  # TDX 偶爾給空值，不能讓整個查詢失敗
            time_diff_seconds = (dep_dt - now_aware).total_seconds()
            
            if time_diff_seconds > 21600: delay = 0
            else: delay = raw_delay

            real_dep = dep_dt + timedelta(minutes=delay)
            real_arr = arr_dt + timedelta(minutes=delay)
            is_past = real_dep < (now_aware - timedelta(minutes=10))

            processed.append({
                "no": no, "type": display_type, "delay": delay, "color": type_color,
                "act_dep": real_dep.strftime("%H:%M"), "act_arr": real_arr.strftime("%H:%M"),
                "dep_date": real_dep.strftime("%Y-%m-%d"), "arr_date": real_arr.strftime("%Y-%m-%d"),
                "sch_dep": dep_time, "sch_arr": arr_time, "sort_key": real_dep.timestamp(), "is_past": is_past
            })
        return processed

    # ================= POST：使用者回報 / 開發者後台 =================

    def send_json(self, code, obj, admin=False):
        self.send_response(code)
        self.send_header('Content-type', 'application/json')
        if admin:
            # 後台 API：不允許跨網域、不快取
            self.send_header('Cache-Control', 'no-store')
        else:
            self.send_header('Access-Control-Allow-Origin', '*')
        self.end_headers()
        self.wfile.write(json.dumps(obj, ensure_ascii=False).encode())

    def client_ip(self):
        # Vercel 會自己設定 x-real-ip / x-forwarded-for（使用者送來的會被覆蓋）
        real = (self.headers.get('x-real-ip') or '').strip()
        if real:
            return real
        xff = self.headers.get('x-forwarded-for', '')
        ip = xff.split(',')[0].strip() if xff else ''
        return ip or self.client_address[0]

    def read_body(self):
        try:
            length = int(self.headers.get('Content-Length') or 0)
        except ValueError:
            length = 0
        if length > MAX_BODY_BYTES:
            return None
        return self.rfile.read(length) if length > 0 else b''

    def do_POST(self):
        params = parse_qs(urlparse(self.path).query)
        admin_action = params.get('admin', [None])[0]

        body = self.read_body()
        if body is None:
            return self.send_json(413, {"error": "Payload Too Large"}, admin=bool(admin_action))

        if admin_action:
            try:
                return self.handle_admin(admin_action, body)
            except Exception as e:
                print(f"Admin Error: {e}")
                return self.send_json(500, {"error": "Server Error"}, admin=True)

        # ---- 使用者回報 ----
        if not redis_client:
            return self.send_json(500, {"error": "No Redis"})
        try:
            data = json.loads(body.decode('utf-8') or '{}')
            if not isinstance(data, dict):
                return self.send_json(400, {"error": "Bad Request"})

            rl_key = f"rl:report:{self.client_ip()}"
            count = redis_client.incr(rl_key)
            if count == 1:
                redis_client.expire(rl_key, REPORT_RATE_WINDOW)
            if count > REPORT_RATE_MAX:
                return self.send_json(429, {"error": "Too Many Reports"})

            now_str = datetime.now(TW_TZ).strftime("%Y%m%d_%H%M%S")
            report_id = f"report:{now_str}_{random.randint(1000, 9999)}"
            redis_client.set(report_id, json.dumps(data, ensure_ascii=False), ex=REPORT_TTL)
            return self.send_json(200, {"status": "ok", "id": report_id})
        except Exception as e:
            print(f"Report Error: {e}")
            return self.send_json(500, {"error": "Upload Failed"})

    def handle_admin(self, action, body):
        if not redis_client:
            return self.send_json(503, {"error": "No Redis"}, admin=True)
        if not ADMIN_PASS:
            # 沒設定密碼就整個關閉，避免空密碼被當成正確
            return self.send_json(503, {"error": "Admin Disabled"}, admin=True)

        try:
            data = json.loads(body.decode('utf-8') or '{}')
            if not isinstance(data, dict): data = {}
        except Exception:
            data = {}

        if action == 'login':
            ip = self.client_ip()
            fail_key = f"admin:fail:{ip}"
            global_key = "admin:fail:_all"
            fails, global_fails = redis_client.mget([fail_key, global_key])
            if int(fails or 0) >= LOGIN_MAX_FAILS or int(global_fails or 0) >= LOGIN_GLOBAL_MAX_FAILS:
                return self.send_json(429, {"error": "Too Many Attempts"}, admin=True)

            p = str(data.get('p', '')).encode('utf-8')
            # compare_digest：比對時間固定，不會因為「前幾個字對了」而比較慢
            if not hmac.compare_digest(p, ADMIN_PASS.encode('utf-8')):
                pipe = redis_client.pipeline()
                pipe.incr(fail_key); pipe.expire(fail_key, LOGIN_LOCK_SECONDS)
                pipe.incr(global_key)
                if pipe.execute()[2] == 1:
                    redis_client.expire(global_key, LOGIN_LOCK_SECONDS)
                return self.send_json(401, {"error": "Auth Failed"}, admin=True)

            redis_client.delete(fail_key)
            token = secrets.token_urlsafe(32)
            redis_client.set(self.token_key(token), "1", ex=ADMIN_TOKEN_TTL)
            return self.send_json(200, {"token": token, "expires_in": ADMIN_TOKEN_TTL}, admin=True)

        # ---- 以下都需要有效 token ----
        auth = self.headers.get('Authorization', '')
        token = auth[7:].strip() if auth.startswith('Bearer ') else ''
        tkey = self.token_key(token) if token else None
        if not tkey or not redis_client.exists(tkey):
            return self.send_json(401, {"error": "Unauthorized"}, admin=True)

        if action == 'logout':
            redis_client.delete(tkey)
            return self.send_json(200, {"status": "ok"}, admin=True)

        redis_client.expire(tkey, ADMIN_TOKEN_TTL)

        if action == 'list_reports':
            keys = [k.decode('utf-8') for k in redis_client.scan_iter(match="report:*", count=200)]
            keys = sorted([k for k in keys if REPORT_ID_RE.match(k)], reverse=True)
            return self.send_json(200, {"reports": keys}, admin=True)

        if action == 'get_report':
            report_id = str(data.get('id', ''))
            if not REPORT_ID_RE.match(report_id):
                return self.send_json(400, {"error": "Bad Report ID"}, admin=True)
            content = redis_client.get(report_id)
            if not content:
                return self.send_json(404, {"error": "Not Found"}, admin=True)
            return self.send_json(200, {"report_content": json.loads(content)}, admin=True)

        if action == 'tdx_check':
            return self.send_json(200, self.tdx_check(data), admin=True)

        if action == 'station_check':
            return self.send_json(200, self.station_check(), admin=True)

        if action == 'clear_reports':
            keys = list(redis_client.scan_iter(match="report:*", count=200))
            if keys: redis_client.delete(*keys)
            return self.send_json(200, {"status": "ok", "deleted": len(keys)}, admin=True)

        return self.send_json(400, {"error": "Unknown Action"}, admin=True)

    def tdx_check(self, data):
        """開發者用：直接看 TDX 回傳的停駛欄位和營運通阻原始資料，確認程式有對上。"""
        now_aware = datetime.now(timezone.utc).astimezone(TW_TZ)
        get_headers = header_source(redis_client.get(TOKEN_KEY))

        out = {"time": now_aware.strftime("%Y-%m-%d %H:%M:%S"),
               "server_region": os.environ.get('VERCEL_REGION', '（未知）')}
        try:
            # 第一次 ping 可能包含建立連線（TLS 握手），第二次才是單純一次指令的來回時間
            t0 = time.perf_counter(); redis_client.ping()
            out["redis_first_ms"] = round((time.perf_counter() - t0) * 1000)
            samples = []
            for _ in range(3):
                t0 = time.perf_counter(); redis_client.ping()
                samples.append(round((time.perf_counter() - t0) * 1000))
            out["redis_ms"] = min(samples)
        except Exception as e:
            out["redis_error"] = str(e)
        try:
            get_headers()
            t0 = time.perf_counter()
            raw, ver = self.fetch_alert_raw(get_headers)
            out["tdx_ms"] = round((time.perf_counter() - t0) * 1000)
            out["alert_api"] = ver
            out["alert_parsed"] = parse_alerts(raw, now_aware)
            out["alert_raw"] = json.dumps(raw, ensure_ascii=False)[:3000]
        except Exception as e:
            out["alert_error"] = str(e)

        start = STATION_MAP.get(str(data.get('start', '臺北')), '1000')
        end = STATION_MAP.get(str(data.get('end', '高雄')), '4400')
        try:
            time.sleep(0.5)  # 跟上一個請求錯開，避免檢查工具自己撞到頻率限制
            res = tdx_get(f"{API_BASE_V3}/DailyTrainTimetable/OD/{start}/to/{end}/{now_aware.strftime('%Y-%m-%d')}", get_headers())
            items = res.json().get('TrainTimetables', []) if res.status_code == 200 else []
            out["timetable_status"] = res.status_code
            out["train_count"] = len(items)
            out["route"] = f"{start} → {end}"
            out["od_raw"] = raw_summary(res)
            try:
                g = redis_client.get(GENERAL_KEY)
                out["general_cache"] = ("空（5 分鐘）" if g == EMPTY_MARK.encode() else f"有（{len(g) // 1024} KB）") if g else "沒有快取"
                d = redis_client.get(DAY_ALL_KEY + now_aware.strftime('%Y-%m-%d'))
                out["day_all_cache"] = ("空（5 分鐘）" if d == EMPTY_MARK.encode() else f"有（{len(d) // 1024} KB）") if d else "沒有快取"
            except Exception as e:
                out["general_cache"] = f"讀取失敗：{e}"
            try:
                c = redis_client.get(route_key(start, end, now_aware.strftime('%Y-%m-%d')))
                v = json.loads(c) if c else None
                if v is None: out["route_cache"] = "沒有快取"
                elif isinstance(v, dict) and "general" in v: out["route_cache"] = f"定期時刻表 {len(v['general'])} 班"
                elif isinstance(v, dict): out["route_cache"] = "空（5 分鐘）"
                else: out["route_cache"] = f"{len(v)} 班"
            except Exception as e:
                out["route_cache"] = f"讀取失敗：{e}"
            flags = {}
            for it in items:
                k = str(it.get('TrainInfo', {}).get('SuspendedFlag', '（沒有這個欄位）'))
                flags[k] = flags.get(k, 0) + 1
            out["suspended_flag_counts"] = flags
            if items:
                out["sample_train_info_keys"] = sorted(items[0].get('TrainInfo', {}).keys())
                st = items[0].get('StopTimes') or [{}]
                out["sample_stop_keys"] = sorted(st[0].keys())
                # 午夜後的班次：確認 TDX 有沒有給始發站（is_next_day 靠它判斷日期），沒有這種班次就換一條深夜有車的路線查
                out["overnight_sample"] = [
                    {"no": i["TrainInfo"].get("TrainNo"), "origin": i["TrainInfo"].get("StartingStationID"), "overnight_station": i["TrainInfo"].get("OverNightStationID"),
                     "stops": [f"{x.get('StopSequence')}|{x.get('StationID')}|{x.get('DepartureTime')}" for x in i.get('StopTimes', [])][:30]}
                    for i in items if any(x.get('StationID') == start and (x.get('DepartureTime') or '9') < OVERNIGHT_END for x in i.get('StopTimes', []))][:3]
        except Exception as e:
            out["timetable_error"] = str(e)
        if out.get("train_count") == 0:
            # 每日時刻表是空的：看原始回應，分辨是「TDX 真的沒資料」還是「格式改了、我們讀錯欄位」
            date_str = now_aware.strftime('%Y-%m-%d')
            for name, url in (("train_date_raw", f"{API_BASE_V3}/DailyTrainTimetable/TrainDate/{date_str}?$top=1"),
                              ("v2_od_raw", f"{API_BASE_V2}/DailyTimetable/OD/{start}/to/{end}/{date_str}?$top=1")):
                try:
                    time.sleep(0.5)
                    out[name] = raw_summary(tdx_get(url, get_headers()))
                except Exception as e:
                    out[name] = f"失敗：{e}"
            # 順便試備援，看抓不抓得到
            try:
                time.sleep(0.5)
                t0 = time.perf_counter()
                found, src = self.general_fallback(start, end, now_aware.strftime('%Y-%m-%d'), get_headers)
                out["fallback_source"] = src or "都沒有"
                out["fallback_train_count"] = len(found)
                out["fallback_ms"] = round((time.perf_counter() - t0) * 1000)
            except Exception as e:
                out["general_error"] = str(e)
        return out

    def station_check(self):
        """開發者用：拿 TDX 官方車站資料，跟 stations.py 的站碼逐站比對。"""
        get_headers = header_source(redis_client.get(TOKEN_KEY))
        try:
            res = tdx_get(f"{API_BASE_V3}/Station", get_headers())
            if res.status_code != 200:
                return {"error": f"HTTP {res.status_code}"}
            data = res.json()
            items = data.get('Stations', []) if isinstance(data, dict) else data
        except Exception as e:
            return {"error": str(e)}
        official = {}
        for st in items:
            name = _text(st.get('StationName')).replace('台', '臺')
            if name and st.get('StationID'):
                official[name] = str(st.get('StationID'))
        wrong, not_found = [], []
        for name, sid in STATION_MAP.items():
            n = name.replace('台', '臺')
            if n not in official:
                not_found.append(f"{name} {sid}")
            elif official[n] != sid:
                wrong.append(f"{name}：程式 {sid}，官方 {official[n]}")
        mapped = {n.replace('台', '臺') for n in STATION_MAP}
        return {
            "official_count": len(official), "app_count": len(STATION_MAP),
            "wrong": wrong,
            "app_only": not_found,
            "official_only": sorted(f"{n} {i}" for n, i in official.items() if n not in mapped)
        }

    @staticmethod
    def token_key(token):
        # Redis 只存 token 的雜湊值，就算資料庫內容外洩也拿不到可用的 token
        return "admin:token:" + hashlib.sha256(token.encode('utf-8')).hexdigest()

    def do_GET(self):
        parsed_path = urlparse(self.path)
        params = parse_qs(parsed_path.query)

        start_station = params.get('start', [''])[0]
        end_station = params.get('end', [''])[0]
        want_next_day = params.get('next_day', ['0'])[0] == '1'

        if not CLIENT_ID or not CLIENT_SECRET: return self.send_error_response("Missing Env")
        start_id = STATION_MAP.get(start_station)
        end_id = STATION_MAP.get(end_station)
        if not start_id or not end_id:
            return self.send_error_response(f"Station Error")

        now_aware = datetime.now(timezone.utc).astimezone(TW_TZ)
        today_str = now_aware.strftime('%Y-%m-%d')
        tomorrow_str = (now_aware + timedelta(days=1)).strftime('%Y-%m-%d')
        yesterday_str = (now_aware - timedelta(days=1)).strftime('%Y-%m-%d')
        need_yesterday = now_aware.hour < 4

        # 一次 MGET 取回 token、時刻表、誤點的快取（原本是一個一個 GET）
        keys = [TOKEN_KEY, DELAY_KEY, ALERT_KEY, route_key(start_id, end_id, today_str)]
        self.suspended_count = 0
        self.used_general = False
        self.no_data = False  # 時刻表是空的，而且不能確定真的沒有直達車
        if want_next_day: keys.append(route_key(start_id, end_id, tomorrow_str))
        if need_yesterday: keys.append(route_key(start_id, end_id, yesterday_str))
        cached, query_count = redis_mget_and_count(keys, f"rl:query:{self.client_ip()}", QUERY_RATE_WINDOW)
        if query_count > QUERY_RATE_MAX:
            self.send_response(429)
            self.send_header('Content-type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Retry-After', str(QUERY_RATE_WINDOW - int(time.time() % QUERY_RATE_WINDOW)))
            self.end_headers()
            self.wfile.write(json.dumps({"error": "Too Many Requests"}).encode())
            return

        # token 只有在真的要打 TDX 時才拿；全部命中快取就完全不用
        get_headers = header_source(cached.get(TOKEN_KEY))

        def route(date_str):
            return self.get_route_timetable(start_id, end_id, date_str, cached.get(route_key(start_id, end_id, date_str)), get_headers)

        try:
            raw_today, status_today = route(today_str)

            raw_tmrw, status_tmrw = [], "Skipped"
            if want_next_day:
                raw_tmrw, status_tmrw = route(tomorrow_str)

            raw_yest, status_yest = [], "Skipped"
            if need_yesterday:
                raw_yest, status_yest = route(yesterday_str)

            delays = {}
            delay_failed = False
            delay_status = "Unknown"
            try:
                delays, delay_status = self.get_delays(cached.get(DELAY_KEY), get_headers)
            except Exception as e:
                delay_failed, delay_status = True, "Failed"

            alerts = self.get_alerts(cached.get(ALERT_KEY), get_headers, now_aware)

            processed = []
            if raw_yest:
                processed.extend(self.process_daily_list(raw_yest, yesterday_str, start_id, end_id, delays, now_aware))
            processed.extend(self.process_daily_list(raw_today, today_str, start_id, end_id, delays, now_aware))
            if raw_tmrw:
                # 誤點資料是今天正在跑的車，同車次明天那班不能套
                processed.extend(self.process_daily_list(raw_tmrw, tomorrow_str, start_id, end_id, {}, now_aware))

            unique_dict = {f"{p['sort_key']}_{p['no']}": p for p in processed}
            final_result = []
            now_ts = now_aware.timestamp()
            today_start = now_aware.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
            future_hours = 48 if want_next_day else 24
            future_limit = now_ts + (future_hours * 3600)
            past_limit = today_start

            for p in unique_dict.values():
                ts = p['sort_key']
                if ts >= past_limit and ts <= future_limit:
                    final_result.append(p)

            result = sorted(final_result, key=lambda x: x['sort_key'])
            # 時刻表整個是空的（不是被過濾掉），又不能確定真的沒有直達車：可能是 TDX 暫時沒資料，前端不能直接說「沒有直達車」
            route_empty = not raw_today and not raw_tmrw and not raw_yest and self.no_data

            self.send_response(200)
            self.send_header('Content-type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            # 一般查詢保持 60 秒快取；誤點抓失敗的話只快取 15 秒，前端 30 秒後重試才拿得到新的
            # 時刻表空的也只快取 15 秒，TDX 恢復後很快就查得到
            self.send_header('Cache-Control', 'public, max-age=15, s-maxage=15' if (delay_failed or route_empty) else 'public, max-age=60, s-maxage=60')
            self.end_headers()

            if need_yesterday: diag_route_status = f"Y:{status_yest} / T:{status_today} / N:{status_tmrw}"
            elif want_next_day: diag_route_status = f"T:{status_today} / N:{status_tmrw} (Loaded)"
            else: diag_route_status = f"T:{status_today} / N:Skipped"

            self.wfile.write(json.dumps({
                "update_time": now_aware.strftime("%H:%M:%S"),
                "start": start_station, "end": end_station, "delay_failed": delay_failed,
                "trains": result, "stats": { "original_count": len(final_result), "suspended": self.suspended_count, "route_empty": route_empty, "general": self.used_general },
                "alerts": alerts,
                "diagnostics": { "route_status": diag_route_status, "delay_status": delay_status }
            }).encode())
        except Exception as e:
            if str(e) == "TDX Busy":
                return self.send_busy_response()
            self.send_error_response(str(e))

    def send_busy_response(self):
        self.send_response(503)
        self.send_header('Content-type', 'application/json')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Retry-After', '30')
        self.end_headers()
        self.wfile.write(json.dumps({"error": "TDX Busy"}).encode())

    def send_error_response(self, msg):
        self.send_response(500)
        self.send_header('Content-type', 'application/json')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        # 原本沒有內容，前端 res.json() 會解析失敗，回報紀錄看不到真正的錯誤
        self.wfile.write(json.dumps({"error": msg}).encode())
