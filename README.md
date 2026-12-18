# 校园二手交易系统 · 实验四
需要 Python 3.12。应用和演示只用标准库；测试需要 requirements-dev.txt。
- 启动：python code/main.py
- 演示：python code/demo_workflow.py
- 测试（Linux/macOS）：PYTHONPATH=code python -m pytest -q tests
- 测试（PowerShell）：$env:PYTHONPATH='code'; python -m pytest -q tests
演示和测试使用临时库；正常启动默认在 code/data 保存本机数据。
将 project 目录作为 Git 仓库根目录时，.github/workflows/ci.yml 在 push 和 pull_request 自动执行测试。
