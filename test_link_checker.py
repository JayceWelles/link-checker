"""Offline regression tests. Put beside link_checker.py or link_checker.py.
Run python test_link_checker.py for the regular suite.
Append --stress for 10,000 loopback HTTP requests and --gui for a real Tk window.
The optional checks use temporary files. Never run the optional checks with python -O.
No external sites are contacted. Only test fixtures supply their own local resolver.
"""
import contextlib
import gc
import weakref
import tkinter
from pathlib import Path
import socket
import sys, importlib.util, pathlib, tempfile, unittest, json, gzip, queue, threading, ssl, time, urllib.parse, csv
from unittest.mock import patch
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
P = pathlib.Path(__file__).with_name("link_checker.py")
if not P.is_file():
    P = P.with_name("link_checker.py")
spec=importlib.util.spec_from_file_location("checker",P)
m=importlib.util.module_from_spec(spec); sys.modules["checker"]=m; spec.loader.exec_module(m)
D="https://www.douyin.com/video/123"
X="https://www.xiaohongshu.com/explore/12345678901234567890abcd"
W="https://weibo.com/1234/AbC"
T="https://www.toutiao.com/article/123"
def page(obj): return '<html><head><title>抖音</title></head><script id="RENDER_DATA">'+json.dumps(obj,ensure_ascii=False)+'</script></html>'
def classify(body, url=D, status=200, final=None, mime="text/html"): return m.classify_and_extract(url,status,final or url,mime,body,None)

