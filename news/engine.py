import hashlib
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import unicodedata
from collections import Counter
from functools import lru_cache
from pathlib import Path
from urllib.request import urlopen

import numpy as np
import pymorphy3

MODEL = "multilingual-e5-small"
REVISION = "761b726dd34fb83930e26aab4e9ac3899aa1fa78"
MODEL_URL = f"https://huggingface.co/Xenova/{MODEL}/resolve/{REVISION}"
TOKEN_RE = re.compile(r"[^\W_]+")
FIELDS = ("title", "body")
EXCLUDE_MARGIN = 0.015
MAX_LENGTH = 256
MORPH = pymorphy3.MorphAnalyzer()


@lru_cache(maxsize=16384)
def forms(word):
    values = {word}
    if re.fullmatch("[а-я]+", word) and len(word) > 2:
        scores = Counter()
        for variant in MORPH.parse(word):
            scores[variant.normal_form.replace("ё", "е")] += variant.score
        values.add(scores.most_common(1)[0][0])
        values.update(key for key, score in scores.items() if score >= 0.15)
    return frozenset(values)


def tokens(value):
    return [(word, forms(unicodedata.normalize("NFKC", word).casefold().replace("ё", "е")))
            for word in TOKEN_RE.findall(value)]


def locate(terms, fields):
    matches = []
    for term in terms:
        needle = [norm for _, norm in tokens(term)]
        if not needle:
            continue
        for field, parsed in fields.items():
            norms = [norm for _, norm in parsed]
            for start in range(len(parsed) - len(needle) + 1):
                end = start + len(needle)
                if all(actual & expected for actual, expected in zip(norms[start:end], needle)):
                    matches.append({"term": term, "field": field,
                                    "text": " ".join(w for w, _ in parsed[start:end])})
                    break
    return matches


def model_directory(data_directory):
    return Path(os.environ.get("NEWS_MODEL_DIR", data_directory / "model"))


def prepare_model(directory):
    directory.mkdir(parents=True, exist_ok=True)
    files = {"tokenizer.json": "tokenizer.json", "model_quantized.onnx": "onnx/model_quantized.onnx"}
    for name, remote in files.items():
        path = directory / name
        if path.is_file():
            continue
        if os.environ.get("NEWS_OFFLINE") == "1":
            raise FileNotFoundError(f"Нет файла модели {path}")
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as output:
            temp = Path(output.name)
            try:
                with urlopen(f"{MODEL_URL}/{remote}?download=true", timeout=25) as response:
                    shutil.copyfileobj(response, output)
                output.close()
                temp.replace(path)
            finally:
                temp.unlink(missing_ok=True)


class Semantics:
    def __init__(self, db, directory):
        self.db = db
        self.directory = directory
        self.session = None
        self.tokenizer = None
        self.lock = threading.Lock()
        self.status = "loading"
        self.failed_at = 0.0

    def load(self):
        with self.lock:
            if self.session is not None:
                return True
            if time.monotonic() - self.failed_at < 20 and self.status == "unavailable":
                return False
            self.status = "loading"
            try:
                import onnxruntime as ort
                from tokenizers import Tokenizer

                prepare_model(self.directory)
                tokenizer = Tokenizer.from_file(str(self.directory / "tokenizer.json"))
                tokenizer.enable_truncation(max_length=MAX_LENGTH)
                options = ort.SessionOptions()
                options.intra_op_num_threads = min(os.cpu_count() or 1, 4)
                options.inter_op_num_threads = 1
                session = ort.InferenceSession(str(self.directory / "model_quantized.onnx"),
                                               sess_options=options, providers=["CPUExecutionProvider"])
                self.tokenizer = tokenizer
                self.session = session
                self.status = "ready"
                return True
            except Exception as exc:
                print(f"Семантическая модель: {type(exc).__name__}: {exc}", file=sys.stderr)
                self.status = "unavailable"
                self.failed_at = time.monotonic()
                return False

    def embed(self, texts):
        result = {}
        keys = {value: hashlib.sha256(f"{REVISION}:{MAX_LENGTH}:single:{value}".encode()).hexdigest()
                for value in dict.fromkeys(texts)}
        by_key = {key: value for value, key in keys.items()}
        hashes = list(by_key)
        for start in range(0, len(hashes), 400):
            batch = hashes[start:start + 400]
            marks = ",".join("?" for _ in batch)
            for row in self.db.all(f"SELECT * FROM vectors WHERE key IN ({marks})", batch):
                result[by_key[row["key"]]] = np.frombuffer(row["value"], dtype="<f4")
        missing = [value for value in keys if value not in result]
        if not missing:
            return result
        with self.lock:
            inputs = {item.name for item in self.session.get_inputs()}
            for start in range(0, len(missing), 12):
                batch = missing[start:start + 12]
                rows = []
                for text in batch:
                    # Dynamic quantization can change a score when other texts share the batch.
                    encoded = self.tokenizer.encode(text)
                    mask = np.array([encoded.attention_mask], dtype=np.int64)
                    features = {"input_ids": np.array([encoded.ids], dtype=np.int64),
                                "attention_mask": mask, "token_type_ids": np.zeros_like(mask)}
                    hidden = self.session.run(["last_hidden_state"], {k: features[k] for k in inputs})[0][0]
                    vector = hidden[mask[0].astype(bool)].mean(axis=0)
                    vector /= max(float(np.linalg.norm(vector)), 1e-12)
                    result[text] = vector
                    rows.append((keys[text], vector.astype("<f4").tobytes()))
                with self.db.connect() as conn:
                    conn.executemany("INSERT OR IGNORE INTO vectors(key,value) VALUES(?,?)", rows)
        return result


