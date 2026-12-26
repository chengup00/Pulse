"""Generate self-contained quality probes and verify answers locally."""
from collections import Counter
from itertools import product
import json
import random


VERSION = "v2"
DIMENSIONS = (("多步逻辑", 25), ("代码推理", 25), ("数学推理", 20),
              ("指令遵循", 15), ("数据处理", 15))
_LEGACY = (("计算", 25), ("逻辑排序", 25), ("代码推理", 25), ("信息提取", 25))
_LETTERS = "ABCDEFGHJKLMNPQRSTUVWXYZ"


def _logic(rng, deep):
    names = rng.sample(_LETTERS, 7 if deep else 5)
    if rng.randrange(2):
        # Each statement is true for exactly the boxes in that set. Only ask
        # about a truth count that identifies a unique box.
        groups = ["".join(rng.sample(names, 3 if deep else 2)) for _ in names]
        counts = Counter("".join(groups))
        unique = [n for n in names if counts[n] and sum(counts[m] == counts[n] for m in names) == 1]
        if unique:
            target = rng.choice(unique)
            return (f"球藏在 {''.join(names)} 中的一个盒子里。每组字母表示一句话“球在该组某个盒子里”。"
                    f"以下各句恰有 {counts[target]} 句为真：{', '.join(groups)}。求藏球的盒子字母。", target)

    # Adjacent comparisons determine a unique total order even after shuffling.
    edges = list(zip(names, names[1:]))
    if deep:
        edges += [(names[0], names[3]), (names[2], names[-1])]
    rng.shuffle(edges)
    rules = [f"{x}<{y}" if rng.randrange(2) else f"{y}>{x}" for x, y in edges]
    return (f"各字母代表互不相同的数，已知 {', '.join(rules)}。"
            "将所有字母按其数值从小到大拼成无分隔符的字符串。", "".join(names))


def _code(rng, deep):
    values = rng.sample(range(1, 10), 7 if deep else 5)
    if rng.randrange(2):
        total = rng.randint(1, 8)
        condition = "(s+x)%3" if deep else "x%2"
        code = (f"s = {total}\nfor x in {values}:\n"
                f"    s = (s*2+x)%37 if {condition} else s-x\nprint(s)")
        for x in values:
            test = (total + x) % 3 if deep else x % 2
            total = (total*2 + x) % 37 if test else total - x
    else:
        start = rng.randint(1, 8)
        result = "sum(i*x for i,x in enumerate(a,1))" if deep else "sum(a)"
        code = (f"a = [{start}]\nfor x in {values}:\n"
                "    if a[-1] < x:\n        x -= a.pop()\n"
                f"    a.append(x)\nprint({result})")
        stack = [start]
        for x in values:
            if x > stack[-1]:
                x -= stack.pop()
            stack.append(x)
        total = sum(i*x for i, x in enumerate(stack, 1)) if deep else sum(stack)
    return f"以下 Python 3 代码打印的整数是多少？\n{code}", total


def _math(rng, deep):
    if rng.randrange(2):
        people = 4 if deep else 3
        lower = rng.randint(1, 3)
        upper = lower + rng.randint(4, 8)
        candies = rng.randint(lower*people + upper-lower, upper*people - (upper-lower))
        answer = sum(sum(shares) == candies
                     for shares in product(range(lower, upper+1), repeat=people))
        return (f"{candies} 颗相同的糖全部分给 {people} 个不同的人，每人最少 {lower} 颗，"
                f"最多 {upper} 颗。问整数分法有几种？", answer)
    low = rng.randint(10, 59)
    high = low + rng.randint(60, 155)
    factors = rng.sample(range(2, 10), 3 if deep else 2)
    answer = sum(sum(n % f == 0 for f in factors) == 1 for n in range(low, high+1))
    return (f"闭区间 [{low},{high}] 内，能被 {factors} 中恰好一个数整除的整数有几个？", answer)


def _instructions(rng, deep):
    size = 8 if deep else 6
    sep = rng.choice(["-", "/", "+"])
    if rng.randrange(2):
        digits = rng.sample(range(1, 10), size)
        labels = [f"{letter}{n}" for letter, n in zip(rng.sample(_LETTERS, size), digits)]
        parity = rng.randrange(2)
        letters = [s[0].lower() for s, n in zip(labels, digits) if n % 2 == parity]
        order = "逆序" if deep else "原序"
        return (f"从 {' '.join(labels)} 中仅保留数字为{'奇' if parity else '偶'}数的项，"
                f"只取其字母转小写，按{order}用 {sep} 连接，不加空格。",
                sep.join(reversed(letters) if deep else letters))
    words = ["".join(rng.sample(_LETTERS.lower(), 3)) for _ in range(size)]
    order = "先按字典序升序排列，" if deep else "保持原序，"
    letters = [w[0].upper() if i % 2 else w[-1]
               for i, w in enumerate(sorted(words) if deep else words, 1)]
    return (f"对 {' '.join(words)} {order}从 1 编号。奇数位取首字母转大写，"
            f"偶数位取末字母保持小写。按编号升序用 {sep} 连接，不加空格。", sep.join(letters))


def _data(rng, deep):
    ids = rng.sample(range(11, 100), 6 if deep else 4)
    keys = ids + rng.sample(ids, 5 if deep else 2)
    rng.shuffle(keys)
    rows = [[k, rng.randint(-9 if deep else 1, 12)] for k in keys]
    aggregate = rng.randrange(2)
    scores = {}
    for k, value in rows:
        scores[k] = scores.get(k, 0) + value if aggregate else value
    rule = "求分数之和" if aggregate else "只取最后一条分数"
    result = sorted(ids, key=lambda k: (-scores[k], k))
    return (f"记录 [编号,分数] 为 {rows}。相同编号{rule}，按最终分数降序，"
            "同分按编号升序，返回所有去重后的编号数组。", result)


def challenge(deep=False):
    rng = random.SystemRandom()
    questions = [make(rng, deep) for make in (_logic, _code, _math, _instructions, _data)]
    prompt = ("独立完成五题。只输出 JSON 对象，键为 a,b,c,d,e。a、d 为字符串，b、c 为整数，"
              "e 为整数数组。不要解释或使用 Markdown。\n")
    prompt += "\n".join(f"{k}. {q}" for k, (q, _) in zip("abcde", questions))
    return prompt, [answer for _, answer in questions]


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate answer key")
    return obj


def grade(text, rubric):
    """Only structurally valid answers can contribute to a low-score streak."""
    dimensions = _LEGACY if len(rubric) == 4 else DIMENSIONS
    keys = "abcde"[:len(dimensions)]
    try:
        obj = json.loads(text, object_pairs_hook=_unique_object)
    except (ValueError, TypeError, RecursionError):
        return None, "未按约定返回 JSON，需人工复核"
    if len(rubric) != len(keys) or not isinstance(obj, dict) or set(obj) != set(keys):
        return None, "结果结构不完整，需人工复核"
    score, missed = 100, []
    for key, expected, (name, weight) in zip(keys, rubric, dimensions):
        answer = obj[key]
        if type(answer) is not type(expected) or (
                isinstance(answer, list) and any(type(v) is not int for v in answer)):
            return None, "结果类型不符，需人工复核"
        if answer != expected:
            score -= weight
            missed.append(name)
    if missed:
        return score, "未通过 " + "、".join(missed)
    return score, "五项全部通过" if len(keys) == 5 else "四项全部通过"
