"""Run the bundled CPU model locally for classification and open-ended dialogue."""
import os
import re
import subprocess
import sys
import threading
from functools import lru_cache
from pathlib import Path

SCENARIOS = {
    "A": ("동반 급락", -.05, -.04),
    "B": ("동반 반등", .05, .04),
    "C": ("기술주 단독 하락", -.05, 0.0),
    "D": ("두 지수 반대 방향", -.03, .02),
}
MODEL = "qwen2.5-1.5b-instruct-q4_k_m.gguf"
MODEL_LABEL = "Qwen2.5-1.5B-Instruct · Q4_K_M"
LABELS = {"동반하락":"A", "동반상승":"B", "나스닥만하락":"C", "나스닥하락에스앤피상승":"D", "무관":"X"}
_slot = threading.BoundedSemaphore(1)
_news_slot = threading.BoundedSemaphore(1)


def runtime_dir():
    if os.getenv("PINEGUARD_AI_DIR"):
        return Path(os.environ["PINEGUARD_AI_DIR"])
    if getattr(sys, "frozen", False):
        base=Path(sys.executable).resolve().parent
        locations=(base/"models/PineGuard-AI",base/"PineGuard-AI")
    else:
        base=Path(__file__).resolve().parent
        locations=(base/"portable/PineGuard-AI",base.parent/"models/PineGuard-AI")
    return next((folder for folder in locations if (folder/MODEL).is_file()),locations[0])


def available():
    folder = runtime_dir()
    return (folder / "llama-completion.exe").is_file() and (folder / MODEL).is_file()


def bundle_files(folder):
    required = [MODEL, "llama-completion.exe", "llama-completion-impl.dll", "llama-common.dll",
                "llama.dll", "libomp.dll", "mtmd.dll", "LICENSE-llama.cpp.txt", "LICENSE-Qwen.txt", "LICENSE-LLVM-OpenMP"]
    return [folder / n for n in required] + sorted(folder.glob("ggml*.dll"))


@lru_cache(maxsize=64)
def interpret(question):
    if not available():
        raise RuntimeError("Qwen 로컬 모델을 찾을 수 없습니다. PineGuard-AI 폴더를 확인하세요.")
    if not 1 <= len(question.strip()) <= 240 or any(ord(c) < 32 for c in question):
        raise ValueError("시장 상황을 한 줄로 입력하세요.")
    if re.search(r"\d\s*(?:[.,]\d+\s*)?(?:%|퍼센트|프로|bp)", question, re.I):
        raise ValueError("이 해석기는 정해진 네 가지 충격을 비교합니다. 숫자를 지정한 질문은 직접 충격률을 입력하세요.")
    prompt = ("<|im_start|>system\n한국어 시장 상황을 하나로 분류하세요. "
              "미국 시장 전체가 폭락하거나 두 지수가 약세면 동반하락. 모두 반등하면 동반상승. "
              "기술주나 나스닥만 내리고 S&P가 보합이면 나스닥만하락. "
              "나스닥은 내리고 S&P는 오르면 나스닥하락에스앤피상승. "
              "해당하는 조건이 없으면 무관. 답은 분류명 하나.<|im_end|>\n")
    prompt += "<|im_start|>user\n" + question.replace("<|", "").replace("|>", "") + "<|im_end|>\n<|im_start|>assistant\n"
    code = LABELS[classify(prompt, tuple(LABELS))]
    if code in ("C","D") and not re.search("나스닥|기술주|빅테크|MNQ|NASDAQ",question,re.I):
        return "X"
    if code == "D" and re.search("보합|제자리|변동 없|그대로",question):
        return "X"
    return code


def classify(prompt, labels):
    grammar = "root ::= " + " | ".join(f'"{v}"' for v in labels)
    label = complete(prompt, ["--grammar", grammar], 96, 1024)
    if label not in labels:
        raise RuntimeError("로컬 LLM의 해석 결과를 읽지 못했습니다.")
    return label


def complete(prompt, options=(), tokens=300, context=8192, *, background=False, wait_seconds=0):
    folder = runtime_dir()
    slot = _news_slot if background else _slot
    if not slot.acquire(timeout=wait_seconds):
        raise RuntimeError("로컬 모델이 다른 질문을 해석하고 있습니다.")
    try:
        run = subprocess.run(
            [str(folder / "llama-completion.exe"), "-m", str(folder / MODEL),
             "-p", prompt, *options, "--temp", "0", "-n", str(tokens),
             "-c", str(context), "-t", "2" if background else "4", "--no-conversation", "--no-display-prompt",
             "--no-warmup", "--simple-io"],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=90, cwd=folder,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) | (getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0) if background else 0),
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError("로컬 LLM 실행에 실패했습니다.") from error
    finally:
        slot.release()
    output = run.stdout.decode("utf-8", errors="replace")
    answer = output.split("<|im_end|>", 1)[0].replace("[end of text]", "").strip()
    if run.returncode or not answer:
        raise RuntimeError("로컬 LLM의 해석 결과를 읽지 못했습니다.")
    return answer
