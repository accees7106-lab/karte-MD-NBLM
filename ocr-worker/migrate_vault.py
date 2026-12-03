"""Vault の顧客の実名を匿名ID に置き換える（1回だけ使う移行スクリプト）。

使い方（ノートPC で。.env に KARTE_ID_SECRET が入っていること）:
    python migrate_vault.py <Vault の作業コピー>            # 何が変わるかを表示するだけ
    python migrate_vault.py <Vault の作業コピー> --apply    # 実際に書き換える（git mv で履歴を残す）

やること:
  - Karte/カルテ/<名前>/YYYYMMDD_<名前>.md → Karte/カルテ/<ID>/YYYYMMDD_<ID>.md（本文の名前も ID に）
  - Karte/訂正ログ/**/*.json、Karte/読み癖/（memory.json・読み癖.md・履歴/）の名前を ID に
  - memory.json を3分割（format 2）に直し、取り違えにつながる対応表を取り除く
  - 実名の一覧を known-clients.json（このPCだけ。Git に入れない）に保存する
書き換えたあとのコミットとプッシュは手で行う（内容を確かめてから）。
"""
import argparse
import json
import os
import subprocess
import sys

import worker as w

KARTE = os.path.join("Karte", "カルテ")
TEXT_DIRS = [os.path.join("Karte", "訂正ログ"), os.path.join("Karte", "読み癖")]


def registered_names(vault):
    names = set(w.known_clients())
    base = os.path.join(vault, KARTE)
    if os.path.isdir(base):
        names |= {d for d in os.listdir(base) if os.path.isdir(os.path.join(base, d)) and not w.TOKEN_RE.fullmatch(d)}
    try:
        with open(os.path.join(vault, w.MEMORY_FILE), encoding="utf-8") as f:
            m = w.to_v2(json.load(f))
        names |= {a["correct"] for a in m["clients"]["aliases"] if not w.TOKEN_RE.fullmatch(a["correct"])}
    except (OSError, ValueError):
        pass
    return sorted(n for n in names if n)


def git_mv(vault, src, dst, apply):
    if not apply:
        return
    os.makedirs(os.path.dirname(os.path.join(vault, dst)), exist_ok=True)
    if os.path.isdir(os.path.join(vault, ".git")):
        subprocess.run(["git", "-C", vault, "mv", src, dst], check=True)
    else:
        os.rename(os.path.join(vault, src), os.path.join(vault, dst))


def rewrite(path, an, apply):
    with open(path, encoding="utf-8") as f:
        text = f.read()
    new = an.anon(text)
    if new != text and apply:
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(new)
    return new != text


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("vault")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    w.load_env()
    secret = os.environ.get("KARTE_ID_SECRET", "")
    if not secret:
        sys.exit("KARTE_ID_SECRET が .env にありません")
    vault = os.path.abspath(args.vault)
    names = registered_names(vault)
    an = w.Anonymizer(secret, names)
    print(f"顧客 {len(names)}人（名前は表示しません）")

    # 1. 読み癖：3分割にして確かめ、ID にする
    mp = os.path.join(vault, w.MEMORY_FILE)
    if os.path.exists(mp):
        with open(mp, encoding="utf-8") as f:
            raw = json.load(f)
        m = w.to_v2(an.deanon(raw))
        m, dropped = w.validate_memory(m, [n for n in names])
        for d in dropped:
            print("  取り除く:", an.anon(d))
        m = an.anon(m)
        m["format"] = 2
        if args.apply:
            with open(mp, "w", encoding="utf-8", newline="\n") as f:
                json.dump(m, f, ensure_ascii=False, indent=2)
            with open(os.path.join(vault, w.DIR_MEMORY, "読み癖.md"), "w", encoding="utf-8", newline="\n") as f:
                f.write(w.render_memory_md(m))
        print(f"読み癖：format 2、取り除く対応表 {len(dropped)}件")

    # 2. 訂正ログ・読み癖の履歴などの本文
    changed = 0
    for d in TEXT_DIRS:
        for root, _, files in os.walk(os.path.join(vault, d)):
            for fn in files:
                p = os.path.join(root, fn)
                if p == mp:
                    continue
                if fn.endswith((".json", ".md")) and rewrite(p, an, args.apply):
                    changed += 1
    print(f"訂正ログ・読み癖の書き換え {changed}件")

    # 3. カルテ：フォルダとファイル名を ID にし、本文も置き換える
    base = os.path.join(vault, KARTE)
    moved = 0
    for d in sorted(os.listdir(base)) if os.path.isdir(base) else []:
        if w.TOKEN_RE.fullmatch(d) or not os.path.isdir(os.path.join(base, d)):
            continue
        cid = w.client_id(d, secret)
        for fn in sorted(os.listdir(os.path.join(base, d))):
            src = os.path.join(KARTE, d, fn)
            dst = os.path.join(KARTE, cid, an.anon(fn))
            if args.apply:
                rewrite(os.path.join(vault, src), an, True)
            git_mv(vault, src, dst, args.apply)
            moved += 1
        if args.apply:
            try:
                os.rmdir(os.path.join(base, d))
            except OSError:
                pass
    print(f"カルテ {moved}件を ID のフォルダへ")

    # 4. 実名の一覧はこのPCにだけ残す
    if args.apply:
        with open(w.KNOWN_CLIENTS_FILE, "w", encoding="utf-8") as f:
            json.dump(names, f, ensure_ascii=False, indent=1)

    # 5. 残っていないか確かめる
    left = 0
    for d in [KARTE] + TEXT_DIRS:
        for root, _, files in os.walk(os.path.join(vault, d)):
            for fn in files + [os.path.basename(root)]:
                if any(w.name_key(n) in fn for n in names):
                    left += 1
            if args.apply:
                for fn in files:
                    with open(os.path.join(root, fn), encoding="utf-8", errors="ignore") as f:
                        t = f.read()
                    if an._re and an._re.search(t):
                        left += 1
    print("実名の残り:", left if args.apply else "（--apply で確認）")
    if not args.apply:
        print("※ 表示だけです。書き換えるには --apply を付けてください")


if __name__ == "__main__":
    main()
