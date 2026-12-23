"""Roda o Claude Code num pseudo-terminal e, no modo mãos livres, escuta o microfone.

Modos (chave persistente em ~/.config/claude-fala/modo, lida ao vivo):
  apertar   segure Espaço para falar (o /voice nativo); o microfone daqui fica fechado
  falar     mãos livres: o microfone fica aberto, cada fala vira uma mensagem

Uso:
  sessao.py run -- claude ...     abre a sessão (é o que o claude-fala chama)
  sessao.py modo [falar|apertar|alternar]

No modo falar, a fala passa por um detector de voz simples (energia), é transcrita pelo
whisper.cpp local (o mesmo do claude-voz, na GPU) e é colada na caixa de mensagem com
Enter. O áudio fica só em memória e nada sai do computador para transcrever.

Segurança: com uma caixa de aprovação na tela (permissão, pergunta ou plano), a fala não
é colada, porque o Enter aprovaria a opção marcada. Ela espera a caixa fechar. "Para"
(ou "pare", "cancela") manda Esc, que interrompe ou recusa, e funciona sempre.
"""

from __future__ import annotations

import array
import contextlib
import fcntl
import io
import json
import math
import os
import pty
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import termios
import threading
import time
import tty
import unicodedata
import urllib.request
import uuid
import wave
from collections import deque
from pathlib import Path

HOME = Path.home()
CONFIG = Path(os.environ.get("XDG_CONFIG_HOME", HOME / ".config")) / "claude-fala"
MODO_FILE = CONFIG / "modo"
RUNTIME = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp")) / "claude-fala"
VOZ_DATA = Path(os.environ.get("XDG_DATA_HOME", HOME / ".local/share")) / "claude-voz"
WHISPER_BIN = Path(os.environ.get("CLAUDE_FALA_WHISPER", VOZ_DATA / "bin/whisper-server"))
WHISPER_MODEL = Path(
    os.environ.get("CLAUDE_FALA_WHISPER_MODEL", VOZ_DATA / "models/whisper/ggml-large-v3-turbo-q5_0.bin")
)
FALA = Path(__file__).with_name("fala.py")

RATE = 16_000
FRAME = 480  # 30 ms
PAUSA = float(os.environ.get("CLAUDE_FALA_PAUSA", "0.9"))  # silêncio que encerra a fala

MODOS = ("apertar", "falar")


# --- chave do modo ---------------------------------------------------------------------


_DEBUG = os.environ.get("CLAUDE_FALA_DEBUG")


def debug(msg: str) -> None:
    """Com CLAUDE_FALA_DEBUG=<arquivo>, registra a escuta (nunca o áudio)."""
    if _DEBUG:
        with open(_DEBUG, "a") as f:
            f.write(f"{time.strftime('%H:%M:%S')}.{int(time.time() * 1000) % 1000:03d} {msg}\n")


def ler_modo() -> str:
    try:
        m = MODO_FILE.read_text().strip()
    except OSError:
        return "apertar"
    return m if m in MODOS else "apertar"


def gravar_modo(m: str) -> str:
    if m == "alternar":
        m = "falar" if ler_modo() == "apertar" else "apertar"
    if m not in MODOS:
        raise SystemExit(f"modo desconhecido: {m} (use falar, apertar ou alternar)")
    CONFIG.mkdir(parents=True, exist_ok=True)
    tmp = MODO_FILE.with_suffix(".tmp")
    tmp.write_text(m + "\n")
    tmp.replace(MODO_FILE)
    return m


# --- detector de voz -------------------------------------------------------------------


def rms(frame: bytes) -> float:
    a = array.array("h", frame)
    if not a:
        return 0.0
    return math.sqrt(sum(x * x for x in a) / len(a)) / 32768


