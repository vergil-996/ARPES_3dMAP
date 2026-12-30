# BandScope

[English](README.md) · **简体中文**

BandScope 是一款用于可视化和分析角分辨光电子能谱（ARPES）数据的桌面软件，支持读取 NPZ 和 MAT 格式的三维、四维实验数据。

[下载 Windows 版](https://github.com/vergil-996/ARPES_3dMAP/releases/latest) · **[图文实操教程](docs/tutorial/zh-CN/README.md)** · [用户指南](docs/user-guide.md) · [从源码运行](docs/development/testing.md#环境与启动) · [发布说明](https://github.com/vergil-996/ARPES_3dMAP/releases)

Windows x64 安装包提供 CPU 版和 NVIDIA 版。当前源码版本为 **v2.4.0**。

## 核心特色

- **交互式三维渲染**　旋转、裁剪数据体，调节不透明度，观察被遮挡的能带结构。
- **自定义第四轴**　第四轴可以是时间延迟、温度、角度或其他任意物理量。可自定义扫描轴的名称和单位，逐帧浏览或对选定区间求和。
- **任意路径能带提取**　在动量图上沿感兴趣的方向绘制折线，提取 E–k 切片，每段路径可独立设置取样宽度并求平均。
- **多视图对照**　将三维数据体、二维切片和能谱曲线平铺在同一窗口，比较不同区域或不同处理参数下的结果。
- **视图复现**　导出图片时可同时保存复现文件。配合原始数据重新打开，即可恢复处理步骤、选区和相机视角。
- **内置 AI 科研助手**　接入模型服务后，可用自然语言让助手比较两个选区的能谱，或将结果导出为图片。
- **对话式插件制作**　告诉助手“每次框选后显示该区域的平均能谱”，由助手编写和测试插件。你可以先检查、试用，再决定是否安装。
- **开放式插件架构**　通过公开的 Python 接口扩展分析算法、画布工具和导出格式。例如，可将实验室自研的平滑算法直接加入去噪菜单。

## 用 WSe₂ 数据探索能带

**三维工作区**　同屏查看三维强度分布、动量分布图和两个相互垂直的能量–动量切片。

[![BandScope 工作区中的 WSe₂ 数据体及 kx–ky、kx–E、ky–E 三个正交切片](docs/images/tutorial/zh-CN/M04c.png)](docs/tutorial/zh-CN/M04.md)

**能带色散**　沿 P–Q–R 路径提取 E–k 切片，对照原图和沿能量轴取负二阶导的结果。

[![左图为沿 P–Q–R 路径的 E–k 切片，右图为对应的负二阶导结果](docs/images/tutorial/zh-CN/M05c.png)](docs/tutorial/zh-CN/M05.md)

**比较选区能谱**　动量图上的 A、B 两个选区分别对应右侧叠加显示的两条能量分布曲线（EDC）。

[![动量图上的两个选区及其对应的 EDC 对比图](docs/images/tutorial/zh-CN/M06b.png)](docs/tutorial/zh-CN/M06.md)

*本例对 25 个时间帧求和。样例未做能量标定，E 轴显示的是翻转后的采样点索引。*

## 使用与开发

点击上方任意一张图即可进入对应教程。也可以从[简体中文教程](docs/tutorial/zh-CN/README.md)或 [English tutorial](docs/tutorial/en/README.md) 开始。

- [保存与恢复视图](docs/development/view-recipes.md) · [使用 Agent 与 MCP](docs/development/agent.md)
- [开发插件](插件开发指南.md) · [插件接口](docs/development/plugins.md)
- [开发文档](docs/README.md) · [反馈问题](https://github.com/vergil-996/ARPES_3dMAP/issues)

图形界面基于 [PyQt-SiliconUI](https://github.com/ChinaIceF/PyQt-SiliconUI) 修改。
