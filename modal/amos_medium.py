import base64
import io
import json
import subprocess
import threading
import time
from datetime import UTC, datetime

import modal

MODEL = "amos-1-medium"
REPO = "mukaddamzaid/amos-1-medium"
REVISION = "c5adb8e323a97e326f8ebb6d8291b0fa42338ffc"
MODEL_DIR = f"/models/{MODEL}"
KERNEL_CACHE_DIR = "/models/.kernel-cache"

ALLOWED_ORIGINS = [
    "https://bhodgs.github.io",
    "http://localhost:5173",
]

GPU_IDLE_SECONDS = 15

DAILY_GPU_MINUTES = 45
BOOT_SECONDS = 30
LOAD_SECONDS = 90
RESERVE_SECONDS = BOOT_SECONDS + LOAD_SECONDS + GPU_IDLE_SECONDS
METER_INTERVAL_SECONDS = 15

PER_CALLER_PER_HOUR = 60
MAX_BODY_BYTES = 4_000_000
MAX_IMAGES = 1
MAX_QUESTIONS = 30
MAX_OPTIONS = 100
MAX_TEXT_CHARS = 2_000
MAX_QUEUE_SECONDS = 30
REQUEST_TIMEOUT_SECONDS = 60
STARTUP_TIMEOUT_SECONDS = 300

app = modal.App("amos-medium")
weights = modal.Volume.from_name("amos-weights", create_if_missing=True)
limits = modal.Dict.from_name("amos-rate-limits", create_if_missing=True)

gpu_image = (
    modal.Image.debian_slim(python_version="3.12")
    .pip_install("torch==2.14.0", index_url="https://download.pytorch.org/whl/cu130")
    .pip_install(
        "transformers==5.17.0",
        "flash-linear-attention==0.5.2",
        "huggingface_hub[cli]",
    )
    .run_commands(
        f"hf download {REPO} --revision {REVISION} --include 'serve/*' --local-dir /opt/amos",
        "pip install /opt/amos/serve",
    )
    .env(
        {
            "TRITON_CACHE_DIR": f"{KERNEL_CACHE_DIR}/triton",
            "TORCHINDUCTOR_CACHE_DIR": f"{KERNEL_CACHE_DIR}/inductor",
            "TORCHINDUCTOR_COMPILE_THREADS": "1",
        }
    )
)

proxy_image = modal.Image.debian_slim(python_version="3.12").pip_install(
    "fastapi[standard]"
)


@app.function(image=gpu_image, volumes={"/models": weights}, timeout=3600)
def download() -> None:
    subprocess.run(
        [
            "hf",
            "download",
            REPO,
            "--revision",
            REVISION,
            "--exclude",
            "assets/*",
            "--local-dir",
            MODEL_DIR,
        ],
        check=True,
    )
    weights.commit()


@app.cls(
    image=gpu_image,
    gpu="L4",
    cpu=4,
    memory=24 * 1024,
    volumes={"/models": weights},
    scaledown_window=GPU_IDLE_SECONDS,
    max_containers=1,
    timeout=REQUEST_TIMEOUT_SECONDS,
    startup_timeout=STARTUP_TIMEOUT_SECONDS,
    enable_memory_snapshot=True,
    experimental_options={"enable_gpu_snapshot": True},
)
@modal.concurrent(max_inputs=8)
class Amos:
    @modal.enter(snap=True)
    def load(self) -> None:
        from amos.serve import load_engine

        started = time.monotonic()
        self.engine = load_engine(MODEL_DIR, "cuda", MODEL, 32768)
        self.engine(warm_up_request())
        add_gpu_seconds(time.monotonic() - started)

    @modal.enter(snap=False)
    def start_meter(self) -> None:
        add_gpu_seconds(BOOT_SECONDS)
        self.ready_at = time.time()
        self.stopping = threading.Event()
        self.meter = threading.Thread(target=self.run_meter, daemon=True)
        self.meter.start()

    @modal.method()
    def systemone(self, body: bytes, received_at: float) -> tuple[int, bytes]:
        from amos.serve import BadRequest, free_gpu_cache

        if time.time() - max(received_at, self.ready_at) > MAX_QUEUE_SECONDS:
            busy = {"error": "The playground is busy. Try again in a moment."}
            return 503, json.dumps(busy).encode()
        try:
            answer = self.engine(json.loads(body))
            return 200, json.dumps(answer).encode()
        except (BadRequest, ValueError) as error:
            return 422, json.dumps({"error": str(error)}).encode()
        finally:
            free_gpu_cache()

    def run_meter(self) -> None:
        last = time.monotonic()
        while not self.stopping.wait(METER_INTERVAL_SECONDS):
            now = time.monotonic()
            add_gpu_seconds(now - last)
            last = now
        add_gpu_seconds(time.monotonic() - last)

    @modal.exit()
    def stop(self) -> None:
        self.stopping.set()
        self.meter.join(timeout=10)
        weights.commit()