class Vad:
    """Corta o áudio em falas pela energia, com piso de ruído adaptativo.

    Fala começa com 3 quadros (90 ms) acima do limiar e termina com `pausa` segundos
    abaixo dele. Leva 300 ms de áudio anterior, para não comer o começo da palavra.
    Medido no claude-voz: fala ~0,026–0,033 de RMS, silêncio ~0,002.
    """

    def __init__(self, pausa: float = PAUSA, minimo: float = 0.010, max_seg: float = 30.0):
        self.piso = 0.003
        self.minimo = minimo
        self.fim = int(pausa * 1000 / 30)
        self.max = int(max_seg * 1000 / 30)
        self.antes: deque[bytes] = deque(maxlen=10)
        self.fala: list[bytes] = []
        self.acima = 0
        self.silencio = 0
        self.voz = 0

    def limiar(self) -> float:
        return max(self.minimo, self.piso * 4)

    def reset(self) -> None:
        self.antes.clear()
        self.fala = []
        self.acima = self.silencio = self.voz = 0

    def quadro(self, frame: bytes) -> bytes | None:
        """Recebe 30 ms de PCM; devolve o PCM de uma fala quando ela termina."""
        e = rms(frame)
        alto = e > self.limiar()
        if not self.fala:
            if not alto:
                self.piso = 0.95 * self.piso + 0.05 * e
                self.acima = 0
                self.antes.append(frame)
                return None
            self.acima += 1
            self.antes.append(frame)
            if self.acima < 3:
                return None
            self.fala = list(self.antes)
            self.antes.clear()
            self.voz = self.acima
            self.silencio = 0
            return None
        self.fala.append(frame)
        if alto:
            self.voz += 1
            self.silencio = 0
        else:
            self.silencio += 1
        if self.silencio >= self.fim or len(self.fala) >= self.max:
            pcm = b"".join(self.fala)
            voz = self.voz
            self.reset()
            return pcm if voz * 30 >= 300 else None  # menos de 0,3 s de voz: ruído
        return None


# --- texto ----------------------------------------------------------------------------


def palavras(s: str) -> list[str]:
    s = unicodedata.normalize("NFD", s.lower())
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    return re.sub(r"[^\w]+", " ", s).split()


# frases que o whisper inventa sobre ruído (ex.: "E aí" medido no claude-voz)
ALUCINACOES = {
    "e ai",
    "obrigado",
    "obrigada",
    "tchau",
    "ate a proxima",
    "legendas pela comunidade amara org",
    "inscreva se no canal",
    "musica",
    "aplausos",
    "risos",
}
PARAR = {"para", "pare", "parar", "cancela", "cancelar", "chega", "esc"}


def classificar(texto: str) -> str:
    """'vazio' (descarta), 'parar' (manda Esc) ou 'mensagem'."""
    p = palavras(texto)
    if not p or " ".join(p) in ALUCINACOES:
        return "vazio"
    if len(p) <= 2 and p[0] in PARAR and all(w in PARAR or w in {"ai", "isso", "tudo"} for w in p):
        return "parar"
    return "mensagem"


def colar(texto: str) -> bytes:
    """Bytes que entram no terminal do Claude: colagem (evita atalhos como / ! #) + Enter."""
    limpo = texto.replace("\x1b", "").replace("\r", " ").replace("\n", " ").strip()
    return b"\x1b[200~" + limpo.encode() + b"\x1b[201~"


# --- whisper ---------------------------------------------------------------------------


def wav(pcm: bytes) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm)
    return buf.getvalue()


