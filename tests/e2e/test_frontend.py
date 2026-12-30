"""前端的瀏覽器測試：真的 api/index.py ＋ public/，只有 TDX 和時間是假的。

本機：pip install -r requirements.txt playwright && playwright install chromium
執行：python -m unittest discover -s tests/e2e -v
"""
import json
import mimetypes
import os
import sys
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PUBLIC = os.path.join(REPO, 'public')
sys.path.insert(0, os.path.join(REPO, 'api'))
os.environ.update(TDX_ID='test', TDX_SECRET='test')

import index  # noqa: E402

TW = timezone(timedelta(hours=8))
TPE, TYN = '1000', '1080'       # 臺北、桃園


# ---------- 假的 TDX、時間、伺服器 ----------
class World:
    """每個測試開始前重設；測試中直接改這裡的值，伺服器馬上照著回。"""
    def __init__(self, now='2026-12-24T18:00'):
        self.offset = datetime.fromisoformat(now).replace(tzinfo=TW).timestamp() - time.time()
        self.delays = {}            # 車次 → 誤點分鐘
        self.delay_status = 200
        self.alerts = []
        # (車次, 發車, 抵達)：05:10 到 23:40 每 20 分鐘一班，再加兩班午夜後才到臺北的
        self.trains = [(str(1000 + i), hm(310 + i * 20), hm(350 + i * 20)) for i in range(56)] + [('5001', '00:12', '00:50'), ('5003', '00:27', '01:05')]
        self.day_list = 404         # 當天全部班次：404，或 200（900 班，都不經過要查的站）
        self.api = 'ok'             # ok / hang（不回應）/ down（連不上）
        self.api_delay = 0
        self.page_status = 200      # 網頁本身
        self.page_delay = 0
        self.requests = 0


world = World.__new__(World)


def hm(m):
    return f'{m // 60 % 24:02d}:{m % 60:02d}'


class FakeDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime.now(tz) + timedelta(seconds=world.offset)


class FakeResponse:
    def __init__(self, status, data):
        self.status_code, self.data, self.headers, self.text = status, data, {}, ''

    def json(self):
        return self.data


class FakeTDX:
    def post(self, *a, **kw):
        return FakeResponse(200, {'access_token': 'x', 'expires_in': 86400})

    def get(self, url, **kw):
        if 'LiveTrainDelay' in url:
            return FakeResponse(world.delay_status, {'LiveTrainDelay': [{'TrainNo': k, 'DelayTime': v} for k, v in world.delays.items()]})
        if url.endswith('/Alert'):
            return FakeResponse(200, {'Alerts': world.alerts})
        if '/DailyTrainTimetable/OD/' in url:
            start, _, end, _ = url.split('/OD/')[1].split('/')
            return FakeResponse(200, {'TrainTimetables': [{
                'TrainInfo': {'TrainNo': no, 'TrainTypeName': {'Zh_tw': '區間車'}, 'SuspendedFlag': 0},
                'StopTimes': [{'StationID': start, 'DepartureTime': dep}, {'StationID': end, 'ArrivalTime': arr}],
            } for no, dep, arr in world.trains]})
        if '/TrainDate/' in url and world.day_list == 200:
            stop = {'StationID': '4400', 'ArrivalTime': '08:00', 'DepartureTime': '08:01'}
            return FakeResponse(200, {'TrainTimetables': [{'TrainInfo': {'TrainNo': str(i)}, 'StopTimes': [stop]} for i in range(900)]})
        return FakeResponse(404, {})


