"""Word (.docx) 题库宽容解析器。

支持的常见写法见 README「Word 题库格式说明」。
解析结果: list[dict]，每题 {qtype, stem, options, answer, score, warnings}
qtype: single / multi / judge / fill / practical
answer 约定: single="A"; multi="AB"; judge="对"/"错";
             fill="答案1;答案2"(多空分号分隔); practical=""(或参考说明)
注: 正则中的 \\u3010/\\u3011 是中文方括号。
"""
import re
from docx import Document

DEFAULT_SCORE = {"single": 2.0, "multi": 3.0, "judge": 2.0, "fill": 2.0, "practical": 10.0}

SECTION_KEYWORDS = [
    ("multi", ["多项选择", "多选题", "多选"]),
    ("single", ["单项选择", "单选题", "单选"]),
    ("judge", ["判断题", "判断"]),
    ("fill", ["填空题", "填空"]),
    ("practical", ["实操题", "实操", "操作题", "实践题", "上机题"]),
]

QUESTION_RE = re.compile(
    r"^\s*(?:\u3010\s*\d+\s*\u3011|\[\s*\d+\s*\]|\(\s*\d+\s*\)|（\s*\d+\s*）|\d+\s*[.、．)])\s*(.*)$")
OPTION_MARKER_RE = re.compile(r"(?<![A-Za-z0-9])([A-H])\s*[.、):：．]\s*")
ANSWER_LINE_RE = re.compile(
    r"^\s*(?:\u3010\s*(?:参考)?答案\s*\u3011|\[\s*(?:参考)?答案\s*\]|(?:参考|正确)?答案)"
    r"\s*(?:为|是)?\s*[:：]?\s*(.+?)\s*$")
ANSWER_INLINE_RE = re.compile(
    r"[（(\u3010\[]\s*(?:参考|正确)?答案\s*(?:为|是)?\s*[:：]?\s*([^）)\u3011\]]+)[）)\u3011\]]")
EXPLAIN_RE = re.compile(r"^\s*(?:\u3010\s*(?:解析|详解|说明)\s*\u3011|(?:解析|详解)\s*[:：])")
SCORE_RE = re.compile(r"[（(\u3010\[]\s*(\d+(?:\.\d+)?)\s*分\s*[）)\u3011\]]")
SECTION_SCORE_RE = re.compile(r"每题\s*(\d+(?:\.\d+)?)\s*分")
PAREN_ANSWER_RE = re.compile(r"[（(]\s*([A-Ha-h]|√|×|对|错)\s*[）)]")


def _normalize(line):
    """全角字母/数字转半角，统一空白。"""
    out = []
    for ch in line:
        code = ord(ch)
        if 0xFF21 <= code <= 0xFF3A:
            out.append(chr(code - 0xFF21 + 65))
        elif 0xFF41 <= code <= 0xFF5A:
            out.append(chr(code - 0xFF41 + 97))
        elif 0xFF10 <= code <= 0xFF19:
            out.append(chr(code - 0xFF10 + 48))
        elif ch == "\u3000":
            out.append(" ")
        else:
            out.append(ch)
    return "".join(out).strip()


def _detect_section(line):
    """判断是否为题型标题行，返回 (qtype, section_score) 或 None。"""
    if len(line) > 40:
        return None
    head = re.sub(r"^[一二三四五六七八九十\d]+\s*[、.．:：)）]\s*", "", line)
    head = re.sub(r"^第[一二三四五六七八九十\d]+[部分章节]\s*[:：]?\s*", "", head)
    head = head.strip("\u3010\u3011[] ")
    for qtype, keywords in SECTION_KEYWORDS:
        for kw in keywords:
            if head.startswith(kw):
                rest = head[len(kw):]
                if rest == "" or re.match(r"^\s*[（(\u3010\[:：，,、\d每共题分\s）)\u3011\]]*$", rest):
                    m = SECTION_SCORE_RE.search(line)
                    return qtype, float(m.group(1)) if m else None
    return None


def _split_options(text):
    """把一行里的选项拆开。返回 (选项前文本, [(字母, 内容)]) 或 None。"""
    matches = list(OPTION_MARKER_RE.finditer(text))
    if not matches:
        return None
    letters = [m.group(1) for m in matches]
    starts_with_option = matches[0].start() == 0
    sequential = all(ord(letters[i + 1]) > ord(letters[i]) for i in range(len(letters) - 1))
    if not starts_with_option and not (len(matches) >= 2 and sequential and letters[0] in "AB"):
        return None
    if len(matches) >= 2 and not sequential:
        matches = matches[:1]
    prefix = text[:matches[0].start()].strip()
    opts = []
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        opts.append((m.group(1), text[m.end():end].strip(" ；;")))
    return prefix, opts


