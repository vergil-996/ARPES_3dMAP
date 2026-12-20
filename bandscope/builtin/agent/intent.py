"""Pure, side-effect-free classification of user cancel/pause/clarify intent (no Qt/IO)."""
from __future__ import annotations

import re
from dataclasses import dataclass

INTENT_NONE = "none"
INTENT_STOP = "stop"
INTENT_PAUSE = "pause"
INTENT_RESUME = "resume"
INTENT_CANCEL_STEP = "cancel_step"
INTENT_AMBIGUOUS = "ambiguous"
INTENT_KINDS = (INTENT_NONE, INTENT_STOP, INTENT_PAUSE, INTENT_RESUME,
                INTENT_CANCEL_STEP, INTENT_AMBIGUOUS)

BLANK_VIEW_MESSAGE = (
    "BandScope 2.0 支持空白视图：可以直接新增 Level 1 空白视图槽（不进页面树，最多 6 格），"
    "也可以复制当前页面/视图，或制作无数据来源的自定义交互页。"
)
BLANK_VIEW_NEXT_ACTION = (
    "调用 manage_view action=new_blank 新增空白视图槽（满 6 格会返回 view_limit），"
    "或用 action=duplicate 复制当前视图，或经 create_result 打开自定义交互页；不要再宣称软件没有空白视图。"
)

_BLANK_VIEW_TERMS = (
    "空白视图", "空视图", "空白格子", "空白格", "空白页面", "空白页", "空页面",
    "空的视图", "空的页面", "blankview", "blankpage", "emptyview",
)
_BLANK_VIEW_NEGATIONS = ("不需要", "不要", "不用", "不想要", "无需", "不是", "并非", "不叫",
                         "别", "勿")
_BLANK_VIEW_SPACES = re.compile(r"\s+")
_SENTENCE_SPLIT = re.compile(r"[，,。．.！!？?、；;：:～~…·—\r\n]+")


@dataclass
class IntentContext:
    task_active: bool
    restorable_pending: bool = False
    state: str = ""
    open_question: str = ""
    pending_steps: tuple[str, ...] = ()
    done_steps: tuple[str, ...] = ()
    ambiguous_pending: bool = False


@dataclass
class IntentDecision:
    kind: str = INTENT_NONE
    step: str = ""
    step_done: bool = False
    ask: str = ""
    reason: str = ""
    steps: tuple[str, ...] = ()
    done_steps: tuple[str, ...] = ()


_PUNCT = re.compile(r"[\s，,。．.！!？?、；;：:～~…·—\-\"'“”‘’「」『』（）()\[\]【】<>《》]+")
_CLAUSE_SPLIT = re.compile(r"[\s，,。．.！!？?、；;：:～~…·—\-\"'“”‘’「」『』（）()\[\]【】<>《》]+")
_PARTICLES = "吧了啊哦呢呀嘛哈"
_UNIT_PUNCT = re.compile(r"[\s，,。．.！!？?、；;：:～~…·—\-\"'“”‘’「」『』（）()\[\]【】<>《》]+")

_QUOTE_PATTERNS = (
    re.compile(r"「([^」]*)」"),
    re.compile(r"『([^』]*)』"),
    re.compile(r"“([^”]*)”"),
    re.compile(r"‘([^’]*)’"),
    re.compile(r'"([^"]*)"'),
    re.compile(r"'([^']*)'"),
)
_CANCEL_TOKEN = re.compile(
    r"算了|不做了|不弄了|别做了|别弄了|不要做|不要弄|不用做|不用继续|取消|停止|停掉|"
    r"停一下|停一停|暂停|终止|结束任务|不干了|放弃|跳过|跳掉|先不|停"
)
_QUESTION_MARKERS = ("为什么", "怎么", "为何", "怎么会", "是不是", "凭什么", "干嘛不", "怎么还",
                     "能不能", "可不可以", "要不要", "什么时候")
_QUESTION_TAIL = re.compile(r"(?:吗|么)[？?]?$")
# Rhetorical stop requests are commands even though they are phrased as questions.
_RHETORICAL_WHY = re.compile(
    r"(?:为什么|怎么|为何|干嘛)?(?:还不|还没|到现在还不|至今还不)"
    r"(?:停止|停下|停下来|停掉|取消|结束|终止)(?![了掉成功完成好完])")
