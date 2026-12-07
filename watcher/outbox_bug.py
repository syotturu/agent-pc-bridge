#!/usr/bin/env python3
"""
outbox_bug.py — PCキュー 「小さな虫」（ログ上げ専用の小さな常駐）

役割は運搬だけ。PC内の指定フォルダ（Obsidian保管庫など）を見張り、
新しくできた／更新されたファイルを、Google Drive の受け渡しフォルダ
（queue_dir/outbox/）へコピーを上げる。AIは入っていない。
向こう側（クラウドの Muse）がそれを受け取って要約・整理をする。

相乗り先：pomi_pc_watcher.py と同じフォルダに置き、同じ config.json を読む。
config.json に "outbox" セクションが無ければ既定値で動く
（監視元 = vault_dir、対象 = .md、60秒ごと）。

安全装置：
  - 監視元は読み取り専用。元ファイルを書き換え・削除することは決してない。
  - queue フォルダに STOP ファイルがある間は止まる（watcher と同じ合図）。
  - 書き込み途中のファイルを掴まないよう、サイズと更新時刻が安定したものだけコピーする。
  - コピーは一時名→リネームで行い、同期途中の半端なファイルを渡さない。
  - 大きすぎるファイル（既定20MB超）は飛ばしてログに残す。

使い方：
  python outbox_bug.py          常駐（Ctrl+C で終了）
  python outbox_bug.py --once   1回だけ走査して終わる（動作確認用）
依存：標準ライブラリのみ。
"""
import hashlib
import json
import os
import shutil
import sys
import time
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
STATE_PATH = os.path.join(HERE, "outbox_state.json")
LOG_PATH = os.path.join(HERE, "outbox.log")


def log(msg):
    line = f"[{datetime.now().isoformat(timespec='seconds')}] {msg}"
    print(line, flush=True)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def load_config():
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


def outbox_settings(cfg):
    ob = cfg.get("outbox", {}) or {}
    sources = ob.get("sources")
    if not sources:
        sources = []
        if cfg.get("vault_dir"):
            sources.append({"name": "obsidian", "dir": cfg["vault_dir"]})
    return {
        "sources": sources,
        "extensions": [e.lower() for e in ob.get("extensions", [".md"])],
        "poll_sec": ob.get("poll_sec", 60),
        "max_bytes": int(ob.get("max_mb", 20)) * 1024 * 1024,
        "stable_age_sec": ob.get("stable_age_sec", 10),
    }


def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"copied": {}, "pending": {}}


def save_state(state):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_PATH)


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 256), b""):
            h.update(chunk)
    return h.hexdigest()


def scan_source(src_dir, extensions):
    """監視元を歩き、対象ファイルの {相対パス: (size, mtime)} を返す。"""
    found = {}
    for root, dirs, files in os.walk(src_dir):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for name in files:
            if name.startswith(".") or name.startswith("~") or name.endswith(".tmp"):
                continue
            if os.path.splitext(name)[1].lower() not in extensions:
                continue
            path = os.path.join(root, name)
            try:
                st = os.stat(path)
            except OSError:
                continue
            rel = os.path.relpath(path, src_dir).replace(os.sep, "/")
            found[rel] = (st.st_size, int(st.st_mtime))
    return found


def write_manifest(outbox_dir, state):
    files = []
    for key, rec in sorted(state["copied"].items()):
        files.append({
            "source": rec["source"],
            "path": rec["path"],
            "size": rec["size"],
            "sha256": rec["sha256"],
            "mtime": rec["mtime"],
            "copied_at": rec["copied_at"],
        })
    manifest = {"updated": datetime.now().isoformat(timespec="seconds"), "files": files}
    tmp = os.path.join(outbox_dir, "manifest.json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)
    os.replace(tmp, os.path.join(outbox_dir, "manifest.json"))


def run_cycle(cfg, settings, state):
    queue_dir = cfg["queue_dir"]
    outbox_dir = os.path.join(queue_dir, "outbox")
    os.makedirs(outbox_dir, exist_ok=True)
    now = time.time()
    changed = False
    for src in settings["sources"]:
        name, src_dir = src.get("name", "src"), src.get("dir", "")
        if not src_dir or not os.path.isdir(src_dir):
            log(f"監視元が無いためスキップ: {name} ({src_dir})")
            continue
        for rel, (size, mtime) in scan_source(src_dir, settings["extensions"]).items():
            key = f"{name}/{rel}"
            rec = state["copied"].get(key)
            if rec and rec["size"] == size and rec["mtime"] == mtime:
                state["pending"].pop(key, None)
                continue
            if size > settings["max_bytes"]:
                if state["pending"].get(key, {}).get("noted") != mtime:
                    log(f"大きすぎるためスキップ: {key} ({size} bytes)")
                    state["pending"][key] = {"size": size, "mtime": mtime, "noted": mtime}
                continue
            # 安定判定：前回走査でも同じ (size, mtime) だった、または十分古い
            pend = state["pending"].get(key)
            stable = (pend and pend.get("size") == size and pend.get("mtime") == mtime) \
                or (now - mtime >= settings["stable_age_sec"])
            if not stable:
                state["pending"][key] = {"size": size, "mtime": mtime}
                continue
            src_path = os.path.join(src_dir, rel.replace("/", os.sep))
            dest = os.path.join(outbox_dir, name, rel.replace("/", os.sep))
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            tmp = dest + ".part"
            try:
                shutil.copyfile(src_path, tmp)
                digest = sha256_of(tmp)
                os.replace(tmp, dest)
            except OSError as e:
                log(f"コピー失敗 {key}: {e}")
                continue
            state["copied"][key] = {
                "source": name, "path": rel, "size": size, "mtime": mtime,
                "sha256": digest,
                "copied_at": datetime.now().isoformat(timespec="seconds"),
            }
            state["pending"].pop(key, None)
            changed = True
            log(f"上げました: {key} ({size} bytes)")
    if changed:
        write_manifest(outbox_dir, state)
    save_state(state)
    return changed


def main():
    once = "--once" in sys.argv
    cfg = load_config()
    settings = outbox_settings(cfg)
    if not settings["sources"]:
        log("監視元がありません。config.json の outbox.sources か vault_dir を設定してください。")
        return
    state = load_state()
    log(f"outbox開始: 監視元 {[s.get('name') for s in settings['sources']]} / 対象 {settings['extensions']}")
    while True:
        try:
            if os.path.exists(os.path.join(cfg["queue_dir"], "STOP")):
                if once:
                    log("STOPファイルがあるため終了")
                    return
                time.sleep(settings["poll_sec"])
                continue
            run_cycle(cfg, settings, state)
        except Exception as e:
            log(f"走査エラー: {e}")
        if once:
            return
        time.sleep(settings["poll_sec"])


if __name__ == "__main__":
    main()
