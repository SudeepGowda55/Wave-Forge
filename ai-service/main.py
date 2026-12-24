import json, os, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import dotenv, pika, requests

dotenv.load_dotenv()

import ask, db, dub, insights, live, llm, transcribe, voice  # noqa: E402  (after .env is loaded)

AUTH = os.environ.get("AUTH_SERVICE_URL", "http://localhost:8001")
TRANSCRIBE_PER_DAY = int(os.environ.get("TRANSCRIBE_PER_DAY", "10"))
ASK_PER_DAY = int(os.environ.get("ASK_PER_DAY", "30"))
VOICE_PER_DAY = int(os.environ.get("VOICE_PER_DAY", "5"))
DUB_PER_DAY = int(os.environ.get("DUB_PER_DAY", "2"))
# every live call (transcribe, translate, reply, speak) counts; one interpreted sentence is three calls
LIVE_PER_DAY = int(os.environ.get("LIVE_PER_DAY", "150"))
# showcase account whose processed files are public at GET /demo
DEMO_USERMAIL = os.environ.get("DEMO_USERMAIL", "")


def set_status(fileid, status):
    requests.post(f"{AUTH}/updatestatus", data={"fileid": fileid, "status": status}, timeout=30)


def on_converted(ch, method, properties, body):
    data = json.loads(body)
    fileid, usermail = data["fileid"], data["usermail"]
    try:
        if db.used_today(usermail, "transcribe") >= TRANSCRIBE_PER_DAY:
            print(f"Skipping {fileid}: daily transcription cap reached for {usermail}")
            return
        set_status(fileid, "transcribing")
        count = transcribe.transcribe(fileid, usermail, data["fileurl"])
        db.record_usage(usermail, "transcribe")
        if count:
            try:
                insights.generate(usermail, fileid)
            except Exception as e:
                # a missing summary must not cost the user their transcript
                print(f"Insights failed for {fileid}: {e}")
        # "done" = audio + transcript; "converted" = audio only (no speech, quota hit or error)
        set_status(fileid, "done" if count else "converted")
        print(f"Transcribed {fileid}: {count} segments")
    except Exception as e:
        print(f"Transcription failed for {fileid}: {e}")
        set_status(fileid, "converted")
    finally:
        # shortcut: always ack so one bad file can't block the queue; add a dead-letter queue if retries matter
        ch.basic_ack(delivery_tag=method.delivery_tag)


def on_dub(ch, method, properties, body):
    try:
        dub.process(json.loads(body)["id"])
    finally:
        ch.basic_ack(delivery_tag=method.delivery_tag)


def consume(queue, callback):
    # one connection per thread: pika connections are not thread-safe
    params = pika.URLParameters(os.environ["RABBITMQ_URL"])
    params.heartbeat = 600  # a job blocks heartbeats while it runs, and a long dub outlasts the broker's default
    while True:
        try:
            channel = pika.BlockingConnection(params).channel()
            channel.queue_declare(queue=queue, durable=True)
            if queue == "file_converted_ai":
                channel.exchange_declare(exchange="file_converted", exchange_type="fanout")
                channel.queue_bind(queue=queue, exchange="file_converted")
            channel.basic_qos(prefetch_count=1)
            channel.basic_consume(queue=queue, on_message_callback=callback)
            print(f"Waiting on {queue}")
            channel.start_consuming()
        except Exception as e:
            # without this the thread dies quietly while the HTTP side keeps looking healthy
            print(f"Lost {queue}, reconnecting: {e!r}")
        time.sleep(5)


def publish(queue, payload):
    connection = pika.BlockingConnection(pika.URLParameters(os.environ["RABBITMQ_URL"]))
    try:
        channel = connection.channel()
        channel.queue_declare(queue=queue, durable=True)
        channel.basic_publish(exchange="", routing_key=queue, body=json.dumps(payload), properties=pika.BasicProperties(delivery_mode=2))
    finally:
        connection.close()


