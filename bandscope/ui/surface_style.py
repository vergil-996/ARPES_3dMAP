"""视图网格与渲染面的形状常量（共享）。"""

__all__ = [
    "FOCUS_RING_WIDTH",
    "FOCUS_RING_RADIUS",
    "SURFACE_CORNER_RADIUS",
    "NATIVE_SURFACE_INSET",
]

#: 聚焦视图的整格描边：画在单元格上，渲染面相对单元格内缩这么宽把它露出来。
FOCUS_RING_WIDTH = 2
#: 单元格画面区的圆角半径：描边外沿与单元格自己的圆角框共用这一套外轮廓。
FOCUS_RING_RADIUS = 8
#: 画布可见区域的圆角半径：描边外沿向内收一圈。
SURFACE_CORNER_RADIUS = FOCUS_RING_RADIUS - FOCUS_RING_WIDTH
#: 含原生窗口的渲染面（三维画布）多收 1px：原生窗口裁不出圆角，只能让直角尖角
#: 落在描边外沿以内，再由描边浮窗（ViewFrameOverlay）画在它上面盖住。
NATIVE_SURFACE_INSET = FOCUS_RING_WIDTH + 1
