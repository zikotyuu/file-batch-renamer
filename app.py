# -*- coding: utf-8 -*-
"""ファイル名一括変更ソフト (Windows用 / tkinter)

共通: フォルダ・ファイルのドラッグ&ドロップ追加 / 一覧で確認 / 一括リネーム / 元に戻す / 文字サイズ変更
機能(タブ):
  - ネット検索 : ファイル名をヒントにDuckDuckGoでタイトル候補を検索して置き換える
  - 括弧削除   : [ ] ( ) 【 】 などを中身ごと一括削除する(削除部分をマーカー表示)
"""
import csv
import datetime
import json
import os
import queue
import re
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, ttk

try:
    from ddgs import DDGS
except ImportError:  # 旧パッケージ名
    try:
        from duckduckgo_search import DDGS
    except ImportError:
        DDGS = None

try:  # ドラッグ&ドロップ対応(無ければ通常のTkで動作)
    from tkinterdnd2 import DND_FILES, TkinterDnD
    _Base = TkinterDnD.Tk
except Exception:  # noqa: BLE001
    DND_FILES = None
    _Base = tk.Tk

APP_TITLE = "ファイル名一括変更"
VIDEO_EXTS = {
    ".mp4", ".mkv", ".avi", ".wmv", ".mov", ".flv", ".m4v", ".mpg", ".mpeg",
    ".ts", ".m2ts", ".webm", ".divx", ".rmvb", ".3gp", ".vob",
}
NUM_WORKERS = 3
MAX_NAME_LEN = 200
RENAME_TARGET_STATUS = ("確認済", "要確認", "変更予定")

ZOOM_VALUES = [80, 100, 125, 150, 175, 200, 250, 300, 400]
FONT_NAMES = ["TkDefaultFont", "TkTextFont", "TkFixedFont", "TkMenuFont", "TkHeadingFont",
              "TkCaptionFont", "TkSmallCaptionFont", "TkIconFont", "TkTooltipFont"]
SETTINGS_PATH = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"),
                             "FileBatchRenamer", "settings.json")

REGIONS = [  # (表示名, DuckDuckGoのregionコード)
    ("日本 (jp-jp)", "jp-jp"), ("指定なし (wt-wt)", "wt-wt"), ("米国 (us-en)", "us-en"),
    ("英国 (uk-en)", "uk-en"), ("韓国 (kr-kr)", "kr-kr"), ("中国 (cn-zh)", "cn-zh"),
    ("台湾 (tw-tzh)", "tw-tzh"), ("香港 (hk-tzh)", "hk-tzh"),
]

# 括弧の種類 (表示名, 開き, 閉じ)
BRACKET_TYPES = [
    ("[ ]", "[", "]"), ("( )", "(", ")"), ("{ }", "{", "}"), ("< >", "<", ">"),
    ("【 】", "【", "】"), ("（ ）", "（", "）"), ("［ ］", "［", "］"), ("「 」", "「", "」"),
    ("『 』", "『", "』"), ("＜ ＞", "＜", "＞"), ("《 》", "《", "》"), ("〔 〕", "〔", "〕"),
]
DEFAULT_BRACKETS = {"[ ]", "( )", "【 】", "（ ）"}

# ---------------------------------------------------------------- 文字列処理
NOISE = re.compile(
    r"(?i)\b(2160p|1080p|1080i|720p|480p|4k|uhd|hd|fhd|x264|x265|h\.?264|h\.?265|"
    r"hevc|avc|aac|ac3|dts|flac|web-?dl|web-?rip|blu-?ray|bdrip|brrip|dvdrip|"
    r"hdtv|remux|10bit|8bit|uncensored|nf|amzn|dual|multi)\b"
)
BRACKETS_ANY = re.compile(r"[\[\(【（「『][^\]\)】）」』]*[\]\)】）」』]")
SEP = re.compile(r"\s[-–—]\s|\s*[|｜]\s*")
SUFFIX_JUNK = re.compile(
    r"\s*[\(（][^\)）]*(の映画|の漫画|のアニメ|のドラマ|テレビ|映画|アニメ|ドラマ|OVA|\d{4}年)[^\)）]*[\)）]\s*$")
TAIL_JUNK = re.compile(r"の?(あらすじ|ネタバレ|感想|レビュー|評価|作品情報|キャスト|配信情報|動画|無料).*$")
CODE_RE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]{2,6})-?(\d{2,5})(?![A-Za-z0-9])")
INVALID_MAP = str.maketrans({
    "\\": "＼", "/": "／", ":": "：", "*": "＊", "?": "？",
    '"': "”", "<": "＜", ">": "＞", "|": "｜",
})


def make_hint(stem: str) -> str:
    """ファイル名(拡張子なし)から検索用キーワードを作る"""
    s = BRACKETS_ANY.sub(" ", stem)
    s = re.sub(r"[._+]+", " ", s)  # 先に区切りを空白化(\bが効くように)
    s = NOISE.sub(" ", s)
    s = re.sub(r"\s+", " ", s).strip(" -")
    s = re.sub(r"\s-[A-Za-z0-9]+$", "", s)  # 末尾の -リリースグループ名 を除く
    if not s:  # 全部括弧内だった場合は括弧の中身を使う
        s = re.sub(r"[\[\]\(\)【】（）「」『』._+]+", " ", stem)
        s = re.sub(r"\s+", " ", s).strip()
    return s or stem


def clean_title(t: str) -> str:
    """検索結果のページタイトルからサイト名等を除いてタイトルらしくする"""
    t = re.sub(r"\s+", " ", t or "").strip()
    t = re.sub(r"^(Amazon\.co\.jp|Amazon)\s*[:：]\s*", "", t)
    parts = [p.strip() for p in SEP.split(t) if p.strip()]
    t = parts[0] if parts else t
    t = SUFFIX_JUNK.sub("", t)
    cut = TAIL_JUNK.sub("", t).strip(" 　-:：")
    if len(cut) >= 2:
        t = cut
    return t.strip()


def sanitize(name: str) -> str:
    name = name.translate(INVALID_MAP)
    name = re.sub(r"[\x00-\x1f]", "", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    return name[:MAX_NAME_LEN].strip(" .")


def natural_key(s: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


def split_words(text: str):
    return [w for w in re.split(r"[,\s、，]+", text or "") if w]


def find_codes(text: str):
    """文字列中のビデオコード(例: ABC-123)を [(英字, 数字), ...] で返す"""
    return [(m.group(1), m.group(2)) for m in CODE_RE.finditer(text or "")]


def strip_codes(title: str, codes) -> str:
    """タイトルから指定コード(ABC-123 / ABC123 / ABC 123)を削除する"""
    t = title
    for letters, digits in codes:
        t = re.sub(rf"(?<![A-Za-z0-9]){re.escape(letters)}[-_\s]?{re.escape(digits)}(?![0-9])",
                   " ", t, flags=re.I)
    t = re.sub(r"[\[\(【（]\s*[\]\)】）]", " ", t)  # 空になった括弧
    t = re.sub(r"\s+", " ", t).strip(" 　-_:：・|｜/")
    return t or title


# ---- 括弧削除(削除範囲を先に求め、プレビュー・マーカー・結果すべてに同じ範囲を使う)
def _merge_spans(spans):
    out = []
    for s, e in sorted(spans):
        if out and s < out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], e))
        else:
            out.append((s, e))
    return out


def _inner_text(text, start, end, spans):
    """括弧の内側の文字(既に削除が決まった入れ子部分は除く)"""
    out, pos = [], start + 1
    for s, e in sorted(spans):
        if s < start + 1 or e > end:
            continue
        if s >= pos:
            out.append(text[pos:s])
            pos = e
        elif e > pos:
            pos = e
    out.append(text[pos:end])
    return " ".join(out)