_RHETORICAL_TOLD = re.compile(
    r"(?:不是)?(?:让你|叫你)(?:我|你|它|他)?(?:停止|停下|停下来|停掉|取消|结束|终止)")
_CONTINUATION_CUES = ("继续", "接着", "然后", "剩下", "其余", "照旧")
_CONDITIONAL_MARKERS = ("如果", "要是", "假如", "万一", "若", "的话", "除非", "一旦")

_LEAD_FILLERS = (
    "我刚才说", "我刚说", "我说", "跟你说了", "跟你说", "请帮我", "帮我", "麻烦你", "麻烦",
    "请你", "请", "先这样吧", "这样吧", "行吧", "那还是", "还是", "那就", "现在就", "赶紧",
    "立刻", "马上", "快", "先", "那", "就", "行了", "好了", "嗯", "啊", "哦",
)
_NEGATED_ACTION = re.compile(
    r"(?:先不要|暂时别|先别|不要|不用|不必|无需|别|不)(?:停止|停|取消|结束|终止|放弃|暂停)")

# Stop phrases whose particle-stripped form is unambiguous (no bare ambiguous single words).
_STOP_RAW = frozenset({
    "取消吧", "停止吧", "终止吧", "结束吧", "停了吧", "别做了吧", "别弄了吧", "停吧", "取消掉吧",
})
_STOP_NORMALIZED = frozenset({
    "算了不做", "算了不弄", "算了别做", "算了别弄", "算了不要", "算了不用",
    "算了停", "算了取消",
    "不做", "不弄", "别做", "别弄", "不要做", "不要弄", "不用做", "不用继续",
    "不要继续", "别继续", "不要再继续", "不用再继续", "别再继续",
    "不要再做", "不要再弄", "别再做", "别再弄", "不用再做",
    "不想做", "不想弄", "不想继续", "不想干", "不想要",
    "取消这次任务", "取消任务", "取消这个任务", "取消这次", "取消这个", "取消掉",
    "停止任务", "停止这个任务", "停止", "停止操作", "停掉", "停下", "停下来",
    "终止任务", "终止", "结束任务", "结束这次任务", "结束",
    "不干", "放弃这个任务", "放弃任务", "放弃",
    "可以停", "可以停止", "可以结束", "可以取消",
})

# "Don't continue" keeps the task paused instead of stopping it.
_STAY_PAUSED = frozenset({
    "不要继续", "别继续", "不用继续", "不必继续", "不继续", "先别继续", "暂时别继续",
})

_PAUSE_NORMALIZED = frozenset({
    "先停一下", "暂停", "先暂停", "暂停一下", "等一下", "先等等", "先别继续", "停一停",
    "暂停任务", "先停一停", "停一下", "先暂停一下", "先停", "先等", "暂时停一下",
})

_RESUME_NORMALIZED = frozenset({
    "继续", "继续任务", "继续处理", "继续做", "接着做", "接着来", "接着", "照原计划",
    "按原计划", "按计划继续", "没事", "恢复", "恢复任务", "继续吧", "继续干", "可以继续",
})

_AMBIGUOUS_SINGLES = frozenset({"算", "算了", "不用", "不用了", "不要", "不要了",
                                "不必", "不必了", "取消", "取消一下", "停"})

_BUILTIN_STEPS = (
    "背景扣除", "二阶导数", "二阶导", "归一化", "去噪", "降噪", "切片", "裁剪", "积分",
    "增强", "导出", "色阶", "拟合", "平滑", "滤波", "旋转", "投影", "求和", "平均",
    "选区", "对比度", "亮度", "伽马", "扫参", "EDC", "复制页面", "路径", "折线",
)

