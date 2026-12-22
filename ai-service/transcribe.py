import os, subprocess, tempfile
import requests
import db, stt

MAX_SECONDS = int(os.environ.get("TRANSCRIBE_MAX_SECONDS", "600"))


def transcribe(fileid, usermail, fileurl):
    """Transcribe the first MAX_SECONDS of a converted file into transcript_segments.
    Returns the number of segments stored."""
    with tempfile.TemporaryDirectory() as workdir:
        source = os.path.join(workdir, "source")
        with requests.get(fileurl, stream=True, timeout=120) as r:
            r.raise_for_status()
            with open(source, "wb") as f:
                for chunk in r.iter_content(1 << 20):
                    f.write(chunk)

        # mono 16 kHz at 32 kbps keeps 10 minutes around 2.4 MB
        small = os.path.join(workdir, "speech.mp3")
        subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-y", "-i", source, "-t", str(MAX_SECONDS), "-vn", "-ac", "1", "-ar", "16000", "-b:a", "32k", small],
            check=True,
        )

        _, _, _, sentences = stt.listen(small)

    segments = [(fileid, usermail, start, end, text) for start, end, text in sentences]

    with db.connect() as conn:
        conn.execute("DELETE FROM transcript_segments WHERE fileid = %s", (fileid,))
        with conn.cursor() as cur:
            cur.executemany("INSERT INTO transcript_segments (fileid, usermail, start_s, end_s, text) VALUES (%s, %s, %s, %s, %s)", segments)
    return len(segments)
