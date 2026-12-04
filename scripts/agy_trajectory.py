"""Best-effort Antigravity SQLite diagnostics for a known conversation ID."""
from contextlib import closing
from pathlib import Path
import sqlite3
import time

def _read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    val = 0
    shift = 0
    while True:
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7


def _iter_proto_fields(buf: bytes):
    pos = 0
    end = len(buf)
    while pos < end:
        tag, pos = _read_varint(buf, pos)
        field, wtype = tag >> 3, tag & 7
        if wtype == 0:
            val, pos = _read_varint(buf, pos)
        elif wtype == 1:
            val = buf[pos : pos + 8]
            pos += 8
        elif wtype == 2:
            ln, pos = _read_varint(buf, pos)
            val = buf[pos : pos + ln]
            pos += ln
        elif wtype == 5:
            val = buf[pos : pos + 4]
            pos += 4
        else:
            break
        yield field, wtype, val


def _ts_seconds(buf: bytes) -> float:
    sec = 0
    nanos = 0
    for f, w, v in _iter_proto_fields(buf):
        if w == 0 and f == 1:
            sec = v
        elif w == 0 and f == 2:
            nanos = v
    return sec + nanos / 1e9 if sec else 0.0


def inspect_agy_trajectory(conversation_id: str) -> str:
    """Report only metadata from the conversation identified by the worker's events."""
    try:
        db_path = Path.home() / ".gemini" / "antigravity-cli" / "conversations" / f"{conversation_id}.db"
        if not db_path.is_file():
            return ""
        now = time.time()
        with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=1.0)) as con:
            row = con.execute(
                "SELECT idx, step_type, status, step_payload FROM steps ORDER BY idx DESC LIMIT 1"
            ).fetchone()
        if not row:
            return f"trajectory_diag: conv={conversation_id} steps=0 (stalled before step creation)"
        idx, step_type, status, payload = row
        if idx == 0 or not payload:
            return (
                f"trajectory_diag: conv={conversation_id} last_step={idx} status={status} "
                "(no model response step recorded; check auth, quota, or network/upstream queue)"
            )
        t_start = t_end = 0.0
        in_tok = out_tok = cache_tok = think_tok = resp_tok = 0
        thought_chars = resp_chars = 0
        resp_id = ""
        for f, w, v in _iter_proto_fields(payload):
            if f == 5 and w == 2:
                for mf, mw, mv in _iter_proto_fields(v):
                    if mf == 6 and mw == 2:
                        t_start = _ts_seconds(mv)
                    elif mf == 7 and mw == 2:
                        t_end = _ts_seconds(mv)
                    elif mf == 35 and mw == 2 and not resp_id:
                        resp_id = mv.decode("utf-8", errors="replace")
                    elif mf == 9 and mw == 2:
                        for uf, uw, uv in _iter_proto_fields(mv):
                            if uw == 0 and uf == 2:
                                in_tok = uv
                            elif uw == 0 and uf == 3:
                                out_tok = uv
                            elif uw == 0 and uf == 5:
                                cache_tok = uv
                            elif uw == 2 and uf == 7:
                                resp_id = uv.decode("utf-8", errors="replace")
                            elif uw == 0 and uf == 9:
                                think_tok = uv
                            elif uw == 0 and uf == 10:
                                resp_tok = uv
            elif f == 20 and w == 2:
                for sf, sw, sv in _iter_proto_fields(v):
                    if sw == 2 and sf == 1:
                        resp_chars += len(sv.decode("utf-8", errors="replace"))
                    elif sw == 2 and sf == 3:
                        thought_chars += len(sv.decode("utf-8", errors="replace"))
                    elif sw == 2 and sf == 6 and not resp_id:
                        resp_id = sv.decode("utf-8", errors="replace")
        end_ref = t_end if (t_end and t_end >= t_start) else now
        stream_s = max(0.0, end_ref - t_start) if t_start else 0.0
        rate = f", {out_tok / stream_s:.1f} tok/s" if stream_s > 0.5 and out_tok > 0 else ""
        if (think_tok > 0 or thought_chars > 0) and resp_tok == 0 and resp_chars == 0:
            verdict = "thinking was recorded before visible output; inspect timeout and prompt scope"
        elif resp_tok > 0 or resp_chars > 0:
            verdict = "model started visible output before interruption"
        else:
            verdict = "0 tokens received after step start; check upstream latency/network/quota"
        return (
            f"trajectory_diag: conv={conversation_id} step={idx}(type={step_type},status={status}) "
            f"response_id={resp_id or 'none'} in={in_tok}(cache={cache_tok}) "
            f"thinking_tokens={think_tok}(summary_chars={thought_chars}) "
            f"response_tokens={resp_tok}(chars={resp_chars}) stream={stream_s:.1f}s{rate} -> {verdict}"
        )
    except Exception:
        return ""