_STEP_PATTERNS = (
    re.compile(r"(?:先)?(?:不要|不用|不必|别|不)([\u4e00-\u9fffA-Za-z0-9_]{1,20}?)了"),
    re.compile(r"(?:跳过|跳掉|略过)([\u4e00-\u9fffA-Za-z0-9_]{1,20}?)"
               r"(?=$|继续|接着|然后|剩下|其余|其他|照旧|后面|直接|改|换成)"),
    re.compile(r"取消([\u4e00-\u9fffA-Za-z0-9_]{1,20}?)这?一?步"),
    re.compile(r"([\u4e00-\u9fffA-Za-z0-9_]{1,20}?)先不做"),
    re.compile(r"先不(?:要|用)?([\u4e00-\u9fffA-Za-z0-9_]{1,20}?)了"),
    re.compile(r"把([\u4e00-\u9fffA-Za-z0-9_]{1,20}?)"
               r"(?:取消|跳过|跳掉|去掉|删掉|先放一边|放一边|不用做|别做|不要做|先不做)"),
    re.compile(r"([\u4e00-\u9fffA-Za-z0-9_]{1,20}?)"
               r"(?:取消掉|取消了|不用做了|就别做了|不要了|先不做|先放一边|放一边)"),
    re.compile(r"(?:不用|不要|别|不需要)([\u4e00-\u9fffA-Za-z0-9_]{1,20}?)"
               r"(?=$|直接|改|换成|继续|接着)"),
)
_STEP_SPLIT = re.compile(r"和|跟|与|以及|还有|、")
_FILLER_STEPS = frozenset({"用", "要", "做", "弄", "干", "走", "去", "看", "停"})

_GENERIC_SKIP_FORMS = frozenset({
    "跳过这一步", "跳过这步", "略过这一步", "略过这步",
    "取消这一步", "取消这步", "取消当前这一步", "跳过当前这一步", "略过当前这一步",
    "当前这一步跳过", "这一步跳过", "这步跳过", "这一步取消", "这步取消",
    "这一步不做", "这步不做", "这一步先不做", "这步先不做", "这一步不做了", "这步不做了",
    "这一步不用做", "这步不用做", "不做这一步", "不做这步",
    "这一步不要", "这步不要", "这一步别做", "这步别做",
    "只取消这一步", "只跳过这一步", "仅跳过这一步", "仅取消这一步",
})
_CANCEL_X_EXCLUDES = frozenset({"这次", "这个", "任务", "吧", "掉", "这次任务", "这个任务", "一下"})
_CANCEL_X = re.compile(r"^取消(.+)$")
_GENERIC_STEP_ASK = "是跳过当前这一步，还是整个任务都停下？"

_GIVEUP_MARKERS = ("算了", "行了", "好了", "先这样", "够了")
_STOP_VERBS = ("不做", "不弄", "别做", "别弄", "不要", "不用", "停", "取消", "结束", "终止",
               "放弃", "不想做", "不想弄", "不想继续", "不想干")
_REPEATED_GIVEUP = re.compile(r"^(?:算了){2,}$")

# Answers to the clarification question ("skip the step, or stop the whole task?").
_CLARIFY_SKIP = (
    "跳过", "跳掉", "只取消这", "只跳过", "仅跳过", "取消这一步", "取消这步",
    "这一步不做", "这步不做", "不做这一步", "不做这步", "这一步不要", "这步不要",
    "这一步别做", "这步别做", "这一步跳过", "这步跳过",
    "继续其余", "继续剩下", "继续其他", "其余继续", "其他继续", "其他照旧", "其余照旧",
    "不去噪", "不要去噪", "别去噪", "不用去噪", "只取消",
)
_CLARIFY_STOP = (
    "都停下", "都停", "全部停下", "全部停", "全都停下", "全停", "整个任务", "整个都停",
    "整个", "全部", "都不做了", "都别做了", "都不做", "都别做", "都取消", "全部取消",
    "不做了", "不做", "不干", "放弃", "停止", "停下", "停下来", "停掉", "结束", "终止",
)
_CLARIFY_STOP_WEAK = ("取消", "取消吧", "停", "停吧", "算了不做", "别做了", "别做")
_CLARIFY_NEGATED = re.compile(r"(?:不用|不要|别|不必|无需|不需要)(?:停|停止|取消|结束|终止)")
_CLARIFY_RESUME = ("继续", "接着做", "照原计划", "按原计划", "没事", "恢复", "接着来", "照旧")

# Conservative idle safety net: a short, object-free cancel phrase must never start a task.
_IDLE_CANCEL_TOKEN = re.compile(
    r"算了|不做了|不弄了|别做了|别弄了|不要做|不要弄|不用做|不用继续|取消|停止|停掉|"
    r"终止|结束|不干了|放弃|跳过|跳掉|暂停")
