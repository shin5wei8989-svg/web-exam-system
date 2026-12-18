"""全流程实测：解析器 + 起服务走 管理登录→建考试→导入→答题→评分→切屏→附件→打分→时间窗外拦截。
用法: .venv/bin/python tests/run_tests.py
"""
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app.parser import parse_docx          # noqa: E402
from tests.make_sample import make as make_sample  # noqa: E402

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(f"{'PASS' if cond else 'FAIL'}  {name}  {detail}")
    if not cond:
        raise AssertionError(f"{name} {detail}")


# ---------- 1. 解析器 ----------
sample = ROOT / "tests" / "sample.docx"
make_sample(str(sample))
qs = parse_docx(str(sample))
check("解析题数=13", len(qs) == 13, f"实际 {len(qs)}")
types = [q["qtype"] for q in qs]
check("题型分布", types == ["single"] * 5 + ["multi"] * 2 + ["judge"] * 3 + ["fill"] * 2 + ["practical"],
      str(types))
check("单选1答案B/选项4个/2分", qs[0]["answer"] == "B" and len(qs[0]["options"]) == 4 and qs[0]["score"] == 2)
check("单选2一行多选项拆分", qs[1]["options"] == ["2", "3", "4", "5"] and qs[1]["answer"] == "A", str(qs[1]))
check("单选3括号内答案C", qs[2]["answer"] == "C" and qs[2]["options"][2] == "H2O", str(qs[2]))
check("单选4分值5分/参考答案D", qs[3]["score"] == 5 and qs[3]["answer"] == "D")
check("单选5无答案标红", qs[4]["answer"] == "" and any("未解析到答案" in w for w in qs[4]["warnings"]))
check("多选答案AB/ACD,3分", qs[5]["answer"] == "AB" and qs[6]["answer"] == "ACD" and qs[5]["score"] == 3)
check("判断答案 对/错/错", [qs[i]["answer"] for i in (7, 8, 9)] == ["对", "错", "错"])
check("填空答案 北京 / 7;12", qs[10]["answer"] == "北京" and qs[11]["answer"] == "7;12")
check("实操10分无答案", qs[12]["score"] == 10 and qs[12]["answer"] == "")
check("总分=39", sum(q["score"] for q in qs) == 39, str(sum(q["score"] for q in qs)))

