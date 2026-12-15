# -*- coding: utf-8 -*-
"""ファイル名一括変更ソフト (Windows用 / tkinter)

共通: フォルダ・ファイルのドラッグ&ドロップ追加 / 一覧で確認 / 一括リネーム / 元に戻す
機能(タブ):
  - ネット検索 : ファイル名をヒントにDuckDuckGoでタイトル候補を検索して置き換える
  - 括弧削除   : [ ] ( ) 【 】 などを中身ごと一括削除する
"""
import csv
import datetime
import os
import queue
import re
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox, ttk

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
MAX_NAME_LEN = 150
RENAME_TARGET_STATUS = ("確認済", "要確認", "変更予定")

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


def remove_brackets(text: str, pairs, only_with=(), tidy=True) -> str:
    """括弧(中身ごと)を削除。入れ子対応。only_withがあれば、その語を含む括弧だけ削除"""
    pats = []
    for o, c in pairs:
        eo, ec = re.escape(o), re.escape(c)
        pats.append(re.compile(f"{eo}([^{eo}{ec}]*){ec}"))

    def repl(m):
        inner = m.group(1)
        if only_with and not any(w.lower() in inner.lower() for w in only_with):
            return m.group(0)
        return " " if tidy else ""

    t = text
    while True:
        prev = t
        for p in pats:
            t = p.sub(repl, t)
        if t == prev:
            break
    if tidy:
        t = re.sub(r"\s+", " ", t).strip(" 　-_.")
    return t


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


