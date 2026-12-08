"""手書きノート読み取りワーカー（ノートPCで動かす）

Vault リポジトリ（GitHub）の使い捨てブランチ karte-inbox から、status=queued のジョブ（jobs/<id>.json と写真）を取り出し、
ログイン済みの Claude Code CLI（`claude -p`、サブスクの枠内）で写真を読み取って結果を書き戻す。
API キーは使わない。Vault をローカルに clone する必要はない（GitHub の API で読み書きする）。

学習：トレーナーが下書きを直して保存すると、その差分が Vault の Karte/訂正ログ/ に残る。
手が空いたときに「写真＋AI の読み取り＋直した結果」を見比べて読み癖を要約し、
Karte/読み癖/ に新しい版として追記する（上書きしない＝忘れない）。毎回の読み取りプロンプトに必ず入れる。

  python worker.py          常駐（POLL_SEC 秒ごとに確認）
  python worker.py --once   溜まっている分だけ処理して終了
  python worker.py --check  環境の確認だけ（トークン・Vault への接続・Claude Code のログイン）。setup.ps1 から呼ばれる
  python worker.py --watchdog  カルテの画面から再開の依頼があれば受け取って終了コード 10。watchdog.ps1 から5分ごとに呼ばれる

設定は同じフォルダの .env（.env.example 参照）。依存は標準ライブラリのみ。
"""
import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_REPO = "accees7106-lab/obsidian-vault"
JOBS_DIR = "jobs"
DIR_FEEDBACK = "Karte/訂正ログ"     # 実際の置き場所は <年-月>/（Contents API は1フォルダ1000件までしか一覧できない）
DIR_MEMORY = "Karte/読み癖"
MEMORY_FILE = DIR_MEMORY + "/memory.json"
SETTLE_SEC = 120            # 訂正ログがこれより新しいうちは学習に回さない（同時刻の書き込みを取りこぼさないため）
LEARN_CHECK_SEC = 120       # 学習待ちを確認する間隔
INBOX_IDLE_SEC = 600        # inbox ブランチを作り直すまでの無操作時間
HEARTBEAT_PATH = "worker/heartbeat.json"   # inbox ブランチに置く「ノートPC の今の状態」（カルテの画面に出す）
HEARTBEAT_SEC = 300         # 状態が変わらなくても、この間隔で「生きている」と書く
RESTART_PATH = "worker/restart.json"       # カルテの画面からの「ワーカーを再開して」（api/_store.js と同じ）
LOGIN_RETRY_SEC = 300       # Claude Code のログインが切れているあいだ、確認し直す間隔
RESTART_EXIT = 10          # --watchdog：再開の依頼があった（watchdog.ps1 がワーカーを再起動する）
WORKER_VERSION = "2026-12-03"
STALE_MINUTES = 15
MAX_ATTEMPTS = 2
CONSOLIDATE_BATCH = 10      # 1回の学習で見比べる訂正の数
RECENT_FEEDBACK = 30        # まだ学習に回っていない訂正をプロンプトに直接入れる上限
MAX_RULES = 80              # 3分割の前（format 1）の規則の上限。読み取りプロンプトに入れる全体の上限にも使う
SECTION_MAX_RULES = {"clients": 40, "exercises": 40, "general": 40}
KNOWN_CLIENTS_FILE = os.path.join(HERE, "known-clients.json")   # 実名の顧客一覧（ID を名前に戻すため。Vault には置かない）
IMPORTED_KEEP_DAYS = 14     # 取り込んだまま訂正の報告が来ない写真を残す日数
FEEDBACK_KEEP_DAYS = 60     # 学習できないまま残った写真の上限

# ─── 出力スキーマ（index.html の applyDraft が読む形）───
SET_SCHEMA = {
    "type": "object",
    "properties": {
        "kg": {"type": ["number", "null"]},
        "reps": {"type": ["number", "null"]},
        "sets": {"type": ["number", "null"]},
    },
    "required": ["kg", "reps", "sets"],
}
KARTE_SCHEMA = {
    "type": "object",
    "properties": {
        "client_name": {"type": ["string", "null"]},
        "client_confidence": {"type": "string", "enum": ["high", "low"]},
        "date": {"type": ["string", "null"], "description": "YYYY-MM-DD。ノートに無ければ null"},
        "condition": {"type": ["string", "null"]},
        "warmup": {
            "type": "object",
            "properties": {
                "preset": {"type": ["string", "null"]},
                "changes": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "op": {"type": "string", "enum": ["replace", "add", "remove", "modify"]},
                            "from": {"type": ["string", "null"]},
                            "to": {"type": ["string", "null"]},
                            "name": {"type": ["string", "null"]},
                            "after": {"type": ["string", "null"]},
                            "value": {"type": ["string", "null"]},
                        },
                        "required": ["op"],
                    },
                },
            },
            "required": ["preset", "changes"],
        },
        "training": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "sets": {"type": "array", "items": SET_SCHEMA},
                    "text": {"type": ["string", "null"]},
                },
                "required": ["name", "sets", "text"],
            },
        },
        "notes": {"type": ["string", "null"]},
        "uncertain": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["client_name", "client_confidence", "date", "condition", "warmup", "training", "notes", "uncertain"],
}
OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {"karte": {"type": "array", "items": KARTE_SCHEMA}},
    "required": ["karte"],
}

PROMPT = """あなたはパーソナルジムのトレーナーの手書きノートを読み取るアシスタントです。
画像ファイル {image} を Read ツールで開き、書かれている内容を読み取って、指定の JSON スキーマで返してください。

## ノートの書き方
- 1人分ごとに「顧客名・体調・ウォームアップ（WU）・トレーニング内容」が書かれている。1枚に複数人いれば karte に複数件入れる。
- WU は「プリセット名＋差分」で書かれる（例:「WU-A　デッドバグ→バードドッグ」）。プリセット通りなら差分は無い。
  - warmup.preset にはプリセット名を入れる（下の一覧の綴りに合わせる。書かれていなければ null）。
  - warmup.changes には差分だけを入れる：
    - 入れ替え: {{"op":"replace","from":"元の種目","to":"新しい種目"}}
    - 追加: {{"op":"add","name":"種目名だけ","after":"直前の種目 または null","value":"秒数・回数など（無ければ null）"}}
      （例: 「プランク30秒」→ name は「プランク」、value は「30秒」。種目名に数値を混ぜない）
    - 削除: {{"op":"remove","name":"種目"}}
    - 回数や時間などの変更: {{"op":"modify","name":"種目","value":"書かれた内容"}}
  - プリセットの種目を全部書き出さないこと（展開はアプリ側で行う）。
- トレーニングは書かれた順に training に入れる。
  - 重量・回数・セット数が読めるものは sets に1行ずつ入れる（例: 40kg×10×3 → {{"kg":40,"reps":10,"sets":3}}）。text は null。
  - 数値で表せないもの（秒数・左右・メモ等）は sets を [] にして text に書かれた内容を入れる。
  - **書かれていない値は埋めない。** 重量・回数・セット数のうち書かれていないものは null にする。数字が何も書かれていない種目は sets を []、text を null にする。
    空欄のときの値（自重なら 0kg・8回・3セット など）は、アプリが種目ごとの既定値で補う。空欄であることを uncertain に挙げない。
- 体調は condition、それ以外の書き込みは notes に入れる。

## 名前の合わせ方
- 顧客名・プリセット名・種目名は、下の登録済み一覧に近いものがあればその綴りに合わせる。一覧に無いものは書かれた通りに入れる。
- 顧客名に自信が無ければ client_confidence を "low" にする。
- **同じ姓の登録者がいる顧客**（一覧に「※同じ姓」とある人）は、括弧の字で区別する。括弧が無い・括弧の中が読めないときは、
  推測でどちらかに決めない。client_name には書かれたとおりの姓を入れ、client_confidence を "low" にし、uncertain に候補を書く
  （例:「括弧が無く、同じ姓の A・B のどちらか分からない」）。下の規則や対応表が括弧なしの姓を1人に決めていても、これを優先する。

## uncertain に入れないもの
- 対応表・規則・登録済み一覧で解決できたこと（崩し字を登録名や正式名に直せた、など）は uncertain に入れない。
  uncertain は、トレーナーに確かめてほしいことだけにする。

## 過去の訂正から学んだこと（最優先で必ず守る）
このノートを書くトレーナーは、これまでの読み取り結果を実際に訂正している。下の規則と対応表はその訂正から学んだもの。
- 一覧に当てはまる書き方を見つけたら、必ず対応表・規則のとおりに読む。同じ間違いを二度としない。
- 規則と登録済み一覧が食い違うときは、規則を優先する。
{memory}

## 推測しない
- 読めない・あいまいな箇所は推測で埋めず、uncertain に「どこが・なぜ」を短く日本語で書く（例:「RDLの2セット目の重量が判読できない」）。
- 日付がノートに無ければ date は null。年が書かれていなければ撮影日（{taken}）の年とし、uncertain には書かない。

## 登録済み一覧
顧客（いつものWUプリセット）:
{clients}

WUプリセット（種目の並び）:
{presets}

種目:
{assets}
"""


def load_env(path=None):
    """.env を読む。値のある行は、すでに設定されている環境変数より優先する
    （他のツールが GITHUB_TOKEN などをユーザー環境変数に入れていても、このワーカーの設定が黙って無視されないように）。
    値が空の行は何もしない（環境変数があればそれを使う）。"""
    path = path or os.path.join(HERE, ".env")
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip().strip('"').strip("'")
            if v:
                os.environ[k] = v


