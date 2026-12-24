import io
import json
import os
import sys
import types
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'api'))

import index  # 不需要任何環境變數；沒有 Redis 時只會印警告

TW = timezone(timedelta(hours=8))
NOW = datetime(2026, 10, 28, 12, 0, tzinfo=TW)


def train(no="123", type_zh="區間車", dep="12:30", arr="13:10", flag=0, dep_flag=0, arr_flag=0):
    return {
        "TrainInfo": {"TrainNo": no, "TrainTypeName": {"Zh_tw": type_zh}, "SuspendedFlag": flag},
        "StopTimes": [
            {"StationID": "1000", "DepartureTime": dep, "SuspendedFlag": dep_flag},
            {"StationID": "1210", "ArrivalTime": arr, "SuspendedFlag": arr_flag},
        ],
    }


def process(raw, delays=None, now=NOW, date="2026-10-28", **kw):
    ctx = types.SimpleNamespace()
    out = index.handler.process_daily_list(ctx, raw, date, "1000", "1210", delays or {}, now, **kw)
    return out, getattr(ctx, 'suspended_count', 0)


class SuspendedTests(unittest.TestCase):
    def test_normal(self):
        self.assertFalse(index.is_suspended({"SuspendedFlag": 0}, {}, {}))

    def test_missing_or_garbage_flag_is_normal(self):
        self.assertFalse(index.is_suspended({}, {}, {}))
        self.assertFalse(index.is_suspended({"SuspendedFlag": "abc"}, {}, {}))

    def test_full_suspension(self):
        self.assertTrue(index.is_suspended({"SuspendedFlag": 1}, {}, {}))

    def test_partial_only_hides_when_our_stops_are_affected(self):
        info = {"SuspendedFlag": 2}
        self.assertFalse(index.is_suspended(info, {"SuspendedFlag": 0}, {"SuspendedFlag": 0}))
        self.assertTrue(index.is_suspended(info, {"SuspendedFlag": 1}, {"SuspendedFlag": 0}))
        self.assertTrue(index.is_suspended(info, {"SuspendedFlag": 0}, {"SuspendedFlag": 1}))


class AlertTests(unittest.TestCase):
    def test_normal_status_not_shown(self):
        data = {"Alerts": [{"Title": "全線營運正常", "Status": 1}]}
        self.assertEqual(index.parse_alerts(data, NOW), [])

    def test_title_says_normal_not_shown(self):
        self.assertEqual(index.parse_alerts([{"Title": "營運正常", "Status": 2}], NOW), [])

    def test_abnormal_shown(self):
        out = index.parse_alerts({"Alerts": [{"Title": "颱風停駛", "Description": "花東線", "Status": 2}]}, NOW)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["title"], "颱風停駛")

    def test_expired_hidden(self):
        a = {"Title": "舊公告", "Status": 2, "EndTime": "2026-10-27T00:00:00+08:00"}
        self.assertEqual(index.parse_alerts([a], NOW), [])

    def test_unknown_format_is_empty(self):
        self.assertEqual(index.parse_alerts({"Alerts": "oops"}, NOW), [])
        self.assertEqual(index.parse_alerts(None, NOW), [])
        self.assertEqual(index.parse_alerts([None, 5, {}], NOW), [])

    def test_text_as_dict(self):
        out = index.parse_alerts([{"Title": {"Zh_tw": "事故", "En": "x"}, "Status": 2}], NOW)
        self.assertEqual(out[0]["title"], "事故")

    def test_only_http_urls(self):
        out = index.parse_alerts([{"Title": "t", "Status": 2, "AlertURL": "javascript:alert(1)"}], NOW)
        self.assertEqual(out[0]["url"], "")

    def test_max_five(self):
        items = [{"Title": f"t{i}", "Status": 2} for i in range(9)]
        self.assertEqual(len(index.parse_alerts(items, NOW)), 5)