def bracket_spans(text: str, pairs, only_with=()):
    """削除される範囲 [(開始, 終了), ...] を返す。入れ子対応。
    only_withがあれば、その語を含む括弧だけを対象にする"""
    opens = {o for o, _ in pairs}
    closes = {c: o for o, c in pairs}
    stack, spans = [], []
    for i, ch in enumerate(text):
        if ch in opens:
            stack.append((ch, i))
        elif ch in closes:
            o = closes[ch]
            for k in range(len(stack) - 1, -1, -1):
                if stack[k][0] == o:
                    start = stack[k][1]
                    del stack[k]
                    if not only_with:
                        spans.append((start, i + 1))
                    else:
                        inner = _inner_text(text, start, i, spans).lower()
                        if any(w.lower() in inner for w in only_with):
                            spans.append((start, i + 1))
                    break
    return _merge_spans(spans)


def apply_spans(text: str, spans, tidy=True) -> str:
    out, pos = [], 0
    for s, e in spans:
        out.append(text[pos:s])
        out.append(" " if tidy else "")
        pos = e
    out.append(text[pos:])
    t = "".join(out)
    if tidy:
        t = re.sub(r"\s+", " ", t).strip(" 　-_.")
    return t


# ---- ネット検索
def search_titles(query: str, ng_words=(), region: str = "jp-jp", max_results: int = 10):
    """DuckDuckGoで検索し、タイトル候補のリストを返す"""
    if DDGS is None:
        raise RuntimeError("検索ライブラリ(ddgs)が見つかりません")
    results, last = [], None
    for attempt in range(3):
        try:
            results = list(DDGS().text(query, region=region, max_results=max_results))
            last = None
            break
        except Exception as e:  # noqa: BLE001
            if "no results" in str(e).lower():
                results, last = [], None
                break
            last = e
            time.sleep(1.5 * (attempt + 1))
    if last is not None:
        raise last
    cands, seen = [], set()
    for r in results:
        t = clean_title(r.get("title", ""))
        if t and t.lower() not in seen:
            seen.add(t.lower())
            cands.append(t)
    if ng_words:  # 一覧・ランキング等のページを候補から外す(全滅する場合は外さない)
        kept = [c for c in cands if not any(w.lower() in c.lower() for w in ng_words)]
        if kept:
            cands = kept
    return cands


def search_with_fallback(base: str, suffix: str, ng_words, region: str = "jp-jp"):
    """base=キーワード, suffix=除外/サイト指定。0件なら末尾の語を削って再試行"""
    cands = search_titles((base + " " + suffix).strip(), ng_words, region)
    words = base.split()
    if not cands and len(words) > 2:
        cands = search_titles((" ".join(words[:-1]) + " " + suffix).strip(), ng_words, region)
    return cands


# ---- 設定の保存(文字サイズのみ。%APPDATA%に保存)
def load_settings():
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return {}


def save_settings(d):
    try:
        os.makedirs(os.path.dirname(SETTINGS_PATH), exist_ok=True)
        with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
            json.dump(d, f)
    except Exception:  # noqa: BLE001
        pass


