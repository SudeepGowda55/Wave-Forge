"""Speech to text with Deepgram Nova-3."""
import os, time
import requests
from llm import QuotaError

URL = "https://api.deepgram.com/v1/listen"


def listen(path):
    """Transcribe an audio file. Returns (text, language code, seconds, [(start, end, sentence)])."""
    # "multi" recognises Arabic; detect_language hears it as Turkish
    params = {"model": "nova-3", "language": "multi", "smart_format": "true", "paragraphs": "true", "utterances": "true"}
    headers = {"Authorization": f"Token {os.environ['DEEPGRAM_API_KEY']}", "Content-Type": "application/octet-stream"}
    for attempt in (1, 2):
        try:
            with open(path, "rb") as f:
                r = requests.post(URL, params=params, headers=headers, data=f, timeout=120)
            if r.status_code < 500 and r.status_code != 429:
                break
        except requests.RequestException:
            if attempt == 2:
                raise
        time.sleep(attempt)
    if r.status_code in (402, 429):
        raise QuotaError(f"deepgram {r.status_code}")
    r.raise_for_status()
    d = r.json()
    best = (d["results"]["channels"][0].get("alternatives") or [{}])[0]
    sentences = [
        (s["start"], s["end"], s["text"].strip())
        for p in best.get("paragraphs", {}).get("paragraphs", [])
        for s in p["sentences"]
        if s["text"].strip()
    ]
    if any(end - start > 30 for start, end, _ in sentences):  # no punctuation to split on, so use the pauses
        sentences = [(u["start"], u["end"], u["transcript"].strip()) for u in d["results"].get("utterances", []) if u["transcript"].strip()]
    return best.get("transcript", "").strip(), (best.get("languages") or [None])[0], float(d["metadata"].get("duration") or 0), sentences