class ProcessTests(unittest.TestCase):
    def test_on_time(self):
        out, _ = process([train()])
        self.assertEqual(out[0]["delay"], 0)
        self.assertEqual((out[0]["act_dep"], out[0]["act_arr"]), ("12:30", "13:10"))

    def test_delay_shifts_both_times_and_keeps_scheduled(self):
        out, _ = process([train()], {"123": 15})
        t = out[0]
        self.assertEqual((t["act_dep"], t["act_arr"]), ("12:45", "13:25"))
        self.assertEqual((t["sch_dep"], t["sch_arr"]), ("12:30", "13:10"))
        self.assertEqual(t["delay"], 15)

    def test_delay_ignored_when_more_than_six_hours_away(self):
        out, _ = process([train(dep="20:00", arr="21:00")], {"123": 30})
        self.assertEqual(out[0]["delay"], 0)

    def test_suspended_filtered_and_counted(self):
        out, n = process([train(no="1", flag=1), train(no="2")])
        self.assertEqual([t["no"] for t in out], ["2"])
        self.assertEqual(n, 1)

    def test_train_missing_a_stop_is_skipped(self):
        t = train()
        t["StopTimes"] = t["StopTimes"][:1]
        self.assertEqual(process([t])[0], [])

    def test_past_train(self):
        out, _ = process([train(dep="11:00", arr="11:40"), train(dep="11:55", arr="12:30")])
        by = {t["sch_dep"]: t["is_past"] for t in out}
        self.assertTrue(by["11:00"])
        self.assertFalse(by["11:55"])  # 10 分鐘內剛開走的還保留

    def test_delay_can_bring_a_past_train_back(self):
        out, _ = process([train(dep="11:00", arr="11:40")], {"123": 65})
        self.assertFalse(out[0]["is_past"])

    def test_arrival_after_midnight_rolls_to_next_day(self):
        now = datetime(2026, 10, 28, 23, 0, tzinfo=TW)
        out, _ = process([train(dep="23:30", arr="00:20")], now=now)
        self.assertEqual(out[0]["arr_date"], "2026-10-29")
        self.assertEqual(out[0]["dep_date"], "2026-10-28")

    def test_delay_across_midnight_changes_date(self):
        now = datetime(2026, 10, 28, 23, 0, tzinfo=TW)
        out, _ = process([train(dep="23:50", arr="23:59")], {"123": 20}, now=now)
        self.assertEqual(out[0]["act_dep"], "00:10")
        self.assertEqual(out[0]["dep_date"], "2026-10-29")

    def test_after_midnight_stop_belongs_to_next_day(self):
        # 23:01 從 0900 開，00:12 到我們這站：TDX 編在始發那天的清單裡，日期要加一天
        t = train(dep="00:12", arr="00:49")
        t["TrainInfo"]["StartingStationID"] = "0900"
        t["StopTimes"].insert(0, {"StationID": "0900", "DepartureTime": "23:01"})
        out, _ = process([t], now=datetime(2026, 10, 28, 23, 50, tzinfo=TW))
        self.assertEqual((out[0]["dep_date"], out[0]["arr_date"]), ("2026-10-29", "2026-10-29"))

    def test_overnight_origin_rules(self):
        first = lambda dep, **kw: dict({"StationID": "1000", "DepartureTime": dep}, **kw)
        cases = [
            ({"StartingStationID": "1000"}, [first("00:20")], "00:20", False),    # 自己就是始發站（跨夜加班車）
            ({}, [first("00:20", StopSequence=1)], "00:20", False),
            ({"StartingStationID": "0900"}, [first("00:12", StopSequence=1)], "00:12", True),  # 站序重編過，不能當始發站
            ({}, [first("00:12", StopSequence=9)], "00:12", True),
            ({}, [first("00:12")], "00:12", True),
            ({}, [first("04:05")], "04:05", False),
            ({"StartingStationID": "0900"}, [{"StationID": "0900", "DepartureTime": "22:00"}], "04:40", True),
            ({"StartingStationID": "0900"}, [{"StationID": "0900", "DepartureTime": "00:20"}], "01:30", False),
        ]
        for info, stops, dep, expected in cases:
            self.assertEqual(index.is_next_day(info, stops, dep), expected, (info, stops, dep))

    def test_yesterday_morning_train_stays_yesterday(self):
        # 凌晨會一起讀昨天的清單：昨天 07:33 的車不能變成今天 07:33
        out, _ = process([train(dep="07:33", arr="08:10")], now=datetime(2026, 10, 29, 0, 40, tzinfo=TW))
        self.assertEqual(out[0]["dep_date"], "2026-10-28")

    def test_suspended_count_ignores_yesterday(self):
        now = datetime(2026, 10, 29, 0, 40, tzinfo=TW)
        _, n = process([train(no="1", dep="15:00", arr="15:40", flag=1), train(no="2", dep="00:50", arr="01:20", flag=1)], now=now)
        self.assertEqual(n, 1)

    def test_bad_delay_value_is_zero(self):
        for bad in (None, "", "abc"):
            self.assertEqual(process([train()], {"123": bad})[0][0]["delay"], 0)

    def test_train_types(self):
        cases = {"區間快": "區間快", "區間車": "區間車", "普悠瑪": "普悠瑪", "自強3000": "自強3000",
                 "自強": "自強號", "太魯閣": "太魯閣", "莒光": "莒光號", "自強(太魯閣)": "太魯閣",
                 "自強(DMU2800、2900、3000型柴聯及 EMU型電車自強號)": "自強號", "新自強(EMU3000)": "自強3000"}
        for raw, shown in cases.items():
            out, _ = process([train(type_zh=raw)])
            self.assertEqual(out[0]["type"], shown, raw)

    def test_fast_local_is_not_plain_local(self):
        self.assertEqual(process([train(type_zh="區間快")])[0][0]["type"], "區間快")


