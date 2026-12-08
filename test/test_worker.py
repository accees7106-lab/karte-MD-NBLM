"""ocr-worker のテスト: python -m unittest discover -s test -p 'test_*.py'
偽の GitHub サーバー（test/fake-github.js、node が必要）に対して、実際に HTTP で Vault を読み書きする。"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "ocr-worker"))
import worker  # noqa: E402

SAMPLE = {
    "karte": [{
        "client_name": " 玉谷 ", "client_confidence": "high", "date": "2026-10-07",
        "condition": "腰に張り", "warmup": {"preset": "WU-A", "changes": [
            {"op": "replace", "from": "デッドバグ", "to": "バードドッグ"}, {"op": "bogus"}]},
        "training": [
            {"name": "RDL", "sets": [{"kg": "40", "reps": 10, "sets": 3}, {"kg": None, "reps": None, "sets": None}], "text": None},
            {"name": "プランク", "sets": [], "text": "60秒×2"},
            {"name": "", "sets": [], "text": "x"},
        ],
        "notes": "", "uncertain": ["2行目", ""],
    }]
}


class NormalizeTest(unittest.TestCase):
    def test_normalize(self):
        r = worker.normalize_result(SAMPLE)["karte"][0]
        self.assertEqual(r["client_name"], "玉谷")
        self.assertEqual(r["warmup"]["changes"], [{"op": "replace", "from": "デッドバグ", "to": "バードドッグ",
                                                   "name": None, "after": None, "value": None}])
        self.assertEqual(r["training"][0]["sets"], [{"kg": 40, "reps": 10, "sets": 3}])
        self.assertEqual(r["training"][1], {"name": "プランク", "sets": [], "text": "60秒×2"})
        self.assertEqual(len(r["training"]), 2)
        self.assertIsNone(r["notes"])
        self.assertEqual(r["uncertain"], ["2行目"])

    def test_bad_date_becomes_null(self):
        d = json.loads(json.dumps(SAMPLE)); d["karte"][0]["date"] = "10/7"
        self.assertIsNone(worker.normalize_result(d)["karte"][0]["date"])

    def test_text_with_fence(self):
        r = worker.normalize_result("```json\n" + json.dumps(SAMPLE, ensure_ascii=False) + "\n```")
        self.assertEqual(len(r["karte"]), 1)

    def test_invalid(self):
        with self.assertRaises(ValueError):
            worker.normalize_result({"foo": 1})
        with self.assertRaises(ValueError):
            worker.normalize_result("読めませんでした")

    def test_merge_memory_keeps_aliases(self):
        m = worker.merge_memory({"rules": ["a", "b"], "aliases": [{"written": "SQ", "correct": "スクワット", "kind": "exercise"}]},
                                {"rules": ["a", "b2"], "aliases": [{"written": "RD", "correct": "RDL", "kind": "exercise"},
                                                                   {"written": "x", "correct": "x", "kind": "other"}]})
        self.assertEqual(worker.all_rules(m), ["a", "b2"])
        self.assertEqual({a["written"] for a in worker.flat_aliases(m)}, {"SQ", "RD"})
        self.assertEqual(m["format"], 2)

    def test_prompt_has_context(self):
        p = worker.build_prompt("/tmp/a.jpg", {
            "clients": [{"name": "玉谷", "wu_preset": "WU-A"}],
            "presets": [{"name": "WU-A", "items": ["チェストオープナー", "デッドバグ"]}],
            "train_assets": [{"name": "RDL", "type": "structured"}]}, "2026-10-06T10:00:00+00:00")
        self.assertIn("撮影日（2026-10-06）", p)
        self.assertIn("/tmp/a.jpg", p)
        self.assertIn("玉谷（WU-A）", p)
        self.assertIn("WU-A: チェストオープナー → デッドバグ", p)
        self.assertIn("RDL", p)


ROOT = os.path.join(os.path.dirname(__file__), "..")
FAKE = {}
REPO = "me/vault"
JOB_ID = "11111111-1111-1111-1111-111111111111"


def setUpModule():
    env = dict(os.environ, FAKE_SEED=REPO)
    FAKE["proc"] = subprocess.Popen(["node", os.path.join(ROOT, "test", "fake-github.js")], stdout=subprocess.PIPE, text=True, env=env)
    FAKE["port"] = int(FAKE["proc"].stdout.readline().strip().split("=")[1])


def tearDownModule():
    FAKE["proc"].terminate()
    FAKE["proc"].wait()
    FAKE["proc"].stdout.close()


def fake(path, method="GET", body=None):
    req = urllib.request.Request(f"http://127.0.0.1:{FAKE['port']}{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None)
    with urllib.request.urlopen(req) as res:
        return res.read()


def ts(dt):
    return dt.strftime("%Y%m%dT%H%M%SZ")


class VaultTestCase(unittest.TestCase):
    def setUp(self):
        fake("/__reset", "POST", {})
        self.sb = worker.GitHubStore("tok", (REPO, "main"), (REPO, "karte-inbox"), f"http://127.0.0.1:{FAKE['port']}", retry_sec=0)
        self.tmp = tempfile.mkdtemp()
        self.prompt_log = os.path.join(self.tmp, "prompts.txt")
        self.set_claude_output({"type": "result", "is_error": False, "structured_output": SAMPLE})
        os.environ["CLAUDE_CMD"] = self.fake_claude_cmd()
        os.environ["INBOX_IDLE_SEC"] = "0"
        os.environ["KARTE_ID_SECRET"] = "test-secret"
        self._known = worker.KNOWN_CLIENTS_FILE
        worker.KNOWN_CLIENTS_FILE = os.path.join(self.tmp, "known-clients.json")

    def tearDown(self):
        os.environ.pop("CLAUDE_CMD", None)
        os.environ.pop("INBOX_IDLE_SEC", None)
        os.environ.pop("KARTE_ID_SECRET", None)
        worker.KNOWN_CLIENTS_FILE = self._known

    # ─── 偽 claude：渡された画像が実在するか確かめ、プロンプトを記録して、決めた結果を返す ───
    def set_claude_output(self, out):
        out_path = os.path.join(self.tmp, "out.json")
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False)
        fakecmd = os.path.join(self.tmp, "claude")
        with open(fakecmd, "w", encoding="utf-8") as f:
            # ワーカーは UTF-8 で読み書きする。Windows の既定（cp932）に合わせないよう、標準入出力を UTF-8 にする
            f.write("#!/usr/bin/env python3\nimport sys,re,os\n"
                    "sys.stdin.reconfigure(encoding='utf-8');sys.stdout.reconfigure(encoding='utf-8')\np=sys.stdin.read()\n"
                    f"open({self.prompt_log!r},'a',encoding='utf-8').write(p+'\\n=====\\n')\n"
                    "for m in re.findall(r'(?:画像ファイル|写真:) ((?:/|[A-Za-z]:\\\\)\\S+?\\.jpg)',p):\n"
                    "    assert os.path.exists(m), 'image missing '+m\n"
                    "assert '--json-schema' in sys.argv and 'Read' in sys.argv\n"
                    f"print(open({out_path!r}, encoding='utf-8').read())\n")
        os.chmod(fakecmd, 0o755)

    def fake_claude_cmd(self):
        """偽 claude を起動するコマンド。Windows はスクリプトを直接実行できないので .cmd で python に渡す。"""
        script = os.path.join(self.tmp, "claude")
        if os.name != "nt":
            return script
        cmd = os.path.join(self.tmp, "claude.cmd")
        with open(cmd, "w", encoding="utf-8") as f:
            f.write(f'@"{sys.executable}" "{script}" %*\n')
        return cmd

    def prompts(self):
        with open(self.prompt_log, encoding="utf-8") as f:
            return f.read().split("\n=====\n")[:-1]

    # ─── Vault の準備と確認 ───
    def create_inbox(self):
        sb = self.sb
        _, blob = sb.call("POST", f"/repos/{REPO}/git/blobs", {"content": worker.INBOX_README, "encoding": "utf-8"})
        _, tree = sb.call("POST", f"/repos/{REPO}/git/trees", {"tree": [{"path": "README.md", "mode": "100644", "type": "blob", "sha": blob["sha"]}]})
        _, commit = sb.call("POST", f"/repos/{REPO}/git/commits", {"message": "init", "tree": tree["sha"], "parents": []})
        sb.call("POST", f"/repos/{REPO}/git/refs", {"ref": "refs/heads/karte-inbox", "sha": commit["sha"]})

    def seed_job(self, job_id=JOB_ID, **over):
        if not self.tree("karte-inbox"):
            self.create_inbox()
        job = dict({"id": job_id, "status": "queued", "image_path": f"jobs/{job_id}.jpg", "created_at": "2026-10-08T00:00:00Z",
                    "attempts": 0, "context": {"clients": [], "presets": [], "train_assets": []}, "result": None}, **over)
        self.sb.write(self.sb.inbox, f"jobs/{job_id}.jpg", b"\xff\xd8fakejpeg", "seed photo")
        self.sb.write(self.sb.inbox, f"jobs/{job_id}.json", self.sb._dump(job), "seed job")
        return job

    def seed_main(self, path, obj):
        data = obj if isinstance(obj, bytes) else json.dumps(obj, ensure_ascii=False).encode()
        self.sb.write(self.sb.vault, path, data, "seed")

    def tree(self, branch="main"):
        try:
            return json.loads(fake(f"/__tree?repo={REPO}&branch={branch}"))
        except urllib.error.HTTPError:
            return []

    def read(self, path, branch="main"):
        return fake(f"/__file?repo={REPO}&branch={branch}&path={urllib.parse.quote(path)}")

    def job(self, job_id=JOB_ID):
        try:
            return json.loads(self.read(f"jobs/{job_id}.json", "karte-inbox"))
        except urllib.error.HTTPError:
            return None


class NormalizeTest(unittest.TestCase):
    def test_normalize(self):
        r = worker.normalize_result(SAMPLE)["karte"][0]
        self.assertEqual(r["client_name"], "玉谷")
        self.assertEqual(r["warmup"]["changes"], [{"op": "replace", "from": "デッドバグ", "to": "バードドッグ",
                                                   "name": None, "after": None, "value": None}])
        self.assertEqual(r["training"][0]["sets"], [{"kg": 40, "reps": 10, "sets": 3}])
        self.assertEqual(r["training"][1], {"name": "プランク", "sets": [], "text": "60秒×2"})
        self.assertEqual(len(r["training"]), 2)
        self.assertIsNone(r["notes"])
        self.assertEqual(r["uncertain"], ["2行目"])

    def test_bad_date_becomes_null(self):
        d = json.loads(json.dumps(SAMPLE)); d["karte"][0]["date"] = "10/7"
        self.assertIsNone(worker.normalize_result(d)["karte"][0]["date"])

    def test_text_with_fence(self):
        r = worker.normalize_result("```json\n" + json.dumps(SAMPLE, ensure_ascii=False) + "\n```")
        self.assertEqual(len(r["karte"]), 1)

    def test_invalid(self):
        with self.assertRaises(ValueError):
            worker.normalize_result({"foo": 1})
        with self.assertRaises(ValueError):
            worker.normalize_result("読めませんでした")

    def test_merge_memory_keeps_aliases(self):
        m = worker.merge_memory({"rules": ["a", "b"], "aliases": [{"written": "SQ", "correct": "スクワット", "kind": "exercise"}]},
                                {"rules": ["a", "b2"], "aliases": [{"written": "RD", "correct": "RDL", "kind": "exercise"},
                                                                   {"written": "x", "correct": "x", "kind": "other"}]})
        self.assertEqual(worker.all_rules(m), ["a", "b2"])
        self.assertEqual({a["written"] for a in worker.flat_aliases(m)}, {"SQ", "RD"})
        self.assertEqual(m["format"], 2)

    def test_prompt_has_context(self):
        p = worker.build_prompt("/tmp/a.jpg", {
            "clients": [{"name": "玉谷", "wu_preset": "WU-A"}],
            "presets": [{"name": "WU-A", "items": ["チェストオープナー", "デッドバグ"]}],
            "train_assets": [{"name": "RDL", "type": "structured"}]}, "2026-10-06T10:00:00+00:00")
        self.assertIn("撮影日（2026-10-06）", p)
        self.assertIn("/tmp/a.jpg", p)
        self.assertIn("玉谷（WU-A）", p)
        self.assertIn("WU-A: チェストオープナー → デッドバグ", p)
        self.assertIn("RDL", p)


class AnonTest(unittest.TestCase):
    NAMES = ["山田太郎", "山田花子", "佐藤一"]   # テスト用の架空の名前

    def test_round_trip_and_surnames(self):
        an = worker.Anonymizer("k", self.NAMES)
        src = {"client_name": "山田太郎", "notes": ["山田(花)さんの枠", "佐藤さん OK"], "n": 3}
        out = an.anon(src)
        self.assertNotIn("山田", json.dumps(out, ensure_ascii=False))
        self.assertNotIn("佐藤", json.dumps(out, ensure_ascii=False))
        self.assertRegex(out["client_name"], r"^K-[A-Z2-7]{6}$")
        self.assertEqual(an.deanon(out), src)
        self.assertNotEqual(worker.client_id("山田太郎", "k"), worker.client_id("山田太郎", "other"))

    def test_without_secret_nothing_changes(self):
        an = worker.Anonymizer("", self.NAMES)
        self.assertFalse(an.enabled)
        self.assertEqual(an.anon("山田太郎"), "山田太郎")

    def test_same_ids_as_the_phone(self):
        """スマホ（index.html）と同じ ID になる。違うと Vault のカルテと読み癖が名前に戻らない。"""
        html = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
        js = html[html.index("const ID_TOKEN_RE"):html.index("// 同じ姓（先頭2字）の登録者")]
        script = ("const cfg={idSecret:'k'}; const store={clients:{}}; for(const n of JSON.parse(process.argv[1])) store.clients[n]={};\n"
                  + js + "\ngetAnon().then(a=>console.log(JSON.stringify(a.anon(JSON.parse(process.argv[2])))));")
        sample = ["山田太郎", "山田(花)さん", "佐藤さん", "ｻﾄｳ"]
        res = subprocess.run(["node", "-e", script, json.dumps(self.NAMES), json.dumps(sample)],
                             capture_output=True, text=True, encoding="utf-8", check=True)
        self.assertEqual(json.loads(res.stdout), worker.Anonymizer("k", self.NAMES).anon(sample))

    def test_validate_drops_mixups(self):
        m = {"format": 2, "clients": {"rules": [], "aliases": [
            {"written": "山田太郎", "correct": "佐藤一"},          # 登録名→別の登録名
            {"written": "山田さん", "correct": "山田太郎"},        # 同じ姓が2人いるのに括弧なし
            {"written": "山田(花)さん", "correct": "山田花子"},    # 残る
            {"written": "佐籐さん", "correct": "佐藤一"}]},        # 残る
             "exercises": {"aliases": [], "rules": []},
             "general": {"words": [{"written": "前鋸筋？", "correct": "胸筋周りの筋肉痛な気がする"},
                                   {"written": "下たい", "correct": "下腿"}], "rules": []}}
        out, dropped = worker.validate_memory(m, self.NAMES)
        self.assertEqual([a["written"] for a in out["clients"]["aliases"]], ["山田(花)さん", "佐籐さん"])
        self.assertEqual([a["written"] for a in out["general"]["words"]], ["下たい"])
        self.assertEqual(len(dropped), 3)

    def test_lint_matches_check_memory(self):
        m = {"format": 2, "clients": {"rules": [], "aliases": [
            {"written": "山田太郎", "correct": "佐藤一"},     # 登録名→別人
            {"written": "佐藤一", "correct": "山田花子"},     # 連鎖（山田太郎→佐藤一→山田花子）
            {"written": "山田さん", "correct": "佐藤一"},     # 実在する姓を別人へ
            {"written": "山田(花)さん", "correct": "山田花子"}]},
             "exercises": {"aliases": [], "rules": []},
             "general": {"words": [{"written": "このまま", "correct": "まあまあ"}], "rules": []}}
        kinds = {i.split("]")[0] + "]" for i in worker.lint_memory(m, self.NAMES)}
        self.assertEqual(kinds, {"[登録名→別人]", "[連鎖]", "[実在する姓を別人へ]", "[一般語の疑い]"})
        clean = dict(m, clients={"rules": [], "aliases": [m["clients"]["aliases"][3]]}, general={"words": [], "rules": []})
        self.assertEqual(worker.lint_memory(clean, self.NAMES), [])

    def test_v1_memory_is_split_into_three(self):
        m = worker.to_v2({"version": 3, "rules": ["client_name は登録名にする", "RDL の重量は kg", "日付は枠の右上"],
                          "aliases": [{"written": "SQ", "correct": "スクワット", "kind": "exercise"},
                                      {"written": "風部", "correct": "風邪", "kind": "other"}]})
        self.assertEqual([len(m[k]["rules"]) for k in ("clients", "exercises", "general")], [1, 1, 1])
        self.assertEqual(m["general"]["words"], [{"written": "風部", "correct": "風邪"}])


class VaultTest(VaultTestCase):
    def test_job_done_and_image_kept_for_learning(self):
        self.seed_job()
        job = self.sb.claim_next()
        self.assertEqual(job["status"], "processing")
        worker.process(self.sb, job)
        self.assertEqual(self.job()["status"], "done", self.job().get("error"))
        self.assertEqual(self.job()["result"]["karte"][0]["client_name"], "玉谷")
        self.assertIn(f"jobs/{JOB_ID}.jpg", self.tree("karte-inbox"))  # 訂正の学習に使うので残す
        self.assertIsNone(self.sb.claim_next())
        self.assertIn("まだ訂正はありません", self.prompts()[0])

    def test_claim_is_exclusive_even_with_a_stale_view(self):
        self.seed_job()
        other = worker.GitHubStore("tok", (REPO, "main"), (REPO, "karte-inbox"), self.sb.api, retry_sec=0)
        stale = other.list_jobs()                       # もう1台がこの時点の一覧を持っている
        self.assertIsNotNone(self.sb.claim_next())
        other.list_jobs = lambda: stale                 # 古い一覧のまま取りに行く → sha が合わず取れない
        self.assertIsNone(other.claim_next())
        self.assertEqual(self.job()["status"], "processing")

    def test_conflicts_are_retried(self):
        self.seed_job()
        fake("/__fail", "POST", {"n": 2})
        job = self.sb.update_job(self.sb.list_jobs()[0], {"attempts": 5})
        self.assertEqual(job["attempts"], 5)
        self.assertEqual(self.job()["attempts"], 5)

    def test_stale_processing_goes_back_to_queue(self):
        old = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        self.seed_job(status="processing", started_at=old)
        self.sb.release_stale()
        self.assertEqual(self.job()["status"], "queued")

    def test_learning_loop(self):
        old = datetime.now(timezone.utc) - timedelta(hours=1)
        fb_name = f"{ts(old)}_{JOB_ID}_0.json"
        # 1) 訂正が届いている（写真は status=feedback で残っている）
        self.seed_job(status="feedback")
        self.seed_main(f"Karte/訂正ログ/{fb_name[:4]}-{fb_name[4:6]}/{fb_name}", {
            "job_id": JOB_ID, "draft": {"client_name": "出ロ"}, "final": {"client_name": "出口"},
            "diffs": [{"field": "client_name", "ai": "出ロ", "final": "出口"}]})
        self.seed_main("Karte/読み癖/memory.json", {"version": 1, "rules": ["既存の規則A"], "feedback_count": 3, "last_feedback": "",
                                                   "aliases": [{"written": "SQ", "correct": "スクワット", "kind": "exercise"}]})
        # 2) 学習：写真と差分を見比べて新しい版を作る
        self.set_claude_output({"type": "result", "is_error": False, "structured_output": {
            "clients": {"aliases": [{"written": "出ロ", "correct": "出口"}], "rules": ["「口」を「ロ」と読まない"]},
            "exercises": {"aliases": [], "rules": []}, "general": {"words": [], "rules": ["既存の規則A"]}}})
        self.assertTrue(worker.consolidate(self.sb))
        p = self.prompts()[-1]
        self.assertRegex(p, r"写真: (?:/|[A-Za-z]:\\)\S+\.jpg")   # 写真の絶対パス（Linux / Windows）
        self.assertIn("顧客名: AI「出ロ」→ 正しくは「出口」", p)
        self.assertIn("新しい訂正と矛盾しない限り**すべてそのまま残す**", p)
        self.assertIn("顧客名の訂正は、その日のその枠だけのもの", p)
        mem = json.loads(self.read("Karte/読み癖/memory.json"))
        self.assertEqual((mem["version"], mem["feedback_count"], mem["last_feedback"]), (2, 4, fb_name))
        self.assertEqual(mem["format"], 2)
        # 顧客名の訂正はその日だけ：学習側が対応表に入れようとしても入らない。古い対応表（SQ）は消えない
        self.assertEqual(mem["clients"]["aliases"], [])
        self.assertEqual([a["written"] for a in mem["exercises"]["aliases"]], ["SQ"])
        self.assertEqual(json.loads(self.read("Karte/読み癖/履歴/v0002.json"))["version"], 2)
        md = self.read("Karte/読み癖/読み癖.md").decode()
        self.assertIn("| SQ | スクワット | exercise |", md)
        self.assertIn("- 「口」を「ロ」と読まない", md)
        self.assertIsNone(self.job())  # 学習が済んだ写真とジョブは消える
        self.assertNotIn(f"jobs/{JOB_ID}.jpg", self.tree("karte-inbox"))
        self.assertIn(f"Karte/訂正ログ/{fb_name[:4]}-{fb_name[4:6]}/{fb_name}", self.tree())  # 訂正の記録は消さない
        self.assertFalse(worker.consolidate(self.sb))
        # 3) 次の読み取りプロンプトに学習内容が入る
        job_id2 = "22222222-2222-2222-2222-222222222222"
        self.seed_job(job_id2)
        self.set_claude_output({"type": "result", "is_error": False, "structured_output": SAMPLE})
        worker.process(self.sb, self.sb.claim_next())
        p = self.prompts()[-1]
        self.assertIn("過去の訂正から学んだこと（最優先で必ず守る）", p)
        self.assertNotIn("「出ロ」→「出口」", p)
        self.assertIn("「口」を「ロ」と読まない", p)

    def test_fresh_feedback_waits_but_is_shown_to_the_reader(self):
        self.seed_job(status="feedback")
        name = f"{ts(datetime.now(timezone.utc))}_{JOB_ID}_0.json"   # たった今書かれた訂正
        self.seed_main(f"Karte/訂正ログ/{name[:4]}-{name[4:6]}/{name}", {"job_id": JOB_ID, "diffs": [{"field": "date", "ai": "10/5", "final": "10/6"}]})
        self.assertFalse(worker.consolidate(self.sb))               # 同時刻の書き込みを取りこぼさないよう、少し待つ
        self.seed_job("33333333-3333-3333-3333-333333333333")
        worker.process(self.sb, self.sb.claim_next())
        self.assertIn("日付: AI「10/5」→ 正しくは「10/6」", self.prompts()[-1])  # 直近の訂正はそのまま読み取りに使う

    def test_trainer_corrections_are_always_learned(self):
        name = f"{ts(datetime.now(timezone.utc) - timedelta(hours=1))}_{JOB_ID}_0.json"
        self.seed_job(status="feedback")
        self.seed_main(f"Karte/訂正ログ/{name[:4]}-{name[4:6]}/{name}", {"job_id": JOB_ID, "diffs": [
            {"field": "alias", "name": "exercise", "ai": "ワイドSQ", "final": "ワイドスクワット"},
            {"field": "hint", "name": "読み取り：重量が判別しにくい", "ai": None, "final": "80kg が正しい"}]})
        # 要約側（LLM）が指定を取りこぼしても、対応表には必ず入る
        self.set_claude_output({"type": "result", "is_error": False, "structured_output": {"rules": ["r"], "aliases": []}})
        self.assertTrue(worker.consolidate(self.sb))
        mem = json.loads(self.read("Karte/読み癖/memory.json"))
        self.assertIn({"written": "ワイドSQ", "correct": "ワイドスクワット", "kind": "exercise"}, mem["exercises"]["aliases"])
        p = self.prompts()[-1]
        self.assertIn("【トレーナーの指定】種目名「ワイドSQ」と書かれていたら「ワイドスクワット」と読む", p)
        self.assertIn("【トレーナーの指摘】読み取り：重量が判別しにくい → 80kg が正しい", p)

    def test_learning_is_held_when_the_new_version_has_problems(self):
        """check_memory.py 相当の確認で新しい問題が出たら、版を上げずに止めて知らせる。前の版からある問題では止めない。"""
        name = f"{ts(datetime.now(timezone.utc) - timedelta(hours=1))}_{JOB_ID}_0.json"
        self.seed_job(status="feedback")
        self.seed_main(f"Karte/訂正ログ/{name[:4]}-{name[4:6]}/{name}", {"job_id": JOB_ID, "diffs": [{"field": "condition", "ai": "このまま", "final": "まあまあ"}]})
        self.seed_main("Karte/読み癖/memory.json", {"version": 1, "rules": ["既存の規則A"], "last_feedback": "",
                                                   "aliases": [{"written": "下たい", "correct": "下腿", "kind": "other"}]})
        self.set_claude_output({"type": "result", "is_error": False, "structured_output": {
            "clients": {"aliases": [], "rules": []}, "exercises": {"aliases": [], "rules": []},
            "general": {"words": [{"written": "下たい", "correct": "下腿"}, {"written": "このまま", "correct": "まあまあ"}],
                        "rules": ["既存の規則A"]}}})
        with self.assertRaises(worker.LearningBlocked) as cm:
            worker.consolidate(self.sb)
        self.assertIn("このまま", str(cm.exception))
        self.assertNotIn("下たい", str(cm.exception))                 # 前の版から持ち越した疑いでは止めない
        self.assertEqual(json.loads(self.read("Karte/読み癖/memory.json"))["version"], 1)
        self.assertIsNotNone(self.job())                               # 訂正と写真は残る

    def test_registered_names_come_from_vault_folders_too(self):
        """写真がまだ届かず、このPCが顧客一覧を知らなくても、Vault のカルテフォルダ名で取り違えを取り除ける。"""
        for n in ("山田太郎", "佐藤一", "富田さん"):
            self.seed_main(f"Karte/カルテ/{n}/20261001_{n}.md", b"x")
        names = worker.registered_clients(self.sb, worker.anonymizer())
        self.assertIn("山田太郎", names)
        self.assertIn("佐藤一", names)
        self.assertNotIn("富田さん", names)                              # 「〜さん」のフォルダは登録名ではない
        name = f"{ts(datetime.now(timezone.utc) - timedelta(hours=1))}_{JOB_ID}_0.json"
        self.seed_job(status="feedback")
        self.seed_main(f"Karte/訂正ログ/{name[:4]}-{name[4:6]}/{name}", {"job_id": JOB_ID, "diffs": [{"field": "date", "ai": "a", "final": "b"}]})
        self.seed_main("Karte/読み癖/memory.json", {"version": 1, "rules": ["既存の規則A"], "last_feedback": "", "aliases": [
            {"written": "山田太郎", "correct": "佐藤一", "kind": "client"}]})   # 古い版に残っていた取り違え
        self.set_claude_output({"type": "result", "is_error": False, "structured_output": {
            "clients": {"aliases": [{"written": "山田太郎", "correct": "佐藤一"}], "rules": []},
            "exercises": {"aliases": [], "rules": []}, "general": {"words": [], "rules": ["既存の規則A"]}}})
        self.assertTrue(worker.consolidate(self.sb))
        self.assertEqual(json.loads(self.read("Karte/読み癖/memory.json"))["clients"]["aliases"], [])

    def test_learning_rejects_forgetting(self):
        name = f"{ts(datetime.now(timezone.utc) - timedelta(hours=1))}_{JOB_ID}_0.json"
        self.seed_job(status="feedback")
        self.seed_main(f"Karte/訂正ログ/{name[:4]}-{name[4:6]}/{name}", {"job_id": JOB_ID, "diffs": [{"field": "date", "ai": "a", "final": "b"}]})
        self.seed_main("Karte/読み癖/memory.json", {"version": 1, "rules": [f"規則{i}" for i in range(10)], "aliases": [], "last_feedback": ""})
        self.set_claude_output({"type": "result", "is_error": False, "structured_output": {"rules": ["規則0"], "aliases": []}})
        with self.assertRaises(ValueError):
            worker.consolidate(self.sb)
        self.assertEqual(json.loads(self.read("Karte/読み癖/memory.json"))["version"], 1)
        self.assertIsNotNone(self.job())  # 学習できていないので写真は残す

    def test_old_unreported_photos_are_deleted(self):
        long_ago = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
        self.seed_job(status="imported", imported_at=long_ago)
        self.seed_job("22222222-2222-2222-2222-222222222222", status="imported", imported_at=datetime.now(timezone.utc).isoformat())
        worker.cleanup(self.sb)
        self.assertIsNone(self.job())
        self.assertIsNotNone(self.job("22222222-2222-2222-2222-222222222222"))

    def test_inbox_is_rebuilt_without_history_only_when_idle(self):
        self.seed_job()
        self.assertFalse(self.sb.reset_inbox_if_idle())             # ジョブがあるうちは触らない
        self.sb.delete_job(self.sb.list_jobs()[0])
        before = json.loads(fake(f"/__commits?repo={REPO}&branch=karte-inbox"))
        self.assertGreater(len(before), 3)                          # 写真と JSON の履歴が積もっている
        self.assertTrue(self.sb.reset_inbox_if_idle())
        after = json.loads(fake(f"/__commits?repo={REPO}&branch=karte-inbox"))
        self.assertEqual(len(after), 1)                             # 履歴ごと作り直した
        self.assertEqual(self.tree("karte-inbox"), ["README.md"])
        self.assertFalse(self.sb.reset_inbox_if_idle())             # 作り直したばかりなら何もしない

    def test_inbox_is_not_rebuilt_while_recently_written(self):
        os.environ["INBOX_IDLE_SEC"] = "600"
        self.seed_job()
        self.sb.delete_job(self.sb.list_jobs()[0])
        self.assertFalse(self.sb.reset_inbox_if_idle())             # 直前に書き込みがあった（アップロード中かもしれない）

    def test_vault_itself_is_never_rebuilt(self):
        self.seed_main("Karte/カルテ/玉谷/a.md", b"x")
        for inbox in ((REPO, "main"), (REPO, "work")):
            sb = worker.GitHubStore("tok", (REPO, "main"), inbox, self.sb.api, retry_sec=0)
            self.assertFalse(sb.reset_inbox_if_idle())
        self.assertEqual(self.tree(), ["Karte/カルテ/玉谷/a.md"])

    # ─── --check（環境の確認）───
    def run_check(self, **env):
        keys = ("GITHUB_TOKEN", "GITHUB_REPO", "VAULT_BRANCH", "INBOX_BRANCH", "INBOX_REPO", "GITHUB_API_URL", "ANTHROPIC_API_KEY")
        saved = {k: os.environ.get(k) for k in keys}
        try:
            for k in keys:
                os.environ.pop(k, None)
            os.environ.update(GITHUB_TOKEN="tok", GITHUB_REPO=REPO, GITHUB_API_URL=self.sb.api, KARTE_RETRY_SEC="0")
            os.environ.update(env)
            import io, contextlib
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                ok = worker.self_check()
            return ok, buf.getvalue()
        finally:
            for k, v in saved.items():
                os.environ.pop(k, None)
                if v is not None:
                    os.environ[k] = v

    def test_check_passes_when_everything_is_ready(self):
        self.set_claude_output({"type": "result", "is_error": False, "structured_output": {"karte": []}})
        ok, out = self.run_check()
        self.assertTrue(ok, out)
        self.assertNotIn("[NG]", out)
        self.assertIn("GitHub: me/vault に接続できました", out)
        self.assertIn("claude -p の呼び出し", out)

    def test_check_explains_each_problem(self):
        self.set_claude_output({"type": "result", "is_error": False, "structured_output": {"karte": []}})
        ok, out = self.run_check(GITHUB_TOKEN="wrong")
        self.assertFalse(ok)
        self.assertIn("[NG] GitHub: トークンが使えません（401）", out)
        ok, out = self.run_check(GITHUB_REPO="me/other")
        self.assertIn("[NG] GitHub: me/other が見えません", out)
        ok, out = self.run_check(VAULT_BRANCH="nope")
        self.assertIn("[NG] Vault のブランチ nope が見つかりません", out)
        fake("/__readonly", "POST", {"on": True})
        ok, out = self.run_check()
        self.assertIn("書き込み権限がありません", out)
        ok, out = self.run_check(ANTHROPIC_API_KEY="x")
        self.assertIn("[NG] ANTHROPIC_API_KEY が設定されています", out)
        ok, out = self.run_check(INBOX_BRANCH="main")
        self.assertIn("[NG] INBOX_BRANCH が Vault のブランチと同じです", out)
        os.environ.pop("GITHUB_TOKEN", None)
        ok, out = self.run_check(GITHUB_TOKEN="")
        self.assertIn("[NG] GITHUB_TOKEN が .env にありません", out)

    def test_check_reports_a_claude_that_is_not_logged_in(self):
        self.set_claude_output({"type": "result", "is_error": True, "result": "Not logged in"})
        ok, out = self.run_check()
        self.assertFalse(ok)
        self.assertIn("[NG] Claude Code のログインが切れています", out)
        self.set_claude_output({"type": "result", "is_error": True, "result": "Prompt is too long"})
        ok, out = self.run_check()
        self.assertFalse(ok)
        self.assertIn("[NG] claude -p の呼び出しに失敗", out)          # ログイン以外の失敗はそのまま出す

    def test_dotenv_wins_over_a_stray_environment_variable(self):
        path = os.path.join(self.tmp, ".env")
        with open(path, "w", encoding="utf-8") as f:
            f.write("\ufeff# コメント（BOM 付きでも読める）\nGITHUB_TOKEN=from-dotenv\nCLAUDE_MODEL=\nPOLL_SEC=\"45\"\n")
        saved = {k: os.environ.get(k) for k in ("GITHUB_TOKEN", "CLAUDE_MODEL", "POLL_SEC")}
        try:
            os.environ.update(GITHUB_TOKEN="from-another-tool", CLAUDE_MODEL="keep-me")
            os.environ.pop("POLL_SEC", None)
            worker.load_env(path)
            self.assertEqual(os.environ["GITHUB_TOKEN"], "from-dotenv")      # .env が優先
            self.assertEqual(os.environ["CLAUDE_MODEL"], "keep-me")          # 空の行は環境変数を消さない
            self.assertEqual(os.environ["POLL_SEC"], "45")
        finally:
            for k, v in saved.items():
                os.environ.pop(k, None)
                if v is not None:
                    os.environ[k] = v

    def test_log_file_is_written_in_utf8(self):
        path = os.path.join(self.tmp, "w.log")
        os.environ["KARTE_LOG"] = path
        try:
            worker.log("起動（30秒ごとに確認）")
        finally:
            os.environ.pop("KARTE_LOG", None)
        with open(path, "rb") as f:
            self.assertIn("起動（30秒ごとに確認）".encode("utf-8"), f.read())

    # ─── ノートPC の状態報告（カルテの画面に出す）───
    def test_heartbeat_is_written_on_change_and_throttled(self):
        self.assertFalse(self.sb.heartbeat("idle"))                 # inbox ブランチがまだ無い → 書けないが止まらない
        self.create_inbox()
        self.assertTrue(self.sb.heartbeat("idle", force=True))
        hb = json.loads(self.read("worker/heartbeat.json", "karte-inbox"))
        self.assertEqual((hb["state"], hb["version"], hb["last_error"]), ("idle", worker.WORKER_VERSION, None))
        self.assertFalse(self.sb.heartbeat("idle"))                 # 変化なし・間隔内 → 書かない
        self.assertTrue(self.sb.heartbeat("learning"))              # 状態が変わった → 書く
        self.assertTrue(self.sb.heartbeat("idle", error="学習に失敗：時間切れ"))
        hb = json.loads(self.read("worker/heartbeat.json", "karte-inbox"))
        self.assertEqual((hb["state"], hb["last_error"]), ("idle", "学習に失敗：時間切れ"))
        self.assertTrue(hb["last_error_at"])
        self.assertEqual([j for j in self.sb.list_jobs()], [])      # 状態報告はジョブとして数えない

    def test_heartbeat_does_not_block_rebuilding_the_inbox(self):
        fake("/__age", "POST", {"ms": 3600 * 1000})                 # 写真のやり取りは1時間前
        self.seed_job()
        self.sb.delete_job(self.sb.list_jobs()[0])
        fake("/__age", "POST", {"ms": 0})
        os.environ["INBOX_IDLE_SEC"] = "600"
        self.assertTrue(self.sb.heartbeat("idle", force=True))      # 状態報告はたった今
        self.assertTrue(self.sb.reset_inbox_if_idle())              # それでも写真の履歴は片付ける
        self.assertEqual(self.tree("karte-inbox"), ["README.md"])
        self.assertFalse(self.sb.reset_inbox_if_idle())             # 片付けるものが無ければ何もしない

    # ─── カルテの画面からの再開（watchdog.ps1 が --watchdog で確認する）───
    def test_restart_request_is_taken_once(self):
        self.assertIsNone(self.sb.take_restart_request())          # inbox ブランチがまだ無い
        self.create_inbox()
        self.assertIsNone(self.sb.take_restart_request())
        self.sb.write(self.sb.inbox, worker.RESTART_PATH, b'{"requested_at": "2026-10-22T03:00:00Z"}', "seed")
        self.assertEqual(self.sb.take_restart_request(), {"requested_at": "2026-10-22T03:00:00Z"})
        self.assertNotIn(worker.RESTART_PATH, self.tree("karte-inbox"))
        self.assertIsNone(self.sb.take_restart_request())          # 受け取ったら消える（再起動を繰り返さない）
        self.sb.write(self.sb.inbox, worker.RESTART_PATH, b"not json", "seed")
        self.assertEqual(self.sb.take_restart_request(), {})       # 壊れた依頼も受け取って消す
        self.assertNotIn(worker.RESTART_PATH, self.tree("karte-inbox"))

    def test_watchdog_check_exit_code(self):
        env = dict(os.environ)
        try:
            os.environ.update(GITHUB_TOKEN="tok", GITHUB_REPO=REPO, GITHUB_API_URL=f"http://127.0.0.1:{FAKE['port']}",
                              KARTE_RETRY_SEC="0")
            for k in ("VAULT_BRANCH", "INBOX_REPO", "INBOX_BRANCH"):
                os.environ.pop(k, None)
            self.assertEqual(worker.watchdog_check(), 0)
            self.create_inbox()
            self.sb.write(self.sb.inbox, worker.RESTART_PATH, b'{"requested_at": "2026-10-22T03:00:00Z"}', "seed")
            self.assertEqual(worker.watchdog_check(), worker.RESTART_EXIT)
            self.assertEqual(worker.watchdog_check(), 0)
            os.environ["GITHUB_API_URL"] = "http://127.0.0.1:1"          # つながらない → 再起動しない
            self.assertEqual(worker.watchdog_check(), 0)
        finally:
            os.environ.clear()
            os.environ.update(env)

    def test_expired_login_is_not_a_photo_error(self):
        # 2026-11-12 の実例：終了コード 0 でも 1 でも、結果の JSON に認証エラーが入る
        out = {"type": "result", "subtype": "success", "is_error": True,
               "result": "Failed to authenticate: OAuth session expired and could not be refreshed"}
        self.set_claude_output(out)
        with self.assertRaises(worker.NotLoggedIn):
            worker.call_claude("x", worker.OUTPUT_SCHEMA, self.tmp)
        self.seed_job()
        with self.assertRaises(worker.NotLoggedIn):
            worker.process(self.sb, self.sb.claim_next())
        self.assertEqual((self.job()["status"], self.job()["attempts"]), ("queued", 0))   # 写真は待ちに戻る
        self.assertFalse(worker.is_auth_error("Prompt is too long"))

    def test_heartbeat_reports_when_the_worker_started(self):
        self.create_inbox()
        self.assertTrue(self.sb.heartbeat("idle", force=True))
        hb = json.loads(self.read("worker/heartbeat.json", "karte-inbox"))
        self.assertEqual(hb["started_at"], self.sb.started_at)

    @unittest.skipIf(os.name == "nt", "固まる claude の再現に /bin/sh を使う")
    def test_a_hung_claude_is_killed_with_its_children(self):
        hang = os.path.join(self.tmp, "hang")
        with open(hang, "w") as f:
            # 孫プロセス（sleep）が標準出力をつかんだまま残る、固まる claude の再現
            f.write("#!/bin/sh\nsleep 60 &\nsleep 60\n")
        os.chmod(hang, 0o755)
        os.environ.update(CLAUDE_CMD=hang, CLAUDE_TIMEOUT_SEC="2")
        try:
            t0 = time.time()
            with self.assertRaises(RuntimeError) as cm:
                worker.call_claude("x", worker.OUTPUT_SCHEMA, self.tmp)
            self.assertLess(time.time() - t0, 20)
            self.assertIn("2 秒で終わらなかった", str(cm.exception))
        finally:
            os.environ.pop("CLAUDE_TIMEOUT_SEC", None)

    def test_check_env(self):
        env = dict(os.environ)
        try:
            os.environ["ANTHROPIC_API_KEY"] = "x"
            with self.assertRaises(SystemExit):
                worker.check_env()
            del os.environ["ANTHROPIC_API_KEY"]
            os.environ.pop("GITHUB_TOKEN", None)
            with self.assertRaises(SystemExit):
                worker.check_env()
            os.environ.update(GITHUB_TOKEN="t", GITHUB_REPO=REPO, VAULT_BRANCH="main", INBOX_REPO=REPO, INBOX_BRANCH="main")
            with self.assertRaises(SystemExit):
                worker.check_env()                                  # 使い捨てブランチが Vault と同じ → 起動しない
        finally:
            os.environ.clear()
            os.environ.update(env)


if __name__ == "__main__":
    unittest.main()
