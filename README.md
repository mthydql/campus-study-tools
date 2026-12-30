# Campus Study Tools

Campus Study Tools 是一个在本机运行的校园学习工具箱，支持定时预约图书馆、查询空教室、查看课程成绩、按学分计算 GPA 和填写教学评价等。

## 免责声明

本项目仅供技术学习和研究使用，严禁用于任何违法违规行为。

使用本脚本即表示您同意以下条款：

本脚本仅用于个人学习和技术研究，不得用于任何商业用途
使用者需遵守所在学校的相关规定和法律法规
因使用本脚本造成的任何后果由使用者自行承担
开发者不承担任何因使用本脚本而产生的法律责任
请合理使用，避免对服务器造成过大压力

使用前请阅读[完整免责声明](DISCLAIMER.md)，了解账号与数据保护，及责任范围。

## 本地运行

使用 Python 3.11 或更高版本。将 `.env.example` 复制为 `.env`，按需填写教务和评教系统配置。请先核实服务地址，勿将 `.env`、`data/` 或个人问卷文件上传至公开仓库。

```sh
python -m pip install -r requirements.txt
python -m uvicorn campus_tools.app:app --env-file .env --host 127.0.0.1 --port 8000
```

启动后，在浏览器中打开 `http://127.0.0.1:8000`。

## 许可证

项目采用 [MIT 许可证](LICENSE)。随附的 Vue 代码适用其[原始许可证](campus_tools/static/vendor/vue.LICENSE)。