class RouteKeyTests(unittest.TestCase):
    def test_route_key_distinguishes_inputs(self):
        k = index.route_key("1000", "1210", "2026-10-28")
        self.assertNotEqual(k, index.route_key("1210", "1000", "2026-10-28"))
        self.assertNotEqual(k, index.route_key("1000", "1210", "2026-10-29"))


class EmptyRouteCacheTests(unittest.TestCase):
    """TDX 回空的時刻表不能快取 2 小時（彰化→板橋顯示「沒有直達車」）。"""

    def setUp(self):
        self.saved = []
        self._orig = (index.tdx_get, index.redis_set)
        index.redis_set = lambda k, v, ex: self.saved.append((k, v, ex))

    def tearDown(self):
        index.tdx_get, index.redis_set = self._orig

    def fake_tdx(self, body):
        calls = []
        def get(url, headers):
            calls.append(url)
            return types.SimpleNamespace(status_code=200, headers={}, json=lambda: body)
        index.tdx_get = get
        return calls

    def get(self, cached):
        ctx = types.SimpleNamespace(get_header_info=lambda res: "API", general_fallback=lambda *a: ([], None))
        return index.handler.get_route_timetable(ctx, "3360", "1020", "2026-11-23", cached, lambda: {})

    def test_empty_response_cached_short(self):
        self.fake_tdx({"TrainTimetables": []})
        raw, _ = self.get(None)
        self.assertEqual(raw, [])
        self.assertEqual(self.saved[0][2], index.EMPTY_ROUTE_CACHE_TTL)

    def test_missing_key_or_null_is_empty(self):
        self.fake_tdx({"TrainTimetables": None})
        raw, _ = self.get(None)
        self.assertEqual(raw, [])

    def test_normal_response_cached_long(self):
        self.fake_tdx({"TrainTimetables": [train()]})
        raw, _ = self.get(None)
        self.assertEqual(len(raw), 1)
        self.assertEqual(self.saved[0][2], index.ROUTE_CACHE_TTL)

    def test_old_empty_list_cache_is_ignored(self):
        calls = self.fake_tdx({"TrainTimetables": [train()]})
        raw, src = self.get(b"[]")
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(raw), 1)

    def test_new_empty_marker_is_used(self):
        calls = self.fake_tdx({"TrainTimetables": [train()]})
        raw, src = self.get(b'{"empty": true}')
        self.assertEqual((raw, src, calls), ([], "Redis", []))

    def test_cached_trains_used(self):
        calls = self.fake_tdx({})
        raw, src = self.get(index.json.dumps([train()]).encode())
        self.assertEqual((len(raw), src, calls), (1, "Redis", []))


