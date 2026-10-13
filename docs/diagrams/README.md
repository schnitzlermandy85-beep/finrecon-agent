# 流程图源文件与展示

项目文档直接嵌入 PNG 图片，避免依赖 GitHub 的动态 Mermaid 展示。每张图同时保留 `.mmd` 源文件和 `.svg` 矢量文件；点击文档中的“查看大图”可以放大阅读。节点文字、前提连线和流程方向来自同一份源图。

| 图 | Mermaid源文件 | 矢量图 |
|---|---|---|
| 方法与模块输入输出 | [methods-flow.mmd](methods-flow.mmd) | [SVG](methods-flow.svg) |
| 系统架构 | [system-architecture.mmd](system-architecture.mmd) | [SVG](system-architecture.svg) |
| 历史信息与两种回放 | [point-in-time.mmd](point-in-time.mmd) | [SVG](point-in-time.svg) |
| 训练、融合、独立校准与测试 | [training-timeline.mmd](training-timeline.mmd) | [SVG](training-timeline.svg) |
| 总体设计 | [design-overview.mmd](design-overview.mmd) | [SVG](design-overview.svg) |
| 数据归档 | [data-pipeline.mmd](data-pipeline.mmd) | [SVG](data-pipeline.svg) |
| 证据处理 | [evidence-pipeline.mmd](evidence-pipeline.mmd) | [SVG](evidence-pipeline.svg) |
| 推断网络与更新 | [reasoning-network.mmd](reasoning-network.mmd) | [SVG](reasoning-network.svg) |
| 分析工作流 | [analysis-workflow.mmd](analysis-workflow.mmd) | [SVG](analysis-workflow.svg) |
| 回测与成交 | [backtest-execution.mmd](backtest-execution.mmd) | [SVG](backtest-execution.svg) |

2026-10-12，原始10张图和规范化后的源图都通过 Mermaid 12.1.0 解析检查。没有仅凭“Unable to render rich display”将原因归结为语法；GitHub实际运行的版本及浏览器侧错误未直接读取。图片由验证后的图节点与边，经 Dagre 3.1.1 布局和 Pillow 12.0.0 绘制，使用微软雅黑18px、2倍像素密度。图中文字完整性、节点边界、PNG解码和SVG XML均已核对，README四张图另做了人工视觉检查。明细见[渲染验证记录](render-validation.json)。

需要编辑时修改 `.mmd`，在普通终端用官方 Mermaid CLI 重绘同一流程图：

```bash
npx --yes --package @mermaid-js/mermaid-cli@12.0.0 mmdc -i docs/diagrams/methods-flow.mmd -o docs/diagrams/methods-flow.png -c docs/diagrams/mermaid-config.json -b white -w 1800 -s 2
```

此命令在正常的 Node/Chromium 环境使用，首次运行会下载工具和浏览器。布局与已交付图片可能略有不同；节点及连线以源文件为准。生成SVG时将输出后缀改为`.svg`。如文档图片也不显示，先点击图片文件，核对仓库登录与图片请求状态。