_IDLE_CANCEL_OBJECTS = (
    "页面", "选区", "视图", "图", "数据", "切片", "去噪", "裁剪", "积分", "导出", "色阶",
    "曲线", "结果", "按钮", "插件", "工程", "文件", "目录", "窗口", "会话", "对话", "输入",
    "参数", "设置", "显示", "坐标", "区间", "帧", "范围", "标注", "标记", "备注", "高亮",
    "叠加", "层", "动画", "试用", "安装", "更新", "下载", "上传", "保存", "恢复", "加载",
    "打开", "关闭", "新建", "复制", "切换", "移动", "调整", "修改", "生成", "提取", "计算",
    "拟合", "平滑",
)


def _raw_compact(text):
    return _PUNCT.sub("", str(text or "").strip().lower())


def _normalize_whole(text):
    return _strip_particles(_raw_compact(text))


def is_resume_command(text):
    return _normalize_whole(text) in _RESUME_NORMALIZED


def _normalize_step_text(value):
    return _UNIT_PUNCT.sub("", str(value or "").strip().lower())


def _strip_leading_fillers(value):
    value = str(value or "")
    changed = True
    while changed and value:
        changed = False
        for filler in _LEAD_FILLERS:
            if value.startswith(filler):
                value = value[len(filler):]
                changed = True
                break
    return value


def _strip_particles(value):
    value = str(value or "")
    while value and value[-1] in _PARTICLES:
        value = value[:-1]
    return value


def _split_clauses(text):
    spans = []
    value = str(text or "")
    start = 0
    for match in _CLAUSE_SPLIT.finditer(value):
        piece = value[start:match.start()]
        if piece.strip():
            spans.append((start, match.start(), piece))
        start = match.end()
    tail = value[start:]
    if tail.strip():
        spans.append((start, len(value), tail))
    return spans


def _find_builtin(text):
    value = _normalize_step_text(text)
    if not value:
        return ""
    best = ""
    best_pos = len(value) + 1
    for word in _BUILTIN_STEPS:
        norm = _normalize_step_text(word)
        pos = value.find(norm)
        if pos < 0:
            continue
        if pos < best_pos or (pos == best_pos and len(norm) > len(_normalize_step_text(best))):
            best = word
            best_pos = pos
    return best


def _canonical_candidate(candidate, matched_title=""):
    value = _normalize_step_text(candidate)
    if not value:
        return ""
    for word in sorted(_BUILTIN_STEPS, key=lambda item: len(_normalize_step_text(item)), reverse=True):
        norm = _normalize_step_text(word)
        if norm and (norm in value or value in norm):
            return word
    keyword = _find_builtin(matched_title) if matched_title else ""
    if keyword:
        return keyword
    return str(candidate or matched_title or "").strip()


def _matches_title(candidate, title):
    norm_c = _normalize_step_text(candidate)
    norm_t = _normalize_step_text(title)
    if not norm_c or not norm_t:
        return False
    return norm_c in norm_t or norm_t in norm_c


def _match_step(candidate, titles):
    for title in titles:
        if _matches_title(candidate, title):
            return title
    return ""


def _is_cancel_word(text):
    return bool(_CANCEL_TOKEN.search(str(text or "")))


def _has_quote(text):
    value = str(text or "")
    for pattern in _QUOTE_PATTERNS:
        for match in pattern.finditer(value):
            if _is_cancel_word(match.group(1)):
                return True
    return False


def _locate_step(context):
    texts = [context.open_question]
    texts.extend(context.pending_steps or ())
    texts.extend(context.done_steps or ())
    for text in texts:
        keyword = _find_builtin(text)
        if keyword:
            return keyword
    if context.pending_steps:
        return _normalize_step_text(context.pending_steps[0])
    if context.done_steps:
        return _normalize_step_text(context.done_steps[0])
    return ""


def _is_question_feedback(value):
    compact = _raw_compact(value)
    if any(marker in compact for marker in _QUESTION_MARKERS):
        return True
    return bool(_QUESTION_TAIL.search(str(value or "").strip()))