class GeneralFallbackTests(unittest.TestCase):
    """TDX 每日時刻表空掉時改用定期時刻表。"""

    def gen(self, no, stops, days=None):
        item = {"TrainInfo": {"TrainNo": no, "TrainTypeName": {"Zh_tw": "自強(推拉式自強號)"}},
                "StopTimes": [{"StationID": sid, "ArrivalTime": a, "DepartureTime": d} for sid, a, d in stops]}
        if days is not None:
            item["ServiceDay"] = days
        return item

    def test_direction_weekday_and_format(self):
        everyday = {d: 1 for d in index.WEEKDAYS}
        no_monday = dict(everyday, Monday=0)
        raw = [
            self.gen("101", [("4400", "", "08:00"), ("3360", "10:00", "10:02"), ("1020", "12:00", "12:01"), ("1000", "12:10", "")], everyday),
            self.gen("102", [("1000", "", "09:00"), ("1020", "09:08", "09:09"), ("3360", "11:00", "11:02")], everyday),  # 反方向
            self.gen("103", [("3360", "", "13:00"), ("1020", "15:00", "15:01")], no_monday),  # 週一停開
            self.gen("104", [("3360", "", "14:00"), ("1020", "16:00", "")]),  # 沒有 ServiceDay 當成每天
        ]
        packed = index.compact_general(raw)
        out = index.general_route(packed, "3360", "1020", "2026-11-23")  # 週一
        self.assertEqual([t["TrainInfo"]["TrainNo"] for t in out], ["101", "104"])
        self.assertEqual(out[0]["StopTimes"][0]["DepartureTime"], "10:02")
        self.assertEqual(out[0]["StopTimes"][1]["ArrivalTime"], "12:00")
        # 起站是始發站時沒有 ArrivalTime 也要有出發時間
        self.assertEqual(out[1]["StopTimes"][0]["DepartureTime"], "14:00")
        procd, _ = (lambda c: (index.handler.process_daily_list(c, out, "2026-11-23", "3360", "1020", {}, NOW), 0))(types.SimpleNamespace())
        self.assertEqual(len(procd), 2)

    def test_empty_daily_uses_general(self):
        saved = []
        orig = (index.tdx_get, index.redis_set)
        everyday = {d: 1 for d in index.WEEKDAYS}
        general = {"TrainTimetables": [self.gen("101", [("3360", "", "10:02"), ("1020", "12:00", "")], everyday)]}
        def get(url, headers):
            body = general if "GeneralTrainTimetable" in url else {"TrainTimetables": []}  # 起訖站和當天全部都空
            return types.SimpleNamespace(status_code=200, headers={}, json=lambda: body)
        index.tdx_get = get
        index.redis_set = lambda k, v, ex: saved.append((k, ex))
        try:
            ctx = types.SimpleNamespace(get_header_info=lambda r: "API")
            ctx.packed_timetable = lambda *a: index.handler.packed_timetable(ctx, *a)
            ctx.general_fallback = lambda *a: index.handler.general_fallback(ctx, *a)
            raw, src = index.handler.get_route_timetable(ctx, "3360", "1020", "2026-11-23", None, lambda: {})
            self.assertEqual((len(raw), src, ctx.used_general), (1, "General", True))
            self.assertIn((index.route_key("3360", "1020", "2026-11-23"), index.GENERAL_ROUTE_TTL), saved)
            # 當天全部班次也是空的：記 5 分鐘，下一條路線不用再打一次
            self.assertIn((index.DAY_ALL_KEY + "2026-11-23", index.EMPTY_PACKED_TTL), saved)
            # 快取讀回來也要標記是定期時刻表
            ctx2 = types.SimpleNamespace()
            raw2, src2 = index.handler.get_route_timetable(ctx2, "3360", "1020", "2026-11-23", index.json.dumps({"general": raw}).encode(), lambda: {})
            self.assertEqual((len(raw2), src2, ctx2.used_general), (1, "Redis/General", True))
        finally:
            index.tdx_get, index.redis_set = orig


class PackedEmptyCacheTests(unittest.TestCase):
    def test_empty_mark_skips_tdx(self):
        orig = (index.tdx_get, index.redis_client)
        index.tdx_get = lambda *a: self.fail("不該打 TDX")
        index.redis_client = types.SimpleNamespace(get=lambda k: index.EMPTY_MARK.encode())
        try:
            self.assertIsNone(index.handler.packed_timetable(types.SimpleNamespace(), "k", "u", 1, lambda: {}))
        finally:
            index.tdx_get, index.redis_client = orig

    def test_429_not_marked_empty(self):
        saved = []
        orig = (index.tdx_get, index.redis_set)
        index.tdx_get = lambda *a: types.SimpleNamespace(status_code=429, headers={})
        index.redis_set = lambda k, v, ex: saved.append(k)
        try:
            self.assertIsNone(index.handler.packed_timetable(types.SimpleNamespace(), "k", "u", 1, lambda: {}))
            self.assertEqual(saved, [])
        finally:
            index.tdx_get, index.redis_set = orig

    def test_route_key_not_shared_with_old_version(self):
        # 正式站舊版讀 v3_route_*，讀到 {"general": …} 會 500；新版不能寫到同一個 key
        self.assertFalse(index.route_key("1000", "3300", "2026-11-23").startswith("v3_route_"))


class DelayCacheTests(unittest.TestCase):
    def test_cached_delays_used_without_tdx(self):
        orig = index.tdx_get
        index.tdx_get = lambda *a: self.fail("不該打 TDX")
        try:
            d, src = index.handler.get_delays(types.SimpleNamespace(), b'{"123": 5}', lambda: {})
            self.assertEqual((d, src), ({"123": 5}, "Redis"))
        finally:
            index.tdx_get = orig


