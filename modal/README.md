# Playground server

The [playground](https://bhodgs.github.io/image-tagger/playground/) used Amos's hosted API until it closed. `amos_medium.py` runs [Amos 1 Medium](https://huggingface.co/mukaddamzaid/amos-1-medium) on [Modal](https://modal.com) in its place:

- **`Amos`**: `amos.serve` on one L4 GPU (24 GB). It has no public URL, scales to zero after 2 idle minutes, never runs more than one container, and meters its own running time.
- **`api`**: a CPU web endpoint in front of it. It allows CORS from the playground, rejects bodies over 4 MB, stops at 45 GPU minutes a day, and allows each caller 60 requests an hour. It forwards only `POST /v1/systemone`.

## Deploy

Needs Python 3.12 and a Modal account.

```bash
pip install modal
modal setup                                     # Sign in
modal run modal/amos_medium.py::download        # Copy the 19 GB of weights into a volume, once
modal run modal/amos_medium.py --image demo/public/samples/surfer.jpg   # Smoke test
modal deploy modal/amos_medium.py
```

`modal deploy` prints the `api` URL, like `https://<workspace>--amos-medium-api.modal.run`. Save it as the repository variable `AMOS_BASE_URL` (Settings > Secrets and variables > Actions > Variables), then rerun the Pages workflow. For local playground development, put `VITE_AMOS_BASE_URL=<url>` in `demo/.env.local`.

After the first deploy:

- Check the smoke test's first-run time against `BOOT_SECONDS + LOAD_SECONDS` (2 minutes) and raise them if it's slower, so the quota's reserve covers a real cold start.
- Check in the `api` logs that callers are told apart by their own address (`X-Forwarded-For`). If every request shows the same address, the per-caller limit acts as one shared limit; the daily quota still holds.
- Pin `REVISION` to the model repo's current commit, so a model update can't change answers unseen.

## Cost

About $1.12 an hour while the GPU container runs: the L4 is $0.74 an hour, and 4 CPU cores and 24 GiB of memory add the rest. It costs nothing while idle. Each burst of use pays for the cold start plus the 2 idle minutes before it scales down, about $0.05 to $0.08. Answers take tens of milliseconds, so tagging itself barely registers.

## Spending limits

Two limits, each doing one job:

- **Modal's monthly limit caps what you pay.** Set it on Usage & Billing (`/settings/usage`) to about $30. Modal enforces it from real billing and stops workloads when it's reached. It applies to the whole workspace, so put the playground in a workspace of its own if you run anything else on Modal.
- **The daily GPU quota spreads that across the month.** The GPU container may run `DAILY_GPU_MINUTES`, 45, per UTC day. That's about $25 a month at today's rates if used every day, inside the monthly limit. Without it, one person keeping the GPU awake could use the month's limit in about a day and take the playground down for the rest of the month.

The quota counts minutes, not dollars, because Modal bills the GPU for as long as the container runs. The container adds its running time to the `amos-rate-limits` Modal Dict every 15 seconds, from the moment it starts loading the model. Before forwarding a request, `api` reads today's total and turns the request away once the total, plus room for one more cold start and idle window, would reach the quota. Rejected requests get a 429 with `Retry-After` set to midnight UTC and never wake the GPU. If the container dies without shutting down cleanly, up to 15 seconds go unmetered.

## Limits

Edit the constants at the top of `amos_medium.py` and deploy again. The per-caller limit shares the daily quota, so one visitor can't use it all. Its counts live in the same Modal Dict, by caller and hour. Updates aren't atomic, so concurrent requests can overshoot it slightly. A rejected request gets a 429 with `Retry-After` and doesn't count.