def _normalize_answer(qtype, raw, stem=""):
    raw = raw.strip().strip("。.；; ")
    if qtype == "single":
        m = re.search(r"[A-Ha-h]", raw)
        return m.group(0).upper() if m else ""
    if qtype == "multi":
        return "".join(sorted(set(re.findall(r"[A-Ha-h]", raw.upper()))))
    if qtype == "judge":
        r = raw.strip()
        if r in ("对", "正确", "√", "T", "t", "是", "True", "true", "TRUE"):
            return "对"
        if r in ("错", "错误", "×", "x", "X", "F", "f", "否", "False", "false", "FALSE"):
            return "错"
        if "正确" in r or r.startswith("对"):
            return "对"
        if "错误" in r or r.startswith("错"):
            return "错"
        return ""
    if qtype == "fill":
        blanks = len(re.findall(r"_{2,}|＿{2,}", stem)) or len(re.findall(r"[（(]\s*[）)]", stem))
        parts = re.split(r"[;；|]", raw)
        if len(parts) == 1 and blanks != 1:
            parts = re.split(r"[、]", raw)
        return ";".join(p.strip() for p in parts if p.strip())
    return raw


def parse_docx(path_or_file):
    doc = Document(path_or_file)
    lines = []
    from docx.table import Table
    from docx.text.paragraph import Paragraph
    for child in doc.element.body.iterchildren():
        if child.tag.endswith("}p"):
            t = _normalize(Paragraph(child, doc).text)
            if t:
                lines.append(t)
        elif child.tag.endswith("}tbl"):
            for row in Table(child, doc).rows:
                for cell in row.cells:
                    t = _normalize(cell.text.replace("\n", " "))
                    if t:
                        lines.append(t)
    return parse_lines(lines)


def parse_lines(lines):
    questions = []
    cur = None
    cur_type = None
    section_score = None
    ignoring = False

    def finish():
        nonlocal cur
        if cur is None:
            return
        if cur["qtype"] is None:
            raw_ans = cur.pop("raw_answer", "")
            if cur["options"]:
                letters = sorted(set(re.findall(r"[A-Ha-h]", raw_ans.upper())))
                cur["qtype"] = "multi" if len(letters) > 1 else "single"
            elif _normalize_answer("judge", raw_ans) and len(raw_ans.strip()) <= 3:
                cur["qtype"] = "judge"
            elif re.search(r"上传|附件|实操|截图", cur["stem"]):
                cur["qtype"] = "practical"
            else:
                cur["qtype"] = "fill"
            cur["answer"] = _normalize_answer(cur["qtype"], raw_ans, cur["stem"])
        else:
            cur.pop("raw_answer", None)
        if cur["score"] is None:
            cur["score"] = section_score if section_score else DEFAULT_SCORE[cur["qtype"]]
        cur["options"] = [text for _, text in sorted(cur["options"].items())]
        cur["stem"] = cur["stem"].strip()
        warnings = []
        if cur["qtype"] in ("single", "multi") and len(cur["options"]) < 2:
            warnings.append("选项少于2个，请检查")
        if cur["qtype"] != "practical" and not cur["answer"]:
            warnings.append("未解析到答案，该题将不计分")
        if not cur["stem"]:
            warnings.append("题干为空")
        cur["warnings"] = warnings
        questions.append(cur)
        cur = None

    def set_answer(raw):
        if cur is None:
            return
        if cur["qtype"] is None:
            cur["raw_answer"] = raw
        else:
            cur["answer"] = _normalize_answer(cur["qtype"], raw, cur["stem"])

    def feed_text(text, is_stem_start=False):
        if cur is None or not text:
            return
        m = ANSWER_INLINE_RE.search(text)
        if m:
            set_answer(m.group(1))
            text = (text[:m.start()] + text[m.end():]).strip()
            if not text:
                return
        if cur["score"] is None:
            sm = SCORE_RE.search(text)
            if sm and (is_stem_start or not cur["options"]):
                cur["score"] = float(sm.group(1))
                text = (text[:sm.start()] + text[sm.end():]).strip()
        split = _split_options(text) if cur["qtype"] in (None, "single", "multi") else None
        if split:
            prefix, opts = split
            if prefix:
                if cur["options"]:
                    last = max(cur["options"])
                    cur["options"][last] = (cur["options"][last] + prefix).strip()
                else:
                    cur["stem"] = (cur["stem"] + prefix).strip()
            for letter, content in opts:
                cur["options"][letter] = content
            return
        if cur["options"] and not is_stem_start:
            last = max(cur["options"])
            cur["options"][last] = (cur["options"][last] + text).strip()
        else:
            cur["stem"] = (cur["stem"] + text).strip() if cur["stem"] else text

    for line in lines:
        section = _detect_section(line)
        if section:
            finish()
            cur_type, section_score = section
            ignoring = False
            continue
        qm = QUESTION_RE.match(line)
        if qm and qm.group(1).strip():
            finish()
            ignoring = False
            cur = {"qtype": cur_type, "stem": "", "options": {},
                   "answer": "", "raw_answer": "", "score": None}
            text = qm.group(1).strip()
            if cur_type in (None, "single", "multi", "judge"):
                pm = PAREN_ANSWER_RE.search(text)
                if pm:
                    set_answer(pm.group(1))
                    text = text[:pm.start()] + "（ ）" + text[pm.end():]
            feed_text(text, is_stem_start=True)
            continue
        if cur is None:
            continue
        if EXPLAIN_RE.match(line):
            ignoring = True
            continue
        am = ANSWER_LINE_RE.match(line)
        if am:
            set_answer(am.group(1))
            ignoring = False
            continue
        if ignoring:
            continue
        feed_text(line)

    finish()
    return questions
