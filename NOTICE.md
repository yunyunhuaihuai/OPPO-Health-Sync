# 第三方代码与许可

## OPPO Health Export

[foxlesbiao/oppo-health-export](https://github.com/foxlesbiao/oppo-health-export/tree/dde2f7dae40e85225b334d052f236350be7d3282) · Copyright (c) 2026 foxlesbiao · [MIT 许可全文](oppo-health-export/LICENSE)

本仓库的 `oppo-health-export/android/` 是基于该提交修改的源码快照。保留了上游模块和增量上传设计，改动涉及界面、同步调度及 Health Connect 集成。上游 Flask 和 MCP 服务未打包。对照上游更新时，请逐项合并，避免直接覆盖本地改动。

## libxposed API

集成版需要 libxposed API 作为 `compileOnly` 依赖。上游标注该依赖使用 LGPL-3.0。此处不分发该 JAR。可参考 [libxposed API](https://github.com/libxposed/api) 和[上游固定版本所用文件](https://github.com/foxlesbiao/oppo-health-export/blob/dde2f7dae40e85225b334d052f236350be7d3282/android/app/libs/libxposed-api.jar)。

在集成版工程下创建 `app/libs/`，将相同版本的编译依赖放入 `app/libs/libxposed-api.jar`。用于比对的 SHA-256 为

```text
a515dd7a53cd7a47c05e101dff77d61acb3091a97b20a885b9ea3494412db985
```

## 其他部分

其他 Android 依赖见两个工程的 `app/build.gradle.kts`。Python 依赖见 [requirements.txt](requirements.txt)。各第三方组件沿用各自许可。本项目新增代码尚未指定统一许可证。
