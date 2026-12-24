import sys, importlib.util, pathlib, tempfile, unittest, json, gzip, queue, threading, ssl, time, urllib.parse, csv
from unittest.mock import patch
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
P=pathlib.Path(__file__).with_name("link_checker.py")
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
    def fetch(self,path):return m.fetch_url_once(self.base+path,3,self.ctx)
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
if __name__=="__main__":unittest.main(verbosity=2)
