"""Select history from one saved council conversation without another model call."""

import re
from dataclasses import dataclass
from itertools import chain, groupby

from . import config


MAX_ACTIVE_CHARS = 128_000
EXCERPT_GUIDE = (
    "Earlier turns are quoted in chronological order with omissions. Use the user's "
    "latest corrections. Member opinions are not user decisions; do not invent "
    "missing details. Response labels apply only within the indicated round."
)


@dataclass
class Passage:
    turn: int
    role: str
    speaker: str
    body: str

    @property
    def heading(self):
        return f"[Round {self.turn} · {self.speaker}]\n"


def _passages(messages):
    turn = 0
    for msg in messages:
        if msg["role"] == "user":
            turn += 1
            yield Passage(turn, "user", "User", msg["content"])
        elif msg["role"] == "assistant":
            chair = msg.get("stage3") or {}
            if chair.get("response") and chair.get("model") != "error" and not chair.get("error"):
                yield Passage(turn, "assistant", "Chairman", chair["response"])
            labels = {model: label for label, model in
                      (msg.get("metadata") or {}).get("label_to_model", {}).items()}
            for i, member in enumerate(msg.get("stage1") or []):
                if member.get("response"):
                    model = member["model"]
                    # Original single-turn JSON did not store metadata; its labels used stage 1 order.
                    label = labels.get(model, f"Response {chr(65 + i)}")
                    yield Passage(turn, "assistant", f"{label} · {model}", member["response"])
            for review in msg.get("stage2") or []:
                if review.get("ranking"):
                    yield Passage(turn, "assistant", f"Review · {review['model']}", review["ranking"])


def _messages(parts):
    """Keep the original roles; all contributions to one reply form one assistant message."""
    return [{"role": role, "content": "\n\n".join(text for _, text in group)}
            for (_, role), group in groupby(parts, key=lambda pair: (pair[0].turn, pair[0].role))]


def _keywords(query):
    words = re.findall(r"[a-z0-9]+|[\u3400-\u9fff]+", query[:3000].casefold())
    terms = []
    for word in words:
        if word.isascii():
            terms.append(word)
        else:
            terms.extend(word[i:i + 2] for i in range(max(1, len(word) - 1)))
    return list(dict.fromkeys(terms))[:60]


_DECISION = re.compile(
    r"预算|期限|上限|必须|不要|只用|决定|改为|改成|更正|取消|不再|"
    r"\b(budget|deadline|must|only|decided|instead|correction|change[ds]?)\b", re.I)
_CORRECTION = re.compile(r"改为|改成|更正|取消|不再|\b(instead|correction|change[ds]?)\b", re.I)


def _score(text, terms):
    folded = text.casefold()
    return sum(t in folded for t in terms)


def _excerpt(body, limit, terms):
    if len(body) <= limit:
        return body
    width = limit - 2
    # Search the tail too: a dissenter's key objection may be at the end of a long answer.
    last = len(body) - width
    starts = chain(range(0, last, max(1, width // 2)), (last,))
    start = max(starts, key=lambda i: _score(body[i:i + width], terms))
    return ("…" if start else "") + body[start:start + width] + ("…" if start < last else "")


def conversation_history(messages, question):
    """Return the shared prefix for this turn. The current question is never excerpted."""
    if len(question) > MAX_ACTIVE_CHARS:
        raise ValueError("The current question is too long.")
    budget = min(config.HISTORY_CHARS, MAX_ACTIVE_CHARS - len(question))
    rows = list(_passages(messages))
    # Count headings and the separators between contributions without joining large responses.
    size = sum(len(r.body) + (len(r.heading) if r.role == "assistant" else 0) for r in rows)
    size += 2 * sum(a.turn == b.turn and a.role == b.role for a, b in zip(rows, rows[1:]))
    if size <= budget:
        return _messages((r, (r.heading if r.role == "assistant" else "") + r.body) for r in rows)
    room = budget - len(EXCERPT_GUIDE)
    if room < 80 or not rows:
        return []

    terms = _keywords(question)
    match = re.search(r"\b(?:turn|round)\s*#?(\d{1,5})\b|第\s*(\d{1,5}|[一二三四五六七八九十])\s*轮", question, re.I)
    target = 0
    if match:
        number = match.group(1) or match.group(2)
        target = int(number) if number.isdecimal() else "一二三四五六七八九十".index(number) + 1
    elif re.search(r"上(?:一)?轮|刚才|last (turn|round)", question, re.I):
        target = rows[-1].turn
    scores = [_score(r.body, terms) + 5 * _score(r.speaker, terms) for r in rows]
    selected = {}

    def take(indices, allowance, per_item):
        nonlocal room
        left = min(allowance, room)
        for i in indices:
            if i in selected:
                continue
            r = rows[i]
            cap = min(per_item, left - len(r.heading) - 2)
            if cap < 48:
                continue
            selected[i] = r.heading + _excerpt(r.body, cap, terms)
            cost = len(selected[i]) + 2  # also reserve the joining separator
            left -= cost
            room -= cost
            if left < 48:
                break

    available = room
    recent = [i for i, r in enumerate(rows) if r.turn >= rows[-1].turn - 1
              and (r.role == "user" or r.speaker == "Chairman")]
    take(sorted(recent, key=lambda i: (-rows[i].turn, i)), available * 2 // 5, 1600)
    users = [i for i, r in enumerate(rows) if r.role == "user"]
    users.sort(key=lambda i: (bool(_CORRECTION.search(rows[i].body)),
                              bool(_DECISION.search(rows[i].body)), scores[i], i), reverse=True)
    take(users, available // 4, 800)
    ranked = sorted(range(len(rows)), key=lambda i: (
        rows[i].turn == target, scores[i], rows[i].turn, -i), reverse=True)
    take(ranked, room, 2200)
    if not selected:
        return []
    return [{"role": "system", "content": EXCERPT_GUIDE},
            *_messages((rows[i], selected[i]) for i in sorted(selected))]
