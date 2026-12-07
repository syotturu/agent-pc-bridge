#!/usr/bin/env python3
"""
pomi_pc_watcher.py — PCキュー ウォッチャー

スマホ側の Muse が Google Drive の共有フォルダに置いたタスクファイル（JSON）を
PC側で監視し、次を行う：
  - open_url    : 指定URLを Chrome で開く
  - send_to_muse: muse.ai を Chrome で開き、指示文を入力欄に貼り付ける
                  （config の auto_send=true のときだけ Enter まで押す）
  - notify      : 通知だけ出す（テスト用）
  - web_interact: 任意URLを Chrome で開き、テキストを入力・送信して、
                  応答のページテキスト/スクリーンショットを vault の
                  pomi-results/ へ回収する（結果は outbox_bug が運ぶ）

安全装置：
  - タスクには共有トークン（config の token と一致）が必要。一致しないファイルは無視。
  - queue フォルダに STOP という名前のファイルがある間は全タスクを処理しない。
  - 処理済みタスクは done/ へ移動し、ログを watcher.log に残す。

使い方：
  1. このファイルと同じフォルダに config.json を置く（config.sample.json をコピーして編集）
  2. python pomi_pc_watcher.py
依存：標準ライブラリのみ。貼り付け自動化には pyautogui と pyperclip があれば使う
     （なければクリップボード経由の手動貼り付け案内にフォールバック）。
"""
import json
import os
import subprocess
import sys
import time
import webbrowser
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
LOG_PATH = os.path.join(HERE, "watcher.log")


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


def open_in_chrome(url, chrome_path=None):
    """Chrome で URL を開く。chrome_path があればそれを使い、なければ標準ブラウザ。"""
    if chrome_path and os.path.exists(chrome_path):
        subprocess.Popen([chrome_path, url])
    else:
        webbrowser.open(url)


def set_clipboard(text):
    try:
        import pyperclip
        pyperclip.copy(text)
        return True
    except Exception:
        pass
    # OS 標準コマンドでのフォールバック
    try:
        if sys.platform == "win32":
            p = subprocess.Popen(["clip"], stdin=subprocess.PIPE)
            p.communicate(text.encode("utf-16le"))
            return True
        if sys.platform == "darwin":
            p = subprocess.Popen(["pbcopy"], stdin=subprocess.PIPE)
            p.communicate(text.encode("utf-8"))
            return True
    except Exception as e:
        log(f"clipboard failed: {e}")
    return False


def paste_and_maybe_send(cfg, text):
    """クリップボードに指示文を入れ、pyautogui があれば入力欄クリック→貼り付けを行う。"""
    if not set_clipboard(text):
        log("クリップボードにコピーできませんでした。手動で貼り付けてください。")
        return
    try:
        import pyautogui
    except Exception:
        log("pyautogui が無いため自動貼り付けはしません。指示文はクリップボードに入っています。")
        return
    time.sleep(cfg.get("focus_wait_sec", 3))
    # Chrome ウィンドウを前面化・最大化してから、ウィンドウ相対座標でクリックする。
    # （画面相対だと、前面に別ウィンドウがあると貼り付けがそちらへ行ってしまうため）
    win = None
    try:
        import pygetwindow as gw
        allw = [w for w in gw.getAllWindows() if w.title]
        cands = [w for w in allw if "Muse" in w.title] or [w for w in allw if "Chrome" in w.title]
        if cands:
            win = cands[0]
            if win.isMinimized:
                win.restore()
            win.maximize()
            win.activate()
            time.sleep(1.0)
    except Exception as e:
        log(f"ウィンドウ前面化に失敗: {e}（画面相対座標で続行）")
    try:
        rx, ry = cfg.get("click_ratio", [0.5, 0.88])
        if win is not None:
            x = int(win.left + win.width * rx)
            y = int(win.top + win.height * ry)
            log(f"クリック先: ウィンドウ '{win.title}' ({win.left},{win.top} {win.width}x{win.height}) の ({x},{y})")
        else:
            w, h = pyautogui.size()
            x, y = int(w * rx), int(h * ry)
            log(f"クリック先: 画面 ({x},{y})")
        pyautogui.click(x, y)
        time.sleep(1.5)
        pyautogui.click(x, y)  # 描画完了が遅れた場合の保険にもう一度
        time.sleep(0.4)
        pyautogui.hotkey("ctrl", "v")
        time.sleep(0.4)
        if cfg.get("auto_send", False):
            pyautogui.press("enter")
            log("指示文を貼り付けて送信しました。")
        else:
            log("指示文を貼り付けました（送信は手動で Enter）。")
    except Exception as e:
        log(f"自動貼り付けに失敗: {e}（指示文はクリップボードに入っています）")


