# Campus Study Tools

Campus Study Tools 是一个在本机运行的校园学习工具箱，支持查询空教室、查看课程成绩、按学分计算 GPA、预览教学评价，以及通过内置的「约座小帮手」页面发起座位查询与预约。GPA 模拟改分或加课仅在浏览器内存中计算，不会修改教务系统中的成绩。

## 主要功能

- **空教室查询**：连接本地 `.env` 配置的教务系统，按学期、校区、教学楼、教学周、星期和节次查询空闲教室。
- **GPA 计算与模拟**：复用教务会话抓取成绩，支持筛选、模拟改分、模拟新增课程、汇总复制与一键还原。
- **期末教学评价**：默认仅开放预览（`CAMPUS_EVALUATION_SUBMIT=0`），需显式配置模板并经本人核对后才允许提交。
- **约座小帮手（`/booking` / `/booking.html`）**：
  - 内置双校区自习室目录（21 间），支持按「校区 + 自习室 + 座位号」自动解析 `seat_id`（也支持在可选参数中直填 `seat_id`）。
  - 提供「自动约座」「选座浏览」「我的预约」三个标签页，支持自动识别登录码与点选验证码，也支持手动验证码与手动点选。
  - 提供单次直连执行（`/api/booking/pipeline/run`）与内存早间定时队列（`/api/booking/tasks`）；定时触发时间由服务端统一锁定，前后端均不可修改。
  - 账号凭据与定时任务仅存本机内存，执行结束、取消或服务关闭后立即清空密码。

## 本地运行

使用 Python 3.11 或更高版本。将 `.env.example` 复制为 `.env`，按需填写教务、评教与预约服务配置（切勿将填有真实配置的 `.env` 提交到版本库或对外打包）。

```sh
python -m pip install -r requirements.txt
python -m pip install -r requirements-models.txt  # 可选：启用自动识别与定时预约
python -m uvicorn campus_tools.app:app --env-file .env --host 127.0.0.1 --port 8000
```

启动后访问：

- 工具箱主页：`http://127.0.0.1:8000/`
- 约座小帮手：`http://127.0.0.1:8000/booking`（或 `/booking.html`）

## 环境配置说明

`.env.example` 已预填学校教务与图书馆预约系统的域名及对应前端公开协议参数，复制为 `.env` 即可使用，无需填写个人密钥：

- **访问门禁（可选）**：`CAMPUS_ACCESS_PASSWORD`、`CAMPUS_SESSION_SECRET`、`CAMPUS_DATA_DIR`（留空访问口令时仅允许本机回环访问）。
- **教务（空教室 / GPA）**：`CAMPUS_JW_ORIGIN`、`CAMPUS_JW_MD5_SALT`、`CAMPUS_JW_SM3_SALT`（均已预填），`CAMPUS_STUDY_BUILDINGS`（可选 JSON 白名单）。
- **评教（默认仅预览）**：`CAMPUS_EVAL_ORIGIN`、`CAMPUS_UNIVERSITY_CODE`、`CAMPUS_EVAL_AES_KEY`、`CAMPUS_EVAL_BODY_SUFFIX`、`CAMPUS_EVAL_PASSWORD_SEP`、`CAMPUS_EVAL_TEMPLATE_FILE`、`CAMPUS_EVALUATION_SUBMIT=0`、`CAMPUS_EVALUATION_AUTO=0`。
- **座位预约（约座小帮手）**：`CAMPUS_SEAT_ORIGIN`、`CAMPUS_SEAT_HMAC_SECRET`、`CAMPUS_SEAT_AES_KEY`、`CAMPUS_SEAT_AES_IV`（均已预填），`CAMPUS_SEAT_SUBMIT=1`（如需仅预览可改为 `0`）。

## 附带识别模型

`campus_tools/booking/captcha_models/` 内置三个可离线运行的本地推理模型（登录文字 OCR、单字点选、三字有序点选），按需懒加载、无联网下载；具体结构、许可与文件校验见 [MODEL_INFO.md](campus_tools/booking/captcha_models/MODEL_INFO.md)。

```python
from campus_tools.booking.captcha_models import BundledCaptchaSolver

solver = BundledCaptchaSolver()  # 默认 CPU；首次调用相应方法时才加载模型
# code = solver.solve_login_code(image_b64)
# points = solver.solve_click_points(hint_png, background_png, count=3)
# result = run_booking_pipeline(client, request, solver=solver)
```

`solver` 实现 `CaptchaSolver` 协议接口。点选支持 `count=1` 与 `count=3`，坐标使用原图像素（可选 `display_size` 缩放）；其他数量返回 `None`。未安装 `requirements-models.txt` 时仍可使用手动验证码与手动点选流程。

## 离线测试与发布检查

安装 `requirements-test.txt` 后运行：

```sh
python -B tools/run_offline_tests.py -v
```

测试全程拦截外网请求，并自动执行 JS 语法检查、前端单测与 [audit_public_export.py](tools/audit_public_export.py) 隐私/文件卫生检查。对外打包前请确保目录内不包含 `.env`、`data/`、`logs/`、数据库或缓存文件。

## 免责声明

本项目为非官方工具，查询结果、GPA 计算结果及预约状态仅供参考，请以学校公布的信息为准。请仅使用本人账号，遵守学校及相关平台的规定。教学评价默认仅预览，提交前请逐项核对。因违规使用或误操作造成的后果由使用者自行承担。
