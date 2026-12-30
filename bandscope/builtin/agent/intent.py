"""Pure, side-effect-free classification of user cancel/pause/clarify intent (no Qt/IO)."""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PurePosixPath

from . import task_commands as commands

INTENT_NONE = "none"
INTENT_STOP = "stop"
INTENT_PAUSE = "pause"
INTENT_RESUME = "resume"
INTENT_CANCEL_STEP = "cancel_step"
INTENT_AMBIGUOUS = "ambiguous"
INTENT_KINDS = (INTENT_NONE, INTENT_STOP, INTENT_PAUSE, INTENT_RESUME,
                INTENT_CANCEL_STEP, INTENT_AMBIGUOUS)

BLANK_VIEW_MESSAGE = (
    "BandScope 支持空白视图，网格按需扩容。可以直接新增 Level 1 空白视图槽（不进页面树），"
    "也可以复制当前页面/视图，或制作无数据来源的自定义交互页。"
)
BLANK_VIEW_NEXT_ACTION = (
    "用 manage_view 的 action=new_blank 新增空白视图槽，或用 action=duplicate 复制页面。"
    "用 create_result 新建自定义交互页时默认只登记，需要打开时传 open_view=true。"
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
    plan_steps: tuple = ()


@dataclass
class IntentDecision:
    kind: str = INTENT_NONE
    step: str = ""
    step_done: bool = False
    ask: str = ""
    reason: str = ""
    steps: tuple[str, ...] = ()
    done_steps: tuple[str, ...] = ()
    bindings: tuple = ()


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

# Quoted replacement text is data. It must not change the operation or name an
# unrelated work, even when it contains verbs such as “修改” or “不要改”.
_QUOTED = re.compile(r'[「『“‘"《]([^」』”’"》\n]{1,200})[」』”’"》]')
_PROJECT_OBJECT = re.compile(r"插件|工程|作品|小工具|readme|说明文件|源码|清单文件", re.I)
_PROJECT_CHANGE = re.compile(
    r"修改|改进|更新|完善|调整|修复|还原|编辑|修订|重写|新增|追加|添加|补充|补上|补写|补全|补齐|续写|"
    r"增补|补一|加一|添一|写一|写上|加上|加个|添上|放到|附上|换成|改成|改为|"
    r"试用|试一?下|另做|做.{0,20}版本|改下|改一|补下|加到"
)
_PROJECT_REFERENCE = re.compile(r"之前|上次|原来|正在用|已有|刚才|刚刚|那个|这个|现有")
_EXISTING_WORK = re.compile(
    r"(?:现有|已有|既有|原有|现成|已建|在用|已完成|上次做|此前做|之前做)"
    r"(?!的?(?:数据|样品|扫描|页面|代码|模板|结果|示例|算法))"
    r"[^，,。；！？\n]{0,60}?(?:工程|插件|作品|小工具)"
)


def declared_existing_work(text: str) -> bool:
    """A creation verb can refer to continuing an existing, named work."""
    plain = _QUOTED.sub("□", text)
    return bool(_EXISTING_WORK.search(plain)
                and not re.search(r"新建|另建|另做|全新|从零|(?:另|再)做一|新(?:的)?插件", plain))


_READ_ONLY = re.compile(
    r"(?<![非不])(?:只读(?:给我|一|[，。！,；\s]|$)|(?:只|仅)(?:给我|让我|想)?(?:看|查|读|展示|预览|说明)"
    r"(?!取?(?:原始?|实验)?数据))"
    r"|(?:不要|别|禁止|勿|无需|不用|不许|先不|不)(?:再|做任何|做)?(?:编辑|写入|修改|改动|改|动|更改)"
    r"(?:文件|代码|原文|工程|插件|任何(?:文件|东西|内容)?|内容)?(?:了|啊|哦)?(?=$|[，,。；！\s])"
)


def read_only_project_request(text: str) -> bool:
    """Use the last explicit direction. A limit on unrelated changes is local."""
    plain = _QUOTED.sub(" ", str(text or ""))
    readonly = False
    editing_docs = False
    for clause in _SENTENCE_SPLIT.split(plain):
        if _READ_ONLY.search(clause):
            if editing_docs and re.search(r"(?:改|动|改动|修改)(?:代码|源码|原文)$", clause.strip()):
                continue
            readonly = True
        elif _PROJECT_CHANGE.search(clause) and not re.search(r"(?:别|不|勿|禁止).{0,8}(?:改|写|添|增|加|补)", clause):
            readonly = False
            editing_docs = bool(re.search(r"readme|说明|文档|用法", clause, re.I))
    return readonly


def existing_project_request(text: str, *, bound: bool = False) -> bool:
    """Distinguish editing a work from invoking its feature or discussing it."""
    plain = _QUOTED.sub(" ", text)
    if re.search(r"^(?:请问|怎么|如何|怎样|如果|假如|举例|例如|解释|介绍)|这句话|什么意思|操作流程", plain):
        return False
    obj = _PROJECT_OBJECT.search(plain)
    if not obj and not (bound and _PROJECT_REFERENCE.search(plain)):
        if not (re.search(r"版本|现用|试用|自测", plain) and _QUOTED.search(text)):
            return False
    if read_only_project_request(text):
        return bool(re.search(r"readme|说明|源码|清单|文件|文档|用法|代码", plain, re.I))
    if declared_existing_work(text) and re.search(r"制作|开发|编写|继续做|接着做", plain):
        return True
    if not _PROJECT_CHANGE.search(plain):
        return False
    return bool(re.search(r"readme|说明|源码|清单|文件|文档|用法|代码|版本|工程|作品|修复|改进|试用", plain, re.I)
                or _PROJECT_REFERENCE.search(plain) or _QUOTED.search(text))


def project_name_in_request(text: str, names) -> str | None:
    """Only resolve an unambiguous direct reference. Leave descriptions for a picker."""
    # Limit the lookup to the target phrase, ahead of quoted text to append.
    target = re.split(r"追加|添加|新增|补上|添上|写上|[加补添写]一|增加|改成|改为|换成", text, maxsplit=1)[0]
    found = {name for name in names if name and name in target}
    found = {name for name in found if not any(name != other and name in other for other in found)}
    quoted = [m.group(1).strip() for m in _QUOTED.finditer(target)
              if not re.fullmatch(r"readme(?:\.md)?", m.group(1), re.I)]
    if len(quoted) == 1 and (not found or quoted[0] in found):
        return quoted[0]
    if len(found) == 1 and not quoted:
        return next(iter(found))
    if quoted or found:
        # Multiple incompatible names cannot silently inherit an old binding.
        return None
    return ""


_APPEND_DIRECTIVE = re.compile(
    r"(?:末尾|文末|最后|结尾|尾部)(?:处|请|再|只|多|另起一行|\s)*"
    r"(?:追加|补|添|写上|加|附上|增加|添加)(?:一行|一句|上)?\s*$"
)


def explicit_line_append(text: str, relative: str) -> str:
    """Only infer literal layout for an explicit end-of-document instruction."""
    document = PurePosixPath(relative)
    if document.suffix.lower() not in (".md", ".markdown", ".txt", ".rst", ".adoc") or len(text or "") > 1024:
        return ""
    text = str(text or "")
    plain = _QUOTED.sub("□", text)
    if re.search(r"空行|分隔|分段|另起一段|排版|格式|换行|举例|例如|比如|示例|(?:不要|别|不在|无需|不必|禁止)[^，,。；\n]*"
                 r"(?:末尾|文末|追加|写上|加一行)", plain):
        return ""
    quotes = []
    for match in _QUOTED.finditer(text):
        before, after = text[:match.start()], text[match.end():]
        if _APPEND_DIRECTIVE.search(before) or (
                re.search(r"(?:补|添|加|写|追加)上?一行\s*$", before)
                and re.match(r"[\s，,]*(?:加到|放到|写在|放在)最?(?:末尾|文末|最后|结尾)", after)):
            quotes.append(match)
    if len(quotes) != 1 or not quotes[0].group(1).strip():
        return ""
    before = text[:quotes[0].start()]
    target = re.escape(document.stem) + "(?:" + re.escape(document.suffix) + ")?"
    if not re.search(r"(?<![a-zA-Z0-9_.])" + target + r"(?![a-zA-Z0-9_.])", before, re.I):
        return ""
    return quotes[0].group(1)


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
    "取消当前任务", "停止当前任务", "终止当前任务", "结束当前任务",
    "停止这次任务", "终止这次任务", "结束这次任务",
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
    return _normalize_whole(text) in _RESUME_NORMALIZED or commands.control(text)[0] == INTENT_RESUME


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

    if not any(_is_ambiguous(item) for item in candidates):
        return IntentDecision()
    effective = [item for item in forms if item["stripped"]]
    if _is_ambiguous(whole) or (effective and all(_is_ambiguous(item) for item in effective)):
        step = _locate_step(context)
        ask = ("是跳过" + step + "，还是整个任务都停下？") if step else _GENERIC_STEP_ASK
        return IntentDecision(INTENT_AMBIGUOUS, step=step, ask=ask, reason="ambiguous")
    # 括号、空格和负号也会分词。混合句里的「算」可能带操作数，不能凭
    # 远处的「继续」推断跳步。「算了」等放弃用语仍保留原有的续做规则。
    if not paused and any(cue in whole["raw"] for cue in _CONTINUATION_CUES):
        if any(_is_ambiguous(item) and item["stripped"] != "算" for item in effective):
            return _generic_skip_decision(context)
        for item, following in zip(effective, effective[1:]):
            if item["stripped"] == "算" and following["stripped"].startswith(_CONTINUATION_CUES):
                return _generic_skip_decision(context)
    return IntentDecision()


def classify(text, context):
    """Classify one user message. Pure: depends only on text and context."""
    if not isinstance(context, IntentContext):
        context = IntentContext(bool(getattr(context, "task_active", False)))
    value = str(text or "").strip()
    kind, operand = commands.control(value)
    if kind == INTENT_RESUME:
        if context.state != "paused" and not context.ambiguous_pending:
            return IntentDecision()
        return IntentDecision(kind, reason="resume")
    if kind in (INTENT_PAUSE, INTENT_STOP):
        return IntentDecision(kind, reason="whole_" + kind)
    if kind == INTENT_CANCEL_STEP:
        parts = [part.strip() for part in re.split(r"\s+(?:and|und)\s+|[,;]", operand)]
        return _bound_decision(parts, context, value)
    # Keep punctuation in filenames, which the legacy Chinese command tokenizer treats
    # as clause boundaries. Only bind operands of explicit, unquoted skip instructions.
    if not _has_quote(value) and not _is_question_feedback(value) and not any(
            marker in value for marker in _CONDITIONAL_MARKERS):
        skip = re.fullmatch(r"(?:请)?(?:仅|只)?(?:取消|跳过|略过)\s*(.+?)[。！!]*", value)
        if skip and skip[1] in ("这一步", "这步", "当前这一步") and len(context.pending_steps) > 1:
            return _bound_decision([""], context, value)
        if skip and (commands.action_for(skip[1]) or re.match(r"步骤\s*\w", skip[1])):
            target = re.split(r"[，,；;]|(?:继续|接着|然后)", skip[1], maxsplit=1)[0]
            return _bound_decision(_STEP_SPLIT.split(target), context, value)
    decision = _decision_kind(text, context)
    if decision.kind == INTENT_CANCEL_STEP:
        return _bound_decision(decision.steps or (decision.step,), context, value, original=decision)
    return decision


def _bound_decision(parts, context, value, *, original=None):
    available = tuple(step for step in context.plan_steps if isinstance(step, dict))
    if not available:
        available = tuple({"text": title} for title in context.pending_steps)
    bindings, done = [], []
    for part in parts:
        matches = commands.resolve(part, available)
        if len(matches) > 1:
            return _ask_step(matches, value)
        step = matches[0] if matches else {}
        label = str(step.get("text") or step.get("title") or part or "").strip()
        if not step and not label:
            if original:
                return original
            return _ask_step(available, value)
        if not step and not commands.action_for(label) and not original:
            return _ask_step(available, value)
        if ((original and part in original.done_steps)
                or (not matches and commands.resolve(part, ({"text": t} for t in context.done_steps)))):
            done.append(label)
        record = commands.binding(label, step_id=step.get("id", ""))
        if record["action"] == "export" and commands.action_for(part) == "export":
            requested = commands.binding(part)
            # "Skip export" applies even if the model renames the file. A filename
            # or explicit step ID, in contrast, limits the cancellation to that output.
            if not any(requested.get(k) for k in ("filename", "fmt", "page_id")):
                record = commands.binding(label, step_id=step.get("id", ""), target={})
        if record not in bindings:
            bindings.append(record)
    labels = tuple(b["label"] for b in bindings)
    return IntentDecision(INTENT_CANCEL_STEP, step=labels[0], steps=labels, done_steps=tuple(done),
                          step_done=len(done) == len(labels), reason="cancel_step", bindings=tuple(bindings))


def _ask_step(steps, value):
    from .language import reply_language
    question = {"zh": "要跳过哪个步骤？请指定步骤编号或文件名。",
                "en": "Which step should I skip? Specify its ID or filename.",
                "de": "Welchen Schritt soll ich überspringen? Bitte ID oder Dateinamen angeben."}
    labels = [str(s.get("id") or "") + " " + str(s.get("text") or "")[:80] for s in steps[:8]]
    return IntentDecision(INTENT_AMBIGUOUS, ask=question[reply_language(value)] + " " + ", ".join(labels),
                          reason="multiple_targets")


def blank_view_request(text):
    """True when the message asks for an empty/blank view (negated requests excluded)."""
    value = str(text or "").strip()
    if not value:
        return False
    if re.search(r"\b(?:don['’]t|do not|no|not|nicht|kein\w*)\b", value, re.I):
        return False
    if re.search(r"\bleere[snr]?\s+(?:ansicht|seite|fenster)\b", value, re.I):
        return True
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
    if not value or _QUOTED.search(value) or is_negative_reply(value) or "?" in value or "？" in value:
        return False
    if commands.phrase(value) in commands.AFFIRMATIVE | {
            "copy this page", "copy the current page", "aktuelle seite kopieren", "kopiere diese seite"}:
        return True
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
    if commands.control(text)[0] in (INTENT_STOP, INTENT_PAUSE):
        return True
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
    if not value or is_negative_reply(value) or _QUOTED.search(value) or "?" in value or "？" in value:
        return False
    if commands.phrase(value) in commands.AFFIRMATIVE | {
            "switch", "switch views", "switch to it", "open it", "wechseln", "ansicht wechseln", "öffnen"}:
        return True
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
    if commands.phrase(value) in commands.NEGATIVE:
        return True
    compact_all = _strip_particles(_strip_leading_fillers(_raw_compact(value)))
    if compact_all in _PURE_NEGATIVES:
        return True
    for _, _, piece in _split_clauses(value):
        compact = _BLANK_VIEW_SPACES.sub("", piece.lower())
        if compact and _is_negated_clause(compact):
            return True
    return False


_CONTROL_ACTIONS = {
    "denoise": {"denoise"}, "crop": {"crop", "erase"}, "rotate": {"rotation"},
    "levels": {"black_level", "gamma", "white_level", "level_lock", "colormap", "colormap_low", "colormap_high"},
    "enhance": {"enhancement"}, "select": {"selection", "remove_selection"}, "path": {"path_slice"},
}
_RESULT_ACTIONS = {
    "slice": {"slice_xy", "slice_xz", "slice_yz"}, "integrate": {"slice_dos", "energy_dos"},
    "derivative": {"second_derivative"},
}


def _arg_value(args, *keys):
    for key in keys:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
    return ""


def cancelled_step_for_tool(cancelled_steps, name, args, *, is_export=False):
    """Return the cancelled step label blocking this tool call, or '' when allowed."""
    if not cancelled_steps or not isinstance(name, str):
        return ""
    if isinstance(cancelled_steps, str):
        cancelled_steps = (cancelled_steps,)
    call = args if isinstance(args, dict) else {}
    tool_name = name.strip()
    if tool_name == "run_plugin_action":
        tool_name = _arg_value(call, "tool_id")
    if is_export or tool_name in ("export_map", "export_1d", "builtin.export:export_page"):
        action = "export"
    elif tool_name == "run_selection_edc":
        action = "integrate"
    elif tool_name == "manage_view" and _arg_value(call, "action") in ("new", "duplicate"):
        action = "duplicate"
    elif tool_name == "operate_control":
        control = _arg_value(call, "control_id", "control")
        action = next((key for key, values in _CONTROL_ACTIONS.items() if control in values), "")
    elif tool_name == "create_result":
        result = _arg_value(call, "action")
        action = next((key for key, values in _RESULT_ACTIONS.items() if result in values), "")
    else:
        return ""
    if not action:
        return ""
    for raw_step in cancelled_steps:
        record = raw_step if isinstance(raw_step, dict) else commands.binding(str(raw_step or ""))
        if record.get("action") == action and commands.matches_target(record, call):
            return str(record.get("label") or action)
    return ""