def log(msg):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    try:
        print(line, flush=True)
    except UnicodeEncodeError:
        print(line.encode("ascii", "replace").decode("ascii"), flush=True)
    # ログファイルは Python が UTF-8 で直接書く（PowerShell の出力リダイレクト経由だと日本語が文字化けする）
    path = os.environ.get("KARTE_LOG")
    if path:
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass


def now_iso():
    return datetime.now(timezone.utc).isoformat()


class Conflict(RuntimeError):
    """同じブランチへの同時書き込みで GitHub が返す競合（409 / sha 不一致の 422）"""


class GitHubStore:
    """Vault リポジトリの Contents / Git Data API。ブラウザ側 api/_github.js・api/_store.js と同じ取り決め。"""

    def __init__(self, token, vault, inbox, api="https://api.github.com", retry_sec=0.4):
        self.token, self.api, self.retry_sec = token, api.rstrip("/"), retry_sec
        self.vault, self.inbox = vault, inbox            # (repo, branch)
        self._jobs_cache = {}                            # ファイルの sha → 読み込んだジョブ
        self._fb_cache = {}                              # 訂正ログのファイル名 → 中身（書き換わらない）
        self.started_at = now_iso()                      # 状態報告に入れる（画面で「○分前に起動」と出す）

    # ─── 低レベル ───
    def call(self, method, path, body=None, raw=False):
        headers = {"Authorization": f"Bearer {self.token}", "User-Agent": "karte-ocr-worker",
                   "Accept": "application/vnd.github.raw+json" if raw else "application/vnd.github+json",
                   "X-GitHub-Api-Version": "2022-11-28"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.api + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=60) as res:
                status, content = res.status, res.read()
        except urllib.error.HTTPError as e:
            status, content = e.code, e.read()
        if raw and status == 200:
            return status, content
        try:
            return status, (json.loads(content) if content else None)
        except ValueError:
            return status, content.decode("utf-8", "replace")

    @staticmethod
    def _enc(p):
        return "/".join(urllib.parse.quote(x, safe="") for x in p.split("/"))

    def _contents(self, loc, path):
        return f"/repos/{loc[0]}/contents/{self._enc(path)}"

    @staticmethod
    def _conflict(status, data):
        return status == 409 or (status == 422 and "sha" in json.dumps(data, ensure_ascii=False).lower())

    def _check(self, status, data, what):
        if status >= 300:
            raise RuntimeError(f"GitHub: {what} に失敗しました（{status}）{str(data)[:200]}")

    def get_file(self, loc, path):
        """(sha, 中身 or None) / 無ければ None。1MB を超えるファイル（写真）は中身が付かない。"""
        status, data = self.call("GET", f"{self._contents(loc, path)}?ref={urllib.parse.quote(loc[1], safe='')}")
        if status == 404:
            return None
        self._check(status, data, f"{path} の読み取り")
        if isinstance(data, list) or data.get("type") != "file":
            raise RuntimeError(f"ファイルではありません: {path}")
        body = base64.b64decode(data["content"]) if data.get("encoding") == "base64" else None
        return data["sha"], body

    def list_dir(self, loc, path):
        status, data = self.call("GET", f"{self._contents(loc, path)}?ref={urllib.parse.quote(loc[1], safe='')}")
        if status == 404:
            return []
        self._check(status, data, f"{path} の一覧取得")
        return data if isinstance(data, list) else []

    def put(self, loc, path, data, message, sha=None):
        body = {"message": message, "branch": loc[1], "content": base64.b64encode(data).decode("ascii")}
        if sha:
            body["sha"] = sha
        return self.call("PUT", self._contents(loc, path), body)

    def write(self, loc, path, data, message):
        """あれば上書き、無ければ作成。競合したら読み直してやり直す。"""
        for i in range(6):
            cur = self.get_file(loc, path)
            status, res = self.put(loc, path, data, message, cur[0] if cur else None)
            if status < 300:
                return res["content"]["sha"]
            if not self._conflict(status, res):
                self._check(status, res, f"{path} の書き込み")
            time.sleep(self.retry_sec * (i + 1))
        raise Conflict(f"{path} の書き込みが競合しました")

    def delete(self, loc, path, message):
        for i in range(6):
            cur = self.get_file(loc, path)
            if not cur:
                return False
            status, res = self.call("DELETE", self._contents(loc, path),
                                    {"message": message, "branch": loc[1], "sha": cur[0]})
            if status < 300:
                return True
            if status == 404:
                return False
            if not self._conflict(status, res):
                self._check(status, res, f"{path} の削除")
            time.sleep(self.retry_sec * (i + 1))
        raise Conflict(f"{path} の削除が競合しました")

    def download(self, loc, path):
        status, data = self.call("GET", f"{self._contents(loc, path)}?ref={urllib.parse.quote(loc[1], safe='')}", raw=True)
        self._check(status, data, f"{path} のダウンロード")
        return data

    # ─── ジョブ（inbox ブランチ）───
    def list_jobs(self):
        entries = [e for e in self.list_dir(self.inbox, JOBS_DIR) if e.get("type") == "file" and e["name"].endswith(".json")]
        seen, jobs = {}, []
        for e in entries:
            job = self._jobs_cache.get(e["sha"])
            if job is None:
                f = self.get_file(self.inbox, e["path"])
                if not f or f[1] is None:
                    continue
                job = json.loads(f[1].decode("utf-8"))
            seen[e["sha"]] = job
            jobs.append(dict(job, _sha=e["sha"], _path=e["path"]))
        self._jobs_cache = seen
        return sorted(jobs, key=lambda j: j.get("created_at") or "")

    @staticmethod
    def _plain(job):
        return {k: v for k, v in job.items() if not k.startswith("_")}

    def claim_next(self):
        """queued のうち一番古いものを processing にして返す。sha を条件に書くので、取り合いになっても1台だけが取れる。"""
        for j in (j for j in self.list_jobs() if j.get("status") == "queued"):
            new = dict(self._plain(j), status="processing", started_at=now_iso())
            status, res = self.put(self.inbox, j["_path"], self._dump(new), f"karte-inbox: start {j['id']}", j["_sha"])
            if status < 300:
                return dict(new, _sha=res["content"]["sha"], _path=j["_path"])
            if not self._conflict(status, res):
                self._check(status, res, "ジョブの取得")
        return None

    @staticmethod
    def _dump(obj):
        return (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    def update_job(self, job, fields):
        """ジョブのファイルを読み直して fields を重ね、書き戻す。更新後のジョブを返す。"""
        path = job.get("_path") or f"{JOBS_DIR}/{job['id']}.json"
        for i in range(6):
            cur = self.get_file(self.inbox, path)
            if not cur or cur[1] is None:
                raise RuntimeError(f"ジョブが見つかりません: {job['id']}")
            new = dict(json.loads(cur[1].decode("utf-8")), **fields)
            status, res = self.put(self.inbox, path, self._dump(new), f"karte-inbox: {job['id']} → {new.get('status')}", cur[0])
            if status < 300:
                return dict(new, _sha=res["content"]["sha"], _path=path)
            if not self._conflict(status, res):
                self._check(status, res, "ジョブの更新")
            time.sleep(self.retry_sec * (i + 1))
        raise Conflict(f"ジョブの更新が競合しました: {job['id']}")

    def release_stale(self):
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=STALE_MINUTES)
        n = 0
        for j in self.list_jobs():
            started = parse_iso(j.get("started_at"))
            if j.get("status") == "processing" and started and started < cutoff:
                self.update_job(j, {"status": "queued"})
                n += 1
        if n:
            log(f"途中で止まっていた {n} 件を読み取り待ちに戻しました")

    def job_image(self, job):
        return self.download(self.inbox, job["image_path"])

    def delete_job(self, job):
        if job.get("image_path"):
            self.delete(self.inbox, job["image_path"], f"karte-inbox: remove photo {job['id']}")
        self.delete(self.inbox, job.get("_path") or f"{JOBS_DIR}/{job['id']}.json", f"karte-inbox: remove job {job['id']}")

    def heartbeat(self, state, error=None, force=False):
        """ノートPC の状態を inbox ブランチの worker/heartbeat.json に書く。
        状態が変わったとき・エラーのとき・HEARTBEAT_SEC ごとにだけ書く（コミットを増やしすぎない）。書けなくても止めない。"""
        now = time.time()
        hb = getattr(self, "_hb", None) or {"state": None, "written": 0, "last_error": None, "last_error_at": None, "since": now_iso()}
        if error:
            hb["last_error"], hb["last_error_at"] = str(error)[:300], now_iso()
        if not (force or error or state != hb["state"] or now - hb["written"] >= HEARTBEAT_SEC):
            return False
        if state != hb["state"]:
            hb["since"] = now_iso()
        body = {
            "host": socket.gethostname(), "version": WORKER_VERSION, "state": state, "since": hb["since"],
            "started_at": self.started_at,
            "updated_at": now_iso(), "interval_sec": HEARTBEAT_SEC,
            "last_error": hb["last_error"], "last_error_at": hb["last_error_at"],
        }
        hb["state"] = state
        self._hb = hb
        try:
            self.write(self.inbox, HEARTBEAT_PATH, self._dump(body), f"karte-inbox: worker {state}")
            hb["written"] = now
            return True
        except (urllib.error.URLError, RuntimeError):
            return False  # inbox ブランチがまだ無い（写真が一度も送られていない）ときなど

    def take_restart_request(self):
        """カルテの画面からの再開の依頼を受け取って消す。依頼の中身（壊れていれば {}）/ 無ければ None。"""
        f = self.get_file(self.inbox, RESTART_PATH)
        if not f:
            return None
        try:
            req = json.loads(f[1].decode("utf-8")) if f[1] else {}
        except ValueError:
            req = {}  # 壊れた依頼でも消す（残ると5分ごとに再起動し続ける）
        self.delete(self.inbox, RESTART_PATH, "karte-inbox: worker restart accepted")
        return req if isinstance(req, dict) else {}

    def last_jobs_commit_time(self):
        """inbox ブランチで jobs/ を最後に変えたコミットの時刻（無ければ None）。"""
        q = f"sha={urllib.parse.quote(self.inbox[1], safe='')}&path={JOBS_DIR}&per_page=1"
        status, data = self.call("GET", f"/repos/{self.inbox[0]}/commits?{q}")
        self._check(status, data, "inbox ブランチの履歴の確認")
        if not data:
            return None
        return parse_iso(((data[0].get("commit") or {}).get("committer") or {}).get("date"))

    def reset_inbox_if_idle(self):
        """ジョブが1件も無く、しばらく誰も書いていなければ、inbox ブランチを履歴ごと作り直す（写真の履歴を残さない）。"""
        if self.inbox == self.vault or "inbox" not in self.inbox[1]:
            return False  # 作り直しは使い捨てブランチだけ。Vault 本体は絶対に触らない
        status, ref = self.call("GET", f"/repos/{self.inbox[0]}/git/ref/heads/{self._enc(self.inbox[1])}")
        if status == 404:
            return False
        self._check(status, ref, "inbox ブランチの確認")
        if self.list_dir(self.inbox, JOBS_DIR):
            return False
        # 写真（jobs/）の履歴が無ければ片付けるものは無い。最後に jobs/ が動いてから時間がたっていなければ待つ
        # （worker/heartbeat.json の更新は数に入れない）
        last = self.last_jobs_commit_time()
        if not last or (datetime.now(timezone.utc) - last).total_seconds() < int(os.environ.get("INBOX_IDLE_SEC", INBOX_IDLE_SEC)):
            return False
        repo = self.inbox[0]
        st, blob = self.call("POST", f"/repos/{repo}/git/blobs", {"content": INBOX_README, "encoding": "utf-8"})
        self._check(st, blob, "inbox の作り直し")
        st, tree = self.call("POST", f"/repos/{repo}/git/trees",
                             {"tree": [{"path": "README.md", "mode": "100644", "type": "blob", "sha": blob["sha"]}]})
        self._check(st, tree, "inbox の作り直し")
        st, commit = self.call("POST", f"/repos/{repo}/git/commits",
                               {"message": "karte-inbox: reset (履歴を作り直し)", "tree": tree["sha"], "parents": []})
        self._check(st, commit, "inbox の作り直し")
        st, r = self.call("PATCH", f"/repos/{repo}/git/refs/heads/{self._enc(self.inbox[1])}",
                          {"sha": commit["sha"], "force": True})
        self._check(st, r, "inbox の作り直し")
        log("inbox ブランチを作り直しました（写真の履歴を破棄）")
        return True

    # ─── 訂正ログと読み癖（Vault の main）───
    def latest_memory(self):
        f = self.get_file(self.vault, MEMORY_FILE)
        return json.loads(f[1].decode("utf-8")) if f and f[1] else None

    @staticmethod
    def feedback_path(name):
        return f"{DIR_FEEDBACK}/{name[:4]}-{name[4:6]}/{name}"

    def feedback_names(self, upto=""):
        """upto（読み癖に取り込み済みの最後のファイル名）より後の訂正ログの名前。取り込み済みの月は見に行かない。"""
        first = f"{upto[:4]}-{upto[4:6]}" if upto else ""
        months = sorted(e["name"] for e in self.list_dir(self.vault, DIR_FEEDBACK) if e.get("type") == "dir" and e["name"] >= first)
        names = [e["name"] for m in months for e in self.list_dir(self.vault, f"{DIR_FEEDBACK}/{m}")
                 if e.get("type") == "file" and e["name"].endswith(".json") and e["name"] > upto]
        return sorted(names)

    def _feedback(self, name):
        if name not in self._fb_cache:
            f = self.get_file(self.vault, self.feedback_path(name))
            self._fb_cache[name] = json.loads(f[1].decode("utf-8")) if f and f[1] else {}
        return dict(self._fb_cache[name], _name=name)

    def pending_names(self, memory):
        return self.feedback_names((memory or {}).get("last_feedback") or "")

    def pending_feedback(self, memory, limit):
        """学習に回す訂正（古い順）。書かれたばかりのものは、同時刻の書き込みを取りこぼさないよう少し待つ。"""
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=SETTLE_SEC)
        names = [n for n in self.pending_names(memory) if name_time(n) and name_time(n) <= cutoff]
        return [self._feedback(n) for n in names[:limit]]

    def recent_feedback(self, memory, limit):
        return [self._feedback(n) for n in self.pending_names(memory)[-limit:]]

    def save_memory(self, memory):
        v = memory["version"]
        data = self._dump(memory)
        self.write(self.vault, f"{DIR_MEMORY}/履歴/v{v:04d}.json", data, f"karte: 読み癖 v{v}（履歴）")
        self.write(self.vault, MEMORY_FILE, data, f"karte: 読み癖 v{v}")
        self.write(self.vault, f"{DIR_MEMORY}/読み癖.md", render_memory_md(memory).encode("utf-8"), f"karte: 読み癖 v{v}（Markdown）")