def handle_vault_write(cfg, task):
    """Obsidian 保管庫（cfg の vault_dir）配下に md を書く。安全のため相対パスと .md のみ許可。"""
    vault = cfg.get("vault_dir")
    if not vault:
        log("vault_dir 未設定のため vault_write をスキップ")
        return False
    rel = task.get("path", "")
    parts = rel.replace("\\", "/").split("/")
    if not rel.endswith(".md") or os.path.isabs(rel) or ".." in parts:
        log(f"vault_write のパスが不正: {rel}")
        return False
    dest = os.path.join(vault, rel)
    parent = os.path.dirname(dest)
    if parent:
        os.makedirs(parent, exist_ok=True)
    mode = task.get("mode", "create")
    content = task.get("content", "")
    if mode == "append":
        with open(dest, "a", encoding="utf-8") as f:
            f.write(content)
    else:
        if os.path.exists(dest) and not task.get("overwrite"):
            log(f"vault_write: 既存ファイルのためスキップ（overwrite 指定なし）: {rel}")
            return False
        with open(dest, "w", encoding="utf-8") as f:
            f.write(content)
    log(f"vault_write 完了: {rel} ({mode})")
    return True


def find_chrome_window(title_hint=None, strict=False, retries=5):
    """Chrome ウィンドウを前面化・最大化して返す（paste_and_maybe_send と同じ考え方）。

    title_hint があり strict=True のときは、タイトルに hint を含むウィンドウが
    見つかるまで retries 回待ち、見つからなければ None を返す（別ページへの
    誤貼り付け防止）。strict=False のときは従来どおり Chrome 全体へフォールバック。
    """
    try:
        import pygetwindow as gw
    except Exception as e:
        log(f"pygetwindow が使えません: {e}")
        return None
    win = None
    for attempt in range(max(1, retries if strict else 1)):
        allw = [w for w in gw.getAllWindows() if w.title]
        cands = []
        if title_hint:
            cands = [w for w in allw if title_hint.lower() in w.title.lower()]
        if not cands and not strict:
            cands = [w for w in allw if "Chrome" in w.title]
        if cands:
            win = cands[0]
            break
        if strict and attempt < retries - 1:
            time.sleep(2)
    if win is None:
        return None
    log(f"web_interact 対象ウィンドウ: '{win.title}'")
    try:
        if win.isMinimized:
            win.restore()
        win.maximize()
        win.activate()
        time.sleep(1.0)
    except Exception as e:
        log(f"ウィンドウ前面化に失敗: {e}")
    return win


def window_click(win, ratio):
    """ウィンドウ相対座標でクリックする（win が無ければ画面相対）。"""
    import pyautogui
    rx, ry = ratio
    if win is not None:
        x = int(win.left + win.width * rx)
        y = int(win.top + win.height * ry)
    else:
        w, h = pyautogui.size()
        x, y = int(w * rx), int(h * ry)
    pyautogui.click(x, y)
    return x, y


def get_clipboard():
    try:
        import pyperclip
        return pyperclip.paste()
    except Exception:
        return None