# ============================================================ ネット検索タブ
class SearchTab(ttk.Frame):
    def __init__(self, master, app):
        super().__init__(master)
        self.app = app
        self.task_q = queue.Queue()
        self.res_q = queue.Queue()
        self.total = self.done = 0

        self.extra_var = tk.StringVar()
        self.region_var = tk.StringVar(value=REGIONS[0][0])
        self.ng_var = tk.StringVar()
        self.site_ex_var = tk.StringVar()
        self.site_var = tk.StringVar()
        self.ngtitle_var = tk.StringVar(value="一覧 ランキング まとめ 通販 比較")
        self.strip_code_var = tk.BooleanVar(value=True)
        self.query_var = tk.StringVar()
        self.title_var = tk.StringVar()
        self.msg_var = tk.StringVar()
        self._build()
        self.strip_code_var.trace_add("write", self.reapply)
        for _ in range(NUM_WORKERS):
            threading.Thread(target=self._worker, daemon=True).start()
        self.after(150, self._poll)
        if DDGS is None:
            messagebox.showwarning(APP_TITLE, "検索ライブラリ(ddgs)が入っていません。\npip install ddgs を実行してください。")

    # ------------------------------------------------------------ UI
    def _build(self):
        p = {"padx": 6, "pady": 3}
        r0 = ttk.Frame(self)
        r0.pack(fill="x", **p)
        ttk.Label(r0, text="検索に追加する語:").pack(side="left")
        ttk.Entry(r0, textvariable=self.extra_var, width=22).pack(side="left", padx=4)
        ttk.Label(r0, text="(例: 映画 / アニメ)").pack(side="left")
        ttk.Label(r0, text="  検索地域:").pack(side="left")
        ttk.Combobox(r0, textvariable=self.region_var, values=[r[0] for r in REGIONS],
                     state="readonly", width=16).pack(side="left", padx=4)
        ttk.Button(r0, text="全件検索", command=self.search_all).pack(side="right")

        opt = ttk.LabelFrame(self, text="検索オプション(スペース区切りで複数可)")
        opt.pack(fill="x", **p)
        for r, c, lab, var in ((0, 0, "除外ワード:", self.ng_var), (0, 2, "除外サイト:", self.site_ex_var),
                               (1, 0, "優先サイト:", self.site_var), (1, 2, "候補から外す語:", self.ngtitle_var)):
            ttk.Label(opt, text=lab).grid(row=r, column=c, sticky="w", padx=6, pady=1)
            ttk.Entry(opt, textvariable=var).grid(row=r, column=c + 1, sticky="ew", padx=4, pady=1)
        ttk.Checkbutton(opt, variable=self.strip_code_var,
                        text="検索ワードのビデオコード(例: ABC-123)を候補から自動で削除する"
                        ).grid(row=2, column=0, columnspan=4, sticky="w", padx=6, pady=1)
        opt.columnconfigure(1, weight=1)
        opt.columnconfigure(3, weight=1)

        det = ttk.LabelFrame(self, text="選択中のファイルを確認")
        det.pack(fill="x", **p)
        self.name_lbl = ttk.Label(det, text="(未選択)", foreground="#444")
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
        lsb = ttk.Scrollbar(lbf, orient="vertical", command=self.lb.yview)
        self.lb.configure(yscrollcommand=lsb.set)
        self.lb.pack(side="left", fill="both", expand=True)
        lsb.pack(side="right", fill="y")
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
        ttk.Label(det, textvariable=self.msg_var, foreground="#b00020").grid(
            row=4, column=0, columnspan=3, sticky="w", padx=6)
        det.columnconfigure(1, weight=1)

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
            messagebox.showinfo(APP_TITLE, "先にフォルダ・ファイルを追加してください。")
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
        if n == 0:
            messagebox.showinfo(APP_TITLE, "検索対象がありません。")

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
        for i, it in enumerate(self.app.items):
            if it["status"] == "要確認" and it["raw"]:
                old_first = it["cands"][0] if it["cands"] else None
                it["cands"] = self.derive(it)
                if it["title"] == old_first:
                    it["title"] = it["cands"][0]
                self.app.refresh_row(i)
        self.on_select()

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
            messagebox.showinfo(APP_TITLE, "タイトルが空です。候補を選ぶか入力してください。")
            return
        it["status"] = "確認済"
        self.app.refresh_row(i)
        if i + 1 < len(self.app.items):
            self.app.select_index(i + 1)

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

    def _build(self):
        p = {"padx": 6, "pady": 4}
        frm = ttk.LabelFrame(self, text="削除する括弧の種類(括弧ごと中身も削除します)")
        frm.pack(fill="x", **p)
        for k, (lab, _, _) in enumerate(BRACKET_TYPES):
            ttk.Checkbutton(frm, text=lab, variable=self.vars[lab]).grid(
                row=k // 6, column=k % 6, sticky="w", padx=10, pady=2)

        row = ttk.Frame(self)
        row.pack(fill="x", **p)
        ttk.Label(row, text="この語を含む括弧だけ削除:").pack(side="left")
        ttk.Entry(row, textvariable=self.only_var, width=28).pack(side="left", padx=4)
        ttk.Label(row, text="(空欄=すべて削除。例: 1080p x264 )").pack(side="left")

        ttk.Checkbutton(self, variable=self.tidy_var,
                        text="削除後に余分な空白や先頭・末尾の記号(- _ .)を整理する").pack(anchor="w", **p)

        btns = ttk.Frame(self)
        btns.pack(fill="x", **p)
        ttk.Button(btns, text="全件に適用", command=lambda: self.apply(range(len(self.app.items)))).pack(side="left")
        ttk.Button(btns, text="選択行に適用", command=lambda: self.apply(self.app.sel_indices())).pack(side="left", padx=6)
        ttk.Button(btns, text="括弧削除の変更予定を取り消す(全件)", command=self.cancel).pack(side="left")

        ttk.Label(self, foreground="#555", justify="left", text=(
            "・適用すると一覧の「新しいタイトル」に結果が入ります(状態: 変更予定)。\n"
            "・実際のファイル名は「一括リネーム実行」を押すまで変わりません。\n"
            "・ネット検索で採用したタイトルに対しても適用できます。\n"
            "・括弧の中身を含めて全部消えてしまう名前は、変更せずスキップします。")
        ).pack(anchor="w", padx=8, pady=2)

    def apply(self, indices):
        pairs = [(o, c) for lab, o, c in BRACKET_TYPES if self.vars[lab].get()]
        if not pairs:
            messagebox.showinfo(APP_TITLE, "削除する括弧の種類を1つ以上選んでください。")
            return
        only = split_words(self.only_var.get())
        changed = skipped = 0
        for i in indices:
            it = self.app.items[i]
            if it["status"] in ("除外", "完了", "検索中"):
                continue
            base = it["title"] or os.path.splitext(it["name"])[0]
            new = remove_brackets(base, pairs, only, self.tidy_var.get())
            if new == base:
                continue
            if not sanitize(new):
                skipped += 1
                continue
            it["title"] = new
            if it["status"] in ("未検索", "候補なし", "失敗", "変更予定"):
                it["status"] = "変更予定"
            self.app.refresh_row(i)
            changed += 1
        self.app.on_select()
        msg = f"{changed}件に括弧削除を適用しました。"
        if skipped:
            msg += f"\n(全部が括弧で空になるため {skipped}件はスキップ)"
        if not changed and not skipped:
            msg = "削除対象の括弧が見つかりませんでした。"
        messagebox.showinfo(APP_TITLE, msg)

    def cancel(self):
        n = 0
        for i, it in enumerate(self.app.items):
            if it["status"] == "変更予定":
                it["title"], it["status"] = "", "未検索"
                self.app.refresh_row(i)
                n += 1
        self.app.on_select()
        messagebox.showinfo(APP_TITLE, f"{n}件の変更予定を取り消しました。")


# ===================================================================== 本体
class App(_Base):
    def __init__(self):
        super().__init__()
        self.title(APP_TITLE)
        self.sc = max(1.0, self.winfo_fpixels("1i") / 96.0)  # 画面の拡大率
        self.geometry(f"{int(1150 * self.sc)}x{int(820 * self.sc)}")
        self.minsize(int(900 * self.sc), int(620 * self.sc))
        lh = tkfont.nametofont("TkDefaultFont").metrics("linespace")
        ttk.Style(self).configure("Treeview", rowheight=int(lh * 1.5) + 4)  # 高DPIで文字が欠けないように

        self.items = []
        self.root_folder = ""
        self.last_log = []  # 直前のリネーム [(item, old, new)] (元に戻す用・メモリ上)
        self.folder_var = tk.StringVar()
        self.sub_var = tk.BooleanVar(value=False)
        self.logfile_var = tk.BooleanVar(value=False)

        self._build()
        if DND_FILES:
            self._register_drop(self)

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
            "※ フォルダ・ファイルをこの画面にドラッグ＆ドロップして追加できます" if DND_FILES
            else "※ ドラッグ＆ドロップ機能(tkinterdnd2)が未導入のため「参照」を使ってください")
        ).grid(row=1, column=0, columnspan=6, sticky="w", pady=(2, 0))
        top.columnconfigure(1, weight=1)

        # 下側のバー・タブを先に確保する(ウィンドウを小さくしてもボタンが隠れない)
        bot = ttk.Frame(self)
        bot.pack(side="bottom", fill="x", **pad)
        self.prog = ttk.Progressbar(bot, length=int(160 * self.sc), mode="determinate")
        self.prog.pack(side="left")
        self.prog_lbl = ttk.Label(bot, text="")
        self.prog_lbl.pack(side="left", padx=8)
        ttk.Button(bot, text="一括リネーム実行", command=self.do_rename).pack(side="right")
        ttk.Checkbutton(bot, text="ログCSVを保存", variable=self.logfile_var).pack(side="right", padx=8)
        ttk.Button(bot, text="元に戻す", command=self.undo).pack(side="right", padx=4)
        ttk.Button(bot, text="全て確認済みにする", command=self.confirm_all).pack(side="right", padx=4)

        self.nb = ttk.Notebook(self)
        self.nb.pack(side="bottom", fill="x", **pad)
        self.search_tab = SearchTab(self.nb, self)
        self.bracket_tab = BracketTab(self.nb, self)
        self.nb.add(self.search_tab, text=" ネット検索 ")
        self.nb.add(self.bracket_tab, text=" 括弧削除 ")

        mid = ttk.Frame(self)
        mid.pack(side="top", fill="both", expand=True, **pad)
        cols = ("status", "orig", "query", "title")
        self.tree = ttk.Treeview(mid, columns=cols, show="headings", selectmode="extended", height=6)
        for c, text, w in (("status", "状態", 80), ("orig", "現在のファイル名", 330),
                           ("query", "検索キーワード", 240), ("title", "新しいタイトル(拡張子なし)", 400)):
            self.tree.heading(c, text=text)
            self.tree.column(c, width=int(w * self.sc), anchor="w")
        sb = ttk.Scrollbar(mid, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.tag_configure("ok", background="#dff5df")
        self.tree.tag_configure("plan", background="#fff3c4")
        self.tree.tag_configure("ng", background="#fbe0e0")
        self.tree.tag_configure("skip", foreground="#999999")
        self.tree.tag_configure("done", background="#d6e8fb")
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.on_select())

    # ------------------------------------------------------------ 一覧操作API
    def on_select(self):
        self.search_tab.on_select()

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

    def refresh_row(self, i):
        it = self.items[i]
        tag = {"確認済": "ok", "変更予定": "plan", "失敗": "ng", "候補なし": "ng",
               "除外": "skip", "完了": "done"}.get(it["status"])
        self.tree.item(str(i), values=(it["status"], it["name"], it["query"], it["title"]),
                       tags=(tag,) if tag else ())

    def rebuild_tree(self):
        self.tree.delete(*self.tree.get_children())
        for i in range(len(self.items)):
            self.tree.insert("", "end", iid=str(i), values=("", "", "", ""))
            self.refresh_row(i)
        self.search_tab.msg_var.set("")

    def set_progress(self, done, total):
        if total == 0:
            self.prog.config(value=0)
            self.prog_lbl.config(text="")
            return
        self.prog.config(maximum=total, value=done)
        self.prog_lbl.config(text=f"検索中... {done}/{total}" if done < total else f"検索完了 ({total}件)")

    # ------------------------------------------------------------ 読み込み
    def browse(self):
        d = filedialog.askdirectory(title="フォルダを選択")
        if d:
            self.folder_var.set(os.path.normpath(d))
            self.load()

    def load(self):
        folder = self.folder_var.get().strip().strip('"')
        if not os.path.isdir(folder):
            messagebox.showwarning(APP_TITLE, "フォルダが見つかりません。")
            return
        self.root_folder = folder
        self.items = []
        self.add_paths([folder])

    def clear_list(self):
        self.items = []
        self.rebuild_tree()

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
                "status": "未検索", "err": "", "token": 0,
            })
        if new and not self.root_folder:
            self.root_folder = os.path.dirname(new[0])
        self.rebuild_tree()
        if not new:
            messagebox.showinfo(APP_TITLE, "追加できる映像ファイルが見つかりませんでした。")

    def confirm_all(self):
        n = 0
        for i, it in enumerate(self.items):
            if it["status"] in ("要確認", "変更予定") and it["title"].strip():
                it["status"] = "確認済"
                self.refresh_row(i)
                n += 1
        messagebox.showinfo(APP_TITLE, f"{n}件を確認済みにしました。")

    # ------------------------------------------------------------ リネーム
    def do_rename(self):
        targets = [it for it in self.items
                   if it["status"] in RENAME_TARGET_STATUS and it["title"].strip()]
        if not targets:
            messagebox.showinfo(APP_TITLE, "リネーム対象がありません。")
            return
        unconf = sum(1 for it in targets if it["status"] == "要確認")
        sample = "\n".join(
            f"・{it['name']}\n   → {sanitize(it['title'])}{os.path.splitext(it['name'])[1]}"
            for it in targets[:5])
        msg = f"{len(targets)}件の名前を変更します。\n"
        if unconf:
            msg += f"(うち {unconf}件は「要確認」のままです)\n"
        msg += f"\n{sample}\n"
        if len(targets) > 5:
            msg += f"...ほか{len(targets) - 5}件\n"
        msg += "\n実行しますか？(実行後は「元に戻す」で復元できます)"
        if not messagebox.askyesno(APP_TITLE, msg):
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

        self.last_log = log
        for i in range(len(self.items)):
            self.refresh_row(i)

        logpath = ""
        if log and self.logfile_var.get():
            stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            logpath = os.path.join(self._log_dir(log), f"rename_log_{stamp}.csv")
            try:
                with open(logpath, "w", newline="", encoding="utf-8-sig") as f:
                    w = csv.writer(f)
                    w.writerow(["old_path", "new_path"])
                    w.writerows((o, n) for _, o, n in log)
            except OSError as e:
                errors.append(f"ログ保存失敗: {e}")
                logpath = ""
        result = f"{len(log)}件の名前を変更しました。"
        if logpath:
            result += f"\n\nログ: {logpath}"
        if errors:
            result += "\n\n【エラー】\n" + "\n".join(errors[:10])
        messagebox.showinfo(APP_TITLE, result)

    def _log_dir(self, log):
        dirs = [os.path.dirname(n) for _, _, n in log]
        try:
            return os.path.commonpath(dirs)
        except ValueError:  # ドライブが異なる等
            return dirs[0]

    def undo(self):
        if self.last_log:  # 同じ起動中ならファイル不要で戻せる
            if not messagebox.askyesno(APP_TITLE, f"直前のリネーム({len(self.last_log)}件)を元に戻しますか？"):
                return
            ok, ng = 0, []
            for it, old, new in reversed(self.last_log):
                try:
                    if os.path.exists(new) and not os.path.exists(old):
                        os.rename(new, old)
                        it["path"], it["name"], it["status"] = old, os.path.basename(old), "確認済"
                        ok += 1
                    else:
                        ng.append(os.path.basename(new))
                except OSError as e:
                    ng.append(f"{os.path.basename(new)}: {e}")
            self.last_log = []
            for i in range(len(self.items)):
                self.refresh_row(i)
            msg = f"{ok}件を元に戻しました。"
            if ng:
                msg += "\n\n戻せなかったもの:\n" + "\n".join(ng[:10])
            messagebox.showinfo(APP_TITLE, msg)
        else:
            self._undo_from_csv()

    def _undo_from_csv(self):
        path = filedialog.askopenfilename(
            title="メモリに履歴がありません。ログCSVを選択してください",
            initialdir=self.root_folder or None,
            filetypes=[("リネームログ", "rename_log_*.csv"), ("CSV", "*.csv")])
        if not path:
            return
        try:
            with open(path, newline="", encoding="utf-8-sig") as f:
                rows = list(csv.reader(f))[1:]
        except OSError as e:
            messagebox.showerror(APP_TITLE, str(e))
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
        msg = f"{ok}件を元に戻しました。"
        if ng:
            msg += "\n\n戻せなかったもの:\n" + "\n".join(ng[:10])
        messagebox.showinfo(APP_TITLE, msg + "\n\n画面の一覧は「読み込み」で更新してください。")


def main():
    try:  # 高DPIでぼやけないように
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:  # noqa: BLE001
        pass
    App().mainloop()


if __name__ == "__main__":
    main()
