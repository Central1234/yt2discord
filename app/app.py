import os
import re

from flask import Flask, jsonify, render_template, request

import worker

app = Flask(__name__)
DEFAULT_WEBHOOK = os.environ.get("DISCORD_WEBHOOK_URL", "")
DEFAULT_FORMAT = os.environ.get("DEFAULT_FORMAT", "mp3")
API_TOKEN = os.environ.get("API_TOKEN", "")
WEBHOOK_RE = re.compile(r"^https://(?:ptb\.|canary\.)?discord(?:app)?\.com/api/webhooks/\d+/[\w-]+$")
URL_RE = re.compile(r"^https?://\S+$")


def _check_token():
    if API_TOKEN and request.headers.get("Authorization", "") != f"Bearer {API_TOKEN}" \
            and request.args.get("token") != API_TOKEN:
        return jsonify(error="Unauthorized"), 401
    return None


@app.get("/")
def index():
    return render_template("index.html", formats=worker.FORMATS, default_format=DEFAULT_FORMAT,
                           has_default_webhook=bool(DEFAULT_WEBHOOK), max_mb=worker.MAX_UPLOAD_MB,
                           needs_token=bool(API_TOKEN))


@app.get("/api/jobs")
def list_jobs():
    if (err := _check_token()):
        return err
    items = sorted(worker.jobs.values(), key=lambda j: j["created"], reverse=True)[:50]
    return jsonify([worker.public(j) for j in items])


@app.post("/api/jobs")
def create_job():
    if (err := _check_token()):
        return err
    data = request.get_json(silent=True) or request.form
    url = (data.get("url") or "").strip()
    fmt = (data.get("format") or DEFAULT_FORMAT).lower()
    webhook = (data.get("webhook") or "").strip() or DEFAULT_WEBHOOK
    if not URL_RE.match(url):
        return jsonify(error="A valid YouTube or SoundCloud URL is required"), 400
    if fmt not in worker.FORMATS:
        return jsonify(error=f"Format must be one of {', '.join(worker.FORMATS)}"), 400
    if not WEBHOOK_RE.match(webhook):
        return jsonify(error="A Discord webhook URL is required (set DISCORD_WEBHOOK_URL or enter one)"), 400
    try:
        max_mb = float(data.get("max_mb") or worker.MAX_UPLOAD_MB)
    except ValueError:
        return jsonify(error="max_mb must be a number"), 400
    ts = re.compile(r"^(\d+:){0,2}\d+(\.\d+)?$")
    start, end = (data.get("start") or "").strip(), (data.get("end") or "").strip()
    if (start and not ts.match(start)) or (end and not ts.match(end)):
        return jsonify(error="Start/end must look like 90, 1:30 or 0:01:30"), 400
    job = worker.submit(url, fmt, webhook, (data.get("message") or "").strip(), max_mb, start, end)
    return jsonify(worker.public(job)), 201


@app.get("/api/cookies")
def get_cookies():
    if (err := _check_token()):
        return err
    return jsonify(worker.cookies_status())


@app.post("/api/cookies")
def post_cookies():
    if (err := _check_token()):
        return err
    if "file" in request.files:
        text = request.files["file"].read().decode("utf-8", errors="replace")
    else:
        text = (request.get_json(silent=True) or {}).get("text") or request.form.get("text", "")
    try:
        return jsonify(worker.save_cookies(text))
    except worker.JobError as e:
        return jsonify(error=str(e)), 400


@app.delete("/api/cookies")
def delete_cookies():
    if (err := _check_token()):
        return err
    return jsonify(worker.delete_cookies())


@app.post("/api/test-youtube")
def test_youtube():
    if (err := _check_token()):
        return err
    return jsonify(worker.test_youtube())


@app.get("/health")
def health():
    return "ok"


worker.start_worker()
if os.environ.get("DISCORD_BOT_TOKEN"):
    import bot
    bot.start_bot()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)))
