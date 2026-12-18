"""网页版答题系统 v1 — FastAPI + SQLite + 原生前端。"""
import csv
import io
import json
import os
import re
import secrets
import shutil
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

try:
    from .parser import parse_docx
except ImportError:  # 直接 python app/main.py 时
    from parser import parse_docx

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("DATA_DIR", BASE_DIR / "data"))
UPLOAD_DIR = DATA_DIR / "uploads"
DB_PATH = DATA_DIR / "exam.db"
ADMIN_USER = os.environ.get("ADMIN_USER", "admin")
ADMIN_PASS = os.environ.get("ADMIN_PASS", "")
if not ADMIN_PASS:
    raise RuntimeError("ADMIN_PASS environment variable must be set (no default password)")
MAX_FILE_MB = 200
SUBMIT_GRACE_SECONDS = 120  # 结束时间后自动交卷的宽限

app = FastAPI(title="答题系统")
_admin_tokens = set()


def db():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db():
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    conn = db()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS exams(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            start_at TEXT NOT NULL,
            end_at TEXT NOT NULL,
            multi_partial INTEGER NOT NULL DEFAULT 1,
            show_answers INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS questions(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            exam_id INTEGER NOT NULL REFERENCES exams(id) ON DELETE CASCADE,
            idx INTEGER NOT NULL,
            qtype TEXT NOT NULL,
            stem TEXT NOT NULL,
            options TEXT NOT NULL DEFAULT '[]',
            answer TEXT NOT NULL DEFAULT '',
            score REAL NOT NULL DEFAULT 2
        );
        CREATE TABLE IF NOT EXISTS attempts(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            exam_id INTEGER NOT NULL REFERENCES exams(id) ON DELETE CASCADE,
            name TEXT NOT NULL,
            work_id TEXT NOT NULL,
            switch_count INTEGER NOT NULL DEFAULT 0,
            started_at TEXT NOT NULL,
            UNIQUE(exam_id, work_id)
        );
        CREATE TABLE IF NOT EXISTS submissions(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            exam_id INTEGER NOT NULL REFERENCES exams(id) ON DELETE CASCADE,
            name TEXT NOT NULL,
            work_id TEXT NOT NULL,
            objective_score REAL NOT NULL DEFAULT 0,
            practical_score REAL,
            total_score REAL NOT NULL DEFAULT 0,
            max_score REAL NOT NULL DEFAULT 0,
            switch_count INTEGER NOT NULL DEFAULT 0,
            submitted_at TEXT NOT NULL,
            UNIQUE(exam_id, work_id)
        );
        CREATE TABLE IF NOT EXISTS answers(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            submission_id INTEGER NOT NULL REFERENCES submissions(id) ON DELETE CASCADE,
            question_id INTEGER NOT NULL,
            answer TEXT NOT NULL DEFAULT '',
            score REAL,
            UNIQUE(submission_id, question_id)
        );
        CREATE TABLE IF NOT EXISTS files(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            submission_id INTEGER NOT NULL REFERENCES submissions(id) ON DELETE CASCADE,
            question_id INTEGER NOT NULL,
            filename TEXT NOT NULL,
            path TEXT NOT NULL,
            size INTEGER NOT NULL
        );
        """
    )
    conn.commit()
    conn.close()


init_db()


# ---------- 工具 ----------
def now():
    return datetime.now()


def fmt_score(x):
    if x is None:
        return None
    return int(x) if float(x) == int(x) else round(float(x), 2)


def exam_status(exam):
    start = datetime.fromisoformat(exam["start_at"])
    end = datetime.fromisoformat(exam["end_at"])
    n = now()
    if n < start:
        return "not_started"
    if n > end:
        return "ended"
    return "running"


def exam_dict(conn, exam):
    qcount = conn.execute("SELECT COUNT(*) c FROM questions WHERE exam_id=?", (exam["id"],)).fetchone()["c"]
    scount = conn.execute("SELECT COUNT(*) c FROM submissions WHERE exam_id=?", (exam["id"],)).fetchone()["c"]
    total = conn.execute("SELECT COALESCE(SUM(score),0) s FROM questions WHERE exam_id=?", (exam["id"],)).fetchone()["s"]
    return {
        "id": exam["id"], "name": exam["name"],
        "start_at": exam["start_at"], "end_at": exam["end_at"],
        "multi_partial": bool(exam["multi_partial"]),
        "show_answers": bool(exam["show_answers"]),
        "status": exam_status(exam),
        "question_count": qcount, "submission_count": scount,
        "total_score": fmt_score(total),
    }


def require_admin(request: Request):
    token = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    if not token:
        token = request.cookies.get("admin_token", "")
    if token not in _admin_tokens:
        raise HTTPException(401, "未登录或登录已过期")
    return True


def get_exam_or_404(conn, exam_id):
    exam = conn.execute("SELECT * FROM exams WHERE id=?", (exam_id,)).fetchone()
    if not exam:
        raise HTTPException(404, "考试不存在")
    return exam


def normalize_fill(s: str) -> str:
    return re.sub(r"\s+", "", str(s)).lower()


def score_question(q, user_answer: str, multi_partial: bool):
    """返回 (得分 or None=待人工评分)。无答案客观题得 0（不计分）。"""
    qtype, answer, full = q["qtype"], q["answer"], q["score"]
    if qtype == "practical":
        return None
    if not answer:
        return 0.0
    ua = (user_answer or "").strip()
    if qtype == "single":
        return full if ua.upper() == answer.upper() else 0.0
    if qtype == "judge":
        return full if ua == answer else 0.0
    if qtype == "multi":
        correct = set(answer.upper())
        chosen = set(re.findall(r"[A-H]", ua.upper()))
        if chosen == correct:
            return full
        if multi_partial and chosen and chosen < correct:
            return full / 2
        return 0.0
    if qtype == "fill":
        correct_parts = [normalize_fill(p) for p in answer.split(";")]
        user_parts = ua.split(";")
        if not correct_parts:
            return 0.0
        per = full / len(correct_parts)
        got = 0.0
        for i, cp in enumerate(correct_parts):
            if i < len(user_parts) and normalize_fill(user_parts[i]) == cp:
                got += per
        return round(got, 2)
    return 0.0


# ---------- 管理端 ----------
@app.post("/api/admin/login")
async def admin_login(payload: dict):
    if payload.get("user") == ADMIN_USER and payload.get("pass") == ADMIN_PASS:
        token = secrets.token_urlsafe(32)
        _admin_tokens.add(token)
        resp = JSONResponse({"ok": True, "token": token})
        resp.set_cookie("admin_token", token, httponly=True, samesite="lax")
        return resp
    raise HTTPException(401, "账号或密码错误")


@app.get("/api/admin/exams")
async def admin_list_exams(request: Request):
    require_admin(request)
    conn = db()
    exams = conn.execute("SELECT * FROM exams ORDER BY start_at DESC").fetchall()
    result = [exam_dict(conn, e) for e in exams]
    conn.close()
    return {"exams": result, "server_now": now().isoformat(timespec="seconds")}


def _validate_exam_payload(payload):
    name = str(payload.get("name", "")).strip()
    start_at = str(payload.get("start_at", "")).strip()
    end_at = str(payload.get("end_at", "")).strip()
    if not name:
        raise HTTPException(400, "考试名称不能为空")
    try:
        start = datetime.fromisoformat(start_at)
        end = datetime.fromisoformat(end_at)
    except ValueError:
        raise HTTPException(400, "开启/结束时间格式不正确")
    if end <= start:
        raise HTTPException(400, "结束时间必须晚于开启时间")
    return name, start.isoformat(timespec="seconds"), end.isoformat(timespec="seconds")


@app.post("/api/admin/exams")
async def admin_create_exam(request: Request, payload: dict):
    require_admin(request)
    name, start_at, end_at = _validate_exam_payload(payload)
    conn = db()
    cur = conn.execute(
        "INSERT INTO exams(name,start_at,end_at,multi_partial,show_answers,created_at) VALUES(?,?,?,?,?,?)",
        (name, start_at, end_at, 1 if payload.get("multi_partial", True) else 0,
         1 if payload.get("show_answers", False) else 0, now().isoformat(timespec="seconds")),
    )
    conn.commit()
    exam = get_exam_or_404(conn, cur.lastrowid)
    result = exam_dict(conn, exam)
    conn.close()
    return result


@app.put("/api/admin/exams/{exam_id}")
async def admin_update_exam(request: Request, exam_id: int, payload: dict):
    require_admin(request)
    name, start_at, end_at = _validate_exam_payload(payload)
    conn = db()
    get_exam_or_404(conn, exam_id)
    conn.execute(
        "UPDATE exams SET name=?,start_at=?,end_at=?,multi_partial=?,show_answers=? WHERE id=?",
        (name, start_at, end_at, 1 if payload.get("multi_partial", True) else 0,
         1 if payload.get("show_answers", False) else 0, exam_id),
    )
    conn.commit()
    result = exam_dict(conn, get_exam_or_404(conn, exam_id))
    conn.close()
    return result


@app.delete("/api/admin/exams/{exam_id}")
async def admin_delete_exam(request: Request, exam_id: int):
    require_admin(request)
    conn = db()
    get_exam_or_404(conn, exam_id)
    sub_ids = [r["id"] for r in conn.execute("SELECT id FROM submissions WHERE exam_id=?", (exam_id,))]
    conn.execute("DELETE FROM exams WHERE id=?", (exam_id,))
    conn.commit()
    conn.close()
    for sid in sub_ids:
        shutil.rmtree(UPLOAD_DIR / str(sid), ignore_errors=True)
    return {"ok": True}


@app.post("/api/admin/exams/{exam_id}/import")
async def admin_import_preview(request: Request, exam_id: int, file: UploadFile = File(...)):
    """上传 Word → 解析预览（不写入）。"""
    require_admin(request)
    if not (file.filename or "").lower().endswith(".docx"):
        raise HTTPException(400, "只支持 .docx 文件（.doc 请先在 Word/WPS 里另存为 .docx）")
    conn = db()
    exam = get_exam_or_404(conn, exam_id)
    existing = conn.execute("SELECT COUNT(*) c FROM questions WHERE exam_id=?", (exam_id,)).fetchone()["c"]
    conn.close()
    content = await file.read()
    try:
        questions = parse_docx(io.BytesIO(content))
    except Exception as e:
        raise HTTPException(400, f"Word 解析失败：{e}")
    if not questions:
        raise HTTPException(400, "没有解析到题目，请检查 Word 格式（见 README 格式说明）")
    return {"exam_name": exam["name"], "existing_count": existing, "questions": questions}


@app.post("/api/admin/exams/{exam_id}/import/confirm")
async def admin_import_confirm(request: Request, exam_id: int, payload: dict):
    """确认导入：覆盖该考试原有题目。"""
    require_admin(request)
    questions = payload.get("questions") or []
    if not questions:
        raise HTTPException(400, "没有题目可导入")
    conn = db()
    get_exam_or_404(conn, exam_id)
    conn.execute("DELETE FROM questions WHERE exam_id=?", (exam_id,))
    for i, q in enumerate(questions):
        conn.execute(
            "INSERT INTO questions(exam_id,idx,qtype,stem,options,answer,score) VALUES(?,?,?,?,?,?,?)",
            (exam_id, i, q["qtype"], str(q.get("stem", "")).strip(),
             json.dumps(q.get("options") or [], ensure_ascii=False),
             str(q.get("answer", "")).strip(), float(q.get("score") or 0)),
        )
    conn.commit()
    conn.close()
    return {"ok": True, "count": len(questions)}


@app.get("/api/admin/exams/{exam_id}/questions")
async def admin_list_questions(request: Request, exam_id: int):
    require_admin(request)
    conn = db()
    get_exam_or_404(conn, exam_id)
    rows = conn.execute("SELECT * FROM questions WHERE exam_id=? ORDER BY idx", (exam_id,)).fetchall()
    conn.close()
    return {"questions": [
        {"id": r["id"], "qtype": r["qtype"], "stem": r["stem"],
         "options": json.loads(r["options"]), "answer": r["answer"], "score": fmt_score(r["score"])}
        for r in rows]}


@app.get("/api/admin/exams/{exam_id}/submissions")
async def admin_list_submissions(request: Request, exam_id: int):
    require_admin(request)
    conn = db()
    exam = get_exam_or_404(conn, exam_id)
    rows = conn.execute(
        "SELECT * FROM submissions WHERE exam_id=? ORDER BY total_score DESC, submitted_at", (exam_id,)
    ).fetchall()
    result = [{
        "id": r["id"], "name": r["name"], "work_id": r["work_id"],
        "objective_score": fmt_score(r["objective_score"]),
        "practical_score": fmt_score(r["practical_score"]),
        "total_score": fmt_score(r["total_score"]),
        "max_score": fmt_score(r["max_score"]),
        "switch_count": r["switch_count"], "submitted_at": r["submitted_at"],
    } for r in rows]
    conn.close()
    return {"exam": {"id": exam["id"], "name": exam["name"]}, "submissions": result}


@app.get("/api/admin/submissions/{submission_id}")
async def admin_submission_detail(request: Request, submission_id: int):
    require_admin(request)
    conn = db()
    sub = conn.execute("SELECT * FROM submissions WHERE id=?", (submission_id,)).fetchone()
    if not sub:
        conn.close()
        raise HTTPException(404, "答卷不存在")
    exam = get_exam_or_404(conn, sub["exam_id"])
    questions = conn.execute("SELECT * FROM questions WHERE exam_id=? ORDER BY idx", (sub["exam_id"],)).fetchall()
    answers = {r["question_id"]: r for r in conn.execute(
        "SELECT * FROM answers WHERE submission_id=?", (submission_id,))}
    files = conn.execute("SELECT * FROM files WHERE submission_id=?", (submission_id,)).fetchall()
    files_by_q = {}
    for f in files:
        files_by_q.setdefault(f["question_id"], []).append(
            {"id": f["id"], "filename": f["filename"], "size": f["size"]})
    detail = []
    for q in questions:
        a = answers.get(q["id"])
        detail.append({
            "question_id": q["id"], "qtype": q["qtype"], "stem": q["stem"],
            "options": json.loads(q["options"]), "answer": q["answer"],
            "score": fmt_score(q["score"]),
            "user_answer": a["answer"] if a else "",
            "got_score": fmt_score(a["score"]) if a else None,
            "files": files_by_q.get(q["id"], []),
        })
    result = {
        "id": sub["id"], "exam_name": exam["name"], "name": sub["name"], "work_id": sub["work_id"],
        "objective_score": fmt_score(sub["objective_score"]),
        "practical_score": fmt_score(sub["practical_score"]),
        "total_score": fmt_score(sub["total_score"]), "max_score": fmt_score(sub["max_score"]),
        "switch_count": sub["switch_count"], "submitted_at": sub["submitted_at"],
        "detail": detail,
    }
    conn.close()
    return result


@app.post("/api/admin/submissions/{submission_id}/grade")
async def admin_grade(request: Request, submission_id: int, payload: dict):
    """实操逐题打分：{grades: {question_id: score}}，更新实操分与总分。"""
    require_admin(request)
    grades = payload.get("grades") or {}
    conn = db()
    sub = conn.execute("SELECT * FROM submissions WHERE id=?", (submission_id,)).fetchone()
    if not sub:
        conn.close()
        raise HTTPException(404, "答卷不存在")
    for qid_str, score in grades.items():
        q = conn.execute("SELECT * FROM questions WHERE id=?", (int(qid_str),)).fetchone()
        if not q or q["qtype"] != "practical":
            continue
        s = max(0.0, min(float(score), q["score"]))
        conn.execute("UPDATE answers SET score=? WHERE submission_id=? AND question_id=?",
                     (s, submission_id, int(qid_str)))
    # 汇总实操分：全部实操题都打完才算实操分，否则保持待评分(None)但总分含已打部分
    practical_qs = conn.execute(
        "SELECT id FROM questions WHERE exam_id=? AND qtype='practical'", (sub["exam_id"],)).fetchall()
    practical_total, all_graded = 0.0, True
    for q in practical_qs:
        a = conn.execute("SELECT score FROM answers WHERE submission_id=? AND question_id=?",
                         (submission_id, q["id"])).fetchone()
        if a is None or a["score"] is None:
            all_graded = False
        else:
            practical_total += a["score"]
    practical_score = practical_total if (practical_qs and all_graded) else (0.0 if not practical_qs else None)
    total = sub["objective_score"] + practical_total
    conn.execute("UPDATE submissions SET practical_score=?, total_score=? WHERE id=?",
                 (practical_score, total, submission_id))
    conn.commit()
    conn.close()
    return {"ok": True, "practical_score": fmt_score(practical_score), "total_score": fmt_score(total)}


@app.delete("/api/admin/submissions/{submission_id}")
async def admin_delete_submission(request: Request, submission_id: int):
    """删除答卷，允许该考生重考。"""
    require_admin(request)
    conn = db()
    sub = conn.execute("SELECT * FROM submissions WHERE id=?", (submission_id,)).fetchone()
    if not sub:
        conn.close()
        raise HTTPException(404, "答卷不存在")
    conn.execute("DELETE FROM submissions WHERE id=?", (submission_id,))
    conn.execute("DELETE FROM attempts WHERE exam_id=? AND work_id=?", (sub["exam_id"], sub["work_id"]))
    conn.commit()
    conn.close()
    shutil.rmtree(UPLOAD_DIR / str(submission_id), ignore_errors=True)
    return {"ok": True}


@app.get("/api/admin/exams/{exam_id}/export.csv")
async def admin_export_csv(request: Request, exam_id: int):
    require_admin(request)
    conn = db()
    exam = get_exam_or_404(conn, exam_id)
    rows = conn.execute(
        "SELECT * FROM submissions WHERE exam_id=? ORDER BY total_score DESC, submitted_at", (exam_id,)
    ).fetchall()
    conn.close()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["姓名", "工号", "客观题得分", "实操得分", "总分", "满分", "切屏次数", "交卷时间"])
    for r in rows:
        writer.writerow([
            r["name"], r["work_id"], fmt_score(r["objective_score"]),
            "待评分" if r["practical_score"] is None else fmt_score(r["practical_score"]),
            fmt_score(r["total_score"]), fmt_score(r["max_score"]),
            r["switch_count"], r["submitted_at"].replace("T", " "),
        ])
    content = "\ufeff" + buf.getvalue()  # BOM，Excel 打开不乱码
    filename = re.sub(r'[\\/:*?"<>|]', "_", exam["name"]) + "-成绩.csv"
    return Response(
        content=content.encode("utf-8"), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
    )


@app.get("/api/admin/files/{file_id}")
async def admin_download_file(request: Request, file_id: int):
    require_admin(request)
    conn = db()
    f = conn.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
    conn.close()
    if not f or not Path(f["path"]).exists():
        raise HTTPException(404, "附件不存在")
    return FileResponse(f["path"], filename=f["filename"])


# ---------- 用户端 ----------
@app.get("/api/exams")
async def student_list_exams(work_id: str = ""):
    conn = db()
    exams = conn.execute("SELECT * FROM exams ORDER BY start_at DESC").fetchall()
    result = []
    for e in exams:
        d = exam_dict(conn, e)
        d["submitted"] = None
        if work_id:
            sub = conn.execute(
                "SELECT * FROM submissions WHERE exam_id=? AND work_id=?", (e["id"], work_id)).fetchone()
            if sub:
                d["submitted"] = {
                    "objective_score": fmt_score(sub["objective_score"]),
                    "practical_score": fmt_score(sub["practical_score"]),
                    "total_score": fmt_score(sub["total_score"]),
                    "max_score": fmt_score(sub["max_score"]),
                    "switch_count": sub["switch_count"],
                }
        result.append(d)
    conn.close()
    return {"exams": result, "server_now": now().isoformat(timespec="seconds")}


@app.post("/api/exams/{exam_id}/enter")
async def student_enter(exam_id: int, payload: dict):
    name = str(payload.get("name", "")).strip()
    work_id = str(payload.get("work_id", "")).strip()
    if not name or not work_id:
        raise HTTPException(400, "请填写姓名和工号")
    conn = db()
    exam = get_exam_or_404(conn, exam_id)
    status = exam_status(exam)
    if status == "not_started":
        conn.close()
        raise HTTPException(403, f"考试尚未开始，开启时间：{exam['start_at'].replace('T', ' ')}")
    if status == "ended":
        conn.close()
        raise HTTPException(403, "考试已结束")
    sub = conn.execute("SELECT * FROM submissions WHERE exam_id=? AND work_id=?",
                       (exam_id, work_id)).fetchone()
    if sub:
        conn.close()
        raise HTTPException(409, "该工号已交卷，不能重考（如需重考请联系管理员删除答卷）")
    questions = conn.execute("SELECT * FROM questions WHERE exam_id=? ORDER BY idx", (exam_id,)).fetchall()
    if not questions:
        conn.close()
        raise HTTPException(400, "该考试还没有题目，请联系管理员导入题库")
    conn.execute(
        "INSERT INTO attempts(exam_id,name,work_id,switch_count,started_at) VALUES(?,?,?,?,?) "
        "ON CONFLICT(exam_id,work_id) DO UPDATE SET name=excluded.name",
        (exam_id, name, work_id, 0, now().isoformat(timespec="seconds")),
    )
    conn.commit()
    attempt = conn.execute("SELECT * FROM attempts WHERE exam_id=? AND work_id=?",
                           (exam_id, work_id)).fetchone()
    result = {
        "exam": {"id": exam["id"], "name": exam["name"], "start_at": exam["start_at"],
                 "end_at": exam["end_at"], "show_answers": bool(exam["show_answers"])},
        "server_now": now().isoformat(timespec="seconds"),
        "switch_count": attempt["switch_count"],
        "questions": [
            {"id": q["id"], "qtype": q["qtype"], "stem": q["stem"],
             "options": json.loads(q["options"]), "score": fmt_score(q["score"]),
             "blank_count": len(q["answer"].split(";")) if q["qtype"] == "fill" and q["answer"] else
                            max(1, len(re.findall(r"_{2,}|＿{2,}", q["stem"])))}
            for q in questions],
    }
    conn.close()
    return result


@app.post("/api/exams/{exam_id}/switch")
async def student_report_switch(exam_id: int, payload: dict):
    """切屏计数实时上报（只增不减）。"""
    work_id = str(payload.get("work_id", "")).strip()
    count = int(payload.get("count", 0))
    conn = db()
    conn.execute(
        "UPDATE attempts SET switch_count=MAX(switch_count,?) WHERE exam_id=? AND work_id=?",
        (count, exam_id, work_id),
    )
    conn.commit()
    row = conn.execute("SELECT switch_count FROM attempts WHERE exam_id=? AND work_id=?",
                       (exam_id, work_id)).fetchone()
    conn.close()
    return {"ok": True, "switch_count": row["switch_count"] if row else count}


@app.post("/api/exams/{exam_id}/submit")
async def student_submit(request: Request, exam_id: int,
                         name: str = Form(...), work_id: str = Form(...),
                         answers: str = Form("{}")):
    conn = db()
    exam = get_exam_or_404(conn, exam_id)
    end = datetime.fromisoformat(exam["end_at"])
    if now() > end + timedelta(seconds=SUBMIT_GRACE_SECONDS):
        conn.close()
        raise HTTPException(403, "考试已结束，不能再交卷")
    if now() < datetime.fromisoformat(exam["start_at"]):
        conn.close()
        raise HTTPException(403, "考试尚未开始")
    existing = conn.execute("SELECT id FROM submissions WHERE exam_id=? AND work_id=?",
                            (exam_id, work_id)).fetchone()
    if existing:
        conn.close()
        raise HTTPException(409, "该工号已交卷，不能重复提交")
    try:
        user_answers = json.loads(answers)
    except json.JSONDecodeError:
        conn.close()
        raise HTTPException(400, "答题数据格式错误")

    questions = conn.execute("SELECT * FROM questions WHERE exam_id=? ORDER BY idx", (exam_id,)).fetchall()
    attempt = conn.execute("SELECT switch_count FROM attempts WHERE exam_id=? AND work_id=?",
                           (exam_id, work_id)).fetchone()
    switch_count = attempt["switch_count"] if attempt else 0

    objective = 0.0
    max_score = sum(q["score"] for q in questions)
    has_practical = any(q["qtype"] == "practical" for q in questions)
    scored = []
    for q in questions:
        ua = str(user_answers.get(str(q["id"]), ""))
        s = score_question(q, ua, bool(exam["multi_partial"]))
        if s is not None:
            objective += s
        scored.append((q, ua, s))

    cur = conn.execute(
        "INSERT INTO submissions(exam_id,name,work_id,objective_score,practical_score,total_score,"
        "max_score,switch_count,submitted_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (exam_id, name.strip(), work_id.strip(), objective,
         None if has_practical else 0.0, objective, max_score, switch_count,
         now().isoformat(timespec="seconds")),
    )
    submission_id = cur.lastrowid
    for q, ua, s in scored:
        conn.execute("INSERT INTO answers(submission_id,question_id,answer,score) VALUES(?,?,?,?)",
                     (submission_id, q["id"], ua, s))

    # 实操附件：表单字段 file_<question_id>，可多文件
    form = await request.form()
    sub_dir = UPLOAD_DIR / str(submission_id)
    for key in form:
        if not key.startswith("file_"):
            continue
        qid = int(key.removeprefix("file_"))
        for upload in form.getlist(key):
            if not hasattr(upload, "filename") or not upload.filename:
                continue
            content = await upload.read()
            if len(content) > MAX_FILE_MB * 1024 * 1024:
                conn.rollback()
                conn.close()
                shutil.rmtree(sub_dir, ignore_errors=True)
                raise HTTPException(400, f"附件 {upload.filename} 超过 {MAX_FILE_MB}MB 上限")
            safe_name = Path(upload.filename).name
            dest_dir = sub_dir / str(qid)
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = dest_dir / safe_name
            if dest.exists():
                dest = dest_dir / f"{secrets.token_hex(3)}_{safe_name}"
            dest.write_bytes(content)
            conn.execute(
                "INSERT INTO files(submission_id,question_id,filename,path,size) VALUES(?,?,?,?,?)",
                (submission_id, qid, safe_name, str(dest), len(content)),
            )
    conn.commit()
    conn.close()

    result = {
        "ok": True,
        "objective_score": fmt_score(objective),
        "practical_pending": has_practical,
        "total_score": fmt_score(objective),
        "max_score": fmt_score(max_score),
        "switch_count": switch_count,
    }
    if exam["show_answers"]:
        result["detail"] = [
            {"question_id": q["id"], "qtype": q["qtype"], "stem": q["stem"],
             "options": json.loads(q["options"]), "answer": q["answer"],
             "user_answer": ua, "got_score": fmt_score(s), "score": fmt_score(q["score"])}
            for q, ua, s in scored
        ]
    return result


@app.get("/api/health")
async def health():
    return {"ok": True, "server_now": now().isoformat(timespec="seconds")}


STATIC_DIR = Path(__file__).parent / "static"
app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8001")))