class FixtureTests(unittest.TestCase):
    def test_target_counts(self):
        r=classify(page({"rec": {"aweme_id":"456","desc":"other","statistics":{"digg_count":900,"comment_count":100}}, "aweme_detail":{"aweme_id":"123","desc":"correct","statistics":{"digg_count":0,"comment_count":2,"share_count":3}}}))
        self.assertEqual((r[0],r[2:5]),(m.STATUS_VALID,("0","2","3")))
    def test_unrelated_only(self):
        self.assertEqual(classify(page({"aweme_detail":{"aweme_id":"456","desc":"wrong","statistics":{"digg_count":50}}}))[0],m.STATUS_MANUAL)
    def test_target_only_in_recommendation(self):
        r=classify(page({"recommendations":[{"aweme_id":"123","desc":"preview","statistics":{"digg_count":99}}]}))
        self.assertEqual(r[0],m.STATUS_MANUAL)
    def test_login_conflict(self):
        body=page({"aweme_id":"123","desc":"target"})+"<p>请登录后继续</p>"
        self.assertEqual(classify(body)[0],m.STATUS_MANUAL)
    def test_json_conflict(self):
        r=classify(page([{"aweme_id":"123","desc":"yes","statistics":{"digg_count":1}}, {"aweme_id":"123","desc":"yes","statistics":{"digg_count":2}}]))
        self.assertEqual((r[0],r[2]),(m.STATUS_VALID,""))
    def test_xhs(self):
        r=classify(page({"note":{"noteId":X.rsplit("/",1)[-1],"title":"真实笔记","interactInfo":{"likedCount":"1.2万","commentCount":"10","shareCount":"0"}}}), X)
        self.assertEqual((r[0],r[2:5]),(m.STATUS_VALID,("1.2万","10","0")))
    def test_weibo(self):
        r=classify(page({"user":{"id":"AbC","name":"user","attitudes_count":99},"status":{"mblogid":"AbC","text_raw":"微博","attitudes_count":7,"comments_count":8,"reposts_count":9}}),W)
        self.assertEqual((r[0],r[2:5]),(m.STATUS_VALID,("7","8","9")))
    def test_toutiao(self):
        r=classify(page({"articleInfo":{"group_id":"123","title":"新闻","digg_count":3,"comment_count":4,"share_count":5}}),T)
        self.assertEqual((r[0],r[2:5]),(m.STATUS_VALID,("3","4","5")))
    def test_generic_title_shell(self):
        self.assertEqual(classify("<title>抖音精彩视频</title><div id='root'></div>")[0],m.STATUS_MANUAL)
    def test_deleted_title_only(self):
        self.assertEqual(classify("<title>内容已删除</title><p>这是一篇讨论互联网内容审核的文章。</p>")[0],m.STATUS_MANUAL)
    def test_deleted_exact(self):
        self.assertEqual(classify("<title>抖音</title><p>作品已删除</p>")[0],m.STATUS_DELETED)
    def test_private(self):
        self.assertEqual(classify("<title>抖音</title><p>仅作者自己可见</p>")[0],m.STATUS_LOGIN_BLOCKED)
    def test_actual_wall(self):
        self.assertEqual(classify("", final="https://www.douyin.com/login?next=%2Fvideo%2F123",status=404)[0],m.STATUS_LOGIN_BLOCKED)
    def test_query_not_wall(self):
        url=D+"?word=captcha"
        self.assertEqual(classify(page({"aweme_id":"123","desc":"ok"}),url)[0],m.STATUS_VALID)
    def test_404(self):
        self.assertEqual(classify("",status=404)[0],m.STATUS_DELETED)
        self.assertEqual(classify("",status=404,final="https://example.org/404")[0],m.STATUS_MANUAL)
    def test_redirect_wrong_post(self):
        self.assertEqual(classify(page({"aweme_id":"456","desc":"ok"}),final=D.replace("123","456"))[0],m.STATUS_MANUAL)
    def test_redirect_home_recommendations(self):
        self.assertEqual(classify(page({"aweme_id":"123","desc":"ok"}),final="https://www.douyin.com/")[0],m.STATUS_MANUAL)
    def test_nonfinal_http(self):
        for code in (204,205,206,302): self.assertEqual(classify(page({"aweme_id":"123","desc":"ok"}),status=code)[0],m.STATUS_MANUAL)
    def test_counts(self):
        for x, expect in [(0,"0"),(float("nan"),""),(float("inf"),""),(2.2,""),(True,""),("1.2万","1.2万"),("1万万",""),("1.2",""),("1,2",""),("1,234","1234"),("1+","1+"),(-1,"")]:
            self.assertEqual(m.normalize_count_value(x),expect,x)
    def test_quoted_meta(self):
        self.assertEqual(m.extract_title_and_meta('<meta content="这是\'引用" property="og:title"><title>x</title>')[1],"这是'引用")
    def test_hidden_and_script(self):
        self.assertEqual(classify("<title>抖音</title><script>var text='作品已删除'</script><div hidden>作品已删除</div>")[0],m.STATUS_MANUAL)
    def test_undefined(self):
        self.assertEqual(m.safe_load_embedded_json('{"desc":"undefined","v":undefined}'),{"desc":"undefined","v":None})
    def test_urls(self):
        self.assertEqual(m.extract_urls_from_text("https://[bad\nHELLO HTTPS://example.com/a\nhttps://example.com/中文\nHTTPS://example.com/a"),["HTTPS://example.com/a","https://example.com/中文"])
        self.assertEqual(m.extract_urls_from_file_text('url,note\n"https://example.com/a?x=1,2",test\n',True),["https://example.com/a?x=1,2"])
        self.assertEqual(m.extract_urls_from_text("https://x:99999/\nhttps://user:pass@x.com/"),[])
    def test_utf16(self):
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d)/"a.txt"; p.write_bytes(D.encode("utf-16")); self.assertEqual(m.read_text_file_auto_encoding(str(p)),D)
    def test_csv_formula_escape(self):
        for x in ("=1+1"," +cmd","\ttext","@x","-1"): self.assertTrue(m.SocialLinkCheckerApp._csv_safe(x).startswith("'"))
        self.assertEqual(m.SocialLinkCheckerApp._csv_safe("0"),"0")
    def test_gzip_bomb(self):
        with self.assertRaises(ValueError):m.decompress_response_bytes(gzip.compress(b"x"*(m.MAX_BODY_BYTES+1)),"gzip")
        self.assertEqual(m.decompress_response_bytes(gzip.compress(b"ok"),"gzip"),b"ok")
    def test_cache_paths(self):
        with tempfile.TemporaryDirectory() as d, patch.object(m.platform,"system",return_value="Windows"), patch.dict(m.os.environ,{"LOCALAPPDATA":d}):
            self.assertEqual(m.get_cache_dir(),pathlib.Path(d)/m.APP_NAME/"cache")
        with tempfile.TemporaryDirectory() as d, patch.object(m.platform,"system",return_value="Darwin"), patch.object(m.Path,"home",return_value=pathlib.Path(d)):
            self.assertEqual(m.get_cache_dir(),pathlib.Path(d)/"Library"/"Application Support"/m.APP_NAME/"cache")
    def test_atomic_csv_bom(self):
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d)/"test.csv"
            m.atomic_write_text(p,'标题,点赞数\r\n"逗号,引号",0\r\n',encoding="utf-8-sig")
            self.assertTrue(p.read_bytes().startswith(b"\xef\xbb\xbf"))
            with p.open(encoding="utf-8-sig",newline="") as f:
                self.assertEqual(list(csv.reader(f))[1],["逗号,引号","0"])
    def test_cache_recovery_and_lock(self):
        with tempfile.TemporaryDirectory() as d:
            c=m.CacheManager(pathlib.Path(d)); task=m.compute_task_id([D,X])
            try:
                c.save_session_meta(task,"test",[D,X])
                self.assertEqual(c.load_last_session(),(task,"test",[D,X]))
                r=m.CheckResult(1,D,status=m.STATUS_VALID,likes="0")
                c.append_result(task,r)
                with c.results_file(task).open("ab") as f:f.write(b'{"broken":')
                c.append_result(task,m.CheckResult(2,X,status=m.STATUS_MANUAL))
                self.assertEqual(set(c.load_cached_results(task)),{D,X})
                with self.assertRaises(OSError):m.CacheManager(pathlib.Path(d))
                with self.assertRaises(ValueError):c.results_file("../evil")
                c.clear_task_cache(task);self.assertEqual(c.load_cached_results(task),{})
            finally:c.close()