class DayAllFallbackTests(unittest.TestCase):
    def test_empty_od_uses_full_day_list_first(self):
        saved, calls = [], []
        orig = (index.tdx_get, index.redis_set)
        day = {"TrainTimetables": [
            {"TrainInfo": {"TrainNo": "111", "TrainTypeName": {"Zh_tw": "自強"}, "SuspendedFlag": 0},
             "StopTimes": [{"StationID": "3360", "DepartureTime": "10:02"}, {"StationID": "1020", "ArrivalTime": "12:00"}]},
            {"TrainInfo": {"TrainNo": "222", "TrainTypeName": {"Zh_tw": "自強"}, "SuspendedFlag": 1},
             "StopTimes": [{"StationID": "3360", "DepartureTime": "11:02"}, {"StationID": "1020", "ArrivalTime": "13:00"}]},
        ]}
        def get(url, headers):
            calls.append(url)
            body = day if "/TrainDate/" in url else {"TrainTimetables": []}
            return types.SimpleNamespace(status_code=200, headers={}, json=lambda: body)
        index.tdx_get = get
        index.redis_set = lambda k, v, ex: saved.append((k, ex))
        try:
            ctx = types.SimpleNamespace(get_header_info=lambda r: "API")
            ctx.packed_timetable = lambda *a: index.handler.packed_timetable(ctx, *a)
            ctx.general_fallback = lambda *a: index.handler.general_fallback(ctx, *a)
            raw, src = index.handler.get_route_timetable(ctx, "3360", "1020", "2026-11-23", None, lambda: {})
            self.assertEqual(([t["TrainInfo"]["TrainNo"] for t in raw], src), (["111"], "API/Daily"))
            self.assertFalse(getattr(ctx, "used_general", False))
            self.assertFalse(any("GeneralTrainTimetable" in u for u in calls))
            self.assertIn((index.route_key("3360", "1020", "2026-11-23"), index.ROUTE_CACHE_TTL), saved)
        finally:
            index.tdx_get, index.redis_set = orig


class NoDirectTrainTests(unittest.TestCase):
    """真的沒有直達車的兩站：看當天全部班次就知道，不能把 TDX 每分鐘 5 次的額度用光。"""
    DATE = "2026-11-24"

    def setUp(self):
        self._orig = (index.tdx_get, index.redis_set, index.redis_client)
        self.saved, self.calls = {}, []
        index.redis_set = lambda k, v, ex: self.saved.__setitem__(k, (v, ex))
        index.redis_client = types.SimpleNamespace(get=lambda k: self.saved[k][0].encode() if k in self.saved else None)

    def tearDown(self):
        index.tdx_get, index.redis_set, index.redis_client = self._orig

    def train(self, no, ids, flag=0):
        return {"TrainInfo": {"TrainNo": str(no), "TrainTypeName": {"Zh_tw": "區間"}, "SuspendedFlag": flag},
                "StopTimes": [{"StationID": s, "ArrivalTime": f"{8 + i:02d}:00", "DepartureTime": f"{8 + i:02d}:01"} for i, s in enumerate(ids)]}

    def ask(self, day, start="7331", end="3300"):
        self.calls = []
        general = [self.train(9, ["7331", "3300"])]  # 定期時刻表有這班，但今天沒開
        def get(url, headers):
            self.calls.append(next(n for n in ("TrainDate", "General", "/v2/", "/OD/") if n in url))
            body = {"TrainDate": {"TrainTimetables": day}, "General": {"TrainTimetables": general}, "/v2/": [], "/OD/": {"TrainTimetables": []}}[self.calls[-1]]
            return types.SimpleNamespace(status_code=200, headers={}, json=lambda: body)
        index.tdx_get = get
        ctx = types.SimpleNamespace(get_header_info=lambda r: "API", no_data=False)
        ctx.packed_timetable = lambda *a: index.handler.packed_timetable(ctx, *a)
        ctx.general_fallback = lambda *a: index.handler.general_fallback(ctx, *a)
        key = index.route_key(start, end, self.DATE)
        cached = self.saved[key][0].encode() if key in self.saved else None
        raw, _ = index.handler.get_route_timetable(ctx, start, end, self.DATE, cached, lambda: {})
        return [t["TrainInfo"]["TrainNo"] for t in raw], ctx.no_data

    def full_day(self, *extra):
        return [self.train(1000 + i, ["1000", "1080", "3300"]) for i in range(index.DAY_ALL_MIN)] + list(extra)

    def test_full_day_list_settles_it(self):
        day = self.full_day()
        self.assertEqual(self.ask(day), ([], False))
        self.assertEqual(self.calls, ["/OD/", "/v2/", "TrainDate"])  # 不問定期時刻表
        self.assertEqual(self.ask(day), ([], False))
        self.assertEqual(self.calls, [])                             # 記住了
        self.assertEqual(self.ask(day, "3300", "1000"), ([], False))
        self.assertEqual(self.calls, ["/OD/"])                       # 別的路線（反方向）直接看手上那份
        self.assertEqual(self.saved[index.route_key("3300", "1000", self.DATE)][1], index.NO_TRAIN_TTL)

    def test_short_day_list_is_not_trusted(self):
        self.assertEqual(self.ask([self.train(1, ["1000", "1080"])]), (["9"], False))  # 照舊往下找定期時刻表
        self.assertEqual(self.ask([self.train(1, ["1000", "1080"])], "7331", "1000"), ([], True))
        self.assertEqual(self.saved[index.route_key("7331", "1000", self.DATE)][1], index.EMPTY_ROUTE_CACHE_TTL)

    def test_suspended_train_still_counts_as_a_route(self):
        packed = index.compact_general(self.full_day(self.train(1, ["7331", "3300"], flag=1)))
        self.assertFalse(index.no_direct_train(packed, "7331", "3300"))
        self.assertTrue(index.no_direct_train(packed, "3300", "7331"))

    def test_loop_train_passing_a_station_twice(self):
        packed = index.compact_general(self.full_day(self.train(1, ["1000", "7331", "4400", "1000"])))
        self.assertFalse(index.no_direct_train(packed, "4400", "1000"))
        self.assertFalse(index.no_direct_train(packed, "1000", "1000"))

    def test_nothing_or_garbage_settles_nothing(self):
        for bad in (None, index.EMPTY_MARK, "", "eJw="):
            self.assertFalse(index.no_direct_train(bad, "7331", "3300"))


