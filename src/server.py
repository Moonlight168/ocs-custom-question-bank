import json
import logging
import re
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Query, Response
from fastapi.middleware.cors import CORSMiddleware
from openai import APIError, OpenAI

from src.config import (
    ARK_API_KEY_GENERATOR,
    ARK_BASE_URL,
    ENABLE_THINKING,
    LOG_LEVEL,
    MODEL_NAME_GENERATOR,
    SERVER_PORT,
    THINKING_EFFORT,
)

log_dir = Path(__file__).resolve().parents[1] / "logs"
log_dir.mkdir(exist_ok=True)
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL.upper(), logging.DEBUG),
    format="%(asctime)s | %(levelname)-8s | %(message)s",
    handlers=[logging.StreamHandler(), logging.FileHandler(log_dir / "app.log", encoding="utf-8")],
)
for library in ("httpx", "httpcore", "urllib3", "uvicorn.access"):
    logging.getLogger(library).setLevel(logging.WARNING)
logging.getLogger("openai").setLevel(logging.INFO)
logging.getLogger("uvicorn.error").setLevel(logging.INFO)
logger = logging.getLogger("OCS-API")

if not ARK_API_KEY_GENERATOR or not MODEL_NAME_GENERATOR:
    raise ValueError("请在 .env 中设置 ARK_API_KEY_GENERATOR 和 MODEL_NAME_GENERATOR")

logger.info(
    "模型：%s，服务商：%s，深度思考：%s",
    MODEL_NAME_GENERATOR,
    urlsplit(ARK_BASE_URL).hostname,
    THINKING_EFFORT if ENABLE_THINKING else "关闭",
)
client_generator = OpenAI(
    api_key=ARK_API_KEY_GENERATOR, base_url=ARK_BASE_URL, timeout=50.0, max_retries=0
)

BLANK_PATTERN = re.compile(r"_+\d+_+|_{3,}|（\s*）|\(\s*\)")
OPTION_PREFIX = re.compile(r"^[A-Z][.．、:：)）]\s*", re.IGNORECASE)


def normalize_options(options) -> list[str]:
    if isinstance(options, str):
        if options.strip().lower() in {"", "undefined", "null"}:
            return []
        try:
            options = json.loads(options)
        except json.JSONDecodeError:
            pass
        if isinstance(options, str):
            options = options.splitlines()
    if isinstance(options, dict):
        options = [f"{key}. {value}" for key, value in options.items()]
    if isinstance(options, list):
        return [str(option).strip() for option in options if option is not None and str(option).strip()]
    return []


def build_prompt(title: str, qtype: str, options: list[str], blank_count: int) -> str:
    prompt = f"题：{title}\n"
    if qtype in {"single", "multiple", "judgement"} and options:
        labeled = [f"{chr(65 + i)}. {OPTION_PREFIX.sub('', option)}" for i, option in enumerate(options)]
        prompt += "选项：\n" + "\n".join(labeled) + "\n"

    if qtype == "single" and options:
        return prompt + "单选题。仅输出一个大写字母（如 A）。"
    if qtype == "multiple" and options:
        return prompt + "多选题。仅输出选项的大写字母，用 # 分隔（如 A#C）。"
    if qtype == "judgement":
        return prompt + "判断题。题干正确输出「对」，错误输出「错」。"
    if qtype == "completion" and blank_count > 1:
        return prompt + f"填空题，共 {blank_count} 空。按顺序用 # 分隔答案，无编号或解释。"
    if qtype == "completion":
        return prompt + "填空题。仅输出填空内容，保留答案所需的符号。"
    if qtype == "short":
        return prompt + "简答题。直接作答，覆盖题目要求的要点，按需分段或列点。"
    return prompt + "直接给出简洁答案。"