class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):pass
    def do_GET(self):
        if self.path == "/drip":
            try:
                self.wfile.write(b"HTTP/1.1 200 OK\r\nX-Test: ")
                for _ in range(50):
                    time.sleep(.03)
                    self.wfile.write(b"x")
                self.wfile.write(b"\r\nContent-Length: 2\r\n\r\nok")
            except OSError:
                pass
            return
        if self.path == "/private-redirect":
            self.send_response(302)
            self.send_header("Location","http://127.0.0.1:1/denied")
            self.end_headers()
            return
        if self.path == "/captcha404":
            body = "<title>请完成安全验证</title>".encode()
            self.send_response(404)
            self.send_header("Content-Type","text/html;charset=utf-8")
            self.send_header("Content-Length",str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path=="/redirect":
            self.send_response(308);self.send_header("Location","/ok");self.end_headers();return
        if self.path=="/loop":
            self.send_response(302);self.send_header("Location","/loop");self.end_headers();return
        if self.path=="/bad-redirect":
            self.send_response(302);self.send_header("Location","file:///etc/passwd");self.end_headers();return
        if self.path=="/missing":
            self.send_response(404);self.end_headers();return
        if self.path=="/big":
            body=gzip.compress(b"x"*(m.MAX_BODY_BYTES+1)); encoding="gzip"
        elif self.path=="/cut":
            self.send_response(200);self.send_header("Content-Type","text/html");self.send_header("Content-Length","999");self.end_headers();self.wfile.write(b"partial");return
        else:
            body=b"<title>ok</title><p>"+b"some text "*30+b"</p>"; encoding="identity"
        self.send_response(200);self.send_header("Content-Type","text/html");self.send_header("Content-Encoding",encoding);self.send_header("Content-Length",str(len(body)));self.end_headers();self.wfile.write(body)
class NetworkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.s=ThreadingHTTPServer(("127.0.0.1",0),Handler)
        cls.t=threading.Thread(target=cls.s.serve_forever,daemon=True);cls.t.start()
        cls.base="http://127.0.0.1:"+str(cls.s.server_port);cls.ctx=ssl.create_default_context()
    @classmethod
    def tearDownClass(cls): cls.s.shutdown();cls.s.server_close();cls.t.join()
    def fetch(self, path, timeout=3, stop=None):
        # Trust only the server created by this test. Application checks stay enabled elsewhere.
        def fixture_address(host, port):
            if (host, port) != self.s.server_address:
                raise ValueError("redirect outside fixture")
            return [(socket.AF_INET, self.s.server_address)]
        with patch.object(m, "_public_addresses", side_effect=fixture_address):
            return m.fetch_url_once(self.base + path, timeout, self.ctx, stop)
    def test_slow_headers_budget(self):
        start=time.monotonic()
        result=self.fetch("/drip", timeout=.2)
        self.assertLess(time.monotonic()-start,1)
        self.assertIsNone(result[0])
        self.assertTrue(result[-1])

    def test_stop_during_headers(self):
        stop = threading.Event()
        trigger = threading.Timer(.15, stop.set)
        trigger.start()
        self.addCleanup(trigger.cancel)
        start = time.monotonic()
        self.assertEqual(self.fetch("/drip", timeout=4, stop=stop)[-1], "STOPPED")
        self.assertLess(time.monotonic()-start, 1)

    def test_real_404_body(self):
        self.assertEqual(m.classify_and_extract(self.base+"/captcha404", *self.fetch("/captcha404"))[0],
                         m.STATUS_LOGIN_BLOCKED)

    def test_redirect_checks_next_address(self):
        real = m._public_addresses
        def fixture(host, port):
            if (host,port) == self.s.server_address:
                return [(socket.AF_INET,self.s.server_address)]
            return real(host,port)
        with patch.object(m, "_public_addresses", side_effect=fixture):
            r = m.fetch_url_once(self.base+"/private-redirect", 2, self.ctx)
        self.assertIn("MANUAL:", r[-1])

    def test_http_redirect(self):
        code,url,ctype,body,err=self.fetch("/redirect");self.assertEqual((code,url,err),(200,self.base+"/ok",None));self.assertIn("some text",body)
    def test_loop(self):self.assertIn("MANUAL:",self.fetch("/loop")[-1])
    def test_bad_redirect(self):self.assertIn("MANUAL:",self.fetch("/bad-redirect")[-1])
    def test_404(self):self.assertEqual(self.fetch("/missing")[0],404)
    def test_gzip(self):self.assertIn("MANUAL:",self.fetch("/big")[-1])
    def test_incomplete(self):self.assertIsNotNone(self.fetch("/cut")[-1])
    def test_stop(self):
        ev=threading.Event();ev.set()
        self.assertEqual(m.fetch_url_once(self.base+"/ok",3,self.ctx,ev)[-1],"STOPPED")

class WorkerTests(unittest.TestCase):
    def app(self,cache):
        a=m.SocialLinkCheckerApp.__new__(m.SocialLinkCheckerApp);a.stop_event=threading.Event();a.result_queue=queue.Queue();a.cache_mgr=cache
        return a
    def test_worker_exception(self):
        with tempfile.TemporaryDirectory() as d:
            c=m.CacheManager(pathlib.Path(d));a=self.app(c)
            try:
                with patch.object(m,"check_single_url",side_effect=RuntimeError("boom")):
                    a._run_batch_worker([(0,D),(1,X)],2,3,False,False,m.compute_task_id([D,X]))
                items=list(a.result_queue.queue);self.assertEqual([k for k,v in items].count("RESULT"),2);self.assertEqual(items[-1],("DONE",False))
            finally:c.close()
    def test_disk_failure(self):
        with tempfile.TemporaryDirectory() as d:
            c=m.CacheManager(pathlib.Path(d));a=self.app(c)
            try:
                with patch.object(m,"check_single_url",return_value=m.CheckResult(1,D,status=m.STATUS_VALID)), patch.object(c,"append_result",side_effect=OSError("disk full")):
                    a._run_batch_worker([(0,D)],1,3,False,False,m.compute_task_id([D]))
                self.assertEqual([k for k,v in list(a.result_queue.queue)],["ERROR","DONE"])
                self.assertTrue(a.stop_event.is_set())
            finally:c.close()
    def test_stop_keeps_completed_result(self):
        with tempfile.TemporaryDirectory() as d:
            cache=m.CacheManager(pathlib.Path(d));a=self.app(cache);task=m.compute_task_id([D,X])
            def fake(i,u,*args):
                a.stop_event.set()
                return m.CheckResult(i,u,status=m.STATUS_VALID)
            try:
                with patch.object(m,"check_single_url",side_effect=fake):
                    a._run_batch_worker([(0,D),(1,X)],1,3,False,False,task)
                self.assertEqual(set(cache.load_cached_results(task)),{D})
                self.assertEqual(list(a.result_queue.queue)[-1],("DONE",True))
            finally:cache.close()
    def test_10000_actual_cache(self):
        urls=[f"https://example.com/post/{i}" for i in range(10000)]
        with tempfile.TemporaryDirectory() as d:
            c=m.CacheManager(pathlib.Path(d));a=self.app(c);task=m.compute_task_id(urls)
            try:
                start=time.perf_counter()
                def fake(i,u,*args):return m.CheckResult(i,u,status=m.STATUS_VALID)
                with patch.object(m,"check_single_url",side_effect=fake):
                    a._run_batch_worker(list(enumerate(urls)),20,3,False,False,task)
                items=list(a.result_queue.queue);self.assertEqual(len(items),10001);self.assertEqual(items[-1],("DONE",False))
                self.assertEqual(len(c.load_cached_results(task)),10000)
                print(f"10000-record mocked-network actual-cache run: {time.perf_counter()-start:.2f}s")
            finally:c.close()

class BoundaryTests(unittest.TestCase):
    def test_non_http_schemes_never_connect(self):
        with patch.object(m.socket, "socket") as connect:
            for url in ("file:///tmp/test", "ftp://test.invalid/f", "data:text/html,x",
                        "http://user@test.invalid/", "https://bad%2eexample.invalid/",
                        "http://[::1%25lo]/", "https://test.invalid/\n", " https://test.invalid"):
                with self.subTest(url=url):
                    self.assertTrue(m.fetch_url_once(url, 2, None)[-1].startswith("MANUAL:"))
            connect.assert_not_called()

    def test_blocked_destinations(self):
        with patch.object(m.socket, "socket") as connect:
            for host in ("localhost", "printer.local", "0.0.0.0", "127.0.0.1", "127.1", "2130706433",
                         "0x7f000001", "[::1]", "[::ffff:127.0.0.1]", "[fe80::1]", "[fc00::2]",
                         "192.168.0.1", "10.1.2.3", "172.16.0.1", "100.64.0.1", "169.254.1.1",
                         "[ff02::2]", "224.0.0.1"):
                with self.subTest(host=host):
                    r = m.fetch_url_once("http://" + host + "/", 2, None)
                    self.assertTrue(r[-1].startswith("MANUAL:"), r)
            connect.assert_not_called()

    def test_mixed_dns_rejected(self):
        records = [(socket.AF_INET, 1, 6, "", ("1.1.1.1", 80)),
                   (socket.AF_INET6, 1, 6, "", ("::1", 80, 0, 0))]
        with patch.object(m.socket, "getaddrinfo", return_value=records), patch.object(m.socket, "socket") as sock:
            self.assertIn("MANUAL:", m.fetch_url_once("http://fixture.example/", 2, None)[-1])
            sock.assert_not_called()

    def test_numeric_connect_and_tls_hostname(self):
        records = [(socket.AF_INET, 1, 6, "", ("1.1.1.1", 443))]
        ctx = unittest.mock.MagicMock()
        cancel = m._NetworkBudget(time.monotonic() + 2, None)
        with patch.object(m.socket, "getaddrinfo", return_value=records) as dns, patch.object(m.socket, "socket") as sock:
            req = m._connect_direct(m.parsed_http_url("https://unit.example/"), ctx, cancel)
            self.assertEqual(dns.call_count, 1)
            sock.return_value.connect.assert_called_once_with(("1.1.1.1", 443))
            self.assertEqual(ctx.wrap_socket.call_args.kwargs["server_hostname"], "unit.example")
            self.assertFalse(req.auto_open)
            req.close()

    def test_cancel_during_lookup_no_late_connect(self):
        start = threading.Event()
        release = threading.Event()
        done = threading.Event()
        stop = threading.Event()
        def resolve(*args):
            start.set()
            release.wait(2)
            done.set()
            return [(socket.AF_INET, 1, 6, "", ("1.1.1.1", 80))]
        result = []
        with patch.object(m.socket, "getaddrinfo", side_effect=resolve), patch.object(m.socket, "socket") as sock:
            t = threading.Thread(target=lambda: result.append(m.fetch_url_once("http://unit.example/", 4, None, stop)))
            t.start()
            try:
                self.assertTrue(start.wait(1))
                stop.set()
                t.join(1)
                self.assertFalse(t.is_alive())
                self.assertEqual(result[0][-1], "STOPPED")
            finally:
                release.set()
                done.wait(1)
                t.join(2)
            time.sleep(.03)
            sock.assert_not_called()

    def test_browser_rejects_local_destination(self):
        notices = queue.Queue()
        with patch.object(m.webbrowser, "open") as op, patch.object(m.subprocess, "Popen") as pop, \
                patch.object(m.os, "startfile", create=True) as launch:
            m.open_http_in_browser("http://127.0.0.1/", notices)
            self.assertEqual(notices.get(timeout=2)[0], "NOTICE")
            op.assert_not_called()
            pop.assert_not_called()
            launch.assert_not_called()

    def test_ignore_ssl_does_not_report_counts(self):
        html = page({"aweme_id": "123", "desc": "ok", "statistics": {"digg_count": 5}})
        with patch.object(m, "fetch_url_once", return_value=(200, D, "text/html", html, None)):
            result = m.check_single_url(1, D, 1, False, True)
        self.assertEqual((result.status, result.likes), (m.STATUS_MANUAL, ""))

    def test_decoder_disallows_python_escape_codec(self):
        raw = br"\u003ctitle\u003e"
        self.assertEqual(m.decode_html_bytes(raw, "text/html;charset=unicode_escape"), raw.decode("ascii"))

    def test_path_and_parameters_preserved(self):
        url = "https://example.org/path?v=2&copy=32&not=1"
        self.assertEqual(m.extract_urls_from_text("分享 " + url), [url])
        self.assertEqual(m.extract_urls_from_text(url), [url])
        self.assertEqual(m.extract_urls_from_file_text("url;name\n" + url + ";a\n", True), [url])
        self.assertEqual(m.extract_urls_from_text("分享 https://example.org/v(1)）"), ["https://example.org/v(1)"])

    def test_bounded_import(self):
        with patch.object(m, "MAX_INPUT_BYTES", 8), tempfile.TemporaryDirectory() as tmp:
            f = pathlib.Path(tmp) / "long.txt"
            f.write_text(D, encoding="utf-8")
            with self.assertRaises(ValueError):
                m.read_text_file_auto_encoding(f)
        with patch.object(m, "MAX_URLS", 1), self.assertRaises(ValueError):
            m.extract_urls_from_text(D + "\n" + X)


class AttributionTests(unittest.TestCase):
    def setUp(self):
        self.target = {"aweme_id":"123", "desc":"target", "statistics":{"digg_count":12}}

    def manual(self, body, **kw):
        r = classify(body, **kw)
        self.assertEqual((r[0], r[2:5]), (m.STATUS_MANUAL, ("", "", "")), r)

    def test_contradictory_generic_id(self):
        self.manual(page({"aweme_detail":{"id":"123", "aweme_id":"456", "desc":"other",
                                          "statistics":{"digg_count":900}}}))

    def test_foreign_stats(self):
        r = classify(page(dict(self.target, statistics={"aweme_id":"456", "digg_count":901})))
        self.assertEqual((r[0], r[2]), (m.STATUS_VALID, ""))

    def test_user_flags_are_not_counts(self):
        r = classify(page({"aweme_id":"123","desc":"correct","like":1,"share":0,"reply":5}))
        self.assertEqual(r[2:5], ("", "", ""))

    def test_platform_specific_fields(self):
        r = classify(page(dict(self.target, attitudes_count=5432, comments_count=2, reposts_count=8)))
        self.assertEqual(r[2:5], ("12", "", ""))

    def test_excluded_contexts(self):
        for key in ("recommendListData", "recommended_items", "feedList", "commentsData",
                    "relatedVideos", "retweeted_status", "search_result", "userInfo"):
            self.manual(page({key:[self.target]}))

    def test_conflicting_metadata(self):
        for template in ('<link rel="canonical" href="{}">', '<meta property="og:url" content="{}">'):
            self.manual(template.format(D.replace("123", "456")) + page(self.target))
            self.assertEqual(classify(template.format("/video/123") + page(self.target))[0], m.STATUS_VALID)

    def test_nonexact_paths(self):
        for u in (D + "/comments", D + "%2Fcomments", D + "?modal_id=456",
                  "https://www.douyin.com/more/video/123"):
            self.manual(page(self.target), url=u)

    def test_profile_redirect_is_not_post_proof(self):
        self.manual(page(self.target), url="https://www.douyin.com/user/a", final=D)

    def test_known_short_url(self):
        r = classify(page(self.target), url="https://v.douyin.com/Axt201/", final=D)
        self.assertEqual((r[0], r[2]), (m.STATUS_VALID, "12"))

    def test_changed_query_404(self):
        self.manual("", url="https://example.org/story?id=100",
                    final="https://example.org/story?id=999", status=404)

    def test_captcha_404(self):
        self.assertEqual(classify("<title>请完成安全验证</title>", status=404)[0], m.STATUS_LOGIN_BLOCKED)
        self.manual(page(self.target), status=410)

    def test_combined_prompt(self):
        self.manual("<p>作品已删除</p><button>返回首页</button>" + page(self.target))
        self.manual("<form><input type=password></form>" + page(self.target))
        self.manual(page({"status_code":10,"aweme_detail":self.target}))

    def test_deleted_private_flags(self):
        for key in ("is_deleted", "isPrivate", "is_forbidden"):
            self.manual(page(dict(self.target, **{key:True})))

    def test_template_does_not_prove_validity(self):
        self.manual("<template>" + page(self.target) + "</template>")
        self.manual("<div hidden>" + page(self.target) + "</div>")

    def test_json_not_html(self):
        r = classify(json.dumps(dict(self.target, desc="<p>作品已删除</p>")), mime="application/json")
        self.assertEqual((r[0], r[2]), (m.STATUS_VALID, "12"))

    def test_json_ld(self):
        obj = {"@type":"VideoObject", "url":D, "headline":"content",
               "interactionStatistic":[{"interactionType":{"@type":"LikeAction"},"userInteractionCount":0},
                                       {"interactionType":"https://schema.org/CommentAction","userInteractionCount":3}]}
        self.assertEqual(classify(page(obj))[2:5], ("0", "3", ""))
        self.manual(page(dict(obj, mainEntityOfPage=D.replace("123","456"))))

    def test_mixed_weibo_identifiers(self):
        r = classify(page({"status":{"idstr":"98765","mid":"98765","mblogid":"AbC",
                                      "text":"正文","attitudes_count":0,"reposts_count":11}}),W)
        self.assertEqual((r[0],r[2:5]), (m.STATUS_VALID,("0","","11")))

    def test_oversize_json_is_manual(self):
        self.manual(page(self.target) + '<script type="application/json">' + '[0,'*30001 + '</script>')

    def test_url_encoded_state(self):
        raw = urllib.parse.quote(json.dumps(self.target), safe="")
        self.assertEqual(classify('<script id="RENDER_DATA">'+raw+'</script>')[2], "12")


class PersistenceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = pathlib.Path(temp.name)
        self.cache = m.CacheManager(self.dir)
        self.addCleanup(self.cache.close)
        self.task = m.compute_task_id([D, X])

    def test_live_pending_wins_over_previous_snapshot(self):
        old = m.CheckResult(1, D, status=m.STATUS_VALID, likes="999")
        pending = m.CheckResult(1, D)
        new = m.assemble_results([D, X], {D:old}, {D:pending})
        self.assertEqual([r.status for r in new], [m.STATUS_PENDING]*2)
        self.assertEqual(new[0].likes, "")

    def test_no_inheritance_when_restore_declined(self):
        active = m.CheckResult(1, D, status=m.STATUS_MANUAL)
        self.cache.append_result(self.task, m.CheckResult(2, X, status=m.STATUS_VALID, likes="999"))
        rows = m.assemble_results([D, X], {}, {D:active})
        self.cache.activate_session(self.task, "append", [D, X], rows)
        self.assertEqual(set(self.cache.load_cached_results(self.task)), {D})
        self.assertEqual(rows[1].status, m.STATUS_PENDING)

    def test_rejected_cache_index_and_unsafe_url(self):
        for row in (m.CheckResult(2, D, status=m.STATUS_VALID),
                    m.CheckResult(2, X, status=m.STATUS_VALID, final_url="file:///test")):
            self.cache.append_result(self.task, row)
        self.assertEqual(self.cache.load_cached_results(self.task, [D, X]), {})

    def test_sync_failure_does_not_replay(self):
        self.cache.append_result(self.task, m.CheckResult(1, D, status=m.STATUS_VALID))
        with patch.object(m.os, "fsync", side_effect=[OSError("I/O failure"), None]), self.assertRaises(OSError):
            self.cache.append_result(self.task, m.CheckResult(2, X, status=m.STATUS_MANUAL))
        self.assertEqual(set(self.cache.load_cached_results(self.task)), {D})

    def test_session_switch_failure_rolls_back(self):
        tid = m.compute_task_id([D])
        self.cache.save_session_meta(tid, "first", [D])
        with patch.object(self.cache, "replace_results", side_effect=OSError("full")), self.assertRaises(OSError):
            self.cache.activate_session(self.task, "second", [D,X], [])
        self.assertEqual(self.cache.load_last_session(), (tid,"first",[D]))

    def test_old_schema_not_reused(self):
        with patch.object(m, "CACHE_SCHEMA", 2):
            self.cache.append_result(self.task, m.CheckResult(1,D,status=m.STATUS_VALID))
        self.assertFalse(self.cache.load_cached_results(self.task))

    def test_csv_compatibility_characters(self):
        for value in ("＝1+1", "＋2", "－1", "＠text", "\ufeff=1+1", "\u200b  @text", "  \tx", "\x00=1"):
            self.assertEqual(m.SocialLinkCheckerApp._csv_safe(value), "'" + value)

    def test_quoted_csv_roundtrip(self):
        f = self.dir / "test.csv"
        title = '＝SUM(1,2)；"阅读"'
        m.SocialLinkCheckerApp._write_csv(f, [m.CheckResult(1, D, title=title, status=m.STATUS_VALID,
                                                      likes="0", note="a;b,123")])
        self.assertTrue(f.read_bytes().startswith(b"\xef\xbb\xbf"))
        with f.open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.reader(stream))
        self.assertEqual(len(rows), 2)
        self.assertEqual(len(rows[1]), 13)
        self.assertEqual(rows[1][5:7], ["'" + title, "0"])

    def test_filter_uses_current_results(self):
        app = m.SocialLinkCheckerApp.__new__(m.SocialLinkCheckerApp)
        for name, value in (("filter_status_var",m.STATUS_VALID),("filter_kw_var",""),
                            ("filter_platform_var","全部平台")):
            field = unittest.mock.Mock()
            field.get.return_value = value
            setattr(app,name,field)
        app.filtered_indices = [0]
        snapshot = [m.CheckResult(1,D,status=m.STATUS_MANUAL),m.CheckResult(2,X,status=m.STATUS_VALID)]
        self.assertEqual(app._matching_indices(snapshot), [1])

    def test_invalid_spinner_overflow(self):
        app = m.SocialLinkCheckerApp.__new__(m.SocialLinkCheckerApp)
        for name in ("concurrency_var","timeout_var","retry_var","ignore_ssl_var"):
            setattr(app,name,unittest.mock.Mock())
        app.concurrency_var.get.side_effect = OverflowError
        app.timeout_var.get.side_effect = OverflowError
        self.assertEqual(app._get_check_parameters()[:2], (20, 12.0))



