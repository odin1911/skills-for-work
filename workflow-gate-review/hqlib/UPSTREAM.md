# 第三方来源

- 上游：https://github.com/hi-unc1e/hq
- 固定版本：`fcf8c206ed4b4adccb39f4e7b5be2a3393c36450`
- 本目录六个 Python 文件与当时取证记录的 SHA-256 一致，未修改。
- 许可：本目录 `LICENSE`（MIT）；不适用仓库根目录的 Apache-2.0 许可。
- `gate_adapter.py` 为本机独立适配；实际调用 `common` 和 `verify.run_check`，不是直接启用上游 `gate.py` 的结束策略。
