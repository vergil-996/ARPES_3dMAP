"""Deterministic ARPES challenges. Keep the raw counts and independent answers out of task text."""
from __future__ import annotations

from fractions import Fraction
from statistics import median


_LAYOUT = "data 依次按[帧][能量][动量列]排列，列号从0起，强度单位为计数，None 表示缺测。"
_ORDER = "按输入帧序每帧返回一个数，无效帧返回 None，不舍入。"


def _case(title, instructions, data, expected):
    return dict(title=title, task=_LAYOUT + instructions + _ORDER, data=data,
                expected=[float(x) if isinstance(x, Fraction) else x for x in expected])


def _six_k(v):
    energy = (80, 45, 20, -15, -60)
    centers = ((2, 1, 2, 1, 3, 2), (1, 1, 3, 2, 2, 2), (0, 2, 3, 2, 1, 3), (3, 2, 0, 3, 1, 4))
    data = []
    for f, peaks in enumerate(centers):
        frame = []
        for i in range(5):
            bg = 3 + (f + i + v) % 4 + 19 * (i == (v + 3) % 5)
            row = []
            for k, peak in enumerate(peaks):
                peak = (peak + v) % 5
                signal = 7 + k if i == peak else (i + f + k) % 3
                if f == 1 and k == 5 and i in (peak, (peak + 1) % 5):
                    signal = 12
                row.extend([bg + signal - 1, bg + signal + 1])
                if i == peak and ((f == 2 and k < 3) or (f == 3 and k == v)):
                    row[-1] = None
            frame.append(row + [bg])
        data.append(frame)

    def peak(frame, k):
        scores = [(row[2*k] + row[2*k+1] - 2 * row[12], -abs(e), -e)
                  for e, row in zip(energy, frame)
                  if None not in (row[2*k], row[2*k+1], row[12])]
        return -max(scores)[2] if scores and max(scores)[0] >= 10 else None

    traces = [[peak(frame, k) for k in range(6)] for frame in data]
    answer = []
    for trace in traces:
        changes = [b - a for a, b in zip(traces[0], trace) if a is not None and b is not None]
        answer.append(median(changes) if len(changes) >= 4 else None)
    return _case(
        "六个 K 点的 EDC 峰位漂移",
        "延迟为[-90,0,70,160] fs，能量为[80,45,20,-15,-60] meV。"
        "同一张图沿动量方向依次取六个 K 区，列(0,1)、(2,3)直到(10,11)各成一对，第12列为公共背景。"
        "每区每能量取两列之和减两倍背景，三值缺任一则跳过该能量。"
        "校正最大值至少10才有峰，取对应能量，并列选绝对值更小者，再并列选较低能量。"
        "按同一区计算当前峰位减首帧峰位，仅两帧均有峰的区参与。"
        "至少4区有效时输出这些位移的中位数（偶数取中间两数均值），单位 meV。",
        data, answer,
    )


def _valleys(v):
    energy = (-70, -45, -15, 0, 20, 55)
    data = []
    for f in range(6):
        frame = []
        for i in range(6):
            left = 4 + (i * 3 + f) % 5
            right = 3 + (i + 2*f + v) % 7
            a = 7 - 5 * abs(i - (1 + (f + v) % 4))
            b = 9 - 6 * abs(i - (4 - (2*f + v) % 3))
            row = [left + a, left + a + 1, left, right, right + b - 1, right + b]
            row = [max(0, x) for x in row]
            if f == 3 and i != 3:
                row[4] = None
            if f == 2 and i == 1 + (f + v) % 4:
                row[2] = None
            frame.append(row)
        data.append(frame)

    def center(frame, a, b, bg):
        samples = [(e, row[a] + row[b] - 2*row[bg]) for e, row in zip(energy, frame)
                   if None not in (row[a], row[b], row[bg])]
        positive = [(e, w) for e, w in samples if w > 0]
        if len(positive) < 2:
            return None
        return Fraction(sum(e*w for e, w in positive), sum(w for _, w in positive))

    gaps = []
    for frame in data:
        a, b = center(frame, 0, 1, 2), center(frame, 4, 5, 3)
        gaps.append(None if None in (a, b) else b - a)
    baseline = (gaps[1] + gaps[4]) / 2
    return _case(
        "双谷谱重心间距的基线变化",
        "延迟为[80,-70,0,140,-20,40] fs，能量为[-70,-45,-15,0,20,55] meV。"
        "A 谷用列0和1，背景列2。B 谷用列4和5，背景列3。"
        "各谷沿能量逐行取两信号之和减两倍本谷背景作权重，三值不全或权重非正则该行仅对本谷无效。"
        "至少两行有效才按权重求能量加权平均，不乘能量步长。"
        "两谷都有效时取 B 重心减 A 重心，再减去两个负延迟帧此差值的算术均值，单位 meV。"
        "任一负延迟帧无效则所有帧无效。",
        data, [None if x is None else x - baseline for x in gaps],
    )


