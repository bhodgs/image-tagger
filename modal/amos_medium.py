import json
import os
import subprocess
import threading
import time
import urllib.error
import urllib.request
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

GPU_IDLE_SECONDS = 120

DAILY_GPU_MINUTES = 45
BOOT_SECONDS = 30
LOAD_SECONDS = 90
RESERVE_SECONDS = BOOT_SECONDS + LOAD_SECONDS + GPU_IDLE_SECONDS
METER_INTERVAL_SECONDS = 15

PER_CALLER_PER_HOUR = 60
MAX_BODY_BYTES = 4_000_000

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
    timeout=600,
)
@modal.concurrent(max_inputs=8)
class Amos:
    @modal.enter()
    def start(self) -> None:
        add_gpu_seconds(BOOT_SECONDS)
        self.stopping = threading.Event()
        self.meter = threading.Thread(target=self.run_meter, daemon=True)
        self.meter.start()

        self.server = subprocess.Popen(
            [
                "python",
                "-m",
                "amos.serve",
                MODEL_DIR,
                "--name",
                MODEL,
                "--device",
                "cuda",
                "--host",
                "127.0.0.1",
                "--port",
                "8000",
                "--max-len",
                "32768",
                "--strict",
            ],
            env={
                **os.environ,
                "TRITON_CACHE_DIR": f"{KERNEL_CACHE_DIR}/triton",
                "TORCHINDUCTOR_CACHE_DIR": f"{KERNEL_CACHE_DIR}/inductor",
            },
        )
        deadline = time.monotonic() + 600
        while time.monotonic() < deadline:
            if self.server.poll() is not None:
                raise RuntimeError(f"amos.serve exited with {self.server.returncode}")
            try:
                urllib.request.urlopen("http://127.0.0.1:8000/v1/models", timeout=2)
                return
            except OSError:
                time.sleep(1)
        raise RuntimeError("amos.serve didn't start within 10 minutes")

    @modal.method()
    def systemone(self, body: bytes) -> tuple[int, bytes]:
        request = urllib.request.Request(
            "http://127.0.0.1:8000/v1/systemone",
            data=body,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=300) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.read()

    def run_meter(self) -> None:
        last = time.monotonic()
        while not self.stopping.wait(METER_INTERVAL_SECONDS):
            now = time.monotonic()
            add_gpu_seconds(now - last)
            last = now
        add_gpu_seconds(time.monotonic() - last)

    @modal.exit()
    def stop(self) -> None:
        self.server.terminate()
        self.stopping.set()
        self.meter.join(timeout=10)
        weights.commit()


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
        body = await request.body()
        if len(body) > MAX_BODY_BYTES:
            return error(413, "The request is over 4 MB.")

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

        status, answer = await Amos().systemone.remote.aio(body)
        return Response(answer, status, media_type="application/json")

    return web


def caller(request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


@app.local_entrypoint()
def main(image: str = "") -> None:
    import base64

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
    status, answer = Amos().systemone.remote(json.dumps(body).encode())
    print(status, answer.decode(), f"({time.monotonic() - started:.1f}s)")