class V2FallbackTests(unittest.TestCase):
    def v2_item(self, no, dep, arr, flag=0, start="3360", end="1020"):
        return {"TrainDate": "2026-11-24",
                "DailyTrainInfo": {"TrainNo": no, "TrainTypeName": {"Zh_tw": "自強(推拉式自強號且無自行車車廂)"}, "SuspendedFlag": flag},
                "OriginStopTime": {"StationID": start, "DepartureTime": dep, "SuspendedFlag": 0},
                "DestinationStopTime": {"StationID": end, "ArrivalTime": arr, "SuspendedFlag": 0}}

    def test_convert_and_process(self):
        items = [self.v2_item("111", "10:02", "12:00"), self.v2_item("222", "11:02", "13:00", flag=1),
                 self.v2_item("333", "12:00", "14:00", start="1000")]  # 起站不對的不要
        out = index.v2_od_to_v3(items, "3360", "1020")
        self.assertEqual([t["TrainInfo"]["TrainNo"] for t in out], ["111", "222"])
        ctx = types.SimpleNamespace()
        procd = index.handler.process_daily_list(ctx, out, "2026-11-24", "3360", "1020", {}, NOW)
        self.assertEqual([(p["no"], p["type"], p["sch_dep"], p["sch_arr"]) for p in procd], [("111", "自強號", "10:02", "12:00")])
        self.assertEqual(ctx.suspended_count, 1)

    def test_garbage_is_empty(self):
        for bad in (None, {}, {"TrainTimetables": []}, [None, 1, {}]):
            self.assertEqual(index.v2_od_to_v3(bad, "3360", "1020"), [])

    def test_empty_v3_uses_v2_before_day_list_and_general(self):
        saved, calls = [], []
        orig = (index.tdx_get, index.redis_set)
        def get(url, headers):
            calls.append(url)
            body = [self.v2_item("111", "10:02", "12:00")] if "/v2/" in url else {"TrainTimetables": []}
            return types.SimpleNamespace(status_code=200, headers={}, json=lambda: body)
        index.tdx_get = get
        index.redis_set = lambda k, v, ex: saved.append((k, ex))
        try:
            ctx = types.SimpleNamespace(get_header_info=lambda r: "API", general_fallback=lambda *a: self.fail("v2 有資料不該再往下找"))
            raw, src = index.handler.get_route_timetable(ctx, "3360", "1020", "2026-11-24", None, lambda: {})
            self.assertEqual(([t["TrainInfo"]["TrainNo"] for t in raw], src), (["111"], "API/v2"))
            self.assertEqual(len(calls), 2)
            self.assertIn("/v2/Rail/TRA/DailyTimetable/OD/3360/to/1020/2026-11-24", calls[1])
            self.assertEqual(saved, [(index.route_key("3360", "1020", "2026-11-24"), index.ROUTE_CACHE_TTL)])
        finally:
            index.tdx_get, index.redis_set = orig

    def test_v2_error_falls_through(self):
        orig = index.tdx_get
        index.tdx_get = lambda url, h: types.SimpleNamespace(status_code=500, headers={})
        try:
            self.assertEqual(index.fetch_v2_od("3360", "1020", "2026-11-24", lambda: {}), [])
        finally:
            index.tdx_get = orig


