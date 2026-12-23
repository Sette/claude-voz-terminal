"""Fala as respostas do Claude Code em voz alta (hooks Stop, Notification e UserPromptSubmit).

Uso:
  fala.py hook          lê o JSON do hook no stdin (é o que o settings.json chama)
  fala.py say <texto>   fala um texto (teste)
  fala.py stop          corta a fala em andamento

A síntese roda num processo separado, para o hook voltar na hora: o Claude Code não espera
a fala terminar. Uma fala nova, ou um prompt novo, corta a anterior.

Motor: Kokoro (voz pf_dora) pelo venv do claude-voz. Sem ele, cai para o spd-say.
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

HOME = Path.home()
MODELS = Path(os.environ.get("CLAUDE_FALA_MODELS", HOME / ".local/share/claude-voz/models/kokoro"))
VOICE = os.environ.get("CLAUDE_FALA_VOICE", "pf_dora")
SPEED = float(os.environ.get("CLAUDE_FALA_SPEED", "1.1"))
MAX_CHARS = int(os.environ.get("CLAUDE_FALA_MAX", "600"))
STATE = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp")) / "claude-fala"
PIDFILE = STATE / "pid"

TAIL = "O resto está na tela."
CODE_ONLY = "Pronto. O código está na tela."

# --- texto -> fala ---------------------------------------------------------------------

_FENCE = re.compile(r"```.*?(```|$)", re.S)
_LINK = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_URL = re.compile(r"https?://\S+")
_PATH = re.compile(r"(?:~|\.{1,2})?(?:/?[\w.@-]+/)+([\w.@-]+)")
_INLINE = re.compile(r"`([^`]*)`")
_EMPH = re.compile(r"(\*\*|__|\*|_)(?=\S)(.+?)(?<=\S)\1")
_LIST = re.compile(r"^\s*(?:[-*+•]|\d+[.)])\s+")
_SYMBOLS = re.compile(r"[#>|`*~^<>{}\[\]\\]|[\u2190-\u21ff\u2700-\u27bf\U0001f000-\U0001faff]")
_SENTENCE = re.compile(r"(?<=[.!?…:;])\s+")


def falavel(md: str, limite: int = MAX_CHARS) -> str:
    """Tira do Markdown o que não se fala (código, tabelas, links, símbolos) e encurta."""
    had_code = "```" in md
    text = _FENCE.sub("\n", md)
    lines = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("|") or re.fullmatch(r"[-=_*]{3,}", s):
            continue
        s = _LIST.sub("", s)
        s = re.sub(r"^#+\s*", "", s)
        if not re.search(r"[.!?…:;]$", s):
            s += "."
        lines.append(s)
    text = " ".join(lines)
    text = _LINK.sub(r"\1", text)
    text = _URL.sub("o link", text)
    text = _INLINE.sub(r"\1", text)
    text = _PATH.sub(r"\1", text)
    text = _EMPH.sub(r"\2", text)
    text = _SYMBOLS.sub(" ", text)
    text = re.sub(r"\s+([.,!?:;])", r"\1", text)
    text = re.sub(r"([.!?:;])\.+", r"\1", text)
    text = re.sub(r"\s{2,}", " ", text).strip()
    if not text:
        return CODE_ONLY if had_code else ""
    if len(text) <= limite:
        return text
    out = ""
    for frase in _SENTENCE.split(text):
        if out and len(out) + len(frase) + 1 > limite:
            break
        out = f"{out} {frase}".strip()
    if len(out) > limite:  # uma frase só, enorme
        out = out[:limite].rsplit(" ", 1)[0] + "…"
    return f"{out} {TAIL}"


def frases(text: str) -> list[str]:
    return [f for f in _SENTENCE.split(text) if f.strip()]


_PERM = re.compile(r"permission to use (.+?)\.?$", re.I)


def aviso(event: dict) -> str | None:
    """Texto falado para uma notificação: só pedido de permissão e pergunta do Claude."""
    kind = event.get("notification_type", "")
    msg = str(event.get("message", ""))
    if kind == "permission_prompt" or "permission" in msg.lower():
        m = _PERM.search(msg)
        return f"Preciso da sua permissão para usar {m.group(1)}." if m else "Preciso da sua permissão."
    if kind == "elicitation_dialog":
        return "Tenho uma pergunta para você na tela."
    return None


# --- processo da fala ------------------------------------------------------------------


def stop() -> bool:
    """Corta a fala em andamento (o grupo inteiro: síntese e aplay)."""
    try:
        pid = int(PIDFILE.read_text())
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes()
    except (OSError, ValueError):
        return False
    PIDFILE.unlink(missing_ok=True)
    if b"fala.py" not in cmd:  # pid reaproveitado por outro programa
        return False
    try:
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        return False
    return True


def falar_em_segundo_plano(text: str) -> None:
    stop()
    if not text:
        return
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    p = subprocess.Popen(
        [sys.executable, "-I", os.path.abspath(__file__), "_speak"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,  # o pid vira o grupo: o stop mata síntese e aplay juntos
    )
    PIDFILE.write_text(str(p.pid))
    assert p.stdin
    p.stdin.write(text.encode())
    p.stdin.close()


def _kokoro():
    import onnxruntime as ort
    from kokoro_onnx import Kokoro

    opts = ort.SessionOptions()
    opts.intra_op_num_threads = min(8, os.cpu_count() or 4)
    opts.inter_op_num_threads = 1
    session = ort.InferenceSession(
        str(MODELS / "kokoro-v1.0.int8.onnx"), opts, providers=["CPUExecutionProvider"]
    )
    return Kokoro.from_session(session, str(MODELS / "voices-v1.0.bin"))


def _speak(text: str) -> None:
    """Sintetiza frase a frase e toca enquanto a próxima é gerada."""
    try:
        import numpy as np

        kokoro = _kokoro()
    except Exception:  # sem o venv do Kokoro: voz do sistema
        subprocess.run(["spd-say", "-w", "-l", "pt", text], check=False)
        return
    q: queue.Queue = queue.Queue(maxsize=4)

    def gerar() -> None:
        for frase in frases(text):
            samples, _ = kokoro.create(frase, voice=VOICE, speed=SPEED, lang="pt-br")
            q.put((np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes())
        q.put(None)

    threading.Thread(target=gerar, daemon=True).start()
    aplay = subprocess.Popen(
        ["aplay", "-q", "-t", "raw", "-f", "S16_LE", "-r", "24000", "-c", "1"], stdin=subprocess.PIPE
    )
    assert aplay.stdin
    inicio = time.monotonic()
    bytes_ = 0
    try:
        while (pcm := q.get()) is not None:
            aplay.stdin.write(pcm)
            aplay.stdin.write(b"\0" * 4800)  # 0,1 s entre frases
            bytes_ += len(pcm) + 4800
    finally:
        aplay.stdin.close()
        aplay.wait()
        # o aplay sai quando entrega o áudio ao PipeWire, antes de ele acabar de tocar.
        # O pidfile é o "estou falando" que fecha o microfone do modo mãos livres: só sai
        # quando o som acabou de verdade (mais uma folga para o eco da sala).
        resto = inicio + bytes_ / 48000 - time.monotonic()
        time.sleep(max(0.0, resto) + 0.4)
        if PIDFILE.exists() and PIDFILE.read_text() == str(os.getpid()):
            PIDFILE.unlink(missing_ok=True)


# --- entrada ---------------------------------------------------------------------------


def _chave(event: dict) -> str:
    """Mesma chave no PermissionRequest e no PostToolUse da mesma chamada de ferramenta."""
    base = json.dumps([event.get("tool_name"), event.get("tool_input")], sort_keys=True, default=str)
    return hashlib.sha256(base.encode()).hexdigest()[:16]


# Ferramentas cuja caixa na tela se responde com Enter (o modo mãos livres não pode colar ali)
DIALOGOS = {"AskUserQuestion", "ExitPlanMode"}


def marcar_aprovacao(event: dict) -> None:
    """Liga/desliga o marcador lido pelo sessao.py (só nas sessões abertas pelo claude-fala)."""
    run = os.environ.get("CLAUDE_FALA_RUN")
    if not run or not Path(run).is_dir():
        return
    name = event.get("hook_event_name")
    if name == "PermissionRequest" or (name == "PreToolUse" and event.get("tool_name") in DIALOGOS):
        (Path(run) / f"aprovacao-{_chave(event)}").touch()
    elif name in ("PostToolUse", "PostToolUseFailure", "PermissionDenied"):
        (Path(run) / f"aprovacao-{_chave(event)}").unlink(missing_ok=True)
    elif name in ("Stop", "UserPromptSubmit"):
        for f in Path(run).glob("aprovacao-*"):
            f.unlink(missing_ok=True)


def hook(event: dict) -> None:
    marcar_aprovacao(event)
    name = event.get("hook_event_name")
    if name == "UserPromptSubmit":
        stop()
    elif name == "Stop":
        falar_em_segundo_plano(falavel(str(event.get("last_assistant_message") or "")))
    elif name == "Notification" and (texto := aviso(event)):
        falar_em_segundo_plano(texto)


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else ""
    if cmd == "hook":
        try:
            hook(json.load(sys.stdin))
        except Exception as e:  # a voz nunca atrapalha a sessão
            print(f"claude-fala: {e}", file=sys.stderr)
        return 0
    if cmd == "say" and argv[1:]:
        falar_em_segundo_plano(falavel(" ".join(argv[1:])))
        return 0
    if cmd == "stop":
        stop()
        return 0
    if cmd == "_speak":
        _speak(sys.stdin.read())
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
