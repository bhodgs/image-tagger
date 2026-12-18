# Playground server

Runs [Amos 1 Medium](https://huggingface.co/mukaddamzaid/amos-1-medium) on [Modal](https://modal.com) for the [playground](https://bhodgs.github.io/image-tagger/playground/):

- **`Amos`**: Amos 1 Medium on one L4 GPU, with no public URL. It scales to zero after 15 idle seconds and restores from a GPU memory snapshot.
- **`api`**: a CPU endpoint in front of it. It allows CORS from the playground and limits each caller to 60 requests an hour. It also caps the GPU at 45 minutes a day, measured by the GPU container itself.

## Deploy

```bash
modal run modal/amos_medium.py::download    # Copy the weights into a volume
modal deploy modal/amos_medium.py
```

Set the printed `api` URL as the `AMOS_BASE_URL` repository variable, or as `VITE_AMOS_BASE_URL` in `demo/.env.local` for local development.

## Cost

About $1.12 an hour while the GPU runs, and nothing while idle. The daily GPU cap spreads the Modal workspace's monthly usage limit across the month. Change the limits with the constants at the top of `amos_medium.py`.
