"""Offline regression checks for Pulse's versioned question bank."""
import json
from math import comb
import random
import re
import unittest
from unittest.mock import patch

import quality


class QualityTests(unittest.TestCase):
    def test_weighted_dimensions(self):
        expected = ["ABC", 4, 47, "a+b", [19, 12]]
        wrong = ["CBA", 5, 48, "ab", [12, 19]]
        for mask in range(32):
            response = {}
            missed = []
            score = 100
            for i, (key, weight) in enumerate(zip("abcde", (25, 25, 20, 15, 15))):
                if mask & (1 << i):
                    response[key] = wrong[i]
                    score -= weight
                    missed.append(quality.DIMENSIONS[i][0])
                else:
                    response[key] = expected[i]
            actual, detail = quality.grade(json.dumps(response), expected)
            self.assertEqual(actual, score)
            for name in missed:
                self.assertIn(name, detail)

    def test_bad_structure_and_ambiguous_values_are_not_low_scores(self):
        rubric = ["Y", 1, 7, "a/b", [1, 2]]
        valid = '{"b":1,"c":7,"d":"a/b","a":"Y","e":[1,2]}'
        self.assertEqual(quality.grade(valid, rubric)[0], 100)
        for malformed in (None, "", "{}", "[]", "null", valid+"x", valid[:-1], "x"+valid,
                          '{"a":"N",'+valid[1:], '{"f":0,'+valid[1:], valid.replace('"b":1,', ''),
                          valid.replace("[1,2]", "[true,2]"), valid.replace("[1,2]", "null"),
                          valid.replace('"b":1', '"b":true'), valid.replace('"c":7', '"c":"7"'),
                          valid.replace('"b":1', '"b":NaN'), valid.replace('"a":"Y"', '"a":1')):
            with self.subTest(answer=malformed):
                self.assertIsNone(quality.grade(malformed, rubric)[0])

    def test_old_rubric(self):
        self.assertEqual(quality.grade('{"a":1,"b":[],"c":"x","d":1}', [1, [2], "y", 3])[0], 25)

    def test_both_tiers_generate_varied_verifiable_prompts(self):
        for deep in (False, True):
            families = [set() for _ in range(5)]
            with patch("quality.random.SystemRandom", return_value=random.Random(101)):
                for _ in range(50):
                    prompt, answers = quality.challenge(deep)
                    self.assertEqual(len(answers), 5)
                    self.assertLess(len(prompt), 800)
                    self.assertEqual(quality.grade(json.dumps(dict(zip("abcde", answers))), answers)[0], 100)
                    _, a, b, c, d, e = re.split(r"\n[a-e]\. ", prompt)
                    for i, flag in enumerate(("盒子" in a, "print(s)" in b, "颗" in c,
                                              "转小写" in d, "求分数之和" in e)):
                        families[i].add(flag)
                    self.check_logic(a, answers[0])
                    self.check_code(b, answers[1], deep)
                    self.check_math(c, answers[2])
                    self.check_instructions(d, answers[3], deep)
                    rows = json.loads(e[e.index("[["):e.index("]]")+2])
                    ids = {k for k, _ in rows}
                    scores = {}
                    for key in ids:
                        values = [v for k, v in rows if k == key]
                        scores[key] = sum(values) if "求分数之和" in e else values[-1]
                    self.assertEqual(answers[4], sorted(sorted(ids), key=scores.get, reverse=True))
            self.assertEqual(families, [{False, True}]*5)

    def check_logic(self, question, answer):
        if "盒子" in question:
            names, *claims = re.findall(r"[A-Z]+", question)
            true_count = int(re.search(r"\d+", question)[0])
            self.assertEqual([s for s in names if sum(s in c for c in claims) == true_count], [answer])
        else:
            edges = {(x, y) if op == "<" else (y, x)
                     for x, op, y in re.findall(r"([A-Z])([<>])([A-Z])", question)}
            self.assertTrue(set(zip(answer, answer[1:])).issubset(edges))
            self.assertTrue(all(answer.index(x) < answer.index(y) for x, y in edges))

    def check_code(self, question, answer, deep):
        start, *items = map(int, re.findall(r"\d+", question.split("？")[1].split(":")[0]))
        self.assertEqual(len(items), 7 if deep else 5)
        if "print(s)" in question:
            self.assertIn("(s+x)%3" if deep else "x%2", question)
            x = start
            for value in items:
                subtract = (x+value) % 3 == 0 if deep else value % 2 == 0
                x = x-value if subtract else (2*x + value) % 37
            self.assertEqual(answer, x)
        else:
            self.assertIn("enumerate(a,1)" if deep else "print(sum(a))", question)
            stack = [start]
            for value in items:
                if value <= stack[-1]:
                    stack.append(value)
                else:
                    stack[-1] = value-stack[-1]
            self.assertEqual(answer, sum((i+1 if deep else 1)*v for i, v in enumerate(stack)))

    def check_instructions(self, question, answer, deep):
        sep = re.search(r"用 (.) 连接", question)[1]
        if "转小写" in question:
            words = re.findall(r"[A-Z][0-9]", question)
            matches = "13579" if "奇" in question else "2468"
            letters = [w[0].lower() for w in words if w[1] in matches]
            if deep:
                letters.reverse()
        else:
            words = re.findall(r"[a-z]{3}", question)
            if deep:
                words.sort()
            letters = [v for x, y in zip(words[::2], words[1::2]) for v in (x[0].upper(), y[-1])]
        self.assertEqual(answer, sep.join(letters))

    def check_math(self, question, answer):
        values = list(map(int, re.findall(r"\d+", question)))
        if "颗" in question:
            total, people, low, high = values
            remaining = total - people*low
            cap = high - low + 1
            # Independent inclusion-exclusion check of the enumerated answer.
            self.assertEqual(answer, sum((-1)**i * comb(people, i) * comb(remaining-i*cap+people-1, people-1)
                                         for i in range(remaining//cap+1)))
        else:
            low, high, *divisors = values
            multiples = [n for d in divisors for n in range(low, high+1) if n % d == 0]
            self.assertEqual(answer, sum(multiples.count(n) == 1 for n in multiples))


if __name__ == "__main__":
    unittest.main()