class FinalChecks(unittest.TestCase):
    def test_noncanonical_duplicate_key(self):
        data = '{"aweme_id":"456","aweme_id":"123","desc":"conflict","digg_count":5}'
        self.assertEqual(classify(data, mime="application/json")[0], m.STATUS_MANUAL)

    def test_conflict_in_root(self):
        r = classify(page({"aweme_id":"123", "id":"456", "desc":"conflict", "digg_count":10}))
        self.assertEqual((r[0],r[2]), (m.STATUS_MANUAL,""))

    def test_ambiguous_collection(self):
        r = classify(page({"unknownCollection":[{"aweme_id":"123","desc":"preview","digg_count":101}]}))
        self.assertEqual((r[0],r[2]), (m.STATUS_MANUAL,""))

    def test_weibo_wrong_author(self):
        body = page({"status":{"mblogid":"AbC", "text":"target", "attitudes_count":1, "user":{"idstr":"987"}}})
        self.assertEqual(classify(body,W)[0], m.STATUS_MANUAL)
        self.assertEqual(classify(body,W,final=W.replace("1234","987"))[0], m.STATUS_MANUAL)

    def test_weibo_child_numeric_id(self):
        body = page({"status":{"mblogid":"AbC", "mid":"750", "text":"target",
                               "stats":{"idstr":"759","attitudes_count":99}}})
        r = classify(body,W)
        self.assertEqual((r[0],r[2]),(m.STATUS_VALID,""))

    def test_status_hidden(self):
        r = classify(page({"aweme_id":"123","desc":"target","status":"private","digg_count":55}))
        self.assertEqual((r[0],r[2]),(m.STATUS_MANUAL,""))

    def test_tls_failure_manual_without_retry(self):
        with patch.object(m,"_connect_direct",side_effect=ssl.SSLCertVerificationError("local test")) as connect:
            r = m.check_single_url(1,D,1,True,False)
        self.assertEqual((r.status, r.likes, connect.call_count),(m.STATUS_MANUAL,"",1))
        self.assertIn("TLS",r.note)

    def test_paste_two_links(self):
        self.assertEqual(m.extract_urls_from_text(D+","+W),[D,W])
        self.assertEqual(m.extract_urls_from_text(D+";"+W),[D,W])

    def test_conflicting_validation_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            c = m.CacheManager(pathlib.Path(tmp))
            task = m.compute_task_id([D])
            try:
                c.append_result(task,m.CheckResult(1,D,status=m.STATUS_VALID,http_status="404",likes="999"))
                self.assertFalse(c.load_cached_results(task,[D]))
            finally:
                c.close()

    def test_malformed_markers_do_not_disable_undefined_fix(self):
        data = r'{"a":"escaped \"undefined\" string","x":undefined}'
        self.assertEqual(m.safe_load_embedded_json(data), {"a":'escaped "undefined" string',"x":None})

    def test_malformed_html_review(self):
        body = "<div>"*260 + page({"aweme_id":"123","desc":"target"})
        self.assertEqual(classify(body)[0],m.STATUS_MANUAL)

    def test_poll_rearmed_on_callback_error(self):
        app = m.SocialLinkCheckerApp.__new__(m.SocialLinkCheckerApp)
        app.root = unittest.mock.Mock()
        app.result_queue = queue.Queue()
        app._drain_queue = unittest.mock.Mock(side_effect=RuntimeError("test callback"))
        with self.assertRaises(RuntimeError):
            app._poll_queue()
        app.root.after.assert_called_once()

    def test_text_plain_is_not_html(self):
        body = page({"aweme_id":"123","desc":"target","statistics":{"digg_count":10}})
        self.assertEqual(classify(body,mime="text/plain")[0],m.STATUS_MANUAL)