class Whisper:
    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None
        self.port = 0

    def subir(self) -> None:
        if self.proc and self.proc.poll() is None:
            return
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.proc = subprocess.Popen(
            [str(WHISPER_BIN), "-m", str(WHISPER_MODEL), "--host", "127.0.0.1", "--port", str(self.port),
             "-t", "8", "-l", "pt", "-nt"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        for _ in range(300):
            with contextlib.suppress(OSError):
                urllib.request.urlopen(f"http://127.0.0.1:{self.port}/", timeout=1).close()
                return
            if self.proc.poll() is not None:
                break
            time.sleep(0.1)
        raise RuntimeError("o whisper-server não subiu")

    def transcrever(self, pcm: bytes) -> str:
        b = uuid.uuid4().hex
        campos = {"language": "pt", "response_format": "json", "temperature": "0",
                  "prompt": "Conversa em português sobre programação com o Claude Code."}
        corpo = b""
        for k, v in campos.items():
            corpo += f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
        corpo += (f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="a.wav"\r\n'
                  "Content-Type: audio/wav\r\n\r\n").encode() + wav(pcm) + f"\r\n--{b}--\r\n".encode()
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/inference", data=corpo,
            headers={"Content-Type": f"multipart/form-data; boundary={b}"},
        )
        with urllib.request.urlopen(req, timeout=30) as r:
            return str(json.load(r).get("text", "")).strip()

    def parar(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                self.proc.wait(3)


# --- sessão ----------------------------------------------------------------------------


def falando() -> bool:
    """O fala.py está tocando uma resposta (o microfone captaria a voz dele)."""
    try:
        pid = int((RUNTIME / "pid").read_text())
        return b"fala.py" in Path(f"/proc/{pid}/cmdline").read_bytes()
    except (OSError, ValueError):
        return False


def limpar_orfas() -> None:
    """Apaga o estado de sessões que morreram sem limpar (kill -9, terminal fechado)."""
    for d in RUNTIME.glob("sessao-*"):
        try:
            pid = int((d / "dono").read_text())
            os.kill(pid, 0)
        except ProcessLookupError:
            shutil.rmtree(d, ignore_errors=True)
        except (OSError, ValueError):
            if time.time() - d.stat().st_mtime > 60:  # sem dono legível e velha
                shutil.rmtree(d, ignore_errors=True)


def dizer(texto: str) -> None:
    subprocess.Popen([sys.executable, "-I", str(FALA), "say", texto],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class Sessao:
    def __init__(self, argv: list[str]) -> None:
        self.argv = argv
        RUNTIME.mkdir(mode=0o700, parents=True, exist_ok=True)
        limpar_orfas()
        self.run = Path(tempfile.mkdtemp(prefix="sessao-", dir=RUNTIME))
        (self.run / "dono").write_text(str(os.getpid()))
        os.environ["CLAUDE_FALA_RUN"] = str(self.run)
        self.lock = threading.Lock()
        self.fd = -1
        self.pid = 0
        self.ultima_tecla = 0.0
        self.fim = threading.Event()
        self.pendentes: deque[str] = deque(maxlen=3)
        self.whisper = Whisper()
        self.estado = "desligado"

    # caixa de aprovação aberta: marcada pelos hooks PermissionRequest / PreToolUse (fala.py)
    def aprovando(self) -> bool:
        return any(self.run.glob("aprovacao-*"))

    def escrever(self, data: bytes) -> None:
        with self.lock:
            os.write(self.fd, data)

    def entregar(self, texto: str) -> None:
        tipo = classificar(texto)
        if tipo == "vazio":
            return
        if tipo == "parar":
            subprocess.run([sys.executable, "-I", str(FALA), "stop"], check=False)
            for f in self.run.glob("aprovacao-*"):
                f.unlink(missing_ok=True)
            self.pendentes.clear()
            self.escrever(b"\x1b")
            return
        if self.aprovando():
            if not self.pendentes:
                dizer("Aprove na tela primeiro. Eu mando o que você disse logo depois.")
            self.pendentes.append(texto)
            return
        self.escrever(colar(texto))
        time.sleep(0.15)
        self.escrever(b"\r")

    def esvaziar(self) -> None:
        while self.pendentes and not self.aprovando():
            self.entregar(self.pendentes.popleft())

    # --- escuta
    def escutar(self) -> None:
        rec: subprocess.Popen | None = None
        vad = Vad()
        calado_ate = 0.0
        while not self.fim.is_set():
            self.esvaziar()
            if ler_modo() != "falar":
                if rec:
                    rec.terminate()
                    rec = None
                    self.estado = "desligado"
                time.sleep(0.3)
                continue
            if rec is None:
                try:
                    self.whisper.subir()
                except Exception:  # sem whisper: volta para o Espaço
                    gravar_modo("apertar")
                    dizer("Não consegui ligar o modo mãos livres: o whisper não subiu.")
                    continue
                rec = subprocess.Popen(
                    ["arecord", "-q", "-t", "raw", "-f", "S16_LE", "-r", str(RATE), "-c", "1"],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                )
                vad = Vad()
                self.estado = "ouvindo"
            assert rec.stdout
            frame = rec.stdout.read(FRAME * 2)
            if len(frame) < FRAME * 2:
                rec = None
                time.sleep(0.5)
                continue
            # a voz do próprio Claude, ou você digitando: nada disso é fala para mandar
            agora = time.monotonic()
            if falando():
                if agora >= calado_ate:
                    debug("microfone fechado: o Claude está falando")
                calado_ate = agora + 0.5
            if agora < calado_ate or agora - self.ultima_tecla < 1.5:
                vad.reset()
                continue
            pcm = vad.quadro(frame)
            if pcm is None:
                continue
            try:
                texto = self.whisper.transcrever(pcm)
            except Exception as e:
                debug(f"whisper falhou: {e}")
                continue
            debug(f"fala de {len(pcm) / 2 / RATE:.1f}s -> {classificar(texto)}: {texto!r}")
            self.entregar(texto)
        if rec:
            rec.terminate()

    # --- pseudo-terminal
    def _tamanho(self, *_: object) -> None:
        with contextlib.suppress(OSError):
            ws = fcntl.ioctl(sys.stdin.fileno(), termios.TIOCGWINSZ, b"\0" * 8)
            fcntl.ioctl(self.fd, termios.TIOCSWINSZ, ws)

    def rodar(self) -> int:
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            os.execvp(self.argv[0], self.argv)
        self._tamanho()
        signal.signal(signal.SIGWINCH, self._tamanho)
        threading.Thread(target=self.escutar, daemon=True).start()
        entrada = self.run / "entrada"  # FIFO: uma linha = uma fala (testes e scripts)
        os.mkfifo(entrada, 0o600)
        fifo = os.open(entrada, os.O_RDONLY | os.O_NONBLOCK)
        antigo = termios.tcgetattr(0)
        tty.setraw(0)
        try:
            buf = b""
            while True:
                try:
                    r, _, _ = select.select([0, self.fd, fifo], [], [])
                except InterruptedError:
                    continue
                if self.fd in r:
                    try:
                        data = os.read(self.fd, 65536)
                    except OSError:
                        break
                    if not data:
                        break
                    os.write(1, data)
                if 0 in r:
                    data = os.read(0, 4096)
                    if not data:
                        break
                    self.ultima_tecla = time.monotonic()
                    self.escrever(data)
                if fifo in r:
                    data = os.read(fifo, 4096)
                    if not data:  # escritor fechou: reabre para o próximo
                        os.close(fifo)
                        fifo = os.open(entrada, os.O_RDONLY | os.O_NONBLOCK)
                        continue
                    buf += data
                    while b"\n" in buf:
                        linha, buf = buf.split(b"\n", 1)
                        texto = linha.decode(errors="replace").strip()
                        threading.Thread(target=self.entregar, args=(texto,), daemon=True).start()
        finally:
            termios.tcsetattr(0, termios.TCSAFLUSH, antigo)
            self.fim.set()
            self.whisper.parar()
            os.close(fifo)
            shutil.rmtree(self.run, ignore_errors=True)
        _, status = os.waitpid(self.pid, 0)
        return os.waitstatus_to_exitcode(status)


def main(argv: list[str]) -> int:
    if argv[:1] == ["modo"]:
        explica = {
            "falar": "mãos livres: é só falar (desliga com: claude-fala modo apertar)",
            "apertar": "segure Espaço para falar (liga o mãos livres com: claude-fala modo falar)",
        }
        if len(argv) == 1:
            print(f"modo {ler_modo()}: {explica[ler_modo()]}")
            return 0
        m = gravar_modo(argv[1])
        print(f"modo {m}: {explica[m]}")
        print("Vale nas sessões abertas com claude-fala, inclusive as que já estão abertas.")
        dizer("Modo mãos livres ligado. Pode falar." if m == "falar" else "Modo mãos livres desligado. Segure Espaço para falar.")
        return 0
    if argv[:2] == ["run", "--"] and len(argv) > 2:
        if not (os.isatty(0) and os.isatty(1)):  # -p, pipes: sem pseudo-terminal nem escuta
            os.execvp(argv[2], argv[2:])
        return Sessao(argv[2:]).rodar()
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
