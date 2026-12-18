import re


CITATION = re.compile(r"[a-zA-Z0-9_-]+ v[0-9]+")
MAX_MARKER_LENGTH = 128


def validate_citations(chunks, allowed):
    pending = ""
    for chunk in chunks:
        pending += chunk
        while pending:
            start = pending.find("[")
            if start == -1:
                yield pending
                pending = ""
                break
            if start:
                yield pending[:start]
                pending = pending[start:]
            if pending == "[":
                break
            width = 2 if pending.startswith("[[") else 1
            end = pending.find("]" * width, width)
            nested = pending.find("[", width)
            if nested != -1 and (end == -1 or nested < end):
                if width == 1:
                    yield pending[:nested]
                pending = pending[nested:]
                continue
            if end == -1:
                if len(pending) > MAX_MARKER_LENGTH:
                    pending = ""
                break
            marker, pending = pending[:end + width], pending[end + width:]
            source = marker[width:-width]
            if CITATION.fullmatch(source):
                if f"[[{source}]]" in allowed:
                    yield f"[{source}]"
            elif width == 1:
                yield marker
    if pending and not pending.startswith("[["):
        yield pending