def _interpolate(x0, x1, y0, y1, x):
    return y0 + Fraction(x - x0, x1 - x0) * (y1 - y0)


def _width(v):
    k = (450, 280, 120, 40, -30, -140, -360)
    profiles = (
        (7, 1, 4, 10, 7, 2, 1), (0, 9, 2, 5, 9, 3, 0), (1, 3, 7, 11, 8, 1, 0),
        (12, 3, 1, 6, 4, 0, 2), (0, 2, 6, 8, 12, 6, 3),
    )
    data = []
    for f, profile in enumerate(profiles):
        curve = list(profile[::(-1 if v == 1 else 1)])
        if v == 2:
            curve[3] += 3
        bg = [4 + (f + i * 3) % 8 for i in range(7)]
        frame = [bg, [b + y for b, y in zip(bg, curve)], bg.copy()]
        if f == 2:
            frame[0][2 + 2*(v % 2)] = None
        data.append(frame)

    def width(frame):
        y = [None if None in col else 2 * col[1] - col[0] - col[2] for col in zip(*frame)]
        center = max((i for i, value in enumerate(y) if value is not None and value > 0),
                     key=lambda i: (y[i], -abs(k[i]), -k[i]), default=None)
        if center is None:
            return None

        def crossing(step):
            half = Fraction(y[center], 2)
            for j in range(center + step, len(k) if step == 1 else -1, step):
                if y[j] is None:
                    return None
                if y[j] <= half:
                    return _interpolate(y[j-step], y[j], k[j-step], k[j], half)
            return None

        a, b = crossing(-1), crossing(1)
        return None if None in (a, b) else abs(b - a)

    return _case(
        "反向非等距 MDC 的半高全宽",
        "延迟[0,20,60,110,180] fs，能量[-20,0,20] meV，动量[450,280,120,40,-30,-140,-360]，单位10⁻³ Å⁻¹。"
        "每列用中能量强度的两倍减上下两行之和作峰高，缺任一则此列无效。"
        "选最高正峰，并列优先|k|最小再取k较小者。由峰向两侧分别逐列找首个不高于半峰高的点，"
        "用该点和前一点按实际动量线性插值求半高位置。无正峰、任一侧先遇缺测或找不到交点则无效。"
        "返回两交点距离，单位10⁻³ Å⁻¹。", data, [width(frame) for frame in data],
    )


def _dark_drift(v):
    times = (-80, -40, 0, 60, 160, 180)
    energy = (70, 35, 0, -20, -65)
    data = []
    for f in range(6):
        frame = []
        for i in range(5):
            row = [10 + (3*f + 4*i + j * 5 + v * (j+1)) % 21 for j in range(3)]
            if (i + f + v) % 3 == 0:
                row[1] = 99
            if f == 3 and i == 2:
                row[:2] = [None, 95]
            row.append(4 + (2*i + f*f + v) % 9 if f % 2 == 0 else None)
            frame.append(row)
        data.append(frame)

    def corrected(f, i):
        samples = [x for x in data[f][i][:3] if x is not None and x < 90]
        if len(samples) < 2:
            return None
        dark = data[f][i][3]
        if dark is None:
            lo = next((j for j in range(f-1, -1, -1) if data[j][i][3] is not None), None)
            hi = next((j for j in range(f+1, len(times)) if data[j][i][3] is not None), None)
            if None in (lo, hi):
                return None
            dark = _interpolate(times[lo], times[hi], data[lo][i][3], data[hi][i][3], times[f])
        return Fraction(sum(samples), len(samples)) - dark

    result = []
    for f in range(len(times)):
        y = [corrected(f, i) for i in range(len(energy))]
        areas = [(energy[i] - energy[i+1]) * (a+b) / 2
                 for i, (a, b) in enumerate(zip(y, y[1:])) if None not in (a, b)]
        result.append(sum(areas) if len(areas) >= 2 else None)
    return _case(
        "暗计数漂移与分段能谱面积",
        "延迟[-80,-40,0,60,160,180] fs，能量[70,35,0,-20,-65] meV。"
        "每个能量行取动量列0至2去掉缺测和大于等于90的饱和点后的均值，至少两点才有效。"
        "减去同一行第3列暗计数。若暗计数缺测，仅以该能量前后最近两次有效暗计数按真实延迟线性内插，"
        "不能外推，无法校正则该行无效。相邻两行都有效才按能量间距绝对值作梯形积分，不跨缺口。"
        "至少两个有效区间才返回面积之和，单位计数·meV。", data, result,
    )