def warm_up_request() -> dict:
    from PIL import Image

    image = io.BytesIO()
    Image.new("RGB", (640, 480), (90, 140, 200)).save(image, "JPEG")
    return {
        "model": MODEL,
        "state": "A photo.",
        "images": [base64.b64encode(image.getvalue()).decode()],
        "questions": {
            "outdoors": {"type": "noul", "instructions": "Is it outdoors?"},
            "people": {
                "type": "choice",
                "instructions": "How many people?",
                "criteria": {"none": None, "few": None, "crowd": None},
            },
            "setting": {
                "type": "multi",
                "instructions": "Which settings?",
                "criteria": {"beach": None, "city": None},
            },
        },
    }


def gpu_seconds_key(now: datetime) -> str:
    return f"gpu-seconds:{now:%Y%m%d}"


def add_gpu_seconds(seconds: float) -> None:
    key = gpu_seconds_key(datetime.now(UTC))
    limits.put(key, limits.get(key, 0.0) + seconds)


@app.function(image=proxy_image, scaledown_window=60)
@modal.concurrent(max_inputs=100)
@modal.asgi_app()
def api():
    from fastapi import FastAPI, Request, Response
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.responses import JSONResponse

    web = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    web.add_middleware(
        CORSMiddleware,
        allow_origins=ALLOWED_ORIGINS,
        allow_methods=["POST"],
        allow_headers=["Content-Type"],
        expose_headers=["Retry-After"],
        max_age=86400,
    )

    def error(status: int, message: str, retry_after: int | None = None):
        headers = {"Retry-After": str(retry_after)} if retry_after else None
        return JSONResponse({"error": message}, status, headers=headers)

    @web.post("/v1/systemone")
    async def systemone(request: Request):
        received_at = time.time()
        body = await request.body()
        if len(body) > MAX_BODY_BYTES:
            return error(413, "The request is over 4 MB.")
        try:
            problem = request_problem(json.loads(body))
        except ValueError:
            problem = "The request isn't valid JSON."
        if problem is not None:
            return error(422, problem)

        now = datetime.now(UTC)
        gpu_seconds = await limits.get.aio(gpu_seconds_key(now), 0.0)
        if gpu_seconds + RESERVE_SECONDS >= DAILY_GPU_MINUTES * 60:
            midnight = 86400 - (now.hour * 3600 + now.minute * 60 + now.second)
            return error(
                429,
                "The playground has used today's quota. Try again tomorrow, "
                "or run your own Amos server.",
                midnight,
            )

        caller_key = f"caller:{caller(request)}:{now:%Y%m%d%H}"
        used_by_caller = await limits.get.aio(caller_key, 0)
        if used_by_caller >= PER_CALLER_PER_HOUR:
            return error(
                429,
                f"You've tagged {PER_CALLER_PER_HOUR} images this hour, the "
                "playground's limit. Try again later.",
                3600 - (now.minute * 60 + now.second),
            )
        await limits.put.aio(caller_key, used_by_caller + 1)

        try:
            status, answer = await Amos().systemone.remote.aio(body, received_at)
        except modal.exception.FunctionTimeoutError:
            return error(504, "Amos took too long to answer.")
        return Response(answer, status, media_type="application/json")

    return web


def request_problem(payload) -> str | None:
    if not isinstance(payload, dict):
        return "The request must be a JSON object."
    if len(payload.get("images") or []) > MAX_IMAGES:
        return f"The playground takes {MAX_IMAGES} image per request."
    if len(text(payload.get("state"))) > MAX_TEXT_CHARS:
        return f"The context is over {MAX_TEXT_CHARS:,} characters."
    questions = payload.get("questions")
    if not isinstance(questions, dict):
        return "The request needs a questions object."
    if len(questions) > MAX_QUESTIONS:
        return f"The playground takes up to {MAX_QUESTIONS} questions per request."
    for name, question in questions.items():
        if not isinstance(question, dict):
            return f"Question {name!r} must be an object."
        if len(text(question.get("instructions"))) > MAX_TEXT_CHARS:
            return f"Question {name!r} is over {MAX_TEXT_CHARS:,} characters."
        criteria = question.get("criteria")
        if isinstance(criteria, (dict, list)) and len(criteria) > MAX_OPTIONS:
            return f"Question {name!r} has over {MAX_OPTIONS} options."
    return None


def text(value) -> str:
    return value if isinstance(value, str) else json.dumps(value)


def caller(request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


@app.local_entrypoint()
def main(image: str = "") -> None:
    body: dict = {
        "model": MODEL,
        "state": "A photo for a travel guide.",
        "questions": {
            "outdoors": {
                "type": "noul",
                "instructions": "Is this photo taken outdoors?",
            },
        },
    }
    if image:
        with open(image, "rb") as file:
            body["images"] = [base64.b64encode(file.read()).decode()]
    started = time.monotonic()
    status, answer = Amos().systemone.remote(json.dumps(body).encode(), time.time())
    print(status, answer.decode(), f"({time.monotonic() - started:.1f}s)")