class TdxTokenTests(unittest.TestCase):
    """存著的 token 提早失效（TDX 回 401）要自己換新的，不能等它過期。"""

    def setUp(self):
        self._orig = (index.HTTP, index.redis_set)
        index.redis_set = lambda *a: None
        self.used = []
        def get(url, headers, timeout):
            self.used.append(headers["authorization"])
            return types.SimpleNamespace(status_code=200 if headers["authorization"] == "Bearer new" else 401)
        post = lambda *a, **k: types.SimpleNamespace(status_code=200, json=lambda: {"access_token": "new", "expires_in": 86400})
        index.HTTP = types.SimpleNamespace(get=get, post=post)

    def tearDown(self):
        index.HTTP, index.redis_set = self._orig

    def test_401_gets_new_token_and_later_calls_reuse_it(self):
        get_headers = index.header_source(b"old")
        self.assertEqual(index.tdx_get("u1", get_headers()).status_code, 200)
        self.assertEqual(index.tdx_get("u2", get_headers()).status_code, 200)
        self.assertEqual(self.used, ["Bearer old", "Bearer new", "Bearer new"])


class AlertTimeoutTests(unittest.TestCase):
    def test_slow_alert_does_not_try_second_url(self):
        calls, saved = [], []
        orig = (index.tdx_get, index.redis_set)
        def get(url, headers, timeout=None):
            calls.append(timeout)
            raise index.requests.Timeout("慢")
        index.tdx_get, index.redis_set = get, lambda k, v, ex: saved.append((v, ex))
        try:
            ctx = types.SimpleNamespace(fetch_alert_raw=lambda h: index.handler.fetch_alert_raw(None, h))
            self.assertEqual(index.handler.get_alerts(ctx, None, dict, NOW), [])
            self.assertEqual(calls, [index.ALERT_TIMEOUT])
            self.assertEqual(len(saved), 1)
            # 記住這次失敗：5 分鐘內不再問 TDX
            soon = NOW + timedelta(seconds=index.ALERT_FAIL_TTL - 1)
            self.assertEqual(index.handler.get_alerts(ctx, saved[0][0], dict, soon), [])
            self.assertEqual(len(calls), 1)
        finally:
            index.tdx_get, index.redis_set = orig


class AlertCacheTests(unittest.TestCase):
    """公告抓失敗一次，正在進行的公告不能就這樣消失。"""

    def setUp(self):
        self._orig = index.redis_set
        self.cache, self.calls = None, 0
        index.redis_set = lambda k, v, ex: setattr(self, 'cache', v)

    def tearDown(self):
        index.redis_set = self._orig

    def ask(self, minute, reply):
        def fetch(get_headers):
            self.calls += 1
            if reply is None:
                raise Exception("Alert Error: HTTP 500")
            return {"Alerts": [{"Title": t, "Status": 2} for t in reply]}, "v3"
        out = index.handler.get_alerts(types.SimpleNamespace(fetch_alert_raw=fetch), self.cache, dict, NOW + timedelta(minutes=minute))
        return [a["title"] for a in out]

    def test_failure_keeps_ongoing_alert(self):
        self.assertEqual(self.ask(0, ["號誌故障"]), ["號誌故障"])
        self.assertEqual(self.ask(5, []), ["號誌故障"])       # 10 分鐘內用快取
        self.assertEqual(self.ask(11, None), ["號誌故障"])    # 抓失敗：沿用
        self.assertEqual(self.ask(13, []), ["號誌故障"])      # 失敗後 5 分鐘內不再問
        self.assertEqual(self.calls, 2)
        self.assertEqual(self.ask(17, []), [])                # 抓到了，已經解除
        self.assertEqual(self.ask(28, None), [])              # 解除的不會再跑出來

    def test_old_alert_dropped_when_tdx_stays_down(self):
        self.ask(0, ["號誌故障"])
        self.assertEqual(self.ask(59, None), ["號誌故障"])
        self.assertEqual(self.ask(65, None), [])

    def test_unreadable_cache_is_ignored(self):
        for bad in (b"[]", b"oops", b'{"got": 1}', None):
            self.cache = bad
            self.assertEqual(self.ask(0, ["停駛"]), ["停駛"])


