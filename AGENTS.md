# 项目约定

本文件记录本仓库的协作约定，后续修改代码时请遵守。

## Git 提交信息

- 提交信息**一律使用中文**，格式为 `类型：简短描述`。
- 类型可选：`新增` / `修复` / `优化` / `文档` / `构建` / `测试` / `重构`。
- 正文可以分条列出改动内容与原因，避免只写 "update"、"fix" 这类空话。
- 示例：
  - `新增：上传列表支持勾选，只发送选中的文件`
  - `修复：高波特率下 ZMODEM 帧被拆分，对端不返回确认`
  - `文档：补充接收目录与拖放传输说明`

## 代码与文案

- 代码注释、界面提示、文档使用中文；标识符、协议字段保留英文。
- 协议实现放在 `serialtransfer/core/protocols/`，界面放在 `serialtransfer/ui/`。
- 修改后运行测试：`python -m unittest discover -s tests -t .`
- 界面改动建议用离屏截图确认（`QT_QPA_PLATFORM=offscreen`、`QT_QPA_FONTDIR=C:\Windows\Fonts`）。

## 构建

- 运行 `build_exe.bat`，或直接调用 `python -m PyInstaller --windowed --name SerialTransfer --paths libs --collect-all PyQt6 run.py`。
- 产物在 `dist\SerialTransfer\`，运行时**必须保留 `_internal` 目录**；`build\SerialTransfer\` 是中间文件，不能直接运行。
- `libs/`、`dist/`、`build/`、`*.spec`、`recv/` 已由 `.gitignore` 忽略，不要提交。
