"""サロン固定費チェック：テキスト質問票の作成と読み取り（メールで送れる選択式）

オーナーに txt を送り、「回答：b」のように記号を書いて返送してもらう。返ってきた txt をここで読み取り、
既存の判定エンジン（fixed_cost_check.py）にかけて診断結果を出す。

    # 質問票を作る（店舗コードは運営側で決める記号。お店の名前は入れない）
    python3 tools/salon/questionnaire.py generate --code A01 -o salon_questionnaire.txt

    # 記入済みの txt を読み取って診断する
    python3 tools/salon/questionnaire.py parse filled.txt --out-md report.md --out-json answers.json

選択式は「選択肢の範囲の代表値」で計算するため、金額は概算になる（レポートにも明記する）。
代表値：範囲のある選択肢は中央、上限のない選択肢は下限。数字を書く質問（電気代・使用量）だけは入力値をそのまま使う。
未回答・「わからない」の項目は推測で埋めず、その項目を判定しない。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from dataclasses import asdict, dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import fixed_cost_check as fc  # noqa: E402

UNKNOWN = "わからない"
SEP = "-" * 60
DSEP = "=" * 60


@dataclass(frozen=True)
class Q:
    n: int
    key: str
    text: str
    kind: str = "single"                      # single（記号を選ぶ）／number（数字を書く）
    opts: tuple = ()                          # ((ラベル, 値), ...)。値 None は「わからない」
    cond: tuple | None = None                 # (依存する質問の key, 対象となる値の tuple)
    unit: str = ""

    @property
    def id(self) -> str:
        return f"Q{self.n}"

    def letters(self) -> list[str]:
        return [chr(ord("a") + i) for i in range(len(self.opts))]


def _q(n, key, text, opts, **kw):
    return Q(n, key, text, opts=tuple(opts) + ((UNKNOWN, None),), **kw)


QUESTIONS: list[Q] = [
    Q(1, "type", "お店の種類は？", opts=(("美容室", "美容室"), ("ネイル", "ネイル"), ("エステ", "エステ"),
                                       ("まつげ", "まつげ"), ("その他", "その他"))),
    Q(2, "stores", "店舗数は？", opts=(("1店舗", 1), ("2〜3店舗", 2), ("4〜5店舗", 4), ("6店舗以上", 6))),
    _q(3, "revenue", "お店全体の月商（毎月の売上）は、だいたいどれくらいですか？",
       [("100万円未満", 750_000), ("100万〜200万円未満", 1_500_000), ("200万〜300万円未満", 2_500_000),
        ("300万〜500万円未満", 4_000_000), ("500万〜800万円未満", 6_500_000), ("800万円以上", 8_000_000)]),
    _q(4, "cashless", "売上のうち、キャッシュレス（カード・電子マネー・QR）の割合は？",
       [("20%未満", 0.1), ("20〜40%未満", 0.3), ("40〜60%未満", 0.5), ("60〜80%未満", 0.7), ("80%以上", 0.9)]),
    _q(5, "fee_rate", "クレジットカードの決済手数料率は？（決済サービスの明細や管理画面で確認できます）",
       [("3.4%より高い", 0.035), ("3.2〜3.4%（3.24%など）", 0.0324), ("2.6〜3.2%未満", 0.029),
        ("2.6%未満", 0.024)]),
    _q(6, "pay_fixed", "決済サービスに、手数料とは別の月額固定費は払っていますか？",
       [("払っていない", 0), ("3,000円未満", 1_500), ("3,000〜10,000円未満", 6_500), ("10,000円以上", 10_000)]),
    _q(7, "overlap_func", "同じ機能を、2つ以上の有料ツールで使っていますか？（例：予約サイトの管理画面と別の予約システム）",
       [("ない（重複していない）", "none"), ("ある：予約管理が重複", "booking"), ("ある：レジ・会計が重複", "pos"),
        ("ある：顧客カルテが重複", "karte"), ("ある：メッセージ配信が重複", "messaging")]),
    _q(8, "overlap_fee", "重複しているツールのうち、安い方の月額は？",
       [("2,000円未満", 1_000), ("2,000〜5,000円未満", 3_500), ("5,000〜10,000円未満", 7_500),
        ("10,000〜20,000円未満", 15_000), ("20,000円以上", 20_000)],
       cond=("overlap_func", ("booking", "pos", "karte", "messaging"))),
    _q(9, "unused_tool", "この3か月、使っていない有料のツール・サービスはありますか？",
       [("ない", False), ("ある", True)]),
    _q(10, "unused_tool_fee", "使っていない有料ツールの月額合計は？",
       [("2,000円未満", 1_000), ("2,000〜5,000円未満", 3_500), ("5,000〜10,000円未満", 7_500),
        ("10,000円以上", 10_000)], cond=("unused_tool", (True,))),
    _q(11, "unused_line", "使っていない電話・ネット回線（旧FAX回線、使っていない固定電話など）はありますか？",
       [("ない", False), ("ある", True)]),
    _q(12, "unused_line_fee", "使っていない回線の月額合計は？",
       [("1,000円未満", 500), ("1,000〜3,000円未満", 2_000), ("3,000〜6,000円未満", 4_500),
        ("6,000円以上", 6_000)], cond=("unused_line", (True,))),
    _q(13, "telecom_total", "使っている電話・ネット回線の月額合計は？",
       [("5,000円未満", 4_000), ("5,000〜10,000円未満", 7_500), ("10,000〜20,000円未満", 15_000),
        ("20,000円以上", 20_000)]),
    _q(14, "telecom_years", "電話・ネットの契約プランを最後に見直したのはいつ頃ですか？",
       [("1年以内", 0.5), ("1〜3年前", 2), ("3〜5年前", 4), ("5年以上前", 6)]),
    Q(15, "elec_cost", "直近の電気代（検針票の金額）は？（円。数字だけ書く）", kind="number", unit="円"),
    Q(16, "elec_kwh", "同じ月の電気の使用量は？（kWh。検針票に書いてあります。数字だけ書く）", kind="number", unit="kWh"),
    _q(17, "media_count", "お店の集客用の有料媒体（予約ポータル・SEO対策など）はいくつ使っていますか？"
       "（費用が高い順に、1番目はQ18〜19、2番目はQ26〜27、3番目はQ28〜29に答えてください）",
       [("使っていない", 0), ("1つ使っている", 1), ("2つ使っている", 2), ("3つ以上使っている（上位3つまで答える）", 3)]),
    _q(18, "media_fee", "その媒体の月額費用は？（掲載費＋予約手数料・ポイント等の合計）",
       [("3万円未満", 20_000), ("3万〜6万円未満", 45_000), ("6万〜10万円未満", 80_000),
        ("10万〜15万円未満", 125_000), ("15万円以上", 150_000)], cond=("media_count", (1, 2, 3))),
    _q(19, "media_new", "その媒体経由の新規のお客様は、月に何人くらいですか？",
       [("0人", 0), ("1〜5人", 3), ("6〜10人", 8), ("11〜20人", 15), ("21〜40人", 30), ("41人以上", 41)],
       cond=("media_count", (1, 2, 3))),
    _q(20, "avg_ticket", "お客様1人あたりの平均客単価は？",
       [("5,000円未満", 4_000), ("5,000〜8,000円未満", 6_500), ("8,000〜12,000円未満", 10_000),
        ("12,000〜20,000円未満", 16_000), ("20,000円以上", 20_000)], cond=("media_count", (1, 2, 3))),
    _q(21, "visits", "新規のお客様は、最初の1年間に平均で何回来てくれますか？",
       [("1回", 1), ("2〜3回", 2.5), ("4〜6回", 5), ("7回以上", 7)], cond=("media_count", (1, 2, 3))),
    _q(22, "gross_margin", "売上から、材料費・仕入れなど「お客様の人数に応じてかかる費用」だけを引いた残り（粗利）は、"
       "売上のどれくらいですか？（家賃・広告費・税理士などの毎月決まった費用は引かないでください）",
       [("30%未満", 0.25), ("30〜50%未満", 0.4), ("50〜70%未満", 0.6), ("70〜85%未満", 0.78), ("85%以上", 0.85)],
       cond=("media_count", (1, 2, 3))),
    _q(23, "acc_fee", "税理士に払っている1年間の費用（顧問料・決算料などの合計）は？",
       [("払っていない（税理士はいない）", 0), ("10万円未満", 75_000), ("10万〜15万円未満", 125_000),
        ("15万〜20万円未満", 175_000), ("20万〜30万円未満", 250_000), ("30万円以上", 300_000)]),
    _q(24, "acc_bk", "レシート・帳簿の入力（記帳）も、税理士に任せていますか？",
       [("任せている", True), ("任せていない（自分や会計アプリで入力している）", False)],
       cond=("acc_fee", (75_000, 125_000, 175_000, 250_000, 300_000))),
    _q(25, "employees", "給与を払っているスタッフ（従業員）はいますか？",
       [("いる", True), ("いない", False)],
       cond=("acc_fee", (75_000, 125_000, 175_000, 250_000, 300_000))),
    _q(26, "media2_fee", "2番目に費用が高い媒体の月額費用は？（掲載費＋予約手数料・ポイント等の合計）",
       [("3万円未満", 20_000), ("3万〜6万円未満", 45_000), ("6万〜10万円未満", 80_000),
        ("10万〜15万円未満", 125_000), ("15万円以上", 150_000)], cond=("media_count", (2, 3))),
    _q(27, "media2_new", "その媒体経由の新規のお客様は、月に何人くらいですか？",
       [("0人", 0), ("1〜5人", 3), ("6〜10人", 8), ("11〜20人", 15), ("21〜40人", 30), ("41人以上", 41)],
       cond=("media_count", (2, 3))),
    _q(28, "media3_fee", "3番目に費用が高い媒体の月額費用は？（掲載費＋予約手数料・ポイント等の合計）",
       [("3万円未満", 20_000), ("3万〜6万円未満", 45_000), ("6万〜10万円未満", 80_000),
        ("10万〜15万円未満", 125_000), ("15万円以上", 150_000)], cond=("media_count", (3,))),
    _q(29, "media3_new", "その媒体経由の新規のお客様は、月に何人くらいですか？",
       [("0人", 0), ("1〜5人", 3), ("6〜10人", 8), ("11〜20人", 15), ("21〜40人", 30), ("41人以上", 41)],
       cond=("media_count", (3,))),
    _q(30, "other_has", "ここまでに出てきた以外に、毎月払っている契約・サービスはありますか？"
       "（補助金などのサポート、コンサル、SEO対策、リース、保守など。家賃・材料費は除く）",
       [("ない", False), ("ある", True)]),
    _q(31, "other_kind", "その契約の種類は？（複数ある場合は、いちばん金額が大きいもの。ほかは備考に書いてください）",
       [("補助金・申請のサポート", "subsidy"), ("コンサル・SEO対策・広告運用", "consulting"),
        ("リース・保守", "lease"), ("その他", "other")], cond=("other_has", (True,))),
    _q(32, "other_fee", "その契約の月額は？",
       [("10,000円未満", 5_000), ("10,000〜30,000円未満", 20_000), ("30,000〜50,000円未満", 40_000),
        ("50,000円以上", 50_000)], cond=("other_has", (True,))),
]
SHORT = {"type": "お店の種類", "stores": "店舗数", "revenue": "月商", "cashless": "キャッシュレス割合",
         "fee_rate": "カード手数料率", "pay_fixed": "決済の月額固定費", "overlap_func": "ツールの機能重複",
         "overlap_fee": "重複の安い方の月額", "unused_tool": "使っていない有料ツール", "unused_tool_fee": "その月額合計",
         "unused_line": "使っていない回線", "unused_line_fee": "その月額合計", "telecom_total": "使用中の通信費",
         "telecom_years": "プランの見直し時期", "elec_cost": "電気代", "elec_kwh": "電気の使用量",
         "media_count": "有料の集客媒体", "media_fee": "媒体の月額費用", "media_new": "媒体経由の新規人数",
         "avg_ticket": "平均客単価", "visits": "新規客の1年目の来店", "gross_margin": "粗利率",
         "acc_fee": "税理士への年間費用", "acc_bk": "記帳も税理士に任せている", "employees": "従業員",
         "media2_fee": "2番目の媒体の月額", "media2_new": "2番目の媒体の新規人数", "media3_fee": "3番目の媒体の月額",
         "media3_new": "3番目の媒体の新規人数", "other_has": "その他の毎月の契約", "other_kind": "その契約の種類",
         "other_fee": "その契約の月額"}
# 選択肢の文字をそのまま書かれたときの読み替え（記号がなくても読めるようにする）。完全一致ではなく「前方一致」
SYNONYMS = {
    "pay_fixed": {"払っていない": ("なし", "ない", "無し", "0円")},
    "overlap_func": {"ない（重複していない）": ("なし", "いいえ", "無し")},
    "unused_tool": {"ない": ("なし", "無し", "いいえ"), "ある": ("あり", "はい")},
    "unused_line": {"ない": ("なし", "無し", "いいえ"), "ある": ("あり", "はい")},
    "media_count": {"使っていない": ("なし", "無し", "いいえ", "ない")},
    "other_has": {"ない": ("なし", "無し", "いいえ"), "ある": ("あり", "はい")},
    "acc_fee": {"払っていない（税理士はいない）": ("なし", "無し", "いない", "払っていない")},
    "acc_bk": {"任せている": ("はい", "あり")},
    "employees": {"いる": ("はい", "あり"), "いない": ("なし", "無し", "いいえ", "本人のみ")},
}
BY_KEY = {q.key: q for q in QUESTIONS}
BY_ID = {q.id: q for q in QUESTIONS}


# ---------------------------------------------------------------- 作成
def _cond_text(q: Q) -> str:
    if not q.cond:
        return ""
    dep = BY_KEY[q.cond[0]]
    letters = [l for l, (_, v) in zip(dep.letters(), dep.opts) if v in q.cond[1]]
    return f"（{dep.id}で{'・'.join(letters)}を選んだ方のみ）"


def generate_txt(code: str = "") -> str:
    out = [
        DSEP,
        "サロン 固定費チェック 質問票（所要時間：約10分）",
        DSEP,
        "ご協力ありがとうございます。お店の毎月の固定費（決済手数料・予約システム・通信・電気・集客・税理士など）について、",
        "見直せそうな項目と金額の目安を出すための質問です。",
        "",
        "■ 答え方",
        "  ・各質問の選択肢（a, b, c …）から当てはまるものを1つ選び、「回答：」のあとに記号を書いてください。",
        "      例）回答：b",
        "  ・分からないときは「わからない」の記号を選ぶか、空欄のままで構いません（その項目は判定しません）。",
        "  ・数字を書く質問（電気代・使用量）は、数字だけを書いてください。例）回答：48000",
        "  ・補足や気になることは、各質問の「備考：」に自由に書いてください。",
        "  ・「（Q○で△を選んだ方のみ）」と書いてある質問は、条件に当てはまらなければ空欄で構いません。",
        "  ・このファイルをメモ帳などで開いて、そのまま書き込んで保存し、返送してください。",
        "",
        "■ ご回答の取り扱いについて",
        "  ・お店の名前・お名前・住所・電話番号は書かないでください（備考にも書かないでください）。",
        "  ・ご回答は、お店が特定されない形で、診断を作るためにAI（Claude）を使って処理します。",
        "  ・ご回答は診断とサービス改善の目的にだけ使い、運営者が保管するものは、結果をお渡ししてから90日後に削除します。",
        "  ・診断結果は回答にもとづく目安で、削減を保証するものではありません。",
        "    契約先との交渉・解約などの手続きの代行はしません。見直しはお客様ご自身で判断・実行してください。",
        "",
        f"店舗コード（運営側が決めた記号です。変えないでください）：{code}",
        "",
        DSEP,
        "",
    ]
    for q in QUESTIONS:
        out.append(f"【{q.id}】{q.text}{_cond_text(q)}")
        if q.kind == "single":
            for letter, (label, _) in zip(q.letters(), q.opts):
                out.append(f"    {letter}. {label}")
        out.append("回答：")
        out.append("備考：")
        out.append(SEP)
        out.append("")
    out += [DSEP, "以上です。ご協力ありがとうございました。", DSEP, ""]
    return "\r\n".join(out)


# ---------------------------------------------------------------- 読み取り
@dataclass
class Answer:
    qid: str
    status: str            # ok / blank / unknown / invalid / skipped（条件に当てはまらないので対象外）
    raw: str = ""
    letter: str = ""
    label: str = ""
    value: object = None
    note: str = ""


@dataclass
class Parsed:
    code: str = ""
    answers: dict = field(default_factory=dict)
    remarks: dict = field(default_factory=dict)
    issues: list = field(default_factory=list)


def read_text_auto(path: Path) -> str:
    """UTF-8（BOM可）を優先し、読めなければ Shift-JIS（メモ帳の旧「ANSI」保存）として読む。"""
    data = path.read_bytes()
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp932")


_HEAD = re.compile(r"【Q(\d+)】")
_ANS = re.compile(r"^\s*回答\s*[:：]\s*(.*)$")
_REM = re.compile(r"^\s*備考\s*[:：]\s*(.*)$")
_SEPLINE = re.compile(r"^\s*[-－ー─━=＝_＿]{5,}\s*$")
_UNKNOWN_WORDS = re.compile(r"(わからない|分からない|不明|覚えていない|知らない|未回答)")


def _norm(s: str) -> str:
    return unicodedata.normalize("NFKC", s).strip()


def _match_label(q: Q, s: str):
    """記号ではなく選択肢の文字が書かれている場合に、前方一致で選択肢を探す。見つからなければ None、複数なら "ambiguous"。"""
    s2 = re.sub(r"^約", "", s.replace(" ", ""))
    cands = []
    for i, (label, _) in enumerate(q.opts):
        for tok in (label, *SYNONYMS.get(q.key, {}).get(label, ())):
            cands.append((_norm(tok).lower().replace(" ", ""), i))
    hits: dict[int, int] = {}
    for tok, i in cands:
        if tok and s2.startswith(tok):
            hits[i] = max(hits.get(i, 0), len(tok))
    if not hits and len(s2) >= 4:                       # 選択肢の途中までの記入（例：「3.2〜3.4%」）
        for tok, i in cands:
            if tok.startswith(s2):
                hits[i] = len(s2)
    if not hits:
        return None
    best = max(hits.values())
    top = [i for i, n in hits.items() if n == best]
    return top[0] if len(top) == 1 else "ambiguous"


def _parse_single(q: Q, raw: str) -> Answer:
    s = _norm(raw).lower()
    if not s:
        return Answer(q.id, "blank")
    letters = re.findall(r"(?<![a-z])[a-z](?![a-z])", s)
    valid = q.letters()
    if not letters:
        if _UNKNOWN_WORDS.search(s):
            return Answer(q.id, "unknown", raw, note="わからない")
        i = _match_label(q, s)
        if isinstance(i, int):
            label, value = q.opts[i]
            if value is None:
                return Answer(q.id, "unknown", raw, valid[i], label)
            return Answer(q.id, "ok", raw, valid[i], label, value, note="記号ではなく文字から読み取り")
        if i == "ambiguous":
            return Answer(q.id, "invalid", raw, note="文字から1つに絞れませんでした（記号で答えてください）")
        return Answer(q.id, "invalid", raw, note="記号（a, b, c …）や選択肢の文字が読み取れませんでした")
    if len(set(letters)) > 1:
        return Answer(q.id, "invalid", raw, note="複数の記号が書かれています（1つだけ選んでください）")
    letter = letters[0]
    if letter not in valid:
        return Answer(q.id, "invalid", raw, note=f"選択肢にない記号です（{valid[0]}〜{valid[-1]}）")
    label, value = q.opts[valid.index(letter)]
    if value is None:
        return Answer(q.id, "unknown", raw, letter, label)
    return Answer(q.id, "ok", raw, letter, label, value)


def _parse_number(q: Q, raw: str) -> Answer:
    s = _norm(raw)
    if not s:
        return Answer(q.id, "blank")
    m = re.search(r"\d+(?:\.\d+)?", s.replace(",", ""))
    if not m:
        if _UNKNOWN_WORDS.search(s):
            return Answer(q.id, "unknown", raw, note="わからない")
        return Answer(q.id, "invalid", raw, note="数字が読み取れませんでした")
    return Answer(q.id, "ok", raw, "", f"{float(m.group()):g}{q.unit}", float(m.group()))


def parse_txt(text: str) -> Parsed:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    p = Parsed()
    m = re.search(r"店舗コード[^\n：:]*[:：]\s*([^\n]*)", text)
    p.code = _norm(m.group(1)) if m else ""
    heads = list(_HEAD.finditer(text))
    blocks: dict[str, str] = {}
    for i, h in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(text)
        blocks.setdefault(f"Q{int(h.group(1))}", text[h.end():end])
    for q in QUESTIONS:
        block = blocks.get(q.id)
        if block is None:
            p.answers[q.id] = Answer(q.id, "blank")
            p.issues.append(f"{q.id} の欄が見つかりません（質問票が編集されている可能性があります）")
            continue
        raw, remark_lines, in_remark = "", [], False
        for line in block.split("\n"):
            if _SEPLINE.match(line):
                break
            ma, mr = _ANS.match(line), _REM.match(line)
            if mr and not in_remark:
                in_remark = True
                remark_lines.append(mr.group(1))
            elif ma and not in_remark and not raw:
                raw = ma.group(1)
            elif in_remark:
                remark_lines.append(line)
        p.answers[q.id] = _parse_single(q, raw) if q.kind == "single" else _parse_number(q, raw)
        remark = "\n".join(remark_lines).strip()
        if remark:
            p.remarks[q.id] = remark
    return p


# ---------------------------------------------------------------- 回答 → 判定エンジンの入力
def _val(p: Parsed, key: str):
    a = p.answers[BY_KEY[key].id]
    return a.value if a.status == "ok" else None


def _needed(p: Parsed, q: Q) -> bool:
    if not q.cond:
        return True
    return _val(p, q.cond[0]) in q.cond[1]


def build_answers(p: Parsed) -> tuple[dict, list[str]]:
    """判定エンジン用の回答 dict と、「判定できなかった理由」のリストを返す。"""
    skips: list[str] = []
    a: dict = {"salon_name": p.code or "（店舗コード未記入）", "monthly_revenue": 0, "tools": [], "media": []}
    rev = _val(p, "revenue")
    if rev is None:
        skips.append("決済・税理士・記帳：月商（Q3）が未回答のため判定していません")
    else:
        a["monthly_revenue"] = rev
    # 決済
    cashless, fee = _val(p, "cashless"), _val(p, "fee_rate")
    if rev is not None:
        if cashless is None or fee is None:
            skips.append("決済：キャッシュレス割合（Q4）または手数料率（Q5）が未回答のため判定していません")
        else:
            a["payment"] = {"cashless_ratio": cashless, "card_fee_rate": fee,
                            "monthly_fixed_fee": _val(p, "pay_fixed") or 0}
    # ツール
    func, ofee = _val(p, "overlap_func"), _val(p, "overlap_fee")
    if func is None:
        skips.append("ツールの重複：Q7 が未回答のため判定していません")
    elif func != "none":
        if ofee is None:
            skips.append("ツールの重複：安い方の月額（Q8）が未回答のため判定していません")
        else:
            a["tools"] += [{"name": "重複ツール（安い方）", "monthly_fee": ofee, "functions": [func], "used_last_3_months": True},
                           {"name": "重複ツール（高い方）", "monthly_fee": ofee, "functions": [func], "used_last_3_months": True}]
    unused, ufee = _val(p, "unused_tool"), _val(p, "unused_tool_fee")
    if unused is None:
        skips.append("使っていない有料ツール：Q9 が未回答のため判定していません")
    elif unused:
        if ufee is None:
            skips.append("使っていない有料ツール：月額（Q10）が未回答のため判定していません")
        else:
            a["tools"].append({"name": "使っていない有料ツール", "monthly_fee": ufee, "functions": [], "used_last_3_months": False})
    # 通信
    lines = []
    uline, lfee = _val(p, "unused_line"), _val(p, "unused_line_fee")
    if uline is None:
        skips.append("使っていない回線：Q11 が未回答のため判定していません")
    elif uline:
        if lfee is None:
            skips.append("使っていない回線：月額（Q12）が未回答のため判定していません")
        else:
            lines.append({"name": "使っていない回線", "monthly_fee": lfee, "in_use": False})
    ttotal = _val(p, "telecom_total")
    if ttotal is not None:
        lines.append({"name": "使っている電話・ネット回線", "monthly_fee": ttotal, "in_use": True})
    if lines:
        a["telecom"] = {"lines": lines, "years_since_review": _val(p, "telecom_years")}
    elif _val(p, "telecom_years") is not None:
        skips.append("通信の見直し時期：使っている回線の月額（Q13）が未回答のため判定していません")
    # 電気
    ecost, ekwh = _val(p, "elec_cost"), _val(p, "elec_kwh")
    if ecost is None:
        skips.append("電気：電気代（Q15）が未回答のため判定していません")
    else:
        a["electricity"] = {"plan": "プラン不明", "monthly_cost": ecost, "monthly_kwh": ekwh or 0}
    # 集客
    mc = _val(p, "media_count")
    ue = {"avg_ticket": _val(p, "avg_ticket") or 0, "visits_first_year": _val(p, "visits") or 0,
          "gross_margin": _val(p, "gross_margin") or 0}
    a["unit_economics"] = ue
    if mc is None:
        skips.append("集客：Q17 が未回答のため判定していません")
    elif mc > 0:
        slots = (("media_fee", "media_new", "1番目"), ("media2_fee", "media2_new", "2番目"), ("media3_fee", "media3_new", "3番目"))
        for fk, nk, ordinal in slots[:mc]:
            mfee, mnew = _val(p, fk), _val(p, nk)
            if mfee is None or mnew is None:
                skips.append(f"集客（費用が高い順の{ordinal}）：月額費用（{BY_KEY[fk].id}）または新規人数（{BY_KEY[nk].id}）が未回答のため判定していません")
            elif mnew > 0 and not all(ue.values()):
                skips.append(f"集客（費用が高い順の{ordinal}）：客単価（Q20）・来店回数（Q21）・粗利率（Q22）が未回答のため判定していません")
            else:
                a["media"].append({"name": f"集客媒体（費用が高い順の{ordinal}）", "monthly_listing_fee": mfee,
                                   "monthly_variable_fee": 0, "new_customers_per_month": mnew})
    # 税理士・記帳
    afee = _val(p, "acc_fee")
    if afee is None:
        skips.append("税理士・記帳：Q23 が未回答のため判定していません")
    elif afee > 0 and rev is not None:
        bk, emp = _val(p, "acc_bk"), _val(p, "employees")
        if bk is None:
            skips.append("税理士・記帳：記帳も任せているか（Q24）が未回答のため判定していません")
        else:
            a["accounting"] = {"annual_fee": afee, "includes_bookkeeping": bk, "has_employees": bool(emp)}
    # その他の毎月の契約
    oh = _val(p, "other_has")
    if oh is None:
        skips.append("その他の毎月の契約：Q30 が未回答のため判定していません")
    elif oh:
        kind, ofee = _val(p, "other_kind"), _val(p, "other_fee")
        if kind is None or ofee is None:
            skips.append("その他の毎月の契約：種類（Q31）または月額（Q32）が未回答のため判定していません")
        else:
            a["other_contracts"] = [{"name": "", "kind": kind, "monthly_fee": ofee}]
    return a, skips


# ---------------------------------------------------------------- レポート
def _shown_value(q: Q, a: Answer) -> str:
    v = a.value
    if a.status != "ok":
        return ""
    if isinstance(v, bool):
        return "はい" if v else "いいえ"
    if isinstance(v, float) and v == int(v):
        v = int(v)
    return f"{v:,}" if isinstance(v, (int, float)) else str(v)


def render_report(p: Parsed, bm: dict, price: int) -> tuple[str, dict, "fc.Result"]:
    answers, skips = build_answers(p)
    res = fc.run(answers, bm)
    res.notes.extend(skips)
    lines = [f"# 質問票の読み取りと診断結果：{answers['salon_name']}", "",
             "> 選択式の回答は「選択肢の範囲の代表値」（範囲は中央、上限のない選択肢は下限）で計算した**概算**です。"
             "「確定」の項目も、金額は範囲による概算です。電気代・使用量だけは入力された数字をそのまま使っています。", "",
             "## 読み取り結果の確認（誤読がないか確認用）", "",
             "| 質問 | 記号 | 選ばれた内容 | 計算に使った値 | 状態 |", "|---|---|---|---|---|"]
    status_ja = {"ok": "OK", "blank": "未回答", "unknown": "わからない", "invalid": "読み取れず", "skipped": "対象外"}
    problems = []
    for q in QUESTIONS:
        a = p.answers[q.id]
        st = a.status
        if not _needed(p, q):
            st = "skipped"
        elif st in ("blank", "invalid"):
            problems.append(f"{q.id}：{a.note or '未回答'}" + (f"（記入内容：{a.raw.strip()}）" if a.raw.strip() else ""))
        label = "" if st == "skipped" else (a.label if st != "invalid" else (a.raw.strip() or ""))
        if st == "ok" and a.note:
            label += f"（{a.note}）"
        lines.append(f"| {q.id} {SHORT[q.key]} | {a.letter} | {label} | {'' if st == 'skipped' else _shown_value(q, a)} | {status_ja[st]} |")
    if problems or p.issues:
        lines += ["", "## 未回答・読み取れなかった項目", ""] + [f"- {x}" for x in problems + p.issues]
    if p.remarks:
        lines += ["", "## 備考（回答者の記入。金額が書いてあれば、必要に応じて判定の入力を修正する）", ""]
        for qid in sorted(p.remarks, key=lambda x: int(x[1:])):
            lines.append(f"- **{qid}**：{p.remarks[qid].replace(chr(10), ' / ')}")
    lines += ["", "---", "", fc.render_md(res, bm, price)]
    return "\n".join(lines) + "\n", answers, res


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("generate", help="質問票（txt）を作る")
    g.add_argument("--code", default="", help="店舗コード（お店の名前は使わない）")
    g.add_argument("-o", "--out", type=Path, required=True)
    r = sub.add_parser("parse", help="記入済みの txt を読み取って診断する")
    r.add_argument("input", type=Path)
    r.add_argument("--benchmarks", type=Path, default=HERE / "benchmarks.json")
    r.add_argument("--price", type=int, default=19_800)
    r.add_argument("--out-md", type=Path)
    r.add_argument("--out-json", type=Path)
    a = ap.parse_args()
    if a.cmd == "generate":
        a.out.write_bytes(generate_txt(a.code).encode("utf-8-sig"))  # BOM付き・CRLF（Windows のメモ帳で安全）
        print(f"作成しました: {a.out}")
        return
    bm = json.loads(a.benchmarks.read_text(encoding="utf-8"))
    parsed = parse_txt(read_text_auto(a.input))
    md, answers, res = render_report(parsed, bm, a.price)
    if a.out_md:
        a.out_md.write_text(md, encoding="utf-8")
    else:
        sys.stdout.reconfigure(encoding="utf-8")
        print(md)
    if a.out_json:
        a.out_json.write_text(json.dumps({"code": parsed.code, "answers_for_checker": answers,
                                          "result": {"monthly_low": res.monthly_low, "monthly_high": res.monthly_high,
                                                     "items": [asdict(i) for i in res.items], "notes": res.notes},
                                          "remarks": parsed.remarks}, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