class RedisTests(unittest.TestCase):
    def setUp(self):
        self._orig = (index.redis_client, index.time, index.redis_pause_until)

    def tearDown(self):
        index.redis_client, index.time, index.redis_pause_until = self._orig

    def test_rate_limit_key_changes_every_window(self):
        keys = []
        pipe = types.SimpleNamespace(mget=lambda k: None, incr=keys.append, expire=lambda *a: None, execute=lambda: ([None], 1, True))
        index.redis_client = types.SimpleNamespace(pipeline=lambda transaction: pipe)
        for t in (600, 659, 660):
            index.time = types.SimpleNamespace(time=lambda: t)
            index.redis_mget_and_count(["a"], "rl:query:ip", 60)
        self.assertEqual(keys, ["rl:query:ip:10", "rl:query:ip:10", "rl:query:ip:11"])

    def test_skips_redis_for_a_while_after_failure(self):
        calls = []
        def broken(*a, **k):
            calls.append(1)
            raise index.redis.exceptions.TimeoutError("沒反應")
        index.redis_client = types.SimpleNamespace(pipeline=broken, set=broken, get=broken)
        self.assertEqual(index.redis_mget_and_count(["a"], "c", 60), ({}, 0))
        index.redis_set("k", "v", 1)
        self.assertEqual(len(calls), 1)

    def test_connection_has_timeouts(self):
        kw = index.make_redis("redis://localhost").connection_pool.connection_kwargs
        self.assertEqual((kw["socket_timeout"], kw["socket_connect_timeout"]), (index.REDIS_TIMEOUT, index.REDIS_TIMEOUT))


class QueryTests(unittest.TestCase):
    """整個 do_GET 跑一次，TDX 換成假的。"""

    def query(self, now, next_day=0, lists=None, delays=None, od_status=200):
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz)
        def get(url, headers, timeout=None):
            if "/Alert" in url: body = {"Alerts": []}
            elif "/LiveTrainDelay" in url: body = [{"TrainNo": n, "DelayTime": d} for n, d in (delays or {}).items()]
            else: return types.SimpleNamespace(status_code=od_status, headers={}, json=lambda: {"TrainTimetables": (lists or {}).get(url[-10:], [train(no="0", dep="23:59", arr="23:59")])})
            return types.SimpleNamespace(status_code=200, headers={}, json=lambda: body)
        orig = (index.datetime, index.tdx_get, index.fetch_token, index.redis_client, index.CLIENT_ID, index.CLIENT_SECRET)
        index.datetime, index.tdx_get, index.fetch_token, index.redis_client, index.CLIENT_ID, index.CLIENT_SECRET = Clock, get, lambda: "t", None, "x", "x"
        try:
            h = index.handler.__new__(index.handler)
            h.path, h.headers, h.wfile, h.client_address = f"/api/index?start=%E8%87%BA%E5%8C%97&end=%E4%B8%AD%E5%A3%A2&next_day={next_day}", {}, io.BytesIO(), ("ip", 0)
            h.send_response = lambda code: setattr(h, "code", code)
            h.send_header = lambda *a: None
            h.end_headers = lambda: None
            h.do_GET()
            return h.code, json.loads(h.wfile.getvalue())
        finally:
            index.datetime, index.tdx_get, index.fetch_token, index.redis_client, index.CLIENT_ID, index.CLIENT_SECRET = orig

    def od(self, no, dep, arr):
        t = train(no=no, dep=dep, arr=arr)
        t["StopTimes"][0]["StationID"], t["StopTimes"][1]["StationID"] = index.STATION_MAP["臺北"], index.STATION_MAP["中壢"]
        return t

    def test_around_midnight(self):
        lists = {"2026-10-28": [self.od("7", "07:33", "08:10"), self.od("9", "00:12", "00:49")],
                 "2026-10-29": [self.od("9", "00:12", "00:49"), self.od("5", "05:40", "06:20")]}
        _, before = self.query(datetime(2026, 10, 28, 23, 50, tzinfo=TW), lists=lists)
        self.assertEqual([(t["no"], t["dep_date"]) for t in before["trains"]], [("7", "2026-10-28"), ("9", "2026-10-29")])
        _, after = self.query(datetime(2026, 10, 29, 0, 5, tzinfo=TW), lists=lists)
        self.assertEqual([(t["no"], t["dep_date"]) for t in after["trains"]], [("9", "2026-10-29"), ("5", "2026-10-29")])

    def test_next_day_keeps_delays_but_not_for_tomorrow(self):
        lists = {"2026-10-28": [self.od("5", "23:30", "23:59")], "2026-10-29": [self.od("5", "05:00", "05:40")]}
        _, r = self.query(datetime(2026, 10, 28, 23, 20, tzinfo=TW), next_day=1, lists=lists, delays={"5": 12})
        self.assertEqual([(t["act_dep"], t["delay"]) for t in r["trains"]], [("23:42", 12), ("05:00", 0)])

    def test_error_body_is_one_json(self):
        self.assertEqual(self.query(NOW, od_status=500), (500, {"error": "Timetable Error: 500"}))


if __name__ == '__main__':
    unittest.main()