class App(index.handler):
    def log_message(self, *a):
        pass

    def send_header(self, key, value):
        # 瀏覽器快取用真的時間算，跟測試裡調快的時鐘對不起來
        super().send_header(key, 'no-store' if key.lower() == 'cache-control' else value)

    def do_GET(self):
        if self.path.startswith('/api/'):
            world.requests += 1
            time.sleep(world.api_delay)
            if world.api == 'hang':
                time.sleep(60)
            if world.api != 'ok':
                self.close_connection = True
                return self.connection.close()
            return super().do_GET()
        path = urlparse(self.path).path
        if path == '/':
            path = '/index.html'
            time.sleep(world.page_delay)
            if world.page_status != 200:
                self.send_response(world.page_status)
                self.end_headers()
                return self.wfile.write(b'error page')
        with open(os.path.join(PUBLIC, path.lstrip('/')), 'rb') as f:
            body = f.read()
        self.send_response(200)
        self.send_header('Content-Type', mimetypes.guess_type(path)[0] or 'application/octet-stream')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, *a):
        pass


def setUpModule():
    global server, playwright, browser, base
    index.datetime, index.HTTP, index.redis_client = FakeDatetime, FakeTDX(), None
    server = Server(('127.0.0.1', 0), App)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f'http://127.0.0.1:{server.server_port}/'
    playwright = sync_playwright().start()
    browser = playwright.chromium.launch(channel=os.environ.get('E2E_CHANNEL'))


def tearDownModule():
    browser.close()
    playwright.stop()
    server.shutdown()
    server.server_close()


# ---------- 操作網頁 ----------
class PageTest(unittest.TestCase):
    def open(self, now='2026-12-24T18:00', coach=False, clock=True, storage=None, script=None, block=None, **context):
        world.__init__(now)
        self.context = browser.new_context(viewport={'width': 390, 'height': 780}, has_touch=True, locale='zh-TW',
                                           **{'timezone_id': 'Asia/Taipei', 'service_workers': 'block', **context})
        self.addCleanup(self.context.close)
        self.context.set_default_timeout(8000)
        saved = dict(storage or {}, **({} if coach else {'tl_coach_list_v1': '1'}))
        if script:
            self.context.add_init_script(script)
        else:
            self.context.add_init_script(f'for (const [k, v] of Object.entries({json.dumps(saved)})) if (!localStorage.getItem(k)) localStorage.setItem(k, v);')
        if block:
            self.context.route(block, lambda r: r.abort())
        self.page = self.context.new_page()
        if clock:
            self.page.clock.install(time=datetime.fromisoformat(now).replace(tzinfo=TW))
        self.page.goto(base)
        return self.page

    def js(self, code):
        return self.page.evaluate(code)

    def pass_time(self, seconds):
        """讓網頁的時間往前走，中間的計時器都會跑到。"""
        world.offset += seconds
        self.page.clock.run_for(seconds * 1000)
        self.idle()

    def idle(self):
        self.page.wait_for_function('() => !isFetching')

    def route(self, start='臺北', end='桃園'):
        self.js(f"loadRoute('{start}', '{end}')")
        self.idle()

    def home(self):
        self.js('leaveTimetable()')
        self.page.wait_for_function('() => isHome()')

    def text(self, selector):
        return ' '.join(self.page.locator(selector).inner_text().split())

    def rows(self, cls=''):
        return self.page.locator(f'#cardList .row{cls}').count()

    def notes(self):
        """每一班右邊寫的字：（狀況, 坐多久）"""
        return [tuple(' '.join(x.split()) for x in r) for r in self.js(
            "[...document.querySelectorAll('#cardList .row')].map(r => ['.r-side', '.r-ride'].map(q => r.querySelector(q).innerText))")]


