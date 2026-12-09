# Pod 1 dashboard + API in one container (Hugging Face Docker Space, or any Docker host).
# Built from the folder that `python -m deploy.build_space` assembles; the dashboard is
# already built there, so no Node is needed here.
FROM python:3.12-slim

# Hugging Face runs containers as user 1000.
RUN useradd -m -u 1000 user
WORKDIR /home/user/app

COPY --chown=user requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=user . .
USER user

ENV HOST=0.0.0.0 \
    PORT=7860 \
    PYTHONUNBUFFERED=1
EXPOSE 7860
CMD ["python", "-m", "api"]
