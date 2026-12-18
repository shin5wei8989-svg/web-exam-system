# Web Exam System / 网页版答题系统

A lightweight, self-hosted web exam system for internal training and
assessments. Admins schedule an exam window and import a question bank from a
Word (.docx) file; examinees answer in the browser within the window,
objective questions are graded automatically, and practical questions accept
file uploads for manual grading. Tab switches during the exam are counted
server-side.

一个轻量、自托管的网页版答题系统，适合内部培训与考核：管理端定开启/结束
时间、导入 Word 题库（含答案）；考生在指定时间内答题，客观题自动评分，
实操题上传附件、人工打分；答题切屏次数实时上报并记录。

题型：单选、多选、判断、填空、实操。

## Features

- Exam scheduling with open/close windows and automatic submission at close
- Word (.docx) question-bank import with parse preview before confirming
- Five question types: single choice, multiple choice, true/false,
  fill-in-the-blank, and practical (attachment upload, manual grading)
- Automatic grading for objective questions, CSV export of results
- Tab-switch counting reported to the server in real time
- Single-container Docker deployment; data stored in SQLite under `data/`

## Quick start (Docker)

```bash
cp .env.example .env   # then edit .env and set a strong ADMIN_PASS
docker compose up -d --build
```

Open http://localhost:8001

- Examinees use the home page (name + employee ID).
- Admins click 「管理端」 and sign in as `admin` with the `ADMIN_PASS` you set.
  There is no default password: the service refuses to start without one.
- On a LAN, others can use `http://<host-LAN-IP>:8001`.

Data (question banks, results, uploaded attachments) lives in `data/` next
to the compose file and survives container rebuilds; back up that folder.
Stop with `docker compose down` (data is kept), logs with
`docker compose logs -f`.

## 使用流程

管理端：
1. 创建考试：名称、开启时间、结束时间；可选「多选漏选给一半分」（默认开）、
   「交卷后给考生看正确答案」（默认关）。
2. 点「导入题库」，上传 Word 题库（.docx）→ 预览页核对每题的题型/选项/
   答案/分值，可改分值、删题 → 确认导入。再次导入会覆盖该考试原有题目
   （页面有提示）。标红的题是没解析到答案的客观题，导入后该题不计分，
   建议补好答案重新导入。
3. 点「成绩」看答卷列表：客观分、实操分、总分、切屏次数；点「明细/打分」
   看每题作答、下载实操附件、给实操题打分（打完总分自动更新）；可导出
   成绩 CSV；删除答卷后该考生可重考。

考生端：
- 填姓名+工号，看考试列表。未到开启时间进不去（显示倒计时），已结束进不去。
- 答题页顶部有倒计时，到结束时间自动交卷。切到别的标签页/窗口会计切屏
  次数，实时上报，管理端可见。
- 提交后立即出客观题分数；有实操题时显示待评分，管理员打分后总分更新。
  同一工号同一场考试只能交卷一次。

## Word 题库格式

题库是一份 .docx，题目和答案写在同一份文档里：

- 题型用标题行分段：`一、单选题`、`二、多选题`、`三、判断题`、
  `四、填空题`、`五、实操题`。标题里写「每题X分」可定该类题默认分值。
- 每题以题号开头：`1.`（也认 `1、`、`(1)`、方括号题号）。题干里写
  `（5分）` 可单独定该题分值。
- 选项以 `A.` 开头（也认 `A、`、`A)`、`A：`），一行一个或一行多个都可以。
- 答案单独一行：`答案：B`（也认 `参考答案：AB`、方括号答案、`答案为A`）。
  选择题答案也可以写在题干括号里，如 `水的化学式是（ C ）`。
- 判断题答案写 `对` / `错`（也认 正确/错误/√/×/T/F）。
- 填空题题干用 `____` 表示空；多空答案用分号分隔，如 `答案：7；12`。
  评分时去空格、忽略大小写，多空按空均分。
- 实操题不用写答案，考生上传附件（可多文件，单个不超过 200MB），
  管理员人工打分。
- 没写分值的默认：单选/判断/填空 2 分、多选 3 分、实操 10 分。
- 「解析：」开头的行会被忽略。只支持 .docx。

格式示例：

```text
业务知识考试题库

一、单选题（每题2分）
1. 以下哪个是中国的首都？
A. 上海
B. 北京
C. 广州
D. 深圳
答案：B

二、多选题（每题3分）
1. 以下哪些是水果？
A. 苹果
B. 香蕉
C. 土豆
D. 白菜
答案：AB

三、判断题
1. 地球是圆的。
答案：对

四、填空题
1. 中国的首都是____，一周有____天。
答案：北京；7

五、实操题（每题10分）
1. 请在系统中完成一笔测试操作，并将结果页面截图作为附件上传。
```

`tests/sample.docx` 是可直接导入试用的样例题库（含各种答案写法）。

## 评分规则

- 单选/判断：答对得分，答错 0 分。
- 多选：全对满分；错选/多选 0 分；漏选是否给一半分由考试设置决定（默认给）。
- 填空：去空格、忽略大小写比对；多空按空均分。
- 实操：人工打分。全部实操题打完前，成绩显示「待评分」。
- 没解析到答案的客观题不计分（预览页标红）。

## Development / tests

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt httpx
.venv/bin/python tests/run_tests.py
```

The test suite verifies the Word parser and runs the full exam flow over
HTTP (35 checks).

## 已知限制

- 考生身份只靠姓名+工号，没有密码；同一工号只能交一次卷。适合内部考试，
  不适合高利害场景。
- 切屏计数靠浏览器事件，关页面、断网时最后一次计数可能丢失（已实时上报）。
- 管理员登录状态存在服务内存里，重启容器后需重新登录（数据不丢）。
- 时间以服务器时间为准，compose 默认 `Asia/Shanghai` 时区，可在 `.env` 改。
- 交卷在结束时间后有 120 秒宽限（给自动交卷留的），超时不能再交。

## License

MIT — see [LICENSE](LICENSE).