def _rhetorical_stop(value):
    """True for "为什么还不停止" / "刚才不是让你停止吗"; questions about state are not commands."""
    text = str(value or "")
    if _RHETORICAL_TOLD.search(text):
        return True
    if not _RHETORICAL_WHY.search(text):
        return False
    if any(cue in text for cue in _CONTINUATION_CUES):
        return False
    if _QUESTION_TAIL.search(text.strip()) and not any(
            marker in text for marker in ("为什么", "怎么", "为何")):
        return False
    return True


def _is_stop_clause(forms):
    if forms["raw_norm"] in _PAUSE_NORMALIZED or forms["norm"] in _PAUSE_NORMALIZED:
        return False
    raw = forms["raw"]
    stripped = forms["stripped"]
    norm = forms["norm"]
    raw_norm = forms["raw_norm"]
    if raw in _STOP_RAW or stripped in _STOP_RAW or raw_norm in _STOP_RAW:
        return True
    if raw in _STOP_NORMALIZED or stripped in _STOP_NORMALIZED:
        return True
    if norm in _STOP_NORMALIZED or raw_norm in _STOP_NORMALIZED:
        return True
    if _REPEATED_GIVEUP.match(stripped):
        return True
    if any(marker in stripped for marker in _GIVEUP_MARKERS) and any(
            verb in stripped for verb in _STOP_VERBS):
        return True
    return False


def _clause_forms(piece):
    raw = _raw_compact(piece)
    stripped = _strip_leading_fillers(raw)
    norm = _strip_particles(stripped)
    raw_norm = _strip_particles(raw)
    return {"raw": raw, "stripped": stripped, "norm": norm, "raw_norm": raw_norm,
            "negated": bool(_NEGATED_ACTION.search(raw))}


def _resolve_step(candidate, context):
    candidate = str(candidate or "").strip()
    norm_candidate = _normalize_step_text(candidate)
    if len(norm_candidate) < 2 or norm_candidate in _FILLER_STEPS:
        return None
    pending_title = _match_step(candidate, context.pending_steps or ())
    done_title = _match_step(candidate, context.done_steps or ())
    keyword = _find_builtin(candidate)
    if not pending_title and not done_title and not keyword:
        return None
    step = _canonical_candidate(candidate, pending_title or done_title)
    if not step:
        return None
    step_done = bool(
        (done_title and not pending_title)
        or (not pending_title and not done_title and keyword
            and _match_step(keyword, context.done_steps or ())
            and not _match_step(keyword, context.pending_steps or ())))
    return step, step_done


def _step_decisions(candidate, context, reason="cancel_step"):
    parts = [part for part in _STEP_SPLIT.split(str(candidate or "")) if part.strip()]
    resolved = []
    for part in parts or [candidate]:
        item = _resolve_step(part, context)
        if item is not None and item[0] not in [step for step, _ in resolved]:
            resolved.append(item)
    if not resolved:
        return None
    steps = tuple(step for step, _ in resolved)
    done = tuple(step for step, flag in resolved if flag)
    return IntentDecision(INTENT_CANCEL_STEP, step=steps[0],
                          step_done=bool(done) and len(done) == len(steps),
                          reason=reason, steps=steps, done_steps=done)


def _generic_skip_decision(context, reason="cancel_step"):
    step = _locate_step(context)
    if step:
        done = bool(_match_step(step, context.done_steps or ())
                    and not _match_step(step, context.pending_steps or ()))
        return IntentDecision(INTENT_CANCEL_STEP, step=step, step_done=done, reason=reason,
                              steps=(step,), done_steps=(step,) if done else ())
    return IntentDecision(INTENT_AMBIGUOUS, step="", ask=_GENERIC_STEP_ASK, reason="ambiguous")


def _match_cancel_step_clause(forms, context):
    norm = forms["norm"]
    stripped = forms["stripped"]
    if norm in _GENERIC_SKIP_FORMS or forms["raw_norm"] in _GENERIC_SKIP_FORMS:
        return _generic_skip_decision(context)
    cancel_x = _CANCEL_X.match(norm)
    if cancel_x:
        rest = cancel_x.group(1)
        if len(_normalize_step_text(rest)) >= 2 and rest not in _CANCEL_X_EXCLUDES:
            decision = _step_decisions(rest, context)
            if decision is not None:
                return decision
    if not stripped:
        return None
    for pattern in _STEP_PATTERNS:
        for match in pattern.finditer(stripped):
            decision = _step_decisions(match.group(1), context)
            if decision is not None:
                return decision
    return None


