# skills-for-work

本项目用于管理个人技能和工具的版本迭代。

## 模板验收与审查技能

| 目录 | 用途 |
| --- | --- |
| [verify-template](verify-template/SKILL.md) | 阶段完成声明、验收证据和剩余缺口核对 |
| [review-template-shared](review-template-shared/SKILL.md) | 公共实现职责、复用和成员接入审查 |
| [review-template-tests](review-template-tests/SKILL.md) | 测试职责、必要性与断言有效性审查 |
| [review-template-performance](review-template-performance/SKILL.md) | 渲染、动画及资源处理性能审查 |

四个技能均为显式调用，包含 `agents/openai.yaml`；不会因安装自动执行审查。

安装或更新时，将对应完整目录复制到 `~/.codex/skills/`。先核对本机未入库修改，避免覆盖。以后在本仓库维护，验证后同步到使用目录。

## 个人会话门禁

[workflow-gate-review/README.md](workflow-gate-review/README.md) 说明行为，[session.md](workflow-gate-review/session.md) 说明可选登记方式；[第三方来源](workflow-gate-review/hqlib/UPSTREAM.md) 标明 hqlib 固定版本及许可。

这里保存当前本机实现，不是通用安装器：`gate_adapter.py` 的 `REPO` 固定为 `/Users/limin/work/courseware-next-frontend`，使用 Python 3.10+ 和 Unix `fcntl`；hook 样例使用本机 Python 3.13 绝对路径。其他机器须核对仓库、Python 和安装路径。

部署到 `~/.codex/tools/workflow-gate-review/` 时复制 `gate_adapter.py`、`test_gate_adapter.py`、`hqlib/`、`README.md` 和 `session.md`，保留该使用目录已有的运行状态。按 `hooks.example.json` 合并 Stop／Interrupt 配置到个人 `~/.codex/hooks.json`，不要覆盖其它 hooks。仅把文件纳入本仓库不会改变当前已安装版本或启用状态。

已知行为：首次 `register` 一个没有绑定记录的会话会默认启用；已有会话保留其开关。这与现有说明中“只按显式 enable 启用”的表述不完全一致，沿用此前暂不修改的决定，本次仅纳入版本管理。

在仓库根目录验证：

```sh
python3 -B -m unittest discover -s workflow-gate-review -p 'test_gate_adapter.py'
```

测试使用临时目录，不安装或触发真实 Codex hook。直接运行测试脚本生成的 `adapter-results.json` 不入库。会话绑定、任务记录、日志、探测报告和历史备份仅留本机，不随工具发布。
