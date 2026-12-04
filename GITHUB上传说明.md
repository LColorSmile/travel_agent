# GitHub 上传说明

本目录是整理后的公开上传副本，包含源码、测试、`docs/` 文档及静态资源。ZIP 用于传递和备份；GitHub 仓库应上传**此目录内部的文件**，不要只上传 ZIP。

## 提交前

- 查看 `.gitignore`、`.env.example`、`static/js/app.js` 是否齐全。
- 确认没有 `.env`、`API/`、`sessions.json`、`local_artifacts/`、缓存或个人数据。
- 此副本尚未选择开源许可证。如需允许他人使用或修改，请先确定许可证后添加 LICENSE。

## 命令行上传

在 GitHub 创建空仓库（无需勾选自动创建 README、.gitignore 或许可证），在本目录打开 PowerShell：

```powershell
git init -b main
git add .
git status --short
git commit -m "Initial commit: travel planning agent"
git remote add origin https://github.com/你的用户名/你的仓库名.git
git push -u origin main
```

提交前检查 `git status --short` 显示的文件。网页端也可在 `Add file → Upload files` 上传本目录内的全部文件及子目录，核对 `.gitignore`、`.env.example` 和目录层级完整。

## 本地运行

Python 3.10+；在本目录运行：

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

在 `.env` 中填入自己的 DeepSeek 与高德 Web 服务密钥，再执行 `python -m uvicorn main:app --host 127.0.0.1 --port 8500`，浏览器访问 http://127.0.0.1:8500/ 。运行和测试细节见 README；历史验收结果不保证新网络或地图数据下有相同结果。