def _clarify_decision(value, context):
    """Classify the answer to "skip the step, or stop the whole task?"."""
    normalized = _normalize_whole(value)
    locate = _locate_step(context)
    if any(token in normalized for token in _CLARIFY_SKIP):
        return _generic_skip_decision(context, reason="clarify_skip")
    negated = bool(_CLARIFY_NEGATED.search(normalized))
    if not negated and any(token in normalized for token in _CLARIFY_STOP):
        return IntentDecision(INTENT_STOP, step=locate, reason="clarify_stop")
    decision = _match_cancel_step_clause(_clause_forms(value), context)
    if decision is not None:
        decision.reason = "clarify_skip"
        return decision
    if normalized in _RESUME_NORMALIZED or any(token in normalized for token in _CLARIFY_RESUME):
        return IntentDecision(INTENT_RESUME, reason="clarify_resume")
    if not negated and any(token in normalized for token in _CLARIFY_STOP_WEAK):
        return IntentDecision(INTENT_STOP, step=locate, reason="clarify_stop")
    if normalized in _AMBIGUOUS_SINGLES:
        step = _locate_step(context)
        ask = ("是跳过" + step + "，还是整个任务都停下？") if step \
            else _GENERIC_STEP_ASK
        return IntentDecision(INTENT_AMBIGUOUS, step=step, ask=ask, reason="ambiguous")
    return IntentDecision(reason="clarify_other")


def _decision_kind(text, context):
    value = str(text or "").strip()
    if not value:
        return IntentDecision()
    # 1. A quoted cancellation phrase is never a command.
    if _has_quote(value):
        return IntentDecision(reason="quoted")
    # 2. The previous reply was ambiguous: classify the answer to the clarifying question.
    if context.ambiguous_pending:
        return _clarify_decision(value, context)
    # 3. Conditional sentences are not commands.
    if any(marker in value for marker in _CONDITIONAL_MARKERS):
        return IntentDecision(reason="conditional")
    # 4. Rhetorical stop requests are commands.
    if _rhetorical_stop(value):
        return IntentDecision(INTENT_STOP, reason="rhetorical_stop")

    forms = [_clause_forms(piece) for _, _, piece in _split_clauses(value)]
    whole = _clause_forms(value)
    candidates = forms + [whole]
    paused = bool(context.task_active and context.state == "paused")

    # 5. "Don't continue" keeps the task paused; with 了 it is a final stop.
    for item in [whole] + forms:
        if item["norm"] in _STAY_PAUSED or item["raw_norm"] in _STAY_PAUSED:
            if item["raw"].endswith("了") and not item["raw"].startswith(("先别", "暂时别")):
                return IntentDecision(INTENT_STOP,
                                      reason="whole_stop" if item is whole else "clause_stop")
            return IntentDecision(INTENT_PAUSE, reason="stay_paused")

    # 6. Locate an explicit stop (whole sentence first, then any clause).
    stop_item = None
    for item in [whole] + forms:
        if item["negated"] or not item["stripped"]:
            continue
        if _is_stop_clause(item):
            stop_item = item
            break

    # 7. Resume while paused: only exact resume clauses count, never together with a stop.
    if paused and stop_item is None:
        for item in candidates:
            if item["negated"] or not item["stripped"]:
                continue
            if item["norm"] in _RESUME_NORMALIZED or item["raw_norm"] in _RESUME_NORMALIZED:
                return IntentDecision(INTENT_RESUME, reason="resume")

    # 8. Questions about a cancellation phrase are feedback, not commands.
    if _is_cancel_word(value) and _is_question_feedback(value):
        return IntentDecision(reason="feedback_question")

    # 9. Explicit stop.
    if stop_item is not None:
        return IntentDecision(INTENT_STOP,
                              reason="whole_stop" if stop_item is whole else "clause_stop")

    # 10. Cancel one step (may include a continuation cue such as "继续切片").
    for item in forms:
        if item["negated"] or not item["stripped"]:
            continue
        decision = _match_cancel_step_clause(item, context)
        if decision is not None:
            return decision

    # 11. Pause (whole sentence or any clause).
    for item in candidates:
        if item["negated"] or not item["stripped"]:
            continue
        if item["norm"] in _PAUSE_NORMALIZED or item["raw_norm"] in _PAUSE_NORMALIZED:
            return IntentDecision(INTENT_PAUSE, reason="pause")

    # 12. Ambiguous single-word reply.
    def _is_ambiguous(item):
        return item["norm"] in _AMBIGUOUS_SINGLES or item["raw_norm"] in _AMBIGUOUS_SINGLES

    if any(_is_ambiguous(item) for item in candidates):
        compact = _raw_compact(value)
        if not paused and any(cue in compact for cue in _CONTINUATION_CUES):
            return _generic_skip_decision(context)
        effective = [item for item in forms if item["stripped"]]
        if _is_ambiguous(whole) or (effective and all(_is_ambiguous(item) for item in effective)):
            step = _locate_step(context)
            ask = ("是跳过" + step + "，还是整个任务都停下？") if step \
                else "是跳过当前这一步，还是整个任务都停下？"
            return IntentDecision(INTENT_AMBIGUOUS, step=step, ask=ask, reason="ambiguous")
    return IntentDecision()