INBOX_README = (
    "# karte-inbox（使い捨て）\n\n"
    "カルテの手書きノート読み取りで、写真と処理状態を一時的に置くブランチです。\n"
    "完成したカルテ・訂正ログ・読み癖は main の Karte/ にあります。\n"
    "履歴ごと作り直されるので、ここに大事なものを置かないでください。\n"
)


def parse_iso(v):
    if not v:
        return None
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def name_time(name):
    """訂正ログのファイル名 20261008T001122Z_<jobId>_<n>.json から時刻を取り出す。"""
    try:
        return datetime.strptime(name.split("_", 1)[0], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


# ─── 顧客の匿名ID（index.html の anonymizer と同じ取り決め。変えるときは両方）───
# Vault には顧客の実名を置かない。名前は KARTE_ID_SECRET（スマホとこのPCだけが知る鍵）から決まる ID に置き換える。
#   顧客の名前      → K-XXXXXX（HMAC-SHA256("client:" + 名前) の base32 先頭6文字）
#   名前の先頭2〜4字 → S-XXXXX （"surname:" + その字。姓や、姓に括弧の字を足した書かれ方を伏せる）
# 鍵と名前の一覧があれば元に戻せる（ID → 名前）。対応表をどこかに置く必要はない。
TOKEN_RE = re.compile(r"[KS]-[A-Z2-7]{5,6}")


def name_key(s):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(s or "")))


def _tag(secret, text, n):
    d = hmac.new(secret.encode("utf-8"), text.encode("utf-8"), hashlib.sha256).digest()
    return base64.b32encode(d).decode("ascii")[:n]


def client_id(name, secret):
    return "K-" + _tag(secret, "client:" + name_key(name), 6)


def surname_token(s, secret):
    return "S-" + _tag(secret, "surname:" + s, 5)


class Anonymizer:
    """実名 ⇄ ID の置き換え。names は登録済みの顧客名（実名）。鍵が無ければ何もしない。"""

    def __init__(self, secret, names):
        self.secret = secret or ""
        keys = sorted({name_key(n) for n in names or [] if name_key(n) and not TOKEN_RE.fullmatch(name_key(n))})
        self.names = keys
        fwd = {}
        if self.secret:
            for n in keys:
                fwd[n] = client_id(n, self.secret)
            for n in keys:
                for size in range(2, min(4, len(n) - 1) + 1):
                    fwd.setdefault(n[:size], surname_token(n[:size], self.secret))
        self.fwd = fwd
        self.rev = {v: k for k, v in fwd.items()}
        self._re = re.compile("|".join(re.escape(k) for k in sorted(fwd, key=len, reverse=True))) if fwd else None

    @property
    def enabled(self):
        return bool(self.secret)

    def anon(self, obj):
        if isinstance(obj, str):
            return self._re.sub(lambda m: self.fwd[m.group()], obj) if self._re else obj
        if isinstance(obj, list):
            return [self.anon(x) for x in obj]
        if isinstance(obj, dict):
            return {k: self.anon(v) for k, v in obj.items()}
        return obj

    def deanon(self, obj):
        if isinstance(obj, str):
            return TOKEN_RE.sub(lambda m: self.rev.get(m.group(), m.group()), obj)
        if isinstance(obj, list):
            return [self.deanon(x) for x in obj]
        if isinstance(obj, dict):
            return {k: self.deanon(v) for k, v in obj.items()}
        return obj


def known_clients():
    try:
        with open(KNOWN_CLIENTS_FILE, encoding="utf-8") as f:
            return [n for n in json.load(f) if isinstance(n, str)]
    except (OSError, ValueError):
        return []


def remember_clients(ctx):
    """写真と一緒に届いた顧客一覧（実名）をこのPCにだけ覚えておく。学習のときに ID を名前に戻すのに使う。"""
    names = [c.get("name") for c in (ctx or {}).get("clients") or [] if isinstance(c, dict) and c.get("name")]
    old = known_clients()
    merged = sorted(set(old) | {n for n in names if not TOKEN_RE.fullmatch(name_key(n))})
    if merged != sorted(old):
        try:
            with open(KNOWN_CLIENTS_FILE, "w", encoding="utf-8") as f:
                json.dump(merged, f, ensure_ascii=False, indent=1)
        except OSError as e:
            log(f"顧客一覧を保存できませんでした：{e}")


def anonymizer(extra_names=()):
    return Anonymizer(os.environ.get("KARTE_ID_SECRET", ""), list(known_clients()) + list(extra_names))