class SearchTests(PageTest):
    def test_pick_stations_and_search(self):
        p = self.open()
        for button, region, station in (('#startPick', '臺北市', '臺北'), ('#endPick', '桃園市', '桃園')):
            p.click(button)
            p.click(f'#pickerRegions button:text-is("{region}")')
            p.click(f'#pickerStations button:has(span:text-is("{station}"))')
            p.wait_for_function("() => aboutModal.style.display === 'none'")
        self.assertEqual(self.text('#btnAction'), '查詢')
        p.click('#btnAction')
        p.wait_for_selector('.row')
        self.assertTrue(p.locator('#btnAction').is_disabled())      # 冷卻 30 秒
        self.pass_time(31)
        p.click('#btnAction')
        self.assertEqual(self.text('#statusMsg'), '已是最新資料')
        self.assertEqual(world.requests, 1)
        self.pass_time(61)
        p.click('#btnAction')
        self.idle()
        self.assertEqual(world.requests, 2)

    def test_change_route_during_first_search(self):
        p = self.open()
        world.api_delay = 0.5
        self.js("loadRoute('臺北', '桃園')")
        self.js('swapStations()')
        p.wait_for_timeout(900)
        self.assertEqual(self.rows(), 0)                            # 舊路線的結果不能畫上來
        self.assertEqual(self.text('#btnAction'), '查詢')

    def test_change_route_during_update(self):
        p = self.open()
        self.route()
        self.pass_time(95)
        world.api_delay = 0.5
        p.click('#btnAction')
        p.click('.swap')
        p.wait_for_timeout(900)
        self.assertEqual(self.text('#statusMsg'), '已換站，按查詢看新的班次')
        self.assertEqual(self.js('cardList.style.opacity'), '0.4')

    def test_swap_twice_restores_list(self):
        self.open()
        self.route()
        self.pass_time(65)
        self.js('swapStations(); swapStations()')
        self.assertEqual(self.js('cardList.style.opacity'), '1')
        self.assertEqual(self.text('#btnAction'), '更新')

    def test_fourth_search_in_a_minute_says_why(self):
        self.open()
        for end in ('桃園', '新竹', '中壢'):
            self.route(end=end)
            self.home()
        self.route(end='板橋')
        self.assertIn('查詢太頻繁', self.text('#cardList'))
        self.assertIn('查詢次數已滿', self.text('#btnAction'))

    def test_no_direct_train_is_not_called_missing_data(self):
        self.open()
        world.trains, world.day_list = [], 200
        self.route()
        self.assertIn('這兩站之間沒有直達車', self.text('body'))
        self.open()
        world.trains = []                                           # 什麼都抓不到：不能說死
        self.route()
        self.assertIn('可能是資料暫缺', self.text('body'))

    def test_ride_time_and_first_to_arrive(self):
        p = self.open()
        world.trains = [('1', '17:55', '18:20'), ('2', '18:10', '19:05'), ('3', '18:20', '18:50'), ('4', '23:30', '01:30')]
        self.route()
        self.assertEqual(self.notes(), [('已發車', ''), ('', '坐 55 分'), ('最早到', '坐 30 分'), ('', '坐 2 小時')])
        world.delays = {'2': 4, '3': 25}                            # 3 變成 19:15 到，換 2 最早
        self.pass_time(125)
        p.click('#btnAction')
        self.idle()
        self.assertEqual(self.notes()[1:3], [('最早到 晚 4 分 原定 18:10', '坐 55 分'), ('晚 25 分 原定 18:20', '坐 30 分')])

    def test_last_train_is_not_compared(self):
        self.open()
        world.trains = [('1', '17:55', '18:20'), ('2', '18:10', '19:15')]
        self.route()
        self.assertEqual(self.notes(), [('已發車', ''), ('', '坐 1 小時 5 分')])

    def test_reminder_after_switching_back(self):
        self.open()
        for end in ('桃園', '新竹', '桃園'):
            self.route(end=end)
        self.pass_time(185)
        self.assertEqual(self.js('resumePill.style.display'), 'flex')