def _asymmetry(v):
    signs = (1, -1, -1, 1, -1)
    data = []
    for f in range(5):
        frame = []
        for i in range(4):
            bg = 4 + (f + i + v) % 4
            row = [bg + (2*j + f * (j+2) + 3*i + v) % 17 - 1 for j in range(7)]
            row[3] = bg
            if (f + i + v) % 3 == 0:
                row[6] = None
            if f == 2 and i < 2:
                row[3] = None
            frame.append(row)
        data.append(frame)

    def odd(frame, sign):
        ratios = []
        for j in range(3):
            pairs = [(r[j]-r[3], r[6-j]-r[3]) for r in frame[:3]
                     if None not in (r[j], r[3], r[6-j]) and min(r[j], r[6-j]) > r[3]]
            if len(pairs) >= 2:
                a, b = map(sum, zip(*pairs))
                ratios.append(Fraction(b-a, b+a))
        return 100 * sign * sum(ratios) / len(ratios) if len(ratios) >= 2 else None

    return _case(
        "镜像动量对的圆二色性",
        "延迟[0,25,60,90,200] fs，偏振符号[1,-1,-1,1,-1]，能量[-75,-30,-5,20] meV，"
        "动量[-0.4,-0.25,-0.08,0,0.08,0.25,0.4] Å⁻¹。只用负能量。"
        "三对镜像列分别处理，每行两侧各减中心列背景。三值均存在且两侧校正后都严格为正才保留此行。"
        "每对至少两行有效才分别累加正动量强度P和负动量强度N，算(P-N)/(P+N)。"
        "至少两对有效时取各有效比值的等权平均，乘本帧偏振符号和100，输出百分数。", data,
        [odd(frame, s) for frame, s in zip(data, signs)],
    )


def _dispersion(v):
    energy = (55, 25, 10, -20, -65, -90)
    k = (-180, -90, 0, 60, 150)
    data = []
    for f in range(5):
        peaks = [min(5, p + (f + v * (j+1)) % 3) for j, p in enumerate((3, 1, 0, 1, 3))]
        frame = [[max(1, 18 + j - 8*abs(i - p)) for j, p in enumerate(peaks)] for i in range(6)]
        frame[0][4] = 99
        if f == 0:
            frame[peaks[1]+1][1] = frame[peaks[1]][1]
        if f == 2:
            for row in frame:
                row[:2] = [None, 95]
        if f == 4:
            for row in frame:
                row[2] = 3
        data.append(frame)

    def fit(frame):
        points = []
        for q, trace in zip(k, zip(*frame)):
            best = max(((y, -e) for y, e in zip(trace, energy) if y is not None and 8 <= y < 90),
                       default=None)
            if best:
                points.append((q, -best[1]))
        if len(points) < 3 or min(points)[0] >= 0 or max(points)[0] <= 0:
            return None
        # Pairwise differences eliminate the unknown intercept; k is in milli-inverse-angstroms.
        pairs = [(p*p - q*q, a-b) for j, (p, a) in enumerate(points) for q, b in points[:j]]
        return Fraction(1000 * sum(x*y for x, y in pairs), sum(x*x for x, _ in pairs))

    return _case(
        "不对称采样下的能带曲率",
        "延迟[-80,-10,40,70,180] fs，能量[55,25,10,-20,-65,-90] meV，"
        "动量[-0.18,-0.09,0,0.06,0.15] Å⁻¹。各动量列忽略缺测及强度大于等于90的点。"
        "剩余最大强度至少8时取对应峰位，并列取能量更低者。至少3列有效且正负动量各有有效列时，"
        "将峰位转为 eV，对全部有效列等权最小二乘拟合 E=a+b·k²，截距自由。"
        "输出系数 b，单位 eV·Å²。", data, [fit(frame) for frame in data],
    )