# ─── 読み癖の形（format 2：①顧客 ②種目 ③読みの一般規則 の3分割）───
#   clients   : aliases [{written, correct}]（書かれ方 → 登録名）、rules（人の見分け方）
#   exercises : aliases [{written, correct, kind: exercise|preset}]、rules（種目・重量・回数の読み方）
#   general   : words [{written, correct}]（短い語の崩し字だけ）、rules（ページ・枠・日付・記号の読み方）
SECTION_LABELS = {"clients": "① 顧客", "exercises": "② 種目・数値", "general": "③ 読みの一般規則"}
CLIENT_HINTS = ("client_name", "client_confidence", "顧客", "さん", "括弧")
EXERCISE_HINTS = ("training", "warmup", "kg", "reps", "sets", "種目", "重量", "回数", "セット", "プリセット", "↔")


def empty_memory():
    return {"version": 0, "format": 2, "feedback_count": 0, "last_feedback": "",
            "clients": {"aliases": [], "rules": []}, "exercises": {"aliases": [], "rules": []},
            "general": {"words": [], "rules": []}}


def classify_rule(rule, client_words=()):
    if any(h in rule for h in CLIENT_HINTS) or TOKEN_RE.search(rule) or any(w and w in rule for w in client_words):
        return "clients"
    if any(h in rule for h in EXERCISE_HINTS):
        return "exercises"
    return "general"


def to_v2(m):
    """format 1（aliases と rules の2つだけ）の読み癖を3分割に直す。format 2 はそのまま整える。"""
    if not m:
        return empty_memory()
    out = empty_memory()
    for k in ("version", "created_at", "feedback_count", "last_feedback"):
        if k in m:
            out[k] = m[k]
    if m.get("format") == 2 or isinstance(m.get("clients"), dict):
        for sec, keys in (("clients", ("aliases", "rules")), ("exercises", ("aliases", "rules")), ("general", ("words", "rules"))):
            for key in keys:
                out[sec][key] = list((m.get(sec) or {}).get(key) or [])
        return out
    client_words = set()
    for a in m.get("aliases") or []:
        kind = a.get("kind")
        if kind == "client":
            out["clients"]["aliases"].append({"written": a["written"], "correct": a["correct"]})
            client_words |= {a["written"], a["correct"]}
        elif kind in ("exercise", "preset"):
            out["exercises"]["aliases"].append({"written": a["written"], "correct": a["correct"], "kind": kind})
        else:
            out["general"]["words"].append({"written": a["written"], "correct": a["correct"]})
    for r in m.get("rules") or []:
        out[classify_rule(r, client_words)]["rules"].append(r)
    return out


def flat_aliases(m):
    """3分割の読み癖から、種類付きの対応表を1つの一覧にする（画面・旧形式と同じ形）。"""
    m = to_v2(m)
    out = [dict(written=a["written"], correct=a["correct"], kind="client") for a in m["clients"]["aliases"]]
    out += [dict(written=a["written"], correct=a["correct"], kind=a.get("kind") or "exercise") for a in m["exercises"]["aliases"]]
    out += [dict(written=a["written"], correct=a["correct"], kind="other") for a in m["general"]["words"]]
    return out


def all_rules(m):
    m = to_v2(m)
    return [r for sec in SECTION_LABELS for r in m[sec]["rules"]]


def render_memory_md(m):
    m = to_v2(m)
    lines = [
        "# 手書きノート読み取りの読み癖（自動生成）", "",
        f"> v{m['version']} ／ 訂正 {m.get('feedback_count', 0)}件から学習 ／ 更新 {str(m.get('created_at', ''))[:10]}  ",
        "> トレーナーの手書きノートを読み取る AI が、訂正から学んだ書き癖です。ノートの文章を扱う他の用途",
        "> （返信文の作成、集計、別の読み取りなど）でも、同じ書き癖として参照できます。手で直さないでください。  ",
        "> 顧客の名前は匿名ID（K-…＝顧客、S-…＝姓などの字）です。実名はスマホとノートPCだけが知っています。", "",
    ]

    def table(rows, kind_col=False):
        if not rows:
            return ["（まだありません）"]
        head = ["| 書かれ方 | 正しい表記 |" + (" 種類 |" if kind_col else ""), "|---|---|" + ("---|" if kind_col else "")]
        return head + [f"| {a['written']} | {a['correct']} |" + (f" {a.get('kind', '')} |" if kind_col else "") for a in rows]

    for sec, label in SECTION_LABELS.items():
        lines += [f"## {label}", ""]
        if sec == "clients":
            lines += ["### 対応表（書かれ方 → 登録名）", ""] + table(m[sec]["aliases"]) + [""]
        elif sec == "exercises":
            lines += ["### 対応表（書かれ方 → 正式名）", ""] + table(m[sec]["aliases"], kind_col=True) + [""]
        else:
            lines += ["### 語の崩し字", ""] + table(m[sec]["words"]) + [""]
        lines += ["### 規則", ""] + ([f"- {r}" for r in m[sec]["rules"]] or ["（まだありません）"]) + [""]
    return "\n".join(lines)


def same_surname(names):
    """名前ごとに、先頭2字（姓）が同じ他の登録者。括弧の字で区別しないと取り違える相手。"""
    names = [n for n in names if n and not n.endswith("さん")]
    groups = {}
    for n in names:
        groups.setdefault(name_key(n)[:2], []).append(n)
    return {n: [o for o in groups[name_key(n)[:2]] if o != n] for n in names if len(groups[name_key(n)[:2]]) > 1}


def fmt_context(ctx):
    ctx = ctx or {}
    same = same_surname([c.get("name") for c in ctx.get("clients") or []])
    clients = "\n".join(
        f"- {c.get('name')}" + (f"（{c['wu_preset']}）" if c.get("wu_preset") else "")
        + (f"　※同じ姓: {'、'.join(same[c.get('name')])}（括弧の字で区別する）" if c.get("name") in same else "")
        for c in ctx.get("clients") or []
    ) or "（なし）"
    presets = "\n".join(
        f"- {p.get('name')}: " + " → ".join(p.get("items") or []) for p in ctx.get("presets") or []
    ) or "（なし）"
    assets = "、".join(a.get("name", "") for a in ctx.get("train_assets") or []) or "（なし）"
    return clients, presets, assets


DIFF_LABELS = {
    "client_name": "顧客名", "date": "日付", "condition": "体調", "notes": "メモ",
    "train_value": "種目の内容", "train_removed": "削除された種目", "train_added": "追加された種目",
    "train_order": "種目の順番", "block": "セッション詳細", "train_renamed": "種目名",
}
KIND_LABELS = {"client": "顧客名", "exercise": "種目名", "preset": "WUプリセット名", "other": "その他"}


def fmt_diff(d):
    # トレーナーが黄色の枠で明示した訂正（書き方の対応・文章の指摘）は、AI の推測より確かな情報
    if d.get("field") == "alias":
        kind = KIND_LABELS.get(d.get("name"), "その他")
        if d.get("name") == "client" and not d.get("general"):
            return f"【この日だけの顧客名の訂正】「{d.get('ai')}」と読んだ枠は「{d.get('final')}」だった（一般化しない）"
        if d.get("name") == "client":
            return f"【トレーナーの指定（今後も）】顧客名「{d.get('ai')}」と書かれていたら「{d.get('final')}」と読む"
        return f"【トレーナーの指定】{kind}「{d.get('ai')}」と書かれていたら「{d.get('final')}」と読む"
    if d.get("field") == "hint":
        return f"【トレーナーの指摘】{d.get('name') or ''} → {d.get('final')}"
    label = DIFF_LABELS.get(d.get("field"), d.get("field") or "?")
    name = f"「{d['name']}」" if d.get("name") else ""

    def v(x):
        if isinstance(x, list):
            return " → ".join(map(str, x))
        return "（空）" if x in (None, "") else str(x)
    return f"{label}{name}: AI「{v(d.get('ai'))}」→ 正しくは「{v(d.get('final'))}」"


def fmt_memory(memory, recent):
    lines = []
    m = to_v2(memory)
    titles = {"clients": "顧客名の対応表（書かれ方 → 登録名）", "exercises": "種目・プリセットの対応表（書かれ方 → 正式名）",
              "general": "語の崩し字（書かれ方 → 正しい語）"}
    for sec, label in SECTION_LABELS.items():
        rows = m[sec]["words" if sec == "general" else "aliases"]
        rows = [a for a in rows if a.get("written") and a.get("correct")]
        rules = m[sec]["rules"][:SECTION_MAX_RULES[sec]]
        if not rows and not rules:
            continue
        lines.append(f"### {label}")
        if rows:
            lines.append(titles[sec] + ":")
            lines += [f"- 「{a['written']}」→「{a['correct']}」" for a in rows]
        if rules:
            lines.append("規則:")
            lines += [f"- {r}" for r in rules]
    if recent:
        lines.append("直近の訂正（まだ規則にまとめていないもの。同じ書き方が出たら同じように直す）:")
        for f in recent:
            for d in (f.get("diffs") or [])[:10]:
                lines.append("- " + fmt_diff(d))
    return "\n".join(lines) if lines else "（まだ訂正はありません）"


def build_prompt(image_path, ctx, taken_at=None, memory=None, recent=None):
    clients, presets, assets = fmt_context(ctx)
    taken = (taken_at or now_iso())[:10]
    return PROMPT.format(image=image_path, clients=clients, presets=presets, assets=assets, taken=taken,
                         memory=fmt_memory(memory, recent))


def _num(v):
    if v is None or v == "":
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return int(f) if f.is_integer() else f