# ---------- 2. 起服务 ----------
data_dir = Path("/tmp/exam-test-data")
shutil.rmtree(data_dir, ignore_errors=True)
env = {**os.environ, "DATA_DIR": str(data_dir), "ADMIN_USER": "admin", "ADMIN_PASS": "test123"}
proc = subprocess.Popen(
    [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "18001"],
    cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
base = "http://127.0.0.1:18001"
try:
    for _ in range(50):
        try:
            if httpx.get(base + "/api/health", timeout=1, trust_env=False).status_code == 200:
                break
        except Exception:
            time.sleep(0.3)
    else:
        proc.terminate(); raise RuntimeError("服务未启动")

    c = httpx.Client(base_url=base, timeout=10, trust_env=False)
    check("首页可打开", c.get("/").status_code == 200)
    check("错误密码被拒", c.post("/api/admin/login", json={"user": "admin", "pass": "wrong"}).status_code == 401)
    r = c.post("/api/admin/login", json={"user": "admin", "pass": "test123"})
    check("管理员登录", r.status_code == 200)
    auth = {"Authorization": "Bearer " + r.json()["token"]}

    now = datetime.now()
    fmt = lambda d: d.isoformat(timespec="seconds")  # noqa: E731
    r = c.post("/api/admin/exams", headers=auth, json={
        "name": "实测考试", "start_at": fmt(now - timedelta(hours=1)),
        "end_at": fmt(now + timedelta(hours=1)), "multi_partial": True, "show_answers": False})
    check("创建考试(进行中)", r.status_code == 200 and r.json()["status"] == "running", r.text)
    exam_id = r.json()["id"]

    with open(sample, "rb") as f:
        r = c.post(f"/api/admin/exams/{exam_id}/import", headers=auth,
                   files={"file": ("题库.docx", f, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")})
    check("Word导入预览13题", r.status_code == 200 and len(r.json()["questions"]) == 13, r.text[:200])
    preview = r.json()["questions"]
    r = c.post(f"/api/admin/exams/{exam_id}/import/confirm", headers=auth, json={"questions": preview})
    check("确认导入", r.status_code == 200 and r.json()["count"] == 13)

    # 时间窗外考试
    r = c.post("/api/admin/exams", headers=auth, json={
        "name": "未来考试", "start_at": fmt(now + timedelta(days=1)),
        "end_at": fmt(now + timedelta(days=1, hours=1))})
    future_id = r.json()["id"]
    r = c.post(f"/api/exams/{future_id}/enter", json={"name": "张三", "work_id": "001"})
    check("未开始考试进不去(403)", r.status_code == 403, r.text)
    r = c.post("/api/admin/exams", headers=auth, json={
        "name": "已结束考试", "start_at": fmt(now - timedelta(days=1)),
        "end_at": fmt(now - timedelta(hours=1))})
    ended_id = r.json()["id"]
    r = c.post(f"/api/exams/{ended_id}/enter", json={"name": "张三", "work_id": "001"})
    check("已结束考试进不去(403)", r.status_code == 403, r.text)

    # 考生进入答题
    r = c.post(f"/api/exams/{exam_id}/enter", json={"name": "张三", "work_id": "001"})
    check("考生进入", r.status_code == 200, r.text[:200])
    questions = r.json()["questions"]
    check("考生端不下发答案", all("answer" not in q for q in questions))
    qid = [q["id"] for q in questions]

    # 切屏上报 3 次
    r = c.post(f"/api/exams/{exam_id}/switch", json={"work_id": "001", "count": 3})
    check("切屏上报=3", r.json()["switch_count"] == 3)
    r = c.post(f"/api/exams/{exam_id}/switch", json={"work_id": "001", "count": 1})
    check("切屏计数只增不减", r.json()["switch_count"] == 3)

    # 作答：预期客观分 20.5 / 满分 39（推导见 TEST-REPORT）
    answers = {
        str(qid[0]): "B",      # 单选对 +2
        str(qid[1]): "B",      # 单选错 +0
        str(qid[2]): "C",      # 单选对 +2
        str(qid[3]): "D",      # 单选对 +5
        str(qid[4]): "A",      # 无答案不计分 +0
        str(qid[5]): "AB",     # 多选全对 +3
        str(qid[6]): "AC",     # 多选漏选一半 +1.5
        str(qid[7]): "对",     # 判断对 +2
        str(qid[8]): "错",     # 判断对 +2
        str(qid[9]): "对",     # 判断错 +0
        str(qid[10]): " 北京 ",  # 填空对(去空格) +2
        str(qid[11]): "7;13",  # 填空对一半 +1
        str(qid[12]): "",      # 实操待评分
    }
    r = c.post(f"/api/exams/{exam_id}/submit",
               data={"name": "张三", "work_id": "001", "answers": __import__("json").dumps(answers)},
               files=[(f"file_{qid[12]}", ("实操截图.txt", "实操结果内容".encode(), "text/plain"))])
    check("交卷成功", r.status_code == 200, r.text)
    body = r.json()
    check("自动评分客观分=20.5", body["objective_score"] == 20.5, str(body))
    check("满分=39/实操待评分/切屏3",
          body["max_score"] == 39 and body["practical_pending"] and body["switch_count"] == 3)

    r = c.post(f"/api/exams/{exam_id}/enter", json={"name": "张三", "work_id": "001"})
    check("已交卷不能重考(409)", r.status_code == 409)

    # 管理端成绩
    r = c.get(f"/api/admin/exams/{exam_id}/submissions", headers=auth)
    subs = r.json()["submissions"]
    check("成绩列表1卷/切屏3/实操待评分",
          len(subs) == 1 and subs[0]["switch_count"] == 3 and subs[0]["practical_score"] is None, str(subs))
    sub_id = subs[0]["id"]

    r = c.get(f"/api/admin/submissions/{sub_id}", headers=auth)
    detail = r.json()["detail"]
    practical = detail[12]
    check("实操附件已保存", len(practical["files"]) == 1 and practical["files"][0]["filename"] == "实操截图.txt")
    file_id = practical["files"][0]["id"]
    r = c.get(f"/api/admin/files/{file_id}", headers=auth)
    check("附件下载内容正确", r.content.decode() == "实操结果内容")

    r = c.post(f"/api/admin/submissions/{sub_id}/grade", headers=auth,
               json={"grades": {str(qid[12]): 8}})
    check("实操打分8→总分28.5", r.json()["practical_score"] == 8 and r.json()["total_score"] == 28.5, r.text)

    r = c.get(f"/api/admin/exams/{exam_id}/export.csv", headers=auth)
    check("CSV带BOM且含成绩", r.content.startswith(b"\xef\xbb\xbf") and "张三" in r.content.decode("utf-8-sig")
          and "28.5" in r.content.decode("utf-8-sig"), f"status={r.status_code} head={r.content[:80]!r}")

    # 删除答卷后可重考
    r = c.delete(f"/api/admin/submissions/{sub_id}", headers=auth)
    check("删除答卷", r.status_code == 200)
    r = c.post(f"/api/exams/{exam_id}/enter", json={"name": "张三", "work_id": "001"})
    check("删卷后可重考", r.status_code == 200 and r.json()["switch_count"] == 0)

    print(f"\n全部 {len(RESULTS)} 项检查通过")
finally:
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except Exception:
        proc.kill()