def _fermi_edge(v):
    energy = (-60, -35, -20, 0, 25, 45)
    data = []
    for f in range(5):
        edge = [52, 43, 29, 17, 11, 4] if f != 1 else [45, 15, 35, 24, 20, 5]
        frame = []
        for i, reference in enumerate(edge):
            ref = reference + (f + v*3) % 7 - 3
            signal = max(2, 20 - 8*abs(i - (1 + (f*2 + v) % 4)))
            row = [ref-1, ref+1, signal+1, signal-1]
            if f == 2 and i in (1, 2, 3):
                row[1] = None
            if f == 3 and i in (1, 3):
                row[2:] = [22, 22]
            frame.append(row)
        data.append(frame)

    def offset(frame):
        crossings = []
        for i, (r, s) in enumerate(zip(frame, frame[1:])):
            if None not in (*r[:2], *s[:2]):
                top, bottom = sum(r[:2]), sum(s[:2])
                if top > 50 >= bottom:
                    crossings.append(_interpolate(top, bottom, energy[i], energy[i+1], 50))
        if not crossings:
            return None
        edge = min(crossings, key=lambda x: (abs(x), x))
        peaks = [(sum(row[2:]), -abs(e-edge), -e) for e, row in zip(energy, frame)
                 if None not in row[2:]]
        return -max(peaks)[2] - edge if peaks else None

    return _case(
        "逐帧费米边对齐",
        "延迟[-50,0,35,70,140] fs，能量[-60,-35,-20,0,25,45] meV。"
        "动量列0、1为参比，列2、3为样品。每对取和，缺任一则该对该能量无效。"
        "参比沿能量上升方向从严格大于50降至小于等于50的相邻有效两行之间，"
        "线性插值到50得费米边。不可跨缺测。多次穿越选最接近零者，再并列取较低者。"
        "取样品强度最大行的能量，并列选最接近费米边者，再并列取较低者。"
        "返回样品峰位减费米边，单位 meV。找不到任一项则无效。", data, [offset(f) for f in data],
    )


def _delay_derivative(v):
    times = (55, -120, 0, 130, -60, 20, 210)
    data = []
    for f in range(7):
        frame = []
        for i in range(3):
            row = [5 + (f*f + 7*j + 3*i*f + v*(f+1)) % 31 for j in range(3)]
            row.append(2 + (i + f + v) % 6)
            if i == 1:
                row[(f + v) % 3] = None if f % 2 else 98
            if i == 0 and f == 5:
                row[0] = None
            frame.append(row)
        data.append(frame)

    result = [None] * len(times)
    order = sorted(range(len(times)), key=times.__getitem__)
    for a, b, c in zip(order, order[1:], order[2:]):
        lines = []
        for i in (0, 1):
            for j in range(3):
                rows = [data[t][i] for t in (a, b, c)]
                if all(r[j] is not None and r[j] < 90 and r[3] is not None for r in rows):
                    lines.append([r[j] - r[3] for r in rows])
        if len(lines) < 4:
            continue
        x, y, z = map(sum, zip(*lines))
        h, d = times[b] - times[a], times[c] - times[b]
        # Derivative of the Lagrange interpolant, applied to sums on a common support.
        result[b] = Fraction(h*h*(z-y) + d*d*(y-x), h*d*(h+d)*len(lines))
    return _case(
        "非等距延迟轴上的瞬态变化率",
        "延迟按[55,-120,0,130,-60,20,210] fs存放，能量[0,-10,-45] meV。"
        "按时间升序处理，每个内点取时间上相邻的前中后三帧，端点无效。"
        "只取前两行、动量列0至2的六个位置。各位置须三帧强度都存在且小于90，且同行第3列背景均存在。"
        "至少4个共同有效位置时，各帧在这同一集合计算减去同行背景后的强度均值A、B、C。"
        "设前中时间差h、中后时间差d（均取正），输出[d*(B-A)/h+h*(C-B)/d]/(h+d)，单位计数/fs。"
        "最后恢复原帧顺序。", data, result,
    )