def classify(text, context):
    """Classify one user message. Pure: depends only on text and context."""
    if not isinstance(context, IntentContext):
        context = IntentContext(bool(getattr(context, "task_active", False)))
    return _decision_kind(text, context)


def blank_view_request(text):
    """True when the message asks for an empty/blank view (negated requests excluded)."""
    value = str(text or "").strip()
    if not value:
        return False
    for clause in _SENTENCE_SPLIT.split(value):
        compact = _BLANK_VIEW_SPACES.sub("", clause.lower())
        if not compact:
            continue
        for term in _BLANK_VIEW_TERMS:
            start = 0
            while True:
                pos = compact.find(term, start)
                if pos < 0:
                    break
                prefix = compact[max(0, pos - 8):pos]
                if not any(neg in prefix for neg in _BLANK_VIEW_NEGATIONS):
                    return True
                start = pos + len(term)
    return False


def has_blank_view_intent(text):
    """Backward-compatible alias for blank_view_request."""
    return blank_view_request(text)


# Consent to "copy the current page" must name the copy or the page; a bare "好的" is not enough.
_CONSENT_TERMS = ("复制", "当前页", "已有页面", "用已有的", "占一格", "就这页", "用这页")
_CONSENT_NEG = re.compile(
    r"(?:不|别|不要|不用|不必|无需|不需要|不想|不是)(?:可以|同意|行|好|确认|复制|用|就用|需要|要)")


_AFFIRMATIVES = frozenset({
    "可以", "同意", "行", "好", "好的", "确认", "没问题", "嗯", "是的", "照你说的", "按你说的",
    "就用", "都可以", "这样也行", "听你的", "都行", "好嘞", "可以呀", "好呀", "嗯嗯",
})


def has_consent(text):
    """Consent to copy the current page: an explicit copy/page mention, or a pure affirmative reply."""
    value = str(text or "").strip()
    if not value:
        return False
    compact_all = _raw_compact(value)
    if _strip_particles(compact_all) in _AFFIRMATIVES:
        return True
    if _strip_particles(_strip_leading_fillers(compact_all)) in _AFFIRMATIVES:
        return True
    for _, _, piece in _split_clauses(value):
        compact = _BLANK_VIEW_SPACES.sub("", piece.lower())
        if not compact or _CONSENT_NEG.search(compact):
            continue
        if any(term in compact for term in _CONSENT_TERMS):
            return True
    return False


def looks_like_cancel_command(text):
    """Conservative idle safety net: a short, object-free cancel phrase must never start a task."""
    compact = _raw_compact(text)
    if not compact or len(compact) > 16:
        return False
    if not _IDLE_CANCEL_TOKEN.search(compact):
        return False
    return not any(word in compact for word in _IDLE_CANCEL_OBJECTS)


_SWITCH_TERMS = ("切过去", "切回", "切换", "切到", "切吧", "可以切", "打开那张", "打开它",
                  "显示那张", "看那张", "看原图", "回到原图")
_ANSWER_NEG = re.compile(
    r"不能|不可以|不行|不想|不要|不用|不必|无需|不需要|不是|并非|别|勿|没有|没法|不可|先不")