class DateTests(PageTest):
    def test_trains_after_midnight_are_listed(self):
        self.open('2026-12-24T23:50')
        self.route()
        self.assertEqual(self.rows(), 2)
        self.assertIn('明天', self.text('#cardList'))
        self.assertIn('00:12', self.text('#cardList'))

    def test_next_day_keeps_delays(self):
        p = self.open('2026-12-24T22:05')
        world.delays = {'1053': 25}                                 # 22:50 那班
        self.route()
        self.assertEqual(self.rows('.late'), 1)
        p.click('#btnLoadNext')
        self.idle()
        self.assertGreater(self.rows(), 50)
        self.assertEqual(self.rows('.late'), 1)                     # 同車次明天那班不能也變黃

    def test_next_day_button_when_today_is_over(self):
        self.open('2026-12-24T21:00')
        world.trains = [('1', '19:10', '19:50'), ('2', '20:10', '20:50')]
        self.route()
        self.assertIn('今天的班次都已經開走了', self.text('#cardList'))
        self.assertEqual(self.page.locator('#btnLoadNext').count(), 1)

    def test_delay_across_midnight_is_yellow(self):
        self.open('2026-12-24T23:46')
        world.trains, world.delays = [('8888', '23:45', '23:59')], {'8888': 20}
        self.route()
        self.assertIn('00:05', self.text('#cardList .row.late'))

    def test_list_from_yesterday_says_so(self):
        self.open()
        self.route()
        self.home()
        self.page.clock.fast_forward(14 * 3600 * 1000)
        self.context.set_offline(True)
        self.route()
        self.assertEqual(self.text('#statusMsg'), '離線中，顯示 12/24 18:00 的資料')
        self.assertIn('12/24 的班次都已經開走了', self.text('#cardList'))

    def test_phone_in_another_timezone(self):
        self.open('2026-12-24T23:10', timezone_id='Asia/Tokyo')
        self.route()
        self.assertEqual(self.page.locator('#btnLoadNext').count(), 1)


class FailureTests(PageTest):
    def test_saved_list_is_not_called_latest(self):
        self.open()
        self.route(end='新竹')
        self.home()
        self.pass_time(95)
        self.route()                                                # 剛查過的是別條路線
        self.pass_time(35)
        self.context.set_offline(True)
        self.route(end='新竹')
        self.page.click('#btnAction')
        self.idle()
        self.assertEqual(self.text('#statusMsg'), '離線中，顯示 18:00 的資料')
        self.context.set_offline(False)                             # 恢復連線會自己更新一次
        self.pass_time(2)
        self.assertEqual(self.text('#statusMsg'), '')
        self.assertIn('18:02 更新', self.text('#updateTime'))

    def test_offline_without_saved_list(self):
        self.open()
        self.context.set_offline(True)
        self.route()
        self.assertIn('目前沒有網路', self.text('#cardList'))
        self.context.set_offline(False)
        self.pass_time(2)
        self.assertGreater(self.rows(), 5)

    def test_going_home_cancels_everything(self):
        self.open()
        self.context.set_offline(True)
        self.route()
        self.context.set_offline(False)
        self.home()
        self.pass_time(5)
        self.assertTrue(self.js('isHome()'))
        self.assertEqual(world.requests, 0)

    def test_server_not_answering(self):
        self.open()
        self.route()
        self.pass_time(95)
        world.api = 'hang'
        self.page.click('#btnAction')
        self.page.clock.run_for(16000)
        self.page.wait_for_function("() => statusMsg.innerText.includes('連線失敗')")
        self.assertGreater(self.rows(), 5)
        world.api = 'ok'
        self.pass_time(6)                                           # 連不上時 5 秒後先試一次
        self.assertEqual(self.text('#statusMsg'), '')

    def test_retry_does_not_move_the_list(self):
        self.open()
        world.delay_status = 500
        self.route()
        self.assertIn('誤點資料暫缺', self.text('#updateTime'))
        self.pass_time(1)                                           # 等查完後自動捲到下一班的動作做完
        self.js("document.documentElement.style.scrollBehavior = 'auto'; document.querySelectorAll('.row')[12].scrollIntoView(); window.skeletons = 0;"
                "new MutationObserver(() => { if (cardList.querySelector('.skeleton-row')) skeletons++; }).observe(cardList, { childList: true })")
        top = "document.querySelectorAll('.row')[12].getBoundingClientRect().top"
        before, requests = self.js(top), world.requests
        self.pass_time(32)
        self.assertEqual(world.requests, requests + 1)
        self.assertEqual(self.js('skeletons'), 0)
        self.assertAlmostEqual(self.js(top), before, delta=5)

    def test_no_retry_in_background(self):
        self.open()
        world.delay_status = 500
        self.route()
        self.js("Object.defineProperty(document, 'hidden', { value: true, configurable: true }); document.dispatchEvent(new Event('visibilitychange'))")
        self.pass_time(600)
        self.assertEqual(world.requests, 1)

    def test_storage_full(self):
        self.open()
        self.js("""() => { let n = 1 << 20, i = 0; while (n >= 1) { try { localStorage.setItem('train_data_v2_舊' + i, JSON.stringify({ timestamp: i, payload: 'x'.repeat(Math.max(0, n - 40)) })); i++; } catch (e) { n = Math.floor(n / 2); } } }""")
        self.route()
        self.assertGreater(self.rows(), 5)

    def test_storage_blocked(self):
        self.open(script="Object.defineProperty(window, 'localStorage', { get() { throw new DOMException('denied', 'SecurityError'); } })")
        self.route()
        self.assertGreater(self.rows(), 5)

    def test_missing_file_asks_to_reload(self):
        self.open(block='**/stations.js')
        self.assertIn('網頁沒有載入完整', self.text('#homeFavs'))