def demo():
    """Everything already generated for the showcase account; read-only, so visitors spend no quota."""
    if not DEMO_USERMAIL:
        return []
    with db.connect() as conn:
        files = conn.execute(
            "SELECT fileid, filename, fileurl FROM userfiles WHERE usermail = %s AND status = 'done' ORDER BY created_at", (DEMO_USERMAIL,)
        ).fetchall()
    return [
        {
            "fileid": fileid,
            "filename": filename,
            "fileurl": fileurl,
            **insights.get(DEMO_USERMAIL, fileid),
            "transcript": [{"start": s, "text": t} for s, _, t in ask.file_transcript(DEMO_USERMAIL, fileid)],
            "clips": voice.clips(DEMO_USERMAIL, fileid),
            "dubs": [d for d in dub.dubs(DEMO_USERMAIL, fileid) if d["status"] == "done"],
        }
        for fileid, filename, fileurl in files
    ]


class Handler(BaseHTTPRequestHandler):
    # only reachable inside the Docker network; the gateway checks the JWT and sets usermail
    def reply(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def user(self):
        usermail = self.headers.get("usermail")
        if not usermail:
            self.reply(401, "missing user")
        return usermail

    def do_GET(self):
        if self.path == "/health":
            return self.reply(200, "ok")
        if self.path == "/ai/demo":
            return self.reply(200, demo())
        usermail = self.user()
        if not usermail:
            return
        if self.path == "/ai/live/voice":
            return self.reply(200, live.get_voice(usermail))
        fileid = self.path.rsplit("/", 1)[1]
        if self.path.startswith("/ai/transcript/"):
            rows = ask.file_transcript(usermail, fileid)
            return self.reply(200, [{"start": s, "end": e, "text": t} for s, e, t in rows])
        if self.path.startswith("/ai/voice/"):
            return self.reply(200, voice.clips(usermail, fileid))
        if self.path.startswith("/ai/dub/"):
            return self.reply(200, dub.dubs(usermail, fileid))
        if self.path.startswith("/ai/insights/"):
            return self.reply(200, insights.get(usermail, fileid))
        self.reply(404, "not found")

    def do_DELETE(self):
        usermail = self.user()
        if not usermail:
            return
        if self.path != "/ai/live/voice":
            return self.reply(404, "not found")
        live.delete_voice(usermail)
        self.reply(200, {"exists": False})

    def stream_audio(self, upstream):
        # no Content-Length: the gateway and Caddy then flush every chunk instead of buffering the clip
        self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            for chunk in upstream.iter_content(4096):
                self.wfile.write(chunk)
                self.wfile.flush()
        finally:
            upstream.close()

    def do_live(self, usermail):
        """Live mode: raw audio bodies for recordings, JSON for everything else."""
        if db.used_today(usermail, "live") >= LIVE_PER_DAY:
            return self.reply(429, f"Daily live limit of {LIVE_PER_DAY} calls reached. Try again tomorrow.")
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        kind = self.headers.get("Content-Type", "")
        try:
            if self.path == "/ai/live/voice":
                if self.headers.get("X-Consent") != "yes":
                    return self.reply(400, "Confirm that this is your own voice before recording.")
                result = live.save_voice(usermail, body, kind)
            elif self.path == "/ai/live/transcribe":
                result = live.transcribe(body, kind)
            else:
                data = json.loads(body or b"{}")
                text = str(data.get("text", "")).strip()[:300]
                if not text:
                    return self.reply(400, "Nothing to say.")
                if self.path == "/ai/live/speak":
                    upstream = live.speak(usermail, text, data.get("voice") == "mine")
                    db.record_usage(usermail, "live")
                    return self.stream_audio(upstream)
                if self.path == "/ai/live/translate":
                    result = live.translate(text, str(data.get("lang", "")))
                elif self.path == "/ai/live/reply":
                    history = data.get("history") if isinstance(data.get("history"), list) else []
                    result = live.reply(history, text)
                else:
                    return self.reply(404, "not found")
        except json.JSONDecodeError:
            return self.reply(400, "invalid JSON")
        except voice.VoiceError as e:
            return self.reply(400, str(e))
        except llm.QuotaError:
            return self.reply(429, "The free AI limit is reached right now. Try again in a minute.")
        db.record_usage(usermail, "live")
        self.reply(200, result)

    def do_POST(self):
        if self.path.startswith("/ai/live/"):
            usermail = self.user()
            return self.do_live(usermail) if usermail else None
        if self.path not in ("/ai/ask", "/ai/voice", "/ai/dub"):
            return self.reply(404, "not found")
        usermail = self.user()
        if not usermail:
            return
        try:
            data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        except json.JSONDecodeError:
            return self.reply(400, "invalid JSON")
        if self.path == "/ai/voice":
            return self.make_voice(usermail, data)
        if self.path == "/ai/dub":
            return self.make_dub(usermail, data)
        question = str(data.get("question", "")).strip()[:500]
        if not question:
            return self.reply(400, "question is required")
        if db.used_today(usermail, "ask") >= ASK_PER_DAY:
            return self.reply(429, f"Daily limit of {ASK_PER_DAY} questions reached. Try again tomorrow.")
        try:
            result = ask.answer(usermail, question, data.get("fileid") or None)
        except llm.QuotaError:
            return self.reply(429, "The free AI limit is reached right now. Try again in a minute.")
        db.record_usage(usermail, "ask")
        self.reply(200, result)

    def make_voice(self, usermail, data):
        text = str(data.get("text", "")).strip()
        if data.get("consent") is not True:
            return self.reply(400, "Confirm that this is your voice or that you have the speaker's permission.")
        if not text or len(text) > 300:
            return self.reply(400, "Write between 1 and 300 characters.")
        if db.used_today(usermail, "voice") >= VOICE_PER_DAY:
            return self.reply(429, f"Daily limit of {VOICE_PER_DAY} voice clips reached. Try again tomorrow.")
        try:
            url, cached = voice.speak(usermail, str(data.get("fileid", "")), text)
        except voice.VoiceError as e:
            return self.reply(400, str(e))
        except llm.QuotaError:
            return self.reply(429, "The free voice limit is reached right now. Try again later.")
        if not cached:
            db.record_usage(usermail, "voice")
        self.reply(200, {"url": url, "text": text})


    def make_dub(self, usermail, data):
        fileid, lang = str(data.get("fileid", "")), str(data.get("language", ""))
        if data.get("consent") is not True:
            return self.reply(400, "Confirm that this is your voice or that you have the speaker's permission.")
        if lang not in dub.LANGUAGES:
            return self.reply(400, "Pick one of the listed languages.")
        with db.connect() as conn:
            if not conn.execute("SELECT 1 FROM userfiles WHERE usermail = %s AND fileid = %s AND status = 'done'", (usermail, fileid)).fetchone():
                return self.reply(400, "Pick one of your transcribed files.")
            existing = conn.execute(
                "SELECT id, status FROM dubs WHERE usermail = %s AND fileid = %s AND language = %s AND status <> 'failed'", (usermail, fileid, lang)
            ).fetchone()
            if existing:
                return self.reply(200, {"id": existing[0], "language": lang, "status": existing[1]})
            if db.used_today(usermail, "dub") >= DUB_PER_DAY:
                return self.reply(429, f"Daily limit of {DUB_PER_DAY} dubs reached. Try again tomorrow.")
            dub_id = conn.execute(
                "INSERT INTO dubs (usermail, fileid, language) VALUES (%s, %s, %s) RETURNING id", (usermail, fileid, lang)
            ).fetchone()[0]
        db.record_usage(usermail, "dub")
        publish("dub_requested", {"id": dub_id})
        self.reply(202, {"id": dub_id, "language": lang, "status": "queued"})


if __name__ == "__main__":
    threading.Thread(target=consume, args=("file_converted_ai", on_converted), daemon=True).start()
    threading.Thread(target=consume, args=("dub_requested", on_dub), daemon=True).start()
    print("AI service listening on :8002")
    ThreadingHTTPServer(("0.0.0.0", 8002), Handler).serve_forever()