def article_input(article):
    return f"passage: {article['title']}\n{article['body'][:2500]}"


def passes_topic(score, threshold, excluded_score=None):
    return score >= threshold and (excluded_score is None or excluded_score - score <= EXCLUDE_MARGIN)


def assess_rule(rule, fields, vectors, passage):
    evidence = {"id": rule["id"], "title": rule["title"], "kind": rule["kind"]}
    excluded = locate(rule["excludes"], fields)
    if excluded:
        return "excluded_words", {**evidence, "hits": excluded}
    if rule["kind"] in {"keyword", "hybrid"}:
        hits = locate(rule["terms"], fields)
        found = {hit["term"] for hit in hits}
        evidence.update(hits=hits, mode=rule["mode"], hit_count=len(found), term_count=len(rule["terms"]))
        if rule["kind"] == "keyword":
            evidence["engine"] = "Токены и леммы русского языка"
        if not found or (rule["mode"] == "all" and len(found) != len(rule["terms"])):
            return "missing_words", {**evidence, "missing": [term for term in rule["terms"] if term not in found]}
        if rule["kind"] == "keyword":
            return None, evidence
    if not vectors:
        return "model_unavailable", evidence
    article_vector = vectors[passage]
    score = float(vectors[f"query: {rule['topic']}"] @ article_vector)
    evidence.update(score=score, threshold=rule["threshold"], topic=rule["topic"], engine=MODEL)
    exclude_topic = rule.get("exclude_topic")
    excluded_score = None
    if exclude_topic:
        excluded_score = float(vectors[f"query: {exclude_topic}"] @ article_vector)
        evidence["exclusion"] = {"topic": exclude_topic, "score": excluded_score, "margin": EXCLUDE_MARGIN}
    if passes_topic(score, rule["threshold"], excluded_score):
        return None, evidence
    return ("below_threshold" if score < rule["threshold"] else "excluded_topic"), evidence


def assess_articles(articles, rules, semantic):
    if not rules or not articles:
        return
    topics = [rule for rule in rules if rule["kind"] != "keyword"]
    needs_tokens = any(rule["kind"] != "semantic" or rule["excludes"] for rule in rules)
    vectors = {}
    if topics and semantic.status == "ready":
        queries = [f"query: {topic}" for rule in topics
                   for topic in (rule["topic"], rule.get("exclude_topic")) if topic]
        vectors.update(semantic.embed(queries))
    for start in range(0, len(articles), 24):
        batch = articles[start:start + 24]
        if vectors:
            vectors.update(semantic.embed([article_input(article) for article in batch]))
        for item in batch:
            fields = {field: tokens(item[field]) for field in FIELDS} if needs_tokens else {}
            passage = article_input(item) if vectors else None
            yield item, [assess_rule(rule, fields, vectors, passage) for rule in rules]


def matching_feed(articles, rules, semantic, limit=100):
    output = []
    for item, verdicts in assess_articles(articles, rules, semantic):
        matches = [evidence for reason, evidence in verdicts if reason is None]
        if matches:
            output.append({**item, "matches": matches})
            if len(output) == limit:
                return output
    return output


def preview_rule(articles, rule, semantic):
    accepted, rejected = [], []
    total = 0
    for item, [(reason, evidence)] in assess_articles(articles, [rule], semantic):
        target = accepted if reason is None else rejected
        total += reason is None
        if len(target) < 3:
            target.append({"title": item["title"], "source": item["source"],
                           "reason": reason, "evidence": evidence})
    return {"checked": len(articles), "matched": total, "accepted": accepted, "rejected": rejected}


if __name__ == "__main__":
    prepare_model(model_directory(Path(os.environ.get("NEWS_DATA", "data"))))