def _str(v):
    if v is None:
        return None
    s = str(v).strip()
    return s or None


def normalize_result(data):
    """claude の出力を検証し、アプリが読む形に整える。形が違えば ValueError。"""
    if isinstance(data, str):
        data = extract_json(data)
    if not isinstance(data, dict) or not isinstance(data.get("karte"), list):
        raise ValueError("karte 配列がありません")
    out = []
    for k in data["karte"]:
        if not isinstance(k, dict):
            raise ValueError("karte の要素がオブジェクトではありません")
        wu = k.get("warmup") if isinstance(k.get("warmup"), dict) else {}
        changes = []
        for c in wu.get("changes") or []:
            if isinstance(c, dict) and c.get("op") in ("replace", "add", "remove", "modify"):
                changes.append({key: _str(c.get(key)) for key in ("op", "from", "to", "name", "after", "value")})
        training = []
        for t in k.get("training") or []:
            if not isinstance(t, dict) or not _str(t.get("name")):
                continue
            sets = []
            for s in t.get("sets") or []:
                if isinstance(s, dict):
                    row = {"kg": _num(s.get("kg")), "reps": _num(s.get("reps")), "sets": _num(s.get("sets"))}
                    if any(v is not None for v in row.values()):
                        sets.append(row)
            training.append({"name": _str(t["name"]), "sets": sets, "text": _str(t.get("text"))})
        date = _str(k.get("date"))
        if date:
            try:
                date = datetime.strptime(date, "%Y-%m-%d").strftime("%Y-%m-%d")
            except ValueError:
                date = None
        out.append({
            "client_name": _str(k.get("client_name")),
            "client_confidence": "low" if k.get("client_confidence") == "low" else "high",
            "date": date,
            "condition": _str(k.get("condition")),
            "warmup": {"preset": _str(wu.get("preset")), "changes": changes},
            "training": training,
            "notes": _str(k.get("notes")),
            "uncertain": [s for s in (_str(u) for u in k.get("uncertain") or []) if s],
        })
    return {"karte": out}


def extract_json(text):
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else ""
        text = text.rsplit("```", 1)[0]
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        raise ValueError("JSON が見つかりません")
    return json.loads(text[start:end + 1])


class NotLoggedIn(RuntimeError):
    pass


def claude_cmd():
    # Windows では claude.exe（公式のインストーラ）か claude.cmd（npm）のどちらか。PATH から探す
    return os.environ.get("CLAUDE_CMD") or shutil.which("claude") or ("claude.cmd" if os.name == "nt" else "claude")


def call_claude(prompt, schema, workdir):
    """claude -p をサブスクのログインで実行し、スキーマどおりの JSON を返す。"""
    cmd = [
        claude_cmd(), "-p",
        "--output-format", "json",
        "--json-schema", json.dumps(schema, ensure_ascii=False),
        "--allowedTools", "Read",
        "--strict-mcp-config",
    ]
    if os.environ.get("CLAUDE_MODEL"):
        cmd += ["--model", os.environ["CLAUDE_MODEL"]]
    # プロンプトは標準入力で渡す（Windows のコマンドライン長・引用符の問題を避ける）
    proc = run_with_timeout(cmd, prompt, workdir, int(os.environ.get("CLAUDE_TIMEOUT_SEC", "300")))
    if proc.returncode != 0:
        result = _result_text(proc.stdout)
        msg = (proc.stderr or "").strip()[-400:] + " " + (result or (proc.stdout or "").strip()[-400:])
        if is_auth_error(msg):
            raise NotLoggedIn(login_message(result or msg))
        raise RuntimeError(f"claude が失敗しました: {(result or msg).strip()[:400]}")
    out = json.loads(proc.stdout)
    if out.get("is_error"):
        if is_auth_error(str(out.get("result"))):
            raise NotLoggedIn(login_message(str(out.get("result"))))
        raise RuntimeError(f"claude がエラーを返しました: {str(out.get('result'))[:400]}")
    return out.get("structured_output") or out.get("result") or ""


# ログインが切れた・認証できないときの claude の言い方（写真の問題ではないので、ジョブをエラーにしない）
AUTH_ERROR_MARKERS = ("not logged in", "/login", "failed to authenticate", "oauth", "authentication_error",
                      "invalid api key", "invalid bearer token", "token has expired")


def is_auth_error(text):
    t = str(text or "").lower()
    return any(m in t for m in AUTH_ERROR_MARKERS)


def login_message(detail):
    how = ("CLAUDE_CODE_OAUTH_TOKEN が期限切れか無効です。claude setup-token で作り直して .env に入れてください"
           if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") else
           "ノートPC で claude を起動して /login してください（再発防止は README の「ログイン切れを防ぐ」）")
    return f"Claude Code のログインが切れています。{how}（{str(detail).strip()[:160]}）"


def _result_text(stdout):
    """--output-format json の出力から result だけを取り出す（取れなければ None）。"""
    try:
        out = json.loads(stdout or "")
        return str(out.get("result")) if isinstance(out, dict) and out.get("result") else None
    except ValueError:
        return None


class Completed:
    def __init__(self, returncode, stdout, stderr):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


def run_with_timeout(cmd, input_text, cwd, timeout):
    """コマンドを実行し、時間切れなら子プロセスごと終わらせる。
    subprocess.run(timeout=…) は直接の子しか止めず、孫プロセスが出力をつかんだままだと待ち続けて固まるため。"""
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         text=True, encoding="utf-8", errors="replace", cwd=cwd, **kw)
    try:
        out, err = p.communicate(input_text, timeout=timeout)
        return Completed(p.returncode, out, err)
    except subprocess.TimeoutExpired:
        kill_tree(p)
        try:
            p.communicate(timeout=10)
        except (subprocess.TimeoutExpired, OSError, ValueError):
            pass
        raise RuntimeError(f"claude -p が {timeout} 秒で終わらなかったため止めました")