# ============================================================ ネット検索タブ
class SearchTab(ttk.Frame):
    def __init__(self, master, app):
        super().__init__(master)
        self.app = app
        self.task_q = queue.Queue()
        self.res_q = queue.Queue()
        self.total = self.done = 0
        self._announced = True
        self._more_shown = False

        self.extra_var = tk.StringVar()
        self.region_var = tk.StringVar(value=REGIONS[0][0])
        self.ng_var = tk.StringVar()
        self.site_ex_var = tk.StringVar()
        self.site_var = tk.StringVar()
        self.ngtitle_var = tk.StringVar(value="一覧 ランキング まとめ 通販 比較")
        self.strip_code_var = tk.BooleanVar(value=True)
        self.query_var = tk.StringVar()
        self.title_var = tk.StringVar()
        self.full_var = tk.StringVar()
        self.msg_var = tk.StringVar()
        self._build()
        self.strip_code_var.trace_add("write", self.reapply)
        self.title_var.trace_add("write", lambda *a: self.full_var.set(
            ("全文: " + self.title_var.get()) if self.title_var.get() else ""))
        for _ in range(NUM_WORKERS):
            threading.Thread(target=self._worker, daemon=True).start()
        self.after(150, self._poll)
        if DDGS is None:
            self.after(400, lambda: self.app.status(
                "検索ライブラリ(ddgs)が入っていません。pip install ddgs を実行してください", "err"))

    # ------------------------------------------------------------ UI
    def _build(self):
        p = {"padx": 6, "pady": 3}
        r0 = ttk.Frame(self)
        r0.pack(fill="x", **p)
        ttk.Button(r0, text="全件検索", command=self.search_all).pack(side="left")
        ttk.Checkbutton(r0, variable=self.strip_code_var,
                        text="検索ワードのビデオコード(例: ABC-123)を候補から自動で削除する"
                        ).pack(side="left", padx=12)
        self.more_btn = ttk.Button(r0, text="▶ 検索設定", command=self.toggle_more)
        self.more_btn.pack(side="right")
        # 検索設定(使用頻度が低いので普段は隠す)
        self.more = ttk.Frame(self)
        r1 = ttk.Frame(self.more)
        r1.pack(fill="x", pady=2)
        ttk.Label(r1, text="検索に追加する語:").pack(side="left")
        ttk.Entry(r1, textvariable=self.extra_var, width=18).pack(side="left", padx=4)
        ttk.Label(r1, text="(例: 映画 / アニメ)").pack(side="left")
        ttk.Label(r1, text="  検索地域:").pack(side="left", padx=(10, 0))
        ttk.Combobox(r1, textvariable=self.region_var, values=[r[0] for r in REGIONS],
                     state="readonly", width=15).pack(side="left", padx=4)
        opt = ttk.LabelFrame(self.more, text="検索オプション(スペース区切りで複数可)")
        opt.pack(fill="x", pady=2)
        for r, c, lab, var in ((0, 0, "除外ワード:", self.ng_var), (0, 2, "除外サイト:", self.site_ex_var),
                               (1, 0, "優先サイト:", self.site_var), (1, 2, "候補から外す語:", self.ngtitle_var)):
            ttk.Label(opt, text=lab).grid(row=r, column=c, sticky="w", padx=6, pady=1)
            ttk.Entry(opt, textvariable=var).grid(row=r, column=c + 1, sticky="ew", padx=4, pady=1)
        opt.columnconfigure(1, weight=1)
        opt.columnconfigure(3, weight=1)

        self.det = det = ttk.LabelFrame(self, text="選択中のファイルを確認")
        det.pack(fill="x", **p)
        self.name_lbl = ttk.Label(det, text="(未選択)", foreground="#444", justify="left")
        self.name_lbl.grid(row=0, column=0, columnspan=3, sticky="w", padx=6)
        ttk.Label(det, text="検索キーワード:").grid(row=1, column=0, sticky="w", padx=6)
        q = ttk.Entry(det, textvariable=self.query_var)
        q.grid(row=1, column=1, sticky="ew", padx=4)
        q.bind("<Return>", lambda e: self.research())
        ttk.Button(det, text="再検索", command=self.research).grid(row=1, column=2, padx=6, pady=1)

        ttk.Label(det, text="タイトル候補:").grid(row=2, column=0, sticky="nw", padx=6)
        lbf = ttk.Frame(det)
        lbf.grid(row=2, column=1, sticky="nsew", padx=4, pady=1)
        self.lb = tk.Listbox(lbf, height=5, exportselection=False)
        vsb = ttk.Scrollbar(lbf, orient="vertical", command=self.lb.yview)
        hsb = ttk.Scrollbar(lbf, orient="horizontal", command=self.lb.xview)  # 長いタイトルは横スクロール
        self.lb.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.lb.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        lbf.columnconfigure(0, weight=1)
        lbf.rowconfigure(0, weight=1)
        self.lb.bind("<<ListboxSelect>>", self._on_cand)
        btns = ttk.Frame(det)
        btns.grid(row=2, column=2, sticky="n", padx=6)
        ttk.Button(btns, text="確認OK → 次へ", command=self.confirm_next).pack(fill="x", pady=1)
        ttk.Button(btns, text="除外 / 除外解除", command=self.toggle_skip).pack(fill="x", pady=1)

        ttk.Label(det, text="採用タイトル:").grid(row=3, column=0, sticky="w", padx=6)
        te = ttk.Entry(det, textvariable=self.title_var)
        te.grid(row=3, column=1, sticky="ew", padx=4, pady=1)
        te.bind("<Return>", lambda e: self.apply_title())
        ttk.Button(det, text="このタイトルで反映", command=self.apply_title).grid(row=3, column=2, padx=6)
        self.full_lbl = ttk.Label(det, textvariable=self.full_var, foreground="#0b3d91", justify="left")
        self.full_lbl.grid(row=4, column=0, columnspan=3, sticky="w", padx=6)
        ttk.Label(det, textvariable=self.msg_var, foreground="#b00020", justify="left").grid(
            row=5, column=0, columnspan=3, sticky="w", padx=6)
        det.columnconfigure(1, weight=1)
        det.bind("<Configure>", lambda e: (self.full_lbl.config(wraplength=max(200, e.width - 30)),
                                           self.name_lbl.config(wraplength=max(200, e.width - 30))))

    def toggle_more(self):
        self._more_shown = not self._more_shown
        if self._more_shown:
            self.more.pack(fill="x", padx=6, pady=3, before=self.det)
            self.more_btn.config(text="▼ 検索設定")
        else:
            self.more.pack_forget()
            self.more_btn.config(text="▶ 検索設定")
        self.app.request_sash_auto()  # 下部の高さを自動調整

    # ------------------------------------------------------------ 検索処理
    def _region(self):
        return dict(REGIONS).get(self.region_var.get(), "jp-jp")

    def _suffix(self):
        parts = ["-" + w for w in split_words(self.ng_var.get())]
        parts += ["-site:" + w for w in split_words(self.site_ex_var.get())]
        parts += ["site:" + w for w in split_words(self.site_var.get())]
        return " ".join(parts)

    def _worker(self):
        while True:
            it, token, base, suffix, ng, region = self.task_q.get()
            try:
                self.res_q.put((it, token, search_with_fallback(base, suffix, ng, region), None))
            except Exception as e:  # noqa: BLE001
                self.res_q.put((it, token, [], str(e)))
            time.sleep(0.6)  # 連続アクセスを避ける

    def _enqueue(self, it, query):
        if self.done >= self.total:  # 前回分が終わっていれば数え直す
            self.total = self.done = 0
        self._announced = False
        it["token"] += 1
        it["query"] = query
        it["status"] = "検索中"
        it["err"] = ""
        self.total += 1
        self.task_q.put((it, it["token"], query, self._suffix(),
                         split_words(self.ngtitle_var.get()), self._region()))

    def search_all(self):
        items = self.app.items
        if not items:
            self.app.status("先にフォルダ・ファイルを追加してください", "err")
            return
        extra = self.extra_var.get().strip()
        n = 0
        for i, it in enumerate(items):
            if it["status"] in ("確認済", "除外", "完了", "検索中"):
                continue
            q = it["query"] if it["custom"] else (it["hint"] + (" " + extra if extra else ""))
            self._enqueue(it, q)
            self.app.refresh_row(i)
            n += 1
        self.app.set_progress(self.done, self.total)
        self.app.status(f"{n}件の検索を開始しました" if n else "検索対象がありません", "info" if n else "err")

    def research(self):
        i = self.app.sel_index()
        q = self.query_var.get().strip()
        if i is None or not q:
            return
        it = self.app.items[i]
        if it["status"] in ("完了", "除外"):
            return
        it["custom"] = True
        self._enqueue(it, q)
        self.app.refresh_row(i)
        self.app.set_progress(self.done, self.total)
        self.app.status("再検索中...", "info")

    def derive(self, it):
        """生の候補から、設定(コード自動削除)を反映した表示用候補を作る"""
        cands = list(it["raw"])
        if self.strip_code_var.get():
            codes = find_codes(it["query"]) or find_codes(it["hint"])
            if codes:
                out, seen = [], set()
                for c in cands:
                    t = strip_codes(c, codes)
                    if t.lower() not in seen:
                        seen.add(t.lower())
                        out.append(t)
                cands = out
        if it["hint"] not in cands:
            cands.append(it["hint"])  # 最後にファイル名由来の候補
        return cands

    def reapply(self, *_):
        """コード削除の設定を切り替えたとき、未確認の行の候補を作り直す"""
        n = 0
        for i, it in enumerate(self.app.items):
            if it["status"] == "要確認" and it["raw"]:
                old_first = it["cands"][0] if it["cands"] else None
                it["cands"] = self.derive(it)
                if it["title"] == old_first:
                    it["title"] = it["cands"][0]
                self.app.refresh_row(i)
                n += 1
        self.on_select()
        if n:
            self.app.status(f"{n}件の候補を作り直しました", "ok")

    def _poll(self):
        try:
            while True:
                it, token, cands, err = self.res_q.get_nowait()
                self.done += 1
                if token == it["token"]:
                    if err:
                        it["status"], it["err"] = "失敗", err
                    elif not cands:
                        it["status"], it["raw"], it["cands"] = "候補なし", [], []
                    else:
                        it["raw"] = cands
                        it["cands"] = self.derive(it)
                        it["title"], it["status"] = it["cands"][0], "要確認"
                    i = self.app.index_of(it)
                    if i is not None:
                        self.app.refresh_row(i)
                        if self.app.sel_index() == i:
                            self.fill_panel(i)
        except queue.Empty:
            pass
        self.app.set_progress(self.done, self.total)
        if self.total and self.done >= self.total and not self._announced:
            self._announced = True
            cnt = {}
            for it in self.app.items:
                cnt[it["status"]] = cnt.get(it["status"], 0) + 1
            bad = cnt.get("失敗", 0)
            self.app.status(f"検索完了: 要確認 {cnt.get('要確認', 0)}件 / 候補なし {cnt.get('候補なし', 0)}件"
                            f" / 失敗 {bad}件", "err" if bad else "ok")
        self.after(150, self._poll)

    # ------------------------------------------------------------ 確認操作
    def on_select(self, _=None):
        i = self.app.sel_index()
        if i is not None:
            self.fill_panel(i)

    def fill_panel(self, i):
        it = self.app.items[i]
        self.name_lbl.config(text=it["name"])
        self.query_var.set(it["query"])
        self.title_var.set(it["title"])
        self.lb.delete(0, "end")
        for c in it["cands"]:
            self.lb.insert("end", c)
        self.msg_var.set(("検索エラー: " + it["err"]) if it["status"] == "失敗" else
                         ("候補が見つかりませんでした。キーワードを変えて再検索するか、直接入力してください。"
                          if it["status"] == "候補なし" else ""))

    def _on_cand(self, _=None):
        sel = self.lb.curselection()
        if sel:
            self.title_var.set(self.lb.get(sel[0]))
            self.apply_title()

    def apply_title(self):
        i = self.app.sel_index()
        if i is None:
            return
        it = self.app.items[i]
        t = self.title_var.get().strip()
        it["title"] = t
        if it["status"] in ("確認済", "未検索", "候補なし", "失敗", "変更予定") and t:
            it["status"] = "要確認"
        self.app.refresh_row(i)

    def confirm_next(self):
        i = self.app.sel_index()
        if i is None:
            return
        self.apply_title()
        it = self.app.items[i]
        if not it["title"].strip():
            self.app.status("タイトルが空です。候補を選ぶか入力してください", "err")
            return
        it["status"] = "確認済"
        self.app.refresh_row(i)
        if i + 1 < len(self.app.items):
            self.app.select_index(i + 1)
        else:
            self.app.status("最後の行まで確認しました", "ok")

    def toggle_skip(self):
        i = self.app.sel_index()
        if i is None:
            return
        it = self.app.items[i]
        it["status"] = "除外" if it["status"] != "除外" else ("要確認" if it["title"] else "未検索")
        self.app.refresh_row(i)


