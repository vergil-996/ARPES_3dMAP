# BandScope

**English** · [简体中文](README.zh-CN.md)

BandScope is a desktop application for visualizing and analyzing angle-resolved photoemission spectroscopy (ARPES) data. It reads 3D and 4D datasets from NPZ and MAT files.

[Download for Windows](https://github.com/vergil-996/ARPES_3dMAP/releases/latest) · **[Step-by-step tutorial](docs/tutorial/en/README.md)** · [User guide (中文)](docs/user-guide.md) · [Run from source](docs/development/testing.md#环境与启动) · [Release notes](https://github.com/vergil-996/ARPES_3dMAP/releases)

Choose the CPU or NVIDIA build for Windows x64. Source version **v2.4.0**.

## Key features

- **Interactive 3D rendering** — Rotate and crop the data volume, then adjust opacity to reveal overlapping bands.
- **Flexible fourth axis** — Use time delay, temperature, angle, or any other physical quantity as the scan axis. Set its name and unit, then inspect individual frames or sum a range.
- **Custom E–k cuts** — Trace a path on a momentum map and set the averaging width for each segment.
- **Side-by-side views** — Compare regions or processing settings in a grid of volumes, slices, and spectra.
- **Reproducible views** — Save a view file alongside a figure. Reopen it with the original data to restore the processing steps, selections, and camera angle.
- **Built-in AI assistant** — Connect a model and ask the Agent to compare spectra from two regions or export a figure.
- **Build plugins in chat** — Ask for a tool that shows the average spectrum of each new selection. The Agent can write and test the plugin so you can try it before installing.
- **Open plugin API** — Extend BandScope with Python algorithms, canvas tools, and export formats. For example, add your lab’s smoothing algorithm to the denoising menu.

## Explore a WSe₂ dataset

**3D workspace** — View the data volume alongside a momentum map and two perpendicular energy–momentum slices.

[![BandScope workspace showing a WSe₂ volume alongside its kx–ky, kx–E and ky–E slices](docs/images/tutorial/en/M04c.png)](docs/tutorial/en/M04.md)

**Band dispersion** — Compare the E–k slice along P–Q–R with its negative second derivative along E.

[![E–k slice along P–Q–R on the left and the corresponding second derivative on the right](docs/images/tutorial/en/M05c.png)](docs/tutorial/en/M05.md)

**Energy distribution curves (EDCs)** — The two spectra come from regions A and B on the momentum map.

[![Two selected regions of the momentum map and their overlaid EDCs](docs/images/tutorial/en/M06b.png)](docs/tutorial/en/M06.md)

*The example sums 25 time frames and displays the uncalibrated energy axis in reverse index order.*

## Guides and development

The [English tutorial](docs/tutorial/en/README.md) and [简体中文教程](docs/tutorial/zh-CN/README.md) cover the same workflow. Select any image above to open its chapter. The reference guides below are in Simplified Chinese.

- [Save and restore views](docs/development/view-recipes.md) · [Use the Agent and MCP](docs/development/agent.md)
- [Build a plugin](插件开发指南.md) · [Plugin API](docs/development/plugins.md)
- [Developer documentation](docs/README.md) · [Report an issue](https://github.com/vergil-996/ARPES_3dMAP/issues)

The interface is adapted from [PyQt-SiliconUI](https://github.com/ChinaIceF/PyQt-SiliconUI).
