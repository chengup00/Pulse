"""Optional reference scoring. No account credentials go to lmfpd."""
import functools
import hashlib
import os
from pathlib import Path
import threading
import urllib.request

from subapi import Problem


PIN = "c8bf37e31ed0969fd53d214616954ab22fd6c92c"
FILES = {
    "shared_detector.bin": "a209ffa4f8b88620c884bbb3ae4494308b2a81d95996672f034413cb759ebf0f",
    "unified_bank.json": "866ae73584299f1a443399d70ca410a9c3590057a14ee642aa1625f0ae15ed89",
}
BANK = Path(os.getenv("PULSE_BANK", Path(__file__).resolve().parent / "bank"))
LOCK = threading.Lock()


class FingerprintUnavailable(Problem):
    """The optional local detector failed, independently of request attribution."""


def verify(path, expected):
    try:
        return (path.is_file() and path.stat().st_size < 24000000 and
                hashlib.sha256(path.read_bytes()).hexdigest() == expected)
    except OSError:
        raise FingerprintUnavailable("本机指纹库读取失败") from None


def prepare():
    BANK.mkdir(exist_ok=True, parents=True)
    for filename, digest in FILES.items():
        target = BANK / filename
        if verify(target, digest):
            continue
        src = f"https://raw.githubusercontent.com/Ikaleio/dubias/{PIN}/data/{filename}"
        with urllib.request.urlopen(src, timeout=55) as r:
            data = r.read(24000000)
        if hashlib.sha256(data).hexdigest() != digest:
            raise FingerprintUnavailable("参考库校验失败，拒绝安装")
        stage = target.with_suffix(".download")
        stage.write_bytes(data)
        stage.replace(target)


@functools.lru_cache(maxsize=1)
def load():
    if not all(verify(BANK / n, sig) for n, sig in FILES.items()):
        raise FingerprintUnavailable("本机指纹库缺失或校验失败，未发送请求")
    try:
        import lmfpd
        return lmfpd, lmfpd.load(source=str(BANK))
    except Exception:
        raise FingerprintUnavailable("指纹评分组件不可用，未发送请求") from None


def _challenges(sdk):
    # Validate the entire batch before spending any of the three reserved requests.
    try:
        batch = sdk.generate_challenges(3)
        if not isinstance(batch, (list, tuple)) or len(batch) != 3:
            raise ValueError
        tasks = [(batch[i]["prompt"], batch[i]["expected_count"]) for i in range(3)]
        if any(not isinstance(prompt, str) or not prompt.strip() or type(count) is not int or count < 1
               for prompt, count in tasks):
            raise ValueError
        return tasks
    except Exception:
        raise FingerprintUnavailable("指纹题目生成失败，未发送请求") from None


def identify(model, sample):
    with LOCK:
        lmfpd, detector = load()
        tasks = _challenges(lmfpd)
    # Every reply must map to the same upstream account.
    outputs = []
    target = None
    seen = set()
    for prompt, count in tasks:
        reply = sample(prompt, target)
        aid, rid = reply.get("aid"), reply.get("rid")
        if (type(aid) is not int or aid <= 0 or not isinstance(rid, str) or not rid or rid in seen
                or (target is not None and aid != target)):
            raise Problem("样本重复或归属不一致，本轮不评分")
        seen.add(rid)
        target = aid
        outputs.append({"text":reply["text"], "expected_count":count})
    try:
        with LOCK:
            score = detector.analyze(outputs, strict=True)
        return target, _report(model, detector, score)
    except Exception:
        raise FingerprintUnavailable("本机指纹评分失败，未产生排名") from None


def _report(model, detector, score):
    if score["decision"] != "scored":
        return "证据不足，未产生完整排名"
    probability = score.get("probability")
    confidence = f"{probability:.1%}" if probability is not None else "未校准"
    name = score.get("prediction_name") or score.get("prediction","")
    known = any(model.casefold() == str(r.get("model","")).casefold() for r in score.get("results",[]))
    prefix = "" if known else "请求名称未精确匹配参考库 · "
    return f"{prefix}最接近 {name} · 库内置信度 {confidence} · 参考库 {detector.built_at} · 仅供参考"


if __name__ == "__main__":
    prepare()
    print("Verified reference bank", PIN)