# ============================================================== 括弧削除タブ
class BracketTab(ttk.Frame):
    def __init__(self, master, app):
        super().__init__(master)
        self.app = app
        self.vars = {lab: tk.BooleanVar(value=lab in DEFAULT_BRACKETS) for lab, _, _ in BRACKET_TYPES}
        self.only_var = tk.StringVar()
        self.tidy_var = tk.BooleanVar(value=True)
        self._build()
        for v in list(self.vars.values()) + [self.only_var, self.tidy_var]:
            v.trace_add("write", self.on_options_changed)

    def _build(self):
        p = {"padx": 6, "pady": 3}
        frm = ttk.LabelFrame(self, text="削除する括弧の種類(括弧ごと中身も削除します)")
        frm.pack(fill="x", **p)
        for k, (lab, _, _) in enumerate(BRACKET_TYPES):
            ttk.Checkbutton(frm, text=lab, variable=self.vars[lab]).grid(
                row=k // 6, column=k % 6, sticky="w", padx=10, pady=1)

        row = ttk.Frame(self)
        row.pack(fill="x", **p)
        ttk.Label(row, text="この語を含む括弧だけ削除:").pack(side="left")
        ttk.Entry(row, textvariable=self.only_var, width=24).pack(side="left", padx=4)
        ttk.Label(row, text="(空欄=すべて。例: 1080p)").pack(side="left")
        ttk.Checkbutton(row, variable=self.tidy_var, text="削除後の空白・記号を整理").pack(side="left", padx=14)

        btns = ttk.Frame(self)
        btns.pack(fill="x", **p)
        ttk.Button(btns, text="全件に適用", command=lambda: self.apply(range(len(self.app.items)))).pack(side="left")
        ttk.Button(btns, text="選択行に適用", command=lambda: self.apply(self.app.sel_indices())).pack(side="left", padx=6)
        ttk.Button(btns, text="変更予定を取り消す(全件)", command=self.cancel).pack(side="left")
        ttk.Button(btns, text="手動マーカーをリセット(全件)", command=self.reset_manual).pack(side="left", padx=6)

        ttk.Label(self, foreground="#555", justify="left", text=(
            "※ 一覧「現在のファイル名」列の赤い部分が削除されます。赤い部分をクリック＝解除 / 文字をドラッグ＝赤マーカーを追加\n"
            "※ 「適用」で「新しいタイトル」に結果が入り、「一括リネーム実行」で実際に名前が変わります")
        ).pack(anchor="w", **p)

    def _pairs(self):
        return [(o, c) for lab, o, c in BRACKET_TYPES if self.vars[lab].get()]

    @staticmethod
    def _base(it):
        """括弧削除の対象文字列。検索で決めたタイトルがあればそれ、無ければ現在のファイル名"""
        if it["status"] in ("要確認", "確認済") and it["title"]:
            return it["title"], False
        return os.path.splitext(it["name"])[0], True

    def on_options_changed(self, *_):
        """設定変更を一覧の表示(赤マーカー)に即反映"""
        try:
            if self.app.nb.index("current") == 1:
                self.app.refresh_all()
        except (tk.TclError, AttributeError):
            pass

    # ---- 削除範囲(自動検出 − 手動で解除したもの + 手動で追加したもの)
    @staticmethod
    def _stem(it):
        return os.path.splitext(it["name"])[0]

    def _auto_spans(self, it):
        pairs = self._pairs()
        return bracket_spans(self._stem(it), pairs, split_words(self.only_var.get())) if pairs else []

    def final_spans(self, it):
        n = len(self._stem(it))
        spans = [sp for sp in self._auto_spans(it) if sp not in it["off"]]
        spans += [sp for sp in it["on"] if sp[1] <= n]
        return _merge_spans(spans)

    def segments(self, it):
        """現在のファイル名を [(文字列, 削除されるか), ...] に分割。対象外の行はNone"""
        if it["status"] in ("除外", "完了", "検索中") or not self._base(it)[1]:
            return None
        stem, ext = os.path.splitext(it["name"])
        out, pos = [], 0
        for st, en in self.final_spans(it):
            if st > pos:
                out.append((stem[pos:st], False))
            out.append((stem[st:en], True))
            pos = en
        out.append((stem[pos:] + ext, False))
        return out

    # ---- 赤マーカーの手動編集(一覧上のクリック/ドラッグから呼ばれる)
    def add_marker(self, i, a, b):
        it = self.app.items[i]
        if not any(s <= a and b <= e for s, e in self.final_spans(it)):
            it["on"].append((a, b))
        self._after_edit(i, "赤マーカーを追加しました")

    def remove_marker_at(self, i, idx):
        it = self.app.items[i]
        changed = False
        for sp in list(it["on"]):
            if sp[0] <= idx < sp[1]:
                it["on"].remove(sp)
                changed = True
        for sp in self._auto_spans(it):
            if sp[0] <= idx < sp[1] and sp not in it["off"]:
                it["off"].add(sp)
                changed = True
        if changed:
            self._after_edit(i, "赤マーカーを外しました")

    def _after_edit(self, i, msg):
        it = self.app.items[i]
        if it["status"] == "変更予定":  # 適用済みの行は結果も更新する
            self._apply_one(it)
        self.app.refresh_row(i)
        self.app.status(msg, "info")

    def reset_manual(self):
        for i, it in enumerate(self.app.items):
            if it["on"] or it["off"]:
                it["on"], it["off"] = [], set()
                if it["status"] == "変更予定":
                    self._apply_one(it)
                self.app.refresh_row(i)
        self.app.status("手動のマーカー変更をリセットしました", "ok")

    # ---- 適用
    def _apply_one(self, it):
        if it["status"] in ("除外", "完了", "検索中"):
            return None
        pairs = self._pairs()
        only = split_words(self.only_var.get())
        base, is_orig = self._base(it)
        if is_orig:
            spans = self.final_spans(it)
        else:
            spans = bracket_spans(base, pairs, only) if pairs else []
        new = apply_spans(base, spans, self.tidy_var.get()) if spans else base
        if not spans or new == base:
            if it["status"] == "変更予定":  # 以前の適用結果をリセット
                it["title"], it["status"] = "", "未検索"
            return "none"
        if not sanitize(new):
            return "skip"
        it["title"] = new
        if it["status"] not in ("要確認", "確認済"):
            it["status"] = "変更予定"
        return "changed"

    def apply(self, indices):
        if not self._pairs() and not any(it["on"] for it in self.app.items):
            self.app.status("削除する括弧の種類を1つ以上選ぶか、赤マーカーを追加してください", "err")
            return
        changed = skipped = 0
        for i in indices:
            r = self._apply_one(self.app.items[i])
            if r:
                self.app.refresh_row(i)
            if r == "changed":
                changed += 1
            elif r == "skip":
                skipped += 1
        if changed or skipped:
            msg = f"括弧削除: {changed}件に適用しました(「新しいタイトル」列が変更後の名前です)"
            if skipped:
                msg += f" / 全部が削除対象で空になる {skipped}件はスキップ"
            self.app.status(msg, "ok")
        else:
            self.app.status("括弧削除: 削除対象の括弧が見つかりませんでした", "info")

    def cancel(self):
        n = 0
        for i, it in enumerate(self.app.items):
            if it["status"] == "変更予定":
                it["title"], it["status"] = "", "未検索"
                self.app.refresh_row(i)
                n += 1
        self.app.status(f"{n}件の変更予定を取り消しました", "ok")


# ===================================================================== 本体
class App(_Base):
    COLS = ("status", "orig", "query", "title")
    COL_TEXT = {"status": "状態", "orig": "現在のファイル名", "query": "検索キーワード",
                "title": "新しいタイトル(拡張子なし)"}
    COL_MIN = {"status": 80, "orig": 300, "query": 220, "title": 360}

    def __init__(self):
        super().__init__()
        self.title(APP_TITLE)
        self.sc = max(1.0, self.winfo_fpixels("1i") / 96.0)  # 画面の拡大率(DPI)
        self.base_fonts = {}
        for n in FONT_NAMES:
            try:
                self.base_fonts[n] = tkfont.nametofont(n).cget("size")
            except tk.TclError:
                pass
        self.zoom = 100
        self._fit_pending = False
        self._ov = {}  # 赤マーカー用の重ね描きウィジェット
        self._ov_pending = False
        self._sash_pref = {}  # タブごとに手で決めた下部の高さ
        self._drag = None  # 赤マーカーのドラッグ状態
        self._auto_sash = None

        self.items = []
        self.root_folder = ""
        self.last_log = []  # 直前のリネーム [(item, old, new)] (元に戻す用・メモリ上)
        self.folder_var = tk.StringVar()
        self.sub_var = tk.BooleanVar(value=False)
        self.logfile_var = tk.BooleanVar(value=False)
        self.confirm_var = tk.BooleanVar(value=False)
        self.zoom_var = tk.StringVar(value="100%")

        self._build()
        w = min(int(1150 * self.sc), self.winfo_screenwidth() - 80)
        h = min(int(860 * self.sc), self.winfo_screenheight() - 100)
        self.geometry(f"{w}x{h}")
        self.minsize(min(int(760 * self.sc), w), min(int(520 * self.sc), h))
        z = load_settings().get("zoom", 100)
        self.set_zoom(z if isinstance(z, int) and 50 <= z <= 500 else 100, save=False)
        self.after(250, self._reset_sash)
        if DND_FILES:
            self._register_drop(self)

        self.bind_all("<Control-MouseWheel>", lambda e: self.zoom_step(1 if e.delta > 0 else -1))
        self.bind_all("<Control-plus>", lambda e: self.zoom_step(1))
        self.bind_all("<Control-equal>", lambda e: self.zoom_step(1))
        self.bind_all("<Control-minus>", lambda e: self.zoom_step(-1))
        self.bind_all("<Control-Key-0>", lambda e: self.set_zoom(100))

    # ------------------------------------------------------------ UI
    def _build(self):
        pad = {"padx": 6, "pady": 4}
        top = ttk.Frame(self)
        top.pack(side="top", fill="x", **pad)
        ttk.Label(top, text="フォルダ:").grid(row=0, column=0, sticky="w")
        ttk.Entry(top, textvariable=self.folder_var).grid(row=0, column=1, sticky="ew", padx=4)
        ttk.Button(top, text="参照...", command=self.browse).grid(row=0, column=2)
        ttk.Checkbutton(top, text="サブフォルダも含める", variable=self.sub_var).grid(row=0, column=3, padx=8)
        ttk.Button(top, text="読み込み", command=self.load).grid(row=0, column=4)
        ttk.Button(top, text="一覧クリア", command=self.clear_list).grid(row=0, column=5, padx=(6, 0))
        ttk.Label(top, foreground="#0a5", text=(
            "※ フォルダ・ファイルをドラッグ＆ドロップで追加 ／ 青いバーをドラッグすると一覧とタブの高さを調整" if DND_FILES
            else "※ ドラッグ＆ドロップ機能(tkinterdnd2)が未導入のため「参照」を使ってください")
        ).grid(row=1, column=0, columnspan=3, sticky="w", pady=(2, 0))
        zf = ttk.Frame(top)
        zf.grid(row=1, column=3, columnspan=3, sticky="e", pady=(2, 0))
        ttk.Label(zf, text="文字サイズ(Ctrl+ホイール):").pack(side="left")
        cb = ttk.Combobox(zf, textvariable=self.zoom_var, values=[f"{z}%" for z in ZOOM_VALUES],
                          state="readonly", width=6)
        cb.pack(side="left", padx=4)
        cb.bind("<<ComboboxSelected>>", lambda e: self.set_zoom(int(self.zoom_var.get().rstrip("%"))))
        top.columnconfigure(1, weight=1)

        # 下側(状態表示・ボタン・タブ)を先に確保する → ウィンドウを小さくしても隠れない
        bot = ttk.Frame(self)
        bot.pack(side="bottom", fill="x", **pad)
        self.status_lbl = ttk.Label(bot, text="準備完了。フォルダ・ファイルを追加してください", anchor="w", justify="left")
        self.status_lbl.pack(side="top", fill="x")
        bot.bind("<Configure>", lambda e: self.status_lbl.config(wraplength=max(200, e.width - 20)))
        rowa = ttk.Frame(bot)
        rowa.pack(side="top", fill="x", pady=(4, 0))
        self.prog = ttk.Progressbar(rowa, length=160, mode="determinate")
        self.prog.pack(side="left")
        self.prog_lbl = ttk.Label(rowa, text="")
        self.prog_lbl.pack(side="left", padx=8)
        ttk.Checkbutton(rowa, text="ログCSVを保存", variable=self.logfile_var).pack(side="right", padx=6)
        ttk.Checkbutton(rowa, text="実行前に確認する", variable=self.confirm_var).pack(side="right", padx=6)
        rowb = ttk.Frame(bot)
        rowb.pack(side="top", fill="x", pady=(4, 0))
        ttk.Button(rowb, text="一括リネーム実行", command=self.do_rename).pack(side="right")
        ttk.Button(rowb, text="元に戻す", command=self.undo).pack(side="right", padx=6)
        ttk.Button(rowb, text="全て確認済みにする", command=self.confirm_all).pack(side="right")

        # 上(一覧)と下(タブ)の境界線をドラッグして、大きさの比率を自由に変えられる
        self.sash_w = max(10, int(11 * self.sc))
        self.paned = tk.PanedWindow(
            self, orient="vertical", sashwidth=self.sash_w, sashrelief="raised", sashcursor="sb_v_double_arrow",
            showhandle=True, handlesize=max(10, int(11 * self.sc)), bd=0, bg="#2f6fd6", opaqueresize=True)
        self.paned.pack(side="top", fill="both", expand=True, **pad)
        mid = ttk.Frame(self.paned)
        self.nb = ttk.Notebook(self.paned)
        self.paned.add(mid, stretch="always", minsize=int(90 * self.sc))
        self.paned.add(self.nb, stretch="never", minsize=int(50 * self.sc))
        self.paned.bind("<ButtonRelease-1>", self._on_sash_release)
        self.search_tab = SearchTab(self.nb, self)
        self.bracket_tab = BracketTab(self.nb, self)
        self.nb.add(self.search_tab, text=" ネット検索 ")
        self.nb.add(self.bracket_tab, text=" 括弧削除 ")
        self.nb.bind("<<NotebookTabChanged>>", lambda e: self._on_tab())

        self.tree = ttk.Treeview(mid, columns=self.COLS, show="headings", selectmode="extended", height=6)
        for c in self.COLS:
            self.tree.heading(c, text=self.COL_TEXT[c])
            self.tree.column(c, width=self.COL_MIN[c], anchor="w", stretch=(c == "title"))
        vsb = ttk.Scrollbar(mid, orient="vertical", command=self.tree.yview)
        hsb = ttk.Scrollbar(mid, orient="horizontal", command=self.tree.xview)
        self.tree.configure(
            yscrollcommand=lambda a, b: (vsb.set(a, b), self._sched_overlay()),
            xscrollcommand=lambda a, b: (hsb.set(a, b), self._sched_overlay()))
        for seq in ("<Configure>", "<B1-Motion>", "<ButtonRelease-1>"):  # 列幅変更・リサイズ時に位置を更新
            self.tree.bind(seq, self._sched_overlay, add="+")
        self.tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        mid.columnconfigure(0, weight=1)
        mid.rowconfigure(0, weight=1)
        self.tree.tag_configure("ok", background="#dff5df")
        self.tree.tag_configure("plan", background="#fff3c4")
        self.tree.tag_configure("ng", background="#fbe0e0")
        self.tree.tag_configure("skip", foreground="#999999")
        self.tree.tag_configure("done", background="#d6e8fb")
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.on_select())

    # ------------------------------------------------------------ 文字サイズ
    def set_zoom(self, z, save=True):
        self.zoom = int(z)
        self.zoom_var.set(f"{self.zoom}%")
        for n, base in self.base_fonts.items():
            size = int(round(abs(base) * self.zoom / 100.0)) or 1
            try:
                tkfont.nametofont(n).configure(size=size if base > 0 else -size)
            except tk.TclError:
                pass
        lh = tkfont.nametofont("TkDefaultFont").metrics("linespace")
        ttk.Style(self).configure("Treeview", rowheight=int(lh * 1.5) + 4)
        self.prog.config(length=int(160 * self.sc * self.zoom / 100))
        self.update_idletasks()
        # 内容が収まるよう、必要ならウィンドウを広げる
        w = min(max(self.winfo_width(), self.winfo_reqwidth()), self.winfo_screenwidth())
        h = min(max(self.winfo_height(), self.winfo_reqheight()), self.winfo_screenheight() - 80)
        self.geometry(f"{w}x{h}")
        self._schedule_fit()
        self._sash_pref.clear()
        self.after(80, self._reset_sash)
        if save:
            save_settings({"zoom": self.zoom})
            self.status(f"文字サイズを {self.zoom}% にしました", "info")

    def zoom_step(self, d):
        vals = ZOOM_VALUES
        cur = min(range(len(vals)), key=lambda i: abs(vals[i] - self.zoom))
        nxt = max(0, min(len(vals) - 1, cur + d))
        if vals[nxt] != self.zoom:
            self.set_zoom(vals[nxt])
        return "break"

    # ------------------------------------------------------------ 上下の境界線
    def _cur_tab(self):
        try:
            return self.nb.index("current")
        except tk.TclError:
            return 0

    def _tab_need(self, idx):
        """表示中のタブの内容がちょうど収まる高さ(タブごとに異なる)"""
        tabs = [self.search_tab, self.bracket_tab]
        for t in tabs:
            t.update_idletasks()
        overhead = max(0, self.nb.winfo_reqheight() - max(t.winfo_reqheight() for t in tabs))
        return tabs[min(idx, len(tabs) - 1)].winfo_reqheight() + overhead + 8

    def request_sash_auto(self):
        """手動で決めた高さを捨てて、タブの内容に合わせ直す"""
        self._sash_pref.pop(self._cur_tab(), None)
        self.after_idle(self._reset_sash)

    def _reset_sash(self):
        """下部(タブ)の高さを、手動設定があればそれ、無ければタブの内容に合わせて自動で決める"""
        self.update_idletasks()
        idx = self._cur_tab()
        bottom = self._sash_pref.get(idx)
        if bottom is None:
            bottom = self._tab_need(idx)
        pos = max(int(110 * self.sc), self.paned.winfo_height() - bottom - self.sash_w)
        try:
            self.paned.sash_place(0, 0, pos)
            self._auto_sash = self.paned.sash_coord(0)[1]
        except tk.TclError:
            pass

    def _on_sash_release(self, _e=None):
        """境界線を手で動かしたら、そのタブの高さとして覚える"""
        try:
            y = self.paned.sash_coord(0)[1]
            if self._auto_sash is None or abs(y - self._auto_sash) <= 2:
                return
            self._sash_pref[self._cur_tab()] = max(0, self.paned.winfo_height() - y - self.sash_w)
            self._auto_sash = y
        except tk.TclError:
            pass

    # ------------------------------------------------------------ 状態表示
    def status(self, msg, kind="ok"):
        color = {"ok": "#0a6b2d", "err": "#b00020", "info": "#333333"}.get(kind, "#333333")
        self.status_lbl.config(text=f"[{time.strftime('%H:%M:%S')}] {msg}", foreground=color)

    def set_progress(self, done, total):
        if total == 0:
            self.prog.config(value=0)
            self.prog_lbl.config(text="")
            return
        self.prog.config(maximum=total, value=done)
        self.prog_lbl.config(text=f"検索中... {done}/{total}" if done < total else f"検索完了 ({total}件)")

    # ------------------------------------------------------------ 一覧操作API
    def _on_bracket(self):
        try:
            return self.nb.index("current") == 1
        except (tk.TclError, AttributeError):
            return False

    def _on_tab(self):
        if not hasattr(self, "tree"):
            return
        # 括弧削除タブでは「検索キーワード」列を隠し、現在のファイル名に削除マーカーを表示する
        self.tree.configure(displaycolumns=("status", "orig", "title") if self._on_bracket() else self.COLS)
        self.refresh_all()
        self.on_select()
        self.after_idle(self._reset_sash)  # 下部の高さをタブに合わせて自動調整

    # ------------------------------------------------------------ 赤マーカー(削除される文字)
    ROW_BG = {"確認済": "#dff5df", "変更予定": "#fff3c4", "失敗": "#fbe0e0",
              "候補なし": "#fbe0e0", "完了": "#d6e8fb"}

    def _sched_overlay(self, *_):
        if not self._ov_pending:
            self._ov_pending = True
            self.after_idle(self._update_overlays)

    def _clear_overlays(self):
        for t in self._ov.values():
            t.destroy()
        self._ov = {}

    def _make_overlay(self, iid):
        t = tk.Text(self.tree, height=1, wrap="none", bd=0, highlightthickness=0,
                    padx=int(5 * self.sc), pady=0, cursor="xterm", font="TkDefaultFont",
                    takefocus=0, exportselection=False, insertwidth=0)
        t.tag_configure("del", background="#e53935", foreground="#ffffff")   # 赤いマーカー
        t.tag_configure("drag", background="#ff9800", foreground="#000000")  # ドラッグ中の範囲
        t.tag_raise("drag")
        t.bind("<Button-1>", lambda e, i=iid: self._ov_press(i, e))
        t.bind("<B1-Motion>", lambda e, i=iid: self._ov_motion(i, e))
        t.bind("<ButtonRelease-1>", lambda e, i=iid: self._ov_release(i, e))
        t.bind("<MouseWheel>", lambda e: (self.tree.yview_scroll(-1 if e.delta > 0 else 1, "units"), "break")[1])
        if DND_FILES:
            self._register_drop(t)
        self._ov[iid] = t
        return t

    def _forward(self, iid, e, seq):
        """行の選択だけ一覧に伝える"""
        bb = self.tree.bbox(iid, "orig")
        if bb:
            self.tree.event_generate(seq, x=bb[0] + e.x, y=bb[1] + e.y, state=e.state)

    @staticmethod
    def _char_at(t, e):
        try:
            return int(t.index(f"@{e.x},{e.y}").split(".")[1])
        except (tk.TclError, ValueError):
            return None

    def _ov_press(self, iid, e):
        self._forward(iid, e, "<Button-1>")
        col = self._char_at(e.widget, e)
        n = getattr(e.widget, "_stem_len", 0)
        start = col if (col is not None and col < n) else None
        self._drag = {"iid": iid, "start": start, "cur": start, "moved": False}
        return "break"

    def _ov_motion(self, iid, e):
        d = self._drag
        if not d or d["iid"] != iid or d["start"] is None:
            return "break"
        col = self._char_at(e.widget, e)
        if col is None:
            return "break"
        n = getattr(e.widget, "_stem_len", 0)
        d["cur"] = max(0, min(col, n - 1))
        d["moved"] = d["cur"] != d["start"]
        try:
            e.widget.tag_remove("drag", "1.0", "end")
            if d["moved"]:
                a, b = sorted((d["start"], d["cur"]))
                e.widget.tag_add("drag", f"1.{a}", f"1.{b + 1}")
        except tk.TclError:
            pass
        return "break"

    def _ov_release(self, iid, e):
        d, self._drag = self._drag, None
        try:
            e.widget.tag_remove("drag", "1.0", "end")
        except tk.TclError:
            pass
        if not d or d["iid"] != iid or d["start"] is None:
            return "break"
        i = int(iid)
        if d["moved"]:  # ドラッグ: 範囲を赤マーカーに追加
            a, b = sorted((d["start"], d["cur"]))
            self.bracket_tab.add_marker(i, a, b + 1)
        else:  # クリック: クリックした赤マーカーを解除
            self.bracket_tab.remove_marker_at(i, d["start"])
        return "break"

    def _update_overlays(self):
        """括弧削除タブ表示中、現在のファイル名の削除部分に赤いマーカーを重ねて表示する"""
        self._ov_pending = False
        if not self._on_bracket() or not self.items:
            for t in self._ov.values():
                t.place_forget()
            return
        lh = tkfont.nametofont("TkDefaultFont").metrics("linespace")
        step, y, vis = max(4, lh // 2), 2, []
        height = self.tree.winfo_height()
        while y < height:  # 画面に見えている行を集める
            iid = self.tree.identify_row(y)
            if iid and (not vis or vis[-1] != iid):
                vis.append(iid)
            y += step
        selected = set(self.tree.selection())
        shown = set()
        for iid in vis:
            i = int(iid)
            if i >= len(self.items):
                continue
            it = self.items[i]
            segs = self.bracket_tab.segments(it)
            bb = self.tree.bbox(iid, "orig") if segs else ""
            if not segs or not bb:
                continue
            x, yy, w, h = bb
            if iid in selected:
                bg, fg = "#0078d7", "#ffffff"
            else:
                bg = self.ROW_BG.get(it["status"], "#ffffff")
                fg = "#999999" if it["status"] == "除外" else "#000000"
            t = self._ov.get(iid) or self._make_overlay(iid)
            t._stem_len = len(os.path.splitext(it["name"])[0])
            sig = (segs, bg, fg, self.zoom, h)
            if getattr(t, "_sig", None) != sig:
                t._sig = sig
                t.config(state="normal", bg=bg, fg=fg, pady=max(0, (h - lh) // 2 - 1))
                t.delete("1.0", "end")
                for text, deleted in segs:
                    t.insert("end", text, "del" if deleted else ())
                t.config(state="disabled")
            t.place(x=x, y=yy, width=w, height=h)
            shown.add(iid)
        for iid in list(self._ov):
            if iid not in shown:
                self._ov[iid].place_forget()
        if len(self._ov) > 300:  # 増えすぎたら見えていないものを破棄
            for iid in [k for k in self._ov if k not in shown]:
                self._ov.pop(iid).destroy()

    def refresh_all(self):
        for i in range(len(self.items)):
            self.refresh_row(i)

    def on_select(self):
        self.search_tab.on_select()
        self._sched_overlay()

    def index_of(self, it):
        for i, x in enumerate(self.items):
            if x is it:
                return i
        return None

    def sel_index(self):
        s = self.tree.selection()
        return int(s[0]) if s else None

    def sel_indices(self):
        return sorted(int(x) for x in self.tree.selection())

    def select_index(self, i):
        iid = str(i)
        self.tree.selection_set(iid)
        self.tree.focus(iid)
        self.tree.see(iid)

    def _cell_texts(self, it):
        name = it["name"]
        return (it["status"], name, it["query"], it["title"])

    def refresh_row(self, i):
        it = self.items[i]
        tag = {"確認済": "ok", "変更予定": "plan", "失敗": "ng", "候補なし": "ng",
               "除外": "skip", "完了": "done"}.get(it["status"])
        self.tree.item(str(i), values=self._cell_texts(it), tags=(tag,) if tag else ())
        self._schedule_fit()
        self._sched_overlay()

    def rebuild_tree(self):
        self._clear_overlays()
        self.tree.delete(*self.tree.get_children())
        for i in range(len(self.items)):
            self.tree.insert("", "end", iid=str(i), values=("", "", "", ""))
            self.refresh_row(i)
        self.search_tab.msg_var.set("")
        self.on_select()

    def _schedule_fit(self):
        if not self._fit_pending:
            self._fit_pending = True
            self.after_idle(self._autofit)

    def _autofit(self):
        """列幅を内容に合わせる(長いタイトルが「…」で省略されないように)。はみ出す分は横スクロール"""
        self._fit_pending = False
        f = tkfont.nametofont("TkDefaultFont")
        hf = tkfont.nametofont("TkHeadingFont")
        z = self.sc * self.zoom / 100.0
        pad = int(28 * z)
        cap = int(6000 * z)
        for k, c in enumerate(self.COLS):
            w = hf.measure(self.COL_TEXT[c]) + pad
            for it in self.items:
                w = max(w, f.measure(self._cell_texts(it)[k]) + pad)
            w = max(int(self.COL_MIN[c] * z), min(w, cap))
            self.tree.column(c, width=w, minwidth=int(60 * z), stretch=(c == "title"))
        self._sched_overlay()

    # ------------------------------------------------------------ 読み込み
    def browse(self):
        d = filedialog.askdirectory(title="フォルダを選択")
        if d:
            self.folder_var.set(os.path.normpath(d))
            self.load()

    def load(self):
        folder = self.folder_var.get().strip().strip('"')
        if not os.path.isdir(folder):
            self.status("フォルダが見つかりません", "err")
            return
        self.root_folder = folder
        self.items = []
        self.add_paths([folder])

    def clear_list(self):
        self.items = []
        self.rebuild_tree()
        self.status("一覧をクリアしました", "info")

    def _register_drop(self, w):
        try:
            w.drop_target_register(DND_FILES)
            w.dnd_bind("<<Drop>>", self._on_drop)
        except Exception:  # noqa: BLE001
            pass
        for c in w.winfo_children():
            self._register_drop(c)

    def _on_drop(self, event):
        paths = list(self.tk.splitlist(event.data))
        if len(paths) == 1 and os.path.isdir(paths[0]):
            self.folder_var.set(os.path.normpath(paths[0]))
        self.add_paths(paths)
        return event.action

    def add_paths(self, paths):
        """フォルダ/ファイルを一覧に追加(重複は無視)"""
        found = []
        for p in paths:
            p = os.path.normpath(p)
            if os.path.isdir(p):
                if self.sub_var.get():
                    for r, _, fs in os.walk(p):
                        found += [os.path.join(r, f) for f in fs]
                else:
                    found += [os.path.join(p, f) for f in os.listdir(p)
                              if os.path.isfile(os.path.join(p, f))]
            elif os.path.isfile(p):
                found.append(p)
        exist = {os.path.normcase(it["path"]) for it in self.items}
        new = []
        for p in found:
            k = os.path.normcase(p)
            if os.path.splitext(p)[1].lower() in VIDEO_EXTS and k not in exist:
                exist.add(k)
                new.append(p)
        new.sort(key=lambda p: natural_key(p))
        for p in new:
            stem = os.path.splitext(os.path.basename(p))[0]
            hint = make_hint(stem)
            self.items.append({
                "path": p, "name": os.path.basename(p), "hint": hint,
                "query": hint, "custom": False, "raw": [], "cands": [], "title": "",
                "status": "未検索", "err": "", "token": 0, "on": [], "off": set(),
            })
        if new and not self.root_folder:
            self.root_folder = os.path.dirname(new[0])
        self.rebuild_tree()
        if new:
            self.status(f"{len(new)}件を追加しました(合計 {len(self.items)}件)", "ok")
        else:
            self.status("追加できる映像ファイルが見つかりませんでした", "err")

    def confirm_all(self):
        n = 0
        for i, it in enumerate(self.items):
            if it["status"] in ("要確認", "変更予定") and it["title"].strip():
                it["status"] = "確認済"
                self.refresh_row(i)
                n += 1
        self.status(f"{n}件を確認済みにしました", "ok")

    # ------------------------------------------------------------ リネーム
    def ask_confirm(self, text):
        """文字サイズ設定が反映される確認ダイアログ(任意)"""
        dlg = tk.Toplevel(self)
        dlg.title(APP_TITLE)
        dlg.transient(self)
        res = {"ok": False}
        box = tk.Text(dlg, wrap="char", width=70, height=14, font="TkDefaultFont")
        box.insert("1.0", text)
        box.config(state="disabled")
        box.pack(fill="both", expand=True, padx=8, pady=8)
        bf = ttk.Frame(dlg)
        bf.pack(pady=(0, 8))

        def done(v):
            res["ok"] = v
            dlg.destroy()
        ttk.Button(bf, text="実行", command=lambda: done(True)).pack(side="left", padx=6)
        ttk.Button(bf, text="キャンセル", command=lambda: done(False)).pack(side="left", padx=6)
        dlg.bind("<Escape>", lambda e: done(False))
        dlg.update_idletasks()
        x = self.winfo_rootx() + 60
        y = self.winfo_rooty() + 60
        dlg.geometry(f"+{x}+{y}")
        dlg.grab_set()
        self.wait_window(dlg)
        return res["ok"]

    def do_rename(self):
        targets = [it for it in self.items
                   if it["status"] in RENAME_TARGET_STATUS and it["title"].strip()]
        if not targets:
            self.status("リネーム対象がありません(タイトルを決めるか、括弧削除を適用してください)", "err")
            return
        if self.confirm_var.get():
            lines = [f"{len(targets)}件の名前を変更します。\n"]
            for it in targets[:30]:
                lines.append(f"・{it['name']}\n   → {sanitize(it['title'])}{os.path.splitext(it['name'])[1]}")
            if len(targets) > 30:
                lines.append(f"...ほか{len(targets) - 30}件")
            if not self.ask_confirm("\n".join(lines)):
                self.status("リネームをキャンセルしました", "info")
                return

        log, errors = [], []
        for it in targets:
            old = it["path"]
            d, fn = os.path.split(old)
            ext = os.path.splitext(fn)[1]
            base = sanitize(it["title"])
            if not base:
                errors.append(f"{fn}: タイトルが無効")
                continue
            new = os.path.join(d, base + ext)
            if os.path.normcase(new) == os.path.normcase(old):
                it["status"] = "完了"
                continue
            n, cand = 2, new
            while os.path.exists(cand):
                cand = os.path.join(d, f"{base} ({n}){ext}")
                n += 1
            try:
                os.rename(old, cand)
            except OSError as e:
                errors.append(f"{fn}: {e}")
                continue
            log.append((it, old, cand))
            it["path"], it["name"], it["status"] = cand, os.path.basename(cand), "完了"
            it["on"], it["off"] = [], set()

        self.last_log = log
        for i in range(len(self.items)):
            self.refresh_row(i)
        self.on_select()

        extra = ""
        if log and self.logfile_var.get():
            stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            logpath = os.path.join(self._log_dir(log), f"rename_log_{stamp}.csv")
            try:
                with open(logpath, "w", newline="", encoding="utf-8-sig") as f:
                    w = csv.writer(f)
                    w.writerow(["old_path", "new_path"])
                    w.writerows((o, n) for _, o, n in log)
                extra = f" / ログ: {logpath}"
            except OSError as e:
                errors.append(f"ログ保存失敗: {e}")
        msg = f"完了: {len(log)}件の名前を変更しました(「元に戻す」で復元できます){extra}"
        if errors:
            msg += f" / エラー{len(errors)}件: " + " | ".join(errors[:3])
        self.status(msg, "err" if errors else "ok")

    def _log_dir(self, log):
        dirs = [os.path.dirname(n) for _, _, n in log]
        try:
            return os.path.commonpath(dirs)
        except ValueError:  # ドライブが異なる等
            return dirs[0]

    def undo(self):
        if not self.last_log:
            self._undo_from_csv()
            return
        ok, ng = 0, []
        for it, old, new in reversed(self.last_log):
            try:
                if os.path.exists(new) and not os.path.exists(old):
                    os.rename(new, old)
                    it["path"], it["name"], it["status"] = old, os.path.basename(old), "確認済"
                    it["on"], it["off"] = [], set()
                    ok += 1
                else:
                    ng.append(os.path.basename(new))
            except OSError as e:
                ng.append(f"{os.path.basename(new)}: {e}")
        self.last_log = []
        for i in range(len(self.items)):
            self.refresh_row(i)
        self.on_select()
        msg = f"完了: {ok}件を元の名前に戻しました"
        if ng:
            msg += f" / 戻せなかった{len(ng)}件: " + " | ".join(ng[:3])
        self.status(msg, "err" if ng else "ok")

    def _undo_from_csv(self):
        path = filedialog.askopenfilename(
            title="元に戻す履歴がありません。ログCSVを選択してください",
            initialdir=self.root_folder or None,
            filetypes=[("リネームログ", "rename_log_*.csv"), ("CSV", "*.csv")])
        if not path:
            self.status("元に戻す履歴がありません", "info")
            return
        try:
            with open(path, newline="", encoding="utf-8-sig") as f:
                rows = list(csv.reader(f))[1:]
        except OSError as e:
            self.status(f"ログを読めません: {e}", "err")
            return
        ok, ng = 0, []
        for old, new in reversed(rows):
            try:
                if os.path.exists(new) and not os.path.exists(old):
                    os.rename(new, old)
                    ok += 1
                else:
                    ng.append(os.path.basename(new))
            except OSError as e:
                ng.append(f"{os.path.basename(new)}: {e}")
        msg = f"完了: ログから{ok}件を元に戻しました(一覧は「読み込み」で更新してください)"
        if ng:
            msg += f" / 戻せなかった{len(ng)}件: " + " | ".join(ng[:3])
        self.status(msg, "err" if ng else "ok")


def main():
    try:  # 高DPIでぼやけないように
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:  # noqa: BLE001
        pass
    App().mainloop()


if __name__ == "__main__":
    main()