def _safe_name(name):
    return "".join(c for c in str(name) if c not in '\\/:*?"<>|')


def write_web_result(cfg, task, status, body, started):
    """web_interact の結果を vault の pomi-results/ に .md で書く（outbox_bug が Drive へ運ぶ）。"""
    vault = cfg.get("vault_dir")
    if not vault:
        log("vault_dir 未設定のため web_interact の結果を保存できません")
        return
    name = _safe_name(task.get("result_name") or task.get("id") or "web_result")
    dest_dir = os.path.join(vault, "pomi-results")
    os.makedirs(dest_dir, exist_ok=True)
    dest = os.path.join(dest_dir, name + ".md")
    lines = [
        f"# web_interact result: {name}",
        "",
        f"- task_id: {task.get('id')}",
        f"- url: {task.get('url')}",
        f"- status: {status}",
        f"- started: {started}",
        f"- finished: {datetime.now().isoformat(timespec='seconds')}",
        "",
        "## captured",
        "",
        body or "(empty)",
        "",
    ]
    with open(dest, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    log(f"web_interact 結果を保存: {dest}")


def handle_web_interact(cfg, task):
    """任意ページを開いて入力・送信し、応答テキスト/スクショを回収する。

    タスク JSON のパラメータ:
      url                 開くURL（必須）
      text                入力欄へ貼るテキスト（任意。無ければ開いて回収だけ）
      click_ratio         入力欄のクリック位置 [x, y]（ウィンドウ相対。既定は config の click_ratio）
      title_hint          前面化するウィンドウのタイトル部分文字列（任意）
      open_wait_sec       URLを開いてから操作するまでの待ち秒（既定 12）
      send                "enter"（貼り付け後に Enter）/ "none"（既定 "enter"。text がある場合のみ）
      wait_after_send_sec 送信後に応答を待つ秒数（既定 60）
      capture             "text" / "screenshot" / "both" / "none"（既定 "both"）
      capture_click_ratio テキスト回収前に本文をクリックする位置（任意。指定時のみ）
      result_name         結果ファイル名（既定は id）
    スクリーンショットは watcher と同じフォルダの results/ に PNG で残す
    （結果 .md にファイル名を記録。VM 側からは SSH で取得できる）。
    失敗時は理由を watcher.log と結果 .md の両方に残す。
    """
    started = datetime.now().isoformat(timespec="seconds")
    url = task.get("url")
    if not url:
        log("web_interact: url が無いため中止")
        write_web_result(cfg, task, "error: no url", "", started)
        return False
    try:
        import pyautogui  # noqa: F401
    except Exception as e:
        log(f"web_interact: pyautogui が無いため中止: {e}")
        write_web_result(cfg, task, f"error: no pyautogui: {e}", "", started)
        return False
    status = "ok"
    try:
        import pyautogui
        open_in_chrome(url, cfg.get("chrome_path"))
        time.sleep(int(task.get("open_wait_sec", 12)))
        hint = task.get("title_hint")
        win = find_chrome_window(hint, strict=bool(hint))
        if win is None:
            log("web_interact: 対象ウィンドウが見つからないため中止（誤貼り付け防止）")
            write_web_result(cfg, task, "error: target window not found", "", started)
            return False
        text = task.get("text")
        if text:
            if not set_clipboard(text):
                raise RuntimeError("クリップボードへのコピーに失敗")
            ratio = task.get("click_ratio") or cfg.get("click_ratio", [0.5, 0.88])
            x, y = window_click(win, ratio)
            log(f"web_interact クリック先: ({x},{y}) ratio={ratio}")
            time.sleep(1.2)
            pyautogui.hotkey("ctrl", "v")
            time.sleep(0.6)
            if task.get("send", "enter") == "enter":
                pyautogui.press("enter")
                log("web_interact: 貼り付けて Enter 送信しました")
            else:
                log("web_interact: 貼り付けのみ（送信なし）")
        wait = int(task.get("wait_after_send_sec", 60))
        if wait > 0:
            time.sleep(wait)
        capture = task.get("capture", "both")
        parts = []
        if capture in ("screenshot", "both"):
            try:
                results_dir = os.path.join(HERE, "results")
                os.makedirs(results_dir, exist_ok=True)
                name = _safe_name(task.get("result_name") or task.get("id") or "web_result")
                shot = os.path.join(results_dir, name + ".png")
                pyautogui.screenshot(shot)
                parts.append(f"[screenshot] {shot}")
                log(f"web_interact スクリーンショット保存: {shot}")
            except Exception as e:
                log(f"web_interact スクリーンショット失敗: {e}")
                parts.append(f"[screenshot failed] {e}")
        if capture in ("text", "both"):
            try:
                if task.get("capture_click_ratio"):
                    window_click(win, task["capture_click_ratio"])
                    time.sleep(0.5)
                set_clipboard("")
                pyautogui.hotkey("ctrl", "a")
                time.sleep(0.5)
                pyautogui.hotkey("ctrl", "c")
                time.sleep(0.8)
                clip = get_clipboard()
                if clip:
                    parts.append("[text]\n" + clip)
                else:
                    parts.append("[text] (clipboard empty)")
                    log("web_interact: テキスト回収が空でした")
            except Exception as e:
                log(f"web_interact テキスト回収失敗: {e}")
                parts.append(f"[text failed] {e}")
        write_web_result(cfg, task, status, "\n\n".join(parts), started)
        return status == "ok"
    except Exception as e:
        log(f"web_interact エラー: {e}")
        try:
            write_web_result(cfg, task, f"error: {e}", "", started)
        except Exception as e2:
            log(f"web_interact 結果保存も失敗: {e2}")
        return False


def handle_task(cfg, path):
    with open(path, encoding="utf-8") as f:
        task = json.load(f)
    if task.get("token") != cfg.get("token"):
        log(f"トークン不一致のため無視: {os.path.basename(path)}")
        return False
    ttype = task.get("type")
    log(f"タスク受信: {task.get('id')} type={ttype}")
    if ttype == "open_url":
        open_in_chrome(task["url"], cfg.get("chrome_path"))
    elif ttype == "send_to_muse":
        open_in_chrome(cfg.get("muse_url", "https://muse.ai"), cfg.get("chrome_path"))
        paste_and_maybe_send(cfg, task["text"])
    elif ttype == "notify":
        log(f"通知: {task.get('text', '')}")
    elif ttype == "vault_write":
        return handle_vault_write(cfg, task)
    elif ttype == "web_interact":
        return handle_web_interact(cfg, task)
    else:
        log(f"未知の type: {ttype}")
        return False
    return True


def main():
    cfg = load_config()
    queue_dir = cfg["queue_dir"]
    done_dir = os.path.join(queue_dir, "done")
    os.makedirs(done_dir, exist_ok=True)
    poll = cfg.get("poll_sec", 5)
    log(f"監視開始: {queue_dir}（{poll}秒ごと）")
    while True:
        try:
            if os.path.exists(os.path.join(queue_dir, "STOP")):
                time.sleep(poll)
                continue
            for name in sorted(os.listdir(queue_dir)):
                if not name.endswith(".json") or name == "config.json":
                    continue
                path = os.path.join(queue_dir, name)
                try:
                    ok = handle_task(cfg, path)
                except Exception as e:
                    log(f"タスク処理エラー {name}: {e}")
                    ok = False
                dest = os.path.join(done_dir, name)
                try:
                    os.replace(path, dest)
                except OSError:
                    pass
                if ok:
                    log(f"完了: {name}")
        except Exception as e:
            log(f"監視ループエラー: {e}")
        time.sleep(poll)


if __name__ == "__main__":
    main()
