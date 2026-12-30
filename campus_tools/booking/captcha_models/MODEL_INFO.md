# 附带验证码模型

本目录包含三个可离线运行的模型及推理代码。模型按需加载，无下载步骤。

| 用途 | 权重文件（相对此目录） | 备注 |
| --- | --- | --- |
| 登录文字验证码 | `assets/login/common_old.onnx` | 通用 OCR 模型（ONNX Runtime CPU） |
| 单字点选 | `assets/single/baseline.npz` | 独立训练的单字匹配网络（84,049 参数） |
| 三字有序点选 | `assets/triple/click3.npz` | 独立训练的三字有序匹配网络（288,929 参数） |

发布包只包含上述权重与对应推理实现，不含训练图片、人工标注、原始训练日志或私有预处理资产。

## 登录模型来源与许可

登录模型为 [ddddocr](https://github.com/sml2h3/ddddocr) 的通用 `common_old.onnx`，逐字节与 ddddocr 1.6.1 分发资产一致。`assets/login/charset_old.json` 是其 8,210 项 `CHARSET_OLD` 字符集的 JSON 序列化，已核对列表完全一致。原始许可保存在 [ddddocr.LICENSE](assets/login/ddddocr.LICENSE)，该第三方资产按其 MIT 许可分发。点选代码与权重适用项目根目录的 LICENSE。

`login.py` 使用 ONNX Runtime 的 CPU provider，按模型输入缩放为高 64 的灰度图并进行 CTC 解码。`single.py`、`triple.py` 使用 PyTorch；NPZ 权重加载禁用 pickle，并校验张量名、形状、类型和有限值。无需安装完整 ddddocr 包。

## 调用

在项目根目录运行：

```sh
python -m pip install -r requirements.txt -r requirements-models.txt
```

```python
from campus_tools.booking.captcha_models import BundledCaptchaSolver

solver = BundledCaptchaSolver()
# image_b64 为纯 base64 或 data URI；hint_png、background_png 为图片字节。
# code = solver.solve_login_code(image_b64)
# single_points = solver.solve_click_points(hint_png, background_png, 1)
# triple_points = solver.solve_click_points(hint_png, background_png, 3)
```

点选返回原图像素坐标，三字顺序按提示图从左至右排列。若传入预约链路，可由其 `display_size` 参数完成显示尺寸缩放。单字和三字使用各自的模型，其他数量返回 `None`。无效登录图片返回 `None`；点选图片无效时可能抛出 `ValueError` 或图片解码错误。缺少推理依赖或损坏的模型会报告加载错误。

`campus_tools/booking/routes.py` 中的 `/login/auto`、`/captcha/auto`、`/pipeline/run` 与 `/tasks` 接口已通过懒加载方式接入 `BundledCaptchaSolver`；手动验证码接口（`/login/captcha`、`/login`、`/captcha`、`/captcha/check`）仍保留可用。

## 文件完整性

隐私检查器仅按以下文件的精确路径与 SHA-256 放行；新增模型或更换权重必须重新审查并更新白名单。

| 文件 | SHA-256 |
| --- | --- |
| `assets/login/common_old.onnx` | `b8f2ad9cbc1f2e3922a6cb9459e30824e7e2467f3fb4fd61420640e34ea0bf68` |
| `assets/login/charset_old.json` | `342d871c34fd467420cd39b58a4624b505da53114e77a69b43b48b8a3ee1b24d` |
| `assets/login/ddddocr.LICENSE` | `6517f9f8ea3088e78633d768cff8b3a6e1e977365d22a5854f8aadd52d6f2bb4` |
| `assets/single/baseline.npz` | `dc8d03b0c10a0fcdf42d9d852ab37367c69e094d0d31aff5dad69fac14c4a1f2` |
| `assets/triple/click3.npz` | `6ac24641e4dca4c38fa4d1b6914393e3a2f9620f5b00a838c5c12fb7abde9832` |
