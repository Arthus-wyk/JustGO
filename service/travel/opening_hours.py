"""只把能完整读懂的高德营业描述用于排程。"""

import re
from unicodedata import normalize


_WEEKDAY = "一二三四五六日"
_DAY = r"(?:周|星期)([一二三四五六日天])"
_CLOCK = r"(?:[01]?\d|2[0-3]):[0-5]\d|24:00"
_RANGE = rf"({_CLOCK})\s*[-—–~至到]\s*({_CLOCK})"
_LAST = rf"(?:({_CLOCK})\s*(?:停止入园|停止入场|停止检票|停止售票|最晚入园)|(?:最晚入园|最晚入场|停止入园|停止入场|停止检票|停止售票)\s*:?\s*({_CLOCK}))"


def _minutes(clock):
    hour, minute = map(int, clock.split(":"))
    return hour * 60 + minute


def _rules(text):
    """返回 (适用星期, 时段, 最晚入场)；遇到无法确定的描述时整段保留为提示。"""
    text = normalize("NFKC", text).strip()
    rules = []
    previous_days = None
    for clause in re.split(r"[;\n]+|,\s*(?=(?:每[日天]|周|星期))", text):
        if not clause.strip():
            continue
        clause = clause.strip()
        days = None
        prefix = re.match(rf"^{_DAY}(?:\s*[-—–~至到]\s*{_DAY}|(?:[、,]\s*{_DAY})*)", clause)
        if prefix:
            names = re.findall(_DAY, prefix[0])
            indices = [_WEEKDAY.index(name.replace("天", "日")) for name in names]
            if prefix[2]:
                first, last = indices
                days = {(first + i) % 7 for i in range((last - first) % 7 + 1)}
            else:
                days = set(indices)
            clause = clause[prefix.end():].lstrip(" :")
        else:
            # 同一星期条目后的纯时间段延续之前的日期范围，例如「周二 9:00-11:00；13:00-17:00」。
            if re.match(_RANGE, clause):
                days = previous_days
            clause = re.sub(r"^(每日|每天|周一至周日)\s*:?\s*", "", clause)
        previous_days = days
        clause = re.sub(r"^营业时间\s*:?\s*", "", clause).strip()
        if clause in {"闭馆", "闭园", "休息", "不开放", "不营业"}:
            rules.append((days, [], None))
            continue
        if clause in {"全天开放", "全天营业", "24小时开放", "24小时营业", "24小时"}:
            rules.append((days, [(0, 1440)], None))
            continue
        last = None
        cutoff = re.search(rf"\s*[,、(]?\s*{_LAST}\s*\)?$", clause)
        if cutoff:
            last = _minutes(cutoff[1] or cutoff[2])
            clause = clause[:cutoff.start()].strip()
        spans = []
        for part in re.split(r"[,、]", clause):
            match = re.fullmatch(_RANGE, part.strip())
            if not match:
                return []
            begin, end = map(_minutes, match.groups())
            if begin >= end:
                return []
            spans.append((begin, end))
        rules.append((days, spans, last))
    return rules


def opening_rule(place, visit_date):
    place = place or {}
    weekly = place.get("opentime_week")
    text = weekly or place.get("opentime_today")
    if not isinstance(text, str) or not text.strip():
        return None
    rules = _rules(text)
    for days, spans, last in rules:
        if days is not None and visit_date.weekday() in days and not spans:
            return []
    specific = [(spans, last) for days, spans, last in rules if days is not None and visit_date.weekday() in days]
    applicable = specific or [(spans, last) for days, spans, last in rules if days is None]
    if not applicable:
        return None
    return [(begin, end, cutoff) for spans, cutoff in applicable for begin, end in spans]


def visit_start(place, visit_date, earliest, duration):
    """在营业时段内找最早可开始的时刻，闭馆或无法完整游览时返回 None。"""
    rule = opening_rule(place, visit_date)
    if rule is None:
        return earliest
    starts = [max(begin, earliest) for begin, end, cutoff in rule
              if max(begin, earliest) + duration <= end and (cutoff is None or max(begin, earliest) <= cutoff)]
    return min(starts, default=None)