_PURE_NEGATIVES = frozenset({
    "不行", "不用", "不要", "算了", "别", "不", "先不", "不切", "先不切", "别切", "不用了", "不要了",
    "不必了", "不可以", "不能", "不想", "暂不", "暂时不", "先别", "先别切", "保持", "保持不变",
    "不切换", "别切换", "不要切换", "不用切换",
})


def _is_negated_clause(compact):
    return bool(_ANSWER_NEG.search(compact)) or bool(_CONSENT_NEG.search(compact))


def has_affirmative(text):
    """User agrees to a proposed view switch: a pure affirmative reply or an explicit, unnegated,
    non-question switch phrase. Questions ("为什么要切换？") and refusals ("不能切换") are never consent."""
    value = str(text or "").strip()
    if not value:
        return False
    compact_all = _raw_compact(value)
    if _is_question_feedback(value):
        return False
    if _strip_particles(compact_all) in _AFFIRMATIVES:
        return True
    if _strip_particles(_strip_leading_fillers(compact_all)) in _AFFIRMATIVES:
        return True
    for _, _, piece in _split_clauses(value):
        compact = _BLANK_VIEW_SPACES.sub("", piece.lower())
        if not compact or _is_negated_clause(compact) or _is_question_feedback(piece):
            continue
        if any(term in compact for term in _SWITCH_TERMS):
            return True
    return False


def is_negative_reply(text):
    """User refuses a proposed view switch ("先不切", "不能切换", "算了")."""
    value = str(text or "").strip()
    if not value:
        return False
    compact_all = _strip_particles(_strip_leading_fillers(_raw_compact(value)))
    if compact_all in _PURE_NEGATIVES:
        return True
    for _, _, piece in _split_clauses(value):
        compact = _BLANK_VIEW_SPACES.sub("", piece.lower())
        if compact and _is_negated_clause(compact):
            return True
    return False


_GUARD_RULES = (
    (("去噪", "降噪", "平滑", "滤波", "归一化", "背景扣除", "拟合"),
     "operate_control", "control", frozenset({"denoise"})),
    (("切片",), "create_result", "action", frozenset({"slice_xy", "slice_xz", "slice_yz"})),
    (("裁剪",), "operate_control", "control", frozenset({"crop", "erase"})),
    (("积分",), "run_selection_edc", None, None),
    (("积分",), "create_result", "action", frozenset({"slice_dos", "energy_dos"})),
    (("二阶导数", "二阶导"), "create_result", "action", frozenset({"second_derivative"})),
    (("导出",), "export_1d", None, None),
    (("导出",), "export_map", None, None),
    (("色阶", "对比度", "亮度", "伽马"), "operate_control", "control",
     frozenset({"black_level", "gamma", "white_level", "level_lock",
                "colormap", "colormap_low", "colormap_high"})),
    (("增强",), "operate_control", "control", frozenset({"enhancement"})),
    (("旋转",), "operate_control", "control", frozenset({"rotation"})),
    (("选区",), "operate_control", "control", frozenset({"selection", "remove_selection"})),
    (("路径", "折线"), "operate_control", "control", frozenset({"path_slice"})),
    (("复制页面",), "manage_view", "action", frozenset({"new"})),
)


def _arg_value(args, *keys):
    for key in keys:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
    return ""


def cancelled_step_for_tool(cancelled_steps, name, args):
    """Return the cancelled step label blocking this tool call, or '' when allowed."""
    if not cancelled_steps or not isinstance(name, str):
        return ""
    if isinstance(cancelled_steps, str):
        cancelled_steps = (cancelled_steps,)
    call = args if isinstance(args, dict) else {}
    tool_name = name.strip()
    for raw_step in cancelled_steps:
        step = str(raw_step or "").strip()
        if not step:
            continue
        text = _normalize_step_text(step)
        for keywords, rule_tool, field, values in _GUARD_RULES:
            if tool_name != rule_tool:
                continue
            if not any(_normalize_step_text(keyword) in text for keyword in keywords):
                continue
            if field is None:
                return step
            actual = _arg_value(call, "control_id", "control") if field == "control" \
                else _arg_value(call, field)
            if actual in (values or frozenset()):
                return step
    return ""