class LayoutTests(PageTest):
    def test_long_alerts_do_not_cover_the_list(self):
        p = self.open()
        world.alerts = [{'Title': f'公告 {i}', 'Description': '部分列車延誤或停駛，請留意車站廣播。' * 12, 'Status': 2} for i in range(3)]
        self.route()
        self.js("document.documentElement.style.scrollBehavior = 'auto'; scrollTo(0, 2500)")
        p.wait_for_timeout(100)
        self.js('scrollTo(0, 1800)')
        p.wait_for_timeout(100)
        self.assertLess(self.js('stickyHeader.getBoundingClientRect().bottom / innerHeight'), 0.3)

    def test_rows_fit_on_small_phones(self):
        """最擠的情況：12 小時制、最早到又誤點、晚兩小時又隔天才到"""
        p = self.open(storage={'tl_pref_is_24h': 'false'})
        world.trains = [('1', '18:10', '19:30'), ('2', '18:20', '18:45'), ('3', '19:25', '22:50')]
        world.delays = {'2': 12, '3': 125}
        self.route()
        self.assertIn('最早到 晚 12 分 原定', self.notes()[1][0])
        for width in (320, 360, 390):
            p.set_viewport_size({'width': width, 'height': 700})
            rows = self.js("""() => [...document.querySelectorAll('#cardList .row')].map(r => {
                const box = q => { const t = document.createRange(); t.selectNodeContents(r.querySelector(q)); return t.getBoundingClientRect(); };
                const [type, side, time, ride, row] = [box('.r-meta'), box('.r-side'), box('.r-time'), box('.r-ride'), r.getBoundingClientRect()];
                return { height: row.height, top: side.width ? side.left - type.right : 99, bottom: ride.left - time.right, right: row.right - Math.max(side.right, ride.right) };
            })""")
            self.assertLess(max(r['height'] for r in rows) - min(r['height'] for r in rows), 0.5, width)
            self.assertGreater(min(r['top'] for r in rows), 3, width)           # 左右兩邊的字不能碰在一起
            self.assertGreater(min(r['bottom'] for r in rows), 3, width)
            self.assertGreater(min(r['right'] for r in rows), -1, width)        # 不能超出畫面

    def test_redraw_keeps_focus(self):
        self.open()
        self.route()
        self.js("document.querySelectorAll('.row')[3].focus()")
        link = self.js('document.activeElement.href')
        self.pass_time(120)                                         # 「快開了」會變「已發車」，列表一定重畫過
        self.assertEqual(self.js('document.activeElement.href'), link)