def call_model(client: OpenAI, model_name: str, prompt: str) -> str:
    provider = urlsplit(str(client.base_url)).hostname
    kwargs = {
        "model": model_name,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 4096 if ENABLE_THINKING else 512,
    }
    if provider == "api.deepseek.com":
        kwargs["extra_body"] = {"thinking": {"type": "enabled" if ENABLE_THINKING else "disabled"}}
    if ENABLE_THINKING:
        kwargs["reasoning_effort"] = THINKING_EFFORT
    completion = client.chat.completions.create(**kwargs)
    if not completion.choices:
        raise ValueError("模型未返回候选答案")
    choice = completion.choices[0]
    answer = (choice.message.content or "").strip()
    if choice.finish_reason != "stop" or not answer:
        raise ValueError(f"模型未返回完整答案 ({choice.finish_reason})")
    return answer


def resolve_question_type(qtype: str, blank_count: int, options: list[str]) -> str:
    qtype = qtype.strip().lower()
    if qtype == "multi":
        return "multiple"
    if qtype == "completion" and blank_count == 0:
        return "short"
    if qtype in {"single", "multiple", "judgement", "completion", "short"}:
        return qtype
    if blank_count:
        return "completion"
    return "single" if options else "short"


def get_ai_answer(title: str, qtype: str, options: list[str], blank_count: int) -> str:
    prompt = build_prompt(title, qtype, options, blank_count)
    answer = call_model(client_generator, MODEL_NAME_GENERATOR, prompt)
    if qtype in {"single", "multiple"} and options:
        letters = re.sub(r"[\s#,，、]+", "", answer.strip(".。．").upper())
        valid_letters = {chr(65 + i) for i in range(min(len(options), 26))}
        if not letters or not set(letters) <= valid_letters or (qtype == "single" and len(letters) != 1):
            raise ValueError("模型未返回有效选项")
        if qtype == "single":
            return letters
        selected = [options[ord(letter) - ord("A")] for letter in sorted(set(letters))]
        if any("#" in option or "===" in option for option in selected):
            return json.dumps(selected, ensure_ascii=False)
        return "#".join(selected)
    if qtype == "completion" and blank_count > 1:
        separator = r"#" if "#" in answer else r"\r?\n|[，、,|]"
        parts = [part.strip() for part in re.split(separator, answer)]
        if len(parts) != blank_count or not all(parts):
            raise ValueError("模型返回的填空答案数量不符")
        return "#".join(parts)
    return answer


app = FastAPI(title="OCS 自动答题 API 服务", description="支持 OCS 脚本 + AI 答题")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.head("/search", include_in_schema=False)
def probe_search():
    return Response(status_code=200)


@app.get("/search")
def search(
    title: str = Query("", description="题目内容（搜题必填，连通性探测可省略）"),
    type: str = Query("", description="题目类型（single / multiple / judgement / completion / short）"),
    options: str | None = Query(None, description="以换行分隔的题目选项"),
):
    if not title.strip() or title.strip().lower() in {"undefined", "null"}:
        return {"code": 0, "msg": "题目内容不能为空"}

    try:
        parsed_options = normalize_options(options)
        blank_count = len(BLANK_PATTERN.findall(title))
        qtype = resolve_question_type(type, blank_count, parsed_options)
        answer = get_ai_answer(title, qtype, parsed_options, blank_count)
        result = {"question": title, "answer": answer}
        if qtype == "short" or (qtype == "completion" and blank_count == 1):
            result["format"] = "text"
        return {"code": 1, "results": [result]}
    except APIError as exc:
        logger.warning("模型请求失败：%s (HTTP %s)", exc.__class__.__name__, getattr(exc, "status_code", "-"))
    except ValueError as exc:
        logger.warning("获取答案失败：%s", exc)
    return {"code": 0, "msg": "获取答案失败，请稍后重试"}


if __name__ == "__main__":
    import uvicorn

    logger.info("FastAPI 服务启动中，访问 http://localhost:%s/docs", SERVER_PORT)
    uvicorn.run(app, host="0.0.0.0", port=SERVER_PORT, reload=False, access_log=False)