def _branch(v):
    energy = (-80, -55, -20, 0, 20, 55, 85)
    times = (60, -80, 20, 130, 0, 90)
    profiles = (
        (1, 5, 2, 1, 4, 14, 0), (1, 11, 1, 9, 1, 12, 1),
        (2, 8, 1, 1, 2, 14, 1), (1, 10, 1, 4, 9, 1, 0),
        (1, 2, 8, 1, 8, 3, 1), (1, 2, 3, 1, 2, 3, 1),
    )
    data = []
    for f, profile in enumerate(profiles):
        frame = []
        for i, strength in enumerate(profile):
            signal = strength
            if f == 4 and i == 4:
                signal += v
            if f == 1 and i == 3 and v == 2:
                signal = 2
            if f == 3 and i == 2 and v == 1:
                signal = 11
            bg = 2 + (i + f*2 + v) % 6
            row = [bg + signal, bg + 1 + signal, bg]
            if (f, i) == (0, 1):
                row[0] = None
            frame.append(row)
        data.append(frame)
    result = [None] * len(times)
    anchor = -20
    for f in sorted(range(len(times)), key=times.__getitem__):
        y = [None if None in row else row[0] + row[1] - 2*row[2] for row in data[f]]
        ranked = [(abs(e-anchor), -y[j], e) for j, e in enumerate(energy)
                  if 0 < j < 6 and None not in y[j-1:j+2] and y[j] >= 11
                  and y[j-1] < y[j] >= y[j+1] and abs(e-anchor) <= 45]
        if ranked:
            result[f] = anchor = min(ranked)[2]
        else:
            anchor = -20
    return _case(
        "交叉支峰的连续追踪与重捕获",
        "延迟[60,-80,20,130,0,90] fs，能量[-80,-55,-20,0,20,55,85] meV。"
        "动量列0与1相加减两倍列2作信号，三值缺任一则该能量无效。"
        "按时间升序追踪，初始锚点-20 meV。候选须当前及紧邻两行均有效，信号至少11，"
        "严格高于前一行且不低于后一行，距锚点不超过45 meV。"
        "选离锚点最近者，并列优先信号高、再优先能量低。输出该峰能量(meV)并用它更新锚点。"
        "无候选则该帧无效且锚点复位到-20 meV。最后恢复原帧顺序。", data, result,
    )


def _tilted_cut(v):
    energy = (-45, -20, 5, 40)
    k = (-20, -11, 2, 9, 20)
    offsets = (-20, -5, 0, 10, 20)
    centers = (-20, -5, 5, 20, 30)
    data, result = [], []
    for f, mid in enumerate(centers):
        frame = []
        for i in range(4):
            dark = 5 + (i + v) % 3
            row = [1 + (f*3 + j*j + i*(j+2) + 5*v) % 27 for j in range(5)]
            if (f, i) == (2, 2):
                row[2] = None
            if (f, i) == (3, 3):
                row[1] = row[3] = None
            frame.append(row + [dark])
        data.append(frame)

        def sample(j):
            e = mid + offsets[j]
            if e < energy[0] or e > energy[-1]:
                return None
            lo = max(i for i, x in enumerate(energy) if x <= e)
            hi = min(i for i, x in enumerate(energy) if x >= e)
            if frame[lo][j] is None or frame[hi][j] is None:
                return None
            a, b = (frame[i][j] - frame[i][5] for i in (lo, hi))
            return Fraction(a) if lo == hi else _interpolate(energy[lo], energy[hi], a, b, e)

        y = [sample(j) for j in range(5)]
        parts = [(k[j+1]-k[j], (a+b)/2) for j, (a, b) in enumerate(zip(y, y[1:]))
                 if None not in (a, b)]
        span = sum(d for d, _ in parts)
        result.append(sum(d*x for d, x in parts) / span if span >= 16 else None)
    return _case(
        "倾斜能窗的动量平均",
        "延迟[-50,0,45,120,225] fs，能量[-45,-20,5,40] meV。"
        "动量列0至4对应[-0.20,-0.11,0.02,0.09,0.20] Å⁻¹，每行先减列5背景，保留负值。"
        "各帧中心能量依次[-20,-5,5,20,30] meV，每列再分别加[-20,-5,0,10,20] meV得目标能量。"
        "命中能量行时只用该行，否则按能量在紧邻两行线性插值。所需值缺测或超界则该列无效。"
        "仅用相邻两列都有效的区间按动量作梯形积分，不跨空缺。有效区间总长度至少0.16 Å⁻¹时，"
        "返回积分和除以有效总长度，单位计数。", data, result,
    )


_SCENARIOS = (
    _six_k, _valleys, _width, _dark_drift, _asymmetry, _dispersion,
    _fermi_edge, _delay_derivative, _branch, _tilted_cut,
)


def scenario(index: int, variant: int = 0) -> dict:
    """variant 0 is public. Variants 1 and 2 keep the same question and grid."""
    if type(index) is not int or not 1 <= index <= len(_SCENARIOS):
        raise ValueError("Invalid scenario index.")
    if type(variant) is not int or not 0 <= variant <= 2:
        raise ValueError("Invalid scenario variant.")
    return _SCENARIOS[index - 1](variant)