class SheetTests(PageTest):
    def test_two_pickers_in_a_row(self):
        p = self.open()
        p.click('#startPick')
        p.click('#pickerStations button >> nth=0')
        p.wait_for_function("() => !document.querySelector('.container').inert")
        p.click('#endPick')
        p.clock.run_for(800)
        self.assertEqual(self.js('aboutModal.style.display'), 'flex')

    def test_double_tap_on_close(self):
        p = self.open()
        self.route()
        p.click('button[aria-label="選單"]')
        self.js("() => { const b = document.querySelector('.menu-close button'); b.click(); b.click(); }")
        p.wait_for_timeout(300)
        self.assertFalse(self.js('isHome()'))

    def test_interrupted_drag(self):
        p = self.open()
        p.click('#startPick')
        p.clock.run_for(500)
        self.assertEqual(self.js("""() => {
            const h = document.querySelector('#pageStation .modal-header-row'), t = y => new Touch({ identifier: 1, target: h, clientX: 100, clientY: y });
            [['touchstart', 200], ['touchmove', 260], ['touchcancel', 260]].forEach(([type, y]) =>
                h.dispatchEvent(new TouchEvent(type, { bubbles: true, cancelable: true, touches: type === 'touchcancel' ? [] : [t(y)], changedTouches: [t(y)] })));
            return pageStation.style.transform;
        }"""), '')

    def test_typing_zhuyin(self):
        p = self.open()
        p.click('#startPick')
        self.js("""() => { pickerSearch.dispatchEvent(new CompositionEvent('compositionstart')); pickerSearch.value = 'ㄊ';
                          pickerSearch.dispatchEvent(new InputEvent('input', { bubbles: true, isComposing: true })); }""")
        self.assertNotIn('找不到', self.text('#pickerStations'))

    def test_coach_does_not_follow_you_home(self):
        p = self.open(coach=True)
        self.route()
        self.home()                                                 # 教學還沒跳出來就返回
        self.pass_time(2)
        self.assertFalse(self.js("coach.classList.contains('on')"))
        self.route()
        self.pass_time(2)
        self.assertTrue(self.js("coach.classList.contains('on')"))
        p.go_back()                                                 # 教學開著按返回
        p.wait_for_function('() => isHome()')
        self.assertFalse(self.js("coach.classList.contains('on')"))

    def test_undo_respects_favorite_limit(self):
        favs = [{'start': '臺北', 'end': e} for e in ('桃園', '新竹', '中壢', '板橋', '樹林', '鶯歌')]
        self.open(storage={'tl_favorites': json.dumps(favs)})
        self.js("() => { deleteFavorite(0, true); saveFavs([...getFavs(), { start: '臺北', end: '基隆' }]); undoDelete(); }")
        self.assertEqual(self.js('getFavs().length'), 6)

    def test_undo_text_sits_on_one_line(self):
        self.open(storage={'tl_favorites': json.dumps([{'start': '臺北', 'end': '新竹'}])})
        tops = self.js("""() => {
            deleteFavorite(0, true);
            const box = document.getElementById('undoText'), words = document.createRange();
            words.selectNodeContents(box.firstChild);
            return [words, ...box.querySelectorAll('.rt')].map(x => x.getBoundingClientRect().top);
        }""")
        self.assertEqual(len(tops), 3)
        self.assertLess(max(tops) - min(tops), 1.5)


class ServiceWorkerTests(PageTest):
    def visit_twice(self):
        p = self.open(clock=False, service_workers='allow')
        p.wait_for_function('() => navigator.serviceWorker.controller')
        p.wait_for_timeout(500)
        p.reload()
        return p

    def test_error_page_is_not_saved(self):
        p = self.visit_twice()
        world.page_status = 500
        p.reload()
        self.assertIn('TRAIN LIVE', self.text('body'))
        self.context.set_offline(True)
        p.reload()
        self.assertIn('TRAIN LIVE', self.text('body'))

    def test_slow_server_uses_saved_page(self):
        p = self.visit_twice()
        world.page_delay = 7
        started = time.time()
        p.reload()
        self.assertIn('TRAIN LIVE', self.text('body'))
        self.assertLess(time.time() - started, 5)


if __name__ == '__main__':
    unittest.main()