if __name__ == "__main__" and "--gui" in sys.argv:
    sys.argv.remove("--gui")
    if not __debug__:
        raise RuntimeError("The GUI test needs assertions enabled")

    class TkLifecycle(unittest.TestCase):
        def verify_cleanup(self, reference):
            # Keep collection on the Tk thread, as in the real program's main().
            gc.collect()
            self.assertIsNone(reference(), "Tk root leaked beyond the GUI test")
        def test_full_gui_lifecycle(self):

            errors=[]
            t0=time.perf_counter()
            with tempfile.TemporaryDirectory() as td,contextlib.ExitStack() as stack:
                root=m.AppRoot()
                self.addCleanup(self.verify_cleanup, weakref.ref(root))
                root.report_callback_exception=lambda exc,val,tb:errors.append((exc,val,tb))
                path=Path(td)
                stack.enter_context(patch.object(m,'get_cache_dir',return_value=path/'cache'))
                stack.enter_context(patch.object(m.messagebox,'showerror',side_effect=lambda *a,**kw:errors.append(a)))
                stack.enter_context(patch.object(m.messagebox,'showinfo',return_value=True))
                stack.enter_context(patch.object(m.messagebox,'askyesno',return_value=True))
                stack.enter_context(patch.object(m.messagebox,'askyesnocancel',return_value=False))
                a=m.SocialLinkCheckerApp(root)
                ticks=[]
                token = [None]
                def beat():
                    ticks.append(time.perf_counter())
                    token[0] = root.after(20,beat)
                beat()
                def spin(until=None,timeout=120):
                    until=until or (lambda:not a.is_running and not a._io_busy)
                    deadline=time.monotonic()+timeout
                    while True:
                        root.update()
                        assert not errors,errors
                        if until():return
                        if time.monotonic()>deadline:raise RuntimeError((a.is_running,a._io_busy,a.checked_count, a.status_bar_var.get()))
                        time.sleep(.004)
                spin()
                print('Initial UI',sys.version.split()[0], tkinter.TkVersion,flush=True)
                assert a.btn_resume_last.instate(['disabled'])
                root.setvar(a.concurrency_var._name,'1e999')
                assert a._get_check_parameters()[0]==20
                urls=[f'https://www.douyin.com/video/{i}?a=1&copy=31' for i in range(10000)]
                file=path/'链接表.csv'
                file.write_text('标题,网址\n'+'\n'.join('abc,'+u for u in urls),encoding='utf-8-sig')
                with patch.object(m.filedialog,'askopenfilename',return_value=str(file)):
                    a.on_import_file()
                    spin()
                assert a.urls==urls and a.checked_count==0
                assert len(a.tree.get_children())==500
                print('loaded',len(a.urls),flush=True)
                def fake(i,url,*args):
                    return m.CheckResult(i,url,status=m.STATUS_VALID if i%2 else m.STATUS_TIMEOUT,title='＝1+1',likes='0' if i%2 else '',http_status='200' if i%2 else '',platform='抖音')
                def held(i,url,*args):
                    if i>30:
                        args[-2].wait(15)
                        return m.CheckResult(i,url)
                    return fake(i,url)
                with patch.object(m,'check_single_url',held):
                    a.on_start()
                    spin(lambda:a.checked_count>=20)
                    a.on_stop();spin()
                assert 20<=a.checked_count<10000
                part=a.checked_count
                a.on_resume_last_session();spin()
                assert part==a.checked_count
                print('stopped & resumed',part,flush=True)
                with patch.object(m,'check_single_url',fake):
                    a.on_start()
                    spin()
                assert a.checked_count==10000 and a.counts[m.STATUS_VALID]==5000
                assert a.results[9999].index==10000 and a.results[9999].original_url==urls[-1]
                a.filter_status_var.set(m.STATUS_VALID);a.apply_filter(True);a.next_page()
                assert len(a.filtered_indices)==5000 and a.current_page==2
                print('complete and filtered',a.checked_count,flush=True)
                a.tree.selection_set(a.tree.get_children()[0])
                def manual(i,url,*args):return m.CheckResult(i,url,status=m.STATUS_MANUAL)
                with patch.object(m,'check_single_url',manual):
                    a._ctx_recheck_single()
                    spin()
                assert len(a.filtered_indices)==4999 and a.checked_count==10000
                assert a.counts[m.STATUS_MANUAL]==1
                # Stale UI snapshot must not determine export.
                a.filtered_indices=[1]
                with patch.object(m.filedialog,'asksaveasfilename',return_value=str(path/'导出.csv')),patch.object(m.messagebox,'askyesnocancel',return_value=True):
                    a.on_export_csv();spin()
                with (path/'导出.csv').open(encoding='utf-8-sig',newline='') as f:
                    rows=list(csv.reader(f))
                assert len(rows)==5000 and all(row[3]==m.STATUS_VALID and row[5]=="'＝1+1" for row in rows[1:])
                with patch.object(m.filedialog,'asksaveasfilename',return_value=str(path/'valid.txt')):
                    a.on_export_valid_txt();spin()
                assert len((path/'valid.txt').read_text().splitlines())==4999
                more=urls+['https://example.org/another']
                id2=m.compute_task_id(more)
                a.cache_mgr.append_result(id2,m.CheckResult(10001,more[-1],status=m.STATUS_VALID,likes='999'))
                a._load_urls(more,'append',inherit=list(a.results));spin()
                assert a.results[-1].status==m.STATUS_PENDING and a.checked_count==10000
                assert len(a.cache_mgr.load_cached_results(id2))==10000
                print('export, recheck and append passed',flush=True)
                a.on_clear_current_cache();spin()
                assert a.checked_count==0 and not a.cache_mgr.load_cached_results(id2)
                a.on_resume_last_session();spin()
                assert a.checked_count==0 and len(a.results)==10001
                with patch.object(m,'check_single_url',held):
                    a.on_start();spin(lambda:a.checked_count>0)
                    root.after_cancel(token[0])
                    del beat
                    a.on_close()
                    spin(lambda:not a.is_running)
                assert a.cache_mgr._instance.closed
                print('GUI OK', 'max heartbeat gap',round(max(b-a for a,b in zip(ticks,ticks[1:])),3),'elapsed',round(time.perf_counter()-t0,2),flush=True)