def kill_tree(p):
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True, timeout=30)
        else:
            os.killpg(p.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        p.kill()
    except OSError:
        pass


def run_claude(image_path, ctx, workdir, taken_at=None, memory=None, recent=None):
    prompt = build_prompt(image_path, ctx, taken_at, memory, recent)
    return normalize_result(call_claude(prompt, OUTPUT_SCHEMA, workdir))


def process(sb, job):
    attempts = (job.get("attempts") or 0) + 1
    job = sb.update_job(job, {"attempts": attempts})
    log(f"読み取り開始 {job['id']}（{job.get('filename') or '写真'}）")
    workdir = tempfile.mkdtemp(prefix="karte-ocr-")
    try:
        ext = os.path.splitext(job["image_path"])[1] or ".jpg"
        image = os.path.join(workdir, "page" + ext)
        with open(image, "wb") as f:
            f.write(sb.job_image(job))
        ctx = job.get("context") or {}
        remember_clients(ctx)
        an = anonymizer(c.get("name") for c in ctx.get("clients") or [] if isinstance(c, dict))
        memory, recent = load_learning(sb)
        memory, recent = an.deanon(memory), an.deanon(recent)  # Vault の ID を、プロンプトに入れる前に名前へ戻す
        last = None
        for _ in range(MAX_ATTEMPTS):
            try:
                result = run_claude(image, ctx, workdir, job.get("taken_at"), memory, recent)
                break
            except (ValueError, json.JSONDecodeError) as e:
                last = e  # 出力の形が崩れたときだけ再試行する
        else:
            raise RuntimeError(f"読み取り結果の形式が不正です: {last}")
        # 写真はまだ消さない：訂正があれば学習に使う（訂正が無ければ取り込み後に api/feedback が消す）
        sb.update_job(job, {"status": "done", "result": result, "error": None, "processed_at": now_iso()})
        log(f"完了 {job['id']}：{len(result['karte'])}件")
    except NotLoggedIn:
        sb.update_job(job, {"status": "queued", "attempts": attempts - 1})  # 写真の問題ではないので待ちに戻す
        raise
    except Exception as e:  # noqa: BLE001 — ジョブ単位で記録して次へ進む
        sb.update_job(job, {"status": "error", "error": str(e)[:500], "processed_at": now_iso()})
        log(f"エラー {job['id']}：{e}")
        sb.heartbeat("idle", error=f"読み取りに失敗：{e}")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def load_learning(sb):
    """読み取りプロンプトに入れる学習内容（最新版の読み癖＋まだまとめていない直近の訂正）。Vault のまま（ID のまま）返す。"""
    try:
        memory = sb.latest_memory()
        return memory, sb.recent_feedback(memory, RECENT_FEEDBACK)
    except (urllib.error.URLError, RuntimeError) as e:
        log(f"学習内容を読めませんでした（読み取りは続けます）：{e}")
        return None, []


_ALIAS = {"type": "object", "properties": {"written": {"type": "string"}, "correct": {"type": "string"}},
          "required": ["written", "correct"]}
_RULES = {"type": "array", "items": {"type": "string"}}
MEMORY_SCHEMA = {
    "type": "object",
    "properties": {
        "clients": {"type": "object", "properties": {"aliases": {"type": "array", "items": _ALIAS}, "rules": _RULES},
                    "required": ["aliases", "rules"]},
        "exercises": {"type": "object", "properties": {
            "aliases": {"type": "array", "items": {
                "type": "object",
                "properties": {"written": {"type": "string"}, "correct": {"type": "string"},
                               "kind": {"type": "string", "enum": ["exercise", "preset"]}},
                "required": ["written", "correct", "kind"]}},
            "rules": _RULES}, "required": ["aliases", "rules"]},
        "general": {"type": "object", "properties": {"words": {"type": "array", "items": _ALIAS}, "rules": _RULES},
                    "required": ["words", "rules"]},
    },
    "required": ["clients", "exercises", "general"],
}

CONSOLIDATE_PROMPT = """あなたは、パーソナルジムのトレーナーの手書きノートを読み取る AI の「読み癖ノート」を管理する係です。
読み取り AI が出した下書きを、トレーナーが訂正しました。写真・AI の読み取り・訂正後の内容を見比べて、
次回から同じ間違いをしないための読み癖ノートを更新してください。

## 読み癖ノートの形（3つに分ける）
- clients（① 顧客）: aliases は「書かれ方 → 登録名」。rules は人の見分け方（字の形・括弧の字・書く位置）。
- exercises（② 種目・数値）: aliases は「書かれ方 → 正式名」（kind は exercise か preset）。rules は種目・重量・回数・記号（↔ など）の読み方。
- general（③ 読みの一般規則）: words は短い語の崩し字だけ（例:「風部」→「風邪」）。rules はページ・枠・日付・体調メモなどの読み方。

## 手順
1. 下の各ケースについて、写真（Read ツールで開く）を見て、なぜ読み間違えたかを確かめる。
   字の形の癖（例:「7」と「1」が似ている、「バ」の濁点が薄い）、略記（例:「SQ」＝スクワット）、書く位置の決まりなどを見つける。
2. 書かれ方と正しい表記が1対1で決まるもの（略記・崩し字・綴り違い）は、該当する区分の対応表に入れる。
3. それ以外の傾向は、該当する区分の rules に、読み取り AI がそのまま守れる具体的な指示として短い日本語で書く。
   読み取り AI の出力項目は client_name / date / condition / warmup(preset, changes) / training(name, sets[kg, reps, sets], text) / notes / uncertain。規則で項目に触れるときはこの名前を使う。
4. 単なる内容の追記（AI の読み違いではなく、トレーナーが後から書き足しただけ）は学習しない。
5. 【トレーナーの指定】（書き方の対応）は必ず対応表に入れる。【トレーナーの指摘】（文章）は、写真と見比べて、次回から守れる一般的な規則に直して rules に入れる。どちらも推測より優先する。

## してはいけないこと（厳守）
- **顧客名の訂正は、その日のその枠だけのもの。** 「顧客名: AI「X」→ 正しくは「Y」」や【この日だけの顧客名の訂正】から、
  clients.aliases に「X → Y」を作らない。「X と書かれていたら常に Y」という規則も作らない。
  代わりに、なぜ見間違えたか（字の形の見分け方）だけを clients.rules に書いてよい。
  clients.aliases に新しく入れてよいのは【トレーナーの指定（今後も）】だけ。
- 登録名（下の顧客一覧）を、別の登録名に変える対応表・規則を作らない。登録名どうしで連鎖する対応表（A→B と B→C）も作らない。
- 同じ姓の登録者がいる場合、括弧の無い姓・括弧の中が読めない姓を、どちらか1人に決める対応表・規則を作らない（その場合は uncertain に出す、と書く）。
- 文や句の言い換え（例:「このまま」→「まあまあ」、長い文の訂正）は words に入れない。普通の言葉が常に置き換わってしまうため。
  必要なら「どういう形のときに何と読むか」を rules に書く。
- 空欄のときの値（自重なら 0kg・8回・3セット など）を規則にしない。既定値はアプリが種目ごとに補う。読み取り AI には「書かれていない値は null」とだけ伝える。
- 「uncertain に挙げない」は、個別の規則に繰り返し書かない（読み取り AI は、対応表・規則で解決したことを uncertain に入れない決まりになっている）。

## 忘れないためのルール（厳守）
- 既存の rules と対応表は、上の「してはいけないこと」に当たるもの以外、新しい訂正と矛盾しない限り**すべてそのまま残す**。言い換えて短くまとめるのはよいが、意味を落とさない。
- 新しい訂正と矛盾する古い規則だけ、新しい内容に置き換える。
- rules の上限は clients {max_clients} 件・exercises {max_exercises} 件・general {max_general} 件。似た規則は1つにまとめる。例は1〜2個に減らしてよい。

## 登録済みの顧客
{clients}

## 既存の読み癖
{memory}

## 今回の訂正
{cases}
"""


def fmt_case(i, fb, image):
    draft = json.dumps(fb.get("draft") or {}, ensure_ascii=False)
    final = json.dumps(fb.get("final") or {}, ensure_ascii=False)
    diffs = "\n".join("  - " + fmt_diff(d) for d in fb.get("diffs") or [])
    img = f"写真: {image}" if image else "写真: （残っていない。テキストだけで判断する）"
    return f"### ケース{i}\n{img}\nAI の読み取り: {draft}\n訂正後: {final}\n差分:\n{diffs}"


def explicit_aliases(feedback):
    """黄色の枠でトレーナーが指定した「書かれ方 → 正しい表記」。要約の結果に関係なく、必ず対応表に入れる。
    顧客名は「次回からも」を選んだもの（general）だけ。その日だけの訂正は対応表に入れない。"""
    out = []
    for fb in feedback:
        for d in fb.get("diffs") or []:
            if d.get("field") == "alias" and _str(d.get("ai")) and _str(d.get("final")):
                kind = d.get("name") if d.get("name") in KIND_LABELS else "other"
                if kind == "client" and not d.get("general"):
                    continue
                out.append({"written": _str(d["ai"]), "correct": _str(d["final"]), "kind": kind})
    return out


def _clean_rules(rules, limit):
    return [r.strip() for r in rules or [] if isinstance(r, str) and r.strip()][:limit]


def _alias_key(written):
    return name_key(written)


def merge_memory(old, new, allowed_clients=()):
    """取りこぼし防止：対応表は和集合（同じ書かれ方は新しい方を採用）、規則は全体で激減したら採用しない。
    顧客の対応表は、既にあるものと allowed_clients（トレーナーが「次回からも」と指定したもの）だけを入れる。"""
    old, new = to_v2(old), to_v2(new)
    out = empty_memory()
    old_n = len(all_rules(old))
    for sec in SECTION_LABELS:
        out[sec]["rules"] = _clean_rules(new[sec]["rules"], SECTION_MAX_RULES[sec])
    new_n = len(all_rules(out))
    if old_n and new_n < max(1, int(old_n * 0.7)):
        raise ValueError(f"規則が {old_n} 件から {new_n} 件に減ったため、忘れている可能性があるので採用しません")

    def union(rows_old, rows_new, kinds=None):
        merged = {}
        for a in list(rows_old) + list(rows_new):
            if not isinstance(a, dict) or not _str(a.get("written")) or not _str(a.get("correct")):
                continue
            w, c = a["written"].strip(), a["correct"].strip()
            if w == c:
                continue
            row = {"written": w, "correct": c}
            if kinds:
                row["kind"] = a.get("kind") if a.get("kind") in kinds else kinds[0]
            merged[(row.get("kind"), _alias_key(w))] = row
        return list(merged.values())

    allowed = {_alias_key(a["written"]): a for a in allowed_clients}
    old_keys = {_alias_key(a["written"]) for a in old["clients"]["aliases"]}
    new_clients = [a for a in new["clients"]["aliases"]
                   if isinstance(a, dict) and _str(a.get("written")) and (_alias_key(a["written"]) in old_keys or _alias_key(a["written"]) in allowed)]
    out["clients"]["aliases"] = union(old["clients"]["aliases"], new_clients + list(allowed.values()))
    out["exercises"]["aliases"] = union(old["exercises"]["aliases"], new["exercises"]["aliases"], kinds=("exercise", "preset"))
    out["general"]["words"] = union(old["general"]["words"], new["general"]["words"])
    return out


def looks_like_sentence(written, correct):
    """短い語の崩し字ではなく、文や句の言い換えに見えるもの（普通の言葉が常に置き換わってしまう）。
    正しい表記の補足（「kg（スタート重量の印）」の括弧書き）は長さに数えない。"""
    w, c = str(written), str(correct)
    core = re.sub(r"[（(][^）)]*[）)]", "", c)
    return len(core) >= 10 or len(w) >= 8 or bool(re.search(r"[？?。]|\D\.\d|[（(].*[)）]", w))


def bare_surname(written):
    """「工藤さん」「工藤」のように括弧の字が無い書かれ方なら、その姓の部分。括弧があれば None。"""
    w = name_key(written).replace("さん", "")
    return None if re.search(r"[(（\[［]", w) else w


def validate_memory(m, registered):
    """読み癖を保存する前の確認（Tools/karte-lint/check_memory.py と同じ観点）。
    顧客の取り違えにつながる対応表は取り除き、取り除いた理由の一覧を返す。m は実名に戻した状態で渡す。"""
    m = to_v2(m)
    names = {name_key(n) for n in registered if n and not str(n).endswith("さん")}
    dropped = []
    rows = m["clients"]["aliases"]
    written_to = {}
    for a in rows:
        w = _alias_key(a["written"])
        if w in names and w != name_key(a["correct"]):
            continue   # 登録名→別の登録名は下で取り除くので、連鎖の判定に使わない
        written_to.setdefault(w, set()).add(name_key(a["correct"]))
    keep = []
    for a in rows:
        w, c = _alias_key(a["written"]), name_key(a["correct"])
        reason = None
        if w in names and w != c:
            reason = "登録名を別の登録名に変える"
        elif names and c not in names:
            reason = "正しい表記が登録名ではない"
        elif c in written_to and c not in written_to[c]:
            reason = "対応表が連鎖している"
        elif len(written_to.get(w, ())) > 1:
            reason = "同じ書かれ方に正解が複数ある"
        else:
            s = bare_surname(a["written"])
            if s and len(s) <= 3 and len([n for n in names if n.startswith(s[:2])]) > 1:
                reason = "同じ姓が複数いるのに、括弧の無い姓を1人に決めている"
        if reason:
            dropped.append(f"顧客「{a['written']}」→「{a['correct']}」：{reason}")
        else:
            keep.append(a)
    m["clients"]["aliases"] = keep
    words = []
    for a in m["general"]["words"]:
        if looks_like_sentence(a["written"], a["correct"]):
            dropped.append(f"語「{a['written']}」→「{a['correct']}」：文や句の言い換え（普通の言葉が常に置き換わる）")
        else:
            words.append(a)
    m["general"]["words"] = words
    return m, dropped


class LearningBlocked(ValueError):
    """新しい版に整合性の問題があるため、版を上げずに止めた（訂正は残るので、直してから学習し直す）。"""


def lint_memory(m, registered):
    """Vault の Tools/karte-lint/check_memory.py と同じ観点の検査。問題の一覧（文字列）を返す。m は実名に戻した状態で渡す。
    validate_memory で取り除いた後に残るものを見る最後の確認。"""
    m = to_v2(m)
    names = {name_key(n) for n in registered if n and not str(n).endswith("さん")}
    clients = m["clients"]["aliases"]
    to = {}
    for a in clients:
        to.setdefault(_alias_key(a["written"]), set()).add(name_key(a["correct"]))
    issues = []
    for w, cs in to.items():
        if len(cs) > 1:
            issues.append(f"[重複] 顧客「{w}」の正解が複数")
        for c in cs:
            if w in names and w != c:
                issues.append(f"[登録名→別人] 顧客「{w}」→「{c}」")
            if c in to and c not in to[c] and c != w:
                issues.append(f"[連鎖] 顧客「{w}」→「{c}」→…")
            ws = w.replace("さん", "").split("(")[0]
            if ws[:2] != c[:2] and any(n[:2] == ws[:2] and n != c for n in names if len(n) >= 3):
                issues.append(f"[実在する姓を別人へ] 顧客「{w}」→「{c}」")
            if names and c not in names:
                issues.append(f"[未登録名] 顧客「{w}」の正解「{c}」が登録名でない")
    for a in m["general"]["words"]:
        w, c = a["written"], a["correct"]
        hira = sum("ぁ" <= ch <= "ゟ" for ch in w)
        if hira >= len(w) * 0.6 and len(w) >= 3:
            issues.append(f"[一般語の疑い] 「{w}」→「{c}」")
        if len(c) >= 12:
            issues.append(f"[一回限りの疑い] 「{w}」→「{c}」")
    return list(dict.fromkeys(issues))


def fmt_memory_for_learning(m):
    m = to_v2(m)
    out = []
    for sec, label in SECTION_LABELS.items():
        out.append(f"### {sec}（{label}）")
        rows = m[sec]["words" if sec == "general" else "aliases"]
        out.append(("words:" if sec == "general" else "aliases:"))
        out += [f"- 「{a['written']}」→「{a['correct']}」" + (f"({a.get('kind')})" if sec == "exercises" else "") for a in rows] or ["（なし）"]
        out.append("rules:")
        out += [f"- {r}" for r in m[sec]["rules"]] or ["（なし）"]
    return "\n".join(out)


def registered_clients(sb, an):
    """学習の確認に使う登録名。このPCが覚えた一覧に、Vault のカルテフォルダ名（ID なら名前に戻す）を足す。
    写真がまだ届いていない（一覧が空の）ときでも、登録名→別人などの確認が効くようにする。「〜さん」のフォルダは登録名ではないので除く。"""
    names = set(an.names or known_clients())
    try:
        for d in sb.list_dir(sb.vault, "Karte/カルテ"):
            n = an.deanon(d.get("name") or "") if isinstance(d, dict) and d.get("type") == "dir" else ""
            if n and not n.endswith("さん") and not TOKEN_RE.fullmatch(name_key(n)):
                names.add(n)
    except (urllib.error.URLError, RuntimeError) as e:
        log(f"カルテのフォルダ一覧を読めませんでした（このPCの顧客一覧だけで確認します）：{e}")
    return sorted(names)


def consolidate(sb):
    """まだ学習に回っていない訂正を写真と見比べ、読み癖ノートの新しい版を作る。
    Vault の読み癖と訂正ログは ID のまま。ここで名前に戻して学習し、保存する前に ID に戻す。"""
    stored = sb.latest_memory() or empty_memory()
    pending = sb.pending_feedback(stored, CONSOLIDATE_BATCH)
    if not pending:
        return False
    an = anonymizer()
    old = an.deanon(to_v2(stored))
    pending_real = an.deanon(pending)
    registered = registered_clients(sb, an)
    jobs = {j["id"]: j for j in sb.list_jobs()}
    workdir = tempfile.mkdtemp(prefix="karte-learn-")
    try:
        cases = []
        for i, fb in enumerate(pending_real, 1):
            job, image = jobs.get(fb.get("job_id")), None
            if job and job.get("image_path"):
                try:
                    image = os.path.join(workdir, f"case{i}" + (os.path.splitext(job["image_path"])[1] or ".jpg"))
                    with open(image, "wb") as f:
                        f.write(sb.job_image(job))
                except (urllib.error.URLError, RuntimeError):
                    image = None
            cases.append(fmt_case(i, fb, image))
        same = same_surname(registered)
        prompt = CONSOLIDATE_PROMPT.format(
            max_clients=SECTION_MAX_RULES["clients"], max_exercises=SECTION_MAX_RULES["exercises"],
            max_general=SECTION_MAX_RULES["general"],
            clients="\n".join(f"- {n}" + (f"（同じ姓: {'、'.join(same[n])}）" if n in same else "") for n in registered) or "（不明）",
            memory=fmt_memory_for_learning(old),
            cases="\n\n".join(cases),
        )
        log(f"学習開始：訂正 {len(pending)} 件")
        new = call_claude(prompt, MEMORY_SCHEMA, workdir)
        if isinstance(new, str):
            new = extract_json(new)
        allowed = [a for a in explicit_aliases(pending_real) if a["kind"] == "client"]
        merged = merge_memory(old, new, allowed_clients=allowed)
        others = [a for a in explicit_aliases(pending_real) if a["kind"] != "client"]
        ex = {(a.get("kind"), _alias_key(a["written"])): a for a in merged["exercises"]["aliases"]}
        for a in others:
            if a["kind"] in ("exercise", "preset"):
                ex[(a["kind"], _alias_key(a["written"]))] = {"written": a["written"], "correct": a["correct"], "kind": a["kind"]}
        merged["exercises"]["aliases"] = list(ex.values())
        merged["general"]["words"] = merged["general"]["words"] + [
            {"written": a["written"], "correct": a["correct"]} for a in others if a["kind"] == "other"
            and not any(_alias_key(w["written"]) == _alias_key(a["written"]) for w in merged["general"]["words"])]
        merged, dropped = validate_memory(merged, registered)
        for d in dropped:
            log(f"学習の確認で取り除きました：{d}")
        # check_memory.py 相当の最終確認。前の版に無かった問題が残っていれば、版を上げずに止めて知らせる
        # （前の版から持ち越した問題では止めない。止めると学習が永久に進まなくなるため）
        before = set(lint_memory(old, registered))
        new_issues = [i for i in lint_memory(merged, registered) if i not in before]
        if new_issues:
            for i in new_issues:
                log(f"学習の確認で問題：{i}")
            raise LearningBlocked(f"読み癖の新しい版に問題が {len(new_issues)} 件あるため、版を上げませんでした（"
                                  + "、".join(an.anon(new_issues)[:3]) + (" ほか" if len(new_issues) > 3 else "") + "）")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    version = (stored.get("version") or 0) + 1
    upto = pending[-1]["_name"]
    saved = dict(an.anon(merged), version=version, format=2, created_at=now_iso(),
                 feedback_count=(stored.get("feedback_count") or 0) + len(pending), last_feedback=upto)
    if an.enabled and an.names and any(n in json.dumps(saved, ensure_ascii=False) for n in an.names):
        raise ValueError("読み癖に顧客の実名が残っているため保存しません（KARTE_ID_SECRET と顧客一覧を確認してください）")
    sb.save_memory(saved)
    # 学習に使い終わった写真を消す（その写真の訂正がすべて学習済みのものだけ）
    left = sb.feedback_names(upto)
    for job in jobs.values():
        if job.get("status") == "feedback" and not any(job["id"] in n for n in left):
            sb.delete_job(job)
    n_rules, n_alias = len(all_rules(saved)), len(flat_aliases(saved))
    log(f"学習完了：読み癖 v{version}（規則 {n_rules} 件・対応表 {n_alias} 件" + (f"・取り除いた対応 {len(dropped)} 件" if dropped else "") + "）")
    return True


def cleanup(sb):
    """訂正の報告が来ないまま残った写真を期限で消し、空になった inbox ブランチは履歴ごと作り直す。"""
    now = datetime.now(timezone.utc)
    stale = []
    for j in sb.list_jobs():
        if j.get("status") == "imported" and (parse_iso(j.get("imported_at")) or now) < now - timedelta(days=IMPORTED_KEEP_DAYS):
            stale.append(j)
        elif j.get("status") == "feedback" and (parse_iso(j.get("processed_at")) or now) < now - timedelta(days=FEEDBACK_KEEP_DAYS):
            stale.append(j)
    for job in stale:
        sb.delete_job(job)
    if stale:
        log(f"期限切れの写真 {len(stale)} 件を削除しました")
    sb.reset_inbox_if_idle()


def make_store():
    repo = os.environ.get("GITHUB_REPO") or DEFAULT_REPO
    vault = (repo, os.environ.get("VAULT_BRANCH") or "main")
    inbox = (os.environ.get("INBOX_REPO") or repo, os.environ.get("INBOX_BRANCH") or "karte-inbox")
    return GitHubStore(os.environ["GITHUB_TOKEN"], vault, inbox,
                       os.environ.get("GITHUB_API_URL") or "https://api.github.com",
                       float(os.environ.get("KARTE_RETRY_SEC", "0.4")))


def check_env():
    if os.environ.get("ANTHROPIC_API_KEY"):
        sys.exit("ANTHROPIC_API_KEY が設定されています。API 課金になるため起動しません。環境変数から削除してください。")
    if not os.environ.get("GITHUB_TOKEN"):
        sys.exit("GITHUB_TOKEN が .env にありません（.env.example を参照）")
    if not os.environ.get("KARTE_ID_SECRET"):
        # 単体で使うとき（匿名ID化の前）は顧客名のまま動く。入れるならスマホの設定と同じ値にし、migrate_vault.py で移し替える
        log("KARTE_ID_SECRET が無いので、顧客名は匿名IDにせずそのまま扱います")
    sb = make_store()
    if sb.inbox == sb.vault:
        sys.exit("INBOX_BRANCH が Vault のブランチと同じです。使い捨てブランチ（例: karte-inbox）を指定してください。")
    if not shutil.which(claude_cmd()):
        sys.exit(f"{claude_cmd()} が見つかりません。Claude Code をインストールしてください。")


CHECK_PROMPT = """これは動作確認です。写真はありません。karte に空の配列を入れた JSON だけを返してください。"""


def self_check():
    """環境の確認。1項目ずつ [OK]/[NG] を表示し、すべて OK なら True を返す。"""
    ok = True

    def line(good, msg):
        nonlocal ok
        ok = ok and good
        print(("[OK] " if good else "[NG] ") + msg, flush=True)

    api_key = bool(os.environ.get("ANTHROPIC_API_KEY"))
    line(not api_key, "ANTHROPIC_API_KEY は未設定（サブスクの枠で動きます）" if not api_key else
         "ANTHROPIC_API_KEY が設定されています。API 課金になるため使いません（環境変数から外してください）")

    cmd = shutil.which(claude_cmd())
    line(bool(cmd), f"Claude Code: {cmd}" if cmd else
         "claude が見つかりません。Claude Code をインストールしてください（見つかる場所に PATH を通す）")

    secret = os.environ.get("KARTE_ID_SECRET")
    line(True, "KARTE_ID_SECRET（顧客の匿名IDの鍵）があります。スマホの設定にも同じ値が入っていること" if secret else
         "KARTE_ID_SECRET は未設定：顧客名は匿名IDにせずそのまま扱います（スマホの「匿名IDの鍵」も空欄にしておく）")
    n_known = len(known_clients())
    line(True, f"このPCが知っている顧客 {n_known} 人（写真が届くたびに更新）" if n_known else
         "このPCが知っている顧客はまだいません（最初の写真が届くと覚えます）")

    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        line(False, "GITHUB_TOKEN が .env にありません（.env.example を参照）")
        return False
    sb = make_store()
    if sb.inbox == sb.vault:
        line(False, "INBOX_BRANCH が Vault のブランチと同じです。使い捨てブランチ（例: karte-inbox）を指定してください")
        return False
    repo, branch = sb.vault
    try:
        status, data = sb.call("GET", f"/repos/{repo}")
        if status == 200:
            perms = (data or {}).get("permissions")
            if perms is not None and not perms.get("push"):
                line(False, f"GitHub: {repo} は読めますが、書き込み権限がありません（トークンの Contents を Read and write にしてください）")
            else:
                line(True, f"GitHub: {repo} に接続できました" + ("" if perms is not None else "（書き込み権限は確認できませんでした）"))
        elif status in (401, 403):
            line(False, f"GitHub: トークンが使えません（{status}）。期限切れ・権限不足・値の貼り間違いのいずれかです")
        elif status == 404:
            line(False, f"GitHub: {repo} が見えません。トークンの対象リポジトリに含まれていないか、リポジトリ名が違います")
        else:
            line(False, f"GitHub: 予期しない応答です（{status}）")
        if status == 200:
            st, _ = sb.call("GET", f"/repos/{repo}/branches/{sb._enc(branch)}")
            line(st == 200, f"Vault のブランチ {branch}" + (" があります" if st == 200 else " が見つかりません（VAULT_BRANCH を確認）"))
    except urllib.error.URLError as e:
        line(False, f"GitHub に接続できません：{e}")
    if not cmd or api_key:
        return False
    workdir = tempfile.mkdtemp(prefix="karte-check-")
    try:
        result = normalize_result(call_claude(CHECK_PROMPT, OUTPUT_SCHEMA, workdir))
        line(result == {"karte": []}, "claude -p の呼び出し（サブスクのログインで動作）" if result == {"karte": []}
             else f"claude -p の返答が想定と違います：{result}")
    except NotLoggedIn as e:
        line(False, str(e))
    except subprocess.TimeoutExpired:
        line(False, "claude -p が時間内に終わりませんでした（ログイン画面で止まっていないか確認）")
    except (RuntimeError, ValueError, json.JSONDecodeError) as e:
        line(False, f"claude -p の呼び出しに失敗：{e}")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    return ok


def watchdog_check():
    """watchdog.ps1 から5分ごとに呼ばれる。カルテの画面から再開の依頼があれば、依頼を消して RESTART_EXIT を返す
    （再起動は watchdog.ps1 が行う）。依頼が無い・確認できない（ネットが切れているなど）ときは 0。claude は呼ばない。"""
    if not os.environ.get("GITHUB_TOKEN"):
        return 0
    sb = make_store()
    if sb.inbox == sb.vault:
        return 0
    try:
        req = sb.take_restart_request()
    except (urllib.error.URLError, RuntimeError, OSError):
        return 0  # 次の巡回でもう一度見る
    if req is None:
        return 0
    log(f"カルテの画面から再開の依頼がありました（{req.get('requested_at') or '時刻不明'}）。ワーカーを再起動します")
    return RESTART_EXIT


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="溜まっている分だけ処理して終了")
    ap.add_argument("--check", action="store_true", help="環境の確認だけ行って終了")
    ap.add_argument("--watchdog", action="store_true", help="再開の依頼を確認して終了（依頼があれば終了コード 10）")
    args = ap.parse_args()
    load_env()
    if args.check:
        sys.exit(0 if self_check() else 1)
    if args.watchdog:
        sys.exit(watchdog_check())
    check_env()
    sb = make_store()
    poll = int(os.environ.get("POLL_SEC", "30"))
    learn_retry_at = learn_check_at = 0
    login_lost = False
    log("ocr-worker 起動" + ("（--once）" if args.once else f"（{poll}秒ごとに確認）"))
    sb.heartbeat("idle", force=True)
    while True:
        try:
            sb.heartbeat("idle")
            sb.release_stale()
            worked = False
            while True:
                job = sb.claim_next()
                if not job:
                    break
                process(sb, job)
                worked = True
                if login_lost:
                    log("Claude Code のログインが戻りました。読み取りを再開します")
                    login_lost = False
            # 読み取り待ちが無いときに学習する（読み取りを優先）。失敗したら30分は再挑戦しない
            if worked or args.once or time.time() >= learn_check_at:
                learn_check_at = time.time() + LEARN_CHECK_SEC
                while time.time() >= learn_retry_at:
                    # 読み取り待ちの写真があれば、学習より先にそちらをやる
                    if any(j.get("status") == "queued" for j in sb.list_jobs()):
                        break
                    try:
                        sb.heartbeat("learning")
                        if not consolidate(sb):
                            break
                    except NotLoggedIn:
                        raise
                    except (ValueError, RuntimeError, json.JSONDecodeError) as e:
                        what = "学習を保留" if isinstance(e, LearningBlocked) else "学習に失敗"
                        log(f"{what}しました（訂正は残っているので30分後にやり直します）：{e}")
                        sb.heartbeat("idle", error=f"{what}：{e}")
                        learn_retry_at = time.time() + 1800
                        break
                    finally:
                        sb.heartbeat("idle")
                cleanup(sb)
        except NotLoggedIn as e:
            # 写真はエラーにせず待たせたまま、ログインが戻るのを待つ（終了して再起動を繰り返すと、写真を取っては戻すだけになる）
            if args.once:
                sb.heartbeat("login_required", error=str(e))
                sys.exit(str(e))
            if not login_lost:
                log(f"{e}。{LOGIN_RETRY_SEC // 60}分ごとに確認します")
            login_lost = True
            sb.heartbeat("login_required", error=str(e))
            time.sleep(LOGIN_RETRY_SEC)
            load_env()  # .env の CLAUDE_CODE_OAUTH_TOKEN を入れ直していれば、再起動しなくても使う
            continue
        except urllib.error.URLError as e:
            log(f"GitHub に接続できません：{e}")
        except RuntimeError as e:  # GitHub の一時的なエラーや書き込みの競合：次の巡回でやり直す
            log(f"GitHub の処理に失敗しました（次の巡回でやり直します）：{e}")
        except Exception as e:  # noqa: BLE001 — 想定外のエラーでもワーカーは止めない（止まると写真が溜まり続ける）
            log(f"想定外のエラー（次の巡回でやり直します）：{type(e).__name__}: {e}")
            sb.heartbeat("idle", error=f"{type(e).__name__}: {e}")
        if args.once:
            log("処理待ちはありません。終了します")
            return
        time.sleep(poll)


if __name__ == "__main__":
    main()
