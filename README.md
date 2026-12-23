# claude-voz-terminal

Conversa por voz com o Claude Code no terminal, com o mínimo de peças:

- **Você fala** pelo ditado nativo do Claude Code (`/voice`): segure **Espaço**, fale e solte. Com três palavras ou mais, o texto já é enviado.
- **O Claude fala** a resposta final em voz alta, pelo hook `Stop`, que recebe o texto no campo `last_assistant_message`. A voz é a `pf_dora` do Kokoro, local.
- Pedido de permissão vira aviso falado ("Preciso da sua permissão para usar Bash"). A aprovação continua na tela.
- Mandar um prompt novo corta a fala em andamento.
- **Modo mãos livres** (opcional, liga e desliga com `claude-fala modo`): o microfone fica aberto e basta falar, sem apertar nada.

Não tem daemon nem servidor MCP. É um script Python (`fala.py`) chamado pelos hooks.

## Instalação

### 1. Requisitos

- **Linux** com `aplay` (pacote `alsa-utils`, que funciona também sobre o PipeWire).
- **Claude Code** com login do claude.ai, de um plano Pro, Max, Team ou superior. O `/voice` não funciona com chave de API. O áudio do ditado é transcrito pela Anthropic.
- **[uv](https://docs.astral.sh/uv/)**, para criar o venv do Kokoro.
- **`curl`**, para baixar o modelo.

### 2. Projeto

```bash
cd ~/git/owner/claude-voz-terminal
```

O repositório ainda não tem remoto. Para outra máquina, copie esta pasta.

### 3. Voz (Kokoro)

Se o [claude-voz](../claude-voz/README.md) já está instalado nesta máquina, pule este passo: o venv e os modelos dele já servem.

Sem ele, crie o venv e baixe o modelo (cerca de 120 MB) nos mesmos caminhos:

```bash
D="${XDG_DATA_HOME:-$HOME/.local/share}/claude-voz"
mkdir -p "$D/models/kokoro"
uv venv -q "$D/kokoro-venv"
uv pip install -q --python "$D/kokoro-venv/bin/python" "kokoro-onnx==0.6.1"
R=https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1
for f in kokoro-v1.0.int8.onnx voices-v1.0.bin; do
  curl -fL --retry 3 -o "$D/models/kokoro/$f" "$R/$f"
done
```

Para usar outros caminhos, aponte `CLAUDE_FALA_PY` para o python do venv e `CLAUDE_FALA_MODELS` para a pasta dos modelos (veja Ajustes).

### 4. Lançador

```bash
chmod +x claude-fala fala.py
ln -sfn "$PWD/claude-fala" ~/.local/bin/claude-fala
command -v claude-fala   # se não achar, ponha ~/.local/bin no PATH
```

### 5. Mãos livres (opcional)

O modo `falar` usa o `whisper-server` e o modelo do claude-voz (`~/.local/share/claude-voz/bin` e `models/whisper`). Sem o claude-voz, compile o whisper.cpp pelo `scripts/install-whisper.sh` dele, ou aponte `CLAUDE_FALA_WHISPER` e `CLAUDE_FALA_WHISPER_MODEL` para outra instalação. Também precisa do `arecord`, do pacote `alsa-utils`.

### 6. Conferir

```bash
~/.local/share/claude-voz/kokoro-venv/bin/python fala.py say "A voz do terminal está funcionando."
python3 -m unittest
claude-fala
```

Na primeira vez que você segurar Espaço, o Claude Code faz um teste do microfone. Se ele disser que falta o SoX ou o `arecord`, instale o pacote `alsa-utils` (ou o `sox`).

### Desinstalar

```bash
rm ~/.local/bin/claude-fala
```

O venv e os modelos ficam em `~/.local/share/claude-voz/`. Apague essa pasta só se o claude-voz também não for mais usado.

## Uso

```bash
claude-fala            # no lugar de `claude`, aceita os mesmos argumentos
```

Para cortar a fala na mão:

```bash
~/.local/share/claude-voz/kokoro-venv/bin/python ~/git/owner/claude-voz-terminal/fala.py stop
```

O `claude-fala` está em `~/.local/bin`, como um link para este diretório. Ele roda o `claude` com:

- `--settings settings.json`: hooks, `language: "portuguese"` (idioma do ditado e das respostas) e `voice` ligado no modo `hold` com `autoSubmit`;
- `--append-system-prompt-file prompt.md`: pede respostas que soem bem faladas, com o resultado primeiro.

Nada disso vai para o `~/.claude`. As outras sessões, no app ou no `claude` comum, continuam sem voz.

Sem o Kokoro, a fala cai para o `spd-say`, com uma voz bem mais robótica.

## Modo mãos livres

Uma chave decide como você fala com o Claude:

| Modo | Como falar |
|---|---|
| `apertar` (padrão) | segure Espaço, fale e solte (o `/voice` nativo) |
| `falar` | só fale: cada fala, depois de uma pausa de 0,9 s, vira uma mensagem |

```bash
claude-fala modo            # mostra o modo atual
claude-fala modo falar      # liga o mãos livres
claude-fala modo apertar    # desliga
claude-fala modo alternar   # troca
```

A chave fica em `~/.config/claude-fala/modo`. Ela vale na hora, inclusive nas sessões já abertas: dá para trocar de outro terminal, ou ligar a um atalho do GNOME com `claude-fala modo alternar`. Ao trocar, a voz avisa.

Como funciona:

- O `claude-fala` roda o Claude Code num pseudo-terminal (`sessao.py`). No modo `falar`, ele abre o microfone pelo `arecord` e separa as falas por energia, num detector de voz simples.
- Cada fala é transcrita pelo whisper.cpp local, o mesmo do claude-voz, na GPU, com o modelo `large-v3-turbo`. Depois ela é colada na caixa de mensagem com Enter. O áudio fica só na memória e não sai do computador. O whisper sobe na primeira vez que o modo `falar` é usado na sessão e leva alguns segundos.
- No modo `apertar`, o microfone deste projeto fica fechado.

Proteções:

- **Caixa de aprovação na tela** (permissão, pergunta ou plano): a fala não é colada, porque o Enter aprovaria a opção marcada. Ela espera a caixa fechar, e a voz pede "Aprove na tela primeiro". Quem marca a caixa como aberta são os hooks `PermissionRequest` e `PreToolUse`.
- **"Para"** (ou "pare", "cancela"), dito sozinho, manda Esc: interrompe o Claude ou recusa a caixa aberta.
- **Enquanto o Claude fala**, e meio segundo depois, o microfone fica fechado, para ele não ouvir a própria voz.
- **Enquanto você digita**, e 1,5 s depois, a escuta também para.
- Frases que o whisper costuma inventar sobre ruído ("E aí", "Obrigado") são descartadas.

## Ajustes

Variáveis de ambiente, lidas pelo `fala.py`:

| Variável | Padrão | O que faz |
|---|---|---|
| `CLAUDE_FALA_VOICE` | `pf_dora` | voz do Kokoro |
| `CLAUDE_FALA_SPEED` | `1.1` | velocidade da fala |
| `CLAUDE_FALA_MAX` | `600` | caracteres falados; o resto fica na tela |
| `CLAUDE_FALA_PY` | python do venv do Kokoro | interpretador dos hooks |
| `CLAUDE_FALA_MODELS` | `~/.local/share/claude-voz/models/kokoro` | pasta do modelo e das vozes |
| `CLAUDE_FALA_PAUSA` | `0.9` | silêncio, em segundos, que encerra uma fala no modo `falar` |
| `CLAUDE_FALA_WHISPER` | `~/.local/share/claude-voz/bin/whisper-server` | servidor do whisper.cpp |
| `CLAUDE_FALA_WHISPER_MODEL` | `…/models/whisper/ggml-large-v3-turbo-q5_0.bin` | modelo do whisper (sem GPU, use o `ggml-small.bin`) |
| `CLAUDE_FALA_DEBUG` | — | arquivo onde a escuta registra as falas e as transcrições (nunca o áudio) |

Para revisar o ditado antes de mandar, troque `"autoSubmit": true` por `false` no `settings.json`.

## Limites

- Se você segurar Espaço enquanto o Claude fala, o microfone também capta a voz dele. Espere a fala acabar, ou mande `fala.py stop`.
- Só a resposta final é falada. O texto entre ferramentas e o código ficam na tela.
- No modo `falar`, tudo que o microfone ouvir vira mensagem, inclusive uma conversa paralela na sala. Desligue o modo quando não estiver falando com o Claude.
- No modo `falar`, não dá para interromper por voz enquanto o Claude fala, porque o microfone está fechado. Use Esc.
- No modo `falar`, não segure Espaço: o ditado nativo e a escuta mandariam a mesma fala duas vezes.

## Testes

```bash
python3 -m unittest -v
```