if __name__ == "__main__" and "--stress" in sys.argv:
    sys.argv.remove("--stress")
    if not __debug__:
        raise RuntimeError("The stress test needs assertions enabled")

    class HTTPStress(unittest.TestCase):
        def test_loopback_10000(self):
            import collections
            class Server(ThreadingHTTPServer):
                request_queue_size=128
            class BatchHandler(BaseHTTPRequestHandler):
                def log_message(self,*args):pass
                def do_GET(self):
                    assert self.headers.get("Host")=="www.douyin.com"
                    i=int(self.path.split('/')[-1])
                    kind=i%5
                    status=[200,200,404,403,200][kind]
                    obj={'aweme_detail':{'aweme_id':str(i if kind!=1 else i+1),'desc':'第'+str(i)+'条','statistics':{'digg_count':i,'comment_count':0,'share_count':3}}}
                    data=('<html><head><title>抖音</title></head><body><script id="RENDER_DATA">'+json.dumps(obj,ensure_ascii=False)+'</script></body></html>').encode() if kind in (0,1) else ['','','','', '<div id="root"></div>'][kind].encode()
                    self.send_response(status);self.send_header('Content-Length',str(len(data)));self.send_header('Content-Type','text/html');self.end_headers()
                    if data:self.wfile.write(data)
            t0=time.monotonic()
            with Server(('127.0.0.1',0),BatchHandler) as s,tempfile.TemporaryDirectory() as tmp:
                threading.Thread(target=s.serve_forever,daemon=True).start()
                size=10000
                urls=[f'http://www.douyin.com/video/{i}' for i in range(size)]
                task=m.compute_task_id(urls)
                manager=m.CacheManager(pathlib.Path(tmp))
                manager.save_session_meta(task,'local fixture',urls)
                a=m.SocialLinkCheckerApp.__new__(m.SocialLinkCheckerApp)
                a.stop_event=threading.Event();a.cache_mgr=manager;a.result_queue=queue.Queue()
                def fixture(host,port):
                    assert host=='www.douyin.com' and port==80
                    return [(socket.AF_INET,s.server_address)]
                with patch.object(m,'_public_addresses',fixture):
                    a._run_batch_worker(list(enumerate(urls)),20,5,False,False,task)
                s.shutdown()
                items=list(a.result_queue.queue)
                print('Local server run',size,'result events',len(items)-1,items[-1],'seconds',round(time.monotonic()-t0,2),flush=True)
                rows=manager.load_cached_results(task,urls)
                manager.close()
                print('Reloaded',len(rows),'statuses',collections.Counter(r.status for r in rows.values()),flush=True)
                assert len(rows)==size and items[-1]==('DONE',False)
                for i,url in enumerate(urls):
                    r=rows[url]
                    assert r.index==i+1 and r.status==[m.STATUS_VALID,m.STATUS_MANUAL,m.STATUS_DELETED,m.STATUS_LOGIN_BLOCKED,m.STATUS_MANUAL][i%5],r
                    assert (r.likes,r.comments,r.shares)==((str(i),'0','3') if i%5==0 else ('','','')),r
                print('All original URLs, indices, verdicts and metrics verified',flush=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
