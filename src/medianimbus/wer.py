"""Word error rate (plan S08 / Quality comparisons).

WER = (substitutions + deletions + insertions) / reference words, on words that are
lower-cased with punctuation removed. Used to measure caption quality against a
human-written reference transcript (experiment E05).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_WORD = re.compile(r"[a-z0-9']+")
_NUM = {"0": "zero", "1": "one", "2": "two", "3": "three", "4": "four", "5": "five", "6": "six", "7": "seven",
        "8": "eight", "9": "nine", "10": "ten"}


def normalize(text: str) -> list[str]:
    return [_NUM.get(w, w) for w in _WORD.findall(text.lower().replace("’", "'"))]


@dataclass(frozen=True)
class WerResult:
    substitutions: int
    deletions: int
    insertions: int
    reference_words: int

    @property
    def errors(self) -> int:
        return self.substitutions + self.deletions + self.insertions

    @property
    def wer(self) -> float:
        if self.reference_words == 0:
            return 0.0 if self.insertions == 0 else 1.0
        return self.errors / self.reference_words

    def to_dict(self) -> dict:
        return {"wer": round(self.wer, 4), "substitutions": self.substitutions, "deletions": self.deletions,
                "insertions": self.insertions, "reference_words": self.reference_words}


def word_error_rate(reference: str, hypothesis: str) -> WerResult:
    ref, hyp = normalize(reference), normalize(hypothesis)
    n, m = len(ref), len(hyp)
    # dp[i][j] = (cost, subs, dels, ins) aligning ref[:i] with hyp[:j]
    prev = [(j, 0, 0, j) for j in range(m + 1)]
    for i in range(1, n + 1):
        cur = [(i, 0, i, 0)]
        for j in range(1, m + 1):
            if ref[i - 1] == hyp[j - 1]:
                best = prev[j - 1]
            else:
                s, d, ins = prev[j - 1], prev[j], cur[j - 1]
                best = min(
                    (s[0] + 1, s[1] + 1, s[2], s[3]),
                    (d[0] + 1, d[1], d[2] + 1, d[3]),
                    (ins[0] + 1, ins[1], ins[2], ins[3] + 1),
                )
            cur.append(best)
        prev = cur
    _, s, d, ins = prev[m]
    return WerResult(s, d, ins, n)


def corpus_wer(pairs: list[tuple[str, str]]) -> dict:
    results = [word_error_rate(r, h) for r, h in pairs]
    errors = sum(r.errors for r in results)
    words = sum(r.reference_words for r in results)
    per_clip = sorted(r.wer for r in results)
    median = per_clip[len(per_clip) // 2] if per_clip else 0.0
    return {"clips": len(results), "corpus_wer": round(errors / words, 4) if words else 0.0,
            "median_clip_wer": round(median, 4), "per_clip": [r.to_dict() for r in results]}
