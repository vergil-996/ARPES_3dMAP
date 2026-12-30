# BandScope tutorial

**English** · [简体中文](../zh-CN/README.md)　|　[Project home](../../../README.md) · [Reference guide in Chinese](../../user-guide.md)

Start with your own NPZ or MAT file. Finish with a band map along a path you choose, two regional spectra and a saved result that you can reopen.

**[Start with setup and language →](M01.md)**　Already installed? [Open a dataset](M02.md) or [build a four-view layout](M04.md).

![The WSe₂ intensity volume, momentum map and two perpendicular energy cuts](../../images/tutorial/en/M04c.png)

*The first milestone is to see the volume and its three orthogonal cuts together. The screenshots use the BandScope v2.3.0 development build. Menus and language options can differ in earlier releases.*

## Before you begin

- **Bring your own data.** The WSe₂ file is private and is used only for the demonstrations. Choose settings that suit your coordinates, features and intensity range. Each chapter includes checks you can make without reproducing our exact figures.
- **Choose your route.** For 3D data, skip the scan steps. For 4D data, identify the fourth axis and its unit. It can represent time, temperature, angle or any other physical quantity.
- **Read the example correctly.** The WSe₂ array has 150 × 150 × 200 × 25 samples. We check the axes, flip the display and sum all 25 frames. E is a sample index with no eV calibration.
- **Start with the manual workflow.** You can complete it using the desktop installer, with no model service, additional plugins or Python development environment. Keep your original data and save results separately.

## Walkthrough

| Chapter | What you will be able to do |
| --- | --- |
| [M01　Setup and language](M01.md) | Choose a CPU or NVIDIA build and set interface and figure languages. |
| [M02　Import and verify axes](M02.md) | Check dimensions and decide whether to flip the display. |
| [M03　Volume and workspace](M03.md) | Adjust camera and opacity, then recover a closed view. |
| [M04　Frames and orthogonal cuts](M04.md) | Control scan intervals and cut thickness separately to make the layout above. |
| [M05　Band dispersion along a path](M05.md) | Trace P–Q–R and compare the E–k cut with its negative second derivative. |
| [M06　Compare regional spectra](M06.md) | Return to XY, select A and B, and compare energy distribution curves (EDCs). |
| [M07　Save figures and data](M07.md) | Save a report figure, numerical results and a view recipe. |
| [M08　Reopen and check a result](M08.md) | Locate matching source data and verify the restored page. |

## Choose a topic

| Question | Chapter |
| --- | --- |
| Can I calibrate an axis that has only indices? | [T01　Axes and calibration](T01.md) |
| How does intensity change with temperature or time? | [T02　Four-dimensional scans](T02.md) |
| Why do equally sized regions give different peak heights? | [T03　Regions and quantitative comparisons](T03.md) |
| How do I check a faint line that appears after processing? | [T04　Weak signals and denoising](T04.md) |
| How do I format figures and reopen results on another computer? | [T05　Publication figures and reproducibility](T05.md) |
| How do I verify an analysis performed by the assistant? | [T06　AI-assisted analysis](T06.md) |
| How can I use official plugins and build a reusable tool? | [T07　Using and building plugins](T07.md) |

Each chapter links to its counterpart in Simplified Chinese. The separate [reference guide](../../user-guide.md) lists parameters and shortcuts in Chinese.
