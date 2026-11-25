"""Run a local Ollama model on the FinBalance baseline packets.

与网页基线（examples/finbalance_baseline/README.md）保持同题面、同百分制：
题面直接读 questions/A.txt、questions/B.txt，不加 system prompt、不做 JSON 强制，
原始回答原样落盘，评分交给 score.py。

用法（在项目根目录）：

    .\\.venv\\Scripts\\python.exe examples\\finbalance_baseline\\run_local_ollama.py ^
        --model qwen2.5:7b --out examples/finbalance_baseline/answers_local_qwen25

    $env:PYTHONPATH='../finbalance'
    .\\.venv\\Scripts\\python.exe examples\\finbalance_baseline\\score.py ^
        ..\\finbalance\\data\\coverage\\records.jsonl ^
        --answers examples/finbalance_baseline/answers_local_qwen25
"""

from __future__ import annotations

import argparse
import json
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

OLLAMA_DEFAULT = "http://127.0.0.1:11434"
BASE = Path(__file__).resolve().parent


def ollama_chat(
    *,
    host: str,
    model: str,
    prompt: str,
    num_ctx: int,
    num_predict: int,
    temperature: float,
    timeout: int,
) -> tuple[dict[str, Any], float]:
    """单轮补全，返回 (Ollama 原始响应, 墙钟耗时秒)。"""
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
        "options": {
            "temperature": temperature,
            "num_ctx": num_ctx,
            "num_predict": num_predict,
        },
    }
    request = urllib.request.Request(
        f"{host.rstrip('/')}/api/chat",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    started = time.perf_counter()
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = json.loads(response.read().decode("utf-8", errors="replace"))
    return body, time.perf_counter() - started


def model_metadata(host: str, model: str) -> dict[str, Any]:
    try:
        with urllib.request.urlopen(f"{host.rstrip('/')}/api/tags", timeout=15) as response:
            tags = json.loads(response.read().decode("utf-8", errors="replace"))
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
        return {"error": f"无法读取 Ollama 模型信息：{exc}"}
    for entry in tags.get("models", []):
        if entry.get("name") == model or entry.get("model") == model:
            return {
                "name": entry.get("name"),
                "digest": entry.get("digest"),
                "size": entry.get("size"),
                "details": entry.get("details", {}),
            }
    return {"error": f"本地没有模型 {model}"}


def main() -> int:
    parser = argparse.ArgumentParser(description="本地 Ollama 模型跑 FinBalance 基线题面")
    parser.add_argument("--model", default="qwen2.5:7b")
    parser.add_argument("--host", default=OLLAMA_DEFAULT)
    parser.add_argument("--packets", nargs="+", default=["A", "B"])
    parser.add_argument("--questions", type=Path, default=BASE / "questions")
    parser.add_argument("--out", type=Path, default=BASE / "answers_local")
    parser.add_argument("--num-ctx", type=int, default=20480)
    parser.add_argument("--num-predict", type=int, default=4096)
    parser.add_argument("--temperature", type=float, default=0.0)
    parser.add_argument("--timeout", type=int, default=1800)
    options = parser.parse_args()

    options.out.mkdir(parents=True, exist_ok=True)
    meta: dict[str, Any] = {
        "model": options.model,
        "model_info": model_metadata(options.host, options.model),
        "decode": {
            "num_ctx": options.num_ctx,
            "num_predict": options.num_predict,
            "temperature": options.temperature,
            "stream": False,
        },
        "host": options.host,
        "packets": {},
    }

    for packet in options.packets:
        question_path = options.questions / f"{packet}.txt"
        prompt = question_path.read_text(encoding="utf-8")
        print(f"[{packet}] 题面 {len(prompt)} 字符，开始推理…", flush=True)
        try:
            response, elapsed = ollama_chat(
                host=options.host,
                model=options.model,
                prompt=prompt,
                num_ctx=options.num_ctx,
                num_predict=options.num_predict,
                temperature=options.temperature,
                timeout=options.timeout,
            )
        except (urllib.error.URLError, OSError) as exc:
            print(f"[{packet}] 调用失败：{exc}")
            meta["packets"][packet] = {"error": str(exc)}
            continue

        text = (response.get("message") or {}).get("content", "")
        answer_path = options.out / f"{packet}.json"
        answer_path.write_text(text, encoding="utf-8")
        truncated = bool(response.get("done_reason") not in (None, "stop"))
        meta["packets"][packet] = {
            "question_path": str(question_path),
            "question_chars": len(prompt),
            "answer_path": str(answer_path),
            "answer_chars": len(text),
            "elapsed_seconds": round(elapsed, 2),
            "prompt_eval_count": response.get("prompt_eval_count"),
            "eval_count": response.get("eval_count"),
            "done_reason": response.get("done_reason"),
            "truncated_or_stopped_early": truncated,
            "context_overflow": bool(
                (response.get("prompt_eval_count") or 0) >= options.num_ctx
            ),
        }
        print(
            f"[{packet}] 完成：{len(text)} 字符，prompt {response.get('prompt_eval_count')} tok，"
            f"输出 {response.get('eval_count')} tok，{elapsed:.1f}s，done={response.get('done_reason')}"
        )

    (options.out / "_run_meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"元数据：{options.out / '_run_meta.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
